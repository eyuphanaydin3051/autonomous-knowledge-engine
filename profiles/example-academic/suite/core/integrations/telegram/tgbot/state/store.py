"""Dicts that survive a bot restart.

Pending button actions, callback ref tokens and chat memory used to live only in RAM:
after every restart old buttons answered "Bu ajan görevi zaten çalıştırılmış veya süresi
dolmuş". A `PersistentDict` behaves like the old dict, and once `configure(state_dir)` has
been called (bot start-up) it saves every change atomically and drops entries older than
its TTL. Unconfigured (tests, panel imports) it is a plain in-memory dict.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

logger = logging.getLogger("ake.telegram.state")

_REGISTRY: List["PersistentDict"] = []


class PersistentDict(dict):
    def __init__(self, filename: str, ttl_sec: float, max_items: int = 512) -> None:
        super().__init__()
        self.filename = filename
        self.ttl_sec = ttl_sec
        self.max_items = max_items
        self._ts: Dict[str, float] = {}
        self._path: Optional[Path] = None
        self._io_lock = threading.RLock()
        _REGISTRY.append(self)

    # ------------------------------------------------------------- persistence
    @property
    def path(self) -> Optional[Path]:
        return self._path

    def bind(self, state_dir: Path, now: Optional[float] = None) -> None:
        with self._io_lock:
            self._path = Path(state_dir) / self.filename
            super().clear()
            self._ts.clear()
            now = time.time() if now is None else now
            try:
                raw = json.loads(self._path.read_text(encoding="utf-8")) if self._path.is_file() else {}
            except Exception as exc:
                logger.warning("Ignoring unreadable %s: %s", self._path, exc)
                raw = {}
            items = raw.get("items") if isinstance(raw, dict) else None
            stamps = raw.get("ts") if isinstance(raw, dict) else None
            if isinstance(items, dict):
                for k, v in items.items():
                    t = float((stamps or {}).get(k, now)) if isinstance(stamps, dict) else now
                    if now - t <= self.ttl_sec:
                        super().__setitem__(k, v)
                        self._ts[k] = t

    def unbind(self) -> None:
        with self._io_lock:
            self._path = None

    def _save(self) -> None:
        if self._path is None:
            return
        with self._io_lock:
            try:
                self._path.parent.mkdir(parents=True, exist_ok=True)
                data = {"items": dict(self), "ts": {k: self._ts.get(k, time.time()) for k in self}}
                fd, tmp = tempfile.mkstemp(prefix=self._path.name + ".", dir=str(self._path.parent))
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(data, fh, ensure_ascii=False, default=str)
                os.replace(tmp, self._path)
            except Exception as exc:
                logger.warning("Could not save %s: %s", self._path, exc)

    def _touch(self, key: Any) -> None:
        self._ts[key] = time.time()
        if self._path is not None:
            cutoff = time.time() - self.ttl_sec
            for k in [k for k, t in self._ts.items() if t < cutoff and k in self]:
                super().pop(k, None)
                self._ts.pop(k, None)
        while len(self) > self.max_items:
            oldest = next(iter(self))
            super().pop(oldest, None)
            self._ts.pop(oldest, None)

    # ------------------------------------------------------------- dict API
    def __setitem__(self, key: Any, value: Any) -> None:
        with self._io_lock:
            if key in self:
                super().pop(key)  # keep insertion order = age order
            super().__setitem__(key, value)
            self._touch(key)
            self._save()

    def __delitem__(self, key: Any) -> None:
        with self._io_lock:
            super().__delitem__(key)
            self._ts.pop(key, None)
            self._save()

    _MISSING = object()

    def pop(self, key: Any, default: Any = _MISSING) -> Any:  # type: ignore[override]
        with self._io_lock:
            if key not in self:
                if default is PersistentDict._MISSING:
                    raise KeyError(key)
                return default
            val = super().pop(key)
            self._ts.pop(key, None)
            self._save()
            return val

    def clear(self) -> None:
        with self._io_lock:
            super().clear()
            self._ts.clear()
            self._save()

    def update(self, *args: Any, **kwargs: Any) -> None:  # type: ignore[override]
        for k, v in dict(*args, **kwargs).items():
            self[k] = v

    def setdefault(self, key: Any, default: Any = None) -> Any:
        if key not in self:
            self[key] = default
        return self[key]


def configure(state_dir: Any) -> List[Tuple[str, int]]:
    """Bind every persistent dict to `state_dir` (bot start-up). Returns (file, restored count)."""
    out = []
    for d in _REGISTRY:
        d.bind(Path(str(state_dir)))
        out.append((d.filename, len(d)))
    return out


def unconfigure() -> None:
    for d in _REGISTRY:
        d.unbind()


def registered() -> Iterable[PersistentDict]:
    return list(_REGISTRY)

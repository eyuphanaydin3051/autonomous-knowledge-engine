"""Find new material in the watched folders and turn it into jobs."""

from __future__ import annotations

import hashlib
import os
import re
import time
from pathlib import Path
from typing import Dict, List

from .config import Config
from .profile import JobType
from .store import Store

PARTIAL = (".crdownload", ".part", ".partial", ".tmp", ".download")
IGNORED = {"desktop.ini", "thumbs.db", ".ds_store"}
MB = 1024 * 1024
BIG = 50 * MB


def ignored(path: Path) -> bool:
    name = path.name.lower()
    return name in IGNORED or name.startswith((".", "~$")) or name.endswith(PARTIAL)


def files_of(item: Path) -> List[Path]:
    if item.is_file():
        return [item]
    return sorted(p for p in item.rglob("*") if p.is_file() and p.name.lower() not in IGNORED)


def signature(item: Path) -> str:
    """Cheap change detector: names, sizes and modification times."""
    parts = []
    for p in files_of(item):
        st = p.stat()
        parts.append(f"{p.relative_to(item.parent).as_posix()}|{st.st_size}|{st.st_mtime_ns}")
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest() if parts else ""


def fingerprint(item: Path) -> str:
    """Content hash, so a renamed copy is not processed twice. Big files: size, head, middle and tail."""
    digest = hashlib.sha256()
    for p in files_of(item):
        if item.is_dir():
            digest.update(p.relative_to(item).as_posix().encode("utf-8") + b"\0")
        size = p.stat().st_size
        digest.update(str(size).encode() + b"\0")
        with p.open("rb") as fh:
            if size > BIG:
                for offset in (0, size // 2, size - MB):
                    fh.seek(offset)
                    digest.update(fh.read(MB))
            else:
                for block in iter(lambda: fh.read(MB), b""):
                    digest.update(block)
    return digest.hexdigest()


def readable(item: Path) -> bool:
    """False while something inside is still downloading or locked."""
    try:
        for p in files_of(item):
            if p.name.lower().endswith(PARTIAL):
                return False
            with p.open("rb"):
                pass
        return True
    except OSError:
        return False


def matches(jt: JobType, item: Path) -> bool:
    if jt.unit == "folder":
        if not item.is_dir():
            return False
        if jt.extensions and not any(p.suffix.lower() in jt.extensions for p in files_of(item)):
            return False
    elif not item.is_file() or (jt.extensions and item.suffix.lower() not in jt.extensions):
        return False
    return not jt.pattern or re.search(jt.pattern, item.name, re.IGNORECASE) is not None


def scan(cfg: Config, store: Store) -> List[int]:
    """One pass over all watched folders. Returns the ids of new jobs."""
    by_folder: Dict[Path, List[JobType]] = {}
    for jt in cfg.profile.job_types:
        by_folder.setdefault((cfg.workspace / jt.watch).resolve(), []).append(jt)
    for folder in by_folder:
        folder.mkdir(parents=True, exist_ok=True)

    candidates = []
    for folder, types in by_folder.items():
        for item in sorted(folder.iterdir()):
            holds_watched = any(item == other or item in other.parents for other in by_folder)
            if ignored(item) or item.is_symlink() or holds_watched:
                continue
            try:
                sig = signature(item)
            except OSError:
                continue
            if sig and store.seen(str(item)) != sig:
                candidates.append((item, sig, types))

    if not candidates:
        return []
    time.sleep(float(cfg.data["stability_sec"]))  # is it still being copied or synced?

    created = []
    for item, sig, types in candidates:
        try:
            if signature(item) != sig or not readable(item):
                continue
            jt = next((t for t in types if matches(t, item)), None)
            digest = fingerprint(item)
        except OSError:
            continue
        rel = os.path.relpath(item, cfg.workspace).replace("\\", "/")
        title = item.name if item.is_dir() else item.stem
        job_id = store.add_job(jt.id if jt else "", title, rel, digest, "queued" if jt else "unassigned")
        store.mark_seen(str(item), sig)
        if job_id is None:
            store.log(f"Aynı içerik daha önce alındı, atlandı: {rel}")
            continue
        if jt:
            store.log(f"Yeni iş: {title} ({jt.title})", job_id)
        else:
            store.log(f"Türü belirlenemedi, seçim bekliyor: {rel}", job_id, "warn")
        created.append(job_id)
    return created

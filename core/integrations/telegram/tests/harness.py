"""Shared test sandbox for the Telegram bot (no network, no real CLI, no real workspace).

Every test runs against a throw-away workspace with a fake course profile, a fake
dashboard (or a closed port) and a fake subprocess layer, so nothing outside the
temp folder is read or started.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

TG_DIR = Path(__file__).resolve().parent.parent
if str(TG_DIR) not in sys.path:
    sys.path.insert(0, str(TG_DIR))

FAKE_COURSES = ["XE_101", "XE_202", "XE_303"]
USER_ID = 424242
ALLOWED = str(USER_ID)


class Sandbox:
    def __init__(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="tgbot-test-"))
        self.ws = self.root / "ws"
        self.cfg_dir = self.ws / ".agent" / "config"
        self.state = self.ws / ".agent" / "scripts"
        self.cfg_dir.mkdir(parents=True)
        self.state.mkdir(parents=True)
        for c in FAKE_COURSES:
            (self.ws / c / "01_Konu_Anlatimlari").mkdir(parents=True)
        (self.ws / "XE_101" / "01_Konu_Anlatimlari" / "XE101_Paket_Notlari.pdf").write_bytes(b"%PDF-1.4 fake")
        self.config_path = self.cfg_dir / "config.yaml"
        self.config_path.write_text(
            "workspace_root: " + str(self.ws).replace("\\", "/") + "\n"
            "state_dir: .agent/scripts\n"
            "telegram:\n  enabled: true\n  poll_interval_sec: 2\n  stale_command_minutes: 15\n"
            "dashboard:\n  host: 127.0.0.1\n  port: 9\n",
            encoding="utf-8",
        )
        (self.cfg_dir / "workspace.json").write_text(
            json.dumps(
                {
                    "courses": FAKE_COURSES,
                    "course_skill_rules": [
                        {"course": "XE_101", "skill": "xe101-proje", "keywords": ["proje"]},
                    ],
                }
            ),
            encoding="utf-8",
        )
        (self.cfg_dir / ".env").write_text(
            "TELEGRAM_BOT_TOKEN=000000:TEST\nTELEGRAM_ALLOWED_USER_ID=" + ALLOWED + "\n", encoding="utf-8"
        )

    def cleanup(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)


# --------------------------------------------------------------------------- fake panel


class _PanelHandler(BaseHTTPRequestHandler):
    routes: Dict[str, Any] = {}
    calls: List[Tuple[str, str, Any]] = []

    def log_message(self, *a: Any) -> None:  # silence
        pass

    def _reply(self, method: str) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length).decode("utf-8") if length else ""
        try:
            payload = json.loads(body) if body else None
        except ValueError:
            payload = body
        path = self.path.split("?", 1)[0]
        type(self).calls.append((method, self.path, payload))
        data = type(self).routes.get(path)
        if callable(data):
            data = data(method, self.path, payload)
        if data is None:
            data = {"ok": True, "message": f"fake {method} {path}"}
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        self._reply("GET")

    def do_POST(self) -> None:
        self._reply("POST")


DEFAULT_ROUTES: Dict[str, Any] = {
    "/api/status": {
        "ok": True,
        "courses": FAKE_COURSES,
        "lock": {"active": False},
        "quota": {"paused": False},
        "queue": [],
        "sessions": [],
        "tasks": [],
    },
    "/api/queue": {"ok": True, "items": []},
    "/api/staging": {"ok": True, "items": []},
    "/api/review": {"ok": True, "items": []},
    "/api/quarantine": {"ok": True, "items": []},
    "/api/deadlines": {"ok": True, "items": []},
    "/api/git/log": {"ok": True, "items": []},
    "/api/search": {"ok": True, "results": []},
    "/api/audit/files": {"ok": True, "files": []},
}


@contextmanager
def fake_panel(routes: Optional[Dict[str, Any]] = None) -> Iterator[Tuple[str, List[Tuple[str, str, Any]]]]:
    handler = type("H", (_PanelHandler,), {"routes": dict(DEFAULT_ROUTES, **(routes or {})), "calls": []})
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}", handler.calls
    finally:
        srv.shutdown()
        srv.server_close()


class _RefusingPanel:
    """Accepts and immediately drops connections: same error path as an offline panel,
    without Windows' ~2 s connect-refused delay."""

    def __init__(self) -> None:
        import socket

        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(64)
        self.url = f"http://127.0.0.1:{self.sock.getsockname()[1]}"
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self) -> None:
        while True:
            try:
                conn, _ = self.sock.accept()
                conn.close()
            except OSError:
                return


_REFUSING = _RefusingPanel()
CLOSED_PANEL = _REFUSING.url


# --------------------------------------------------------------------------- no real processes


class _FakeCompleted:
    def __init__(self, args: Any) -> None:
        self.args = args
        self.returncode = 1
        self.stdout = ""
        self.stderr = "fake: disabled in tests"


class _FakePopen:
    def __init__(self, args: Any, *a: Any, **k: Any) -> None:
        self.args = args
        self.returncode = 1
        self.pid = 0

    def communicate(self, *a: Any, **k: Any) -> Tuple[str, str]:
        return "", "fake: disabled in tests"

    def wait(self, *a: Any, **k: Any) -> int:
        return 1

    def poll(self) -> int:
        return 1

    def kill(self) -> None:
        pass


@contextmanager
def no_processes() -> Iterator[None]:
    orig_run, orig_popen = subprocess.run, subprocess.Popen
    subprocess.run = lambda args, *a, **k: _FakeCompleted(args)  # type: ignore
    subprocess.Popen = _FakePopen  # type: ignore
    try:
        yield
    finally:
        subprocess.run, subprocess.Popen = orig_run, orig_popen  # type: ignore


def patch_everywhere(name: str, value: Any) -> Callable[[], None]:
    """Replace `name` in every loaded bot module that defines it; returns an undo function."""
    undo: List[Tuple[Any, Any]] = []
    for mod_name, mod in list(sys.modules.items()):
        if mod is None:
            continue
        if not (mod_name in ("action_router", "dev_sessions", "bot") or mod_name.startswith("tgbot")):
            continue
        if name in getattr(mod, "__dict__", {}):
            undo.append((mod, mod.__dict__[name]))
            setattr(mod, name, value)

    def _undo() -> None:
        for m, v in undo:
            setattr(m, name, v)

    return _undo


def fake_agy_usage(*a: Any, **k: Any) -> Dict[str, Any]:
    return {"ok": False, "error": "fake"}


def fake_claude_usage(*a: Any, **k: Any) -> Dict[str, Any]:
    return {"ok": False, "error": "fake"}


def make_runner(responses: List[Any], calls: Optional[List[List[str]]] = None) -> Callable[[List[str]], Tuple[int, str, str]]:
    """Fake model CLI: each call pops the next (rc, stdout, stderr) or a text answer."""
    queue = list(responses)

    def _run(args: List[str]) -> Tuple[int, str, str]:
        if calls is not None:
            calls.append(list(args))
        item = queue.pop(0) if queue else "Tamam."
        if isinstance(item, tuple):
            return item
        return 0, json.dumps({"response": item, "conversation_id": "conv-test-1"}), ""

    return _run


# --------------------------------------------------------------------------- normalisation

_HEX_RE = re.compile(r"\b[0-9a-f]{8,}\b")
_ISO_RE = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2})?(\.\d+)?([+-]\d{2}:?\d{2}|Z)?")
_DATE_RE = re.compile(r"\b\d{1,2}[./]\d{1,2}[./]\d{2,4}\b")
_TIME_RE = re.compile(r"\b\d{1,2}:\d{2}(:\d{2})?\b")
_TMP_RE = re.compile(r"[A-Za-z]:[\\/][^\s'\"]*tgbot-test-[^\s'\"\\/]+")
_PORT_RE = re.compile(r"127\.0\.0\.1:\d+")
_DUR_RE = re.compile(r"\b\d+(\.\d+)?\s?(sn|ms|s|dk|sa)\b")
_NETERR_RE = re.compile(
    r"<urlopen error [^>]*>|\[(?:WinError|Errno) -?\d+\][^\n'\"]*|Remote end closed connection without response|timed out"
)


def norm_text(s: Any) -> Any:
    if not isinstance(s, str):
        return s
    s = _NETERR_RE.sub("<NETERR>", s)
    s = _TMP_RE.sub("<TMP>", s)
    s = s.replace("\\", "/")
    s = _ISO_RE.sub("<TS>", s)
    s = _DATE_RE.sub("<DATE>", s)
    s = _TIME_RE.sub("<HM>", s)
    s = _PORT_RE.sub("127.0.0.1:<PORT>", s)
    s = _HEX_RE.sub("<HEX>", s)
    s = re.sub(r"\bdev_[0-9a-f]{6}\b", "dev_<ID>", s)
    s = _DUR_RE.sub("<DUR>", s)
    return s


def summarize(res: Any) -> Any:
    """Stable, comparable view of a router result."""
    if not isinstance(res, dict):
        return res
    out: Dict[str, Any] = {"ok": res.get("ok"), "text": norm_text(res.get("text"))}
    btns = res.get("buttons")
    if btns:
        out["buttons"] = [[{"text": norm_text(b.get("text")), "data": norm_text(b.get("callback_data"))} for b in row] for row in btns]
    for k in ("intent", "route", "action", "kind", "clear_chat", "needs_course"):
        if k in res:
            out[k] = norm_text(res.get(k)) if isinstance(res.get(k), str) else res.get(k)
    meta = res.get("meta")
    if isinstance(meta, dict):
        out["meta"] = {k: norm_text(v) for k, v in sorted(meta.items()) if k in ("intent", "route", "model", "course")}
    return out

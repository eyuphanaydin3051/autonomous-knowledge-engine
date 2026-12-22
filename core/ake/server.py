"""Local web panel (standard library only)."""

from __future__ import annotations

import json
import mimetypes
import shutil
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import parse_qs, urlsplit

from .config import REPO_ROOT
from .engine import ActionError, Engine

INDEX = REPO_ROOT / "core" / "panel" / "index.html"
LOCAL_HOSTS = ("127.0.0.1", "localhost")
INLINE = ("image/png", "image/jpeg", "image/gif", "image/webp", "audio/", "video/", "application/pdf")


def state(engine: Engine) -> Dict[str, Any]:
    profile, store = engine.cfg.profile, engine.store
    return {
        "title": profile.title,
        "workspace": str(engine.cfg.workspace),
        "paused": bool(store.get("paused")),
        "types": [{"id": t.id, "title": t.title, "watch": t.watch,
                   "stages": [{"id": s.id, "title": s.title, "type": s.type} for s in t.stages]}
                  for t in profile.job_types],
        "jobs": store.jobs(limit=200),
        "events": store.events(40),
    }


def job_detail(engine: Engine, job_id: int) -> Dict[str, Any]:
    job = engine.store.job(job_id)
    if not job:
        raise ActionError("İş bulunamadı")
    work, stage = engine.work_dir(job_id), engine.current_stage(job)
    files = [{"path": p.relative_to(work).as_posix(), "size": p.stat().st_size}
             for p in sorted(work.rglob("*")) if p.is_file() and p.relative_to(work).parts[0] != "_ake"]
    return {"job": job, "stages": engine.store.stages(job_id), "files": files[:500], "folder": str(work),
            "review": [p.relative_to(work).as_posix() for p in engine.stage_files(job)],
            "instructions": stage.prompt if stage and stage.type == "manual" else "",
            "events": engine.store.events(50, job_id)}


def act(engine: Engine, action: str, body: Dict[str, Any]) -> str:
    if action == "scan":
        return f"{len(engine.scan())} yeni iş"
    if action == "pause":
        return engine.set_paused(bool(body.get("paused")))
    try:
        job_id = int(body["job"])
        stage: Optional[int] = int(body["stage"]) if body.get("stage") is not None else None
    except (KeyError, TypeError, ValueError):
        raise ActionError("Geçersiz istek") from None
    if action == "approve":
        return engine.approve(job_id, stage)
    if action == "reject":
        return engine.reject(job_id, str(body.get("feedback") or ""), str(body.get("back_to") or ""), stage)
    if action == "assign":
        return engine.assign(job_id, str(body.get("type") or ""))
    simple = {"retry": engine.retry, "cancel": engine.cancel, "prioritize": engine.prioritize}
    if action not in simple:
        raise ActionError(f"Bilinmeyen işlem: {action}")
    return simple[action](job_id)


def make_server(engine: Engine, host: str, port: int) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            pass

        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, data: Any, code: int = 200) -> None:
            self._send(code, json.dumps(data, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

        def _host_ok(self) -> bool:
            """Refuse other host names, so a web page cannot reach the panel through DNS rebinding."""
            name = (self.headers.get("Host") or "").rsplit(":", 1)[0]
            if name in LOCAL_HOSTS or name == host:
                return True
            self._json({"error": "geçersiz host"}, 403)
            return False

        def _file(self, job_id: int, rel: str) -> None:
            work = engine.work_dir(job_id).resolve()
            path = (work / rel).resolve()
            if work not in path.parents or not path.is_file():
                self._json({"error": "dosya yok"}, 404)
                return
            # Generated HTML/SVG is shown as text: it must not run as a page of the panel.
            ctype = mimetypes.guess_type(path.name)[0] or ""
            if not ctype.startswith(INLINE):
                with path.open("rb") as fh:
                    is_binary = b"\0" in fh.read(8192)
                ctype = "application/octet-stream" if is_binary else "text/plain; charset=utf-8"
            size = path.stat().st_size
            start, end, code = 0, size - 1, 200
            wanted = self.headers.get("Range", "")
            if wanted.startswith("bytes=") and "," not in wanted:  # lets the browser seek in videos
                first, _, last = wanted[6:].partition("-")
                if first.isdigit() and int(first) < size:
                    start, code = int(first), 206
                    end = min(int(last), end) if last.isdigit() else end
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(end - start + 1))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("X-Content-Type-Options", "nosniff")
            if code == 206:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.end_headers()
            with path.open("rb") as fh:
                if code == 200:
                    shutil.copyfileobj(fh, self.wfile)
                    return
                fh.seek(start)
                left = end - start + 1
                while left > 0:
                    chunk = fh.read(min(left, 256 * 1024))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)

        def do_GET(self) -> None:
            if not self._host_ok():
                return
            url = urlsplit(self.path)
            query = {k: v[0] for k, v in parse_qs(url.query).items()}
            try:
                if url.path == "/":
                    self._send(200, INDEX.read_bytes(), "text/html; charset=utf-8")
                elif url.path == "/api/state":
                    self._json(state(engine))
                elif url.path == "/api/job":
                    self._json(job_detail(engine, int(query.get("id", ""))))
                elif url.path == "/file":
                    self._file(int(query.get("job", "")), query.get("path", ""))
                else:
                    self._json({"error": "yok"}, 404)
            except ActionError as exc:
                self._json({"error": str(exc)}, 404)
            except ValueError:
                self._json({"error": "geçersiz istek"}, 400)
            except ConnectionError:
                pass  # the browser closed the tab or stopped a video

        def do_POST(self) -> None:
            if not self._host_ok():
                return
            # A foreign page cannot set this header without a CORS preflight, which is never granted.
            if self.headers.get("X-AKE") != "1":
                self._json({"error": "geçersiz istek"}, 403)
                return
            try:
                length = min(int(self.headers.get("Content-Length") or 0), 1_000_000)
                body = json.loads(self.rfile.read(length) or b"{}")
                if not isinstance(body, dict):
                    raise ValueError
                self._json({"message": act(engine, urlsplit(self.path).path.replace("/api/", "", 1), body)})
            except ActionError as exc:
                self._json({"error": str(exc)}, 409)
            except ValueError:
                self._json({"error": "geçersiz istek"}, 400)

    if host not in LOCAL_HOSTS:
        raise ValueError("Panelin şifresi yok; yalnız 127.0.0.1 üzerinde açılabilir")
    return ThreadingHTTPServer((host, port), Handler)

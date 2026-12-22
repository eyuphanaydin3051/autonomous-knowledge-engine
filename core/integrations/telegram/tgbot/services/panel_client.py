"""Dashboard (panel, 127.0.0.1:8765) HTTP client, cached status and local-file fallbacks."""

from __future__ import annotations

from __future__ import annotations
import base64
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, Union

import dev_sessions  # type: ignore  # noqa: F401

from tgbot.services.quota_wait import is_future
from tgbot.services.config import (  # noqa: F401
    DEFAULT_DASHBOARD_HOST,
    DEFAULT_DASHBOARD_PORT,
    _read_json_safe,
    _read_text_safe,
)

logger = logging.getLogger("ake.telegram.router")

def _normalize_dashboard_url(dashboard_url: Optional[str]) -> str:
    raw = (dashboard_url or "").strip()
    if not raw:
        return f"http://{DEFAULT_DASHBOARD_HOST}:{DEFAULT_DASHBOARD_PORT}"
    return raw.rstrip("/")


def _http_json(
    method: str,
    url: str,
    payload: Optional[Dict[str, Any]] = None,
    timeout: int = 10,
) -> Tuple[bool, Optional[int], Any, Optional[str]]:
    headers: Dict[str, str] = {
        "Accept": "application/json",
        "User-Agent": "AKE-TelegramBot/1.0",
    }
    data_bytes: Optional[bytes] = None
    if payload is not None:
        data_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"

    req = urllib.request.Request(
        url=url, data=data_bytes, headers=headers, method=method.upper()
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            code = getattr(resp, "status", None) or resp.getcode()
            raw_body = resp.read().decode("utf-8", errors="replace").strip()
            parsed: Any = {}
            if raw_body:
                try:
                    parsed = json.loads(raw_body)
                except ValueError:
                    parsed = {"raw": raw_body}
            return 200 <= int(code) < 300, int(code), parsed, None
    except urllib.error.HTTPError as exc:
        raw_err = ""
        parsed_err: Any = None
        try:
            raw_err = exc.read().decode("utf-8", errors="replace").strip()
            if raw_err:
                parsed_err = json.loads(raw_err)
        except Exception:
            pass
        msg = (
            str(parsed_err.get("message"))
            if isinstance(parsed_err, dict) and parsed_err.get("message")
            else f"HTTP {exc.code}: {exc.reason}"
        )
        return False, int(exc.code), parsed_err, msg
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return False, None, None, str(exc)


def _read_local_lock(state_dir: Path) -> Dict[str, Any]:
    lock_path = state_dir / ".running.lock"
    pause_path = state_dir / ".pause.lock"
    paused = pause_path.exists()
    if not lock_path.exists():
        return {"active": False, "paused": paused, "pid": None, "mode": None}
    raw = _read_text_safe(lock_path).strip()
    pid = None
    mode = None
    m_pid = re.search(r"PID[:=]\s*(\d+)", raw, re.I)
    if m_pid:
        pid = int(m_pid.group(1))
    elif raw.isdigit():
        pid = int(raw)
    m_mode = re.search(r"Mode[:=]\s*([^\r\n|;]+)", raw, re.I)
    if m_mode:
        mode = m_mode.group(1).strip()
    return {"active": True, "paused": paused, "pid": pid, "mode": mode}


def _read_local_quota(state_dir: Path) -> Dict[str, Any]:
    data = _read_json_safe(state_dir / ".gemini-quota-pause.json", None)
    if not isinstance(data, dict):
        return {"paused": False, "reason": None, "manualLock": False}
    return {
        "paused": bool(data.get("manual_lock")) or is_future(data.get("retry_after")),
        "reason": data.get("reason") or data.get("Reason"),
        "manualLock": bool(data.get("manual_lock", False)),
    }


def _read_local_staging_pending(workspace_root: Optional[Path]) -> List[Dict[str, Any]]:
    if workspace_root is None:
        return []
    staging_dir = Path(workspace_root) / ".agent" / "staging"
    if not staging_dir.is_dir():
        return []
    pending: List[Dict[str, Any]] = []
    for job_dir in sorted(staging_dir.iterdir(), key=lambda p: p.name):
        if not job_dir.is_dir():
            continue
        manifest = _read_json_safe(job_dir / "manifest.json", None)
        if not isinstance(manifest, dict):
            continue
        status = str(manifest.get("status") or "pending").lower()
        if status in ("ready_for_approval", "pending"):
            item = dict(manifest)
            item.setdefault("jobId", str(item.get("job_id") or job_dir.name))
            pending.append(item)
    return pending


def _read_local_reviews(
    workspace_root: Optional[Path], state_dir: Optional[Path]
) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    seen: set = set()
    if workspace_root is not None:
        review_dir = Path(workspace_root) / "_Inceleme_Gerekli"
        if review_dir.is_dir():
            for p in sorted(review_dir.rglob("*"), key=lambda x: x.name.lower()):
                if p.is_file():
                    seen.add(p.name.lower())
                    items.append({"fileName": p.name, "predictedCourse": ""})
    if state_dir is not None:
        triage = _read_json_safe(Path(state_dir) / "triyaj-kayitlari.json", [])
        if isinstance(triage, list):
            for rec in triage:
                if not isinstance(rec, dict):
                    continue
                if rec.get("needs_review") is not True and rec.get("needsReview") is not True:
                    continue
                fname = str(
                    rec.get("fileName") or rec.get("FileName") or rec.get("filename") or ""
                ).strip()
                if fname and fname.lower() not in seen:
                    seen.add(fname.lower())
                    items.append(
                        {
                            "fileName": fname,
                            "predictedCourse": str(
                                rec.get("predictedCourse") or rec.get("Course") or ""
                            ),
                        }
                    )
    return items


def _read_local_quarantine(
    workspace_root: Optional[Path], state_dir: Optional[Path]
) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    seen: set = set()
    if workspace_root is not None:
        q_dir = Path(workspace_root) / "_Karantina"
        if q_dir.is_dir():
            for p in sorted(q_dir.rglob("*"), key=lambda x: x.name.lower()):
                if p.is_file():
                    seen.add(p.name.lower())
                    items.append({"filename": p.name, "status": "quarantined"})
    if state_dir is not None:
        records = _read_json_safe(Path(state_dir) / "karantina-kayitlari.json", [])
        if isinstance(records, list):
            for rec in records:
                if not isinstance(rec, dict):
                    continue
                if str(rec.get("status") or "").lower() == "quarantined":
                    fname = str(rec.get("filename") or "").strip()
                    if fname and fname.lower() not in seen:
                        seen.add(fname.lower())
                        items.append(rec)
    return items


_STATUS_CACHE: Dict[str, Any] = {}


_STATUS_CACHE_LOCK = threading.Lock()


_STATUS_CACHE_TTL = 20.0


def _get_status_cached(base_url: str, timeout: int) -> Tuple[bool, Any]:
    """One `/api/status` fetch shared by course lookup and the health snapshot (20 s TTL).

    A chat message used to fetch the ~70 KB payload twice before the model even started.
    """
    now = time.time()
    with _STATUS_CACHE_LOCK:
        hit = _STATUS_CACHE.get(base_url)
        if hit and now - hit[0] < _STATUS_CACHE_TTL:
            return True, hit[1]
    ok, _code, data, _err = _http_json("GET", f"{base_url}/api/status", timeout=timeout)
    if ok and isinstance(data, dict):
        with _STATUS_CACHE_LOCK:
            _STATUS_CACHE[base_url] = (time.time(), data)
    return ok, data


def _fetch_courses(base_url: str, timeout: int) -> List[str]:
    ok, data = _get_status_cached(base_url, timeout)
    if ok and isinstance(data, dict) and isinstance(data.get("courses"), list):
        return [str(c).strip() for c in data["courses"] if str(c).strip()]
    return []

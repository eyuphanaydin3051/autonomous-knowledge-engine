"""Scoped FastLane job queue and session metadata lookups."""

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

from tgbot.state.pending import (  # noqa: F401
    _STATE_LOCK,
)
from tgbot.services.panel_client import (  # noqa: F401
    _get_status_cached,
    _normalize_dashboard_url,
    _read_local_lock,
    _read_local_quarantine,
    _read_local_quota,
    _read_local_reviews,
    _read_local_staging_pending,
)
from tgbot.services.config import (  # noqa: F401
    _is_inside,
    _read_json_safe,
    _write_json_atomic,
)
from tgbot.services.cli import (  # noqa: F401
    _CONV_CMD_RE,
    _CONV_FIELD_RE,
)
from tgbot.domain.courses import (  # noqa: F401
    _SAFE_COURSE_RE,
)

logger = logging.getLogger("ake.telegram.router")

def resolve_workspace_target(
    workspace_root: Union[str, Path], allowed_target: Union[str, Path]
) -> Path:
    """Resolve `allowed_target` inside `workspace_root`, rejecting path traversal."""
    raw_target = str(allowed_target or "").strip()
    if not raw_target or "\x00" in raw_target:
        raise ValueError("allowed_target must be a non-empty path inside workspace_root.")

    ws_root = Path(workspace_root).resolve()
    cand = Path(raw_target)
    resolved = cand.resolve() if cand.is_absolute() else (ws_root / cand).resolve()

    if not _is_inside(ws_root, resolved, allow_equal=False):
        raise ValueError(
            f"Path traversal rejected: '{allowed_target}' resolves outside workspace_root '{ws_root}'."
        )
    return resolved


def _override_key(course: str, file_name: str) -> str:
    return f"{course.strip()}|{file_name.strip()}"


def _override_entry_key(entry: Any) -> str:
    if isinstance(entry, str):
        return entry.strip()
    if isinstance(entry, dict):
        c = str(entry.get("course") or entry.get("Course") or "").strip()
        f = str(entry.get("fileName") or entry.get("FileName") or "").strip()
        if c or f:
            return _override_key(c, f)
    return ""


def enqueue_scoped_telegram_job(
    state_dir: Union[str, Path],
    workspace_root: Union[str, Path],
    course: str,
    allowed_target: Union[str, Path],
    job_type: str,
    prompt_context: str = "",
    model: str = "",
    skill: str = "",
) -> Dict[str, Any]:
    """Enqueue a scoped FastLane job from Telegram into queue state files."""
    course_clean = str(course or "").strip()
    if not course_clean or course_clean in (".", "..") or not _SAFE_COURSE_RE.fullmatch(course_clean):
        raise ValueError(f"Invalid course identifier: {course!r}")

    resolved_target = resolve_workspace_target(workspace_root, allowed_target)
    state_path = Path(state_dir).resolve()
    overrides_path = state_path / "kuyruk-ayarlar.json"
    queue_path = state_path / "oncelik-kuyrugu.json"

    key = _override_key(course_clean, resolved_target.name)
    key_lower = key.lower()
    resolved_str = str(resolved_target)
    resolved_norm = resolved_str.lower() if os.name == "nt" else resolved_str

    now_local = datetime.now()
    now_utc = datetime.now(timezone.utc)
    clean_job_type = str(job_type or "Konu").strip() or "Konu"
    clean_prompt = str(prompt_context or "").strip()

    entry: Dict[str, Any] = {
        "Tier": "1_Yeni_Konu",
        "Lane": "FastLane",
        "Course": course_clean,
        "IsNew": True,
        "IsUrgent": True,
        "IsPinned": False,
        "IsDeferred": False,
        "UrgentTelegram": True,
        "Category": clean_job_type,
        "JobType": clean_job_type,
        "Model": str(model or "").strip(),
        "Skill": str(skill or "").strip(),
        "FileName": resolved_target.name,
        "Source": "urgent_telegram",
        "AllowedTarget": resolved_str,
        "PromptContext": clean_prompt,
        "LastWrite": now_local.strftime("%Y-%m-%d %H:%M:%S"),
        "QueuedAt": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }

    with _STATE_LOCK:
        # 1. Update kuyruk-ayarlar.json -> urgent_telegram
        raw_ovr = _read_json_safe(overrides_path, {})
        if not isinstance(raw_ovr, dict):
            raw_ovr = {}
        overrides: Dict[str, Any] = dict(raw_ovr)
        for bucket in ("pinned", "deferred", "removed", "urgent_telegram"):
            val = overrides.get(bucket)
            overrides[bucket] = list(val) if isinstance(val, list) else []

        overrides["urgent_telegram"] = [
            item
            for item in overrides["urgent_telegram"]
            if _override_entry_key(item).lower() != key_lower
        ]
        overrides["urgent_telegram"].append(key)
        _write_json_atomic(overrides_path, overrides)

        # 2. Prepend FastLane entry to oncelik-kuyrugu.json
        raw_q = _read_json_safe(queue_path, [])
        if isinstance(raw_q, dict):
            raw_q = [raw_q]
        if not isinstance(raw_q, list):
            raw_q = []

        filtered_q: List[Dict[str, Any]] = []
        for item in raw_q:
            if not isinstance(item, dict):
                continue
            ic = str(item.get("Course") or item.get("course") or "").strip()
            ifn = str(item.get("FileName") or item.get("fileName") or "").strip()
            iat = str(item.get("AllowedTarget") or "").strip()
            iat_norm = iat.lower() if os.name == "nt" else iat
            if _override_key(ic, ifn).lower() == key_lower or (
                iat_norm and iat_norm == resolved_norm
            ):
                continue
            filtered_q.append(item)

        updated_q = [entry] + filtered_q
        _write_json_atomic(queue_path, updated_q)

    return {
        "ok": True,
        "key": key,
        "Lane": "FastLane",
        "Source": "urgent_telegram",
        "AllowedTarget": resolved_str,
        "entry": entry,
    }


def extract_conversation_id(text: Optional[str]) -> Optional[str]:
    """Detect `agy --conversation <uuid>` or `ConversationId` in replied text."""
    if not text or not isinstance(text, str):
        return None
    m_cmd = _CONV_CMD_RE.search(text)
    if m_cmd:
        return m_cmd.group(1).strip()
    m_field = _CONV_FIELD_RE.search(text)
    if m_field:
        return m_field.group(1).strip()
    return None


def _collect_health_snapshot(
    dashboard_url: Optional[str],
    state_dir: Optional[Union[str, Path]],
    workspace_root: Optional[Union[str, Path]],
    timeout: int = 6,
) -> Dict[str, Any]:
    base_url = _normalize_dashboard_url(dashboard_url)
    ok, data = _get_status_cached(base_url, timeout)
    if ok and isinstance(data, dict):
        return {
            "source": "dashboard",
            "lock": data.get("lock"),
            "quota": data.get("quota"),
            "queueCount": len(data.get("queue", [])) if isinstance(data.get("queue"), list) else 0,
            "stagingPendingCount": data.get("stagingPendingCount", 0),
            "reviewPendingCount": data.get("reviewPendingCount", 0),
            "quarantineCount": data.get("quarantineCount", 0),
            "recentSessions": (data.get("sessions") or [])[:3],
        }
    state_p = Path(state_dir).resolve() if state_dir is not None else None
    ws_p = Path(workspace_root).resolve() if workspace_root is not None else None
    if state_p is not None:
        sessions = _read_json_safe(state_p / "oturumlar.json", [])
        queue_items = _read_json_safe(state_p / "oncelik-kuyrugu.json", [])
        return {
            "source": "local_state",
            "lock": _read_local_lock(state_p),
            "quota": _read_local_quota(state_p),
            "queueCount": len(queue_items) if isinstance(queue_items, list) else 0,
            "stagingPendingCount": len(_read_local_staging_pending(ws_p)),
            "reviewPendingCount": len(_read_local_reviews(ws_p, state_p)),
            "quarantineCount": len(_read_local_quarantine(ws_p, state_p)),
            "recentSessions": list(reversed(sessions[-3:])) if isinstance(sessions, list) else [],
        }
    return {"source": "minimal", "note": "Dashboard and state_dir unavailable"}


def _lookup_session_metadata(
    state_dir: Optional[Union[str, Path]], conv_id: str
) -> Dict[str, Any]:
    if state_dir is None:
        return {}
    sessions = _read_json_safe(Path(state_dir) / "oturumlar.json", [])
    if not isinstance(sessions, list):
        return {}
    for entry in reversed(sessions):
        if isinstance(entry, dict) and str(entry.get("ConversationId") or "").strip() == conv_id:
            return dict(entry)
    return {}

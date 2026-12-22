"""Locating the model CLIs (agy.exe, claude.exe) and parsing their JSON output."""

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

logger = logging.getLogger("ake.telegram.router")

_CONV_CMD_RE = re.compile(
    r"(?:agy\s+--conversation|claude\s+--resume)\s+([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}|[0-9a-fA-F\-]{8,64})",
    re.IGNORECASE,
)


_CONV_FIELD_RE = re.compile(
    r"ConversationId\s*[:=]\s*([0-9a-fA-F\-]{8,64})",
    re.IGNORECASE,
)


def _count_claude_jobs(timeout: int = 6) -> Optional[int]:
    """Number of headless `claude.exe -p` agent jobs (ignores 0-token /usage probes)."""
    if os.name != "nt":
        return None
    ps = (
        "@(Get-CimInstance Win32_Process -Filter \"name='claude.exe'\" | "
        "Where-Object { $_.CommandLine -match ' -p ' -and $_.CommandLine -notmatch '/usage' }).Count"
    )
    try:
        cp = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
            capture_output=True, text=True, timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return int((cp.stdout or "").strip().splitlines()[-1])
    except Exception:
        return None


def _resolve_agy_executable(agy_exe_cfg: str = "auto") -> Optional[str]:
    cand = str(agy_exe_cfg or "auto").strip()
    if cand and cand.lower() != "auto":
        p = Path(os.path.expandvars(cand))
        return str(p) if p.is_file() else None
    found = shutil.which("agy") or shutil.which("agy.exe")
    if found:
        return found
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app:
        local_cand = Path(local_app) / "agy" / "bin" / "agy.exe"
        if local_cand.is_file():
            return str(local_cand)
    return None


def _resolve_claude_executable(claude_exe_cfg: str = "auto") -> Optional[str]:
    cand = str(claude_exe_cfg or "auto").strip()
    if cand and cand.lower() != "auto":
        p = Path(os.path.expandvars(cand))
        return str(p) if p.is_file() else None
    found = shutil.which("claude") or shutil.which("claude.exe")
    if found:
        return found
    user_prof = os.environ.get("USERPROFILE", "").strip()
    if user_prof:
        local_bin = Path(user_prof) / ".local" / "bin" / "claude.exe"
        if local_bin.is_file():
            return str(local_bin)
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app:
        local_cand = Path(local_app) / "Programs" / "claude" / "claude.exe"
        if local_cand.is_file():
            return str(local_cand)
    return None


def _parse_agy_json_output(raw_stdout: str) -> Tuple[Optional[str], Optional[str]]:
    text = (raw_stdout or "").strip()
    if not text:
        return None, None
    for line in reversed(text.splitlines()):
        s = line.strip()
        if not s.startswith("{"):
            continue
        try:
            obj = json.loads(s)
        except ValueError:
            continue
        if isinstance(obj, dict):
            cid = obj.get("conversation_id") or obj.get("session_id")
            if obj.get("is_error") is True:
                return None, (str(cid).strip() if cid is not None else None)
            resp = obj.get("response")
            if resp is None:
                resp = obj.get("result")
            return (
                str(resp).strip() if resp is not None else None,
                str(cid).strip() if cid is not None else None,
            )
    return text, None

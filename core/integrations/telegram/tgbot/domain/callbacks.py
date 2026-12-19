"""Inline button callback codes (kind:action:item[:course]), <=64-byte packing and ref_ tokens."""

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

from tgbot.state.store import PersistentDict

logger = logging.getLogger("ake.telegram.router")

_CALLBACK_REF_LOCK = threading.Lock()


# ref_ tokens for long callback payloads; kept 7 days so buttons in older messages still resolve.
_CALLBACK_REF_MAP: Dict[str, str] = PersistentDict("telegram-state/callback-refs.json", ttl_sec=7 * 24 * 3600, max_items=512)


_CALLBACK_REF_MAX = 512


_KIND_ALIASES = {
    "staging": "staging",
    "s": "staging",
    "review": "review",
    "r": "review",
    "quarantine": "quarantine",
    "q": "quarantine",
    "tikz": "tikz",
    "t": "tikz",
    "excel": "excel",
    "x": "excel",
    "git": "git",
    "g": "git",
    "audit": "audit",
    "au": "audit",
    "pack": "pack",
    "pk": "pack",
    "inbox": "inbox",
    "ib": "inbox",
    "dispatch": "dispatch",
    "dp": "dispatch",
    "stale": "stale",
    "sl": "stale",
    "queue": "queue",
    "qu": "queue",
    "sys": "sys",
    "sy": "sys",
    "file_send": "file_send",
    "fs": "file_send",
    "model": "model",
    "md": "model",
    "dev": "dev",
    "dv": "dev",
    "usage": "usage",
    "us": "usage",
}


_KIND_SHORT = {
    "staging": "s",
    "review": "r",
    "quarantine": "q",
    "tikz": "t",
    "excel": "x",
    "git": "g",
    "audit": "au",
    "pack": "pk",
    "inbox": "ib",
    "dispatch": "dp",
    "stale": "sl",
    "queue": "qu",
    "sys": "sy",
    "file_send": "fs",
    "model": "md",
    "dev": "dv",
    "usage": "us",
}


_ACTION_SHORT = {
    "approve": "ok",
    "change_course": "crs",
    "change_type": "cty",
    "set_type": "sty",
    "set_course": "sc",
    "retry": "ret",
    "reject": "rej",
    "revert": "rev",
    "add": "ad",
    "run": "rn",
    "run_model": "rm",
    "build": "bd",
    "cancel": "cn",
    "course": "cr",
    "type": "tp",
    "urgent": "ug",
    "auto": "at",
    "agent": "ag",
    "remove": "rmv",
    "stop": "stp",
    "download": "dl",
    "set": "st",
    "reply": "rp",
    "switch": "sw",
    "close": "cl",
    "list": "ls",
    "refresh": "rf",
    "system": "sys",
}


_ACTION_LONG = {v: k for k, v in _ACTION_SHORT.items()}


def _encode_callback_data(kind: str, action: str, item_id: str) -> str:
    long_data = f"{kind}:{action}:{item_id}"
    if len(long_data.encode("utf-8")) <= 64:
        return long_data

    short_k = _KIND_SHORT.get(kind, kind[:1])
    short_a = _ACTION_SHORT.get(action, action[:3])
    short_data = f"{short_k}:{short_a}:{item_id}"
    if len(short_data.encode("utf-8")) <= 64:
        return short_data

    digest = hashlib.sha1(item_id.encode("utf-8")).hexdigest()[:12]
    ref_token = f"ref_{digest}"
    with _CALLBACK_REF_LOCK:
        if len(_CALLBACK_REF_MAP) >= _CALLBACK_REF_MAX:
            oldest_key = next(iter(_CALLBACK_REF_MAP))
            _CALLBACK_REF_MAP.pop(oldest_key, None)
        _CALLBACK_REF_MAP[ref_token] = item_id
    return f"{short_k}:{short_a}:{ref_token}"


def _decode_callback_data(callback_data: str) -> Tuple[str, str, str, Optional[str]]:
    """Decode `kind:action:item_id` or `kind:set_course:course:item_id` safely."""
    parts = str(callback_data or "").split(":", 3)
    if len(parts) < 3:
        raise ValueError(f"Invalid callback_data format: {callback_data!r}")
    raw_kind = parts[0].strip().lower()
    raw_action = parts[1].strip().lower()
    kind = _KIND_ALIASES.get(raw_kind, raw_kind)
    action = _ACTION_LONG.get(raw_action, raw_action)

    course: Optional[str] = None
    if action in ("set_course", "set_type") and len(parts) == 4:
        course = parts[2].strip()
        raw_item = parts[3].strip()
    else:
        raw_item = ":".join(parts[2:]).strip()

    if raw_item.startswith("ref_"):
        with _CALLBACK_REF_LOCK:
            resolved = _CALLBACK_REF_MAP.get(raw_item, raw_item)
        item_id = resolved
    else:
        item_id = raw_item
    return kind, action, item_id, course

"""Per-chat conversation memory (last course, reply, files)."""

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

_CHAT_MEMORY_LOCK = threading.Lock()


# Survives restarts for 12 h; /temizle clears it.
_CHAT_MEMORY: Dict[str, Dict[str, Any]] = PersistentDict("telegram-state/chat-memory.json", ttl_sec=12 * 3600, max_items=64)


def _clear_chat_memory(chat_key: Any) -> None:
    k = str(chat_key or "default")
    with _CHAT_MEMORY_LOCK:
        _CHAT_MEMORY.pop(k, None)


def _get_chat_memory(chat_key: Any) -> Dict[str, Any]:
    k = str(chat_key or "default")
    with _CHAT_MEMORY_LOCK:
        mem = _CHAT_MEMORY.get(k)
        return dict(mem) if isinstance(mem, dict) else {
            "last_course": "",
            "last_files": [],
            "recent_turns": [],
            "conversation_id": "",
            "last_reply": "",
            "last_media_files": [],
        }


def _update_chat_memory(
    chat_key: Any,
    *,
    course: str = "",
    clear_course: bool = False,
    files: Optional[Sequence[str]] = None,
    user_text: str = "",
    inbox_token: Optional[str] = None,
    inbox_file_name: Optional[str] = None,
    conversation_id: Optional[str] = None,
    last_reply: Optional[str] = None,
    last_media_files: Optional[Sequence[str]] = None,
) -> None:
    k = str(chat_key or "default")
    with _CHAT_MEMORY_LOCK:
        cur = _CHAT_MEMORY.get(k)
        if not isinstance(cur, dict):
            cur = {
                "last_course": "",
                "last_files": [],
                "recent_turns": [],
                "last_inbox_token": "",
                "last_inbox_name": "",
                "conversation_id": "",
                "last_reply": "",
                "last_media_files": [],
            }
        if clear_course:
            cur["last_course"] = ""
        elif course:
            cur["last_course"] = course
        if files:
            cur["last_files"] = list(files)[:5]
        if inbox_token is not None:
            cur["last_inbox_token"] = inbox_token
        if inbox_file_name is not None:
            cur["last_inbox_name"] = inbox_file_name
        if conversation_id is not None:
            cur["conversation_id"] = conversation_id
        if last_reply is not None:
            cur["last_reply"] = str(last_reply)[:6000]
        if last_media_files is not None:
            cur["last_media_files"] = list(last_media_files)[:6]
        if user_text and user_text.strip():
            turns = list(cur.get("recent_turns") or [])
            turns.append(user_text.strip()[:300])
            cur["recent_turns"] = turns[-4:]
        _CHAT_MEMORY[k] = cur

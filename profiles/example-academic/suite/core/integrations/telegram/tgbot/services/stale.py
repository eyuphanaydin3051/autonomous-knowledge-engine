"""Commands that arrived while the computer slept: retry card instead of running."""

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
    _STALE_ACTION_LOCK,
    _STALE_ACTION_MAP,
)

logger = logging.getLogger("ake.telegram.router")

def _format_wake_prefix(msg_dt: Optional[datetime]) -> str:
    if msg_dt is None:
        return "☀️ Bilgisayar uyandı; bekleyen komutunuz işlendi.\n\n"
    try:
        local_dt = msg_dt.astimezone() if msg_dt.tzinfo is not None else msg_dt
        hhmm = local_dt.strftime("%H:%M")
    except Exception:
        hhmm = "??:??"
    return f"☀️ Bilgisayar uyandı; saat {hhmm}'te gönderdiğiniz komut işlendi.\n\n"


def _register_stale_action(action_spec: Dict[str, Any]) -> Tuple[str, List[List[Dict[str, str]]]]:
    token = uuid.uuid4().hex[:10]
    with _STALE_ACTION_LOCK:
        if len(_STALE_ACTION_MAP) >= 128:
            oldest = next(iter(_STALE_ACTION_MAP))
            _STALE_ACTION_MAP.pop(oldest, None)
        _STALE_ACTION_MAP[token] = dict(action_spec)
    buttons = [
        [
            {"text": "🔄 Şimdi Çalıştır", "callback_data": f"sl:rn:{token}"},
            {"text": "❌ İptal", "callback_data": f"sl:cn:{token}"},
        ]
    ]
    return token, buttons

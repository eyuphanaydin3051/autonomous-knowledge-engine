"""/iptal menu: pending files, queue items, running jobs."""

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

from tgbot.state.memory import (  # noqa: F401
    _get_chat_memory,
    _update_chat_memory,
)
from tgbot.services.runners import (  # noqa: F401
    _bot_child_model_pids,
)
from tgbot.services.panel_client import (  # noqa: F401
    _http_json,
    _read_local_lock,
)
from tgbot.services.config import (  # noqa: F401
    _read_json_safe,
)
from tgbot.domain.callbacks import (  # noqa: F401
    _encode_callback_data,
)
from tgbot.services.files import (  # noqa: F401
    cancel_telegram_inbox_file,
)

logger = logging.getLogger("ake.telegram.router")

def _build_cancel_menu(
    *,
    query_hint: str,
    user_id: Any,
    chat_id: Any,
    dashboard_url: str,
    state_dir: Optional[Path],
    workspace_root: Optional[Path],
    wake_prefix: str = "",
    timeout: int = 8,
) -> Dict[str, Any]:
    """Cancel pending inbox file immediately and show 1-click cancel buttons for queue & active run."""
    lines: List[str] = []
    buttons: List[List[Dict[str, str]]] = []
    mem = _get_chat_memory(chat_id or user_id)

    # 1) Immediately cancel any pending Telegram inbox file (stops 2-min auto-queue!)
    pending_tok = str(mem.get("last_inbox_token") or "").strip()
    if pending_tok:
        cancelled_ok, cancelled_name = cancel_telegram_inbox_file(workspace_root, pending_tok)
        _update_chat_memory(chat_id or user_id, inbox_token="", inbox_file_name="")
        if cancelled_ok:
            lines.append(f"✅ Bekleyen dosya alımı iptal edildi ve silindi: {cancelled_name} (kuyruğa alınmayacak).")

    # 2) Check queue items (dashboard or local fallback)
    ok_q, _c, d_q, _e = _http_json("GET", f"{dashboard_url}/api/queue", timeout=timeout)
    q_items: List[Dict[str, Any]] = []
    if ok_q and isinstance(d_q, dict) and isinstance(d_q.get("queue"), list):
        q_items = [x for x in d_q["queue"] if isinstance(x, dict)]
    elif state_dir is not None:
        raw_q = _read_json_safe(state_dir / "oncelik-kuyrugu.json", [])
        if isinstance(raw_q, list):
            q_items = [x for x in raw_q if isinstance(x, dict)]

    hint_low = query_hint.lower().strip()
    if q_items:
        # Prioritize items matching query_hint if user named a specific file
        ordered_q = sorted(
            q_items,
            key=lambda x: 0 if (hint_low and str(x.get("FileName") or "").lower() in hint_low) else 1,
        )
        lines.append(f"\n📋 Kuyruktaki Öğeler ({len(ordered_q)}) — çıkarmak için dokunun:")
        for item in ordered_q[:5]:
            c = str(item.get("Course") or "").strip()
            fn = str(item.get("FileName") or "").strip()
            if fn:
                lines.append(f"• {c}/{fn}")
                buttons.append(
                    [
                        {
                            "text": f"🗑️ Kuyruktan Çıkar: {fn[:28]}",
                            "callback_data": _encode_callback_data("queue", "remove", f"{c}|{fn}"),
                        }
                    ]
                )

    # 3) Check if an active process is running
    ok_s, _cs, d_s, _es = _http_json("GET", f"{dashboard_url}/api/status", timeout=timeout)
    lock_active = False
    lock_pid = None
    if ok_s and isinstance(d_s, dict) and isinstance(d_s.get("lock"), dict):
        lock_active = bool(d_s["lock"].get("active") and d_s["lock"].get("alive", True))
        lock_pid = d_s["lock"].get("pid")
    elif state_dir is not None:
        lk = _read_local_lock(state_dir)
        lock_active = bool(lk.get("active"))
        lock_pid = lk.get("pid")

    if lock_active:
        lines.append(f"\n⚙️ Aktif çalışan izleyici süreci mevcut (PID: {lock_pid or '?'}).")
        buttons.append([{"text": "⏹️ Aktif İşlemi Durdur", "callback_data": "sy:stp:active"}])

    # 4) Model jobs run by the bot itself (chat, /gelistir, Telegram agent) — TG-028
    bot_jobs = _bot_child_model_pids()
    if bot_jobs:
        lines.append(f"\n🤖 Botun çalıştırdığı model işi: {len(bot_jobs)} (PID: {', '.join(map(str, bot_jobs))}).")
        buttons.append([{"text": "⏹️ Bot İşini Durdur", "callback_data": "sy:stp:bot"}])

    if not lines:
        lines.append("ℹ️ İptal edilecek bekleyen dosya, kuyruk öğesi veya aktif işlem bulunmuyor.")

    txt = wake_prefix + "\n".join(lines)
    return {
        "ok": True,
        "command": "iptal",
        "tokens_used": 0,
        "buttons": buttons or None,
        "text": txt,
        "message": txt,
    }

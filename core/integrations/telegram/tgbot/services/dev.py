"""Development/maintenance sessions: model chain, start card, session list."""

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
    _PENDING_DISPATCH_LOCK,
    _PENDING_DISPATCH_MAP,
)
from tgbot.state.memory import (  # noqa: F401
    _update_chat_memory,
)
from tgbot.state.chat_model import (  # noqa: F401
    _get_selected_chat_model,
)
from tgbot.services.runners import (  # noqa: F401
    _run_light_model_chain,
    _with_model_fallback_note,
)
from tgbot.services.config import (  # noqa: F401
    CORE_ROOT,
)
from tgbot.domain.models import (  # noqa: F401
    _dev_model_chain,
    _short_model_badge,
)
from tgbot.domain.intents import (  # noqa: F401
    _dev_session_kind,
)

logger = logging.getLogger("ake.telegram.router")

def _dev_turn_chain(state_p: Optional[Path], sess: Optional[Dict[str, Any]], fallback: str = "") -> List[str]:
    """Model chain for a dev-session turn: the user's current /model choice wins over the
    model stored on the session (TG-027); the stored model is used only when nothing is selected."""
    selected = ""
    if state_p is not None:
        try:
            selected = str(_get_selected_chat_model(state_p, fallback_default="") or "").strip()
        except Exception:
            selected = ""
    stored = str((sess or {}).get("model") or "").strip()
    return _dev_model_chain(selected or stored or fallback)


# Plain (non-reply) messages go to the pinned dev session only while it is fresh (TG-027).
_DEV_SESSION_IMPLICIT_MAX_IDLE_SEC = 6 * 3600


def _dev_session_is_fresh(sess: Optional[Dict[str, Any]]) -> bool:
    if not isinstance(sess, dict):
        return False
    raw = str(sess.get("updated_at") or sess.get("created_at") or "").strip()
    try:
        ts = datetime.fromisoformat(raw)
    except Exception:
        return False
    if ts.tzinfo is None:
        ts = ts.astimezone()
    return (datetime.now().astimezone() - ts).total_seconds() <= _DEV_SESSION_IMPLICIT_MAX_IDLE_SEC


def _start_dev_session(
    state_p: Path,
    ws_p: Path,
    chat_key: Any,
    req_text: str,
    *,
    kind: str = "gelistir",
    agy_exe_cfg: str = "auto",
    runner: Optional[Callable[[List[str]], Tuple[int, str, str]]] = None,
) -> Dict[str, Any]:
    """Open a pinned dev/maintenance session (no course) and run its first turn."""
    chain = _dev_model_chain(_get_selected_chat_model(state_p, fallback_default="gemini-4-neon-medium"))
    sess = dev_sessions.create_session(
        state_p,
        chat_id=chat_key,
        title=req_text,
        model=chain[0],
        kind=kind,
        pin=True,
    )
    res_dev = dev_sessions.run_dev_turn(
        state_dir=state_p,
        workspace_root=ws_p,
        engine_root=CORE_ROOT,
        session_id=sess["session_id"],
        user_message=req_text,
        model_chain=chain,
        agy_exe_cfg=agy_exe_cfg,
        run_chain_fn=_run_light_model_chain,
        runner=runner,
        timeout=900,
    )
    return _with_model_fallback_note(res_dev, chain[0])


def _build_system_task_card(user_text: str, *, chat_key: Any, reason_note: str = "") -> Dict[str, Any]:
    """Approval card for automation-system work: dev session without a course, or re-route as a course job."""
    token = uuid.uuid4().hex[:10]
    kind = _dev_session_kind(user_text)
    spec = {
        "course": "",
        "skill": "",
        "model": "",
        "targetFiles": [],
        "prompt": user_text.strip(),
        "userText": user_text.strip(),
        "devKind": kind,
        "notifyTelegram": True,
        "source": "telegram",
    }
    with _PENDING_DISPATCH_LOCK:
        if len(_PENDING_DISPATCH_MAP) >= 128:
            _PENDING_DISPATCH_MAP.pop(next(iter(_PENDING_DISPATCH_MAP)), None)
        _PENDING_DISPATCH_MAP[token] = spec
    title = "Bakım" if kind == "bakim" else "Geliştirme"
    text = (
        f"🛠️ Sistem {title} Görevi Algılandı (ders yok):\n"
        f"• Görev: {user_text.strip()[:280]}\n"
        "• Kapsam: otomasyon sistemi (bot, izleyici, zamanlayıcı, panel); ders klasörüne iş açılmaz.\n"
        f"• Beceriler: akademik-izleyici-bakim / telegram-bot-bakim{reason_note}\n\n"
        f"Onaylarsanız /{kind} oturumu açılır (tam yetkili, sonuç buraya gelir). Bu aslında bir ders işiyse '📂 Ders Görevi' seçin."
    )
    buttons = [
        [{"text": f"🛠️ {title} Oturumu Başlat", "callback_data": f"dp:sys:{token}"}],
        [
            {"text": "📂 Ders Görevi", "callback_data": f"dp:crs:{token}"},
            {"text": "❌ İptal", "callback_data": f"dp:cn:{token}"},
        ],
    ]
    _update_chat_memory(chat_key, user_text=user_text.strip())
    return {
        "ok": True,
        "mode": "system_task_proposal",
        "intent": "system_task",
        "requires_approval": True,
        "dispatch_token": token,
        "spec": spec,
        "buttons": buttons,
        "text": text,
        "message": text,
    }


def _clean_one_line(text: str, limit: int) -> str:
    s = re.sub(r"[*`#]+", "", str(text or ""))
    s = re.sub(r"\s+", " ", s).strip()
    if len(s) <= limit:
        return s
    cut = s[: max(10, limit - 1)].rstrip()
    if " " in cut and len(cut) > 25:
        cut = cut.rsplit(" ", 1)[0].rstrip(" ,;:-")
    return cut + "…"


def _format_short_dur(sec: Any) -> str:
    try:
        val = int(round(float(sec)))
    except Exception:
        return ""
    if val <= 0:
        return ""
    if val < 60:
        return f"{val}sn"
    mins, rem = divmod(val, 60)
    return f"{mins}dk {rem}sn" if rem else f"{mins}dk"


def _parse_agent_target(target: str) -> Tuple[str, str, str]:
    """Split `Telegram Ajan (XX_101): <desc>` into (course, kind_label, clean_desc)."""
    raw = str(target or "").strip()
    m = re.match(r"^Telegram\s+(PDF Denetim|Ajan)\s*\(([^)]+)\)\s*:\s*(.*)$", raw, flags=re.IGNORECASE)
    if m:
        return m.group(2).strip(), m.group(1).strip(), m.group(3).strip()
    m_course = re.search(r"\b([A-Z]{2,4}[_\s]\d{3})\b", raw)
    course = m_course.group(1).replace(" ", "_") if m_course else ""
    if "terminoloji" in raw.lower():
        return course, "Terminoloji", raw
    if "denetim" in raw.lower() or "audit" in raw.lower():
        return course, "Denetim", raw
    return course, "Ajan", raw or "(Başlıksız)"


def _short_agent_btn_label(idx: int, target: str, is_active: bool) -> str:
    prefix = "📌" if is_active else "▶️"
    course, kind_lbl, desc = _parse_agent_target(target)
    if kind_lbl == "PDF Denetim" and course:
        tag = f"PDF {course}"
    elif course:
        tag = course
    elif kind_lbl == "Terminoloji":
        tag = "Terminoloji"
    else:
        tag = (desc or "Ajan")[:12].strip()
    return f"{prefix} A{idx} · {tag}"[:26]


def _render_sessions_text(
    dev_items: List[Dict[str, Any]],
    active_sid: str,
    agent_items: List[Dict[str, Any]],
    active_agent_cid: str,
    *,
    header_note: str = "",
    desc_lim: int = 115,
    sum_lim: int = 115,
    include_summaries: bool = True,
) -> str:
    lines: List[str] = []
    if header_note:
        lines.append(header_note)
        lines.append("")

    status_emoji = {
        "WAITING_USER": "❓ Cevap Bekliyor",
        "RUNNING": "⏳ Çalışıyor",
        "OPEN": "🟢 Açık",
        "DONE": "✅ Kapalı",
    }

    # --- Section 1: Last 5 Dev/Maintenance Sessions ---
    lines.append("🛠️ Geliştirme & Bakım Oturumları (Son 5):")
    if not dev_items:
        lines.append("  (Kayıt yok — /gelistir <talep> ile açabilirsiniz)")
    else:
        for idx, it in enumerate(dev_items, start=1):
            sid = it["session_id"]
            is_act = sid == active_sid
            pin_mark = " 📌 AKTİF" if is_act else ""
            st_val = str(it.get("status") or "OPEN")
            st_lbl = status_emoji.get(st_val, "🟢 Açık")
            upd_raw = str(it.get("updated_at") or it.get("created_at") or "").strip()
            upd_short = upd_raw[5:16].replace("T", " ") if len(upd_raw) >= 16 else upd_raw
            mdl_short = _short_model_badge(str(it.get("model") or ""))
            turns = it.get("turns", 0)
            req_full = str(it.get("last_user_text") or it.get("title") or "").strip()
            req_clean = _clean_one_line(req_full, desc_lim)
            lines.append(f"G{idx}. [{sid}]{pin_mark} · {st_lbl} · {upd_short} · {mdl_short} · Tur: {turns}")
            lines.append(f"   📝 Talep: {req_clean or '(Belirtilmemiş)'}")
            if include_summaries:
                ag_sum = str(it.get("last_agent_summary") or "").strip()
                if ag_sum:
                    lines.append(f"   💡 Sonuç: {_clean_one_line(ag_sum, sum_lim)}")

    lines.append("")

    # --- Section 2: Last 10 Agent Sessions ---
    lines.append("🤖 Ajan Oturumları (Son 10):")
    if not agent_items:
        lines.append("  (Kayıtlı ajan oturumu yok)")
    else:
        for idx, ag in enumerate(agent_items, start=1):
            cid = str(ag.get("conversation_id") or "").strip()
            is_act = bool(active_agent_cid and cid == active_agent_cid)
            pin_mark = " 📌 AKTİF" if is_act else ""
            ec = ag.get("exit_code")
            ec_icon = "✅" if (ec is None or ec == 0) else "❌"
            course, kind_lbl, desc = _parse_agent_target(str(ag.get("target") or ""))
            ts_raw = str(ag.get("timestamp") or "").strip()
            ts_short = ts_raw[5:16] if len(ts_raw) >= 16 else ts_raw
            mdl_short = _short_model_badge(str(ag.get("model") or ""))
            dur_short = _format_short_dur(ag.get("duration_sec"))

            meta_parts = [ec_icon]
            if course:
                meta_parts.append(course)
            meta_parts.append(kind_lbl)
            if ts_short:
                meta_parts.append(ts_short)
            if mdl_short and mdl_short != "—":
                meta_parts.append(mdl_short)
            if dur_short:
                meta_parts.append(dur_short)

            lines.append(f"A{idx}. [{cid[:8]}]{pin_mark} · " + " · ".join(meta_parts))
            lines.append(f"   📝 Görev: {_clean_one_line(desc, desc_lim)}")
            if include_summaries:
                ag_sum = str(ag.get("summary") or "").strip()
                if ag_sum:
                    lines.append(f"   💡 Sonuç: {_clean_one_line(ag_sum, sum_lim)}")
                ag_files = ag.get("files") or []
                if ag_files:
                    lines.append(f"   📄 Dosya: {', '.join(ag_files[:2])}")

    lines.append("\n💡 Bir oturuma bastığınızda kapalı olsa bile yeniden aktif edilir; sonraki mesajlarınız doğrudan o konuşmaya devam eder. Normal sohbete dönmek için /bitir yazın.")
    return "\n".join(lines)


def _build_dev_sessions_list_response(
    state_dir: Optional[Union[str, Path]],
    chat_key: Any,
    *,
    wake_prefix: str = "",
    header_note: str = "",
    edit_message: bool = False,
) -> Dict[str, Any]:
    if state_dir is None:
        return {"ok": False, "text": "⚠️ state_dir bulunamadı.", "message": "state_dir missing"}
    dev_items, active_sid = dev_sessions.list_sessions(state_dir, chat_key, limit=5)
    agent_items = dev_sessions.list_agent_sessions(state_dir, limit=10)
    active_agent = dev_sessions.get_active_agent_session(state_dir, chat_key)
    active_agent_cid = str((active_agent or {}).get("conversation_id") or "").strip()

    if not dev_items and not agent_items:
        lines: List[str] = []
        if header_note:
            lines.append(header_note)
            lines.append("")
        lines.append("📋 Kayıtlı geliştirme veya ajan oturumu bulunamadı.")
        lines.append("Yeni başlatmak için: /gelistir <talep> veya /ajan <görev>")
        txt = wake_prefix + "\n".join(lines)
        return {
            "ok": True,
            "command": "oturumlar",
            "tokens_used": 0,
            "edit_message": edit_message,
            "text": txt,
            "message": txt,
        }

    buttons: List[List[Dict[str, str]]] = []
    for idx, it in enumerate(dev_items, start=1):
        sid = it["session_id"]
        st_val = str(it.get("status") or "OPEN")
        if st_val != "DONE":
            buttons.append(
                [
                    {"text": f"▶️ G{idx} · Devam ({sid})", "callback_data": f"dv:sw:{sid}"},
                    {"text": "✅ Kapat", "callback_data": f"dv:cl:{sid}"},
                ]
            )
        else:
            buttons.append(
                [
                    {"text": f"🔄 G{idx} · Yeniden Aç ({sid})", "callback_data": f"dv:sw:{sid}"},
                ]
            )

    ag_row: List[Dict[str, str]] = []
    for idx, ag in enumerate(agent_items, start=1):
        cid = str(ag.get("conversation_id") or "").strip()
        is_act = bool(active_agent_cid and cid == active_agent_cid)
        ag_row.append(
            {
                "text": _short_agent_btn_label(idx, str(ag.get("target") or ""), is_act),
                "callback_data": f"dv:ag:{cid}",
            }
        )
        if len(ag_row) == 2:
            buttons.append(ag_row)
            ag_row = []
    if ag_row:
        buttons.append(ag_row)

    ctrl_row: List[Dict[str, str]] = []
    if active_sid or active_agent_cid:
        ctrl_row.append({"text": "✅ Aktif Oturumu Kapat (/bitir)", "callback_data": "dv:cl:_active"})
    ctrl_row.append({"text": "🔄 Yenile", "callback_data": "dv:rf:all"})
    buttons.append(ctrl_row)

    # Fit cleanly inside Telegram's 4096-char single-message limit while maximizing detail
    body = _render_sessions_text(
        dev_items, active_sid, agent_items, active_agent_cid,
        header_note=header_note, desc_lim=125, sum_lim=120, include_summaries=True,
    )
    if len(wake_prefix) + len(body) > 3950:
        body = _render_sessions_text(
            dev_items, active_sid, agent_items, active_agent_cid,
            header_note=header_note, desc_lim=95, sum_lim=85, include_summaries=True,
        )
    if len(wake_prefix) + len(body) > 3950:
        body = _render_sessions_text(
            dev_items, active_sid, agent_items, active_agent_cid,
            header_note=header_note, desc_lim=110, sum_lim=0, include_summaries=False,
        )

    txt = wake_prefix + body
    return {
        "ok": True,
        "command": "oturumlar",
        "tokens_used": 0,
        "edit_message": edit_message,
        "buttons": buttons or None,
        "text": txt,
        "message": txt,
    }

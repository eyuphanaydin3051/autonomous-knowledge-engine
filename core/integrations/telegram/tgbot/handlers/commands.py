"""Slash commands: one registered function per command (copied verbatim from the old
`handle_command` if-chain). `handle_command` keeps the shared gate (auth, stale guard)."""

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
from tgbot.handlers.chat import (  # noqa: E402,F401
    handle_file_message,
    handle_health_chat,
)

import dev_sessions  # type: ignore  # noqa: F401

from tgbot.domain.callbacks import (  # noqa: F401
    _encode_callback_data,
)
from tgbot.domain.models import (  # noqa: F401
    _match_model_preset_query,
)
from tgbot.services.config import (  # noqa: F401
    _log_unauthorized,
    _profile_courses,
    _read_json_safe,
    _read_text_safe,
    is_authorized_user,
    is_stale_command,
)
from tgbot.services.dev import (  # noqa: F401
    _build_dev_sessions_list_response,
    _start_dev_session,
)
from tgbot.services.dispatch import (  # noqa: F401
    _build_agent_dispatch_card,
    _local_search_workspace_files,
)
from tgbot.services.menus import (  # noqa: F401
    _build_cancel_menu,
)
from tgbot.services.panel_client import (  # noqa: F401
    _fetch_courses,
    _http_json,
    _normalize_dashboard_url,
    _read_local_lock,
    _read_local_quarantine,
    _read_local_quota,
    _read_local_reviews,
    _read_local_staging_pending,
)
from tgbot.services.stale import (  # noqa: F401
    _format_wake_prefix,
    _register_stale_action,
)
from tgbot.services.usage import (  # noqa: F401
    fetch_agy_usage,
)
from tgbot.services.views import (  # noqa: F401
    COMMAND_CATALOG_TEXT,
    _build_model_picker_response,
    _claude_side_status,
    _format_durum,
    _format_kuyruk,
    _format_onaylar,
    _format_son,
    _handle_usage_command,
)
from tgbot.state.chat_model import (  # noqa: F401
    _set_selected_chat_model,
)
from tgbot.state.memory import (  # noqa: F401
    _clear_chat_memory,
)
from tgbot.services.config import DEFAULT_STALE_MINUTES  # noqa: F401
from tgbot.handlers.registry import COMMANDS, FALLTHROUGH, CommandContext, command  # noqa: F401

logger = logging.getLogger("ake.telegram.router")

EXEMPT_STALE_COMMANDS = frozenset(
    {
        "durum",
        "status",
        "kota",
        "usage",
        "limit",
        "son",
        "kuyruk",
        "onaylar",
        "ara",
        "takvim",
        "paket",
        "denetim",
        "iptal",
        "durdur",
        "temizle",
        "sifirla",
        "reset",
        "model",
        "oturumlar",
        "bitir",
        "start",
        "help",
    }
)


@command('start', 'help')
def _cmd_start(ctx: CommandContext) -> Any:
    cmd_clean = ctx.cmd_clean
    wake_prefix = ctx.wake_prefix
    help_text = wake_prefix + COMMAND_CATALOG_TEXT
    return {
        "ok": True,
        "command": cmd_clean,
        "source": "local",
        "tokens_used": 0,
        "text": help_text,
        "message": help_text,
    }
    return FALLTHROUGH


@command('kota', 'usage', 'limit')
def _cmd_kota(ctx: CommandContext) -> Any:
    now_dt = ctx.now_dt
    state_p = ctx.state_p
    wake_prefix = ctx.wake_prefix
    return _handle_usage_command(state_dir=state_p, now_dt=now_dt, wake_prefix=wake_prefix)
    return FALLTHROUGH


@command('model')
def _cmd_model(ctx: CommandContext) -> Any:
    arg_list = ctx.arg_list
    state_p = ctx.state_p
    wake_prefix = ctx.wake_prefix
    arg_text = " ".join(arg_list).strip()
    if arg_text:
        matched = _match_model_preset_query(arg_text)
        if matched:
            mid, lbl = matched
            _set_selected_chat_model(state_p, mid)
            return _build_model_picker_response(
                state_p,
                wake_prefix=wake_prefix,
                status_note=f"✅ Model değiştirildi: {lbl}",
            )
        return _build_model_picker_response(
            state_p,
            wake_prefix=wake_prefix,
            status_note=f"⚠️ '{arg_text}' tanınmadı. Aşağıdan bir model seçin:",
        )
    return _build_model_picker_response(state_p, wake_prefix=wake_prefix)
    return FALLTHROUGH


@command('oturumlar')
def _cmd_oturumlar(ctx: CommandContext) -> Any:
    chat_id = ctx.chat_id
    state_p = ctx.state_p
    user_id = ctx.user_id
    wake_prefix = ctx.wake_prefix
    return _build_dev_sessions_list_response(state_p, chat_id or user_id, wake_prefix=wake_prefix)
    return FALLTHROUGH


@command('bitir')
def _cmd_bitir(ctx: CommandContext) -> Any:
    chat_id = ctx.chat_id
    state_p = ctx.state_p
    user_id = ctx.user_id
    wake_prefix = ctx.wake_prefix
    chat_k = chat_id or user_id
    closed_dev = dev_sessions.close_session(state_p, chat_k) if state_p else None
    closed_agent = dev_sessions.clear_active_agent_session(state_p, chat_k) if state_p else None
    closed_parts: List[str] = []
    if closed_dev:
        closed_parts.append(
            f"Geliştirme oturumu kapatıldı: [{closed_dev['session_id']}] {closed_dev.get('title', '')}"
        )
    if closed_agent:
        ag_cid = str(closed_agent.get("conversation_id") or "")[:8]
        ag_tgt = str(closed_agent.get("target") or "").strip()[:60]
        closed_parts.append(
            f"Ajan oturumu kapatıldı: [{ag_cid}] {ag_tgt}".strip()
        )
    if closed_parts:
        msg_txt = (
            f"{wake_prefix}✅ " + "\n✅ ".join(closed_parts) + "\n"
            "Normal ders asistanı moduna dönüldü."
        )
    else:
        msg_txt = f"{wake_prefix}ℹ️ Şu an aktif/sabitlenmiş bir geliştirme veya ajan oturumu yok."
    return {
        "ok": True,
        "command": "bitir",
        "tokens_used": 0,
        "text": msg_txt,
        "message": msg_txt,
    }
    return FALLTHROUGH


@command('gelistir', 'bakim')
def _cmd_gelistir(ctx: CommandContext) -> Any:
    arg_list = ctx.arg_list
    chat_id = ctx.chat_id
    cmd_clean = ctx.cmd_clean
    state_p = ctx.state_p
    user_id = ctx.user_id
    wake_prefix = ctx.wake_prefix
    ws_p = ctx.ws_p
    req_text = " ".join(arg_list).strip()
    if not req_text:
        return _build_dev_sessions_list_response(
            state_p,
            chat_id or user_id,
            wake_prefix=wake_prefix,
            header_note=f"🛠️ Kullanım: /{cmd_clean} <bakım veya geliştirme talebiniz>",
        )
    if state_p is None or ws_p is None:
        return {
            "ok": False,
            "command": cmd_clean,
            "text": "⚠️ Çalışma alanı veya state dizini bulunamadı.",
            "message": "State dir missing.",
        }
    res_dev = _start_dev_session(state_p, ws_p, chat_id or user_id, req_text, kind=cmd_clean)
    if wake_prefix and res_dev.get("text"):
        res_dev["text"] = wake_prefix + res_dev["text"]
    return res_dev
    return FALLTHROUGH


@command('iptal', 'durdur')
def _cmd_iptal(ctx: CommandContext) -> Any:
    arg_list = ctx.arg_list
    base_url = ctx.base_url
    chat_id = ctx.chat_id
    state_p = ctx.state_p
    timeout = ctx.timeout
    user_id = ctx.user_id
    wake_prefix = ctx.wake_prefix
    ws_p = ctx.ws_p
    return _build_cancel_menu(
        query_hint=" ".join(arg_list).strip(),
        user_id=user_id,
        chat_id=chat_id,
        dashboard_url=base_url,
        state_dir=state_p,
        workspace_root=ws_p,
        wake_prefix=wake_prefix,
        timeout=timeout,
    )
    return FALLTHROUGH


@command('temizle', 'sifirla', 'reset')
def _cmd_temizle(ctx: CommandContext) -> Any:
    chat_id = ctx.chat_id
    cmd_clean = ctx.cmd_clean
    user_id = ctx.user_id
    _clear_chat_memory(chat_id or user_id)
    clean_text = (
        "🧹 Sohbet geçmişi ve bot bağlam hafızası temizlendi.\n\n"
        + COMMAND_CATALOG_TEXT
    )
    return {
        "ok": True,
        "command": cmd_clean,
        "source": "local",
        "tokens_used": 0,
        "clear_chat": True,
        "text": clean_text,
        "message": clean_text,
    }
    return FALLTHROUGH


@command('ajan', 'devret')
def _cmd_ajan(ctx: CommandContext) -> Any:
    arg_list = ctx.arg_list
    base_url = ctx.base_url
    chat_id = ctx.chat_id
    cmd_clean = ctx.cmd_clean
    reply_to_text = ctx.reply_to_text
    user_id = ctx.user_id
    wake_prefix = ctx.wake_prefix
    ws_p = ctx.ws_p
    task_parts: List[str] = []
    arg_text = " ".join(arg_list).strip()
    if arg_text:
        task_parts.append(arg_text)
    if reply_to_text and str(reply_to_text).strip():
        task_parts.append(f"Yanıtlanan bağlam:\n{str(reply_to_text).strip()[:1200]}")
    full_task = "\n\n".join(task_parts).strip()
    if not full_task:
        usage = (
            "🤖 Ajan Görev Devri Kullanımı:\n"
            "• `/ajan <görev açıklaması>` (veya `/devret <görev>`)\n"
            "• Örnek: `/ajan <DERS> MT2 paketini syllabus ile karşılaştır`\n"
            "• İpucu: Önceki bir mesajı yanıtlayarak (Reply) sadece `/ajan` da yazabilirsiniz."
        )
        return {
            "ok": False,
            "command": cmd_clean,
            "tokens_used": 0,
            "text": usage,
            "message": usage,
        }
    courses = _fetch_courses(base_url, timeout=4) or _profile_courses()
    card = _build_agent_dispatch_card(
        full_task,
        courses=courses,
        dashboard_url=base_url,
        workspace_root=ws_p,
        chat_key=chat_id or user_id,
    )
    card["command"] = cmd_clean
    card["tokens_used"] = 0
    if wake_prefix:
        card["text"] = wake_prefix + card["text"]
    return card
    return FALLTHROUGH


@command('ara')
def _cmd_ara(ctx: CommandContext) -> Any:
    arg_list = ctx.arg_list
    base_url = ctx.base_url
    cmd_clean = ctx.cmd_clean
    timeout = ctx.timeout
    wake_prefix = ctx.wake_prefix
    ws_p = ctx.ws_p
    query_str = " ".join(arg_list).strip()
    if not query_str:
        usage = "🔍 Kullanım: `/ara <sorgu>` (ör. `/ara ileri yerine koyma` veya `/ara Rankine`)"
        return {"ok": False, "command": cmd_clean, "tokens_used": 0, "text": usage, "message": usage}
    qs = urllib.parse.urlencode({"q": query_str, "top": 5})
    ok, _code, data, err = _http_json("GET", f"{base_url}/api/search?{qs}", timeout=timeout)
    hits: List[Dict[str, Any]] = []
    source_lbl = "dashboard"
    if ok and isinstance(data, dict):
        hits = data.get("results") or data.get("hits") or data.get("items") or []
    elif ws_p is not None:
        source_lbl = "local_fallback"
        hits = _local_search_workspace_files(ws_p, query_str, limit=5)

    if not hits:
        txt = wake_prefix + f"🔍 '{query_str}' için notlarda eşleşme bulunamadı."
        return {"ok": True, "command": cmd_clean, "source": source_lbl, "tokens_used": 0, "data": {"results": []}, "text": txt, "message": txt}

    lines = [f"{wake_prefix}🔍 FTS5 Arama Sonuçları: \"{query_str}\" ({len(hits)} sonuç)"]
    for idx, h in enumerate(hits[:5], start=1):
        if not isinstance(h, dict):
            continue
        fname = str(h.get("fileName") or h.get("title") or h.get("relPath") or h.get("path") or "?").strip()
        course = str(h.get("course") or "").strip()
        snippet = str(h.get("snippet") or h.get("excerpt") or h.get("content") or "").strip()
        snippet = re.sub(r"<[^>]+>", "", snippet)
        snippet = re.sub(r"\s+", " ", snippet)[:220]
        c_tag = f"[{course}] " if course else ""
        lines.append(f"\n{idx}. {c_tag}{fname}\n   {snippet}")
    txt = "\n".join(lines)
    return {"ok": True, "command": cmd_clean, "source": source_lbl, "tokens_used": 0, "data": {"results": hits[:5]}, "text": txt, "message": txt}
    return FALLTHROUGH


@command('takvim')
def _cmd_takvim(ctx: CommandContext) -> Any:
    base_url = ctx.base_url
    cmd_clean = ctx.cmd_clean
    state_p = ctx.state_p
    timeout = ctx.timeout
    wake_prefix = ctx.wake_prefix
    ok, _code, data, _err = _http_json("GET", f"{base_url}/api/deadlines", timeout=timeout)
    items: List[Dict[str, Any]] = []
    source_lbl = "dashboard"
    if ok and isinstance(data, dict):
        items = data.get("deadlines") or data.get("items") or []
    elif state_p is not None:
        source_lbl = "local_fallback"
        raw_dl = _read_json_safe(state_p / "deadlines.json", [])
        if isinstance(raw_dl, dict):
            items = raw_dl.get("deadlines") or raw_dl.get("items") or []
        elif isinstance(raw_dl, list):
            items = raw_dl

    if not items:
        txt = wake_prefix + "📅 Yaklaşan teslim kaydı bulunamadı."
        return {"ok": True, "command": cmd_clean, "source": source_lbl, "tokens_used": 0, "data": {"deadlines": []}, "text": txt, "message": txt}

    lines = [f"{wake_prefix}📅 Yaklaşan Teslimler ({len(items)} kayıt):"]
    for it in items[:10]:
        if not isinstance(it, dict):
            continue
        c = str(it.get("course") or "Genel").strip()
        title = str(it.get("title") or it.get("name") or "?").strip()
        due = str(it.get("due") or it.get("dueDate") or it.get("date") or "?").strip()
        status = str(it.get("status") or "").strip()
        st_tag = f" ({status})" if status else ""
        lines.append(f"• [{c}] {title} — {due}{st_tag}")
    txt = "\n".join(lines)
    return {"ok": True, "command": cmd_clean, "source": source_lbl, "tokens_used": 0, "data": {"deadlines": items[:10]}, "text": txt, "message": txt}
    return FALLTHROUGH


@command('paket')
def _cmd_paket(ctx: CommandContext) -> Any:
    arg_list = ctx.arg_list
    base_url = ctx.base_url
    cmd_clean = ctx.cmd_clean
    timeout = ctx.timeout
    wake_prefix = ctx.wake_prefix
    course_arg = arg_list[0] if arg_list else ""
    qs = urllib.parse.urlencode({"course": course_arg}) if course_arg else ""
    url = f"{base_url}/api/exam-packs" + (f"?{qs}" if qs else "")
    ok, _code, data, _err = _http_json("GET", url, timeout=timeout)
    packs: List[Dict[str, Any]] = []
    if ok and isinstance(data, dict):
        packs = data.get("packs") or []
    if not packs:
        txt = wake_prefix + (
            f"📦 {course_arg or 'Tüm dersler'} için mevcut sınav paketi planı bulunamadı."
        )
        return {"ok": True, "command": cmd_clean, "tokens_used": 0, "data": {"packs": []}, "text": txt, "message": txt}

    lines = [f"{wake_prefix}📦 Sınav Paketleri ({len(packs)} plan):"]
    buttons: List[List[Dict[str, str]]] = []
    for idx, pk in enumerate(packs[:6], start=1):
        c = str(pk.get("course") or "?")
        name = str(pk.get("name") or "?")
        plan_rel = str(pk.get("planRelPath") or "")
        chk = pk.get("checkedSections", 0)
        has_pdf = "✅ PDF Hazır" if pk.get("hasPdf") else "⏳ Derlenmemiş"
        lines.append(f"{idx}. [{c}] {name} (✓ {chk} bölüm, {has_pdf})")
        if plan_rel:
            buttons.append(
                [
                    {
                        "text": f"🔨 Derle & Gönder: {c} / {name[:24]}",
                        "callback_data": _encode_callback_data("pack", "build", plan_rel),
                    }
                ]
            )
    txt = "\n".join(lines)
    return {
        "ok": True,
        "command": cmd_clean,
        "source": "dashboard",
        "tokens_used": 0,
        "data": {"packs": packs[:6]},
        "buttons": buttons or None,
        "text": txt,
        "message": txt,
    }
    return FALLTHROUGH


@command('denetim')
def _cmd_denetim(ctx: CommandContext) -> Any:
    arg_list = ctx.arg_list
    base_url = ctx.base_url
    cmd_clean = ctx.cmd_clean
    timeout = ctx.timeout
    wake_prefix = ctx.wake_prefix
    course_arg = arg_list[0] if arg_list else ""
    params: Dict[str, str] = {"status": "unaudited"}
    if course_arg:
        params["course"] = course_arg
    qs = urllib.parse.urlencode(params)
    ok, _code, data, _err = _http_json("GET", f"{base_url}/api/audit/files?{qs}", timeout=timeout)
    if not ok or not isinstance(data, dict):
        txt = wake_prefix + "⚠️ Denetim listesi alınamadı (Dashboard paneli çevrimdışı olabilir)."
        return {"ok": False, "command": cmd_clean, "tokens_used": 0, "text": txt, "message": txt}

    summary = data.get("summary") or {}
    files = data.get("files") or []
    lines = [
        f"{wake_prefix}🔍 Gece Denetimi (DailyAudit) Özeti:",
        f"• Toplam: {summary.get('total', 0)} | ✅ Denetlendi: {summary.get('audited', 0)} | ⏳ Bekliyor: {summary.get('pending', 0)} | 🔄 Değişti: {summary.get('modified', 0)} | 🌙 Geceye Seçili: {summary.get('forced', 0)}",
    ]
    buttons = []
    if files:
        lines.append("\nDenetlenmemiş / Değişmiş Dosyalar (ilk 5):")
        for f in files[:5]:
            rel = str(f.get("relPath") or "")
            fname = str(f.get("fileName") or rel)
            c = str(f.get("course") or "")
            st = "🔄 Değişti" if f.get("status") == "modified_needs_reaudit" else "⏳ Bekliyor"
            force_tag = " [🌙 Seçili]" if f.get("forceNextAudit") else ""
            lines.append(f"• [{c}] {fname} ({st}){force_tag}")
            if rel:
                buttons.append(
                    [
                        {
                            "text": f"🌙 Geceye Ekle: {fname[:26]}",
                            "callback_data": _encode_callback_data("audit", "add", rel),
                        },
                        {
                            "text": "▶️ Şimdi Denetle",
                            "callback_data": _encode_callback_data("audit", "run", rel),
                        },
                    ]
                )
    else:
        lines.append("\n✅ Denetlenmemiş veya değişmiş dosya bulunmuyor.")
    txt = "\n".join(lines)
    return {
        "ok": True,
        "command": cmd_clean,
        "source": "dashboard",
        "tokens_used": 0,
        "data": data,
        "buttons": buttons or None,
        "text": txt,
        "message": txt,
    }
    return FALLTHROUGH


@command('geri_al')
def _cmd_geri_al(ctx: CommandContext) -> Any:
    base_url = ctx.base_url
    cmd_clean = ctx.cmd_clean
    timeout = ctx.timeout
    wake_prefix = ctx.wake_prefix
    ok, _code, data, _err = _http_json("GET", f"{base_url}/api/git/log?limit=5", timeout=timeout)
    commits: List[Dict[str, Any]] = []
    if ok and isinstance(data, dict):
        commits = data.get("commits") or data.get("items") or []
    if not commits:
        txt = wake_prefix + "🕰️ Git snapshot geçmişi bulunamadı veya panel çevrimdışı."
        return {"ok": False, "command": cmd_clean, "tokens_used": 0, "text": txt, "message": txt}

    lines = [f"{wake_prefix}🕰️ Son 5 Git Snapshot Oturumu (Tek Tıkla Geri Al):"]
    buttons = []
    for idx, cm in enumerate(commits[:5], start=1):
        if not isinstance(cm, dict):
            continue
        chash = str(cm.get("hash") or cm.get("shortHash") or "").strip()
        short_h = chash[:8]
        msg_c = str(cm.get("message") or cm.get("subject") or "?").strip()
        dt_c = str(cm.get("date") or cm.get("relativeDate") or "").strip()
        lines.append(f"{idx}. `{short_h}` — {msg_c[:70]}" + (f" ({dt_c})" if dt_c else ""))
        if chash:
            buttons.append(
                [
                    {
                        "text": f"↩️ Geri Al ({short_h}): {msg_c[:26]}",
                        "callback_data": _encode_callback_data("git", "revert", chash),
                    }
                ]
            )
    txt = "\n".join(lines)
    return {
        "ok": True,
        "command": cmd_clean,
        "source": "dashboard",
        "tokens_used": 0,
        "data": {"commits": commits[:5]},
        "buttons": buttons or None,
        "text": txt,
        "message": txt,
    }
    return FALLTHROUGH


@command('durum', 'status')
def _cmd_durum(ctx: CommandContext) -> Any:
    base_url = ctx.base_url
    cmd_clean = ctx.cmd_clean
    state_p = ctx.state_p
    timeout = ctx.timeout
    ws_p = ctx.ws_p
    ok, _code, data, _err = _http_json("GET", f"{base_url}/api/status", timeout=timeout)
    if ok and isinstance(data, dict):
        data["claude"] = _claude_side_status(state_p, ws_p)
        data["agyUsage"] = fetch_agy_usage()
        txt = _format_durum(data, offline=False)
        return {
            "ok": True,
            "command": cmd_clean,
            "source": "dashboard",
            "tokens_used": 0,
            "data": data,
            "text": txt,
            "message": txt,
        }
    if state_p is not None:
        sessions = _read_json_safe(state_p / "oturumlar.json", [])
        if not isinstance(sessions, list):
            sessions = []
        queue_items = _read_json_safe(state_p / "oncelik-kuyrugu.json", [])
        if not isinstance(queue_items, list):
            queue_items = []
        staging_pending = _read_local_staging_pending(ws_p)
        review_items = _read_local_reviews(ws_p, state_p)
        quarantine_items = _read_local_quarantine(ws_p, state_p)
        local_payload = {
            "lock": _read_local_lock(state_p),
            "quota": _read_local_quota(state_p),
            "queue": queue_items,
            "agyProcesses": [],
            "stagingPendingCount": len(staging_pending),
            "reviewPendingCount": len(review_items),
            "quarantineCount": len(quarantine_items),
            "sessions": list(reversed(sessions[-5:])),
            "claude": _claude_side_status(state_p, ws_p),
            "agyUsage": fetch_agy_usage(),
        }
        txt = _format_durum(local_payload, offline=True)
        return {
            "ok": True,
            "command": cmd_clean,
            "source": "local_fallback",
            "tokens_used": 0,
            "data": local_payload,
            "text": txt,
            "message": txt,
        }
    err_txt = "⚠️ Dashboard paneline ulaşılamadı ve yerel state_dir belirtilmedi."
    return {
        "ok": False,
        "command": cmd_clean,
        "source": "offline",
        "tokens_used": 0,
        "text": err_txt,
        "message": err_txt,
    }
    return FALLTHROUGH


@command('son')
def _cmd_son(ctx: CommandContext) -> Any:
    base_url = ctx.base_url
    cmd_clean = ctx.cmd_clean
    state_p = ctx.state_p
    timeout = ctx.timeout
    ok, _code, data, _err = _http_json("GET", f"{base_url}/api/status", timeout=timeout)
    if ok and isinstance(data, dict):
        sessions = data.get("sessions") if isinstance(data.get("sessions"), list) else []
        logs_obj = data.get("logs") if isinstance(data.get("logs"), dict) else {}
        log_lines = logs_obj.get("izleyici") if isinstance(logs_obj.get("izleyici"), list) else []
        txt = _format_son(sessions, log_lines, offline=False)
        return {
            "ok": True,
            "command": cmd_clean,
            "source": "dashboard",
            "tokens_used": 0,
            "data": {"sessions": sessions[:5]},
            "text": txt,
            "message": txt,
        }
    if state_p is not None:
        sessions = _read_json_safe(state_p / "oturumlar.json", [])
        if not isinstance(sessions, list):
            sessions = []
        sessions_rev = list(reversed([s for s in sessions if isinstance(s, dict)][-5:]))
        log_text = _read_text_safe(state_p / "izleyici.log")
        log_lines = log_text.splitlines()[-5:] if log_text else []
        txt = _format_son(sessions_rev, log_lines, offline=True)
        return {
            "ok": True,
            "command": cmd_clean,
            "source": "local_fallback",
            "tokens_used": 0,
            "data": {"sessions": sessions_rev},
            "text": txt,
            "message": txt,
        }
    err_txt = "⚠️ Dashboard paneline ulaşılamadı ve yerel state_dir belirtilmedi."
    return {
        "ok": False,
        "command": cmd_clean,
        "source": "offline",
        "tokens_used": 0,
        "text": err_txt,
        "message": err_txt,
    }
    return FALLTHROUGH


@command('kuyruk')
def _cmd_kuyruk(ctx: CommandContext) -> Any:
    base_url = ctx.base_url
    cmd_clean = ctx.cmd_clean
    state_p = ctx.state_p
    timeout = ctx.timeout
    ok, _code, data, _err = _http_json("GET", f"{base_url}/api/queue", timeout=timeout)
    if ok and isinstance(data, dict):
        queue_items = data.get("queue") if isinstance(data.get("queue"), list) else []
        txt = _format_kuyruk(queue_items, offline=False)
        return {
            "ok": True,
            "command": cmd_clean,
            "source": "dashboard",
            "tokens_used": 0,
            "data": data,
            "text": txt,
            "message": txt,
        }
    if state_p is not None:
        queue_raw = _read_json_safe(state_p / "oncelik-kuyrugu.json", [])
        if not isinstance(queue_raw, list):
            queue_raw = [queue_raw] if isinstance(queue_raw, dict) else []
        queue_items = [x for x in queue_raw if isinstance(x, dict)]
        txt = _format_kuyruk(queue_items, offline=True)
        return {
            "ok": True,
            "command": cmd_clean,
            "source": "local_fallback",
            "tokens_used": 0,
            "data": {"queue": queue_items},
            "text": txt,
            "message": txt,
        }
    err_txt = "⚠️ Dashboard paneline ulaşılamadı ve yerel state_dir belirtilmedi."
    return {
        "ok": False,
        "command": cmd_clean,
        "source": "offline",
        "tokens_used": 0,
        "text": err_txt,
        "message": err_txt,
    }
    return FALLTHROUGH


@command('onaylar')
def _cmd_onaylar(ctx: CommandContext) -> Any:
    base_url = ctx.base_url
    cmd_clean = ctx.cmd_clean
    state_p = ctx.state_p
    timeout = ctx.timeout
    ws_p = ctx.ws_p
    ok_s, _, d_s, _ = _http_json("GET", f"{base_url}/api/staging", timeout=timeout)
    ok_r, _, d_r, _ = _http_json("GET", f"{base_url}/api/review", timeout=timeout)
    ok_q, _, d_q, _ = _http_json("GET", f"{base_url}/api/quarantine", timeout=timeout)
    if ok_s or ok_r or ok_q:
        raw_s = d_s.get("items", []) if isinstance(d_s, dict) else []
        staging_pending = [
            x
            for x in raw_s
            if isinstance(x, dict)
            and str(x.get("status") or "").lower() in ("ready_for_approval", "pending")
        ]
        review_items = [
            x for x in (d_r.get("items", []) if isinstance(d_r, dict) else []) if isinstance(x, dict)
        ]
        raw_q = d_q.get("items", []) if isinstance(d_q, dict) else []
        quarantine_items = [
            x
            for x in raw_q
            if isinstance(x, dict)
            and str(x.get("status") or "").lower() == "quarantined"
            and x.get("existsOnDisk", True) is not False
        ]
        txt, buttons = _format_onaylar(
            staging_pending, review_items, quarantine_items, offline=False
        )
        return {
            "ok": True,
            "command": cmd_clean,
            "source": "dashboard",
            "tokens_used": 0,
            "data": {
                "staging": staging_pending,
                "review": review_items,
                "quarantine": quarantine_items,
            },
            "buttons": buttons,
            "text": txt,
            "message": txt,
        }
    if state_p is not None or ws_p is not None:
        staging_pending = _read_local_staging_pending(ws_p)
        review_items = _read_local_reviews(ws_p, state_p)
        quarantine_items = _read_local_quarantine(ws_p, state_p)
        txt, buttons = _format_onaylar(
            staging_pending, review_items, quarantine_items, offline=True
        )
        return {
            "ok": True,
            "command": cmd_clean,
            "source": "local_fallback",
            "tokens_used": 0,
            "data": {
                "staging": staging_pending,
                "review": review_items,
                "quarantine": quarantine_items,
            },
            "buttons": buttons,
            "text": txt,
            "message": txt,
        }
    err_txt = "⚠️ Dashboard paneline ulaşılamadı ve yerel dizinler belirtilmedi."
    return {
        "ok": False,
        "command": cmd_clean,
        "source": "offline",
        "tokens_used": 0,
        "text": err_txt,
        "message": err_txt,
    }
    return FALLTHROUGH


@command('gece_baslat')
def _cmd_gece_baslat(ctx: CommandContext) -> Any:
    base_url = ctx.base_url
    cmd_clean = ctx.cmd_clean
    timeout = ctx.timeout
    ok, code, data, err = _http_json(
        "POST",
        f"{base_url}/api/action",
        payload={"action": "run_night_pipeline"},
        timeout=timeout,
    )
    if ok and isinstance(data, dict):
        msg = str(data.get("message") or "NightPipeline başlatıldı.")
        return {
            "ok": bool(data.get("ok", True)),
            "command": cmd_clean,
            "source": "dashboard",
            "tokens_used": 0,
            "status_code": code,
            "data": data,
            "text": f"🌙 {msg}",
            "message": msg,
        }
    err_msg = err or (
        str(data.get("message")) if isinstance(data, dict) and data.get("message") else "Dashboard çevrimdışı."
    )
    return {
        "ok": False,
        "command": cmd_clean,
        "source": "dashboard",
        "tokens_used": 0,
        "status_code": code,
        "text": f"⚠️ NightPipeline başlatılamadı: {err_msg}",
        "message": err_msg,
    }
    return FALLTHROUGH


# Every registered command (bot menu / CommandHandler list).
TIER1_COMMANDS = frozenset(COMMANDS)


def handle_command(
    command: str,
    *,
    user_id: Any,
    allowed_user_id_raw: Any,
    args: Optional[Sequence[str]] = None,
    reply_to_text: Optional[str] = None,
    msg_dt: Optional[datetime] = None,
    now_dt: Optional[datetime] = None,
    stale_minutes: Union[int, float] = DEFAULT_STALE_MINUTES,
    dashboard_url: Optional[str] = None,
    state_dir: Optional[Union[str, Path]] = None,
    workspace_root: Optional[Union[str, Path]] = None,
    chat_id: Any = None,
    timeout: int = 8,
) -> Optional[Dict[str, Any]]:
    """Handle Tier 1 (0-token) slash commands with auth & smart hibernate stale guard."""
    if not is_authorized_user(user_id, allowed_user_id_raw):
        _log_unauthorized(f"command:{command}", user_id, chat_id=chat_id)
        return None

    cmd_clean = str(command or "").strip().lstrip("/")
    if "@" in cmd_clean:
        cmd_clean = cmd_clean.split("@", 1)[0]
    cmd_clean = cmd_clean.lower()

    was_delayed = is_stale_command(
        msg_dt, now_dt=now_dt, stale_minutes=stale_minutes, kind="command"
    )
    wake_prefix = ""
    if was_delayed:
        if cmd_clean in EXEMPT_STALE_COMMANDS:
            wake_prefix = _format_wake_prefix(msg_dt)
        else:
            logger.info("Deferred stale action command '/%s' with retry buttons (stale_minutes=%s)", cmd_clean, stale_minutes)
            token, buttons = _register_stale_action(
                {
                    "type": "command",
                    "command": cmd_clean,
                    "args": list(args or []),
                    "user_id": user_id,
                    "dashboard_url": dashboard_url,
                    "state_dir": str(state_dir) if state_dir else None,
                    "workspace_root": str(workspace_root) if workspace_root else None,
                }
            )
            msg = (
                f"⏳ '/{cmd_clean}' eylem komutu bilgisayar uykudayken gelmiş (>{stale_minutes} dk).\n"
                "Güvenlik gereği otomatik çalıştırılmadı. Şimdi çalıştırmak ister misiniz?"
            )
            return {
                "ok": False,
                "stale": True,
                "skipped": True,
                "stale_token": token,
                "command": cmd_clean,
                "tokens_used": 0,
                "buttons": buttons,
                "text": msg,
                "message": msg,
            }

    base_url = _normalize_dashboard_url(dashboard_url)
    state_p = Path(state_dir).resolve() if state_dir is not None else None
    ws_p = Path(workspace_root).resolve() if workspace_root is not None else None
    arg_list = [str(a).strip() for a in (args or []) if str(a).strip()]

    ctx = CommandContext(allowed_user_id_raw=allowed_user_id_raw, arg_list=arg_list, args=args, base_url=base_url, chat_id=chat_id, cmd_clean=cmd_clean, command=command, dashboard_url=dashboard_url, msg_dt=msg_dt, now_dt=now_dt, reply_to_text=reply_to_text, stale_minutes=stale_minutes, state_dir=state_dir, state_p=state_p, timeout=timeout, user_id=user_id, wake_prefix=wake_prefix, was_delayed=was_delayed, workspace_root=workspace_root, ws_p=ws_p)
    handler = COMMANDS.get(cmd_clean)
    if handler is not None:
        res = handler(ctx)
        if res is not FALLTHROUGH:
            return res

    unknown_msg = f"❓ Bilinmeyen komut: /{cmd_clean}. Kullanılabilir komutlar için /help yazın."
    return {
        "ok": False,
        "command": cmd_clean,
        "source": "local",
        "tokens_used": 0,
        "text": unknown_msg,
        "message": unknown_msg,
    }

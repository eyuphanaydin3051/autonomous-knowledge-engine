"""Inline button callbacks: one registered function per callback kind (copied verbatim from
the old `handle_callback` if/elif chain). Branches that end by posting to the panel return
`PanelPost`; `handle_callback` does the shared POST."""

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
    _CALLBACK_REF_LOCK,
    _CALLBACK_REF_MAP,
    _decode_callback_data,
    _encode_callback_data,
)
from tgbot.domain.intents import (  # noqa: F401
    _dev_session_kind,
)
from tgbot.domain.models import (  # noqa: F401
    _CHAT_MODEL_BY_KEY,
)
from tgbot.handlers.chat import (  # noqa: F401
    handle_health_chat,
)
from tgbot.handlers.commands import (  # noqa: F401
    handle_command,
)
from tgbot.services.config import (  # noqa: F401
    CORE_ROOT,
    _log_unauthorized,
    _profile_course_skill,
    _profile_courses,
    _read_json_safe,
    _write_json_atomic,
    is_authorized_user,
    is_stale_command,
    resolve_config_path,
)
from tgbot.services.dev import (  # noqa: F401
    _build_dev_sessions_list_response,
    _dev_turn_chain,
    _start_dev_session,
)
from tgbot.services.dispatch import (  # noqa: F401
    _lookup_review_course,
)
from tgbot.services.files import (  # noqa: F401
    _handle_inbox_callback,
)
from tgbot.services.jobs import (  # noqa: F401
    _lookup_session_metadata,
)
from tgbot.services.panel_client import (  # noqa: F401
    _fetch_courses,
    _http_json,
    _normalize_dashboard_url,
)
from tgbot.services.runners import (  # noqa: F401
    _run_light_model_chain,
    _with_model_fallback_note,
    request_chain_cancel,
)
from tgbot.services.views import (  # noqa: F401
    _build_model_picker_response,
    _handle_usage_command,
)
from tgbot.state.chat_model import (  # noqa: F401
    _set_selected_chat_model,
)
from tgbot.state.memory import (  # noqa: F401
    _update_chat_memory,
)
from tgbot.state.pending import (  # noqa: F401
    _PENDING_DISPATCH_LOCK,
    _PENDING_DISPATCH_MAP,
    _PENDING_FILE_SEND_LOCK,
    _PENDING_FILE_SEND_MAP,
    _STALE_ACTION_LOCK,
    _STALE_ACTION_MAP,
)
from tgbot.services.config import DEFAULT_STALE_MINUTES  # noqa: F401
from tgbot.handlers.registry import CALLBACK_KINDS, CallbackContext, PanelPost, callback_kind  # noqa: F401

logger = logging.getLogger("ake.telegram.router")


@callback_kind('staging', 'excel')
def _cb_staging(ctx: CallbackContext) -> Any:
    action = ctx.action
    base_url = ctx.base_url
    endpoint = ctx.endpoint
    item_id = ctx.item_id
    kind = ctx.kind
    payload = ctx.payload
    timeout = ctx.timeout
    endpoint = "/api/staging/commit"
    if action in ("approve", "reject"):
        payload = {"action": action, "jobId": item_id}
    elif action == "retry":
        payload = {"action": "reject", "jobId": item_id}
    elif action == "change_course":
        courses = _fetch_courses(base_url, timeout)
        msg = (
            f"📂 '{item_id}' için hedef dersi seçin veya yeniden yönlendirin."
            if courses
            else f"📂 '{item_id}' için ders bilgisi bulunamadı."
        )
        return {
            "ok": True,
            "kind": kind,
            "action": action,
            "item_id": item_id,
            "courses": courses,
            "text": msg,
            "message": msg,
        }
    else:
        return {
            "ok": False,
            "kind": kind,
            "action": action,
            "text": f"⚠️ Desteklenmeyen staging işlemi: {action}",
            "message": f"Unsupported action: {action}",
        }
    return PanelPost(endpoint, payload)


@callback_kind('tikz')
def _cb_tikz(ctx: CallbackContext) -> Any:
    action = ctx.action
    endpoint = ctx.endpoint
    item_id = ctx.item_id
    kind = ctx.kind
    payload = ctx.payload
    if action == "approve":
        endpoint = "/api/staging/commit"
        payload = {"action": "approve", "jobId": item_id}
    elif action == "revert":
        endpoint = "/api/git/revert"
        payload = {"hash": item_id}
    else:
        return {
            "ok": False,
            "kind": kind,
            "action": action,
            "text": f"⚠️ Desteklenmeyen TikZ işlemi: {action}",
            "message": f"Unsupported action: {action}",
        }
    return PanelPost(endpoint, payload)


@callback_kind('git')
def _cb_git(ctx: CallbackContext) -> Any:
    action = ctx.action
    endpoint = ctx.endpoint
    item_id = ctx.item_id
    kind = ctx.kind
    payload = ctx.payload
    if action == "revert":
        endpoint = "/api/git/revert"
        payload = {"hash": item_id}
    else:
        return {
            "ok": False,
            "kind": kind,
            "action": action,
            "text": f"⚠️ Desteklenmeyen Git işlemi: {action}",
            "message": f"Unsupported action: {action}",
        }
    return PanelPost(endpoint, payload)


@callback_kind('review')
def _cb_review(ctx: CallbackContext) -> Any:
    action = ctx.action
    base_url = ctx.base_url
    cb_course = ctx.cb_course
    endpoint = ctx.endpoint
    item_id = ctx.item_id
    kind = ctx.kind
    payload = ctx.payload
    selected_course = ctx.selected_course
    timeout = ctx.timeout
    if action == "change_type":
        tur_etiket = (
            ("Odev", "📝 Ödev"), ("DersNotu", "📘 Ders notu"), ("ProjeBelgesi", "📁 Proje belgesi"),
            ("Feedback", "💬 Feedback"), ("Cozum", "✅ Çözüm"), ("Diger", "🗑️ Diğer"),
        )
        buttons_t: List[List[Dict[str, str]]] = []
        for tur_kod, tur_lbl in tur_etiket:
            cb_str = f"r:sty:{tur_kod}:{item_id}"
            if len(cb_str.encode("utf-8")) > 64:
                ref_token = "ref_" + hashlib.sha1(item_id.encode("utf-8")).hexdigest()[:12]
                with _CALLBACK_REF_LOCK:
                    _CALLBACK_REF_MAP[ref_token] = item_id
                cb_str = f"r:sty:{tur_kod}:{ref_token}"
            buttons_t.append([{"text": tur_lbl, "callback_data": cb_str}])
        msg = f"🏷️ '{item_id}' hangi tür dosya? (Karar kaydedilir; benzer adlı dosyalar bir daha sorulmaz.)"
        return {
            "ok": True,
            "kind": kind,
            "action": action,
            "item_id": item_id,
            "buttons": buttons_t,
            "text": msg,
            "message": msg,
        }
    if action == "set_type":
        chosen_type = str(cb_course or "").strip()
        real_course = _lookup_review_course(base_url, item_id, timeout)
        endpoint = "/api/review/approve"
        payload = {"action": "approve", "fileName": item_id, "tur": chosen_type}
        if real_course:
            payload["course"] = real_course
    elif action == "change_course":
        courses = _fetch_courses(base_url, timeout)
        buttons: List[List[Dict[str, str]]] = []
        for c_name in courses[:8]:
            ref_id = item_id
            cb_str = f"r:sc:{c_name}:{ref_id}"
            if len(cb_str.encode("utf-8")) > 64:
                cb_str = _encode_callback_data("review", "approve", ref_id)
            buttons.append([{"text": f"📂 {c_name}", "callback_data": cb_str}])
        msg = (
            f"📂 '{item_id}' için ders seçin:"
            if buttons
            else f"📂 '{item_id}' için ders listesi alınamadı."
        )
        return {
            "ok": True,
            "kind": kind,
            "action": action,
            "item_id": item_id,
            "buttons": buttons or None,
            "text": msg,
            "message": msg,
        }
    elif action == "retry":
        endpoint = "/api/queue/reorder"
        payload = {"action": "rescan"}
    elif action in ("approve", "set_course"):
        endpoint = "/api/review/approve"
        if not selected_course:
            selected_course = _lookup_review_course(base_url, item_id, timeout)
        payload = {"action": "approve", "fileName": item_id}
        if selected_course:
            payload["course"] = selected_course
    elif action == "reject":
        endpoint = "/api/review/approve"
        payload = {"action": "discard", "fileName": item_id, "delete": True}
        if selected_course:
            payload["course"] = selected_course
    else:
        return {
            "ok": False,
            "kind": kind,
            "action": action,
            "text": f"⚠️ Desteklenmeyen inceleme işlemi: {action}",
            "message": f"Unsupported action: {action}",
        }
    return PanelPost(endpoint, payload)


@callback_kind('quarantine')
def _cb_quarantine(ctx: CallbackContext) -> Any:
    action = ctx.action
    base_url = ctx.base_url
    endpoint = ctx.endpoint
    item_id = ctx.item_id
    kind = ctx.kind
    payload = ctx.payload
    selected_course = ctx.selected_course
    timeout = ctx.timeout
    if action == "change_course":
        courses = _fetch_courses(base_url, timeout)
        buttons_q: List[List[Dict[str, str]]] = []
        for c_name in courses[:8]:
            cb_str = f"q:sc:{c_name}:{item_id}"
            if len(cb_str.encode("utf-8")) > 64:
                cb_str = _encode_callback_data("quarantine", "approve", item_id)
            buttons_q.append([{"text": f"📂 {c_name}", "callback_data": cb_str}])
        msg = (
            f"📂 Karantina öğesi '{item_id}' için ders seçin:"
            if buttons_q
            else f"📂 '{item_id}' için ders listesi alınamadı."
        )
        return {
            "ok": True,
            "kind": kind,
            "action": action,
            "item_id": item_id,
            "buttons": buttons_q or None,
            "text": msg,
            "message": msg,
        }
    endpoint = "/api/quarantine"
    if action in ("approve", "set_course", "retry"):
        payload = {"action": "mark_safe", "filename": item_id}
        if selected_course:
            payload["course"] = selected_course
    elif action == "reject":
        payload = {"action": "delete", "filename": item_id}
    else:
        return {
            "ok": False,
            "kind": kind,
            "action": action,
            "text": f"⚠️ Desteklenmeyen karantina işlemi: {action}",
            "message": f"Unsupported action: {action}",
        }
    return PanelPost(endpoint, payload)


@callback_kind('audit')
def _cb_audit(ctx: CallbackContext) -> Any:
    action = ctx.action
    endpoint = ctx.endpoint
    item_id = ctx.item_id
    kind = ctx.kind
    payload = ctx.payload
    if action == "add":
        endpoint = "/api/audit/select"
        payload = {"files": [item_id], "force": True}
    elif action == "run":
        endpoint = "/api/audit/run-selected"
        payload = {"files": [item_id]}
    else:
        return {
            "ok": False,
            "kind": kind,
            "action": action,
            "text": f"⚠️ Desteklenmeyen denetim işlemi: {action}",
            "message": f"Unsupported audit action: {action}",
        }
    return PanelPost(endpoint, payload)


@callback_kind('dev')
def _cb_dev(ctx: CallbackContext) -> Any:
    action = ctx.action
    chat_id = ctx.chat_id
    endpoint = ctx.endpoint
    item_id = ctx.item_id
    kind = ctx.kind
    payload = ctx.payload
    selected_course = ctx.selected_course
    state_dir = ctx.state_dir
    user_id = ctx.user_id
    workspace_root = ctx.workspace_root
    if state_dir is None:
        return {"ok": False, "kind": kind, "action": action, "text": "⚠️ state_dir bulunamadı.", "message": "state_dir missing"}
    state_p_cb = Path(str(state_dir)).resolve()
    ws_p_cb = Path(str(workspace_root)).resolve() if workspace_root else CORE_ROOT
    chat_k_cb = chat_id or user_id
    if action == "list":
        return _build_dev_sessions_list_response(state_p_cb, chat_k_cb)
    if action == "refresh":
        return _build_dev_sessions_list_response(state_p_cb, chat_k_cb, edit_message=True)
    if action == "close":
        if item_id in ("_active", "_agent"):
            closed_dev = None if item_id == "_agent" else dev_sessions.close_session(state_p_cb, chat_k_cb)
            closed_ag = dev_sessions.clear_active_agent_session(state_p_cb, chat_k_cb)
            parts_c: List[str] = []
            if closed_dev:
                parts_c.append(f"Geliştirme oturumu kapatıldı: [{closed_dev['session_id']}]")
            if closed_ag:
                parts_c.append(f"Ajan oturumu kapatıldı: [{str(closed_ag.get('conversation_id') or '')[:8]}]")
            txt = (
                "✅ " + "\n✅ ".join(parts_c) + "\nNormal ders asistanı moduna dönüldü."
                if parts_c
                else "ℹ️ Şu an aktif bir oturum yok."
            )
            return {"ok": True, "kind": kind, "action": action, "text": txt, "message": txt}
        closed = dev_sessions.close_session(state_p_cb, chat_k_cb, session_id=item_id)
        txt = (
            f"✅ Geliştirme oturumu kapatıldı: [{item_id}]\nNormal ders asistanı moduna dönüldü."
            if closed
            else f"ℹ️ Oturum zaten kapalı veya bulunamadı: [{item_id}]"
        )
        return {"ok": True, "kind": kind, "action": action, "text": txt, "message": txt}
    if action == "switch":
        sw = dev_sessions.set_active_session(state_p_cb, chat_k_cb, item_id)
        if not sw:
            return {"ok": False, "kind": kind, "action": action, "text": f"⚠️ Oturum bulunamadı: {item_id}", "message": "Not found"}
        reopened = bool(sw.get("_reopened"))
        hdr = (
            f"🔄 Kapalı geliştirme oturumu yeniden açıldı: [{sw['session_id']}]"
            if reopened
            else f"📌 Aktif geliştirme oturumu seçildi: [{sw['session_id']}]"
        )
        cid_short = str(sw.get("conversation_id") or "").strip()[:8]
        cid_note = f" | Konuşma: {cid_short}" if cid_short else ""
        txt = (
            f"{hdr}\n"
            f"Konu: {sw.get('title', '')}\n"
            f"Durum: {sw.get('status')} | Model: {sw.get('model')}{cid_note}\n\n"
            "Bundan sonra yazdığınız mesajlar doğrudan bu agy geliştirme konuşmasına devam edecek. Çıkmak için /bitir yazın."
        )
        return {
            "ok": True,
            "kind": kind,
            "action": action,
            "dev_session_id": sw["session_id"],
            "buttons": [
                [
                    {"text": "✅ Oturumu Kapat (/bitir)", "callback_data": f"dv:cl:{sw['session_id']}"},
                    {"text": "📋 Oturumlar", "callback_data": "dv:ls:all"},
                ]
            ],
            "text": txt,
            "message": "Geliştirme oturumu aktif edildi.",
        }
    if action == "agent":
        cid = str(item_id or "").strip()
        if not cid:
            return {"ok": False, "kind": kind, "action": action, "text": "⚠️ Geçersiz ajan oturumu ID'si.", "message": "Invalid cid"}
        meta = _lookup_session_metadata(state_p_cb, cid)
        ag = dev_sessions.set_active_agent_session(
            state_p_cb,
            chat_k_cb,
            conversation_id=cid,
            target=str(meta.get("Target") or "").strip(),
            model=str(meta.get("Model") or "").strip(),
            timestamp=str(meta.get("Timestamp") or "").strip(),
            source=str(meta.get("Source") or "").strip(),
        )
        tgt = ag.get("target") or "(Başlıksız ajan oturumu)"
        mdl = ag.get("model") or "varsayılan"
        ts = ag.get("timestamp") or ""
        ts_line = f" | Tarih: {ts}" if ts else ""
        txt = (
            f"🔄 Ajan oturumu yeniden aktif edildi: [{cid[:8]}]\n"
            f"Görev: {tgt}\n"
            f"Model: {mdl}{ts_line}\n\n"
            "Bundan sonra yazdığınız mesajlar (veya gönderdiğiniz dosyalar) baştan oturum açmadan doğrudan bu agy konuşmasına eklenecek. Normal sohbete dönmek için /bitir yazın."
        )
        return {
            "ok": True,
            "kind": kind,
            "action": action,
            "agent_conversation_id": cid,
            "buttons": [
                [
                    {"text": "✅ Oturumu Kapat (/bitir)", "callback_data": "dv:cl:_agent"},
                    {"text": "📋 Oturumlar", "callback_data": "dv:ls:all"},
                ]
            ],
            "text": txt,
            "message": f"Ajan oturumu [{cid[:8]}] aktif edildi.",
        }
    if action == "reply":
        choice = selected_course or "1"
        sess = dev_sessions.get_session(state_p_cb, item_id)
        if not sess:
            return {"ok": False, "kind": kind, "action": action, "text": f"⚠️ Oturum bulunamadı: {item_id}", "message": "Not found"}
        dev_sessions.set_active_session(state_p_cb, chat_id or user_id, item_id)
        chain = _dev_turn_chain(state_p_cb, sess)
        return _with_model_fallback_note(dev_sessions.run_dev_turn(
            state_dir=state_p_cb,
            workspace_root=ws_p_cb,
            engine_root=CORE_ROOT,
            session_id=item_id,
            user_message=f"Kullanıcı hızlı seçenek butonuna bastı: Seçenek {choice}. Buna göre devam et.",
            model_chain=chain,
            run_chain_fn=_run_light_model_chain,
            timeout=900,
        ), chain[0])
    return {"ok": False, "kind": kind, "action": action, "text": f"⚠️ Bilinmeyen dev işlemi: {action}", "message": action}
    return PanelPost(endpoint, payload)


@callback_kind('usage')
def _cb_usage(ctx: CallbackContext) -> Any:
    endpoint = ctx.endpoint
    now_dt = ctx.now_dt
    payload = ctx.payload
    state_dir = ctx.state_dir
    return _handle_usage_command(state_dir=state_dir, now_dt=now_dt, edit_message=True)
    return PanelPost(endpoint, payload)


@callback_kind('model')
def _cb_model(ctx: CallbackContext) -> Any:
    action = ctx.action
    endpoint = ctx.endpoint
    item_id = ctx.item_id
    kind = ctx.kind
    payload = ctx.payload
    state_dir = ctx.state_dir
    preset = _CHAT_MODEL_BY_KEY.get(item_id)
    if not preset:
        return {
            "ok": False,
            "kind": kind,
            "action": action,
            "text": "⚠️ Geçersiz model seçimi.",
            "message": "Geçersiz model.",
        }
    mid, lbl = preset
    _set_selected_chat_model(state_dir, mid)
    return _build_model_picker_response(
        state_dir,
        status_note=f"✅ Aktif sohbet modeli güncellendi: {lbl}",
    )
    return PanelPost(endpoint, payload)


@callback_kind('file_send')
def _cb_file_send(ctx: CallbackContext) -> Any:
    action = ctx.action
    endpoint = ctx.endpoint
    item_id = ctx.item_id
    kind = ctx.kind
    payload = ctx.payload
    with _PENDING_FILE_SEND_LOCK:
        file_path_str = _PENDING_FILE_SEND_MAP.get(item_id, "")
    fp = Path(file_path_str) if file_path_str else None
    if fp is None or not fp.is_file():
        return {
            "ok": False,
            "kind": kind,
            "action": action,
            "text": "⚠️ Dosya bağlantısının süresi dolmuş veya dosya bulunamadı. Lütfen dosya adını tekrar yazın.",
            "message": "Dosya bulunamadı.",
        }
    size_kb = fp.stat().st_size / 1024.0
    size_txt = f"{size_kb/1024.0:.2f} MB" if size_kb >= 1024.0 else f"{size_kb:.1f} KB"
    return {
        "ok": True,
        "kind": kind,
        "action": action,
        "send_document_path": str(fp),
        "text": f"📎 Gönderiliyor: {fp.name} ({size_txt})",
        "message": f"Gönderiliyor: {fp.name}",
    }
    return PanelPost(endpoint, payload)


@callback_kind('pack')
def _cb_pack(ctx: CallbackContext) -> Any:
    action = ctx.action
    base_url = ctx.base_url
    endpoint = ctx.endpoint
    item_id = ctx.item_id
    kind = ctx.kind
    payload = ctx.payload
    if action == "build":
        ok_b, code_b, data_b, err_b = _http_json(
            "POST",
            f"{base_url}/api/exam-packs/build",
            payload={"planPath": item_id},
            timeout=180,
        )
        resp_msg = (
            str(data_b.get("message"))
            if isinstance(data_b, dict) and data_b.get("message")
            else (err_b or ("Sınav paketi derlendi." if ok_b else "Derleme başarısız."))
        )
        pdf_path = str(data_b.get("pdfPath") or "").strip() if isinstance(data_b, dict) else ""
        return {
            "ok": ok_b,
            "kind": kind,
            "action": action,
            "item_id": item_id,
            "status_code": code_b,
            "send_document_path": pdf_path if (ok_b and pdf_path and Path(pdf_path).is_file()) else None,
            "text": f"{'✅ ' if ok_b else '❌ '}{resp_msg}",
            "message": resp_msg,
        }
    return {
        "ok": False,
        "kind": kind,
        "action": action,
        "text": f"⚠️ Desteklenmeyen paket işlemi: {action}",
        "message": f"Unsupported pack action: {action}",
    }
    return PanelPost(endpoint, payload)


@callback_kind('dispatch')
def _cb_dispatch(ctx: CallbackContext) -> Any:
    action = ctx.action
    base_url = ctx.base_url
    chat_id = ctx.chat_id
    endpoint = ctx.endpoint
    item_id = ctx.item_id
    kind = ctx.kind
    payload = ctx.payload
    selected_course = ctx.selected_course
    state_dir = ctx.state_dir
    timeout = ctx.timeout
    user_id = ctx.user_id
    workspace_root = ctx.workspace_root
    if action == "cancel":
        with _PENDING_DISPATCH_LOCK:
            _PENDING_DISPATCH_MAP.pop(item_id, None)
        msg = "❌ Ajan görevi iptal edildi."
        return {"ok": True, "kind": kind, "action": action, "text": msg, "message": msg}

    if action == "change_course":
        with _PENDING_DISPATCH_LOCK:
            spec = _PENDING_DISPATCH_MAP.get(item_id)
        if not spec:
            msg = "⚠️ Bu ajan görevi zaten çalıştırılmış veya süresi dolmuş."
            return {"ok": False, "kind": kind, "action": action, "text": msg, "message": msg}
        courses = _fetch_courses(base_url, timeout=4) or _profile_courses()
        c_rows: List[List[Dict[str, str]]] = []
        row_buf: List[Dict[str, str]] = []
        for c_name in courses[:9]:
            row_buf.append({"text": f"📂 {c_name}", "callback_data": f"dp:sc:{c_name}:{item_id}"})
            if len(row_buf) == 3:
                c_rows.append(row_buf)
                row_buf = []
        if row_buf:
            c_rows.append(row_buf)
        c_rows.append([{"text": "🛠️ Sistem (ders yok)", "callback_data": f"dp:sys:{item_id}"}])
        msg = "📂 Bu ajan görevi için doğru dersi seçin:"
        return {"ok": True, "kind": kind, "action": action, "buttons": c_rows, "text": msg, "message": msg}

    if action == "set_course":
        with _PENDING_DISPATCH_LOCK:
            spec = _PENDING_DISPATCH_MAP.get(item_id)
            if spec and selected_course:
                spec["course"] = selected_course
                _sk = _profile_course_skill(selected_course, str(spec.get("prompt") or "").lower())
                if _sk:
                    spec["skill"] = _sk
                elif not spec.get("skill"):
                    spec["skill"] = "konu-anlatimi"
                if not spec.get("model"):
                    spec["model"] = "gemini-4-neon-medium"
                _PENDING_DISPATCH_MAP[item_id] = spec
        if not spec:
            msg = "⚠️ Bu ajan görevi artık mevcut değil."
            return {"ok": False, "kind": kind, "action": action, "text": msg, "message": msg}
        _update_chat_memory(chat_id or user_id, course=selected_course)
        files_desc = ", ".join(Path(f).name for f in (spec.get("targetFiles") or [])) or "(Ders klasörü geneli)"
        card_text = (
            f"📂 Ders güncellendi: {spec['course']}\n"
            f"• Hedef Dosya(lar): {files_desc}\n"
            f"• Beceri: {spec.get('skill')}\n\n"
            "Şimdi modeli seçerek başlatabilirsiniz:"
        )
        buttons = [
            [
                {"text": "🟣 Claude Opus (Proje)", "callback_data": f"dp:rm:co:{item_id}"},
                {"text": "⚡ Helium (Hızlı)", "callback_data": f"dp:rm:h:{item_id}"},
            ],
            [
                {"text": "🧠 Neon (Derin)", "callback_data": f"dp:rm:n:{item_id}"},
                {"text": "🔥 Neon High", "callback_data": f"dp:rm:nh:{item_id}"},
                {"text": "❌ İptal", "callback_data": f"dp:cn:{item_id}"},
            ],
        ]
        return {"ok": True, "kind": kind, "action": action, "buttons": buttons, "text": card_text, "message": f"Ders: {spec['course']}"}

    if action == "system":
        with _PENDING_DISPATCH_LOCK:
            spec = _PENDING_DISPATCH_MAP.pop(item_id, None)
        if not spec:
            msg = "⚠️ Bu görev zaten çalıştırılmış veya süresi dolmuş."
            return {"ok": False, "kind": kind, "action": action, "text": msg, "message": msg}
        st_p = Path(state_dir).resolve() if state_dir else None
        ws_p_sys = Path(workspace_root).resolve() if workspace_root else None
        if st_p is None or ws_p_sys is None:
            msg = "⚠️ Çalışma alanı veya state dizini bulunamadı."
            return {"ok": False, "kind": kind, "action": action, "text": msg, "message": msg}
        req = str(spec.get("userText") or spec.get("prompt") or "").strip()
        dev_kind = str(spec.get("devKind") or _dev_session_kind(req))
        _update_chat_memory(chat_id or user_id, clear_course=True)
        res_sys = _start_dev_session(st_p, ws_p_sys, chat_id or user_id, req, kind=dev_kind)
        res_sys.setdefault("kind", kind)
        res_sys.setdefault("action", action)
        return res_sys

    chosen_model_override: Optional[str] = None
    dispatch_token = item_id
    if action == "run_model":
        if ":" not in item_id:
            return {"ok": False, "kind": kind, "action": action, "text": "⚠️ Geçersiz model seçimi.", "message": "Invalid model choice"}
        m_code, dispatch_token = item_id.split(":", 1)
        model_map = {
            "co": "claude:opus:medium",
            "cs": "claude:sonnet:medium",
            "h": "gemini-helium-high",
            "n": "gemini-4-neon-medium",
            "nh": "gemini-4-neon-high",
        }
        chosen_model_override = model_map.get(m_code.strip().lower())

    if action in ("run", "run_model"):
        with _PENDING_DISPATCH_LOCK:
            spec = _PENDING_DISPATCH_MAP.pop(dispatch_token, None)
        if not spec:
            msg = "⚠️ Bu ajan görevi zaten çalıştırılmış veya süresi dolmuş."
            return {"ok": False, "kind": kind, "action": action, "text": msg, "message": msg}
        if not str(spec.get("course") or "").strip():
            with _PENDING_DISPATCH_LOCK:
                _PENDING_DISPATCH_MAP[dispatch_token] = spec
            courses = _fetch_courses(base_url, timeout=4) or _profile_courses()
            c_rows: List[List[Dict[str, str]]] = []
            row_buf: List[Dict[str, str]] = []
            for c_name in courses[:9]:
                row_buf.append({"text": f"📂 {c_name}", "callback_data": f"dp:sc:{c_name}:{dispatch_token}"})
                if len(row_buf) == 3:
                    c_rows.append(row_buf)
                    row_buf = []
            if row_buf:
                c_rows.append(row_buf)
            c_rows.append([{"text": "❌ İptal", "callback_data": f"dp:cn:{dispatch_token}"}])
            msg = "❓ Hedef ders henüz belirlenmedi (varsayılan ders kapalı). Lütfen önce doğru dersi seçin:"
            return {"ok": False, "kind": kind, "action": "change_course", "buttons": c_rows, "text": msg, "message": msg}
        if chosen_model_override:
            spec = dict(spec)
            spec["model"] = chosen_model_override
        ok_d, code_d, data_d, err_d = _http_json(
            "POST",
            f"{base_url}/api/actions/dispatch-agent",
            payload=spec,
            timeout=max(timeout, 15),
        )
        # Local fallback: if dashboard server (8765) is offline, dispatch directly via audit_api
        if not ok_d and code_d is None and workspace_root is not None and state_dir is not None:
            try:
                dash_dir = str(CORE_ROOT / "core" / "dashboard")
                if dash_dir not in sys.path:
                    sys.path.insert(0, dash_dir)
                import audit_api as _local_audit_api  # type: ignore

                cand_cfg = Path(workspace_root) / ".agent" / "config" / "config.yaml"
                if cand_cfg.is_file():
                    cfg_p = cand_cfg
                else:
                    cfg_p = resolve_config_path(None, core_root=CORE_ROOT)
                fb_code, fb_data = _local_audit_api.dispatch_agent_job(
                    Path(workspace_root),
                    Path(state_dir),
                    cfg_p,
                    [str(spec.get("course") or "")],
                    spec,
                )
                ok_d, code_d, data_d, err_d = (200 <= fb_code < 300), fb_code, fb_data, None
            except Exception as fb_exc:
                err_d = f"{err_d} | yerel yedek hatası: {fb_exc}"
        resp_msg = (
            str(data_d.get("message"))
            if isinstance(data_d, dict) and data_d.get("message")
            else (err_d or ("Ajan görevi başlatıldı." if ok_d else "Ajan görevi başlatılamadı."))
        )
        return {
            "ok": ok_d,
            "kind": kind,
            "action": action,
            "item_id": dispatch_token,
            "model": spec.get("model"),
            "status_code": code_d,
            "response": data_d,
            "text": f"{'🚀 ' if ok_d else '❌ '}{resp_msg}\nTamamlandığında özet sonuç buraya gönderilecek." if ok_d else f"❌ {resp_msg}",
            "message": resp_msg,
        }
    return {"ok": False, "kind": kind, "action": action, "text": f"⚠️ Geçersiz dispatch işlemi: {action}", "message": action}
    return PanelPost(endpoint, payload)


@callback_kind('stale')
def _cb_stale(ctx: CallbackContext) -> Any:
    action = ctx.action
    allowed_user_id_raw = ctx.allowed_user_id_raw
    chat_id = ctx.chat_id
    dashboard_url = ctx.dashboard_url
    endpoint = ctx.endpoint
    item_id = ctx.item_id
    kind = ctx.kind
    payload = ctx.payload
    state_dir = ctx.state_dir
    timeout = ctx.timeout
    user_id = ctx.user_id
    workspace_root = ctx.workspace_root
    with _STALE_ACTION_LOCK:
        spec = _STALE_ACTION_MAP.pop(item_id, None)
    if action == "cancel":
        msg = "❌ Ertelenen komut iptal edildi."
        return {"ok": True, "kind": kind, "action": action, "text": msg, "message": msg}
    if action == "run":
        if not spec:
            msg = "⚠️ Bu bekleyen komut zaten işlenmiş veya temizlenmiş."
            return {"ok": False, "kind": kind, "action": action, "text": msg, "message": msg}
        if spec.get("type") == "command":
            return handle_command(
                str(spec.get("command") or ""),
                user_id=user_id,
                allowed_user_id_raw=allowed_user_id_raw,
                args=spec.get("args") or [],
                msg_dt=None,
                dashboard_url=spec.get("dashboard_url") or dashboard_url,
                state_dir=spec.get("state_dir") or state_dir,
                workspace_root=spec.get("workspace_root") or workspace_root,
                chat_id=chat_id,
                timeout=timeout,
            )
        if spec.get("type") == "chat":
            return handle_health_chat(
                str(spec.get("text") or ""),
                user_id=user_id,
                allowed_user_id_raw=allowed_user_id_raw,
                reply_to_text=spec.get("reply_to_text"),
                dashboard_url=spec.get("dashboard_url") or dashboard_url,
                state_dir=spec.get("state_dir") or state_dir,
                workspace_root=spec.get("workspace_root") or workspace_root,
                msg_dt=None,
                execute=True,
                chat_id=chat_id,
            )
    return {"ok": False, "kind": kind, "action": action, "text": "⚠️ Geçersiz işlem.", "message": "Invalid stale action"}
    return PanelPost(endpoint, payload)


@callback_kind('queue')
def _cb_queue(ctx: CallbackContext) -> Any:
    action = ctx.action
    base_url = ctx.base_url
    endpoint = ctx.endpoint
    item_id = ctx.item_id
    kind = ctx.kind
    payload = ctx.payload
    state_dir = ctx.state_dir
    timeout = ctx.timeout
    if action == "remove":
        # item_id = "Course|FileName"
        parts_q = item_id.split("|", 1)
        q_course = parts_q[0].strip() if len(parts_q) == 2 else ""
        q_file = parts_q[1].strip() if len(parts_q) == 2 else item_id.strip()
        ok_q, code_q, data_q, err_q = _http_json(
            "POST",
            f"{base_url}/api/queue/reorder",
            payload={"action": "remove", "course": q_course, "fileName": q_file},
            timeout=timeout,
        )
        # Also remove from local queue JSON if dashboard is offline
        if not ok_q and code_q is None and state_dir is not None:
            q_path = Path(state_dir) / "oncelik-kuyrugu.json"
            raw_q = _read_json_safe(q_path, [])
            if isinstance(raw_q, list):
                new_q = [
                    x for x in raw_q
                    if not (
                        isinstance(x, dict)
                        and str(x.get("FileName") or "").lower() == q_file.lower()
                        and (not q_course or str(x.get("Course") or "").lower() == q_course.lower())
                    )
                ]
                _write_json_atomic(q_path, new_q)
                ok_q, data_q = True, {"ok": True, "message": f"Kuyruktan çıkarıldı: {q_course}/{q_file}"}
        resp_msg = (
            str(data_q.get("message"))
            if isinstance(data_q, dict) and data_q.get("message")
            else (err_q or (f"Kuyruktan çıkarıldı: {q_file}" if ok_q else "Kuyruktan çıkarılamadı."))
        )
        return {"ok": ok_q, "kind": kind, "action": action, "text": f"{'🗑️ ' if ok_q else '❌ '}{resp_msg}", "message": resp_msg}
    return {"ok": False, "kind": kind, "action": action, "text": f"⚠️ Desteklenmeyen kuyruk işlemi: {action}", "message": action}
    return PanelPost(endpoint, payload)


@callback_kind('sys')
def _cb_sys(ctx: CallbackContext) -> Any:
    action = ctx.action
    base_url = ctx.base_url
    endpoint = ctx.endpoint
    item_id = ctx.item_id
    kind = ctx.kind
    payload = ctx.payload
    timeout = ctx.timeout
    if action == "stop" and str(item_id or "").strip() == "bot":
        killed = request_chain_cancel()
        msg = (
            f"Bot model işi durduruldu (PID: {', '.join(map(str, killed))}); yedek modelle yeniden başlatılmayacak."
            if killed else "Durdurulacak bot model işi bulunamadı."
        )
        return {"ok": True, "kind": kind, "action": action, "text": f"⏹️ {msg}", "message": msg}
    if action == "stop":
        ok_s, code_s, data_s, err_s = _http_json(
            "POST",
            f"{base_url}/api/action",
            payload={"action": "stop_active_run"},
            timeout=timeout,
        )
        resp_msg = (
            str(data_s.get("message"))
            if isinstance(data_s, dict) and data_s.get("message")
            else (err_s or ("Aktif işlem durduruldu." if ok_s else "Aktif işlem durdurulamadı."))
        )
        return {"ok": ok_s, "kind": kind, "action": action, "text": f"{'⏹️ ' if ok_s else '❌ '}{resp_msg}", "message": resp_msg}
    return {"ok": False, "kind": kind, "action": action, "text": f"⚠️ Desteklenmeyen sistem işlemi: {action}", "message": action}
    return PanelPost(endpoint, payload)


@callback_kind('inbox')
def _cb_inbox(ctx: CallbackContext) -> Any:
    action = ctx.action
    base_url = ctx.base_url
    chat_id = ctx.chat_id
    endpoint = ctx.endpoint
    item_id = ctx.item_id
    payload = ctx.payload
    state_dir = ctx.state_dir
    timeout = ctx.timeout
    user_id = ctx.user_id
    workspace_root = ctx.workspace_root
    return _handle_inbox_callback(
        action=action,
        raw_item=item_id,
        workspace_root=workspace_root,
        state_dir=state_dir,
        dashboard_url=base_url,
        timeout=timeout,
        chat_key=chat_id or user_id,
    )
    return PanelPost(endpoint, payload)



def handle_callback(
    callback_data: str,
    *,
    user_id: Any,
    allowed_user_id_raw: Any,
    dashboard_url: Optional[str] = None,
    state_dir: Optional[Union[str, Path]] = None,
    workspace_root: Optional[Union[str, Path]] = None,
    course: Optional[str] = None,
    msg_dt: Optional[datetime] = None,
    now_dt: Optional[datetime] = None,
    stale_minutes: Union[int, float] = DEFAULT_STALE_MINUTES,
    chat_id: Any = None,
    timeout: int = 10,
) -> Optional[Dict[str, Any]]:
    """Forward authorized inline approval/reject/revert callbacks to Dashboard API."""
    if not is_authorized_user(user_id, allowed_user_id_raw):
        _log_unauthorized("callback", user_id, chat_id=chat_id)
        return None

    # Exempt per Hibernate Stale-Command Guard ("callback" / "staging_approval")
    if is_stale_command(
        msg_dt, now_dt=now_dt, stale_minutes=stale_minutes, kind="callback"
    ):
        return None

    try:
        kind, action, item_id, cb_course = _decode_callback_data(callback_data)
    except ValueError as exc:
        return {"ok": False, "text": f"⚠️ {exc}", "message": str(exc)}

    selected_course = str(course or cb_course or "").strip()
    base_url = _normalize_dashboard_url(dashboard_url)

    endpoint = ""
    payload: Dict[str, Any] = {}

    ctx = CallbackContext(action=action, allowed_user_id_raw=allowed_user_id_raw, base_url=base_url, callback_data=callback_data, cb_course=cb_course, chat_id=chat_id, course=course, dashboard_url=dashboard_url, endpoint=endpoint, item_id=item_id, kind=kind, msg_dt=msg_dt, now_dt=now_dt, payload=payload, selected_course=selected_course, stale_minutes=stale_minutes, state_dir=state_dir, timeout=timeout, user_id=user_id, workspace_root=workspace_root)
    handler = CALLBACK_KINDS.get(kind)
    if handler is None:
        return {
            "ok": False,
            "kind": kind,
            "action": action,
            "text": f"⚠️ Bilinmeyen onay kategorisi: {kind}",
            "message": f"Unknown callback kind: {kind}",
        }
    res = handler(ctx)
    if not isinstance(res, PanelPost):
        return res
    endpoint, payload = res.endpoint, res.payload
    for _k, _v in res.changed.items():
        if _k == 'kind':
            kind = _v
        elif _k == 'action':
            action = _v
        elif _k == 'item_id':
            item_id = _v
        elif _k == 'base_url':
            base_url = _v
        elif _k == 'timeout':
            timeout = _v

    ok, code, data, err = _http_json(
        "POST", f"{base_url}{endpoint}", payload=payload, timeout=timeout
    )
    resp_msg = (
        str(data.get("message"))
        if isinstance(data, dict) and data.get("message")
        else (err or ("İşlem tamamlandı." if ok else "İşlem başarısız."))
    )
    prefix = "✅ " if ok else "❌ "
    return {
        "ok": ok,
        "kind": kind,
        "action": action,
        "item_id": item_id,
        "endpoint": endpoint,
        "payload": payload,
        "status_code": code,
        "response": data,
        "text": f"{prefix}{resp_msg}",
        "message": resp_msg,
    }

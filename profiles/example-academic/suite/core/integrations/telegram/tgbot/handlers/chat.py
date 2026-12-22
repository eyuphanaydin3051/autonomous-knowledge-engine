"""Free-text and file messages: direct file send, write-approval cards, read-free workspace agent, dev/agent session continuation."""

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
from tgbot.state.chat_model import (  # noqa: F401
    _get_selected_chat_model,
)
from tgbot.services.views import (  # noqa: F401
    COMMAND_CATALOG_TEXT,
    _handle_usage_command,
)
from tgbot.services.stale import (  # noqa: F401
    _format_wake_prefix,
    _register_stale_action,
)
from tgbot.services.runners import (  # noqa: F401
    _model_fallback_note,
    _run_light_model_chain,
    _with_model_fallback_note,
)
from tgbot.services.panel_client import (  # noqa: F401
    _fetch_courses,
    _normalize_dashboard_url,
)
from tgbot.services.menus import (  # noqa: F401
    _build_cancel_menu,
)
from tgbot.services.jobs import (  # noqa: F401
    _collect_health_snapshot,
    _lookup_session_metadata,
    extract_conversation_id,
)
from tgbot.services.files import (  # noqa: F401
    _handle_file_send_request,
    claim_inbox_file_for_agent,
    ingest_telegram_file,
)
from tgbot.services.dispatch import (  # noqa: F401
    _build_agent_dispatch_card,
)
from tgbot.services.dev import (  # noqa: F401
    _build_system_task_card,
    _dev_session_is_fresh,
    _dev_turn_chain,
)
from tgbot.services.config import (  # noqa: F401
    CORE_ROOT,
    DEFAULT_STALE_MINUTES,
    _log_unauthorized,
    _profile_courses,
    is_authorized_user,
    is_stale_command,
)
from tgbot.domain.models import (  # noqa: F401
    DEFAULT_LIGHT_FALLBACKS,
    DEFAULT_LIGHT_PRIMARY,
)
from tgbot.domain.intents import (  # noqa: F401
    _APPROVAL_BUTTON_CUE_RE,
    _PATH_B_PATTERNS,
    classify_intent,
    is_file_send_request,
    is_usage_query,
)
from tgbot.domain.courses import (  # noqa: F401
    _detect_course_in_text,
)

logger = logging.getLogger("ake.telegram.router")

def handle_file_message(
    *,
    user_id: Any,
    allowed_user_id_raw: Any,
    file_name: str,
    file_size: Optional[int] = None,
    mime_type: str = "",
    kind: str = "document",
    caption: str = "",
    course: str = "",
    file_bytes: Optional[bytes] = None,
    local_path: Optional[Union[str, Path]] = None,
    file_id: str = "",
    msg_dt: Optional[datetime] = None,
    now_dt: Optional[datetime] = None,
    stale_minutes: Union[int, float] = DEFAULT_STALE_MINUTES,
    dashboard_url: Optional[str] = None,
    chat_id: Any = None,
    timeout: int = 30,
) -> Optional[Dict[str, Any]]:
    """Authorize and ingest Telegram PDF/photo uploads (exempt from stale guard)."""
    if not is_authorized_user(user_id, allowed_user_id_raw):
        _log_unauthorized("file_upload", user_id, chat_id=chat_id)
        return None

    # Exempt per Hibernate Stale-Command Guard ("file_upload")
    if is_stale_command(
        msg_dt, now_dt=now_dt, stale_minutes=stale_minutes, kind="file_upload"
    ):
        return None

    return ingest_telegram_file(
        file_name=file_name,
        file_size=file_size,
        mime_type=mime_type,
        kind=kind,
        caption=caption,
        course=course,
        file_bytes=file_bytes,
        local_path=local_path,
        file_id=file_id,
        dashboard_url=dashboard_url,
        timeout=timeout,
    )


FALLTHROUGH = object()


class ChatTurn:
    """Values prepared once per message (paths, courses, intent, model chain, reply target)."""

    def __init__(self, **values: Any) -> None:
        self.__dict__.update(values)


def _route_session_continuation(turn: ChatTurn) -> Any:
    """Reply to an agent conversation (`agy --conversation` / `claude --resume`) or to a dev-session message."""
    agy_exe_cfg = turn.agy_exe_cfg
    attached_files = turn.attached_files
    chat_id = turn.chat_id
    conv_id = turn.conv_id
    eff_state_dir = turn.eff_state_dir
    eff_ws_root = turn.eff_ws_root
    execute = turn.execute
    intent = turn.intent
    light_primary = turn.light_primary
    model_chain = turn.model_chain
    reply_dev_sess = turn.reply_dev_sess
    runner = turn.runner
    text = turn.text
    timeout = turn.timeout
    user_id = turn.user_id
    wake_prefix = turn.wake_prefix
    if conv_id is not None and reply_dev_sess is None:
        session_meta = _lookup_session_metadata(eff_state_dir, conv_id)
        if not session_meta and eff_state_dir is not None:
            ag_cur = dev_sessions.get_active_agent_session(eff_state_dir, chat_id or user_id)
            if isinstance(ag_cur, dict) and str(ag_cur.get("conversation_id") or "") == conv_id:
                session_meta = {
                    "Target": ag_cur.get("target"),
                    "Model": ag_cur.get("model"),
                    "Timestamp": ag_cur.get("timestamp"),
                }
        resume_cmd = f"agy --conversation {conv_id}"
        orig_model = str(session_meta.get("Model") or "").strip()
        continuation_meta = {
            "conversation_id": conv_id,
            "resume_cmd": resume_cmd,
            "target": session_meta.get("Target"),
            "original_model": orig_model or None,
        }

        # Auto-attach any pending/staged Telegram inbox files or attached media
        chat_key = chat_id or user_id
        mem_c = _get_chat_memory(chat_key)
        cont_file_paths: List[str] = []
        pending_tok = str(mem_c.get("last_inbox_token") or "").strip()
        if pending_tok and eff_ws_root is not None:
            claimed = claim_inbox_file_for_agent(eff_ws_root, pending_tok)
            if claimed:
                _update_chat_memory(chat_key, inbox_token="", inbox_file_name="")
                abs_p = str(claimed.get("absPath") or "").strip()
                if abs_p:
                    cont_file_paths.append(abs_p)
        if eff_ws_root is not None:
            ws_p = Path(eff_ws_root).resolve()
            for lf in mem_c.get("last_files") or []:
                lf_s = str(lf or "").strip()
                if "telegram_agent_files" in lf_s.replace("\\", "/"):
                    cand_p = Path(lf_s)
                    if not cand_p.is_absolute():
                        cand_p = (ws_p / cand_p).resolve()
                    if cand_p.is_file() and str(cand_p) not in cont_file_paths:
                        cont_file_paths.append(str(cand_p))
        for af in attached_files or []:
            af_s = str(af or "").strip()
            if af_s and af_s not in cont_file_paths:
                cont_file_paths.append(af_s)

        files_block = ""
        if cont_file_paths:
            files_block = (
                "\nAttached / staged user file(s) from Telegram:\n"
                + "\n".join(f"- {p}" for p in cont_file_paths)
                + "\n"
            )

        cont_models = list(model_chain)
        if orig_model and orig_model not in cont_models:
            cont_models = [orig_model] + cont_models
        elif orig_model and cont_models and cont_models[0] != orig_model:
            cont_models = [orig_model] + [m for m in cont_models if m != orig_model]

        cont_prompt = (
            "SCOPED FOLLOW-UP (Telegram conversation continuation): Stay strictly within the scope "
            "of this conversation and the user's request; do not delete or modify unrelated workspace files."
            f"{files_block}\n"
            f"User follow-up: {str(text or '').strip()}"
        )
        t_before_cont = time.time()
        run_res: Dict[str, Any] = {"ok": False, "executed": False}
        if execute or runner is not None:
            run_res = _run_light_model_chain(
                prompt=cont_prompt,
                models=cont_models,
                conversation_id=conv_id,
                agy_exe_cfg=agy_exe_cfg,
                runner=runner,
                timeout=max(timeout, 600),
                cwd=eff_ws_root,
                allow_tools=True,
                stop_on_timeout=True,
            )

        used_cont_model = str(run_res.get("model") or cont_models[0])
        if eff_state_dir is not None:
            dev_sessions.touch_active_agent_session(
                eff_state_dir,
                chat_id or user_id,
                conversation_id=conv_id,
                model=used_cont_model,
                increment_turn=bool(run_res.get("ok")),
            )

        # Detect any newly created or revised PDF during this continuation turn
        revised_pdf_path: Optional[str] = None
        if execute and eff_ws_root is not None:
            try:
                ws_scan = Path(eff_ws_root).resolve()
                newest_mtime = 0.0
                for p_pdf in ws_scan.rglob("*.pdf"):
                    parts_low = {pt.lower() for pt in p_pdf.parts}
                    if parts_low & {".agent", ".git", "node_modules", "__pycache__", ".venv"}:
                        continue
                    try:
                        mt = p_pdf.stat().st_mtime
                    except OSError:
                        continue
                    if mt >= (t_before_cont - 2.0) and mt > newest_mtime:
                        newest_mtime = mt
                        revised_pdf_path = str(p_pdf)
            except Exception:
                revised_pdf_path = None

        if run_res.get("ok") and run_res.get("response"):
            reply_txt = wake_prefix + (
                f"🤖 [Ajan: {conv_id[:8]}] ({used_cont_model})\n\n"
                f"{str(run_res['response']).strip()}\n\n"
                "💬 Ajan oturumu aktif — ekleme/revizyon için yazın, normal sohbete dönmek için /bitir."
            )
        else:
            reply_txt = wake_prefix + (
                f"🔗 Oturum devam bağlamı algılandı (`{conv_id}`).\n"
                f"Komut: `{resume_cmd}`\n"
                f"İstek kaydedildi: {str(text or '').strip()}"
            )

        cont_buttons = [
            [
                {"text": "✅ Oturumu Kapat (/bitir)", "callback_data": "dv:cl:_agent"},
                {"text": "📋 Oturumlar", "callback_data": "dv:ls:all"},
            ]
        ]

        return {
            "ok": True,
            "mode": "continuation",
            "read_only": False,
            "conversation_id": conv_id,
            "agent_conversation_id": conv_id,
            "resume_cmd": resume_cmd,
            "continuation": continuation_meta,
            "attached_files": cont_file_paths,
            "model": used_cont_model,
            "fallbacks": cont_models[1:],
            "prompt": cont_prompt,
            "executed": bool(run_res.get("executed")),
            "send_document_path": revised_pdf_path,
            "buttons": cont_buttons,
            "text": reply_txt,
            "message": reply_txt,
        }

    # --- TWO-WAY DEV SESSION ROUTING (Reply to bot dev message OR active pinned dev session) ---
    if eff_state_dir is not None and not attached_files:
        target_dev_sess = reply_dev_sess
        if target_dev_sess is None and intent != "cancel_action" and not is_file_send_request(str(text or "")):
            target_dev_sess = dev_sessions.get_active_session(eff_state_dir, chat_id or user_id)
            if target_dev_sess is not None and not _dev_session_is_fresh(target_dev_sess):
                # A days-old pinned session must not swallow unrelated questions; Reply still resumes it.
                dev_sessions.close_session(eff_state_dir, chat_id or user_id, target_dev_sess["session_id"])
                target_dev_sess = None
        if target_dev_sess is not None:
            dev_sessions.set_active_session(eff_state_dir, chat_id or user_id, target_dev_sess["session_id"])
            dev_chain = _dev_turn_chain(eff_state_dir, target_dev_sess, light_primary)
            res_dev = dev_sessions.run_dev_turn(
                state_dir=eff_state_dir,
                workspace_root=eff_ws_root or CORE_ROOT,
                engine_root=CORE_ROOT,
                session_id=target_dev_sess["session_id"],
                user_message=str(text or "").strip(),
                model_chain=dev_chain,
                agy_exe_cfg=agy_exe_cfg,
                run_chain_fn=_run_light_model_chain,
                runner=runner,
                timeout=900,
            )
            res_dev = _with_model_fallback_note(res_dev, dev_chain[0])
            if wake_prefix and res_dev.get("text"):
                res_dev["text"] = wake_prefix + res_dev["text"]
            return res_dev

    return FALLTHROUGH


def _route_fast_paths(turn: ChatTurn) -> Any:
    """0-token and card routes: file send, cancel, system task card, write-approval card, quota, command help."""
    agy_exe_cfg = turn.agy_exe_cfg
    attached_files = turn.attached_files
    base_url = turn.base_url
    chat_id = turn.chat_id
    config = turn.config
    courses = turn.courses
    eff_dash_url = turn.eff_dash_url
    eff_state_dir = turn.eff_state_dir
    eff_ws_root = turn.eff_ws_root
    intent = turn.intent
    now_dt = turn.now_dt
    runner = turn.runner
    state_dir = turn.state_dir
    text = turn.text
    user_id = turn.user_id
    wake_prefix = turn.wake_prefix
    if not attached_files and is_file_send_request(str(text or "")):
        return _handle_file_send_request(
            str(text or ""),
            courses=courses,
            workspace_root=eff_ws_root,
            chat_key=chat_id or user_id,
            wake_prefix=wake_prefix,
        )

    # --- CANCEL / STOP ACTION (Natural language "iptal et", "kuyruktan çıkar", "durdur") ---
    if intent == "cancel_action":
        return _build_cancel_menu(
            query_hint=str(text or ""),
            user_id=user_id,
            chat_id=chat_id,
            dashboard_url=base_url,
            state_dir=Path(eff_state_dir).resolve() if eff_state_dir else None,
            workspace_root=Path(eff_ws_root).resolve() if eff_ws_root else None,
            wake_prefix=wake_prefix,
        )

    # --- SYSTEM TASK: automation work without a course -> approval card for a dev session ---
    if not attached_files and intent == "system_task":
        card = _build_system_task_card(str(text or ""), chat_key=chat_id or user_id)
        if wake_prefix:
            card["text"] = wake_prefix + card["text"]
        return card

    # --- PATH B: Write-Approved Agent Dispatch (Inline Approval Required) ---
    if not attached_files and intent == "agent_dispatch":
        card = _build_agent_dispatch_card(
            str(text or ""),
            courses=courses,
            dashboard_url=eff_dash_url,
            workspace_root=eff_ws_root,
            config=config,
            chat_key=chat_id or user_id,
        )
        if wake_prefix:
            card["text"] = wake_prefix + card["text"]
        return card

    # --- Fast deterministic path for agy quota/usage queries (0-token) ---
    if not attached_files and is_usage_query(str(text or "")):
        return _handle_usage_command(
            agy_exe_cfg=agy_exe_cfg,
            state_dir=state_dir,
            now_dt=now_dt,
            wake_prefix=wake_prefix,
            runner=runner,
        )

    # --- Fast deterministic path for pure command list questions (0-token) ---
    if not attached_files and re.search(r"(?i)(komutlar[ıi]\s+[oö]zetle|komut\s+listesi|hangi\s+komutlar)", str(text or "")):
        reply_txt = wake_prefix + COMMAND_CATALOG_TEXT
        return {
            "ok": True,
            "mode": "system_status_help",
            "intent": "system_status_help",
            "read_only": True,
            "tokens_used": 0,
            "executed": False,
            "text": reply_txt,
            "message": reply_txt,
        }

    return FALLTHROUGH


def _answer_with_workspace_agent(turn: ChatTurn) -> Any:
    """Read-free workspace agent answer (photos included), memory update and follow-up approval buttons."""
    agy_exe_cfg = turn.agy_exe_cfg
    attached_files = turn.attached_files
    chat_id = turn.chat_id
    config = turn.config
    courses = turn.courses
    eff_dash_url = turn.eff_dash_url
    eff_state_dir = turn.eff_state_dir
    eff_ws_root = turn.eff_ws_root
    execute = turn.execute
    light_fallbacks = turn.light_fallbacks
    light_primary = turn.light_primary
    model_chain = turn.model_chain
    reply_to_text = turn.reply_to_text
    runner = turn.runner
    text = turn.text
    timeout = turn.timeout
    user_id = turn.user_id
    wake_prefix = turn.wake_prefix
    chat_key = chat_id or user_id
    mem = _get_chat_memory(chat_key)
    active_cid = str(mem.get("conversation_id") or "").strip() or None
    explicit_user_course = _detect_course_in_text(str(text or ""), courses)
    snapshot = _collect_health_snapshot(eff_dash_url, eff_state_dir, eff_ws_root)
    snap_compact = json.dumps(
        {
            "lock": snapshot.get("lock"),
            "quota": snapshot.get("quota"),
            "queueCount": snapshot.get("queueCount", 0),
            "stagingPendingCount": snapshot.get("stagingPendingCount", 0),
            "reviewPendingCount": snapshot.get("reviewPendingCount", 0),
            "quarantineCount": snapshot.get("quarantineCount", 0),
        },
        ensure_ascii=False,
    )

    attached_block = ""
    if attached_files:
        file_lines = "\n".join(f"- {fp}" for fp in attached_files)
        attached_block = (
            "\nUser attached the following image/file(s) — READ AND INSPECT EVERY ONE OF THEM using your file reading tool:\n"
            f"{file_lines}\n"
        )

    reply_ctx_block = f"\nUser is replying to previous message:\n{reply_to_text[:600]}\n" if reply_to_text else ""

    ws_disp = str(eff_ws_root or "<workspace>")
    if explicit_user_course:
        course_protocol_block = (
            f"- COURSE & RESOURCE PROTOCOL: The user explicitly referenced **{explicit_user_course}**. "
            f"BEFORE solving or answering, inspect relevant lecture notes, formulas, policy, and solved examples inside `{ws_disp}\\{explicit_user_course}\\` so your answer strictly follows that course's notation and methods. "
            f"Start your answer with `{explicit_user_course.replace('_', ' ')} — ...`."
        )
    else:
        course_protocol_block = (
            f"- MANDATORY 3-STEP COURSE & RESOURCE PROTOCOL (NO DEFAULT COURSE! Active courses: {', '.join(courses)}):\n"
            f"  1. IDENTIFY THE COURSE FIRST: Analyze the question and every attached image/file (topic, equations, symbols, terminology) and, if needed, inspect course folder names/syllabi in `{ws_disp}\\`. NEVER assume a default course (like the first configured one) and NEVER blindly inherit a previous chat turn's course if the topic changed.\n"
            f"  2. USE THAT COURSE'S OWN RESOURCES BEFORE SOLVING: Once you identify the course (e.g., `XX_101`), search and read the relevant lecture notes, formulas, notation, and examples inside `{ws_disp}\\<COURSE>\\` BEFORE writing your solution. Do NOT search unrelated course folders.\n"
            "  3. STATE THE COURSE EXPLICITLY (OR ASK IF AMBIGUOUS): Begin your answer with the exact course code (e.g., `XX 101 — ...`). If the question/image genuinely does NOT contain enough information to determine which course it belongs to, do NOT guess a default — start with `[DERS: BELIRSIZ]` and ask the user which course it belongs to."
        )

    agent_prompt = (
        "You are the Autonomous Knowledge Engine (AKE) Telegram assistant operating directly inside the user's university academic workspace.\n"
        "MODE: READ-FREE, WRITE-APPROVED (Okuma Serbest, Yazma Onaylı).\n"
        f"- You have FULL READ ACCESS to the entire workspace (`{ws_disp}`): freely search directories, read `.md`, `.tex`, `.pdf`, `.xlsx`/`.xlsm`, `.m`, `.py`, `.json`, and images, or run read-only inspection commands to verify facts accurately.\n"
        "- STRICT WRITE PROHIBITION: Do NOT edit, create, move, delete, or compile any workspace files in this read-only chat turn. If the user's request includes creating/editing/compiling a file or PDF, simply end with one short sentence: 'Dosya oluşturma, PDF derleme ve Telegram'dan gönderim için aşağıdaki onay butonundan model seçebilirsiniz.' NEVER claim that you cannot send files on Telegram and NEVER ask the user to manually type `/ajan`, because 1-click approval buttons and automatic Telegram PDF delivery are attached automatically.\n"
        f"{course_protocol_block}\n"
        "- FAST PATH: If the message is small talk, an acknowledgement, a remark about the system/device, or otherwise needs no course material, answer directly from this prompt and the telemetry below WITHOUT reading files or running tools; the course protocol above applies only to academic or project questions. For project/status questions, read only the relevant `*/04_Proje/proje_kisitlari.json` and README files, not lecture notes.\n"
        "- Answer concisely and accurately in Turkish. Cite filenames (plain names, NOT `file:///` links).\n"
        "- TELEGRAM FORMATTING: Never output raw LaTeX (`$...$`, `$$...$$`, `\\frac`, `\\begin{bmatrix}`) or `file:///` links. Use clean plain text and readable Unicode math symbols (d₁, d₂, ×, ≈, ⇒, ∑, √, ², ⁻⁶, ≤, ≥).\n"
        f"- Live system telemetry (if needed): {snap_compact}\n"
        f"{reply_ctx_block}"
        f"{attached_block}\n"
        f"User message: {str(text or '').strip()}\n"
    )

    eff_timeout = timeout
    if attached_files or any(k in light_primary.lower() for k in ("neon", "opus", "sonnet")):
        eff_timeout = max(timeout, 240)

    run_res: Dict[str, Any] = {"ok": False, "executed": False}
    if execute or runner is not None:
        run_res = _run_light_model_chain(
            prompt=agent_prompt,
            models=model_chain,
            conversation_id=active_cid,
            agy_exe_cfg=agy_exe_cfg,
            runner=runner,
            timeout=eff_timeout,
            cwd=eff_ws_root,
            allow_tools=True,
        )
        # If resuming an old conversation failed, retry once as a fresh conversation
        if (not run_res.get("ok")) and active_cid:
            run_res = _run_light_model_chain(
                prompt=agent_prompt,
                models=model_chain,
                conversation_id=None,
                agy_exe_cfg=agy_exe_cfg,
                runner=runner,
                timeout=eff_timeout,
                cwd=eff_ws_root,
                allow_tools=True,
            )

    new_cid = str(run_res.get("conversation_id") or active_cid or "").strip()
    resp_text_clean = str(run_res.get("response") or "").strip() if run_res.get("ok") else ""
    reply_ambiguous = bool(re.search(r"\[DERS:\s*BEL[İI]RS[İI]Z\]", resp_text_clean, re.IGNORECASE))
    reply_course = "" if reply_ambiguous else _detect_course_in_text(resp_text_clean, courses, allow_bare_digits=False)
    refers_to_prev = bool(
        reply_to_text
        or re.search(r"(?i)(bu\s+sohbet|az\s+[oö]nce|[çc][oö]zd[uü][gğ][uü]n|yukar[ıi]da|devam|bunu|ayn[ıi]\s+soru)", str(text or ""))
    )
    if explicit_user_course:
        detected_course = explicit_user_course
    elif reply_course:
        detected_course = reply_course
    elif (not reply_ambiguous) and refers_to_prev and not attached_files:
        detected_course = str(mem.get("last_course") or "")
    else:
        detected_course = ""

    _update_chat_memory(
        chat_key,
        course=detected_course,
        clear_course=(reply_ambiguous or (not detected_course and bool(attached_files))),
        user_text=str(text or "").strip(),
        conversation_id=new_cid,
        last_reply=resp_text_clean if resp_text_clean else None,
        last_media_files=list(attached_files) if attached_files else None,
    )

    if run_res.get("ok") and run_res.get("response"):
        reply_txt = wake_prefix + str(run_res["response"])
        fb_note = _model_fallback_note(model_chain[0] if model_chain else light_primary, run_res)
        if fb_note:
            reply_txt = f"{reply_txt}\n\n{fb_note}"
    else:
        reply_txt = wake_prefix + (
            "⚠️ Yanıt oluşturulurken zaman aşımı veya model hatası oluştu. Lütfen tekrar deneyin veya `/ajan <görev>` ile doğrudan ajana devredin."
        )

    # If the user also requested a write/PDF/LaTeX action in this read-only turn (or the agent explicitly pointed to the approval button), attach 1-click write-approval buttons!
    followup_buttons: Optional[List[List[Dict[str, str]]]] = None
    needs_approval_buttons = bool(
        _PATH_B_PATTERNS.search(str(text or ""))
        or _APPROVAL_BUTTON_CUE_RE.search(resp_text_clean)
    )
    if run_res.get("ok") and resp_text_clean and needs_approval_buttons:
        card = _build_agent_dispatch_card(
            f"{str(text or '').strip()} (bu sohbetteki çözümü kullan)",
            courses=courses,
            dashboard_url=eff_dash_url,
            workspace_root=eff_ws_root,
            config=config,
            chat_key=chat_key,
        )
        followup_buttons = card.get("buttons")
        card_course = str((card.get("spec") or {}).get("course") or "").strip()
        if card.get("needs_course") or not card_course:
            reply_txt = (
                f"{reply_txt}\n\n"
                "❓ Hedef ders otomatik belirlenemedi (varsayılan ders kapalı). PDF/dosya işlemini başlatmak için aşağıdan doğru dersi seçin:"
            )
        else:
            reply_txt = (
                f"{reply_txt}\n\n"
                f"📂 Hedef ders: {card_course} (yanlışsa '📂 Ders: {card_course}' butonundan değiştirebilirsiniz)"
            )

    return {
        "ok": bool(run_res.get("ok")),
        "mode": "read_free_agent",
        "intent": "media_qa" if attached_files else "read_free_agent",
        "read_only": True,
        "course": detected_course or None,
        "conversation_id": new_cid or None,
        "model": run_res.get("model") or light_primary,
        "fallbacks": light_fallbacks,
        "executed": bool(run_res.get("executed")),
        "buttons": followup_buttons,
        "text": reply_txt,
        "message": reply_txt,
    }


def handle_health_chat(
    text: str,
    *,
    user_id: Any,
    allowed_user_id_raw: Any,
    reply_to_text: Optional[str] = None,
    reply_to_message_id: Optional[int] = None,
    config: Optional[Dict[str, Any]] = None,
    dashboard_url: Optional[str] = None,
    state_dir: Optional[Union[str, Path]] = None,
    workspace_root: Optional[Union[str, Path]] = None,
    msg_dt: Optional[datetime] = None,
    now_dt: Optional[datetime] = None,
    stale_minutes: Union[int, float] = DEFAULT_STALE_MINUTES,
    execute: bool = False,
    runner: Optional[Callable[[List[str]], Tuple[int, str, str]]] = None,
    chat_id: Any = None,
    timeout: int = 120,
    attached_files: Optional[Sequence[str]] = None,
) -> Optional[Dict[str, Any]]:
    """Tier 3: Direct file send, write-approved agent dispatch, or unrestricted read-only workspace agent."""
    if not is_authorized_user(user_id, allowed_user_id_raw):
        _log_unauthorized("health_chat", user_id, chat_id=chat_id)
        return None

    eff_dash_url = dashboard_url
    if not eff_dash_url and isinstance(config, dict) and isinstance(config.get("dashboard"), dict):
        eff_dash_url = config["dashboard"].get("base_url")
    eff_state_dir = state_dir or (config.get("state_dir") if isinstance(config, dict) else None)
    eff_ws_root = workspace_root or (config.get("workspace_root") if isinstance(config, dict) else None)

    base_url = _normalize_dashboard_url(eff_dash_url)
    courses = _fetch_courses(base_url, timeout=4) or _profile_courses()
    intent = classify_intent(str(text or ""), courses=courses)

    was_delayed = is_stale_command(
        msg_dt, now_dt=now_dt, stale_minutes=stale_minutes, kind="command"
    )
    wake_prefix = ""
    if was_delayed:
        if intent in ("agent_dispatch", "system_task"):
            token, buttons = _register_stale_action(
                {
                    "type": "chat",
                    "text": str(text or ""),
                    "reply_to_text": reply_to_text,
                    "dashboard_url": eff_dash_url,
                    "state_dir": str(eff_state_dir) if eff_state_dir else None,
                    "workspace_root": str(eff_ws_root) if eff_ws_root else None,
                }
            )
            msg = (
                f"⏳ Eylem mesajınız bilgisayar uykudayken gelmiş (>{stale_minutes} dk).\n"
                "Güvenlik gereği otomatik çalıştırılmadı. Şimdi işleme almak ister misiniz?"
            )
            return {
                "ok": False,
                "stale": True,
                "skipped": True,
                "stale_token": token,
                "buttons": buttons,
                "text": msg,
                "message": msg,
            }
        wake_prefix = _format_wake_prefix(msg_dt)

    cfg_models = (
        config.get("models")
        if isinstance(config, dict) and isinstance(config.get("models"), dict)
        else {}
    )
    light_primary = _get_selected_chat_model(
        eff_state_dir,
        fallback_default=str(cfg_models.get("light_primary") or DEFAULT_LIGHT_PRIMARY).strip(),
    )
    raw_fb = cfg_models.get("light_fallbacks")
    if isinstance(raw_fb, list) and raw_fb:
        light_fallbacks = [str(x).strip() for x in raw_fb if str(x).strip()]
    else:
        light_fallbacks = list(DEFAULT_LIGHT_FALLBACKS)
    cfg_default_light = str(cfg_models.get("light_primary") or DEFAULT_LIGHT_PRIMARY).strip()
    if cfg_default_light != light_primary and cfg_default_light not in light_fallbacks:
        light_fallbacks = [cfg_default_light] + light_fallbacks
    model_chain = [light_primary] + [m for m in light_fallbacks if m != light_primary]

    cfg_paths = (
        config.get("paths")
        if isinstance(config, dict) and isinstance(config.get("paths"), dict)
        else {}
    )
    agy_exe_cfg = str(cfg_paths.get("agy_exe") or "auto").strip() or "auto"

    reply_dev_sess = (
        dev_sessions.find_session_by_message_id(eff_state_dir, reply_to_message_id)
        if (eff_state_dir is not None and reply_to_message_id)
        else None
    )

    conv_id = extract_conversation_id(reply_to_text)
    if conv_id is None and reply_dev_sess is None and eff_state_dir is not None:
        if reply_to_message_id:
            conv_id = dev_sessions.find_agent_conv_by_message_id(eff_state_dir, reply_to_message_id)
        if conv_id is None and intent != "cancel_action" and not is_file_send_request(str(text or "")):
            active_agent_sess = dev_sessions.get_active_agent_session(eff_state_dir, chat_id or user_id)
            if isinstance(active_agent_sess, dict):
                conv_id = str(active_agent_sess.get("conversation_id") or "").strip() or None

    turn = ChatTurn(agy_exe_cfg=agy_exe_cfg, allowed_user_id_raw=allowed_user_id_raw, attached_files=attached_files, base_url=base_url, cfg_default_light=cfg_default_light, cfg_models=cfg_models, cfg_paths=cfg_paths, chat_id=chat_id, config=config, conv_id=conv_id, courses=courses, dashboard_url=dashboard_url, eff_dash_url=eff_dash_url, eff_state_dir=eff_state_dir, eff_ws_root=eff_ws_root, execute=execute, intent=intent, light_fallbacks=light_fallbacks, light_primary=light_primary, model_chain=model_chain, msg_dt=msg_dt, now_dt=now_dt, raw_fb=raw_fb, reply_dev_sess=reply_dev_sess, reply_to_message_id=reply_to_message_id, reply_to_text=reply_to_text, runner=runner, stale_minutes=stale_minutes, state_dir=state_dir, text=text, timeout=timeout, user_id=user_id, wake_prefix=wake_prefix, was_delayed=was_delayed, workspace_root=workspace_root)
    for phase in (_route_session_continuation, _route_fast_paths, _answer_with_workspace_agent):
        res = phase(turn)
        if res is not FALLTHROUGH:
            return res
    return None

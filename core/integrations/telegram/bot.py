#!/usr/bin/env python3
"""Long-polling Telegram bot runner for Autonomous Knowledge Engine (Phase 6A).

Bridges private Telegram commands, inline approval callbacks, <=50 MB file
uploads, and read-only health chat to the local Dashboard HTTP API via
`action_router.py`. Credentials are loaded exclusively from `.env` / environment
variables (`TELEGRAM_BOT_TOKEN`, `TELEGRAM_ALLOWED_USER_ID`).
"""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime
import json
import logging
import os
import re
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

TELEGRAM_PKG_DIR = Path(__file__).resolve().parent
CORE_ROOT = TELEGRAM_PKG_DIR.parent.parent.parent
if str(TELEGRAM_PKG_DIR) not in sys.path:
    sys.path.insert(0, str(TELEGRAM_PKG_DIR))

import action_router
import dev_sessions
import tg_formatter

logger = logging.getLogger("ake.telegram.bot")

_TRANSCRIPT_LOCK = threading.Lock()
_TRANSCRIPT_FILENAME = "telegram-messages.jsonl"
_PHOTO_QA_CAPTION_RE = re.compile(
    r"(?i)([çc][oö]z|anlat|a[çc][ıi]kla|nedir|nas[ıi]l|neden|bak\b|incele|kontrol|yorumla|do[gğ]ru\s*mu|yanl[ıi][sş]|hesapla|[oö]zetle|soru|yard[ıi]m|\?)"
)
_MEDIA_GROUP_BUFFER: Dict[str, Dict[str, Any]] = {}
_RESPONSE_META_KEYS = (
    "route",
    "intent",
    "action",
    "model",
    "course",
    "clear_chat",
    "staged",
    "inbox_token",
    "send_document_path",
    "error",
)


def _compact_buttons(buttons: Optional[List[List[Dict[str, str]]]]) -> Optional[List[List[str]]]:
    if not buttons:
        return None
    out: List[List[str]] = []
    for row in buttons:
        labels = [str(b.get("text") or "").strip() for b in row if str(b.get("text") or "").strip()]
        if labels:
            out.append(labels)
    return out or None


def _append_chat_transcript(
    state_dir: Any,
    *,
    event: str,
    user_id: Optional[int],
    chat_id: Any,
    message_id: Optional[int],
    request: Dict[str, Any],
    res: Optional[Dict[str, Any]],
    elapsed_ms: Optional[int] = None,
) -> None:
    """Persist user request + bot response pairs to `state_dir/telegram-messages.jsonl`."""
    try:
        sd = Path(str(state_dir)).resolve()
        sd.mkdir(parents=True, exist_ok=True)
        out_path = sd / _TRANSCRIPT_FILENAME

        resp_payload: Optional[Dict[str, Any]] = None
        if isinstance(res, dict):
            resp_text = str(res.get("text") or res.get("message") or "")
            meta = {k: res[k] for k in _RESPONSE_META_KEYS if k in res and res[k] is not None}
            resp_payload = {
                "ok": res.get("ok"),
                "text": resp_text,
            }
            btn_labels = _compact_buttons(res.get("buttons"))
            if btn_labels:
                resp_payload["buttons"] = btn_labels
            if meta:
                resp_payload["meta"] = meta

        record: Dict[str, Any] = {
            "ts": datetime.now().astimezone().isoformat(timespec="seconds"),
            "event": event,
            "user_id": user_id,
            "chat_id": chat_id,
            "message_id": message_id,
            "elapsed_ms": elapsed_ms,
            "request": request,
            "response": resp_payload,
        }
        line = json.dumps(record, ensure_ascii=False) + "\n"
        with _TRANSCRIPT_LOCK:
            with out_path.open("a", encoding="utf-8") as fh:
                fh.write(line)
    except Exception as exc:
        logger.warning("Failed to append Telegram transcript: %s", exc)


def _to_inline_markup(buttons: Optional[List[List[Dict[str, str]]]]) -> Any:
    """Convert button specification rows from `action_router` into `InlineKeyboardMarkup`."""
    if not buttons:
        return None
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup  # type: ignore

    rows = []
    for row in buttons:
        btn_row = []
        for btn in row:
            text = str(btn.get("text") or "").strip()
            cb = str(btn.get("callback_data") or "").strip()
            if text and cb:
                btn_row.append(InlineKeyboardButton(text=text, callback_data=cb))
        if btn_row:
            rows.append(btn_row)
    return InlineKeyboardMarkup(rows) if rows else None


def _is_private_authorized(update: Any, allowed_user_id_raw: str) -> Optional[int]:
    """Enforce private-chat-only + positive-integer `TELEGRAM_ALLOWED_USER_ID` gate."""
    chat = getattr(update, "effective_chat", None)
    user = getattr(update, "effective_user", None)
    if chat is None or user is None:
        return None
    # Group chats are never processed (matches /setjoingroups disabled policy).
    if str(getattr(chat, "type", "")).lower() != "private":
        logger.warning(
            "Ignored non-private Telegram chat update (chat_type=%r, user_id=%r)",
            getattr(chat, "type", None),
            getattr(user, "id", None),
        )
        return None
    uid = getattr(user, "id", None)
    if not action_router.is_authorized_user(uid, allowed_user_id_raw):
        return None
    return int(uid)


def check_runtime_readiness(
    config_arg: Optional[str] = None,
    env_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Inspect config + `.env` readiness without exposing raw secrets."""
    cfg = action_router.load_telegram_runtime_config(
        config_arg=config_arg,
        env_path=Path(env_path) if env_path else None,
        core_root=CORE_ROOT,
    )
    tg = cfg["telegram"]
    dash = cfg["dashboard"]
    env = cfg["env"]
    bot_token = env.get("bot_token", "")
    allowed_raw = env.get("allowed_user_id_raw", "")

    has_token = not action_router.is_missing_or_placeholder(bot_token)
    allowed_int = action_router._parse_strict_int(allowed_raw)
    has_allowed_id = bool(allowed_int is not None and allowed_int > 0)

    try:
        import telegram as ptb  # type: ignore

        ptb_version = getattr(ptb, "__version__", "installed")
        ptb_installed = True
    except ImportError:
        ptb_version = None
        ptb_installed = False

    ready = bool(tg["enabled"] and has_token and has_allowed_id and ptb_installed)
    reason = "ready"
    if not tg["enabled"]:
        reason = "telegram_disabled_in_config"
    elif not has_token:
        reason = "missing_bot_token"
    elif not has_allowed_id:
        reason = "missing_allowed_user_id"
    elif not ptb_installed:
        reason = "missing_python_telegram_bot"

    return {
        "ok": True,
        "ready": ready,
        "reason": reason,
        "enabled": bool(tg["enabled"]),
        "has_bot_token": has_token,
        "has_allowed_user_id": has_allowed_id,
        "ptb_installed": ptb_installed,
        "ptb_version": ptb_version,
        "poll_interval_sec": tg["poll_interval_sec"],
        "stale_command_minutes": tg["stale_command_minutes"],
        "dashboard_url": dash["base_url"],
        "config_path": cfg["config_path"],
    }


def _send_chunked_text(text: str, max_len: int = 3900) -> List[str]:
    clean = tg_formatter.format_for_telegram(str(text or "")) or "(Boş yanıt)"
    if len(clean) <= max_len:
        return [clean]
    chunks: List[str] = []
    cur = clean
    while cur:
        if len(cur) <= max_len:
            chunks.append(cur)
            break
        split_at = cur.rfind("\n", 0, max_len)
        if split_at <= 0:
            split_at = max_len
        chunks.append(cur[:split_at].rstrip())
        cur = cur[split_at:].lstrip()
    return chunks


def build_application(runtime_cfg: Dict[str, Any]) -> Any:
    """Construct configured `python-telegram-bot` v22+ `Application`."""
    from telegram.ext import (  # type: ignore
        Application,
        CallbackQueryHandler,
        CommandHandler,
        MessageHandler,
        filters,
    )

    tg = runtime_cfg["telegram"]
    dash_url = runtime_cfg["dashboard"]["base_url"]
    state_dir = runtime_cfg["state_dir"]
    ws_root = runtime_cfg["workspace_root"]
    stale_min = float(tg["stale_command_minutes"])
    allowed_raw = runtime_cfg["env"]["allowed_user_id_raw"]
    bot_token = runtime_cfg["env"]["bot_token"]

    async def on_command(update: Any, context: Any) -> None:
        uid = _is_private_authorized(update, allowed_raw)
        if uid is None:
            return
        msg = update.effective_message
        if msg is None or not msg.text:
            return
        raw_cmd = msg.text.strip().split()[0]
        cmd_name = raw_cmd.lstrip("/").split("@", 1)[0].lower()
        reply_msg = getattr(msg, "reply_to_message", None)
        reply_text = (
            str(getattr(reply_msg, "text", None) or getattr(reply_msg, "caption", None) or "").strip()
            if reply_msg is not None
            else None
        )
        if cmd_name in ("gelistir", "bakim"):
            try:
                if update.effective_chat is not None:
                    await context.bot.send_chat_action(chat_id=update.effective_chat.id, action="typing")
                if getattr(context, "args", None):
                    await msg.reply_text("🛠️ Geliştirme/bakım oturumu başlatıldı (Neon → Sonnet → Opus zinciri, 15 dk zaman aşımı). Sonuç veya soru oluştuğunda buraya düşecek...")
            except Exception:
                pass
        t0 = time.monotonic()
        res = await asyncio.to_thread(
            action_router.handle_command,
            cmd_name,
            user_id=uid,
            allowed_user_id_raw=allowed_raw,
            args=list(getattr(context, "args", None) or []),
            reply_to_text=reply_text,
            msg_dt=getattr(msg, "date", None),
            stale_minutes=stale_min,
            dashboard_url=dash_url,
            state_dir=state_dir,
            workspace_root=ws_root,
            chat_id=getattr(update.effective_chat, "id", None),
        )
        _append_chat_transcript(
            state_dir,
            event="command",
            user_id=uid,
            chat_id=getattr(update.effective_chat, "id", None),
            message_id=getattr(msg, "message_id", None),
            request={
                "command": cmd_name,
                "text": msg.text,
                "args": list(getattr(context, "args", None) or []),
                "reply_to": reply_text,
            },
            res=res if isinstance(res, dict) else None,
            elapsed_ms=int((time.monotonic() - t0) * 1000),
        )
        if res is None:
            return
        if res.get("clear_chat") and update.effective_chat is not None:
            # Best-effort cleanup of recent chat messages (Telegram allows deleting messages <48h old)
            try:
                cur_msg_id = int(getattr(msg, "message_id", 0) or 0)
                if cur_msg_id > 0:
                    start_id = max(1, cur_msg_id - 99)
                    ids_to_del = list(range(start_id, cur_msg_id + 1))
                    try:
                        await context.bot.delete_messages(
                            chat_id=update.effective_chat.id,
                            message_ids=ids_to_del,
                        )
                    except Exception:
                        for mid in reversed(ids_to_del[-40:]):
                            try:
                                await context.bot.delete_message(
                                    chat_id=update.effective_chat.id,
                                    message_id=mid,
                                )
                            except Exception:
                                pass
            except Exception as exc:
                logger.warning("Chat cleanup warning: %s", exc)
            markup = _to_inline_markup(res.get("buttons"))
            chunks = _send_chunked_text(res.get("text") or res.get("message") or "")
            for idx, chunk in enumerate(chunks):
                reply_markup = markup if idx == len(chunks) - 1 else None
                await context.bot.send_message(
                    chat_id=update.effective_chat.id,
                    text=chunk,
                    reply_markup=reply_markup,
                )
            return
        markup = _to_inline_markup(res.get("buttons"))
        chunks = _send_chunked_text(res.get("text") or res.get("message") or "")
        dev_sid = str(res.get("dev_session_id") or "").strip()
        agent_cid = str(res.get("agent_conversation_id") or "").strip()
        for idx, chunk in enumerate(chunks):
            reply_markup = markup if idx == len(chunks) - 1 else None
            sent_m = await msg.reply_text(chunk, reply_markup=reply_markup)
            if dev_sid and sent_m is not None:
                dev_sessions.register_bot_message_id(state_dir, dev_sid, getattr(sent_m, "message_id", None))
            if agent_cid and sent_m is not None:
                dev_sessions.register_agent_bot_message_id(state_dir, agent_cid, getattr(sent_m, "message_id", None))
        if res.get("restart_bot") or res.get("restart_dashboard"):
            dev_sessions.schedule_delayed_restart(
                restart_bot=bool(res.get("restart_bot")),
                restart_dashboard=bool(res.get("restart_dashboard")),
                delay_sec=3,
            )

    async def on_callback(update: Any, context: Any) -> None:
        _ = context
        uid = _is_private_authorized(update, allowed_raw)
        query = getattr(update, "callback_query", None)
        if uid is None or query is None:
            return
        msg = getattr(query, "message", None)
        cb_data = str(getattr(query, "data", "") or "")
        if cb_data.startswith("dv:rp:"):
            try:
                await query.answer(text="⏳ Seçiminiz agy oturumuna iletiliyor...")
                if update.effective_chat is not None:
                    await context.bot.send_chat_action(chat_id=update.effective_chat.id, action="typing")
            except Exception:
                pass
        t0 = time.monotonic()
        res = await asyncio.to_thread(
            action_router.handle_callback,
            cb_data,
            user_id=uid,
            allowed_user_id_raw=allowed_raw,
            dashboard_url=dash_url,
            state_dir=state_dir,
            workspace_root=ws_root,
            msg_dt=getattr(msg, "date", None),
            stale_minutes=stale_min,
            chat_id=getattr(update.effective_chat, "id", None),
        )
        _append_chat_transcript(
            state_dir,
            event="callback",
            user_id=uid,
            chat_id=getattr(update.effective_chat, "id", None),
            message_id=getattr(msg, "message_id", None) if msg is not None else None,
            request={"callback_data": cb_data},
            res=res if isinstance(res, dict) else None,
            elapsed_ms=int((time.monotonic() - t0) * 1000),
        )
        if res is None:
            return
        if not cb_data.startswith("dv:rp:"):
            await query.answer(text=(res.get("message") or "İşlem tamamlandı")[:180])
        markup = _to_inline_markup(res.get("buttons"))
        reply_txt = res.get("text") or res.get("message") or "Tamamlandı."
        dev_sid = str(res.get("dev_session_id") or "").strip()
        agent_cid = str(res.get("agent_conversation_id") or "").strip()
        if msg is not None:
            chunks = _send_chunked_text(reply_txt)
            edited_in_place = False
            if res.get("edit_message") and len(chunks) == 1:
                try:
                    await query.edit_message_text(chunks[0], reply_markup=markup)
                    edited_in_place = True
                except Exception as exc:
                    if "message is not modified" in str(exc).lower():
                        edited_in_place = True
                    else:
                        logger.warning("In-place edit failed, falling back to reply_text: %s", exc)
            if not edited_in_place:
                for idx, chunk in enumerate(chunks):
                    reply_markup = markup if idx == len(chunks) - 1 else None
                    sent_m = await msg.reply_text(chunk, reply_markup=reply_markup)
                    if dev_sid and sent_m is not None:
                        dev_sessions.register_bot_message_id(state_dir, dev_sid, getattr(sent_m, "message_id", None))
                    if agent_cid and sent_m is not None:
                        dev_sessions.register_agent_bot_message_id(state_dir, agent_cid, getattr(sent_m, "message_id", None))
            doc_path = res.get("send_document_path")
            if doc_path and Path(str(doc_path)).is_file():
                try:
                    with open(str(doc_path), "rb") as doc_fh:
                        await msg.reply_document(document=doc_fh, filename=Path(str(doc_path)).name)
                except Exception as exc:
                    logger.warning("Failed to send compiled PDF document '%s': %s", doc_path, exc)
        if res.get("restart_bot") or res.get("restart_dashboard"):
            dev_sessions.schedule_delayed_restart(
                restart_bot=bool(res.get("restart_bot")),
                restart_dashboard=bool(res.get("restart_dashboard")),
                delay_sec=3,
            )

    async def _process_media_qa(
        *,
        uid: int,
        chat_id: Any,
        anchor_msg: Any,
        caption: str,
        items: List[Dict[str, Any]],
        context: Any,
    ) -> None:
        media_dir = Path(str(state_dir)).resolve() / "telegram_chat_media"
        media_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        saved_paths: List[str] = []
        for idx, it in enumerate(items, start=1):
            ext = Path(str(it["file_name"])).suffix.lower() or ".jpg"
            out_p = media_dir / f"chat_{stamp}_{idx}_{it['file_id'][:8]}{ext}"
            out_p.write_bytes(it["raw_bytes"])
            saved_paths.append(str(out_p))

        try:
            if chat_id is not None:
                await context.bot.send_chat_action(chat_id=chat_id, action="typing")
        except Exception:
            pass

        t0 = time.monotonic()
        res = await asyncio.to_thread(
            action_router.handle_health_chat,
            caption,
            user_id=uid,
            allowed_user_id_raw=allowed_raw,
            config=runtime_cfg,
            dashboard_url=dash_url,
            state_dir=state_dir,
            workspace_root=ws_root,
            msg_dt=getattr(anchor_msg, "date", None),
            stale_minutes=stale_min,
            execute=True,
            chat_id=chat_id,
            attached_files=saved_paths,
        )
        _append_chat_transcript(
            state_dir,
            event="media_qa",
            user_id=uid,
            chat_id=chat_id,
            message_id=getattr(anchor_msg, "message_id", None),
            request={
                "caption": caption,
                "files": [Path(p).name for p in saved_paths],
                "count": len(saved_paths),
            },
            res=res if isinstance(res, dict) else None,
            elapsed_ms=int((time.monotonic() - t0) * 1000),
        )
        if res is None:
            return
        markup = _to_inline_markup(res.get("buttons"))
        chunks = _send_chunked_text(res.get("text") or res.get("message") or "")
        for idx, chunk in enumerate(chunks):
            reply_markup = markup if idx == len(chunks) - 1 else None
            await anchor_msg.reply_text(chunk, reply_markup=reply_markup)

    async def _stage_single_media_item(
        *,
        uid: int,
        chat_id: Any,
        msg: Any,
        item: Dict[str, Any],
    ) -> None:
        t0 = time.monotonic()
        res = await asyncio.to_thread(
            action_router.stage_telegram_inbox_file,
            user_id=uid,
            allowed_user_id_raw=allowed_raw,
            workspace_root=ws_root,
            dashboard_url=dash_url,
            file_name=item["file_name"],
            file_size=len(item["raw_bytes"]),
            mime_type=item["mime_type"],
            kind=item["kind"],
            caption=item["caption"],
            file_bytes=item["raw_bytes"],
            file_id=item["file_id"],
            chat_id=chat_id,
        )
        _append_chat_transcript(
            state_dir,
            event="media",
            user_id=uid,
            chat_id=chat_id,
            message_id=getattr(msg, "message_id", None),
            request={
                "kind": item["kind"],
                "file_name": item["file_name"],
                "file_size": len(item["raw_bytes"]),
                "mime_type": item["mime_type"],
                "caption": item["caption"],
            },
            res=res if isinstance(res, dict) else None,
            elapsed_ms=int((time.monotonic() - t0) * 1000),
        )
        if res is None:
            return
        markup = _to_inline_markup(res.get("buttons"))
        await msg.reply_text(str(res.get("text") or res.get("message") or "")[:3900], reply_markup=markup)

        inbox_token = res.get("inbox_token")
        if res.get("staged") and inbox_token:
            async def _auto_finalize_after_timeout(tok: str) -> None:
                await asyncio.sleep(120)
                auto_res = await asyncio.to_thread(
                    action_router.finalize_telegram_inbox_file,
                    workspace_root=ws_root,
                    dashboard_url=dash_url,
                    token=tok,
                    course=None,
                    auto_timeout=True,
                )
                if auto_res is not None:
                    try:
                        auto_markup = _to_inline_markup(auto_res.get("buttons"))
                        await msg.reply_text(
                            str(auto_res.get("text") or auto_res.get("message") or "")[:3900],
                            reply_markup=auto_markup,
                        )
                    except Exception:
                        pass

            asyncio.create_task(_auto_finalize_after_timeout(str(inbox_token)))

    async def on_document_or_photo(update: Any, context: Any) -> None:
        uid = _is_private_authorized(update, allowed_raw)
        if uid is None:
            return
        msg = update.effective_message
        if msg is None:
            return

        doc = getattr(msg, "document", None)
        photos = getattr(msg, "photo", None)
        caption = str(getattr(msg, "caption", "") or "").strip()
        media_group_id = str(getattr(msg, "media_group_id", "") or "").strip()
        chat_id = getattr(update.effective_chat, "id", None)

        if doc is not None:
            file_name = str(getattr(doc, "file_name", None) or "telegram_document.pdf")
            file_size = getattr(doc, "file_size", None)
            mime_type = str(getattr(doc, "mime_type", "") or "")
            file_id = str(getattr(doc, "file_id", "") or "")
            kind = "document"
            tg_file_obj = doc
        elif photos:
            best = photos[-1]
            file_id = str(getattr(best, "file_id", "") or "")
            file_size = getattr(best, "file_size", None)
            file_name = f"telegram_photo_{file_id[:8]}.jpg" if file_id else "telegram_photo.jpg"
            mime_type = "image/jpeg"
            kind = "photo"
            tg_file_obj = best
        else:
            return

        ok_size, err_size = action_router.validate_telegram_file_size(file_size)
        if not ok_size:
            await msg.reply_text(f"❌ {err_size}")
            return

        tg_file = await tg_file_obj.get_file()
        raw_bytes = bytes(await tg_file.download_as_bytearray())
        item = {
            "file_name": file_name,
            "raw_bytes": raw_bytes,
            "mime_type": mime_type,
            "kind": kind,
            "caption": caption,
            "file_id": file_id,
            "msg": msg,
        }

        # Group multi-photo albums together (1.2s debounce) so all photos + shared caption are processed as one turn
        if media_group_id:
            buf = _MEDIA_GROUP_BUFFER.get(media_group_id)
            if buf is None:
                buf = {"items": [], "caption": "", "anchor_msg": msg, "uid": uid, "chat_id": chat_id}
                _MEDIA_GROUP_BUFFER[media_group_id] = buf

                async def _flush_media_group(mgid: str) -> None:
                    await asyncio.sleep(1.2)
                    g = _MEDIA_GROUP_BUFFER.pop(mgid, None)
                    if not g or not g["items"]:
                        return
                    g_cap = str(g.get("caption") or "").strip()
                    if g_cap and _PHOTO_QA_CAPTION_RE.search(g_cap):
                        await _process_media_qa(
                            uid=g["uid"],
                            chat_id=g["chat_id"],
                            anchor_msg=g["anchor_msg"],
                            caption=g_cap,
                            items=g["items"],
                            context=context,
                        )
                    else:
                        for it in g["items"]:
                            if g_cap and not it["caption"]:
                                it["caption"] = g_cap
                            await _stage_single_media_item(
                                uid=g["uid"],
                                chat_id=g["chat_id"],
                                msg=it["msg"],
                                item=it,
                            )

                asyncio.create_task(_flush_media_group(media_group_id))

            buf["items"].append(item)
            if caption and not buf["caption"]:
                buf["caption"] = caption
                buf["anchor_msg"] = msg
            return

        # Single photo with a question/solve/explain caption -> answer directly via Read-Free Workspace Agent!
        if kind == "photo" and caption and _PHOTO_QA_CAPTION_RE.search(caption):
            await _process_media_qa(
                uid=uid,
                chat_id=chat_id,
                anchor_msg=msg,
                caption=caption,
                items=[item],
                context=context,
            )
            return

        await _stage_single_media_item(uid=uid, chat_id=chat_id, msg=msg, item=item)

    async def on_text_chat(update: Any, context: Any) -> None:
        uid = _is_private_authorized(update, allowed_raw)
        if uid is None:
            return
        msg = update.effective_message
        if msg is None or not msg.text:
            return
        reply_msg = getattr(msg, "reply_to_message", None)
        reply_text = (
            str(getattr(reply_msg, "text", None) or getattr(reply_msg, "caption", None) or "").strip()
            if reply_msg is not None
            else None
        )
        chat_id = getattr(update.effective_chat, "id", None)
        try:
            if chat_id is not None:
                await context.bot.send_chat_action(chat_id=chat_id, action="typing")
        except Exception:
            pass
        t0 = time.monotonic()
        res = await asyncio.to_thread(
            action_router.handle_health_chat,
            msg.text,
            user_id=uid,
            allowed_user_id_raw=allowed_raw,
            reply_to_text=reply_text,
            reply_to_message_id=getattr(reply_msg, "message_id", None) if reply_msg is not None else None,
            config=runtime_cfg,
            dashboard_url=dash_url,
            state_dir=state_dir,
            workspace_root=ws_root,
            msg_dt=getattr(msg, "date", None),
            stale_minutes=stale_min,
            execute=True,
            chat_id=chat_id,
        )
        _append_chat_transcript(
            state_dir,
            event="text",
            user_id=uid,
            chat_id=chat_id,
            message_id=getattr(msg, "message_id", None),
            request={
                "text": msg.text,
                "reply_to": reply_text,
            },
            res=res if isinstance(res, dict) else None,
            elapsed_ms=int((time.monotonic() - t0) * 1000),
        )
        if res is None:
            return
        if res.get("clear_chat") and update.effective_chat is not None:
            # Best-effort cleanup of recent chat messages (Telegram allows deleting messages <48h old)
            try:
                cur_msg_id = int(getattr(msg, "message_id", 0) or 0)
                if cur_msg_id > 0:
                    start_id = max(1, cur_msg_id - 99)
                    ids_to_del = list(range(start_id, cur_msg_id + 1))
                    try:
                        await context.bot.delete_messages(
                            chat_id=update.effective_chat.id,
                            message_ids=ids_to_del,
                        )
                    except Exception:
                        for mid in reversed(ids_to_del[-40:]):
                            try:
                                await context.bot.delete_message(
                                    chat_id=update.effective_chat.id,
                                    message_id=mid,
                                )
                            except Exception:
                                pass
            except Exception as exc:
                logger.warning("Chat cleanup warning: %s", exc)
            markup = _to_inline_markup(res.get("buttons"))
            chunks = _send_chunked_text(res.get("text") or res.get("message") or "")
            for idx, chunk in enumerate(chunks):
                reply_markup = markup if idx == len(chunks) - 1 else None
                await context.bot.send_message(
                    chat_id=update.effective_chat.id,
                    text=chunk,
                    reply_markup=reply_markup,
                )
            return
        markup = _to_inline_markup(res.get("buttons"))
        chunks = _send_chunked_text(res.get("text") or res.get("message") or "")
        dev_sid = str(res.get("dev_session_id") or "").strip()
        agent_cid = str(res.get("agent_conversation_id") or "").strip()
        for idx, chunk in enumerate(chunks):
            reply_markup = markup if idx == len(chunks) - 1 else None
            sent_m = await msg.reply_text(chunk, reply_markup=reply_markup)
            if dev_sid and sent_m is not None:
                dev_sessions.register_bot_message_id(state_dir, dev_sid, getattr(sent_m, "message_id", None))
            if agent_cid and sent_m is not None:
                dev_sessions.register_agent_bot_message_id(state_dir, agent_cid, getattr(sent_m, "message_id", None))
        doc_path = res.get("send_document_path")
        if doc_path and Path(str(doc_path)).is_file():
            try:
                with open(str(doc_path), "rb") as doc_fh:
                    await msg.reply_document(document=doc_fh, filename=Path(str(doc_path)).name)
            except Exception as exc:
                logger.warning("Failed to send document '%s': %s", doc_path, exc)
        if res.get("restart_bot") or res.get("restart_dashboard"):
            dev_sessions.schedule_delayed_restart(
                restart_bot=bool(res.get("restart_bot")),
                restart_dashboard=bool(res.get("restart_dashboard")),
                delay_sec=3,
            )

    async def _post_init(application: Any) -> None:
        try:
            from telegram import BotCommand  # type: ignore

            await application.bot.set_my_commands(
                [
                    BotCommand("gelistir", "İki yönlü agy geliştirme oturumu aç"),
                    BotCommand("bakim", "İki yönlü agy bakım/teşhis oturumu aç"),
                    BotCommand("oturumlar", "Son 5 geliştirme ve 10 ajan oturumunu listele / devam et"),
                    BotCommand("bitir", "Aktif geliştirme veya ajan oturumunu kapat"),
                    BotCommand("ajan", "Görevi ajana devret (Hydrogen / Neon seçimi)"),
                    BotCommand("model", "Sohbet ve soru çözümü modelini seç"),
                    BotCommand("iptal", "Bekleyen dosyayı iptal et / kuyruktan çıkar / durdur"),
                    BotCommand("ara", "FTS5 ile tüm ders notlarında ara"),
                    BotCommand("kota", "Haftalık ve 5 saatlik agy limitini göster"),
                    BotCommand("durum", "Sistem, kilit, kota ve kuyruk özeti"),
                    BotCommand("denetim", "Gece denetimi (DailyAudit) bekleyenler"),
                    BotCommand("paket", "Sınav paketlerini listele ve PDF derle"),
                    BotCommand("takvim", "Yaklaşan ödev ve proje teslimleri"),
                    BotCommand("kuyruk", "Öncelik kuyruğu (FastLane / HeavyLane)"),
                    BotCommand("onaylar", "Bekleyen staging, inceleme ve karantina"),
                    BotCommand("geri_al", "Son 5 Git snapshot ve tek tıkla geri al"),
                    BotCommand("son", "Son oturumlar ve log satırları"),
                    BotCommand("gece_baslat", "NightPipeline gece hattını başlat"),
                    BotCommand("temizle", "Sohbet geçmişini ve bağlamı temizle"),
                    BotCommand("help", "Tüm komutları ve özellikleri göster"),
                ]
            )
        except Exception as exc:
            logger.warning("Could not register Telegram slash command menu: %s", exc)

    app = Application.builder().token(bot_token).post_init(_post_init).build()
    for cmd_name in sorted(action_router.TIER1_COMMANDS):
        app.add_handler(CommandHandler(cmd_name, on_command))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(MessageHandler(filters.Document.ALL | filters.PHOTO, on_document_or_photo))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text_chat))
    return app


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Two-way Telegram long-polling bot for Autonomous Knowledge Engine."
    )
    parser.add_argument("--config", default=None, help="Path to config.yaml.")
    parser.add_argument("--env", default=None, help="Optional .env override path.")
    parser.add_argument(
        "--check-config",
        action="store_true",
        help="Validate configuration and .env presence without starting polling.",
    )
    return parser


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes

            k32 = ctypes.windll.kernel32
            handle = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
            if not handle:
                return False
            try:
                code = ctypes.c_ulong(0)
                if k32.GetExitCodeProcess(handle, ctypes.byref(code)):
                    return code.value == 259  # STILL_ACTIVE
                return False
            finally:
                k32.CloseHandle(handle)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _acquire_bot_lock(state_dir: Path) -> Optional[Path]:
    """Ensure only one Telegram long-polling instance runs against this workspace."""
    state_dir.mkdir(parents=True, exist_ok=True)
    lock_path = state_dir / ".telegram-bot.lock"
    if lock_path.is_file():
        try:
            raw = lock_path.read_text(encoding="utf-8", errors="ignore").strip()
            existing_pid = int(raw.split("|", 1)[0].replace("PID=", "").strip())
            if _is_pid_alive(existing_pid) and existing_pid != os.getpid():
                return None
        except Exception:
            pass
    lock_path.write_text(f"PID={os.getpid()}", encoding="utf-8")
    return lock_path


_BOT_TOKEN_RE = re.compile(r"bot\d{6,}:[A-Za-z0-9_-]{20,}")


class _TokenRedactFilter(logging.Filter):
    """Mask Telegram bot tokens (httpx logs full request URLs) before they reach any log sink."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:
            return True
        if "bot" in msg and _BOT_TOKEN_RE.search(msg):
            record.msg = _BOT_TOKEN_RE.sub("bot<REDACTED>", msg)
            record.args = None
        return True


def _install_token_redaction() -> None:
    for h in logging.getLogger().handlers:
        if not any(isinstance(f, _TokenRedactFilter) for f in h.filters):
            h.addFilter(_TokenRedactFilter())


def _attach_file_logger(state_dir: Path) -> None:
    state_dir.mkdir(parents=True, exist_ok=True)
    log_path = state_dir / "telegram-bot.log"
    root_logger = logging.getLogger()
    for h in root_logger.handlers:
        if isinstance(h, logging.FileHandler) and Path(getattr(h, "baseFilename", "")) == log_path:
            return
    fh = logging.FileHandler(log_path, encoding="utf-8")
    fh.setLevel(logging.INFO)
    fh.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
    root_logger.addHandler(fh)
    _install_token_redaction()


def main(argv: Optional[Sequence[str]] = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    _install_token_redaction()
    parser = build_parser()
    args = parser.parse_args(argv)

    # Expose the active profile to router/dev-session helpers (no hard-coded paths in core).
    if args.config:
        _cfg_abs = Path(args.config).resolve()
        os.environ.setdefault("AKE_CONFIG", str(_cfg_abs))
        try:
            _ws_root = str(action_router.load_yaml_file(_cfg_abs).get("workspace_root") or "").strip()
            if _ws_root:
                os.environ.setdefault("AKE_WORKSPACE_ROOT", _ws_root)
        except Exception:
            pass

    readiness = check_runtime_readiness(config_arg=args.config, env_path=args.env)
    if args.check_config:
        print(json.dumps(readiness, ensure_ascii=False, indent=2))
        return 0

    if not readiness["enabled"]:
        print("Telegram bot is disabled in config.yaml (telegram.enabled: false). Exiting cleanly.")
        return 0
    if not readiness["has_bot_token"] or not readiness["has_allowed_user_id"]:
        print(
            f"Telegram credentials are not configured yet ({readiness['reason']}). "
            "Set TELEGRAM_BOT_TOKEN and TELEGRAM_ALLOWED_USER_ID in .env to enable polling."
        )
        return 0
    if not readiness["ptb_installed"]:
        print("python-telegram-bot package is missing. Install with: pip install python-telegram-bot")
        return 1

    runtime_cfg = action_router.load_telegram_runtime_config(
        config_arg=args.config,
        env_path=Path(args.env) if args.env else None,
        core_root=CORE_ROOT,
    )
    state_dir = Path(runtime_cfg["state_dir"]).resolve()
    _attach_file_logger(state_dir)

    lock_path = _acquire_bot_lock(state_dir)
    if lock_path is None:
        logger.info("Telegram bot is already running (active .telegram-bot.lock). Exiting cleanly.")
        return 0

    try:
        poll_interval = float(runtime_cfg["telegram"]["poll_interval_sec"])
        app = build_application(runtime_cfg)
        logger.info(
            "Starting AKE Telegram bot long-polling (pid=%d, poll_interval=%.1fs, dashboard=%s)",
            os.getpid(),
            poll_interval,
            runtime_cfg["dashboard"]["base_url"],
        )
        app.run_polling(poll_interval=poll_interval, drop_pending_updates=False)
        return 0
    finally:
        try:
            if lock_path.is_file() and lock_path.read_text(encoding="utf-8", errors="ignore").strip() == f"PID={os.getpid()}":
                lock_path.unlink(missing_ok=True)
        except OSError:
            pass


if __name__ == "__main__":
    raise SystemExit(main())

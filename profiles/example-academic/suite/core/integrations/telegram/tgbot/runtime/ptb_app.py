"""python-telegram-bot Application: handler wiring, auth gate, concurrency, error handler.

Handlers only translate Telegram updates into router calls (`action_router.*`, run in a
worker thread) and hand the result to `Delivery`. No routing logic lives here.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional

import action_router

from tgbot.runtime import concurrency, sending
from tgbot.runtime.transport import Delivery, to_markup
from tgbot.state import transcript

logger = logging.getLogger("ake.telegram.bot")

PHOTO_QA_CAPTION_RE = re.compile(
    r"(?i)([çc][oö]z|anlat|a[çc][ıi]kla|nedir|nas[ıi]l|neden|bak\b|incele|kontrol|yorumla|do[gğ]ru\s*mu|yanl[ıi][sş]|hesapla|[oö]zetle|soru|yard[ıi]m|\?)"
)
MEDIA_GROUP_DEBOUNCE_SEC = 1.2
INBOX_AUTO_FINALIZE_SEC = 120

BOT_COMMAND_MENU = (
    ("gelistir", "İki yönlü agy geliştirme oturumu aç"),
    ("bakim", "İki yönlü agy bakım/teşhis oturumu aç"),
    ("oturumlar", "Son 5 geliştirme ve 10 ajan oturumunu listele / devam et"),
    ("bitir", "Aktif geliştirme veya ajan oturumunu kapat"),
    ("ajan", "Görevi ajana devret (Helium / Neon seçimi)"),
    ("model", "Sohbet ve soru çözümü modelini seç"),
    ("iptal", "Bekleyen dosyayı iptal et / kuyruktan çıkar / durdur"),
    ("ara", "FTS5 ile tüm ders notlarında ara"),
    ("kota", "Haftalık ve 5 saatlik agy limitini göster"),
    ("durum", "Sistem, kilit, kota ve kuyruk özeti"),
    ("denetim", "Gece denetimi (DailyAudit) bekleyenler"),
    ("paket", "Sınav paketlerini listele ve PDF derle"),
    ("takvim", "Yaklaşan ödev ve proje teslimleri"),
    ("kuyruk", "Öncelik kuyruğu (FastLane / HeavyLane)"),
    ("onaylar", "Bekleyen staging, inceleme ve karantina"),
    ("geri_al", "Son 5 Git snapshot ve tek tıkla geri al"),
    ("son", "Son oturumlar ve log satırları"),
    ("gece_baslat", "NightPipeline gece hattını başlat"),
    ("temizle", "Sohbet geçmişini ve bağlamı temizle"),
    ("help", "Tüm komutları ve özellikleri göster"),
)

DEV_START_ACK = (
    "🛠️ Geliştirme/bakım oturumu başlatıldı (Neon → Sonnet → Opus zinciri, 15 dk zaman aşımı). "
    "Sonuç veya soru oluştuğunda buraya düşecek..."
)


def authorized_user(update: Any, allowed_user_id_raw: str) -> Optional[int]:
    """Private chat + the single `TELEGRAM_ALLOWED_USER_ID` only; everyone else is ignored silently."""
    chat = getattr(update, "effective_chat", None)
    user = getattr(update, "effective_user", None)
    if chat is None or user is None:
        return None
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


def _reply_text_of(msg: Any) -> Optional[str]:
    reply_msg = getattr(msg, "reply_to_message", None)
    if reply_msg is None:
        return None
    return str(getattr(reply_msg, "text", None) or getattr(reply_msg, "caption", None) or "").strip()


async def _typing(bot: Any, chat_id: Any) -> None:
    try:
        if chat_id is not None:
            await bot.send_chat_action(chat_id=chat_id, action="typing")
    except Exception:
        pass


class BotHandlers:
    """All update handlers, bound to one runtime config."""

    def __init__(self, runtime_cfg: Dict[str, Any], gate: Optional[concurrency.ChatGate] = None) -> None:
        tg = runtime_cfg["telegram"]
        self.cfg = runtime_cfg
        self.dash_url = runtime_cfg["dashboard"]["base_url"]
        self.state_dir = runtime_cfg["state_dir"]
        self.ws_root = runtime_cfg["workspace_root"]
        self.stale_min = float(tg["stale_command_minutes"])
        self.allowed_raw = runtime_cfg["env"]["allowed_user_id_raw"]
        self.gate = gate or concurrency.ChatGate()
        self.delivery = Delivery(self.state_dir)
        self.media_groups: Dict[str, Dict[str, Any]] = {}
        self.outbox_task: Any = None

    # ------------------------------------------------------------------ helpers
    def _auth(self, update: Any) -> Optional[int]:
        return authorized_user(update, self.allowed_raw)

    def _log(self, event: str, uid: int, chat_id: Any, message_id: Any, request: Dict[str, Any], res: Any, t0: float) -> None:
        transcript.append(
            self.state_dir,
            event=event,
            user_id=uid,
            chat_id=chat_id,
            message_id=message_id,
            request=request,
            res=res if isinstance(res, dict) else None,
            elapsed_ms=int((time.monotonic() - t0) * 1000),
        )

    def _received(self, uid: int, chat_id: Any, msg: Any, kind: str, request: Dict[str, Any], work: bool) -> None:
        """Log the update on arrival, before any work, so nothing that reached the bot is invisible."""
        sent_at = getattr(msg, "date", None) if msg is not None else None
        req = dict(request)
        req["kind"] = kind
        if sent_at is not None:
            try:
                req["sent_at"] = sent_at.astimezone().isoformat(timespec="seconds")
            except Exception:
                pass
        req["queued"] = bool(work and chat_id is not None and self.gate.busy(chat_id))
        transcript.append(
            self.state_dir,
            event="received",
            user_id=uid,
            chat_id=chat_id,
            message_id=getattr(msg, "message_id", None) if msg is not None else None,
            request=req,
            res=None,
        )

    async def _as_work(self, chat_id: Any, bot: Any, fn: Callable[[], Awaitable[None]]) -> None:
        async def _notice() -> None:
            try:
                sent = await sending.with_retry(
                    lambda: bot.send_message(chat_id=chat_id, text=concurrency.BUSY_NOTICE),
                    "queued notice",
                    delays=sending.NOTICE_RETRY_DELAYS,
                )
                mid = getattr(sent, "message_id", None)
                logger.info("Queued notice sent (chat %s, bot msg %s)", chat_id, mid)
                ok = True
            except Exception as exc:
                logger.warning("Queued notice could not be sent (%s: %s)", type(exc).__name__, exc)
                mid, ok = None, False
            transcript.append(
                self.state_dir, event="queued_notice", user_id=None, chat_id=chat_id, message_id=None,
                request={}, res=None, delivery={"outcome": "sent" if ok else "failed", "sent": [mid] if ok else []},
            )

        async with self.gate.work(chat_id, on_queued=_notice if chat_id is not None else None):
            await fn()

    # ------------------------------------------------------------------ commands
    async def on_command(self, update: Any, context: Any) -> None:
        uid = self._auth(update)
        if uid is None:
            return
        msg = update.effective_message
        if msg is None or not msg.text:
            return
        cmd_name = msg.text.strip().split()[0].lstrip("/").split("@", 1)[0].lower()
        args = list(getattr(context, "args", None) or [])
        chat_id = getattr(update.effective_chat, "id", None)
        self._received(uid, chat_id, msg, "command", {"text": msg.text}, concurrency.is_work_command(cmd_name, bool(args)))

        async def _run() -> None:
            if cmd_name in ("gelistir", "bakim"):
                await _typing(context.bot, chat_id)
                if args:
                    try:
                        await msg.reply_text(DEV_START_ACK)
                    except Exception:
                        pass
            reply_text = _reply_text_of(msg)
            t0 = time.monotonic()
            res = await asyncio.to_thread(
                action_router.handle_command,
                cmd_name,
                user_id=uid,
                allowed_user_id_raw=self.allowed_raw,
                args=args,
                reply_to_text=reply_text,
                msg_dt=getattr(msg, "date", None),
                stale_minutes=self.stale_min,
                dashboard_url=self.dash_url,
                state_dir=self.state_dir,
                workspace_root=self.ws_root,
                chat_id=chat_id,
            )
            self._log(
                "command", uid, chat_id, getattr(msg, "message_id", None),
                {"command": cmd_name, "text": msg.text, "args": args, "reply_to": reply_text}, res, t0,
            )
            if res is not None:
                await self.delivery.deliver(res, bot=context.bot, chat_id=chat_id, reply_to=msg)

        if concurrency.is_work_command(cmd_name, bool(args)):
            await self._as_work(chat_id, context.bot, _run)
        else:
            await _run()

    # ------------------------------------------------------------------ buttons
    async def on_callback(self, update: Any, context: Any) -> None:
        uid = self._auth(update)
        query = getattr(update, "callback_query", None)
        if uid is None or query is None:
            return
        msg = getattr(query, "message", None)
        cb_data = str(getattr(query, "data", "") or "")
        chat_id = getattr(update.effective_chat, "id", None)
        self._received(uid, chat_id, msg, "callback", {"callback_data": cb_data}, concurrency.is_work_callback(cb_data))

        async def _run() -> None:
            if cb_data.startswith("dv:rp:"):
                try:
                    await query.answer(text="⏳ Seçiminiz agy oturumuna iletiliyor...")
                except Exception:
                    pass
                await _typing(context.bot, chat_id)
            t0 = time.monotonic()
            res = await asyncio.to_thread(
                action_router.handle_callback,
                cb_data,
                user_id=uid,
                allowed_user_id_raw=self.allowed_raw,
                dashboard_url=self.dash_url,
                state_dir=self.state_dir,
                workspace_root=self.ws_root,
                msg_dt=getattr(msg, "date", None),
                stale_minutes=self.stale_min,
                chat_id=chat_id,
            )
            self._log(
                "callback", uid, chat_id, getattr(msg, "message_id", None) if msg is not None else None,
                {"callback_data": cb_data}, res, t0,
            )
            if res is None:
                try:
                    await query.answer()
                except Exception:
                    pass
                return
            if not cb_data.startswith("dv:rp:"):
                try:
                    await query.answer(text=(res.get("message") or "İşlem tamamlandı")[:180])
                except Exception as exc:
                    logger.info("Callback answer skipped: %s", exc)
            if msg is not None:
                await self.delivery.deliver(
                    res, bot=context.bot, chat_id=chat_id, reply_to=msg, query=query, default_text="Tamamlandı."
                )
            elif res.get("restart_bot") or res.get("restart_dashboard"):
                await self.delivery.deliver(res, bot=context.bot, chat_id=None)

        if concurrency.is_work_callback(cb_data):
            await self._as_work(chat_id, context.bot, _run)
        else:
            await _run()

    # ------------------------------------------------------------------ free text
    async def on_text_chat(self, update: Any, context: Any) -> None:
        uid = self._auth(update)
        if uid is None:
            return
        msg = update.effective_message
        if msg is None or not msg.text:
            return
        chat_id = getattr(update.effective_chat, "id", None)
        self._received(uid, chat_id, msg, "text", {"text": msg.text}, not concurrency.is_control_text(msg.text))

        async def _run() -> None:
            reply_msg = getattr(msg, "reply_to_message", None)
            reply_text = _reply_text_of(msg)
            await _typing(context.bot, chat_id)
            t0 = time.monotonic()
            res = await asyncio.to_thread(
                action_router.handle_health_chat,
                msg.text,
                user_id=uid,
                allowed_user_id_raw=self.allowed_raw,
                reply_to_text=reply_text,
                reply_to_message_id=getattr(reply_msg, "message_id", None) if reply_msg is not None else None,
                config=self.cfg,
                dashboard_url=self.dash_url,
                state_dir=self.state_dir,
                workspace_root=self.ws_root,
                msg_dt=getattr(msg, "date", None),
                stale_minutes=self.stale_min,
                execute=True,
                chat_id=chat_id,
            )
            self._log("text", uid, chat_id, getattr(msg, "message_id", None), {"text": msg.text, "reply_to": reply_text}, res, t0)
            if res is not None:
                await self.delivery.deliver(res, bot=context.bot, chat_id=chat_id, reply_to=msg)

        if concurrency.is_control_text(msg.text):
            await _run()
        else:
            await self._as_work(chat_id, context.bot, _run)

    # ------------------------------------------------------------------ files / photos
    async def _process_media_qa(self, *, uid: int, chat_id: Any, anchor_msg: Any, caption: str, items: List[Dict[str, Any]], bot: Any) -> None:
        media_dir = Path(str(self.state_dir)).resolve() / "telegram_chat_media"
        media_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        saved: List[str] = []
        for idx, it in enumerate(items, start=1):
            ext = Path(str(it["file_name"])).suffix.lower() or ".jpg"
            out_p = media_dir / f"chat_{stamp}_{idx}_{it['file_id'][:8]}{ext}"
            out_p.write_bytes(it["raw_bytes"])
            saved.append(str(out_p))

        async def _run() -> None:
            await _typing(bot, chat_id)
            t0 = time.monotonic()
            res = await asyncio.to_thread(
                action_router.handle_health_chat,
                caption,
                user_id=uid,
                allowed_user_id_raw=self.allowed_raw,
                config=self.cfg,
                dashboard_url=self.dash_url,
                state_dir=self.state_dir,
                workspace_root=self.ws_root,
                msg_dt=getattr(anchor_msg, "date", None),
                stale_minutes=self.stale_min,
                execute=True,
                chat_id=chat_id,
                attached_files=saved,
            )
            self._log(
                "media_qa", uid, chat_id, getattr(anchor_msg, "message_id", None),
                {"caption": caption, "files": [Path(p).name for p in saved], "count": len(saved)}, res, t0,
            )
            if res is not None:
                await self.delivery.deliver(res, bot=bot, chat_id=chat_id, reply_to=anchor_msg)

        await self._as_work(chat_id, bot, _run)

    async def _stage_single_media_item(self, *, uid: int, chat_id: Any, msg: Any, item: Dict[str, Any]) -> None:
        t0 = time.monotonic()
        res = await asyncio.to_thread(
            action_router.stage_telegram_inbox_file,
            user_id=uid,
            allowed_user_id_raw=self.allowed_raw,
            workspace_root=self.ws_root,
            dashboard_url=self.dash_url,
            file_name=item["file_name"],
            file_size=len(item["raw_bytes"]),
            mime_type=item["mime_type"],
            kind=item["kind"],
            caption=item["caption"],
            file_bytes=item["raw_bytes"],
            file_id=item["file_id"],
            chat_id=chat_id,
        )
        self._log(
            "media", uid, chat_id, getattr(msg, "message_id", None),
            {
                "kind": item["kind"],
                "file_name": item["file_name"],
                "file_size": len(item["raw_bytes"]),
                "mime_type": item["mime_type"],
                "caption": item["caption"],
            },
            res, t0,
        )
        if res is None:
            return
        await msg.reply_text(str(res.get("text") or res.get("message") or "")[:3900], reply_markup=self.delivery.markup(res.get("buttons")))
        inbox_token = res.get("inbox_token")
        if res.get("staged") and inbox_token:
            asyncio.create_task(self._auto_finalize_after_timeout(str(inbox_token), msg))

    async def _auto_finalize_after_timeout(self, tok: str, msg: Any) -> None:
        await asyncio.sleep(INBOX_AUTO_FINALIZE_SEC)
        try:
            auto_res = await asyncio.to_thread(
                action_router.finalize_telegram_inbox_file,
                workspace_root=self.ws_root,
                dashboard_url=self.dash_url,
                token=tok,
                course=None,
                auto_timeout=True,
            )
            if auto_res is not None:
                await msg.reply_text(
                    str(auto_res.get("text") or auto_res.get("message") or "")[:3900],
                    reply_markup=self.delivery.markup(auto_res.get("buttons")),
                )
        except Exception as exc:
            logger.warning("Inbox auto-finalize failed for %s: %s", tok, exc)

    async def _flush_media_group(self, mgid: str, bot: Any) -> None:
        await asyncio.sleep(MEDIA_GROUP_DEBOUNCE_SEC)
        g = self.media_groups.pop(mgid, None)
        if not g or not g["items"]:
            return
        g_cap = str(g.get("caption") or "").strip()
        if g_cap and PHOTO_QA_CAPTION_RE.search(g_cap):
            await self._process_media_qa(uid=g["uid"], chat_id=g["chat_id"], anchor_msg=g["anchor_msg"], caption=g_cap, items=g["items"], bot=bot)
            return
        for it in g["items"]:
            if g_cap and not it["caption"]:
                it["caption"] = g_cap
            await self._stage_single_media_item(uid=g["uid"], chat_id=g["chat_id"], msg=it["msg"], item=it)

    async def on_document_or_photo(self, update: Any, context: Any) -> None:
        uid = self._auth(update)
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
        self._received(
            uid, chat_id, msg, "document" if doc is not None else "photo",
            {"caption": caption, "file_name": getattr(doc, "file_name", None) if doc is not None else None,
             "media_group_id": media_group_id or None},
            True,
        )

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

        # Albums: all photos + shared caption become one turn (TG-004).
        if media_group_id:
            buf = self.media_groups.get(media_group_id)
            if buf is None:
                buf = {"items": [], "caption": "", "anchor_msg": msg, "uid": uid, "chat_id": chat_id}
                self.media_groups[media_group_id] = buf
                asyncio.create_task(self._flush_media_group(media_group_id, context.bot))
            buf["items"].append(item)
            if caption and not buf["caption"]:
                buf["caption"] = caption
                buf["anchor_msg"] = msg
            return

        if kind == "photo" and caption and PHOTO_QA_CAPTION_RE.search(caption):
            await self._process_media_qa(uid=uid, chat_id=chat_id, anchor_msg=msg, caption=caption, items=[item], bot=context.bot)
            return
        await self._stage_single_media_item(uid=uid, chat_id=chat_id, msg=msg, item=item)

    # ------------------------------------------------------------------ errors
    async def on_error(self, update: Any, context: Any) -> None:
        err = getattr(context, "error", None)
        try:
            from telegram.error import NetworkError, TimedOut  # type: ignore

            transient = isinstance(err, (NetworkError, TimedOut))
        except Exception:
            transient = False
        if transient:
            if update is None:
                # getUpdates failure: PTB keeps polling, nothing is lost.
                logger.warning("Telegram polling network issue (polling continues): %s", err)
            else:
                logger.error(
                    "Network error while handling update %s; a send outside the retrying delivery failed: %s",
                    getattr(update, "update_id", "?"), err,
                )
            return
        logger.error("Unhandled error while processing update: %r", err, exc_info=err)
        msg = getattr(update, "effective_message", None) if update is not None else None
        if msg is not None and self._auth(update) is not None:
            try:
                await msg.reply_text(f"⚠️ İç hata ({type(err).__name__}); ayrıntı telegram-bot.log'da.")
            except Exception:
                pass


def build_application(runtime_cfg: Dict[str, Any], gate: Optional[concurrency.ChatGate] = None) -> Any:
    """Construct the PTB v22 Application with concurrent updates and every handler behind the auth gate."""
    from telegram.ext import (  # type: ignore
        Application,
        CallbackQueryHandler,
        CommandHandler,
        MessageHandler,
        filters,
    )

    h = BotHandlers(runtime_cfg, gate)

    async def _post_init(application: Any) -> None:
        h.outbox_task = asyncio.get_running_loop().create_task(sending.outbox_loop(application.bot, to_markup))
        if sending.OUTBOX:
            logger.info("Outbox has %d undelivered repl(ies); sending when Telegram is reachable", len(sending.OUTBOX))
        try:
            from telegram import BotCommand  # type: ignore

            await application.bot.set_my_commands([BotCommand(c, d) for c, d in BOT_COMMAND_MENU])
        except Exception as exc:
            logger.warning("Could not register Telegram slash command menu: %s", exc)

    async def _post_stop(application: Any) -> None:
        task = getattr(h, "outbox_task", None)
        if task is not None:
            task.cancel()

    app = (
        Application.builder()
        .token(runtime_cfg["env"]["bot_token"])
        .concurrent_updates(True)
        .connect_timeout(15)
        .read_timeout(30)
        .write_timeout(60)
        .get_updates_connect_timeout(15)
        .get_updates_read_timeout(40)
        .post_init(_post_init)
        .post_stop(_post_stop)
        .build()
    )
    for cmd_name in sorted(action_router.TIER1_COMMANDS):
        app.add_handler(CommandHandler(cmd_name, h.on_command))
    app.add_handler(CallbackQueryHandler(h.on_callback))
    app.add_handler(MessageHandler(filters.Document.ALL | filters.PHOTO, h.on_document_or_photo))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, h.on_text_chat))
    app.add_error_handler(h.on_error)
    app.bot_data["handlers"] = h
    return app

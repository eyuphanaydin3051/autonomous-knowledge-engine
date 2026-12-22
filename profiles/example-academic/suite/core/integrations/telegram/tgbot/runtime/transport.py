"""Router result dict -> Telegram messages. The only place that turns results into sends.

Result keys used: text/message, buttons, edit_message, clear_chat, send_document_path,
dev_session_id, agent_conversation_id, restart_bot, restart_dashboard.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import tg_formatter
from tgbot.runtime import sending
from tgbot.state import transcript

logger = logging.getLogger("ake.telegram.bot")

MAX_CHUNK = 3900
CLEAR_LOOKBACK = 100


def chunk_text(text: str, max_len: int = MAX_CHUNK) -> List[str]:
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


def to_markup(buttons: Optional[List[List[Dict[str, str]]]]) -> Any:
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


def result_text(res: Dict[str, Any], default: str = "") -> str:
    return str(res.get("text") or res.get("message") or default)


class Delivery:
    """Sends one router result. Hooks are injectable for tests."""

    def __init__(
        self,
        state_dir: Any,
        *,
        register_dev_msg: Optional[Callable[[Any, str, Any], None]] = None,
        register_agent_msg: Optional[Callable[[Any, str, Any], None]] = None,
        schedule_restart: Optional[Callable[..., None]] = None,
        markup: Callable[[Any], Any] = to_markup,
    ) -> None:
        import dev_sessions

        self.state_dir = state_dir
        self.register_dev_msg = register_dev_msg or dev_sessions.register_bot_message_id
        self.register_agent_msg = register_agent_msg or dev_sessions.register_agent_bot_message_id
        self.schedule_restart = schedule_restart or dev_sessions.schedule_delayed_restart
        self.markup = markup

    async def clear_recent(self, bot: Any, chat_id: Any, cur_msg_id: int) -> None:
        """Best effort: Telegram allows deleting messages younger than 48 h."""
        try:
            if cur_msg_id <= 0:
                return
            ids = list(range(max(1, cur_msg_id - (CLEAR_LOOKBACK - 1)), cur_msg_id + 1))
            try:
                await bot.delete_messages(chat_id=chat_id, message_ids=ids)
            except Exception:
                for mid in reversed(ids[-40:]):
                    try:
                        await bot.delete_message(chat_id=chat_id, message_id=mid)
                    except Exception:
                        pass
        except Exception as exc:
            logger.warning("Chat cleanup warning: %s", exc)

    async def deliver(
        self,
        res: Dict[str, Any],
        *,
        bot: Any,
        chat_id: Any,
        reply_to: Any = None,
        query: Any = None,
        default_text: str = "",
    ) -> Dict[str, Any]:
        """Send the result. Returns {"sent": [bot message ids], "parked": outbox key or None}."""
        markup = self.markup(res.get("buttons"))
        report: Dict[str, Any] = {"sent": [], "parked": None}
        reply_id = getattr(reply_to, "message_id", None) if reply_to is not None else None
        target_chat = chat_id if chat_id is not None else getattr(reply_to, "chat_id", None)
        chunks = chunk_text(result_text(res, default_text))
        dev_sid = str(res.get("dev_session_id") or "").strip()
        agent_cid = str(res.get("agent_conversation_id") or "").strip()

        if res.get("clear_chat") and chat_id is not None:
            await self.clear_recent(bot, chat_id, int(getattr(reply_to, "message_id", 0) or 0))
            for idx, chunk in enumerate(chunks):
                rm = markup if idx == len(chunks) - 1 else None
                try:
                    sent = await sending.with_retry(
                        lambda c=chunk, m=rm: bot.send_message(chat_id=chat_id, text=c, reply_markup=m), "send"
                    )
                except Exception as exc:
                    report["parked"] = sending.park(chat_id, None, chunks[idx:], res.get("buttons"), f"{type(exc).__name__}: {exc}")
                    break
                report["sent"].append(getattr(sent, "message_id", None))
            self._record(target_chat, reply_id, report)
            return report

        edited = False
        if query is not None and res.get("edit_message") and len(chunks) == 1:
            try:
                await query.edit_message_text(chunks[0], reply_markup=markup)
                edited = True
            except Exception as exc:
                if "message is not modified" in str(exc).lower():
                    edited = True
                else:
                    logger.warning("In-place edit failed, falling back to reply_text: %s", exc)

        if not edited and (reply_to is not None or chat_id is not None):
            for idx, chunk in enumerate(chunks):
                rm = markup if idx == len(chunks) - 1 else None
                try:
                    if reply_to is not None:
                        sent = await sending.with_retry(lambda c=chunk, m=rm: reply_to.reply_text(c, reply_markup=m), "reply")
                    else:
                        sent = await sending.with_retry(
                            lambda c=chunk, m=rm: bot.send_message(chat_id=chat_id, text=c, reply_markup=m), "send"
                        )
                except Exception as exc:
                    report["parked"] = sending.park(
                        target_chat, reply_id, chunks[idx:], res.get("buttons"), f"{type(exc).__name__}: {exc}"
                    )
                    break
                mid = getattr(sent, "message_id", None) if sent is not None else None
                report["sent"].append(mid)
                if dev_sid and mid is not None:
                    self.register_dev_msg(self.state_dir, dev_sid, mid)
                if agent_cid and mid is not None:
                    self.register_agent_msg(self.state_dir, agent_cid, mid)

        doc_path = res.get("send_document_path")
        if doc_path and reply_to is not None and Path(str(doc_path)).is_file():
            try:
                async def _doc() -> Any:
                    with open(str(doc_path), "rb") as fh:
                        return await reply_to.reply_document(document=fh, filename=Path(str(doc_path)).name)

                await sending.with_retry(_doc, "document")
            except Exception as exc:
                logger.warning("Failed to send document '%s': %s", doc_path, exc)

        if res.get("restart_bot") or res.get("restart_dashboard"):
            self.schedule_restart(
                restart_bot=bool(res.get("restart_bot")),
                restart_dashboard=bool(res.get("restart_dashboard")),
                delay_sec=3,
            )
        if chunks and (reply_to is not None or chat_id is not None or edited):
            self._record(target_chat, reply_id, report, edited=edited)
        return report

    def _record(self, chat_id: Any, reply_id: Any, report: Dict[str, Any], edited: bool = False) -> None:
        if report.get("parked"):
            outcome = "parked"
        elif edited:
            outcome = "edited"
        else:
            outcome = "sent"
            logger.info("Reply to msg %s delivered as bot msg(s) %s", reply_id, report.get("sent"))
        transcript.append(
            self.state_dir,
            event="delivery",
            user_id=None,
            chat_id=chat_id,
            message_id=reply_id,
            request={"reply_to": reply_id},
            res=None,
            delivery={"outcome": outcome, "sent": report.get("sent"), "parked": report.get("parked")},
        )

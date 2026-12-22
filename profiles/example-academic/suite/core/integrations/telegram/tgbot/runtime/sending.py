"""Telegram sends that survive a flaky network: retry with backoff, then a persistent outbox.

19.12.2026: during DNS/connection drops two replies and the "queued" notice never reached the
chat, and nothing in the log said so (errors were swallowed or logged as "will retry" although
nothing retried). Now every send is retried; a reply that still fails is parked in
`telegram-state/outbox.json` and sent (marked as late) as soon as Telegram is reachable again.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence

from tgbot.state.store import PersistentDict

logger = logging.getLogger("ake.telegram.bot")

RETRY_DELAYS = (2.0, 5.0, 15.0)
NOTICE_RETRY_DELAYS = (1.0, 3.0)
OUTBOX_INTERVAL_SEC = 20.0
LATE_PREFIX = "📬 Gecikmiş yanıt (Telegram bağlantısı kesilmişti):\n\n"

# Undelivered replies, kept 24 h. Key -> {chat_id, reply_to, chunks, buttons, next, created, reason}.
OUTBOX: Dict[str, Dict[str, Any]] = PersistentDict("telegram-state/outbox.json", ttl_sec=24 * 3600, max_items=64)


def is_transient(exc: BaseException) -> bool:
    """Network trouble worth retrying (not a rejected request)."""
    try:
        from telegram.error import BadRequest, Forbidden, InvalidToken, NetworkError, RetryAfter, TimedOut  # type: ignore
    except Exception:
        return False
    if isinstance(exc, (RetryAfter, TimedOut)):
        return True
    if isinstance(exc, (BadRequest, Forbidden, InvalidToken)):
        return False
    return isinstance(exc, NetworkError)


def _retry_after_sec(exc: BaseException) -> float:
    ra = getattr(exc, "retry_after", None)
    if ra is None:
        return 0.0
    try:
        return float(ra.total_seconds()) if hasattr(ra, "total_seconds") else float(ra)
    except (TypeError, ValueError):
        return 0.0


async def with_retry(
    call: Callable[[], Awaitable[Any]],
    what: str,
    *,
    delays: Optional[Sequence[float]] = None,
    sleep: Optional[Callable[[float], Awaitable[Any]]] = None,
) -> Any:
    """Await `call()`; on a transient error wait and try again (len(delays) retries), else raise."""
    sleep = sleep or asyncio.sleep
    delays = RETRY_DELAYS if delays is None else delays
    attempt = 0
    while True:
        try:
            return await call()
        except Exception as exc:
            if not is_transient(exc) or attempt >= len(delays):
                raise
            delay = max(float(delays[attempt]), _retry_after_sec(exc))
            attempt += 1
            logger.warning(
                "%s failed (%s: %s); retry %d/%d in %.0f s", what, type(exc).__name__, exc, attempt, len(delays), delay
            )
            await sleep(delay)


def park(
    chat_id: Any,
    reply_to: Optional[int],
    chunks: List[str],
    buttons: Any,
    reason: str,
) -> str:
    key = uuid.uuid4().hex[:10]
    OUTBOX[key] = {
        "chat_id": chat_id,
        "reply_to": reply_to,
        "chunks": list(chunks),
        "buttons": buttons or None,
        "next": 0,
        "created": time.time(),
        "reason": reason[:300],
    }
    logger.error(
        "Reply could not be sent; parked in outbox %s (chat=%s reply_to=%s, %d part(s)): %s",
        key, chat_id, reply_to, len(chunks), reason[:300],
    )
    return key


def _reply_kwargs(reply_to: Any) -> Dict[str, Any]:
    if not reply_to:
        return {}
    try:
        from telegram import ReplyParameters  # type: ignore

        return {"reply_parameters": ReplyParameters(message_id=int(reply_to), allow_sending_without_reply=True)}
    except Exception:
        return {}


async def flush_outbox(bot: Any, markup_fn: Callable[[Any], Any]) -> int:
    """Send parked replies, oldest first. Stops at the first network failure. Returns replies sent."""
    done = 0
    for key in sorted(list(OUTBOX.keys()), key=lambda k: float((OUTBOX.get(k) or {}).get("created") or 0)):
        item = OUTBOX.get(key)
        if not isinstance(item, dict):
            continue
        chunks = list(item.get("chunks") or [])
        dropped = False
        for i in range(int(item.get("next") or 0), len(chunks)):
            text = (LATE_PREFIX + chunks[i]) if i == 0 else chunks[i]
            rm = markup_fn(item.get("buttons")) if i == len(chunks) - 1 else None
            try:
                await bot.send_message(chat_id=item.get("chat_id"), text=text, reply_markup=rm, **_reply_kwargs(item.get("reply_to")))
            except Exception as exc:
                if is_transient(exc):
                    item["next"] = i
                    OUTBOX[key] = item
                    return done
                logger.error("Outbox %s dropped (%s: %s)", key, type(exc).__name__, exc)
                OUTBOX.pop(key, None)
                dropped = True
                break
        if not dropped:
            OUTBOX.pop(key, None)
            done += 1
            logger.info("Outbox %s delivered late (reply_to=%s, %d part(s))", key, item.get("reply_to"), len(chunks))
    return done


async def outbox_loop(bot: Any, markup_fn: Callable[[Any], Any], interval: float = OUTBOX_INTERVAL_SEC) -> None:
    while True:
        try:
            if OUTBOX:
                await flush_outbox(bot, markup_fn)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Outbox flush error: %s", exc)
        await asyncio.sleep(interval)

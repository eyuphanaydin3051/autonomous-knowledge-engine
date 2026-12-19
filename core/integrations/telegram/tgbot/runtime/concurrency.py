"""Per-chat work serialisation with a lock-free control path.

Updates are processed concurrently. Work that can run a model (free text, photos,
/gelistir, dev-session replies ...) is serialised per chat; control actions
(/iptal, /durum, /kota, /model, status buttons ...) never wait behind it, so
"⏹️ Bot İşini Durdur" works while a job is running.
"""

from __future__ import annotations

import asyncio
import re
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Awaitable, Callable, Dict, Optional

# Commands that start model work; every other command is control (0-token, fast).
WORK_COMMANDS = frozenset({"gelistir", "bakim"})

# Callbacks that run a model turn inside the bot: dev-session quick reply, starting a
# system/dev session from a card, re-running a command that arrived during sleep.
WORK_CALLBACK_PREFIXES = ("dv:rp:", "dp:sys", "sl:")

# Free text that must bypass the queue (cancel / quota questions).
_CONTROL_TEXT_RE = re.compile(
    r"(?i)^\s*(/?iptal|/?durdur|vazge[çc]|dur\b|stop\b|cancel\b|kota\b|limit\b|usage\b)"
)

BUSY_NOTICE = (
    "⏳ Önceki iş sürüyor; bu mesaj sıraya alındı, bitince işlenecek. "
    "Durdurmak için /iptal → ⏹️ Bot İşini Durdur."
)


def is_work_command(cmd_name: str, has_args: bool = True) -> bool:
    return cmd_name in WORK_COMMANDS and has_args


def is_work_callback(data: str) -> bool:
    return any(str(data or "").startswith(p) for p in WORK_CALLBACK_PREFIXES)


def is_control_text(text: str) -> bool:
    return bool(_CONTROL_TEXT_RE.search(str(text or "")))


class ChatGate:
    """One asyncio lock per chat; `busy(chat)` tells whether work is running or queued."""

    def __init__(self) -> None:
        self._locks: Dict[Any, asyncio.Lock] = {}
        self._waiting: Dict[Any, int] = {}

    def _lock(self, chat_id: Any) -> asyncio.Lock:
        lk = self._locks.get(chat_id)
        if lk is None:
            lk = asyncio.Lock()
            self._locks[chat_id] = lk
        return lk

    def busy(self, chat_id: Any) -> bool:
        lk = self._locks.get(chat_id)
        return bool(lk is not None and lk.locked())

    def queued(self, chat_id: Any) -> int:
        return self._waiting.get(chat_id, 0)

    def any_busy(self) -> bool:
        return any(lk.locked() for lk in self._locks.values())

    @asynccontextmanager
    async def work(
        self, chat_id: Any, on_queued: Optional[Callable[[], Awaitable[None]]] = None
    ) -> AsyncIterator[None]:
        lk = self._lock(chat_id)
        if lk.locked() and on_queued is not None:
            try:
                await on_queued()
            except Exception:
                pass
        self._waiting[chat_id] = self._waiting.get(chat_id, 0) + 1
        acquired = False
        try:
            async with lk:
                acquired = True
                self._waiting[chat_id] -= 1
                yield
        finally:
            if not acquired:
                self._waiting[chat_id] = self._waiting.get(chat_id, 1) - 1
            if self._waiting.get(chat_id, 0) <= 0:
                self._waiting.pop(chat_id, None)

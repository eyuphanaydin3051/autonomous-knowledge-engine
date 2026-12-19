"""Process supervisor: never die on a network outage.

Loop: wait for api.telegram.org -> build Application -> run_polling (bootstrap retried
forever). If polling raises (e.g. getaddrinfo failed during start-up, as on 19.12.2026
12:10), rebuild after a backoff inside the same process instead of exiting, so the
Task Scheduler's 3-restart limit and manual restarts are no longer needed.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Callable, Optional

from tgbot.runtime import network
from tgbot.runtime.logging_setup import redact

logger = logging.getLogger("ake.telegram.runtime")

FATAL_ERROR_NAMES = frozenset({"InvalidToken"})


def _is_fatal(exc: BaseException) -> bool:
    return type(exc).__name__ in FATAL_ERROR_NAMES


def run_forever(
    *,
    build_app: Callable[[], Any],
    poll_interval: float,
    wait_network: Callable[[], bool] = network.wait_until_reachable,
    sleep: Callable[[float], None] = time.sleep,
    max_cycles: Optional[int] = None,
) -> int:
    """Returns 0 on a normal stop, 1 on a fatal configuration error. `max_cycles` is for tests."""
    delays = network.backoff_delays(first=5.0, cap=300.0)
    cycles = 0
    while max_cycles is None or cycles < max_cycles:
        cycles += 1
        if not wait_network():
            return 0
        started = time.monotonic()
        try:
            asyncio.set_event_loop(asyncio.new_event_loop())
            app = build_app()
            logger.info("Polling started (cycle %d)", cycles)
            app.run_polling(
                poll_interval=poll_interval,
                drop_pending_updates=False,
                bootstrap_retries=-1,
                close_loop=True,
            )
            logger.info("Polling stopped normally")
            return 0
        except KeyboardInterrupt:
            return 0
        except Exception as exc:
            if _is_fatal(exc):
                logger.error("Fatal Telegram error, not retrying: %s", redact(str(exc)))
                return 1
            if time.monotonic() - started > 600:
                delays = network.backoff_delays(first=5.0, cap=300.0)  # it ran for a while: start backoff over
            delay = next(delays)
            logger.warning(
                "Polling crashed (%s: %s); rebuilding in %.0f s", type(exc).__name__, redact(str(exc))[:300], delay
            )
            sleep(delay)
    return 0

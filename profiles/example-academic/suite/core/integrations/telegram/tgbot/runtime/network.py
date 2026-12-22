"""Wait for the Telegram API to be reachable (DNS + TCP) instead of dying at start-up."""

from __future__ import annotations

import logging
import socket
import time
from typing import Callable, Iterator, Optional

TELEGRAM_HOST = "api.telegram.org"
TELEGRAM_PORT = 443

logger = logging.getLogger("ake.telegram.runtime")


def backoff_delays(first: float = 5.0, cap: float = 300.0) -> Iterator[float]:
    delay = first
    while True:
        yield delay
        delay = min(cap, delay * 2)


def probe(host: str = TELEGRAM_HOST, port: int = TELEGRAM_PORT, timeout: float = 5.0) -> Optional[str]:
    """None when reachable, otherwise a short error description."""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        return f"DNS: {exc}"
    last = "no address"
    for family, socktype, proto, _canon, addr in infos:
        try:
            with socket.socket(family, socktype, proto) as s:
                s.settimeout(timeout)
                s.connect(addr)
                return None
        except OSError as exc:
            last = f"TCP: {exc}"
    return last


def wait_until_reachable(
    *,
    probe_fn: Callable[[], Optional[str]] = probe,
    sleep: Callable[[float], None] = time.sleep,
    should_stop: Callable[[], bool] = lambda: False,
    log_every_sec: float = 600.0,
    clock: Callable[[], float] = time.monotonic,
) -> bool:
    """Block until the API answers. Logs the first failure and then at most every `log_every_sec`.
    Returns False only if `should_stop()` became true."""
    delays = backoff_delays()
    started = clock()
    last_log = -1e18
    attempts = 0
    while not should_stop():
        err = probe_fn()
        if err is None:
            if attempts:
                logger.info("Telegram API reachable again after %d attempts (%.0f s)", attempts, clock() - started)
            return True
        attempts += 1
        now = clock()
        if now - last_log >= log_every_sec:
            logger.warning("Telegram API unreachable (%s); retrying with backoff (attempt %d)", err, attempts)
            last_log = now
        sleep(next(delays))
    return False

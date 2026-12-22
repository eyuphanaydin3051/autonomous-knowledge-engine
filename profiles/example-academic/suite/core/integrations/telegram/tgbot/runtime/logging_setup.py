"""Logging for the bot process: token masking, rotating log file, quiet HTTP polling, heartbeat."""

from __future__ import annotations

import logging
import os
import re
import threading
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Callable, Optional

LOG_FILENAME = "telegram-bot.log"
LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_BACKUPS = 3
# The health watcher treats a log older than 15 min as a dead bot; beat well inside that.
HEARTBEAT_SEC = 300

_BOT_TOKEN_RE = re.compile(r"bot\d{6,}:[A-Za-z0-9_-]{20,}")
_FORMAT = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"

logger = logging.getLogger("ake.telegram.runtime")


class TokenRedactFilter(logging.Filter):
    """Mask Telegram bot tokens (httpx logs full request URLs) before they reach any sink."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:
            return True
        if "bot" in msg and _BOT_TOKEN_RE.search(msg):
            record.msg = _BOT_TOKEN_RE.sub("bot<REDACTED>", msg)
            record.args = None
        return True


def redact(text: str) -> str:
    return _BOT_TOKEN_RE.sub("bot<REDACTED>", str(text))


def install_token_redaction() -> None:
    for h in logging.getLogger().handlers:
        if not any(isinstance(f, TokenRedactFilter) for f in h.filters):
            h.addFilter(TokenRedactFilter())


def quiet_http_loggers() -> None:
    """One INFO line per getUpdates (every ~12 s) bloated the log to 8.5 MB; keep warnings only."""
    for name in ("httpx", "httpcore", "telegram.ext.ExtBot", "telegram.request"):
        logging.getLogger(name).setLevel(logging.WARNING)


def setup_console_logging() -> None:
    logging.basicConfig(level=logging.INFO, format=_FORMAT)
    quiet_http_loggers()
    install_token_redaction()


def attach_file_logger(state_dir: Path, max_bytes: int = LOG_MAX_BYTES, backups: int = LOG_BACKUPS) -> Path:
    state_dir.mkdir(parents=True, exist_ok=True)
    log_path = state_dir / LOG_FILENAME
    root = logging.getLogger()
    for h in root.handlers:
        if isinstance(h, logging.FileHandler) and Path(getattr(h, "baseFilename", "")) == log_path:
            return log_path
    fh = RotatingFileHandler(log_path, maxBytes=max_bytes, backupCount=backups, encoding="utf-8")
    fh.setLevel(logging.INFO)
    fh.setFormatter(logging.Formatter(_FORMAT))
    root.addHandler(fh)
    install_token_redaction()
    return log_path


class Heartbeat:
    """Daemon thread that writes one INFO line every `interval` seconds (also while waiting for network)."""

    def __init__(self, status: Callable[[], str], interval: float = HEARTBEAT_SEC) -> None:
        self._status = status
        self._interval = interval
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name="tg-heartbeat", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        while not self._stop.wait(self._interval):
            try:
                logger.info("heartbeat pid=%d %s", os.getpid(), self._status())
            except Exception:
                pass

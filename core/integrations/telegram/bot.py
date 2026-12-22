#!/usr/bin/env python3
"""Entry point of the two-way Telegram bot (long polling) for Autonomous Knowledge Engine.

Thin launcher: the runtime lives in `tgbot/` (supervisor, PTB handlers, transport,
logging); routing still goes through `action_router.py`. The scheduled task
(`<task_prefix>Telegram_Bot`) keeps calling this file. Credentials come only from `.env` /
environment (`TELEGRAM_BOT_TOKEN`, `TELEGRAM_ALLOWED_USER_ID`).
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from pathlib import Path
from typing import Any, Dict, Optional, Sequence

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

TELEGRAM_PKG_DIR = Path(__file__).resolve().parent
CORE_ROOT = TELEGRAM_PKG_DIR.parent.parent.parent
if str(TELEGRAM_PKG_DIR) not in sys.path:
    sys.path.insert(0, str(TELEGRAM_PKG_DIR))

import action_router
import dev_sessions  # noqa: F401  (kept importable as before)
import tg_formatter  # noqa: F401

from tgbot.runtime import lockfile, logging_setup, supervisor
from tgbot.runtime.ptb_app import BotHandlers, authorized_user, build_application  # noqa: F401
from tgbot.runtime.transport import chunk_text, to_markup
from tgbot.state import transcript

logger = logging.getLogger("ake.telegram.bot")

# Backwards-compatible names (older scripts/tests import these from bot.py).
_append_chat_transcript = transcript.append
_compact_buttons = transcript.compact_buttons
_to_inline_markup = to_markup
_send_chunked_text = chunk_text
_TokenRedactFilter = logging_setup.TokenRedactFilter
_install_token_redaction = logging_setup.install_token_redaction


def _is_private_authorized(update: Any, allowed_user_id_raw: str) -> Optional[int]:
    return authorized_user(update, allowed_user_id_raw)


def _acquire_bot_lock(state_dir: Path) -> Optional[Path]:
    return lockfile.acquire(state_dir)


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


def main(argv: Optional[Sequence[str]] = None) -> int:
    logging_setup.setup_console_logging()
    args = build_parser().parse_args(argv)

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
    logging_setup.attach_file_logger(state_dir)

    lock_path = lockfile.acquire(state_dir)
    if lock_path is None:
        logger.info("Telegram bot is already running (active .telegram-bot.lock). Exiting cleanly.")
        return 0

    from tgbot.runtime.concurrency import ChatGate
    from tgbot.state import store

    restored = store.configure(state_dir)
    logger.info("State restored: %s", ", ".join(f"{name}={n}" for name, n in restored))

    gate = ChatGate()
    heartbeat = logging_setup.Heartbeat(lambda: f"busy={gate.any_busy()}")
    heartbeat.start()
    try:
        poll_interval = float(runtime_cfg["telegram"]["poll_interval_sec"])
        logger.info(
            "Starting AKE Telegram bot (pid=%d, poll_interval=%.1fs, dashboard=%s)",
            os.getpid(),
            poll_interval,
            runtime_cfg["dashboard"]["base_url"],
        )
        return supervisor.run_forever(
            build_app=lambda: build_application(runtime_cfg, gate),
            poll_interval=poll_interval,
        )
    finally:
        heartbeat.stop()
        lockfile.release(lock_path)


if __name__ == "__main__":
    raise SystemExit(main())

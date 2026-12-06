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
import json
import logging
import os
import sys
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

logger = logging.getLogger("ake.telegram.bot")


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
    clean = str(text or "").strip() or "(Boş yanıt)"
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
        res = await asyncio.to_thread(
            action_router.handle_command,
            cmd_name,
            user_id=uid,
            allowed_user_id_raw=allowed_raw,
            args=list(getattr(context, "args", None) or []),
            msg_dt=getattr(msg, "date", None),
            stale_minutes=stale_min,
            dashboard_url=dash_url,
            state_dir=state_dir,
            workspace_root=ws_root,
            chat_id=getattr(update.effective_chat, "id", None),
        )
        if res is None:
            return
        markup = _to_inline_markup(res.get("buttons"))
        chunks = _send_chunked_text(res.get("text") or res.get("message") or "")
        for idx, chunk in enumerate(chunks):
            reply_markup = markup if idx == len(chunks) - 1 else None
            await msg.reply_text(chunk, reply_markup=reply_markup)

    async def on_callback(update: Any, context: Any) -> None:
        _ = context
        uid = _is_private_authorized(update, allowed_raw)
        query = getattr(update, "callback_query", None)
        if uid is None or query is None:
            return
        msg = getattr(query, "message", None)
        res = await asyncio.to_thread(
            action_router.handle_callback,
            str(getattr(query, "data", "") or ""),
            user_id=uid,
            allowed_user_id_raw=allowed_raw,
            dashboard_url=dash_url,
            msg_dt=getattr(msg, "date", None),
            stale_minutes=stale_min,
            chat_id=getattr(update.effective_chat, "id", None),
        )
        if res is None:
            return
        await query.answer(text=(res.get("message") or "İşlem tamamlandı")[:180])
        markup = _to_inline_markup(res.get("buttons"))
        reply_txt = res.get("text") or res.get("message") or "Tamamlandı."
        if msg is not None:
            await msg.reply_text(reply_txt[:3900], reply_markup=markup)

    async def on_document_or_photo(update: Any, context: Any) -> None:
        _ = context
        uid = _is_private_authorized(update, allowed_raw)
        if uid is None:
            return
        msg = update.effective_message
        if msg is None:
            return

        doc = getattr(msg, "document", None)
        photos = getattr(msg, "photo", None)
        caption = str(getattr(msg, "caption", "") or "").strip()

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
        res = await asyncio.to_thread(
            action_router.handle_file_message,
            user_id=uid,
            allowed_user_id_raw=allowed_raw,
            file_name=file_name,
            file_size=len(raw_bytes),
            mime_type=mime_type,
            kind=kind,
            caption=caption,
            file_bytes=raw_bytes,
            file_id=file_id,
            msg_dt=getattr(msg, "date", None),
            stale_minutes=stale_min,
            dashboard_url=dash_url,
            chat_id=getattr(update.effective_chat, "id", None),
        )
        if res is None:
            return
        await msg.reply_text(str(res.get("text") or res.get("message") or "")[:3900])

    async def on_text_chat(update: Any, context: Any) -> None:
        _ = context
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
        res = await asyncio.to_thread(
            action_router.handle_health_chat,
            msg.text,
            user_id=uid,
            allowed_user_id_raw=allowed_raw,
            reply_to_text=reply_text,
            config=runtime_cfg,
            dashboard_url=dash_url,
            state_dir=state_dir,
            workspace_root=ws_root,
            msg_dt=getattr(msg, "date", None),
            stale_minutes=stale_min,
            execute=True,
            chat_id=getattr(update.effective_chat, "id", None),
        )
        if res is None:
            return
        for chunk in _send_chunked_text(res.get("text") or res.get("message") or ""):
            await msg.reply_text(chunk)

    app = Application.builder().token(bot_token).build()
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


def main(argv: Optional[Sequence[str]] = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    parser = build_parser()
    args = parser.parse_args(argv)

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

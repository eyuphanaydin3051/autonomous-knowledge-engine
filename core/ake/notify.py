"""Outgoing messages: Telegram, Discord and ntfy. A failed message never fails a job."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from .config import Config
from .store import Store

TELEGRAM_MAX_FILE = 49 * 1024 * 1024
TELEGRAM_MAX_TEXT = 4000


class TelegramError(Exception):
    """Carries no URL, because the URL contains the bot token."""


def telegram_call(token: str, method: str, params: Dict[str, Any], file: Optional[Path] = None,
                  timeout: float = 30) -> Any:
    url = f"https://api.telegram.org/bot{token}/{method}"
    if file is None:
        body, ctype = json.dumps(params).encode("utf-8"), "application/json"
    else:
        boundary = uuid.uuid4().hex
        chunks: List[bytes] = []
        for key, value in params.items():
            chunks.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'.encode())
        name = file.name.replace('"', "_")
        chunks.append(f'--{boundary}\r\nContent-Disposition: form-data; name="document"; filename="{name}"\r\n'
                      "Content-Type: application/octet-stream\r\n\r\n".encode())
        chunks += [file.read_bytes(), f"\r\n--{boundary}--\r\n".encode()]
        body, ctype = b"".join(chunks), f"multipart/form-data; boundary={boundary}"
    request = urllib.request.Request(url, data=body, headers={"Content-Type": ctype})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))["result"]
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:200]
        raise TelegramError(f"{method}: HTTP {exc.code} {detail}") from None
    except (OSError, ValueError, KeyError) as exc:
        raise TelegramError(f"{method}: {type(exc).__name__}") from None


def in_quiet_hours(start: str, end: str, now: Optional[datetime] = None) -> bool:
    if not start or not end:
        return False
    current = (now or datetime.now()).strftime("%H:%M")
    return start <= current < end if start <= end else current >= start or current < end


class Notifier:
    def __init__(self, cfg: Config, store: Store) -> None:
        self.cfg = cfg
        self.store = store

    def _silent(self) -> bool:
        conf = self.cfg.data["notifications"]
        return in_quiet_hours(str(conf["quiet_start"]), str(conf["quiet_end"]))

    def _telegram(self, text: str, buttons: Optional[List[List[Dict[str, str]]]], files: Sequence[Path]) -> None:
        token = self.cfg.env.get("TELEGRAM_BOT_TOKEN", "")
        chat = self.cfg.env.get("TELEGRAM_ALLOWED_USER_ID", "")
        if not token or not chat:
            raise TelegramError(".env içinde TELEGRAM_BOT_TOKEN / TELEGRAM_ALLOWED_USER_ID eksik")
        silent = self._silent()
        for path in files:
            if path.stat().st_size <= TELEGRAM_MAX_FILE:
                telegram_call(token, "sendDocument",
                              {"chat_id": chat, "disable_notification": str(silent).lower()}, path, timeout=180)
        params: Dict[str, Any] = {"chat_id": chat, "text": text[:TELEGRAM_MAX_TEXT], "disable_notification": silent}
        if buttons:
            params["reply_markup"] = {"inline_keyboard": buttons}
        telegram_call(token, "sendMessage", params)

    def _post(self, url: str, body: bytes, headers: Dict[str, str]) -> None:
        if not url:
            raise ValueError("adres .env içinde tanımlı değil")
        request = urllib.request.Request(url, data=body, headers={"User-Agent": "ake", **headers})
        with urllib.request.urlopen(request, timeout=20):
            pass

    def send(self, text: str, buttons: Optional[List[List[Dict[str, str]]]] = None,
             files: Sequence[Path] = ()) -> None:
        """Quiet hours make messages silent; they are never dropped."""
        silent = self._silent()
        for provider in self.cfg.data["notifications"]["providers"]:
            try:
                if provider == "telegram":
                    self._telegram(text, buttons, files)
                elif provider == "discord":
                    body = {"content": text[:1900], "flags": 4096 if silent else 0}
                    self._post(self.cfg.env.get("DISCORD_WEBHOOK_URL", ""), json.dumps(body).encode("utf-8"),
                               {"Content-Type": "application/json"})
                elif provider == "ntfy":
                    self._post(self.cfg.env.get("NTFY_TOPIC_URL", ""), text.encode("utf-8"),
                               {"Priority": "1" if silent else "3"})
                else:
                    raise ValueError("bilinmeyen sağlayıcı")
            except Exception as exc:
                detail = str(exc) if isinstance(exc, (TelegramError, ValueError)) else type(exc).__name__
                self.store.log(f"Bildirim gönderilemedi ({provider}): {detail}", level="warn")

    def approval(self, text: str, job_id: int, stage_index: int, can_reject: bool, files: Sequence[Path]) -> None:
        row = [{"text": "✅ Onayla", "callback_data": f"ok:{job_id}:{stage_index}"}]
        if can_reject:
            row.append({"text": "✏️ Düzelt", "callback_data": f"no:{job_id}:{stage_index}"})
        self.send(text, [row], files)

"""Optional two-way Telegram control for exactly one user (long polling, no extra package)."""

from __future__ import annotations

import re
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from .engine import ActionError, Engine, safe_name
from .notify import TelegramError, telegram_call

STATUS = {"unassigned": "❔ tür seçilmeli", "queued": "🕒 kuyrukta", "running": "⚙️ çalışıyor",
          "waiting": "⏸ seni bekliyor", "failed": "❌ başarısız", "done": "✅ bitti", "cancelled": "🚫 iptal"}
HELP = ("/durum – açık işler\n/onaylar – seni bekleyenler\n/son – son bitenler\n/duraklat, /devam – yeni işleri tut/bırak\n"
        "Dosya gönderirsen yeni iş olur.")


class TelegramBot:
    def __init__(self, engine: Engine, call: Callable[..., Any] = telegram_call) -> None:
        self.engine = engine
        self.token = engine.cfg.env.get("TELEGRAM_BOT_TOKEN", "")
        self.user = engine.cfg.env.get("TELEGRAM_ALLOWED_USER_ID", "")
        self.call = call
        self.revising: Optional[List[int]] = None  # [job, stage] whose correction note comes next

    # -- sending ------------------------------------------------------------
    def say(self, text: str, buttons: Optional[List[List[Dict[str, str]]]] = None) -> None:
        params: Dict[str, Any] = {"chat_id": self.user, "text": text[:4000]}
        if buttons:
            params["reply_markup"] = {"inline_keyboard": buttons}
        self.call(self.token, "sendMessage", params)

    def _job_line(self, job: Dict[str, Any]) -> str:
        stage = self.engine.current_stage(job)
        return f"#{job['id']} {job['title']} – {STATUS[job['status']]}" + (f" ({stage.title})" if stage else "")

    # -- receiving ----------------------------------------------------------
    def allowed(self, update: Dict[str, Any]) -> bool:
        event = update.get("message") or update.get("callback_query") or {}
        message = event.get("message") or event  # a callback carries the message it belongs to
        return (bool(self.user) and str((event.get("from") or {}).get("id")) == self.user
                and (message.get("chat") or {}).get("type") == "private")

    def handle(self, update: Dict[str, Any]) -> None:
        if not self.allowed(update):
            return  # strangers get no answer at all
        try:
            if "callback_query" in update:
                self._button(update["callback_query"])
            else:
                self._message(update["message"])
        except ActionError as exc:
            self.say(f"⚠️ {exc}")

    def _button(self, query: Dict[str, Any]) -> None:
        self.call(self.token, "answerCallbackQuery", {"callback_query_id": query["id"]})
        action, _, rest = str(query.get("data") or "").partition(":")
        number, _, value = rest.partition(":")
        if not number.isdigit():
            return
        if action == "ok":
            self.say(f"✅ {self.engine.approve(int(number), int(value))}")
        elif action == "no":
            self.revising = [int(number), int(value)]
            self.say(f"#{number} için neyin değişeceğini tek mesajda yaz. Vazgeçmek için /vazgec")
        elif action == "type":
            self.say(self.engine.assign(int(number), value))

    def _message(self, message: Dict[str, Any]) -> None:
        if any(key in message for key in ("document", "video", "audio", "voice", "photo")):
            self._file(message)
            return
        text = str(message.get("text") or "").strip()
        command = text.split()[0].split("@")[0].lower() if text.startswith("/") else ""
        store = self.engine.store
        if command in ("/duraklat", "/devam"):
            stale = float(self.engine.cfg.data["telegram"]["stale_minutes"]) * 60
            if time.time() - float(message.get("date") or 0) > stale:
                self.say("Bu komut bilgisayar kapalıyken gönderilmiş, uygulanmadı. Gerekiyorsa yeniden gönder.")
            else:
                self.say(self.engine.set_paused(command == "/duraklat"))
        elif command == "/vazgec":
            self.revising = None
            self.say("Vazgeçildi")
        elif command == "/durum":
            jobs = store.jobs(["running", "waiting", "queued", "failed", "unassigned"], 20)
            head = "⏯ Duraklatılmış\n" if store.get("paused") else ""
            self.say(head + ("\n".join(map(self._job_line, jobs)) or "Açık iş yok"))
        elif command == "/onaylar":
            waiting = store.jobs(["waiting", "unassigned"], 20)
            for job in waiting:
                self.say(self._job_line(job), self._buttons(job))
            if not waiting:
                self.say("Seni bekleyen iş yok")
        elif command == "/son":
            self.say("\n".join(f"#{j['id']} {j['title']} → {j['output']}" for j in store.jobs(["done"], 5))
                     or "Biten iş yok")
        elif self.revising and text and not command:
            job_id, stage_index = self.revising
            self.revising = None
            self.say(f"✏️ {self.engine.reject(job_id, text, stage_index=stage_index)}")
        else:
            self.say(HELP)

    def _buttons(self, job: Dict[str, Any]) -> List[List[Dict[str, str]]]:
        if job["status"] == "unassigned":
            return [[{"text": t.title, "callback_data": f"type:{job['id']}:{t.id}"}]
                    for t in self.engine.cfg.profile.job_types]
        stage = self.engine.current_stage(job)
        row = [{"text": "✅ Onayla", "callback_data": f"ok:{job['id']}:{job['stage_index']}"}]
        if stage and stage.type == "agent":
            row.append({"text": "✏️ Düzelt", "callback_data": f"no:{job['id']}:{job['stage_index']}"})
        return [row]

    def _file(self, message: Dict[str, Any]) -> None:
        """Save an attachment into the watched folder that accepts it; the next scan makes it a job."""
        media = next(message[k] for k in ("document", "video", "audio", "voice", "photo") if k in message)
        if isinstance(media, list):  # photo sizes, largest last
            media = media[-1]
        if int(media.get("file_size") or 0) > 20 * 1024 * 1024:
            self.say("Telegram botları 20 MB üstü dosyayı indiremez; dosyayı bilgisayardaki klasöre koy.")
            return
        remote = str(self.call(self.token, "getFile", {"file_id": media["file_id"]})["file_path"])
        suffix = Path(remote).suffix
        name = Path(safe_name(str(media.get("file_name") or f"telegram-{message['message_id']}{suffix}")))
        types = self.engine.cfg.profile.job_types
        match = next((t for t in types if t.unit == "file" and (not t.extensions or name.suffix.lower() in t.extensions)
                      and (not t.pattern or re.search(t.pattern, name.name, re.IGNORECASE))), types[0])
        folder = self.engine.cfg.workspace / match.watch
        folder.mkdir(parents=True, exist_ok=True)
        target, number = folder / name, 2
        while target.exists():
            target = folder / f"{name.stem} ({number}){name.suffix}"
            number += 1
        partial = target.with_name(target.name + ".part")
        try:
            with urllib.request.urlopen(f"https://api.telegram.org/file/bot{self.token}/{remote}", timeout=120) as resp:
                partial.write_bytes(resp.read())
        except OSError as exc:  # its text may contain the token
            raise ActionError(f"Dosya indirilemedi ({type(exc).__name__})") from None
        partial.rename(target)
        self.say(f"📥 {match.watch}/{target.name} alındı")

    # -- loop ---------------------------------------------------------------
    def run(self, stop: threading.Event) -> None:
        if not self.token or not self.user:
            self.engine.store.log("Telegram kapalı: .env içinde token veya kullanıcı ID yok", level="warn")
            return
        offset, delay, broken = int(self.engine.store.get("tg_offset", "0")), 5, False
        while not stop.is_set():
            try:
                updates = self.call(self.token, "getUpdates", {
                    "offset": offset, "timeout": 25, "allowed_updates": ["message", "callback_query"]}, timeout=40)
                delay, broken = 5, False
            except TelegramError as exc:
                if not broken:  # once per outage, not once per attempt
                    self.engine.store.log(f"Telegram bağlantısı yok: {exc}", level="warn")
                broken = True
                stop.wait(delay)
                delay = min(delay * 2, 300)
                continue
            for update in updates:
                offset = update["update_id"] + 1
                self.engine.store.set("tg_offset", offset)
                try:
                    self.handle(update)
                except Exception as exc:  # one odd message must not end the loop
                    detail = str(exc) if isinstance(exc, TelegramError) else type(exc).__name__
                    self.engine.store.log(f"Telegram mesajı işlenemedi: {detail}", level="warn")

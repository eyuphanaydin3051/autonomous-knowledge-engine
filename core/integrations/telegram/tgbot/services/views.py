"""0-token status texts (/durum, /son, /kuyruk, /onaylar, /kota, /help, /model picker)."""

from __future__ import annotations

from __future__ import annotations
import base64
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, Union

import dev_sessions  # type: ignore  # noqa: F401

from tgbot.state.chat_model import (  # noqa: F401
    _get_selected_chat_model,
)
from tgbot.services.usage import (  # noqa: F401
    _agy_usage_durum_lines,
    fetch_agy_usage,
    fetch_claude_usage_status,
    format_agy_usage,
    format_claude_usage_block,
)
from tgbot.services.quota_wait import format_until
from tgbot.services.config import (  # noqa: F401
    _read_json_safe,
)
from tgbot.services.cli import (  # noqa: F401
    _count_claude_jobs,
)
from tgbot.domain.models import (  # noqa: F401
    CHAT_MODEL_PRESETS,
    _CHAT_MODEL_LABEL_BY_ID,
    _engine_icon,
    _resume_hint,
)
from tgbot.services.dispatch import (  # noqa: F401
    build_approval_buttons,
)

logger = logging.getLogger("ake.telegram.router")

COMMAND_CATALOG_TEXT = (
    "🤖 Autonomous Knowledge Engine (AKE) — Telegram Komutları\n\n"
    "🛠️ Bakım & Geliştirme (İki Yönlü agy Köprüsü):\n"
    "• /gelistir <talep> (veya /bakim <talep>) — İki yönlü agy geliştirme/bakım oturumu açar; terminal soru sorarsa buradan yanıtlayabilirsiniz\n"
    "• /oturumlar — Son 5 geliştirme ve son 10 ajan oturumunu listeler; kapalı olanları tek tıkla yeniden açıp devam edebilirsiniz\n"
    "• /bitir — Aktif geliştirme veya ajan oturumunu kapatıp normal ders asistanına döner\n\n"
    "🚀 Ajanlara Görev Devri & İptal:\n"
    "• /ajan <görev> (veya /devret <görev>) — Görevi (ve az önce attığınız PDF'i) doğrudan ajana devreder, Helium / Neon seçtirir\n"
    "• /iptal (veya /durdur) — Bekleyen dosya alımını iptal eder, kuyruktaki işleri tek tıkla çıkarır veya aktif süreci durdurur\n"
    "• /model — Sohbet ve soru çözümü için aktif yapay zeka modelini seçer\n\n"
    "⚡ 0-Token Hızlı Komutlar:\n"
    "• /kota (veya /usage, /limit) — agy haftalık & 5 saatlik limit ve yenilenme saatleri\n"
    "• /durum — Sistem, kilit, kota ve kuyruk özeti\n"
    "• /son — Son oturumlar ve log satırları\n"
    "• /kuyruk — Öncelik kuyruğu (FastLane / HeavyLane)\n"
    "• /onaylar — Bekleyen staging, inceleme ve karantina öğeleri\n"
    "• /ara <sorgu> — SQLite FTS5 ile tüm ders notlarında arama\n"
    "• /takvim — Yaklaşan ödev ve proje teslimleri (deadlines)\n"
    "• /paket [ders] — Mevcut sınav paketi planları ve tek tıkla PDF derleme\n"
    "• /denetim [ders] — Gece denetimine girmemiş/değişmiş dosyalar + tek tıkla ekleme\n"
    "• /geri_al — Son 5 Git snapshot oturumu ve tek tıkla rollback\n"
    "• /gece_baslat — NightPipeline gece hattını başlatır\n"
    "• /temizle — Sohbet geçmişini ve bot bağlam hafızasını sıfırlar"
)


def _build_model_picker_response(
    state_dir: Optional[Union[str, Path]],
    wake_prefix: str = "",
    status_note: str = "",
) -> Dict[str, Any]:
    active_model = _get_selected_chat_model(state_dir)
    active_label = _CHAT_MODEL_LABEL_BY_ID.get(active_model, active_model)
    buttons: List[List[Dict[str, str]]] = []
    for key, mid, lbl in CHAT_MODEL_PRESETS:
        prefix = "✅ " if mid == active_model else ""
        buttons.append([{"text": f"{prefix}{lbl}", "callback_data": f"md:st:{key}"}])
    header = f"{status_note}\n\n" if status_note else ""
    text = (
        f"{wake_prefix}{header}"
        f"🎛️ Aktif sohbet & soru çözümü modeli:\n"
        f"• {active_label} ({active_model})\n\n"
        "Değiştirmek için aşağıdan seçin (tüm sorular ve soru fotoğrafları için geçerlidir).\n"
        "(agy) seçenekleri agy'nin Claude kotasını, (Claude Code) seçenekleri claude.exe / proje kotasını kullanır."
    )
    return {
        "ok": True,
        "command": "model",
        "model": active_model,
        "tokens_used": 0,
        "buttons": buttons,
        "text": text,
        "message": f"Aktif model: {active_model}",
    }


def _short_target(session: Dict[str, Any], limit: int = 90) -> str:
    t = str(session.get("Target") or "Bilinmiyor").strip().splitlines()[0].strip()
    return t if len(t) <= limit else t[: limit - 1] + "…"


def _claude_side_status(state_p: Optional[Path], ws_p: Optional[Path]) -> Dict[str, Any]:
    """0-token Claude Code side of /durum: jobs, rate-limit pause, scheduler quota read, project phases."""
    out: Dict[str, Any] = {"jobs": _count_claude_jobs(), "pause_until": "", "quota_line": "", "last_action": "", "projects": []}
    if state_p is not None:
        pause = _read_json_safe(state_p / ".claude-quota-pause.json", {})
        if isinstance(pause, dict) and pause.get("retry_after"):
            try:
                until = datetime.fromisoformat(str(pause["retry_after"]))
                if until > datetime.now(until.tzinfo or None):
                    out["pause_until"] = format_until(until)
            except Exception:
                pass
        log_p = state_p / "proje-zamanlayici.log"
        if log_p.is_file():
            try:
                tail = log_p.read_text(encoding="utf-8", errors="replace").splitlines()[-40:]
            except OSError:
                tail = []
            for ln in reversed(tail):
                if not out["quota_line"] and "[KOTA]" in ln:
                    m = re.search(r"5s kalan: %(\d+).*Haftalik kalan: %(\d+)", ln)
                    ts = ln[1:17] if ln.startswith("[") else ""
                    if m:
                        out["quota_line"] = f"5 saatlik %{m.group(1)} kalan · haftalık %{m.group(2)} kalan ({ts[11:16] or '?'} okuması)"
                if not out["last_action"] and "[KOTA]" not in ln and "[ProjectLoop]" in ln:
                    out["last_action"] = re.sub(r"^\[[^\]]+\]\s*\[ProjectLoop\]\s*", "", ln)[:140]
                if out["quota_line"] and out["last_action"]:
                    break
    if ws_p is not None:
        for pf in sorted(ws_p.glob("*/04_Proje/proje_kisitlari.json")):
            d = _read_json_safe(pf, {})
            if not isinstance(d, dict):
                continue
            fazlar = [f for f in (d.get("fazlar") or []) if isinstance(f, dict)]
            if not fazlar:
                continue
            done = sum(1 for f in fazlar if str(f.get("durum")).lower() == "tamamlandi")
            cur = next((f for f in sorted(fazlar, key=lambda x: int(x.get("faz_no") or 0)) if str(f.get("durum")).lower() != "tamamlandi"), None)
            kal = d.get("kaldigi_yer") if isinstance(d.get("kaldigi_yer"), dict) else {}
            if cur is None:
                state = "tüm fazlar bitti"
            elif kal.get("aktif") and str(kal.get("faz_no")) == str(cur.get("faz_no")):
                state = f"Faz {cur.get('faz_no')} yarıda, devam bekliyor"
            else:
                state = f"Faz {cur.get('faz_no')} {cur.get('durum')}"
            auto = (d.get("kisitlar") or {}).get("otomatik_tetikleme_uygun") if isinstance(d.get("kisitlar"), dict) else None
            out["projects"].append(f"{pf.parents[1].name}: {done}/{len(fazlar)} faz · {state}" + ("" if auto else " (otomatik kapalı)"))
    return out


def _format_durum(payload: Dict[str, Any], offline: bool = False) -> str:
    lock = payload.get("lock") if isinstance(payload.get("lock"), dict) else {}
    quota = payload.get("quota") if isinstance(payload.get("quota"), dict) else {}
    queue_items = payload.get("queue") if isinstance(payload.get("queue"), list) else []
    procs = payload.get("agyProcesses") if isinstance(payload.get("agyProcesses"), list) else []
    sessions = payload.get("sessions") if isinstance(payload.get("sessions"), list) else []

    if lock.get("paused"):
        engine_state = "Duraklatıldı (.pause.lock)"
    elif lock.get("active") and lock.get("alive", True):
        engine_state = f"Çalışıyor (PID: {lock.get('pid') or '?'}, Mod: {lock.get('mode') or '?'})"
    elif lock.get("active"):
        engine_state = f"Eski Kilit Mevcut (PID: {lock.get('pid') or '?'})"
    else:
        engine_state = "Boşta"

    quota_txt = "Duraklatıldı" if quota.get("paused") else "Normal"
    if quota.get("manualLock"):
        quota_txt = "Manuel Yedek Kilitli"

    lines = [
        "📊 Sistem Durumu" + (" (yerel - panel çevrimdışı)" if offline else ""),
        f"• İzleyici: {engine_state}",
        "",
        "🔷 agy (ödev, not, LaTeX, gece)",
        f"• Çalışan süreç: {len(procs)}",
        f"• İzleyici kota kilidi: {quota_txt}",
    ]
    lines += _agy_usage_durum_lines(payload.get("agyUsage"))
    lines += [
        f"• Kuyruk: {len(queue_items)} öğe",
        f"• Onay bekleyen — Staging: {payload.get('stagingPendingCount', 0)}, İnceleme: {payload.get('reviewPendingCount', 0)}, Karantina: {payload.get('quarantineCount', 0)}",
    ]
    cl = payload.get("claude") if isinstance(payload.get("claude"), dict) else None
    if cl is not None:
        jobs = cl.get("jobs")
        lines += ["", "🟣 Claude Code (projeler)"]
        lines.append(f"• Çalışan proje işi: {jobs if jobs is not None else '?'}")
        if cl.get("pause_until"):
            lines.append(f"• 🔴 Rate-limit beklemesi: {cl['pause_until']}'e kadar")
        if cl.get("quota_line"):
            lines.append(f"• Kota: {cl['quota_line']}")
        if cl.get("last_action"):
            lines.append(f"• Zamanlayıcı: {cl['last_action']}")
        for pr in cl.get("projects") or []:
            lines.append(f"• {pr}")
        lines.append("  (anlık yüzdeler için /kota)")
    if sessions:
        last = sessions[0]
        if isinstance(last, dict):
            target = _short_target(last)
            code = last.get("ExitCode")
            lines += ["", f"• Son oturum: {_engine_icon(last)} {target} (Kod: {code})"]
            hint = _resume_hint(last)
            if hint:
                lines.append(f"  {hint}")
    return "\n".join(lines)


def _format_son(sessions: List[Dict[str, Any]], log_lines: List[str], offline: bool = False) -> str:
    header = "🕒 Son İşlemler" + (" (yerel - panel çevrimdışı)" if offline else "")
    lines = [header]
    if sessions:
        for s in sessions[:5]:
            if not isinstance(s, dict):
                continue
            ts = str(s.get("Timestamp") or "").strip()
            target = _short_target(s)
            model = str(s.get("Model") or "").strip()
            code = s.get("ExitCode")
            dur = s.get("DurationSec")
            cid = str(s.get("ConversationId") or "").strip()
            dur_str = f" | {dur}s" if dur is not None else ""
            lines.append(f"• {_engine_icon(s)} [{ts}] {target} ({model}, Kod: {code}{dur_str})")
            if cid:
                lines.append(f"  {_resume_hint(s)}")
    else:
        lines.append("• Kayıtlı oturum bulunamadı.")

    if log_lines:
        lines.append("\n📜 Son Log Satırları:")
        for ln in log_lines[-5:]:
            lines.append(f"  {ln[:160]}")
    return "\n".join(lines)


def _format_kuyruk(queue_items: List[Dict[str, Any]], offline: bool = False) -> str:
    header = "📋 Öncelik Kuyruğu" + (" (yerel - panel çevrimdışı)" if offline else "")
    if not queue_items:
        return f"{header}\n• Kuyruk şu an boş."
    fast_cnt = sum(1 for x in queue_items if str(x.get("Lane", "")).lower() == "fastlane")
    heavy_cnt = len(queue_items) - fast_cnt
    lines = [
        header,
        f"• Toplam: {len(queue_items)} (FastLane: {fast_cnt}, HeavyLane: {heavy_cnt})",
    ]
    for idx, item in enumerate(queue_items[:10], start=1):
        course = str(item.get("Course") or item.get("course") or "?").strip()
        fname = str(item.get("FileName") or item.get("fileName") or "?").strip()
        lane = str(item.get("Lane") or "FastLane").strip()
        flags: List[str] = []
        if item.get("UrgentTelegram") or item.get("Source") == "urgent_telegram":
            flags.append("Telegram-Acil")
        if item.get("Pinned") or item.get("IsPinned"):
            flags.append("Sabit")
        if item.get("Deferred") or item.get("IsDeferred"):
            flags.append("Ertelendi")
        flag_str = f" [{', '.join(flags)}]" if flags else ""
        lines.append(f"{idx}. {course} / {fname} ({lane}){flag_str}")
    if len(queue_items) > 10:
        lines.append(f"... ve {len(queue_items) - 10} öğe daha.")
    return "\n".join(lines)


def _format_onaylar(
    staging_items: List[Dict[str, Any]],
    review_items: List[Dict[str, Any]],
    quarantine_items: List[Dict[str, Any]],
    offline: bool = False,
) -> Tuple[str, Optional[List[List[Dict[str, str]]]]]:
    header = "🔔 Onay Bekleyenler" + (" (yerel - panel çevrimdışı)" if offline else "")
    lines = [header]
    first_buttons: Optional[List[List[Dict[str, str]]]] = None

    if staging_items:
        lines.append(f"\n📦 Staging ({len(staging_items)}):")
        for item in staging_items[:5]:
            jid = str(item.get("jobId") or item.get("job_id") or "?").strip()
            course = str(item.get("course") or "").strip()
            lines.append(f"• {jid}" + (f" ({course})" if course else ""))
            if first_buttons is None and jid != "?":
                first_buttons = build_approval_buttons("staging", jid)

    if review_items:
        lines.append(f"\n🗂️ İnceleme ({len(review_items)}):")
        for item in review_items[:5]:
            fname = str(item.get("fileName") or item.get("FileName") or "?").strip()
            pred = str(item.get("predictedCourse") or "").strip()
            lines.append(f"• {fname}" + (f" (Öneri: {pred})" if pred else ""))
            if first_buttons is None and fname != "?":
                first_buttons = build_approval_buttons("review", fname)

    if quarantine_items:
        lines.append(f"\n🛡️ Karantina ({len(quarantine_items)}):")
        for item in quarantine_items[:5]:
            fname = str(item.get("filename") or item.get("fileName") or "?").strip()
            reason = str(item.get("reason") or "").strip()
            lines.append(f"• {fname}" + (f" ({reason})" if reason else ""))
            if first_buttons is None and fname != "?":
                first_buttons = build_approval_buttons("quarantine", fname)

    if not staging_items and not review_items and not quarantine_items:
        lines.append("• Onay bekleyen öğe yok.")

    return "\n".join(lines), first_buttons


def _handle_usage_command(
    *,
    agy_exe_cfg: str = "auto",
    claude_exe_cfg: str = "auto",
    state_dir: Optional[Union[str, Path]] = None,
    now_dt: Optional[datetime] = None,
    wake_prefix: str = "",
    edit_message: bool = False,
    runner: Optional[Callable[[List[str]], Tuple[int, str, str]]] = None,
) -> Dict[str, Any]:
    usage_res = fetch_agy_usage(agy_exe_cfg=agy_exe_cfg, runner=runner)
    txt = format_agy_usage(usage_res, now_dt=now_dt, wake_prefix=wake_prefix)
    claude_status: Optional[Dict[str, Any]] = None
    if runner is None:
        claude_status = fetch_claude_usage_status(
            claude_exe_cfg=claude_exe_cfg,
            state_dir=state_dir,
            now_dt=now_dt,
        )
        claude_block = format_claude_usage_block(claude_status)
        if claude_block:
            marker = "\n🕒 Sorgu:"
            if marker in txt:
                head, tail = txt.rsplit(marker, 1)
                txt = f"{head}\n{claude_block}\n{marker}{tail.replace('agy usage)', 'agy usage + claude auth)')}"
            else:
                txt = f"{txt}\n{claude_block}"
    return {
        "ok": bool(usage_res.get("ok")),
        "command": "kota",
        "intent": "agy_usage",
        "source": "agy_cli",
        "tokens_used": 0,
        "edit_message": bool(edit_message),
        "data": {"agy": usage_res, "claude": claude_status},
        "buttons": [[{"text": "🔄 Yenile", "callback_data": "us:rf:now"}]],
        "text": txt,
        "message": "Kota güncellendi." if usage_res.get("ok") else (usage_res.get("error") or "Kota alınamadı."),
    }


def build_read_only_health_prompt(
    user_text: str, status_snapshot: Dict[str, Any]
) -> str:
    """Construct unified system status & command catalog prompt (Path C)."""
    snapshot_json = json.dumps(status_snapshot, ensure_ascii=False, indent=2)
    if len(snapshot_json) > 5000:
        snapshot_json = snapshot_json[:5000] + "\n..."
    return (
        "You are the Autonomous Knowledge Engine (AKE) Telegram assistant.\n"
        "Use BOTH the bot command catalog AND the live system status telemetry below.\n"
        "- If the user asks about bot commands or capabilities, summarize the real commands from the catalog below accurately (never confuse ResumeCmd with bot commands).\n"
        "- Answer concisely and clearly in Turkish.\n\n"
        f"Bot Command Catalog:\n{COMMAND_CATALOG_TEXT}\n\n"
        f"User question: {user_text.strip()}\n\n"
        f"Live System Status Telemetry:\n{snapshot_json}\n"
    )

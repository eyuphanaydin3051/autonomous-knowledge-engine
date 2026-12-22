"""0-token quota readers: `agy usage --json` and Claude Code usage."""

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

from tgbot.services.config import (  # noqa: F401
    _read_json_safe,
)
from tgbot.services.cli import (  # noqa: F401
    _resolve_agy_executable,
    _resolve_claude_executable,
)

logger = logging.getLogger("ake.telegram.router")

def _agy_usage_durum_lines(usage_result: Optional[Dict[str, Any]], now_dt: Optional[datetime] = None) -> List[str]:
    """Compact one-line-per-group agy quota summary for /durum (0-token `agy usage`)."""
    if not isinstance(usage_result, dict):
        return []
    if not usage_result.get("ok"):
        return [f"• Kota: okunamadı ({str(usage_result.get('error') or '?')[:80]})"]
    now_local = (now_dt.astimezone() if (now_dt and now_dt.tzinfo) else datetime.now().astimezone())
    out: List[str] = []
    for grp in usage_result.get("groups") or []:
        low_g = str(grp.get("name") or "").lower()
        gname = "Gemini" if "gemini" in low_g else ("Claude/GPT" if ("claude" in low_g or "gpt" in low_g) else (str(grp.get("name") or "Modeller")))
        parts: List[str] = []
        worst = 100
        for b in grp.get("buckets") or []:
            win = str(b.get("window") or "").lower()
            label = "haftalık" if win == "weekly" else ("5s" if win == "5h" else (str(b.get("name") or "limit")))
            if b.get("disabled"):
                parts.append(f"{label} devre dışı")
                continue
            pct = int(round(max(0.0, min(1.0, float(b.get("remaining_fraction") or 0.0))) * 100))
            worst = min(worst, pct)
            txt = f"{label} %{pct}"
            reset = _format_reset_local(b.get("reset_time"), now_local)
            if reset and pct < 100:
                txt += f" (↻ {reset.split(' (')[0]})"
            parts.append(txt)
        dot = "🟢" if worst >= 50 else ("🟡" if worst >= 20 else "🔴")
        out.append(f"• {dot} {gname}: " + (" · ".join(parts) if parts else "veri yok"))
    return out


def _parse_usage_tsv_fallback(raw_text: str) -> List[Dict[str, Any]]:
    """Parse tab-separated `agy usage` lines into structured group/bucket dicts."""
    groups_by_name: Dict[str, Dict[str, Any]] = {}
    group_order: List[str] = []
    for ln in str(raw_text or "").splitlines():
        parts = ln.split("\t")
        if len(parts) < 3:
            continue
        gname = parts[0].strip()
        bname = parts[1].strip()
        val_raw = parts[2].strip()
        reset_raw = parts[3].strip() if len(parts) >= 4 else ""
        if not gname or not bname:
            continue
        if gname not in groups_by_name:
            groups_by_name[gname] = {"name": gname, "buckets": []}
            group_order.append(gname)
        low_b = bname.lower()
        window = "weekly" if "weekly" in low_b else ("5h" if ("five" in low_b or "5" in low_b) else "")
        disabled = val_raw.lower() == "disabled"
        frac = 0.0
        if not disabled:
            m_pct = re.search(r"(\d+(?:\.\d+)?)\s*%", val_raw)
            if m_pct:
                frac = max(0.0, min(1.0, float(m_pct.group(1)) / 100.0))
        groups_by_name[gname]["buckets"].append(
            {
                "name": bname,
                "window": window,
                "remaining_fraction": frac,
                "disabled": disabled,
                "reset_time": reset_raw or None,
            }
        )
    return [groups_by_name[k] for k in group_order]


def fetch_agy_usage(
    agy_exe_cfg: str = "auto",
    *,
    timeout: int = 15,
    runner: Optional[Callable[[List[str]], Tuple[int, str, str]]] = None,
) -> Dict[str, Any]:
    """Run 0-token `agy usage --json` directly (independent of terminal width/TUI)."""
    exe_path = "agy" if runner is not None else _resolve_agy_executable(agy_exe_cfg)
    if not exe_path:
        return {"ok": False, "error": "agy.exe bulunamadı.", "groups": []}

    cmd = [exe_path, "usage", "--json"]
    try:
        if runner is not None:
            rc, stdout, stderr = runner(cmd)
        else:
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                creationflags=creationflags,
            )
            rc, stdout, stderr = proc.returncode, proc.stdout or "", proc.stderr or ""
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"agy usage komutu {timeout} sn içinde yanıt vermedi.", "groups": []}
    except Exception as exc:
        return {"ok": False, "error": f"agy usage çalıştırılamadı: {exc}", "groups": []}

    raw_out = (stdout or "").strip()
    if rc != 0 and not raw_out:
        err_msg = (stderr or "").strip() or f"Çıkış kodu: {rc}"
        return {"ok": False, "error": err_msg[:240], "groups": []}

    parsed_obj: Optional[Dict[str, Any]] = None
    if raw_out:
        try:
            cand = json.loads(raw_out)
            if isinstance(cand, dict):
                parsed_obj = cand
        except ValueError:
            for ln in reversed(raw_out.splitlines()):
                s = ln.strip()
                if s.startswith("{"):
                    try:
                        cand = json.loads(s)
                        if isinstance(cand, dict):
                            parsed_obj = cand
                            break
                    except ValueError:
                        continue

    groups: List[Dict[str, Any]] = []
    if isinstance(parsed_obj, dict):
        cmd_block = parsed_obj.get("command")
        data_block = cmd_block.get("data") if isinstance(cmd_block, dict) else None
        raw_groups = data_block.get("groups") if isinstance(data_block, dict) else None
        if isinstance(raw_groups, list) and raw_groups:
            for grp in raw_groups:
                if not isinstance(grp, dict):
                    continue
                gname = str(grp.get("name") or "Modeller").strip()
                raw_buckets = grp.get("buckets") if isinstance(grp.get("buckets"), list) else []
                norm_buckets: List[Dict[str, Any]] = []
                for b in raw_buckets:
                    if not isinstance(b, dict):
                        continue
                    norm_buckets.append(
                        {
                            "id": str(b.get("id") or "").strip(),
                            "name": str(b.get("name") or "").strip(),
                            "window": str(b.get("window") or "").strip().lower(),
                            "remaining_fraction": float(b.get("remaining_fraction") or 0.0),
                            "disabled": bool(b.get("disabled")),
                            "reset_time": str(b.get("reset_time") or "").strip() or None,
                            "description": str(b.get("description") or "").strip(),
                        }
                    )
                groups.append({"name": gname, "buckets": norm_buckets})
        elif parsed_obj.get("response"):
            groups = _parse_usage_tsv_fallback(str(parsed_obj.get("response") or ""))
    else:
        groups = _parse_usage_tsv_fallback(raw_out)

    if not groups:
        err_detail = (stderr or raw_out or "Boş yanıt").strip()[:220]
        return {"ok": False, "error": f"Kota verisi ayrıştırılamadı ({err_detail})", "groups": []}

    return {
        "ok": True,
        "groups": groups,
        "status": str((parsed_obj or {}).get("status") or "SUCCESS"),
    }


def _format_turkish_duration(total_seconds: float) -> str:
    sec = int(total_seconds)
    if sec <= 0:
        return "az önce / yenileniyor"
    if sec < 60:
        return "<1 dk"
    days, rem = divmod(sec, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    parts: List[str] = []
    if days > 0:
        parts.append(f"{days} gün")
    if hours > 0:
        parts.append(f"{hours} sa")
    if days == 0 and minutes > 0:
        parts.append(f"{minutes} dk")
    return " ".join(parts) if parts else "<1 dk"


def _format_reset_local(reset_iso: Optional[str], now_local: datetime) -> Optional[str]:
    if not reset_iso:
        return None
    try:
        iso_norm = reset_iso.strip()
        if iso_norm.endswith("Z"):
            iso_norm = iso_norm[:-1] + "+00:00"
        dt_utc = datetime.fromisoformat(iso_norm)
        if dt_utc.tzinfo is None:
            dt_utc = dt_utc.replace(tzinfo=timezone.utc)
        dt_local = dt_utc.astimezone(now_local.tzinfo)
    except Exception:
        return reset_iso

    day_diff = (dt_local.date() - now_local.date()).days
    if day_diff == 0:
        clock_str = f"Bugün {dt_local.strftime('%H:%M')}"
    elif day_diff == 1:
        clock_str = f"Yarın {dt_local.strftime('%H:%M')}"
    else:
        clock_str = dt_local.strftime("%d.%m.%Y %H:%M")

    rem_str = _format_turkish_duration((dt_local - now_local).total_seconds())
    return f"{clock_str} ({rem_str})"


def format_agy_usage(
    usage_result: Dict[str, Any],
    *,
    now_dt: Optional[datetime] = None,
    wake_prefix: str = "",
) -> str:
    """Format `fetch_agy_usage` output into clean, terminal-independent Telegram plain text."""
    if not usage_result.get("ok"):
        return f"{wake_prefix}⚠️ agy kota bilgisi alınamadı: {usage_result.get('error') or 'Bilinmeyen hata'}"

    if now_dt is not None:
        now_local = now_dt.astimezone() if now_dt.tzinfo is not None else now_dt.replace(tzinfo=datetime.now().astimezone().tzinfo)
    else:
        now_local = datetime.now().astimezone()

    lines: List[str] = [f"{wake_prefix}📊 Antigravity (agy) Kota & Limit Durumu"]
    for grp in usage_result.get("groups") or []:
        gname = str(grp.get("name") or "Modeller").strip()
        low_g = gname.lower()
        icon = "🔷" if "gemini" in low_g else ("🟣" if ("claude" in low_g or "gpt" in low_g) else "🔹")
        lines.append(f"\n{icon} {gname}")

        buckets = grp.get("buckets") or []
        if not buckets:
            lines.append("• Veri yok")
            continue

        for b in buckets:
            win = str(b.get("window") or "").lower()
            bname = str(b.get("name") or "").strip()
            if win == "weekly" or "weekly" in bname.lower():
                label = "Haftalık"
            elif win == "5h" or "five hour" in bname.lower() or "5-hour" in bname.lower():
                label = "5 Saatlik"
            else:
                label = bname or "Limit"

            if b.get("disabled"):
                lines.append(f"• ⚪ {label}: Devre dışı (haftalık limit dolduğu için uygulanmıyor)")
                continue

            frac = max(0.0, min(1.0, float(b.get("remaining_fraction") or 0.0)))
            pct = int(round(frac * 100))
            filled = max(0, min(10, int(round(frac * 10))))
            bar = "█" * filled + "░" * (10 - filled)
            dot = "🟢" if pct >= 50 else ("🟡" if pct >= 20 else "🔴")
            lines.append(f"• {dot} {label}: [{bar}] %{pct}")
            reset_fmt = _format_reset_local(b.get("reset_time"), now_local)
            if reset_fmt:
                lines.append(f"  ↻ Yenilenme: {reset_fmt}")

    lines.append(f"\n🕒 Sorgu: {now_local.strftime('%H:%M:%S')} (0 token · agy usage)")
    return "\n".join(lines)


_CLAUDE_MONTHS = {m: i for i, m in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), start=1)}


def _parse_claude_reset_text(text: Optional[str], now_local: datetime) -> Optional[str]:
    """Turn Claude /usage reset text ("Dec 12, 4:20pm (Europe/Istanbul)", "5pm") into a local ISO timestamp."""
    if not text:
        return None
    m = re.search(
        r"(?:(?P<mon>[A-Za-z]{3})[a-z]*\.?\s+(?P<day>\d{1,2}),?\s*(?:at\s+)?)?"
        r"(?P<h>\d{1,2})(?::(?P<mi>\d{2}))?\s*(?P<ap>am|pm)",
        text,
        re.IGNORECASE,
    )
    if not m:
        return None
    try:
        hour = int(m.group("h")) % 12 + (12 if m.group("ap").lower() == "pm" else 0)
        minute = int(m.group("mi") or 0)
        tz = now_local.tzinfo
        tz_m = re.search(r"\(([A-Za-z_]+/[A-Za-z_/]+)\)", text)
        if re.search(r"\((?:UTC|GMT)\)", text):
            tz = timezone.utc
        elif tz_m:
            try:
                from zoneinfo import ZoneInfo
                tz = ZoneInfo(tz_m.group(1))
            except Exception:
                tz = now_local.tzinfo
        now_tz = now_local.astimezone(tz)
        if m.group("mon"):
            month = _CLAUDE_MONTHS.get(m.group("mon").lower()[:3])
            if not month:
                return None
            dt = now_tz.replace(month=month, day=int(m.group("day")), hour=hour, minute=minute, second=0, microsecond=0)
            if dt < now_tz - timedelta(days=180):  # Dec -> Jan rollover
                dt = dt.replace(year=dt.year + 1)
        else:
            dt = now_tz.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if dt < now_tz:
                dt += timedelta(days=1)
        return dt.isoformat()
    except Exception:
        return None


def _quota_came_back(usage: Dict[str, Any], pause: Dict[str, Any], now_local: datetime) -> bool:
    """A wait older than an hour is ignored when real usage shows room in both windows."""
    try:
        started = datetime.fromisoformat(str(pause.get("paused_at"))[:19])
    except ValueError:
        return False
    left = [usage["session_remaining_pct"], usage["weekly_remaining_pct"]]
    old = now_local.replace(tzinfo=None) - started >= timedelta(hours=1)
    return old and all(pct is not None and pct >= 5 for pct in left)


def fetch_claude_usage_status(
    claude_exe_cfg: str = "auto",
    *,
    state_dir: Optional[Union[str, Path]] = None,
    now_dt: Optional[datetime] = None,
    timeout: int = 8,
    runner: Optional[Callable[[List[str]], Tuple[int, str, str]]] = None,
) -> Dict[str, Any]:
    """Gather 0-token Claude Code (claude.exe) auth, rate-limit pause, and recent project session telemetry."""
    now_local = (
        now_dt.astimezone()
        if (now_dt is not None and now_dt.tzinfo is not None)
        else (now_dt.replace(tzinfo=datetime.now().astimezone().tzinfo) if now_dt is not None else datetime.now().astimezone())
    )
    exe_path = "claude" if runner is not None else _resolve_claude_executable(claude_exe_cfg)
    result: Dict[str, Any] = {
        "installed": bool(exe_path),
        "logged_in": False,
        "plan_tier": "",
        "auth_error": "",
        "paused": False,
        "pause_until": "",
        "session_used_pct": None,
        "session_remaining_pct": None,
        "session_reset": "",
        "weekly_used_pct": None,
        "weekly_remaining_pct": None,
        "weekly_reset": "",
        "sessions_5h": 0,
        "sessions_7d": 0,
        "tokens_5h": 0,
        "tokens_7d": 0,
    }
    if exe_path:
        cmd = [exe_path, "auth", "status"]
        try:
            if runner is not None:
                rc, stdout, stderr = runner(cmd)
            else:
                kwargs: Dict[str, Any] = {
                    "capture_output": True,
                    "text": True,
                    "encoding": "utf-8",
                    "errors": "replace",
                    "timeout": timeout,
                    "stdin": subprocess.DEVNULL,
                }
                if os.name == "nt":
                    kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                proc = subprocess.run(cmd, **kwargs)
                rc, stdout, stderr = proc.returncode, proc.stdout or "", proc.stderr or ""
            raw = (stdout or "").strip()
            if raw:
                start_i = raw.find("{")
                end_i = raw.rfind("}")
                if start_i >= 0 and end_i > start_i:
                    obj = json.loads(raw[start_i : end_i + 1])
                    if isinstance(obj, dict):
                        result["logged_in"] = bool(obj.get("loggedIn"))
                        result["plan_tier"] = str(obj.get("planTier") or obj.get("subscriptionType") or "").strip()
            elif rc != 0:
                result["auth_error"] = (stderr or "").strip()[:120]
        except Exception as exc:
            result["auth_error"] = str(exc)[:120]

        if result["logged_in"]:
            usage_cmd = [exe_path, "-p", "/usage", "--no-session-persistence", "--output-format", "text"]
            try:
                if runner is not None:
                    urc, uout, _uerr = runner(usage_cmd)
                else:
                    ukwargs: Dict[str, Any] = {
                        "capture_output": True,
                        "text": True,
                        "encoding": "utf-8",
                        "errors": "replace",
                        "timeout": max(timeout, 12),
                        "stdin": subprocess.DEVNULL,
                    }
                    if os.name == "nt":
                        ukwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                    uproc = subprocess.run(usage_cmd, **ukwargs)
                    urc, uout = uproc.returncode, uproc.stdout or ""
                if urc == 0 and uout:
                    # Claude may insert extra fields between "used" and "resets",
                    # e.g. "26% used · 40m of 5h · resets Dec 12, 4:20pm (Europe/Istanbul)".
                    m_sess = re.search(
                        r"Current\s+session\s*:\s*(\d+)\s*%\s*used(?:[^\r\n]*?\bresets\s+([^\r\n]+))?",
                        uout,
                        re.IGNORECASE,
                    )
                    if m_sess:
                        u_pct = max(0, min(100, int(m_sess.group(1))))
                        result["session_used_pct"] = u_pct
                        result["session_remaining_pct"] = 100 - u_pct
                        result["session_reset"] = (m_sess.group(2) or "").strip()
                    m_week = re.search(
                        r"Current\s+week(?:\s*\([^)]*\))?\s*:\s*(\d+)\s*%\s*used(?:[^\r\n]*?\bresets\s+([^\r\n]+))?",
                        uout,
                        re.IGNORECASE,
                    )
                    if m_week:
                        w_pct = max(0, min(100, int(m_week.group(1))))
                        result["weekly_used_pct"] = w_pct
                        result["weekly_remaining_pct"] = 100 - w_pct
                        result["weekly_reset"] = (m_week.group(2) or "").strip()
            except Exception:
                pass

    result["session_reset_iso"] = _parse_claude_reset_text(result["session_reset"], now_local)
    result["weekly_reset_iso"] = _parse_claude_reset_text(result["weekly_reset"], now_local)

    state_p = Path(state_dir).resolve() if state_dir is not None else None
    if state_p is not None and state_p.is_dir():
        pause_p = state_p / ".claude-quota-pause.json"
        if pause_p.is_file():
            pdata = _read_json_safe(pause_p, None)
            if isinstance(pdata, dict) and pdata.get("retry_after"):
                try:
                    until_dt = datetime.fromisoformat(str(pdata["retry_after"]).replace("Z", "+00:00"))
                    if until_dt.tzinfo is None:
                        until_dt = until_dt.replace(tzinfo=now_local.tzinfo)
                    until_local = until_dt.astimezone(now_local.tzinfo)
                    if now_local < until_local and not _quota_came_back(result, pdata, now_local):
                        result["paused"] = True
                        same_day = until_local.date() == now_local.date()
                        result["pause_until"] = until_local.strftime("%H:%M" if same_day else "%d.%m %H:%M")
                except Exception:
                    pass

        sessions_p = state_p / "oturumlar.json"
        sessions = _read_json_safe(sessions_p, [])
        if isinstance(sessions, list):
            cutoff_5h = now_local - timedelta(hours=5)
            cutoff_7d = now_local - timedelta(days=7)
            for s in sessions:
                if not isinstance(s, dict):
                    continue
                prov = str(s.get("Provider") or "").strip().lower()
                mod = str(s.get("Model") or "").strip().lower()
                if prov != "claude" and not mod.startswith("claude:"):
                    continue
                ts_raw = str(s.get("Timestamp") or "").strip()
                if not ts_raw:
                    continue
                try:
                    sdt = datetime.strptime(ts_raw[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=now_local.tzinfo)
                except ValueError:
                    continue
                tok = 0
                try:
                    if s.get("TotalTokens") is not None:
                        tok = int(s.get("TotalTokens"))
                except (TypeError, ValueError):
                    tok = 0
                if sdt >= cutoff_7d:
                    result["sessions_7d"] += 1
                    result["tokens_7d"] += tok
                if sdt >= cutoff_5h:
                    result["sessions_5h"] += 1
                    result["tokens_5h"] += tok
    return result


def format_claude_usage_block(claude_status: Optional[Dict[str, Any]]) -> str:
    if not isinstance(claude_status, dict) or not claude_status.get("installed"):
        return ""
    plan = str(claude_status.get("plan_tier") or "").strip().capitalize()
    title_suffix = f" ({plan})" if plan else ""
    lines: List[str] = [f"\n🟣 Claude Code{title_suffix} — Proje Motoru"]
    if claude_status.get("paused"):
        until = claude_status.get("pause_until") or "?"
        lines.append(f"• 🔴 Durum: Rate-limit beklemede (↻ {until})")
    elif not claude_status.get("logged_in"):
        err = claude_status.get("auth_error") or "claude auth login gerekli"
        lines.append(f"• 🔴 Durum: Oturum kapalı ({err})")
        return "\n".join(lines)

    w_rem = claude_status.get("weekly_remaining_pct")
    s_rem = claude_status.get("session_remaining_pct")
    if w_rem is not None:
        wp = max(0, min(100, int(w_rem)))
        wfilled = max(0, min(10, int(round(wp / 10.0))))
        wbar = "█" * wfilled + "░" * (10 - wfilled)
        wdot = "🟢" if wp >= 50 else ("🟡" if wp >= 20 else "🔴")
        lines.append(f"• {wdot} Haftalık: [{wbar}] %{wp} kalan (%{100 - wp} kullanıldı)")
        if claude_status.get("weekly_reset"):
            _fmt = _format_reset_local(claude_status.get("weekly_reset_iso"), datetime.now().astimezone()) if claude_status.get("weekly_reset_iso") else None
            lines.append(f"  ↻ Yenilenme: {_fmt or claude_status['weekly_reset']}")
    if s_rem is not None:
        sp = max(0, min(100, int(s_rem)))
        sfilled = max(0, min(10, int(round(sp / 10.0))))
        sbar = "█" * sfilled + "░" * (10 - sfilled)
        sdot = "🟢" if sp >= 50 else ("🟡" if sp >= 20 else "🔴")
        lines.append(f"• {sdot} 5 Saatlik: [{sbar}] %{sp} kalan (%{100 - sp} kullanıldı)")
        if claude_status.get("session_reset"):
            _fmt = _format_reset_local(claude_status.get("session_reset_iso"), datetime.now().astimezone()) if claude_status.get("session_reset_iso") else None
            lines.append(f"  ↻ Yenilenme: {_fmt or claude_status['session_reset']}")

    if w_rem is None and s_rem is None:
        lines.append("• 🟢 Durum: Müsait (Oturum aktif · Yalnızca projeler)")

    s5 = int(claude_status.get("sessions_5h") or 0)
    s7 = int(claude_status.get("sessions_7d") or 0)
    if s5 > 0 or s7 > 0:
        lines.append(f"• 📈 Proje Oturumu: Son 5s: {s5} · Son 7g: {s7}")
    return "\n".join(lines)

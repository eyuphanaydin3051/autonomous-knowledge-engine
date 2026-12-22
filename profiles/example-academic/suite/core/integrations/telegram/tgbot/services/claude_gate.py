"""Claude Code backup gate: when a Gemini chain may fall back to claude.exe (project work and quota first)."""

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
    load_yaml_file,
    resolve_config_path,
)
from tgbot.services.cli import (  # noqa: F401
    _count_claude_jobs,
)
from tgbot.services.usage import (  # noqa: F401
    fetch_claude_usage_status,
)

logger = logging.getLogger("ake.telegram.router")

_BACKUP_LOCK = threading.Lock()


def _backup_settings() -> Tuple[Dict[str, Any], Optional[Path]]:
    """`models.claude_backup` settings and the state dir (for the backup ledger)."""
    bk, state, _ws = _backup_settings_ws()
    return bk, state


def _backup_settings_ws() -> Tuple[Dict[str, Any], Optional[Path], Optional[Path]]:
    cfg_path = resolve_config_path(None)
    cfg = load_yaml_file(cfg_path) if cfg_path else {}
    models_cfg = cfg.get("models") if isinstance(cfg.get("models"), dict) else {}
    bk = models_cfg.get("claude_backup") if isinstance(models_cfg.get("claude_backup"), dict) else {}
    ws = str(cfg.get("workspace_root") or os.environ.get("AKE_WORKSPACE_ROOT") or "").strip()
    ws_p = Path(ws) if ws else None
    state = ws_p / ".agent" / "scripts" if ws_p else None
    return bk, (state if state is not None and state.is_dir() else None), (ws_p if ws_p is not None and ws_p.is_dir() else None)


_PROJECT_OPEN_PHASE_STATES = ("bekliyor", "aktif", "devam_ediyor", "yarida_kaldi", "yarim")


def _pending_project_work(workspace_root: Optional[Path]) -> List[str]:
    """Projects that may still need Claude Code: an interrupted phase (`kaldigi_yer.aktif`) or an
    open phase in a project the scheduler may start. Empty list = no project demand."""
    if workspace_root is None:
        return ["calisma_alani_bilinmiyor"]  # unknown -> stay strict
    out: List[str] = []
    for pf in sorted(workspace_root.glob("*/04_Proje/proje_kisitlari.json")):
        data = _read_json_safe(pf, None)
        if not isinstance(data, dict):
            continue
        course = pf.parent.parent.name
        kal = data.get("kaldigi_yer") if isinstance(data.get("kaldigi_yer"), dict) else {}
        if kal.get("aktif"):
            out.append(f"{course}:faz{kal.get('faz_no')}_yarida")
            continue
        kis = data.get("kisitlar") if isinstance(data.get("kisitlar"), dict) else {}
        if not kis.get("otomatik_tetikleme_uygun", False):
            continue
        for f in data.get("fazlar") or []:
            if isinstance(f, dict) and str(f.get("durum") or "").strip().lower() in _PROJECT_OPEN_PHASE_STATES:
                out.append(f"{course}:faz{f.get('faz_no')}")
                break
    return out


def _active_exam_mode(bk: Dict[str, Any], now: Optional[datetime] = None) -> Dict[str, str]:
    """`claude_backup.sinav_modu: {ders, bitis}` while `bitis` is in the future, else {}."""
    sm = bk.get("sinav_modu") if isinstance(bk.get("sinav_modu"), dict) else {}
    course = str(sm.get("ders") or "").strip()
    end_raw = str(sm.get("bitis") or "").strip()
    if not course or not end_raw:
        return {}
    try:
        end_dt = datetime.fromisoformat(end_raw.replace("Z", "+00:00"))
        if end_dt.tzinfo is None:
            end_dt = end_dt.replace(tzinfo=datetime.now().astimezone().tzinfo)
    except ValueError:
        return {}
    cur = now or datetime.now().astimezone()
    if cur >= end_dt:
        return {}
    return {"ders": course, "bitis": end_dt.isoformat()}


def _backup_limits(bk: Dict[str, Any], st: Dict[str, Any], course: str, workspace_root: Optional[Path]) -> Dict[str, Any]:
    """Dynamic floors/caps. Strict (base keys) while projects may need Claude Code; `relaxed`
    when no project work is pending or the job belongs to the active exam course. The weekly
    floor shrinks with the time left to the weekly reset (unused weekly quota is lost)."""
    pending = _pending_project_work(workspace_root)
    exam = _active_exam_mode(bk)
    exam_job = bool(exam and course and course.upper() == exam["ders"].upper())
    rel = bk.get("relaxed") if isinstance(bk.get("relaxed"), dict) else {}
    relaxed = bool(rel) and (not pending or exam_job)
    src = rel if relaxed else bk
    lim = {
        "min_s": _backup_num(src, "min_session_remaining_pct", 10 if relaxed else 40),
        "min_w": _backup_num(src, "min_weekly_remaining_pct", 10 if relaxed else 30),
        "max_s": _backup_num(src, "max_session_pct", 60 if relaxed else 15),
        "max_w": _backup_num(src, "max_week_pct", 40 if relaxed else 10),
        "mode": ("sinav:" + exam["ders"]) if (relaxed and exam_job) else ("esnek" if relaxed else "proje_korumasi"),
        "pending": pending,
    }
    if bk.get("weekly_floor_decay", True):
        reset_iso = st.get("weekly_reset_iso")
        try:
            rdt = datetime.fromisoformat(str(reset_iso)) if reset_iso else None
            if rdt is not None:
                hours_left = (rdt - datetime.now().astimezone()).total_seconds() / 3600.0
                lim["min_w"] = round(lim["min_w"] * max(0.0, min(1.0, hours_left / 168.0)), 1)
        except ValueError:
            pass
    return lim


def _backup_num(bk: Dict[str, Any], key: str, default: float) -> float:
    try:
        return float(bk.get(key, default))
    except (TypeError, ValueError):
        return default


def _claude_backup_gate(claude_exe_cfg: str, course: str = "") -> Tuple[bool, str, Dict[str, Any]]:
    """Decide whether a `claude:` model may run as a BACKUP for an agy chain.

    Claude quota belongs to projects first, so a backup runs only when both real `/usage`
    windows have room (5-hour and weekly) and the backup's own booked share in each window
    is under its cap. Returns (allowed, reason, context-for-booking).
    """
    bk, state_dir, ws_root = _backup_settings_ws()
    if bk.get("enabled") is False:
        return False, "claude yedegi kapali", {}
    st = fetch_claude_usage_status(claude_exe_cfg, state_dir=state_dir, timeout=20)
    s_rem, w_rem = st.get("session_remaining_pct"), st.get("weekly_remaining_pct")
    if s_rem is None or w_rem is None:
        return False, "claude kotasi okunamadi", {}
    lim = _backup_limits(bk, st, course, ws_root)
    min_s, min_w, mode = lim["min_s"], lim["min_w"], lim["mode"]
    why_mode = f"mod={mode}" + (f", bekleyen proje: {','.join(lim['pending'])}" if lim["pending"] else "")
    if s_rem < min_s:
        return False, f"5 saatlik kalan %{s_rem} < %{min_s:g} ({why_mode})", {}
    if w_rem < min_w:
        return False, f"haftalik kalan %{w_rem} < %{min_w:g} ({why_mode})", {}
    ledger_p = state_dir / "claude-yedek-kota.json" if state_dir else None
    led = _read_json_safe(ledger_p, {}) if ledger_p else {}
    if not isinstance(led, dict):
        led = {}
    s_key, w_key = str(st.get("session_reset") or ""), str(st.get("weekly_reset") or "")
    s_used = float(led.get("session_used", 0)) if led.get("session_reset") == s_key else 0.0
    w_used = float(led.get("week_used", 0)) if led.get("week_reset") == w_key else 0.0
    max_s, max_w = lim["max_s"], lim["max_w"]
    if s_used >= max_s:
        return False, f"yedek 5 saatlik payi doldu (%{s_used:g}/%{max_s:g})", {}
    if w_used >= max_w:
        return False, f"yedek haftalik payi doldu (%{w_used:g}/%{max_w:g})", {}
    ctx = {
        "ledger": ledger_p, "s_key": s_key, "w_key": w_key, "s_used": s_used, "w_used": w_used,
        "s_before": st.get("session_used_pct"), "w_before": st.get("weekly_used_pct"),
        # Other Claude jobs would pollute the before/after delta: then only the gates apply.
        "bookable": (_count_claude_jobs() or 0) == 0,
    }
    return True, f"{why_mode}; 5s kalan %{s_rem} (sinir %{min_s:g}), haftalik kalan %{w_rem} (sinir %{min_w:g}), yedek payi 5s %{s_used:g}/%{max_s:g}, hafta %{w_used:g}/%{max_w:g}", ctx


def _claude_backup_book(claude_exe_cfg: str, ctx: Dict[str, Any]) -> None:
    ledger_p = ctx.get("ledger")
    if not ledger_p or not ctx.get("bookable"):
        return
    _, state_dir = _backup_settings()
    st = fetch_claude_usage_status(claude_exe_cfg, state_dir=state_dir, timeout=20)
    s_after, w_after = st.get("session_used_pct"), st.get("weekly_used_pct")
    ds = max(0, (s_after or 0) - (ctx.get("s_before") or 0)) if s_after is not None else 0
    dw = max(0, (w_after or 0) - (ctx.get("w_before") or 0)) if w_after is not None else 0
    with _BACKUP_LOCK:
        led = {
            "session_reset": ctx["s_key"], "session_used": ctx["s_used"] + ds,
            "week_reset": ctx["w_key"], "week_used": ctx["w_used"] + dw,
            "updated": datetime.now().astimezone().isoformat(),
        }
        try:
            Path(ledger_p).write_text(json.dumps(led, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass

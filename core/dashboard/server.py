"""Autonomous Knowledge Engine (AKE) Live Web Dashboard Server."""

from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
import json
import mimetypes
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlparse

APP_DIR = Path(__file__).resolve().parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))
import phase3_api
import phase4_api
import phase5_api
import phase6_api
import audit_api

CORE_ROOT = APP_DIR.parent.parent
ORCHESTRATOR_DIR = CORE_ROOT / "core" / "orchestrator"
HTML_PATH = APP_DIR / "index.html"
CSS_PATH = APP_DIR / "styles.css"
JS_PATH = APP_DIR / "app.js"

HOST = "127.0.0.1"
PORT = 8765
TITLE = "Autonomous Knowledge Engine"
TASK_PREFIX = "AKE_"
CONFIG_PATH = CORE_ROOT / "config.example.yaml"
ROOT_DIR = (CORE_ROOT / "workspace").resolve()
SCRIPTS_DIR = ROOT_DIR / ".agent" / "scripts"
MAP_HTML_PATH = ROOT_DIR / "DOSYA_HARITASI.html"

LOG_PATH = SCRIPTS_DIR / "izleyici.log"
OUT_LOG_PATH = SCRIPTS_DIR / "canli-cikti.log"
ERR_LOG_PATH = SCRIPTS_DIR / "canli-hata.log"
TELEGRAM_LOG_PATH = SCRIPTS_DIR / "telegram-bot.log"
LIVE_STATE_PATH = SCRIPTS_DIR / "canli-durum.json"
LOCK_PATH = SCRIPTS_DIR / ".running.lock"
PAUSE_LOCK_PATH = SCRIPTS_DIR / ".pause.lock"
QUOTA_PATH = SCRIPTS_DIR / ".gemini-quota-pause.json"
QUEUE_PATH = SCRIPTS_DIR / "oncelik-kuyrugu.json"
FILE_STATUSES_PATH = SCRIPTS_DIR / "dosya-durumlari.json"
QUEUE_OVERRIDES_PATH = SCRIPTS_DIR / "kuyruk-ayarlar.json"
SESSIONS_PATH = SCRIPTS_DIR / "oturumlar.json"
WATCHER_PS1 = ORCHESTRATOR_DIR / "watcher.ps1"
MAP_PS1 = ORCHESTRATOR_DIR / "map-generator.ps1"

CLI_CONV_DIR = Path.home() / ".gemini" / "antigravity-cli" / "conversations"
IDE_BRAIN_DIR = Path.home() / ".gemini" / "antigravity" / "brain"

COURSES: List[str] = []
CUSTOM_PROJECT_PATTERNS: List[Dict[str, Any]] = []
DELIVERABLE_SUBDIRS: List[str] = ["01_Teslim", "deliverables"]

_TASK_CACHE_LOCK = threading.Lock()
_TASK_CACHE: Dict[str, Any] = {"updatedAt": 0.0, "items": [], "error": None}
_TASK_CACHE_TTL = 6.0

_PANEL_LOGS_LOCK = threading.Lock()
_QUEUE_LOCK = threading.Lock()
_PANEL_LOGS: List[str] = []
_SESSION_FILES_CACHE: Dict[str, int] = {}
_SERVER_INSTANCE: Optional[ThreadingHTTPServer] = None


class DesktopContextError(RuntimeError):
    """Raised when the server is not running on the interactive user desktop."""


def _parse_simple_yaml(text: str) -> Dict[str, Any]:
    root: Dict[str, Any] = {}
    stack: List[Tuple[int, Any]] = [(-1, root)]
    lines = text.splitlines()
    idx = 0
    while idx < len(lines):
        raw = lines[idx]
        idx += 1
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        while len(stack) > 1 and indent <= stack[-1][0]:
            stack.pop()
        parent = stack[-1][1]
        if stripped.startswith("- "):
            val = stripped[2:].strip().strip('"').strip("'")
            if isinstance(parent, list):
                parent.append(val)
            continue
        if ":" not in stripped:
            continue
        k, v = stripped.split(":", 1)
        k = k.strip()
        v = v.strip()
        if v == "":
            next_is_list = False
            for j in range(idx, len(lines)):
                nxt = lines[j].strip()
                if not nxt or nxt.startswith("#"):
                    continue
                next_is_list = nxt.startswith("- ")
                break
            container: Any = [] if next_is_list else {}
            if isinstance(parent, dict):
                parent[k] = container
            stack.append((indent, container))
        else:
            if v.startswith("[") and v.endswith("]"):
                inner = v[1:-1].strip()
                parsed_val: Any = (
                    [x.strip().strip('"').strip("'") for x in inner.split(",") if x.strip()]
                    if inner
                    else []
                )
            elif v.lower() == "true":
                parsed_val = True
            elif v.lower() == "false":
                parsed_val = False
            elif v.isdigit():
                parsed_val = int(v)
            else:
                parsed_val = v.strip('"').strip("'")
            if isinstance(parent, dict):
                parent[k] = parsed_val
    return root


def _load_yaml_file(path: Path) -> Dict[str, Any]:
    raw_text = path.read_text(encoding="utf-8-sig")
    try:
        import yaml  # type: ignore

        loaded = yaml.safe_load(raw_text)
        return loaded if isinstance(loaded, dict) else {}
    except ImportError:
        return _parse_simple_yaml(raw_text)


def load_runtime_config(config_arg: Optional[str] = None) -> None:
    global HOST, PORT, TITLE, TASK_PREFIX, CONFIG_PATH, ROOT_DIR, SCRIPTS_DIR, MAP_HTML_PATH
    global LOG_PATH, OUT_LOG_PATH, ERR_LOG_PATH, TELEGRAM_LOG_PATH, LIVE_STATE_PATH, LOCK_PATH, PAUSE_LOCK_PATH, QUOTA_PATH
    global QUEUE_PATH, FILE_STATUSES_PATH, QUEUE_OVERRIDES_PATH, SESSIONS_PATH
    global COURSES, CUSTOM_PROJECT_PATTERNS, DELIVERABLE_SUBDIRS

    if config_arg:
        cfg_p = Path(config_arg)
        if not cfg_p.is_absolute():
            cfg_p = (Path.cwd() / cfg_p).resolve()
    elif os.environ.get("AKE_CONFIG"):
        cfg_p = Path(os.environ["AKE_CONFIG"]).resolve()
    else:
        default_cfg = CORE_ROOT / "config.yaml"
        cfg_p = default_cfg if default_cfg.is_file() else (CORE_ROOT / "config.example.yaml")

    if not cfg_p.is_file():
        raise FileNotFoundError(f"Config file not found: {cfg_p}")

    CONFIG_PATH = cfg_p.resolve()
    cfg_dir = CONFIG_PATH.parent
    cfg = _load_yaml_file(CONFIG_PATH)

    ws_raw = str(cfg.get("workspace_root", "./workspace"))
    ws_path = Path(os.path.expandvars(ws_raw))
    if not ws_path.is_absolute():
        ws_path = (cfg_dir / ws_path).resolve()
    else:
        ws_path = ws_path.resolve()
    ROOT_DIR = ws_path

    state_raw = str(cfg.get("state_dir", ".agent/scripts"))
    state_p = Path(os.path.expandvars(state_raw))
    SCRIPTS_DIR = state_p if state_p.is_absolute() else (ROOT_DIR / state_p).resolve()

    MAP_HTML_PATH = ROOT_DIR / "DOSYA_HARITASI.html"
    LOG_PATH = SCRIPTS_DIR / "izleyici.log"
    OUT_LOG_PATH = SCRIPTS_DIR / "canli-cikti.log"
    ERR_LOG_PATH = SCRIPTS_DIR / "canli-hata.log"
    TELEGRAM_LOG_PATH = SCRIPTS_DIR / "telegram-bot.log"
    LIVE_STATE_PATH = SCRIPTS_DIR / "canli-durum.json"
    LOCK_PATH = SCRIPTS_DIR / ".running.lock"
    PAUSE_LOCK_PATH = SCRIPTS_DIR / ".pause.lock"
    QUOTA_PATH = SCRIPTS_DIR / ".gemini-quota-pause.json"
    QUEUE_PATH = SCRIPTS_DIR / "oncelik-kuyrugu.json"
    FILE_STATUSES_PATH = SCRIPTS_DIR / "dosya-durumlari.json"
    QUEUE_OVERRIDES_PATH = SCRIPTS_DIR / "kuyruk-ayarlar.json"
    SESSIONS_PATH = SCRIPTS_DIR / "oturumlar.json"

    dash = cfg.get("dashboard") if isinstance(cfg.get("dashboard"), dict) else {}
    HOST = str(dash.get("host", "127.0.0.1"))
    PORT = int(dash.get("port", 8765))
    TITLE = str(dash.get("title", "Autonomous Knowledge Engine"))

    sched = cfg.get("scheduler") if isinstance(cfg.get("scheduler"), dict) else {}
    TASK_PREFIX = str(sched.get("task_prefix", "AKE_"))

    ws_file_raw = cfg.get("workspace_file")
    if ws_file_raw:
        ws_file = Path(os.path.expandvars(str(ws_file_raw)))
        if not ws_file.is_absolute():
            ws_file = (cfg_dir / ws_file).resolve()
    else:
        ws_file = CORE_ROOT / "workspace.example.json"
        for cand_ws in (
            cfg_dir / "workspace.json",
            ROOT_DIR / ".agent" / "config" / "workspace.json",
            ROOT_DIR / "workspace.json",
        ):
            if cand_ws.is_file():
                ws_file = cand_ws
                break

    ws_data: Dict[str, Any] = {}
    if ws_file.is_file():
        ws_data = _read_json_safe(ws_file, {}) or {}

    COURSES = [str(c) for c in ws_data.get("courses", []) if c]
    raw_patterns = ws_data.get("custom_project_patterns", [])
    CUSTOM_PROJECT_PATTERNS = [p for p in raw_patterns if isinstance(p, dict)]
    if isinstance(ws_data.get("deliverable_subdirs"), list) and ws_data["deliverable_subdirs"]:
        DELIVERABLE_SUBDIRS = [str(x) for x in ws_data["deliverable_subdirs"]]


def panel_log(level: str, msg: str) -> None:
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] [{level}] {msg}"
    with _PANEL_LOGS_LOCK:
        _PANEL_LOGS.append(line)
        if len(_PANEL_LOGS) > 100:
            del _PANEL_LOGS[:-100]


def _read_text_safe(path: Path) -> str:
    if not path.exists():
        return ""
    for enc in ("utf-8-sig", "utf-8", "cp1254", "latin-1"):
        try:
            return path.read_text(encoding=enc)
        except Exception:
            continue
    return ""


def _read_json_safe(path: Path, default: Any) -> Any:
    raw = _read_text_safe(path).strip()
    if not raw:
        return default
    try:
        return json.loads(raw)
    except Exception:
        return default


def _write_json_safe(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _parse_iso_dt(value: Any) -> Optional[datetime]:
    if not isinstance(value, str):
        return None
    s = value.strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(s)
    except Exception:
        pass
    try:
        return datetime.strptime(s[:19], "%Y-%m-%d %H:%M:%S")
    except Exception:
        return None


def _tail_lines(path: Path, count: int) -> List[str]:
    text = _read_text_safe(path)
    if not text:
        return []
    return text.splitlines()[-count:]


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong()
            if ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return exit_code.value == 259  # STILL_ACTIVE
            return True
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    except Exception:
        return False


def _get_active_activity() -> Dict[str, Any]:
    lines = _tail_lines(LOG_PATH, 40)
    for line in reversed(lines):
        if "agy tamamlandi" in line or "calismasi tamamlandi" in line:
            break
        m = re.search(
            r"\[([^\]]+)\]\s+agy baslatiliyor.*?->\s*Model:\s*([^|]+)\|\s*Hedef:\s*(.+)$",
            line,
        )
        if m:
            return {
                "mode": m.group(1).strip(),
                "model": m.group(2).strip(),
                "target": m.group(3).strip(),
            }
    for line in reversed(lines):
        m_mode = re.search(r"^\[\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}\]\s+\[([^\]]+)\]\s+(.+)$", line)
        if m_mode:
            return {
                "mode": m_mode.group(1).strip(),
                "model": "",
                "target": m_mode.group(2).strip()[:120],
            }
    return {}


def _get_lock_status() -> Dict[str, Any]:
    paused = PAUSE_LOCK_PATH.exists()
    paused_at = None
    if paused:
        try:
            paused_at = datetime.fromtimestamp(PAUSE_LOCK_PATH.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            paused_at = None
    if not LOCK_PATH.exists():
        return {
            "active": False,
            "paused": paused,
            "pausedAt": paused_at,
            "pid": None,
            "alive": False,
            "mode": None,
            "target": None,
            "model": None,
            "startedAt": None,
            "ageMinutes": None,
        }
    raw = _read_text_safe(LOCK_PATH).strip()
    pid = None
    mode = None
    started_at = None
    m_pid = re.search(r"PID[:=]\s*(\d+)", raw, re.I)
    if m_pid:
        pid = int(m_pid.group(1))
    elif raw.isdigit():
        pid = int(raw)
    m_mode = re.search(r"Mode[:=]\s*([^\r\n|;]+)", raw, re.I)
    if m_mode:
        mode = m_mode.group(1).strip()
    try:
        mtime = LOCK_PATH.stat().st_mtime
        started_at = datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M:%S")
        age_min = round((time.time() - mtime) / 60.0, 1)
    except Exception:
        age_min = None
    alive = _is_pid_alive(pid) if pid else False
    activity = _get_active_activity() if alive else {}
    return {
        "active": True,
        "paused": paused,
        "pausedAt": paused_at,
        "pid": pid,
        "alive": alive,
        "mode": mode or activity.get("mode"),
        "target": activity.get("target"),
        "model": activity.get("model"),
        "startedAt": started_at,
        "ageMinutes": age_min,
        "raw": raw,
    }


_LIVE_USAGE_LOCK = threading.Lock()
_LIVE_USAGE_CACHE: Dict[str, Any] = {"ts": 0.0, "data": None, "refreshing": False}
_LIVE_USAGE_TTL_SEC = 60.0


def _refresh_live_usage_sync() -> Dict[str, Any]:
    tg_dir = str(CORE_ROOT / "core" / "integrations" / "telegram")
    if tg_dir not in sys.path:
        sys.path.insert(0, tg_dir)
    import action_router as _ar  # type: ignore

    agy_res = _ar.fetch_agy_usage(agy_exe_cfg="auto", timeout=12)
    claude_res = _ar.fetch_claude_usage_status(
        claude_exe_cfg="auto",
        state_dir=SCRIPTS_DIR,
        timeout=8,
    )
    snap = {
        "ok": True,
        "updatedAt": datetime.now().strftime("%H:%M:%S"),
        "agy": agy_res,
        "claude": claude_res,
    }
    with _LIVE_USAGE_LOCK:
        _LIVE_USAGE_CACHE["ts"] = time.time()
        _LIVE_USAGE_CACHE["data"] = snap
        _LIVE_USAGE_CACHE["refreshing"] = False
    return snap


def _get_live_usage_snapshot(force: bool = False) -> Dict[str, Any]:
    now_t = time.time()
    with _LIVE_USAGE_LOCK:
        cached = _LIVE_USAGE_CACHE.get("data")
        age = now_t - float(_LIVE_USAGE_CACHE.get("ts") or 0.0)
        is_ref = bool(_LIVE_USAGE_CACHE.get("refreshing"))
        if (not force) and cached is not None and age < _LIVE_USAGE_TTL_SEC:
            return cached
        if (not force) and cached is not None and (not is_ref):
            _LIVE_USAGE_CACHE["refreshing"] = True
            threading.Thread(target=_refresh_live_usage_sync, daemon=True).start()
            return cached
        if (not force) and cached is None and (not is_ref):
            _LIVE_USAGE_CACHE["refreshing"] = True
            threading.Thread(target=_refresh_live_usage_sync, daemon=True).start()
            return {"ok": False, "loading": True, "updatedAt": "", "agy": None, "claude": None}
    try:
        return _refresh_live_usage_sync()
    except Exception as exc:
        with _LIVE_USAGE_LOCK:
            _LIVE_USAGE_CACHE["refreshing"] = False
        return {"ok": False, "error": str(exc), "updatedAt": "", "agy": None, "claude": None}


def _get_quota_status() -> Dict[str, Any]:
    data = _read_json_safe(QUOTA_PATH, None)
    if not isinstance(data, dict):
        return {
            "paused": False,
            "pausedAt": None,
            "retryAfter": None,
            "pauseUntil": None,
            "remainingSec": 0,
            "backoffStep": 0,
            "errorCode": None,
            "manualLock": False,
            "reason": None,
        }
    paused_at = data.get("paused_at") or data.get("PausedAt")
    retry_after = data.get("retry_after") or data.get("PauseUntil")
    try:
        backoff_step = int(data.get("backoff_step") or 0)
    except Exception:
        backoff_step = 0
    error_code = data.get("error_code")
    manual_lock = bool(data.get("manual_lock", False))
    reason = data.get("reason") or data.get("Reason")
    remaining_sec = 0
    dt = _parse_iso_dt(retry_after)
    if dt is not None:
        now = datetime.now(dt.tzinfo) if dt.tzinfo else datetime.now()
        diff = int((dt - now).total_seconds())
        if diff > 0:
            remaining_sec = diff
    paused = bool(manual_lock or remaining_sec > 0)
    return {
        "paused": paused,
        "pausedAt": paused_at,
        "retryAfter": retry_after,
        "pauseUntil": retry_after,
        "remainingSec": remaining_sec,
        "backoffStep": backoff_step,
        "errorCode": error_code,
        "manualLock": manual_lock,
        "reason": reason,
    }


def _get_file_statuses() -> List[Dict[str, Any]]:
    raw = _read_json_safe(FILE_STATUSES_PATH, [])
    entries: List[Any] = []
    if isinstance(raw, list):
        entries = raw
    elif isinstance(raw, dict):
        if isinstance(raw.get("items"), list):
            entries = raw["items"]
        elif isinstance(raw.get("files"), list):
            entries = raw["files"]
        else:
            entries = [v for v in raw.values() if isinstance(v, dict)]
    out: List[Dict[str, Any]] = []
    for item in entries:
        if not isinstance(item, dict):
            continue
        out.append(
            {
                "course": str(item.get("course") or item.get("Course") or ""),
                "fileName": str(item.get("fileName") or item.get("FileName") or ""),
                "relPath": str(item.get("relPath") or item.get("RelPath") or ""),
                "status": str(item.get("status") or item.get("Status") or ""),
                "reason": str(item.get("reason") or item.get("Reason") or ""),
                "updatedAt": str(item.get("updatedAt") or item.get("UpdatedAt") or ""),
            }
        )
    return out


def _override_key(course: str, file_name: str) -> str:
    return f"{course.strip()}|{file_name.strip()}"


def _override_entry_key(entry: Any) -> str:
    if isinstance(entry, str):
        return entry.strip()
    if isinstance(entry, dict):
        c = str(entry.get("course") or entry.get("Course") or "").strip()
        f = str(entry.get("fileName") or entry.get("FileName") or "").strip()
        if c or f:
            return _override_key(c, f)
    return ""


def _load_queue_overrides() -> Dict[str, List[Any]]:
    raw = _read_json_safe(QUEUE_OVERRIDES_PATH, {})
    if not isinstance(raw, dict):
        raw = {}
    out: Dict[str, List[Any]] = {}
    for k in ("pinned", "deferred", "removed", "urgent_telegram"):
        val = raw.get(k)
        out[k] = list(val) if isinstance(val, list) else []
    for k, v in raw.items():
        if k not in out:
            out[k] = v
    return out


def _infer_queue_lane(item: Dict[str, Any]) -> str:
    lane = str(item.get("Lane") or item.get("lane") or "").strip()
    if lane in ("FastLane", "HeavyLane"):
        return lane
    cat = str(item.get("Category") or item.get("category") or "")
    tier = str(item.get("Tier") or item.get("tier") or "")
    if re.search(r"odev|proje|homework|project", cat, re.I) or tier.startswith(("2_", "4_")):
        return "HeavyLane"
    return "FastLane"


def _get_queue_items() -> List[Dict[str, Any]]:
    queue_raw = _read_json_safe(QUEUE_PATH, [])
    if not isinstance(queue_raw, list):
        queue_raw = [queue_raw] if isinstance(queue_raw, dict) else []
    overrides = _load_queue_overrides()
    pinned_set = {_override_entry_key(x).lower() for x in overrides.get("pinned", []) if _override_entry_key(x)}
    deferred_set = {_override_entry_key(x).lower() for x in overrides.get("deferred", []) if _override_entry_key(x)}
    removed_set = {_override_entry_key(x).lower() for x in overrides.get("removed", []) if _override_entry_key(x)}
    urgent_set = {_override_entry_key(x).lower() for x in overrides.get("urgent_telegram", []) if _override_entry_key(x)}

    items: List[Dict[str, Any]] = []
    for raw_item in queue_raw:
        if not isinstance(raw_item, dict):
            continue
        course = str(raw_item.get("Course") or raw_item.get("course") or "")
        file_name = str(raw_item.get("FileName") or raw_item.get("fileName") or "")
        k_lower = _override_key(course, file_name).lower()
        if k_lower in removed_set:
            continue
        item = dict(raw_item)
        item["Course"] = course
        item["FileName"] = file_name
        item["Tier"] = str(raw_item.get("Tier") or raw_item.get("tier") or "")
        item["Category"] = str(raw_item.get("Category") or raw_item.get("category") or "")
        item["IsNew"] = bool(raw_item.get("IsNew") if "IsNew" in raw_item else raw_item.get("isNew", False))
        item["Lane"] = _infer_queue_lane(item)
        item["Pinned"] = bool(raw_item.get("Pinned") or raw_item.get("pinned") or (k_lower in pinned_set))
        item["Deferred"] = bool(raw_item.get("Deferred") or raw_item.get("deferred") or (k_lower in deferred_set))
        item["UrgentTelegram"] = bool(
            raw_item.get("UrgentTelegram") or raw_item.get("urgent_telegram") or (k_lower in urgent_set)
        )
        items.append(item)
    return items


def _build_queue_payload() -> Dict[str, Any]:
    with _QUEUE_LOCK:
        return {
            "ok": True,
            "queue": _get_queue_items(),
            "pendingFiles": _get_pending_files(),
            "fileStatuses": _get_file_statuses(),
            "overrides": _load_queue_overrides(),
        }


def _query_scheduled_tasks() -> List[Dict[str, Any]]:
    escaped_prefix = re.escape(TASK_PREFIX).replace("'", "''")
    ps_cmd = (
        f"Get-ScheduledTask | Where-Object {{ $_.TaskName -match '^{escaped_prefix}' }} | "
        "ForEach-Object { $i = Get-ScheduledTaskInfo -TaskName $_.TaskName; "
        "[PSCustomObject]@{ Task=$_.TaskName; State=$_.State.ToString(); "
        "LastRun=$(if($i.LastRunTime.Year -gt 1999){$i.LastRunTime.ToString('yyyy-MM-dd HH:mm:ss')}else{''}); "
        "NextRun=$(if($i.NextRunTime -and $i.NextRunTime.Year -gt 1999){$i.NextRunTime.ToString('yyyy-MM-dd HH:mm:ss')}else{''}); "
        "Result=$i.LastTaskResult } } | ConvertTo-Json -Compress"
    )
    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    res = subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_cmd],
        capture_output=True,
        text=True,
        timeout=10,
        creationflags=creation_flags,
    )
    if res.returncode != 0 or not res.stdout.strip():
        return []
    parsed = json.loads(res.stdout.strip())
    if isinstance(parsed, dict):
        return [parsed]
    return parsed if isinstance(parsed, list) else []


_TASK_REFRESHING = threading.Event()


def _refresh_tasks_background() -> None:
    try:
        _get_tasks_cached(force=True)
    finally:
        _TASK_REFRESHING.clear()


def _get_tasks_cached(force: bool = False) -> Dict[str, Any]:
    now = time.time()
    with _TASK_CACHE_LOCK:
        fresh = (now - _TASK_CACHE["updatedAt"] < _TASK_CACHE_TTL)
        if not force and _TASK_CACHE["items"]:
            if not fresh and not _TASK_REFRESHING.is_set():
                # Stale-while-revalidate: the scheduled-task query spawns PowerShell (1.5-4 s);
                # serve the last list now and refresh it off the request path.
                _TASK_REFRESHING.set()
                threading.Thread(target=_refresh_tasks_background, daemon=True).start()
            return {"items": _TASK_CACHE["items"], "error": _TASK_CACHE["error"]}
    try:
        items = _query_scheduled_tasks()
        with _TASK_CACHE_LOCK:
            _TASK_CACHE["updatedAt"] = time.time()
            _TASK_CACHE["items"] = items
            _TASK_CACHE["error"] = None
        return {"items": items, "error": None}
    except Exception as exc:
        with _TASK_CACHE_LOCK:
            return {"items": _TASK_CACHE["items"], "error": str(exc)}


def _get_agy_processes() -> List[Dict[str, Any]]:
    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    try:
        res = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq agy.exe", "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            timeout=5,
            creationflags=creation_flags,
        )
        procs: List[Dict[str, Any]] = []
        for line in res.stdout.splitlines():
            line = line.strip()
            if not line or "INFO:" in line or "agy.exe" not in line.lower():
                continue
            parts = [p.strip('"') for p in line.split('","')]
            if len(parts) >= 2:
                procs.append({"name": parts[0], "pid": parts[1]})
        return procs
    except Exception:
        return []


def _get_pending_files() -> List[Dict[str, Any]]:
    pending: List[Dict[str, Any]] = []
    for course in COURSES:
        ham_dir = ROOT_DIR / course / "00_Ham_Materyaller"
        if not ham_dir.exists():
            continue
        for p in ham_dir.rglob("*"):
            if not p.is_file():
                continue
            rel = str(p.relative_to(ham_dir))
            if any(part in rel for part in ("Islenenler", "_Diger_Dosyalar", "_Arsiv")):
                continue
            try:
                st = p.stat()
                pending.append(
                    {
                        "course": course,
                        "name": p.name,
                        "relPath": str(p.relative_to(ROOT_DIR)),
                        "sizeKB": round(st.st_size / 1024.0, 1),
                        "modified": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M"),
                    }
                )
            except Exception:
                continue
    return pending


def _get_live_run_status() -> Dict[str, Any]:
    data = _read_json_safe(LIVE_STATE_PATH, None)
    if not isinstance(data, dict):
        return {
            "state": "idle",
            "pid": None,
            "mode": None,
            "course": "",
            "startedAt": None,
            "updatedAt": None,
            "finishedAt": None,
            "durationSec": 0,
            "elapsedSec": 0,
            "step": 0,
            "totalSteps": 0,
            "percent": 0,
            "stageTitle": "",
            "stageDetail": "",
            "activeModel": "",
            "activeTarget": "",
            "agyPid": 0,
            "agyElapsedSec": 0,
            "summary": "",
            "recentEvents": [],
        }
    out = dict(data)
    state = str(out.get("state") or "idle").strip().lower()
    raw_pid = out.get("pid")
    try:
        pid = int(raw_pid) if raw_pid else None
    except Exception:
        pid = None

    started_at = str(out.get("startedAt") or "").strip()
    elapsed_sec = int(out.get("durationSec") or 0)
    age_from_start = None
    if started_at:
        try:
            dt = datetime.fromisoformat(started_at)
            now_dt = datetime.now(dt.tzinfo) if dt.tzinfo else datetime.now()
            age_from_start = max(0, int((now_dt - dt).total_seconds()))
        except Exception:
            age_from_start = None

    if state in ("running", "starting"):
        if age_from_start is not None:
            elapsed_sec = age_from_start
        alive = _is_pid_alive(pid) if pid else False
        if pid and not alive and not LOCK_PATH.exists() and (age_from_start is None or age_from_start > 2):
            state = "interrupted"
            out["state"] = "interrupted"
            out["stageTitle"] = out.get("stageTitle") or "Beklenmedik Şekilde Kesildi"
            if not out.get("summary"):
                out["summary"] = "İşlem tamamlanmadan kapandı (canli-hata.log / izleyici.log kontrol edin)."
    out["pid"] = pid
    out["elapsedSec"] = elapsed_sec
    if not isinstance(out.get("recentEvents"), list):
        out["recentEvents"] = []
    return out


def _infer_task_kind_and_model(
    *,
    file_name: str = "",
    allowed_target: str = "",
    category: str = "",
    tier: str = "",
    skill: str = "",
    prompt_context: str = "",
    explicit_model: str = "",
    models_cfg: Optional[Dict[str, Any]] = None,
) -> Tuple[str, str]:
    mcfg = models_cfg if isinstance(models_cfg, dict) else {}
    proj_m = str(mcfg.get("project_primary") or "claude:opus:medium").strip()
    hw_m = str(mcfg.get("homework_primary") or "gemini-4-neon-medium").strip()
    std_m = str(mcfg.get("standard_primary") or "gemini-helium-high").strip()
    light_m = str(mcfg.get("light_primary") or "gemini-helium-medium").strip()
    audit_m = str(mcfg.get("audit_primary") or "gemini-4-neon-medium").strip()

    blob = " ".join([file_name, allowed_target, category, tier, skill, prompt_context[:300]]).lower()
    fn_low = str(file_name or "").lower()
    if any(k in blob for k in ("proje", "project", "phase1", "phase2", "phase3", "p1.1", "p1.2", "p2.1", "p2.2", "p3.1", "p3.2", "rapor-latex", "-proje")):
        kind = "Proje"
        inferred_model = proj_m
    elif any(k in blob for k in ("odev", "ödev", "homework", "hw", "study set", "soru", "quiz", "exam", "midterm", "final", "problem")):
        kind = "Ödev / Soru"
        inferred_model = hw_m
    elif any(k in blob for k in ("sunum", "presentation", ".pptx", ".ppt")):
        kind = "Sunum"
        inferred_model = std_m
    elif any(k in blob for k in ("denetim", "audit", "terminoloj")):
        kind = "Denetim"
        inferred_model = audit_m
    elif any(k in blob for k in ("triyaj", "triage")) or fn_low.endswith((".png", ".jpg", ".jpeg", ".webp")):
        kind = "Triyaj"
        inferred_model = light_m
    else:
        kind = "Ders Notu"
        inferred_model = std_m

    final_model = str(explicit_model or "").strip() or inferred_model
    return kind, final_model


def _import_project_scheduler():
    orch_dir = str(CORE_ROOT / "core" / "orchestrator")
    if orch_dir not in sys.path:
        sys.path.insert(0, orch_dir)
    import project_scheduler as _ps  # type: ignore
    return _ps


def _agy_gemini_buckets(agy: Any) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    if not isinstance(agy, dict):
        return out
    for g in agy.get("groups") or []:
        if not isinstance(g, dict) or str(g.get("name") or "") != "Gemini Models":
            continue
        for b in g.get("buckets") or []:
            if isinstance(b, dict) and not b.get("disabled"):
                try:
                    pct = round(float(b.get("remaining_fraction")) * 100)
                except (TypeError, ValueError):
                    pct = None
                out[str(b.get("window") or "")] = {"remainingPct": pct, "resetIso": b.get("reset_time")}
    return out


def build_projects_payload() -> Dict[str, Any]:
    """Project tracking view (INC-038): phases, stages, the next stage and what would block it.

    Uses cached quota numbers only (no `claude /usage` call here); the real gates run again
    inside ProjectLoop when a stage is started."""
    _ps = _import_project_scheduler()
    usage = _get_live_usage_snapshot(force=False) or {}
    claude = usage.get("claude") if isinstance(usage.get("claude"), dict) else {}
    agy = usage.get("agy") if isinstance(usage.get("agy"), dict) else None
    gem = _agy_gemini_buckets(agy)
    limits = {
        "updatedAt": usage.get("updatedAt") or "",
        "claude": {
            "sessionRemainingPct": claude.get("session_remaining_pct"),
            "weeklyRemainingPct": claude.get("weekly_remaining_pct"),
            "sessionResetIso": claude.get("session_reset_iso") or "",
            "weeklyResetIso": claude.get("weekly_reset_iso") or "",
            "minSessionPct": _ps.MIN_SESSION_REMAINING_PCT,
            "minWeeklyPct": _ps.MIN_WEEKLY_REMAINING_PCT,
        },
        "agyGemini": {
            "fiveHour": gem.get("5h") or {},
            "weekly": gem.get("weekly") or {},
            "minPct": round(_ps.AGY_MIN_REMAINING_FRACTION * 100),
        },
    }

    tasks = _get_tasks_cached(force=False).get("items") or []
    sched_task = next((t for t in tasks if str(t.get("Task") or "").endswith("_Proje_Zamanlayici")), None) or {}
    scheduler = {
        "task": sched_task.get("Task") or "",
        "state": sched_task.get("State") or "",
        "lastRun": sched_task.get("LastRun") or "",
        "nextRun": sched_task.get("NextRun") or "",
        "logTail": _tail_lines(SCRIPTS_DIR / "proje-zamanlayici.log", 12),
        "loopRunning": (SCRIPTS_DIR / _ps.LOOP_LOCK_NAME).exists(),
    }

    tracker = _read_json_safe(SCRIPTS_DIR / "proje-kota-takibi.json", {})
    proj_usage = tracker.get("projects") if isinstance(tracker, dict) and isinstance(tracker.get("projects"), dict) else {}
    projects: List[Dict[str, Any]] = []
    for pf in sorted(ROOT_DIR.glob("*/04_Proje/proje_kisitlari.json")):
        pdata = _read_json_safe(pf, None)
        if not isinstance(pdata, dict):
            continue
        course = str(pdata.get("ders") or pf.parent.parent.name).strip()
        kisitlar = pdata.get("kisitlar") if isinstance(pdata.get("kisitlar"), dict) else {}
        cap_pct = int(kisitlar.get("claude_proje_butce_esigi_yuzde") or 50)
        used_pct = int((proj_usage.get(course) or {}).get("weekly_used_pct") or 0) if isinstance(proj_usage.get(course), dict) else 0
        running = False
        running_job_id = ""
        try:
            rj = _ps._running_project_job(SCRIPTS_DIR, course)
            running_job_id = str((rj or {}).get("jobId") or "")
            running = bool(rj) or bool(_ps._is_course_in_queue(SCRIPTS_DIR, course))
        except Exception:
            pass

        phases_out: List[Dict[str, Any]] = []
        for f in sorted([x for x in (pdata.get("fazlar") or []) if isinstance(x, dict)], key=lambda x: int(x.get("faz_no") or 0)):
            stages_out = []
            for s in _ps._phase_stages(f):
                job = str(s.get("is_kimligi") or "")
                m = re.search(r"jobId=([0-9a-fA-F]+)", job)
                job_id = m.group(1) if m else ""
                stages_out.append({
                    "no": s.get("no"),
                    "name": s.get("ad") or "",
                    "model": s.get("model") or "",
                    "status": "calisiyor" if (running_job_id and job_id == running_job_id) else (_ps._status(s) or "bekliyor"),
                    "dispatchedModel": s.get("baslatilan_model") or "",
                    "startedAt": s.get("baslatma_zamani") or "",
                    "jobId": job_id,
                    "reportExists": bool(job_id) and (SCRIPTS_DIR / f"agent-dispatch-{job_id}.md").is_file(),
                    "reportPath": str(SCRIPTS_DIR / f"agent-dispatch-{job_id}.md") if job_id else "",
                    "summary": s.get("ozet") or "",
                })
            phases_out.append({
                "no": f.get("faz_no"),
                "title": f.get("baslik") or "",
                "status": _ps._effective_phase_status(f) or "bekliyor",
                "rawStatus": _ps._status(f),
                "model": f.get("atanan_model") or "",
                "completedAt": f.get("tamamlanma_tarihi") or "",
                "stages": stages_out,
            })

        # What would ProjectLoop start next, and what would stop it?
        nxt: Dict[str, Any] = {}
        blockers: List[str] = []
        cand, reason = _ps._select_candidate_phase(pdata, date.today(), proj_used_week=used_pct, cap_pct=cap_pct)
        if not cand:
            nxt = {"none": True, "reason": reason}
        else:
            ph = cand["phase"]
            st = _ps._next_stage(ph) if _ps._phase_stages(ph) else None
            if _ps._phase_stages(ph) and st is None:
                model = ""
                blockers.append("Tüm aşamalar bitti; faz bir sonraki turda kapatılacak.")
            elif st is not None:
                model = _ps._stage_model(st)
                if not model:
                    blockers.append(f"Aşama {st.get('no')} modeli tam kimlik değil: {st.get('model')!r}")
            else:
                model = _ps._extract_primary_model(str(ph.get("atanan_model") or ""), "claude:opus:medium")
            nxt = {
                "phaseNo": ph.get("faz_no"),
                "stageNo": st.get("no") if st else None,
                "stageName": st.get("ad") if st else "",
                "model": model,
                "mode": cand.get("mode"),
            }
            if running:
                blockers.append(f"Bu ders için çalışan bir iş var{(' (' + running_job_id + ')') if running_job_id else ' (kuyrukta)'}.")
            is_agy_model = bool(model) and model.lower().startswith(("agy:", "gemini-"))
            if is_agy_model:
                ab = _ps._agy_quota_block(model, agy)
                if ab:
                    blockers.append("agy Gemini kotası dolu: " + ab)
            elif model:
                if used_pct >= cap_pct:
                    blockers.append(f"Ders haftalık payı dolu (%{used_pct} / %{cap_pct}).")
                sr = claude.get("session_remaining_pct")
                wr = claude.get("weekly_remaining_pct")
                if sr is not None and int(sr) < _ps.MIN_SESSION_REMAINING_PCT:
                    blockers.append(f"Claude Code 5 saatlik kalan %{sr} < %{_ps.MIN_SESSION_REMAINING_PCT}.")
                if wr is not None and int(wr) < _ps.MIN_WEEKLY_REMAINING_PCT:
                    blockers.append(f"Claude Code haftalık kalan %{wr} < %{_ps.MIN_WEEKLY_REMAINING_PCT}.")
        projects.append({
            "course": course,
            "autoEnabled": bool(kisitlar.get("otomatik_tetikleme_uygun", False)),
            "capPct": cap_pct,
            "usedPct": used_pct,
            "running": running,
            "phases": phases_out,
            "next": nxt,
            "blockers": blockers,
        })
    return {"ok": True, "limits": limits, "scheduler": scheduler, "projects": projects}


def _get_project_phases_overview() -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    tracker = _read_json_safe(SCRIPTS_DIR / "proje-kota-takibi.json", {})
    proj_usage = tracker.get("projects") if isinstance(tracker, dict) and isinstance(tracker.get("projects"), dict) else {}
    for pf in sorted(ROOT_DIR.glob("*/04_Proje/proje_kisitlari.json")):
        pdata = _read_json_safe(pf, None)
        if not isinstance(pdata, dict):
            continue
        course = str(pdata.get("ders") or pf.parent.parent.name).strip()
        kisitlar = pdata.get("kisitlar") if isinstance(pdata.get("kisitlar"), dict) else {}
        kaldigi = pdata.get("kaldigi_yer") if isinstance(pdata.get("kaldigi_yer"), dict) else {}
        cap_pct = int(kisitlar.get("claude_proje_butce_esigi_yuzde") or 50)
        auto_en = bool(kisitlar.get("otomatik_tetikleme_uygun", False))
        used_pct = int((proj_usage.get(course) or {}).get("weekly_used_pct") or 0) if isinstance(proj_usage.get(course), dict) else 0
        fazlar = pdata.get("fazlar") if isinstance(pdata.get("fazlar"), list) else []
        next_marked = False
        for f in sorted([x for x in fazlar if isinstance(x, dict)], key=lambda x: int(x.get("faz_no") or 0)):
            durum = str(f.get("durum") or "bekliyor").strip().lower()
            is_next = False
            if (not next_marked) and durum != "tamamlandi":
                is_next = True
                next_marked = True
            raw_mod = str(f.get("atanan_model") or "")
            m_cl = re.search(r"\b(claude:[a-z0-9._-]+(?::[a-z]+)?)\b", raw_mod, re.IGNORECASE)
            m_ag = re.search(r"\b((?:agy:)?gemini-[a-z0-9._-]+)\b", raw_mod, re.IGNORECASE)
            short_mod = m_cl.group(1).lower() if m_cl else (m_ag.group(1).lower() if m_ag else "claude:opus:medium")
            out.append({
                "course": course,
                "fazNo": int(f.get("faz_no") or 0),
                "title": str(f.get("baslik") or ""),
                "status": durum,
                "startDate": str(f.get("planlanan_baslangic") or ""),
                "targetEnd": str(f.get("hedef_bitis") or f.get("tamamlanma_tarihi") or ""),
                "model": short_mod,
                "budgetPct": int(f.get("claude_butce_payi_yuzde") or 0),
                "capPct": cap_pct,
                "usedPct": used_pct,
                "dateLocked": bool(f.get("erken_baslatma_engeli", False)),
                "autoEnabled": auto_en,
                "isNext": is_next,
                "hasResume": bool(kaldigi.get("aktif")) and int(kaldigi.get("faz_no") or 0) == int(f.get("faz_no") or 0),
            })
    return out


def build_status_payload(force_tasks: bool = False) -> Dict[str, Any]:
    tasks_info = _get_tasks_cached(force=force_tasks)
    with _QUEUE_LOCK:
        queue_items = _get_queue_items()
        file_statuses = _get_file_statuses()
        queue_overrides = _load_queue_overrides()
    cfg_p = _resolve_runtime_cfg_path()
    try:
        models_cfg = phase5_api.get_model_settings(cfg_p).get("models") or {}
    except Exception:
        models_cfg = {}

    for qi in queue_items:
        if not isinstance(qi, dict):
            continue
        kind, mod = _infer_task_kind_and_model(
            file_name=str(qi.get("FileName") or ""),
            allowed_target=str(qi.get("AllowedTarget") or ""),
            category=str(qi.get("Category") or qi.get("JobType") or ""),
            tier=str(qi.get("Tier") or ""),
            skill=str(qi.get("Skill") or ""),
            prompt_context=str(qi.get("PromptContext") or ""),
            explicit_model=str(qi.get("Model") or ""),
            models_cfg=models_cfg,
        )
        qi["TaskKind"] = kind
        qi["AssignedModel"] = mod

    pending_files = _get_pending_files()
    for pf in pending_files:
        if not isinstance(pf, dict):
            continue
        kind, mod = _infer_task_kind_and_model(
            file_name=str(pf.get("name") or ""),
            allowed_target=str(pf.get("relPath") or pf.get("path") or ""),
            models_cfg=models_cfg,
        )
        pf["taskKind"] = kind
        pf["assignedModel"] = mod
    sessions_raw = _read_json_safe(SESSIONS_PATH, [])
    if not isinstance(sessions_raw, list):
        sessions_raw = [sessions_raw] if isinstance(sessions_raw, dict) else []

    map_mtime = ""
    if MAP_HTML_PATH.exists():
        map_mtime = datetime.fromtimestamp(MAP_HTML_PATH.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")

    recent_sessions = []
    for s in reversed(sessions_raw[-50:]):
        if not isinstance(s, dict):
            continue
        cid = str(s.get("ConversationId", "")).strip()
        engine = _session_engine(s)
        if engine == "claude":
            has_db = bool(cid and _find_claude_transcript(cid) is not None)
        else:
            has_db = bool(cid and (CLI_CONV_DIR / f"{cid}.db").exists())
        item = dict(s)
        item["hasTranscript"] = has_db
        item["engine"] = engine
        item["sourceKind"] = _session_source_kind(s)
        if s.get("ExitCode") == 0 and cid:
            if cid not in _SESSION_FILES_CACHE:
                _SESSION_FILES_CACHE[cid] = len(get_session_files(cid).get("files", []))
            item["filesCount"] = _SESSION_FILES_CACHE[cid]
        else:
            item["filesCount"] = 0
        recent_sessions.append(item)

    with _PANEL_LOGS_LOCK:
        panel_lines = list(_PANEL_LOGS)

    ok_desk, desk_name = _is_interactive_desktop()
    staging_info = phase3_api.list_staging(ROOT_DIR, SCRIPTS_DIR)
    quarantine_info = phase3_api.list_quarantine(ROOT_DIR, SCRIPTS_DIR)
    active_quarantine = [q for q in quarantine_info.get("items", []) if q.get("status") == "quarantined"]
    ready_staging = [s for s in staging_info.get("items", []) if s.get("status") == "ready_for_approval"]
    reviews_info = phase4_api.list_reviews(ROOT_DIR, SCRIPTS_DIR)
    verifications = phase4_api.list_verifications(SCRIPTS_DIR)
    _, deadlines_info = phase4_api.get_or_update_deadlines(ROOT_DIR, SCRIPTS_DIR, None)
    deadlines_list = deadlines_info.get("deadlines", []) if isinstance(deadlines_info, dict) else []
    urgent_deadlines = [d for d in deadlines_list if d.get("urgent")]

    kb_path = ROOT_DIR / ".agent" / "knowledge.db"
    kb_info = {
        "exists": kb_path.is_file(),
        "sizeKB": round(kb_path.stat().st_size / 1024, 1) if kb_path.is_file() else 0,
        "updatedAt": datetime.fromtimestamp(kb_path.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S") if kb_path.is_file() else "",
    }

    def _log_mtime(p: Path) -> str:
        try:
            return datetime.fromtimestamp(p.stat().st_mtime).strftime("%H:%M:%S") if p.is_file() else ""
        except Exception:
            return ""

    iz_lines = _tail_lines(LOG_PATH, 120)
    out_lines = _tail_lines(OUT_LOG_PATH, 80)
    err_lines = _tail_lines(ERR_LOG_PATH, 80)
    tg_lines = _tail_lines(TELEGRAM_LOG_PATH, 80)

    return {
        "title": TITLE,
        "taskPrefix": TASK_PREFIX,
        "workspaceName": ROOT_DIR.name,
        "courses": COURSES,
        "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "desktop": desk_name,
        "interactiveDesktop": ok_desk,
        "lock": _get_lock_status(),
        "liveRun": _get_live_run_status(),
        "agyProcesses": _get_agy_processes(),
        "quota": _get_quota_status(),
        "liveUsage": _get_live_usage_snapshot(force=False),
        "tasks": tasks_info["items"],
        "tasksError": tasks_info["error"],
        "queue": queue_items,
        "fileStatuses": file_statuses,
        "queueOverrides": queue_overrides,
        "pendingFiles": pending_files,
        "projectPhases": _get_project_phases_overview(),
        "stagingPendingCount": len(ready_staging),
        "stagingRequireApproval": bool(staging_info.get("requireApproval", False)),
        "quarantineCount": len(active_quarantine),
        "reviewPendingCount": len(reviews_info.get("items", [])),
        "verifications": verifications,
        "deadlines": deadlines_list,
        "urgentDeadlinesCount": len(urgent_deadlines),
        "knowledgeDb": kb_info,
        "telegramStatus": phase6_api.get_telegram_status(CONFIG_PATH, SCRIPTS_DIR),
        "sessions": recent_sessions,
        "logs": {
            "izleyici": iz_lines,
            "canliCikti": out_lines,
            "canliHata": err_lines,
            "telegramBot": tg_lines,
            "panel": panel_lines,
        },
        "logMeta": {
            "izleyici": {"count": len(iz_lines), "updatedAt": _log_mtime(LOG_PATH)},
            "canliCikti": {"count": len(out_lines), "updatedAt": _log_mtime(OUT_LOG_PATH)},
            "canliHata": {"count": len(err_lines), "updatedAt": _log_mtime(ERR_LOG_PATH)},
            "telegramBot": {"count": len(tg_lines), "updatedAt": _log_mtime(TELEGRAM_LOG_PATH)},
            "panel": {"count": len(panel_lines), "updatedAt": datetime.now().strftime("%H:%M:%S") if panel_lines else ""},
        },
        "mapLastUpdated": map_mtime,
    }


def _extract_pb_fields(data: bytes) -> List[tuple]:
    out: List[tuple] = []
    i = 0
    n = len(data)
    while i < n:
        tag = 0
        shift = 0
        while i < n:
            b = data[i]
            i += 1
            tag |= (b & 0x7F) << shift
            if not (b & 0x80):
                break
            shift += 7
        wt = tag & 7
        fn = tag >> 3
        if wt == 0:
            while i < n and (data[i] & 0x80):
                i += 1
            i += 1
        elif wt == 1:
            i += 8
        elif wt == 5:
            i += 4
        elif wt == 2:
            ln = 0
            shift = 0
            while i < n:
                b = data[i]
                i += 1
                ln |= (b & 0x7F) << shift
                if not (b & 0x80):
                    break
                shift += 7
            if ln < 0 or i + ln > n:
                break
            chunk = data[i : i + ln]
            i += ln
            try:
                s = chunk.decode("utf-8")
                if len(s) > 15 and any(ch.isalpha() for ch in s):
                    out.append((fn, s))
            except UnicodeDecodeError:
                out.extend(_extract_pb_fields(chunk))
        else:
            break
    return out


def _is_noise_pb_string(s: str) -> bool:
    if "sessionID" in s or "agent_misalignment" in s:
        return True
    if re.fullmatch(r"[0-9a-fA-F\-]{32,36}", s.strip()):
        return True
    if re.fullmatch(r"[A-Za-z0-9_\-]{18,32}", s.strip()) and " " not in s:
        return True
    return False


CLAUDE_PROJECTS_DIR = Path.home() / ".claude" / "projects"
_CLAUDE_TRANSCRIPT_CACHE: Dict[str, Optional[Path]] = {}
_CLAUDE_WRITE_TOOLS = ("Write", "Edit", "MultiEdit", "NotebookEdit")


def _find_claude_transcript(session_id: str) -> Optional[Path]:
    """Locate a Claude Code session transcript (`~/.claude/projects/*/<id>.jsonl`)."""
    sid = str(session_id or "").strip()
    if not sid or not re.fullmatch(r"[0-9a-fA-F\-]{8,64}", sid):
        return None
    cached = _CLAUDE_TRANSCRIPT_CACHE.get(sid)
    if cached is not None and cached.exists():
        return cached
    hit: Optional[Path] = None
    if CLAUDE_PROJECTS_DIR.is_dir():
        for cand in CLAUDE_PROJECTS_DIR.glob(f"*/{sid}.jsonl"):
            hit = cand
            break
    if hit is not None:
        _CLAUDE_TRANSCRIPT_CACHE[sid] = hit
    return hit


def _read_claude_transcript(path: Path) -> Tuple[List[Dict[str, str]], List[str]]:
    """Return (messages, written_file_paths) from a Claude Code `.jsonl` transcript."""
    messages: List[Dict[str, str]] = []
    written: List[str] = []
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                rtype = rec.get("type")
                if rtype not in ("user", "assistant") or rec.get("isMeta"):
                    continue
                msg = rec.get("message") if isinstance(rec.get("message"), dict) else {}
                content = msg.get("content")
                texts: List[str] = []
                if isinstance(content, str):
                    texts.append(content)
                elif isinstance(content, list):
                    for block in content:
                        if not isinstance(block, dict):
                            continue
                        btype = block.get("type")
                        if btype == "text" and isinstance(block.get("text"), str):
                            texts.append(block["text"])
                        elif btype == "tool_use" and block.get("name") in _CLAUDE_WRITE_TOOLS:
                            inp = block.get("input") if isinstance(block.get("input"), dict) else {}
                            fp = inp.get("file_path") or inp.get("notebook_path")
                            if isinstance(fp, str) and fp.strip():
                                written.append(fp.strip())
                text = "\n\n".join(t.strip() for t in texts if t and t.strip())
                if not text:
                    continue
                role = "user" if rtype == "user" else "assistant"
                if messages and messages[-1]["role"] == role:
                    messages[-1]["text"] += "\n\n" + text
                else:
                    messages.append({"role": role, "text": text})
    except OSError:
        pass
    return messages, written


def _session_source_kind(s: Dict[str, Any]) -> str:
    """Classify a session record: `project` (phase run), `telegram` or `autonomous`."""
    target = str(s.get("Target") or "")
    if re.search(r"(?i)(projesi?\s*[—\-(].*faz\s*\d|\bfaz\s*\d+\b.*proje|proje_kisitlari)", target):
        return "project"
    if str(s.get("Source") or "").startswith("telegram") or target.startswith("Telegram"):
        return "telegram"
    return "autonomous"


def _session_engine(s: Dict[str, Any]) -> str:
    prov = str(s.get("Provider") or "").strip().lower()
    if prov in ("claude", "agy"):
        return prov
    # Only `claude:<model>[:effort]` runs on Claude Code; `claude-opus-...` ids are agy's Claude models.
    return "claude" if str(s.get("Model") or "").strip().lower().startswith("claude:") else "agy"


def get_conversation_detail(conv_id: str) -> Dict[str, Any]:
    if not re.fullmatch(r"[0-9a-fA-F\-]{8,64}", conv_id):
        return {"ok": False, "message": "Geçersiz konuşma ID'si."}

    sessions_raw = _read_json_safe(SESSIONS_PATH, [])
    meta: Dict[str, Any] = {}
    if isinstance(sessions_raw, list):
        for s in reversed(sessions_raw):
            if isinstance(s, dict) and s.get("ConversationId") == conv_id:
                meta = s
                break

    db_path = CLI_CONV_DIR / f"{conv_id}.db"
    messages: List[Dict[str, str]] = []
    if db_path.exists():
        try:
            uri = f"file:{db_path.as_posix()}?mode=ro"
            conn = sqlite3.connect(uri, uri=True, timeout=3)
            try:
                rows = conn.execute(
                    "SELECT idx, step_type, step_payload FROM steps WHERE step_type IN (14, 15) ORDER BY idx"
                ).fetchall()
                for _idx, st, payload in rows:
                    if not isinstance(payload, (bytes, bytearray)):
                        continue
                    fields = _extract_pb_fields(bytes(payload))
                    candidates = [
                        s.strip()
                        for fn, s in fields
                        if fn in (1, 2, 8) and not _is_noise_pb_string(s) and len(s.strip()) > 20
                    ]
                    if not candidates:
                        continue
                    text = max(candidates, key=len)
                    role = "user" if st == 14 else "assistant"
                    if messages and messages[-1]["role"] == role and messages[-1]["text"] == text:
                        continue
                    messages.append({"role": role, "text": text})
            finally:
                conn.close()
        except Exception as exc:
            return {"ok": False, "message": f"Veritabanı okunamadı: {exc}"}

    used_claude = False
    if not messages:
        claude_path = _find_claude_transcript(conv_id)
        if claude_path is not None:
            messages, _written = _read_claude_transcript(claude_path)
            used_claude = bool(messages)

    if not messages:
        return {
            "ok": False,
            "message": "Bu oturum için konuşma metni bulunamadı (oturum başlamadan hata vermiş olabilir).",
        }

    target = meta.get("Target", "Bilinmeyen Hedef")
    ts = meta.get("Timestamp", "")
    model = meta.get("Model", "")
    default_resume = (
        f"claude --resume {conv_id}"
        if (used_claude or (meta and _session_engine(meta) == "claude"))
        else f"agy --conversation {conv_id}"
    )
    resume_cmd = meta.get("ResumeCmd") or default_resume

    md_parts = [
        f"# {TITLE} — Konuşma Geçmişi",
        f"- **Ödev / Doküman:** {target}",
        f"- **Tarih:** {ts}",
        f"- **Model:** {model}",
        f"- **Oturum ID:** `{conv_id}`",
        "",
        "---",
        "",
    ]
    for msg in messages:
        header = "## İstem (Kullanıcı / Otomasyon)" if msg["role"] == "user" else "## Asistan Yanıtı"
        md_parts.append(header)
        md_parts.append("")
        md_parts.append(msg["text"])
        md_parts.append("")

    return {
        "ok": True,
        "id": conv_id,
        "target": target,
        "timestamp": ts,
        "model": model,
        "resumeCmd": resume_cmd,
        "messages": messages,
        "exportMarkdown": "\n".join(md_parts),
    }


class _SHELLEXECUTEINFOW(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_ulong),
        ("fMask", ctypes.c_ulong),
        ("hwnd", ctypes.c_void_p),
        ("lpVerb", ctypes.c_wchar_p),
        ("lpFile", ctypes.c_wchar_p),
        ("lpParameters", ctypes.c_wchar_p),
        ("lpDirectory", ctypes.c_wchar_p),
        ("nShow", ctypes.c_int),
        ("hInstApp", ctypes.c_void_p),
        ("lpIDList", ctypes.c_void_p),
        ("lpClass", ctypes.c_wchar_p),
        ("hkeyClass", ctypes.c_void_p),
        ("dwHotKey", ctypes.c_ulong),
        ("hIconOrMonitor", ctypes.c_void_p),
        ("hProcess", ctypes.c_void_p),
    ]


def _get_thread_desktop_name() -> str:
    """Return the Windows desktop name attached to the current thread."""
    try:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        user32.GetThreadDesktop.argtypes = [wintypes.DWORD]
        user32.GetThreadDesktop.restype = ctypes.c_void_p
        user32.GetUserObjectInformationW.argtypes = [
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
        ]
        user32.GetUserObjectInformationW.restype = wintypes.BOOL
        hdesk = user32.GetThreadDesktop(kernel32.GetCurrentThreadId())
        if not hdesk:
            return "Unknown"
        buf = ctypes.create_unicode_buffer(256)
        needed = wintypes.DWORD(0)
        if user32.GetUserObjectInformationW(hdesk, 2, buf, ctypes.sizeof(buf), ctypes.byref(needed)):
            return buf.value or "Unknown"
    except Exception:
        pass
    return "Unknown"


def _is_interactive_desktop() -> Tuple[bool, str]:
    desk = _get_thread_desktop_name()
    return (desk.lower() == "default", desk)


def _resolve_associated_exe(path: Path) -> Optional[Path]:
    """Resolve the default Windows executable associated with the file type."""
    if path.is_dir():
        return Path(os.environ.get("SystemRoot", r"C:\Windows")) / "explorer.exe"
    if path.suffix.lower() in (".exe", ".bat", ".cmd", ".lnk", ".url"):
        return path
    if not path.suffix:
        return None
    try:
        shlwapi = ctypes.windll.shlwapi
        shlwapi.AssocQueryStringW.argtypes = [
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_wchar_p,
            ctypes.c_wchar_p,
            ctypes.c_wchar_p,
            ctypes.POINTER(ctypes.c_uint32),
        ]
        shlwapi.AssocQueryStringW.restype = ctypes.c_long
        for verb in ("open", None):
            buf = ctypes.create_unicode_buffer(512)
            size = ctypes.c_uint32(512)
            hr = shlwapi.AssocQueryStringW(0, 2, path.suffix, verb, buf, ctypes.byref(size))
            if hr == 0 and buf.value:
                candidate = Path(buf.value.strip().strip('"'))
                if candidate.exists():
                    return candidate
    except Exception:
        pass
    return None


def _find_visible_windows_for_pid_or_title(
    pid: Optional[int], title_hint: str = "", exe_name: str = ""
) -> List[int]:
    """Return visible top-level window HWNDs matching the given PID or title hint."""
    user32 = ctypes.windll.user32
    enum_proc_type = ctypes.WINFUNCTYPE(wintypes.BOOL, ctypes.c_void_p, ctypes.c_void_p)
    user32.EnumWindows.argtypes = [enum_proc_type, ctypes.c_void_p]
    user32.EnumWindows.restype = wintypes.BOOL
    user32.IsWindowVisible.argtypes = [ctypes.c_void_p]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.GetWindowThreadProcessId.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.GetWindowTextW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int

    found_pid: List[int] = []
    found_title: List[int] = []
    hint_lower = (title_hint or "").strip().lower()

    def _cb(hwnd: int, _lparam: int) -> bool:
        if not user32.IsWindowVisible(hwnd):
            return True
        if pid is not None:
            wpid = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(wpid))
            if wpid.value == pid:
                found_pid.append(int(hwnd))
                return True
        if hint_lower:
            buf = ctypes.create_unicode_buffer(512)
            length = user32.GetWindowTextW(hwnd, buf, 512)
            if length > 0 and hint_lower in buf.value.lower():
                found_title.append(int(hwnd))
        return True

    cb = enum_proc_type(_cb)
    user32.EnumWindows(cb, 0)
    return found_pid if found_pid else found_title


def _bring_hwnd_to_front(hwnd: int) -> None:
    """Restore if minimized and bring window to foreground."""
    try:
        user32 = ctypes.windll.user32
        user32.IsIconic.argtypes = [ctypes.c_void_p]
        user32.IsIconic.restype = wintypes.BOOL
        user32.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
        user32.ShowWindow.restype = wintypes.BOOL
        user32.SetForegroundWindow.argtypes = [ctypes.c_void_p]
        user32.SetForegroundWindow.restype = wintypes.BOOL
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        else:
            user32.ShowWindow(hwnd, 5)  # SW_SHOW
        user32.SetForegroundWindow(hwnd)
    except Exception:
        pass


def _resolve_runtime_cfg_path() -> Path:
    if CONFIG_PATH.is_file():
        return CONFIG_PATH
    alt_cfg = ROOT_DIR / ".agent" / "config" / "config.yaml"
    if alt_cfg.is_file():
        return alt_cfg
    return CONFIG_PATH


def _launch_ps_hidden(script: Path, args: Optional[List[str]] = None) -> tuple:
    cfg_path = _resolve_runtime_cfg_path()
    cmd = [
        "powershell",
        "-NoProfile",
        "-WindowStyle",
        "Hidden",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(script),
    ]
    extra = list(args) if args else []
    if "-ConfigPath" not in extra:
        cmd.extend(["-ConfigPath", str(cfg_path)])
    cmd.extend(extra)
    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    cwd = str(SCRIPTS_DIR) if SCRIPTS_DIR.exists() else str(CORE_ROOT)
    out_fh = None
    err_fh = None
    try:
        OUT_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        # Not the live logs: the watcher truncates and writes those itself (see audit_api).
        out_fh = open(SCRIPTS_DIR / "panel-baslatici-cikti.log", "a", encoding="utf-8", errors="replace")
        err_fh = open(SCRIPTS_DIR / "panel-baslatici-hata.log", "a", encoding="utf-8", errors="replace")
        proc = subprocess.Popen(
            cmd,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=out_fh,
            stderr=err_fh,
            creationflags=creation_flags,
        )
    except Exception as exc:
        return False, None, f"PowerShell başlatılamadı: {exc}"
    finally:
        for fh in (out_fh, err_fh):
            if fh is not None:
                try:
                    fh.close()
                except Exception:
                    pass
    time.sleep(0.25)
    rc = proc.poll()
    if rc is not None and rc != 0:
        return False, proc.pid, f"PowerShell süreci erken kapandı (ExitCode={rc}). canli-hata.log kontrol edin."
    return True, proc.pid, "OK"


def _open_visible(path: Path) -> str:
    """Open file with its default Windows application on the interactive user desktop."""
    ok_desk, desk_name = _is_interactive_desktop()
    if not ok_desk:
        raise DesktopContextError(
            f"Panel sunucusu görünür kullanıcı masaüstünde çalışmıyor (oturum: {desk_name}). "
            "Harici uygulamaların ekranda açılması için masaüstü başlatıcısını kullanın."
        )

    assoc_exe = _resolve_associated_exe(path)
    app_label = assoc_exe.name if assoc_exe else (path.suffix or path.name)

    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    shell32.ShellExecuteExW.argtypes = [ctypes.POINTER(_SHELLEXECUTEINFOW)]
    shell32.ShellExecuteExW.restype = wintypes.BOOL
    kernel32.GetProcessId.argtypes = [ctypes.c_void_p]
    kernel32.GetProcessId.restype = wintypes.DWORD
    kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = wintypes.BOOL

    try:
        user32.AllowSetForegroundWindow(-1)  # ASFW_ANY
    except Exception:
        pass

    see_mask_nocloseprocess = 0x00000040
    see_mask_flag_no_ui = 0x00000400

    def _exec_with_verb(verb: Optional[str]) -> Tuple[bool, _SHELLEXECUTEINFOW, int]:
        sei = _SHELLEXECUTEINFOW()
        sei.cbSize = ctypes.sizeof(_SHELLEXECUTEINFOW)
        sei.fMask = see_mask_nocloseprocess | see_mask_flag_no_ui
        sei.hwnd = None
        sei.lpVerb = verb
        sei.lpFile = str(path)
        sei.lpParameters = None
        sei.lpDirectory = str(path.parent if path.is_file() else path)
        sei.nShow = 1  # SW_SHOWNORMAL
        ok = bool(shell32.ShellExecuteExW(ctypes.byref(sei)))
        err = ctypes.get_last_error() if not ok else 0
        return ok, sei, err

    ok, sei, err = _exec_with_verb(None)
    if not ok:
        ok, sei, err = _exec_with_verb("open")

    if not ok:
        hinst_val = int(sei.hInstApp or 0)
        if err == 1155 or hinst_val == 31 or assoc_exe is None:
            raise RuntimeError(
                f"'{path.suffix or path.name}' dosya türü için Windows'ta geçerli bir varsayılan uygulama bulunamadı."
            )
        detail = ctypes.FormatError(err).strip() if err else "Bilinmeyen kabuk hatası"
        raise RuntimeError(f"Windows dosyayı başlatamadı ({app_label}): [WinError {err}] {detail}")

    hproc = sei.hProcess
    if hproc:
        try:
            pid = int(kernel32.GetProcessId(hproc))
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                wins = _find_visible_windows_for_pid_or_title(pid, path.stem, app_label)
                if wins:
                    _bring_hwnd_to_front(wins[0])
                    return f"Dosya açıldı ({app_label}, PID {pid}): {path.name}"
                exit_code = wintypes.DWORD(0)
                if kernel32.GetExitCodeProcess(hproc, ctypes.byref(exit_code)) and exit_code.value != 259:
                    if exit_code.value != 0 and app_label.lower() != "explorer.exe":
                        raise RuntimeError(
                            f"{app_label} hata koduyla kapandı (ExitCode: {exit_code.value}): {path.name}"
                        )
                    existing_wins = _find_visible_windows_for_pid_or_title(None, path.stem, app_label)
                    if existing_wins:
                        _bring_hwnd_to_front(existing_wins[0])
                    return f"Dosya mevcut {app_label} penceresinde açıldı: {path.name}"
                time.sleep(0.15)
            return f"Dosya başlatıldı ({app_label}, PID {pid}): {path.name}"
        finally:
            kernel32.CloseHandle(hproc)

    time.sleep(0.3)
    existing_wins = _find_visible_windows_for_pid_or_title(None, path.stem, app_label)
    if existing_wins:
        _bring_hwnd_to_front(existing_wins[0])
    return f"Dosya açıldı ({app_label}): {path.name}"


def _reveal_in_explorer(path: Path) -> str:
    """Reveal and select the file inside Windows Explorer."""
    ok_desk, desk_name = _is_interactive_desktop()
    if not ok_desk:
        raise DesktopContextError(
            f"Panel sunucusu görünür kullanıcı masaüstünde çalışmıyor (oturum: {desk_name}). "
            "Klasör penceresini ekranda açmak için masaüstü başlatıcısını kullanın."
        )

    user32 = ctypes.windll.user32
    ole32 = ctypes.windll.ole32
    shell32 = ctypes.windll.shell32
    shell32.ILCreateFromPathW.argtypes = [ctypes.c_wchar_p]
    shell32.ILCreateFromPathW.restype = ctypes.c_void_p
    shell32.SHOpenFolderAndSelectItems.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint,
        ctypes.c_void_p,
        ctypes.c_ulong,
    ]
    shell32.SHOpenFolderAndSelectItems.restype = ctypes.c_long
    shell32.ILFree.argtypes = [ctypes.c_void_p]
    shell32.ILFree.restype = None

    try:
        user32.AllowSetForegroundWindow(-1)
    except Exception:
        pass

    ole32.CoInitialize(None)
    pidl = shell32.ILCreateFromPathW(str(path))
    if not pidl:
        raise RuntimeError(f"Explorer öğe yolu çözümlenemedi: {path.name}")
    try:
        hr = shell32.SHOpenFolderAndSelectItems(pidl, 0, None, 0)
        if hr != 0:
            raise RuntimeError(f"Klasörde gösterme başarısız (HRESULT: 0x{hr & 0xFFFFFFFF:08X}): {path.name}")
    finally:
        shell32.ILFree(pidl)
    return f"Klasörde gösterildi: {path.name}"


def clear_stale_lock() -> Tuple[int, Dict[str, Any]]:
    lock = _get_lock_status()
    if not lock["active"]:
        return 200, {"ok": True, "message": "Aktif kilit dosyası yok.", "lock": lock}
    if lock.get("alive"):
        return 409, {
            "ok": False,
            "message": f"PID {lock.get('pid')} hâlâ çalışıyor; canlı süreç kilidi silinmedi.",
            "lock": lock,
        }
    LOCK_PATH.unlink(missing_ok=True)
    return 200, {"ok": True, "message": "Bayat kilit dosyası temizlendi.", "lock": _get_lock_status()}


def set_pause_lock(paused: Optional[bool] = None) -> Tuple[int, Dict[str, Any]]:
    target = (not PAUSE_LOCK_PATH.exists()) if paused is None else bool(paused)
    if target:
        PAUSE_LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
        PAUSE_LOCK_PATH.write_text(
            f"PausedAt={datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n",
            encoding="utf-8",
        )
        msg = "Motor güvenli duraklatma moduna alındı (.pause.lock oluşturuldu)."
    else:
        PAUSE_LOCK_PATH.unlink(missing_ok=True)
        msg = "Motor duraklatması kaldırıldı (devam edilebilir)."
    return 200, {"ok": True, "paused": PAUSE_LOCK_PATH.exists(), "lock": _get_lock_status(), "message": msg}


def probe_or_lock_quota(body: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
    if "manualLock" in body:
        manual_lock = bool(body.get("manualLock"))
        if manual_lock:
            now = datetime.now()
            retry_after = now + timedelta(hours=24)
            existing = _read_json_safe(QUOTA_PATH, {})
            if not isinstance(existing, dict):
                existing = {}
            reason = str(body.get("reason") or "Manuel yedek model kilidi aktif")
            existing.update(
                {
                    "paused_at": now.isoformat(timespec="seconds"),
                    "retry_after": retry_after.isoformat(timespec="seconds"),
                    "PausedAt": now.isoformat(timespec="seconds"),
                    "PauseUntil": retry_after.isoformat(timespec="seconds"),
                    "backoff_step": int(existing.get("backoff_step") or 0),
                    "error_code": existing.get("error_code") or "MANUAL_LOCK",
                    "manual_lock": True,
                    "reason": reason,
                    "Reason": reason,
                }
            )
            _write_json_safe(QUOTA_PATH, existing)
            return 200, {
                "ok": True,
                "quota": _get_quota_status(),
                "message": "Manuel yedek model kilidi aktif edildi (24 saat).",
            }
        QUOTA_PATH.unlink(missing_ok=True)
        return 200, {
            "ok": True,
            "quota": _get_quota_status(),
            "message": "Manuel yedek kilidi kaldırıldı.",
        }

    if not WATCHER_PS1.exists():
        return 404, {
            "ok": False,
            "quota": _get_quota_status(),
            "message": f"watcher.ps1 bulunamadı: {WATCHER_PS1}",
        }

    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    cmd = [
        "powershell",
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(WATCHER_PS1),
        "-ConfigPath",
        str(CONFIG_PATH),
        "-Mode",
        "QuotaProbe",
    ]
    try:
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=25,
            cwd=str(SCRIPTS_DIR) if SCRIPTS_DIR.exists() else str(CORE_ROOT),
            creationflags=creation_flags,
        )
    except subprocess.TimeoutExpired:
        return 504, {
            "ok": False,
            "quota": _get_quota_status(),
            "message": "Kota testi zaman aşımına uğradı (25 sn).",
        }
    except Exception as exc:
        return 500, {
            "ok": False,
            "quota": _get_quota_status(),
            "message": f"Kota testi çalıştırılamadı: {exc}",
        }

    quota_now = _get_quota_status()
    if res.returncode == 0:
        out_txt = (res.stdout or "").strip()
        msg = out_txt.splitlines()[-1] if out_txt else "Kota testi tamamlandı."
        return 200, {"ok": True, "quota": quota_now, "message": msg, "output": out_txt}
    err_detail = (res.stderr or res.stdout or "").strip()[:300]
    return 500, {
        "ok": False,
        "quota": quota_now,
        "message": f"Kota testi başarısız (ExitCode: {res.returncode}): {err_detail or 'Bilinmeyen hata'}",
    }


def _strip_override_item(entries: List[Any], course: str, file_name: str) -> List[Any]:
    target_k = _override_key(course, file_name).lower()
    return [e for e in entries if _override_entry_key(e).lower() != target_k]


def _find_candidate_file(course: str, file_name: str) -> Optional[Path]:
    if not course or not file_name:
        return None
    c_root = ROOT_DIR / course
    direct = c_root / file_name
    if direct.is_file():
        return direct
    ham_dir = c_root / "00_Ham_Materyaller"
    if ham_dir.is_dir():
        for p in ham_dir.rglob(file_name):
            if p.is_file() and "Islenenler" not in p.parts:
                return p
    return None


def reorder_queue(body: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
    action = str(body.get("action", "")).strip().lower()
    course = str(body.get("course", "")).strip()
    file_name = str(body.get("fileName", "")).strip()

    if action == "rescan":
        lock = _get_lock_status()
        if lock["active"] and lock.get("alive"):
            return 409, {
                "ok": False,
                "message": f"İzleyici zaten çalışıyor (PID: {lock.get('pid')}).",
            }
        if lock["active"] and not lock.get("alive"):
            LOCK_PATH.unlink(missing_ok=True)
        _launch_ps_hidden(WATCHER_PS1, ["-ConfigPath", str(CONFIG_PATH), "-Mode", "Organize"])
        return 200, {"ok": True, "message": "Kuyruk ve dosya taraması (Organize) arka planda başlatıldı."}

    if action not in ("promote", "defer", "remove", "restore"):
        return 400, {"ok": False, "message": f"Geçersiz kuyruk işlemi: {action}"}

    if not course or not file_name:
        return 400, {"ok": False, "message": "course ve fileName alanları zorunludur."}

    key = _override_key(course, file_name)
    key_lower = key.lower()

    with _QUEUE_LOCK:
        overrides = _load_queue_overrides()
        for bucket in ("pinned", "deferred", "removed"):
            overrides[bucket] = _strip_override_item(overrides[bucket], course, file_name)

        if body.get("urgentTelegram") is True:
            overrides["urgent_telegram"] = _strip_override_item(overrides["urgent_telegram"], course, file_name)
            overrides["urgent_telegram"].append(key)

        queue_raw = _read_json_safe(QUEUE_PATH, [])
        if not isinstance(queue_raw, list):
            queue_raw = [queue_raw] if isinstance(queue_raw, dict) else []
        queue_list = [dict(x) for x in queue_raw if isinstance(x, dict)]

        matched: List[Dict[str, Any]] = []
        remaining: List[Dict[str, Any]] = []
        for item in queue_list:
            ic = str(item.get("Course") or item.get("course") or "").strip()
            ifn = str(item.get("FileName") or item.get("fileName") or "").strip()
            if _override_key(ic, ifn).lower() == key_lower:
                matched.append(item)
            else:
                remaining.append(item)

        if action == "promote":
            overrides["pinned"].append(key)
            for m in matched:
                m["Pinned"] = True
                m["Deferred"] = False
                m["Lane"] = _infer_queue_lane(m)
            new_queue = matched + remaining
            msg = f"Öne alındı: {course} / {file_name}"
        elif action == "defer":
            overrides["deferred"].append(key)
            for m in matched:
                m["Deferred"] = True
                m["Pinned"] = False
                m["Lane"] = _infer_queue_lane(m)
            new_queue = remaining + matched
            msg = f"Ertelendi: {course} / {file_name}"
        elif action == "remove":
            overrides["removed"].append(key)
            new_queue = remaining
            msg = f"Kuyruktan çıkarıldı: {course} / {file_name}"
        else:  # restore
            overrides["urgent_telegram"] = _strip_override_item(overrides["urgent_telegram"], course, file_name)
            if not matched:
                cand = _find_candidate_file(course, file_name)
                if cand is not None:
                    matched = [
                        {
                            "Tier": "3_Eski_Konu",
                            "Course": course,
                            "IsNew": False,
                            "Category": "Konu",
                            "Lane": "FastLane",
                            "FileName": file_name,
                            "LastWrite": datetime.fromtimestamp(cand.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
                            "Pinned": False,
                            "Deferred": False,
                        }
                    ]
            for m in matched:
                m["Pinned"] = False
                m["Deferred"] = False
                m["Lane"] = _infer_queue_lane(m)
            pinned_items = [x for x in remaining if bool(x.get("Pinned") or x.get("pinned"))]
            normal_items = [
                x
                for x in remaining
                if not bool(x.get("Pinned") or x.get("pinned")) and not bool(x.get("Deferred") or x.get("deferred"))
            ]
            deferred_items = [x for x in remaining if bool(x.get("Deferred") or x.get("deferred"))]
            new_queue = pinned_items + normal_items + matched + deferred_items
            msg = f"Kuyruğa geri alındı: {course} / {file_name}"

        _write_json_safe(QUEUE_OVERRIDES_PATH, overrides)
        _write_json_safe(QUEUE_PATH, new_queue)

        return 200, {
            "ok": True,
            "message": msg,
            "queue": _get_queue_items(),
            "overrides": overrides,
        }


def handle_action(action: str) -> Dict[str, Any]:
    if action == "run_project_loop":
        try:
            _ps = _import_project_scheduler()
            cfg_p = _resolve_runtime_cfg_path()
            # Same lock as the hourly task: a manual start never races the scheduled one.
            lock = _ps._acquire_loop_lock(ROOT_DIR, cfg_p)
            if lock is None:
                return {"ok": True, "message": "⏳ Zamanlayıcı şu anda çalışıyor; birkaç saniye sonra tekrar deneyin."}
            try:
                res = _ps.run_project_loop(workspace_root=ROOT_DIR, config_path=cfg_p, dry_run=False)
            finally:
                try:
                    lock.unlink()
                except OSError:
                    pass
            act = str(res.get("action") or "")
            if act == "dispatched":
                return {
                    "ok": True,
                    "message": f"🚀 Başlatıldı: {res.get('course')} Faz {res.get('faz_no')} ({res.get('model')})",
                }
            reasons = [
                f"{d.get('course')}: {d.get('reason')}"
                for d in (res.get("decisions") or [])
                if isinstance(d, dict) and d.get("reason") and d.get("reason") != "tum_fazlar_tamamlandi"
            ]
            if act == "idle" and reasons:
                return {"ok": True, "message": "Başlatılmadı — " + " · ".join(reasons)}
            if act == "skipped_busy":
                return {"ok": True, "message": f"⏳ Zaten çalışan Claude proje süreci var (PID={res.get('active_pids')})."}
            if act in ("skipped_5h_floor", "skipped_weekly_floor", "skipped_rate_limit"):
                return {"ok": True, "message": f"⏸️ Claude kotası/bekleme nedeniyle atlandı ({act})."}
            return {"ok": True, "message": f"Proje kontrolü tamamlandı: başlatılacak uygun faz yok ({act})."}
        except Exception as exc:
            return {"ok": False, "message": f"Proje zamanlayıcı hatası: {exc}"}

    if action in ("run_newfile", "run_organize", "run_audit", "run_night_pipeline", "run_terminology"):
        lock = _get_lock_status()
        if lock["active"] and lock.get("alive"):
            return {"ok": False, "message": f"İzleyici zaten çalışıyor (PID: {lock.get('pid')})."}
        if lock["active"] and not lock.get("alive"):
            LOCK_PATH.unlink(missing_ok=True)
        mode_map = {
            "run_newfile": "NewFileWatch",
            "run_organize": "Organize",
            "run_audit": "DailyAudit",
            "run_night_pipeline": "NightPipeline",
            "run_terminology": "TerminologyAudit",
        }
        mode = mode_map[action]
        now_dt = datetime.now().astimezone()
        now_iso = now_dt.isoformat()
        hms = now_dt.strftime("%H:%M:%S")
        init_state = {
            "state": "starting",
            "pid": None,
            "mode": mode,
            "course": "",
            "startedAt": now_iso,
            "updatedAt": now_iso,
            "finishedAt": None,
            "durationSec": 0,
            "step": 0,
            "totalSteps": 5 if mode == "DailyAudit" else (6 if mode == "NightPipeline" else (3 if mode in ("Organize", "TerminologyAudit") else 4)),
            "percent": 5,
            "stageTitle": "Süreç Başlatılıyor",
            "stageDetail": f"{mode} için PowerShell orkestratörü ayağa kaldırılıyor...",
            "activeModel": "",
            "activeTarget": "",
            "agyPid": 0,
            "agyElapsedSec": 0,
            "summary": "",
            "recentEvents": [f"[{hms}] Panelden {mode} tetiklendi"],
        }
        _write_json_safe(LIVE_STATE_PATH, init_state)
        cfg_path = _resolve_runtime_cfg_path()
        ok, pid, err_msg = _launch_ps_hidden(WATCHER_PS1, ["-ConfigPath", str(cfg_path), "-Mode", mode])
        if not ok:
            fail_state = dict(init_state)
            fail_state["state"] = "failed"
            fail_state["pid"] = pid
            fail_state["finishedAt"] = datetime.now().astimezone().isoformat()
            fail_state["stageTitle"] = "Başlatılamadı"
            fail_state["stageDetail"] = err_msg
            fail_state["summary"] = err_msg
            _write_json_safe(LIVE_STATE_PATH, fail_state)
            return {"ok": False, "pid": pid, "mode": mode, "message": err_msg}
        cur_state = _read_json_safe(LIVE_STATE_PATH, init_state)
        if isinstance(cur_state, dict) and cur_state.get("state") in ("starting", "running") and not cur_state.get("pid"):
            cur_state["pid"] = pid
            _write_json_safe(LIVE_STATE_PATH, cur_state)
        return {
            "ok": True,
            "pid": pid,
            "mode": mode,
            "message": f"{mode} başlatıldı (PID: {pid}). Canlı ilerleme kartından aşamaları izleyebilirsiniz.",
        }

    if action == "stop_active_run":
        lock = _get_lock_status()
        live = _get_live_run_status()
        cand_pids: List[int] = []
        for p_val in (lock.get("pid"), live.get("pid"), live.get("agyPid")):
            try:
                p_int = int(p_val) if p_val else 0
                if p_int > 0 and p_int not in cand_pids and _is_pid_alive(p_int):
                    cand_pids.append(p_int)
            except Exception:
                pass
        killed_pids: List[int] = []
        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        for p_int in cand_pids:
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(p_int), "/T", "/F"],
                    capture_output=True,
                    creationflags=creation_flags,
                    timeout=8,
                )
                killed_pids.append(p_int)
            except Exception:
                pass
        LOCK_PATH.unlink(missing_ok=True)
        now_dt = datetime.now().astimezone()
        now_iso = now_dt.isoformat()
        hms = now_dt.strftime("%H:%M:%S")
        stopped_state = dict(live) if isinstance(live, dict) else {}
        events = list(stopped_state.get("recentEvents") or [])
        events.append(f"[{hms}] İşlem panelden durduruldu (PID: {killed_pids or 'yok'})")
        stopped_state.update({
            "state": "stopped",
            "updatedAt": now_iso,
            "finishedAt": now_iso,
            "stageTitle": "Kullanıcı Tarafından Durduruldu",
            "stageDetail": "",
            "activeModel": "",
            "agyPid": 0,
            "summary": f"İşlem panelden durduruldu (PID: {killed_pids or 'temizlendi'}).",
            "recentEvents": events[-8:],
        })
        _write_json_safe(LIVE_STATE_PATH, stopped_state)
        try:
            LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
            with open(LOG_PATH, "a", encoding="utf-8", errors="replace") as lf:
                ts_log = now_dt.strftime("%Y-%m-%d %H:%M:%S")
                lf.write(f"[{ts_log}] [PANEL ] [PANEL_DURDURMA] Aktif islem kullanici tarafindan durduruldu (PID: {killed_pids})\n")
        except Exception:
            pass
        return {"ok": True, "killed": killed_pids, "message": f"Aktif işlem durduruldu (PID: {killed_pids or 'kilit temizlendi'})."}

    if action == "toggle_pause":
        _code, res = set_pause_lock(None)
        return res

    if action == "manual_quota_lock":
        cur_locked = bool(_get_quota_status().get("manualLock"))
        _code, res = probe_or_lock_quota({"manualLock": not cur_locked})
        return res

    if action == "reset_quota":
        waits = [p for p in (QUOTA_PATH, QUOTA_PATH.with_name(".claude-quota-pause.json")) if p.exists()]
        for path in waits:
            path.unlink()
        if waits:
            return {"ok": True, "message": "Kota bekleme kilidi temizlendi."}
        return {"ok": True, "message": "Aktif kota beklemesi zaten yok."}

    if action == "clear_lock":
        _code, res = clear_stale_lock()
        return res

    if action == "refresh_map":
        cfg_path = _resolve_runtime_cfg_path()
        ok, pid, err_msg = _launch_ps_hidden(MAP_PS1, ["-ConfigPath", str(cfg_path)])
        if not ok:
            return {"ok": False, "message": err_msg}
        return {"ok": True, "message": f"Dosya haritası yenileme arka planda başlatıldı (PID: {pid})."}

    if action == "open_map":
        if MAP_HTML_PATH.exists():
            try:
                msg = _open_visible(MAP_HTML_PATH)
                return {"ok": True, "message": msg}
            except Exception as exc:
                return {"ok": False, "message": str(exc)}
        return {"ok": False, "message": "DOSYA_HARITASI.html bulunamadı."}

    if action == "open_log":
        if LOG_PATH.exists():
            try:
                msg = _open_visible(LOG_PATH)
                return {"ok": True, "message": msg}
            except Exception as exc:
                return {"ok": False, "message": str(exc)}
        return {"ok": False, "message": "izleyici.log bulunamadı."}

    if action == "refresh_tasks":
        build_status_payload(force_tasks=True)
        return {"ok": True, "message": "Görev Zamanlayıcı durumu yenilendi."}

    return {"ok": False, "message": f"Bilinmeyen işlem: {action}"}


def _is_inside_root(p: Path) -> bool:
    try:
        return os.path.commonpath([str(ROOT_DIR.resolve()), str(p.resolve())]).lower() == str(ROOT_DIR.resolve()).lower()
    except Exception:
        return False


def get_session_files(conv_id: str) -> Dict[str, Any]:
    if not re.fullmatch(r"[0-9a-fA-F\-]{8,64}", conv_id):
        return {"ok": False, "message": "Geçersiz konuşma ID'si.", "files": []}

    sessions_raw = _read_json_safe(SESSIONS_PATH, [])
    meta: Dict[str, Any] = {}
    if isinstance(sessions_raw, list):
        for s in reversed(sessions_raw):
            if isinstance(s, dict) and s.get("ConversationId") == conv_id:
                meta = s
                break

    target = str(meta.get("Target", "")).strip()
    found: Dict[str, Path] = {}

    staging_jobs_seen: set = set()

    def _add_file(p: Path) -> None:
        try:
            rp = p.resolve()
            if not _is_inside_root(rp):
                return
            rel = str(rp.relative_to(ROOT_DIR))
            # If the agent wrote to .agent/staging/<job_id>/..., resolve committed outputs via manifest.json
            m_stg = re.match(r"^\.agent[/\\]staging[/\\]([^/\\]+)[/\\]", rel, re.I)
            if m_stg:
                job_id = m_stg.group(1)
                if job_id not in staging_jobs_seen:
                    staging_jobs_seen.add(job_id)
                    manifest_p = ROOT_DIR / ".agent" / "staging" / job_id / "manifest.json"
                    manifest = _read_json_safe(manifest_p, None)
                    if isinstance(manifest, dict):
                        for out in (manifest.get("outputs") or []):
                            if isinstance(out, dict) and out.get("final_path"):
                                fp = Path(str(out["final_path"]))
                                _add_file(fp)
                                # Watcher moves .tex into TeX/ and compiles PDF/
                                if fp.suffix.lower() == ".tex":
                                    _add_file(fp.parent / "TeX" / fp.name)
                                    pdf_root = fp.parent / "PDF"
                                    if pdf_root.is_dir():
                                        for pdf_hit in pdf_root.rglob(f"{fp.stem}.pdf"):
                                            _add_file(pdf_hit)
                return
            if not rp.exists() or not rp.is_file():
                return
            if rel.startswith(".agent") or "00_Ham_Materyaller" in rel:
                return
            found[str(rp).lower()] = rp
        except Exception:
            pass

    root_str_slash = str(ROOT_DIR).replace("\\", "/")
    root_re = re.escape(root_str_slash).replace("/", r"[/\\]")
    root_name = ROOT_DIR.name

    # 1) Collect file paths from assistant responses
    conv = get_conversation_detail(conv_id)
    if conv.get("ok"):
        for msg in conv.get("messages", []):
            if msg.get("role") != "assistant":
                continue
            txt = msg.get("text", "")
            for m in re.finditer(rf"\]\((?:file:///)?({root_re}[/\\][^)#\r\n]+)", txt, re.I):
                _add_file(Path(unquote(m.group(1)).rstrip(".,;:")))
            for m in re.finditer(rf"(?:file:///)?({root_re}[/\\][^\s\)\]>\"'`]+)", txt, re.I):
                _add_file(Path(unquote(m.group(1)).rstrip(".,;:")))

    # 1b) Collect write/edit tool targets from SQLite step_type=132
    db_path = CLI_CONV_DIR / f"{conv_id}.db"
    if db_path.exists():
        try:
            conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True, timeout=2)
            try:
                for (payload,) in conn.execute("SELECT step_payload FROM steps WHERE step_type = 132").fetchall():
                    if not isinstance(payload, (bytes, bytearray)):
                        continue
                    if not any(tok in payload for tok in (b"write_file", b"edit_file", b"replace_file_content", b"write_to_file")):
                        continue
                    fields = _extract_pb_fields(bytes(payload))
                    for _fn, s in fields:
                        if root_name not in s:
                            continue
                        if s.strip().startswith("{"):
                            try:
                                obj = json.loads(s)
                                for k in ("Path", "TargetFile", "path", "file"):
                                    if isinstance(obj.get(k), str):
                                        _add_file(Path(obj[k]))
                            except Exception:
                                pass
            finally:
                conn.close()
        except Exception:
            pass

    # 1c) Claude Code sessions: Write/Edit tool targets from the `.jsonl` transcript
    claude_path = _find_claude_transcript(conv_id)
    if claude_path is not None:
        _msgs, written = _read_claude_transcript(claude_path)
        for fp in written:
            _add_file(Path(fp))

    # 2) Custom project patterns configured in workspace.json
    for pat in CUSTOM_PROJECT_PATTERNS:
        regex_str = str(pat.get("target_regex", "")).strip()
        course_name = str(pat.get("course", "")).strip()
        subdirs = [str(x) for x in pat.get("subdirs", [])]
        if not regex_str or not course_name:
            continue
        m_pat = re.search(regex_str, target, re.I)
        if not m_pat:
            continue
        code_raw = m_pat.group(1) if m_pat.lastindex else ""
        base_proj = ROOT_DIR / course_name / "02_Odev_Cozumleri"
        if not base_proj.exists():
            continue
        if code_raw:
            cand_exact = base_proj / code_raw.upper()
            if cand_exact.is_dir():
                for sub in subdirs:
                    d = cand_exact / sub
                    if d.is_dir():
                        for f in d.iterdir():
                            _add_file(f)
            else:
                key = re.sub(r"[^a-z0-9]", "", code_raw.lower())
                for sub_dir in base_proj.iterdir():
                    if sub_dir.is_dir() and key and key in re.sub(r"[^a-z0-9]", "", sub_dir.name.lower()):
                        for sub in subdirs:
                            d = sub_dir / sub
                            if d.is_dir():
                                for f in d.iterdir():
                                    _add_file(f)

    # 2b) Generic course/item scan across topic notes, homework, LaTeX TeX & compiled PDFs
    for course in COURSES:
        m_gen = re.search(rf"{re.escape(course)}\s*/\s*([^\s(|]+)", target, re.I)
        if m_gen:
            item_stem = Path(m_gen.group(1)).stem
            cand_dir = ROOT_DIR / course / "02_Odev_Cozumleri" / item_stem
            if cand_dir.is_dir():
                for f in cand_dir.iterdir():
                    _add_file(f)
            for sub_rel in (
                "01_Konu_Anlatimlari",
                "02_Odev_Cozumleri",
                "03_LaTeX_Kaynaklari",
                "03_LaTeX_Kaynaklari/TeX",
            ):
                sdir = ROOT_DIR / course / sub_rel
                if sdir.is_dir():
                    for f in sdir.glob(f"{item_stem}.*"):
                        if f.suffix.lower() in (".md", ".tex", ".pdf", ".xlsx", ".xlsm", ".m"):
                            _add_file(f)
            pdf_dir = ROOT_DIR / course / "03_LaTeX_Kaynaklari" / "PDF"
            if pdf_dir.is_dir():
                for f in pdf_dir.rglob(f"{item_stem}.pdf"):
                    _add_file(f)

    deliv_tokens = [d.lower() for d in DELIVERABLE_SUBDIRS] + ["teslim", "deliverable"]

    def _is_deliverable(rel_lower: str) -> bool:
        return any(tok in rel_lower for tok in deliv_tokens)

    def _sort_key(p: Path) -> tuple:
        rel = str(p.relative_to(ROOT_DIR)).lower()
        prio = 2
        if _is_deliverable(rel):
            prio = 0
        elif p.suffix.lower() in (".pdf", ".xlsm", ".xlsx"):
            prio = 1
        elif p.suffix.lower() == ".md":
            prio = 2
        else:
            prio = 3
        return (prio, rel)

    items = []
    for p in sorted(found.values(), key=_sort_key):
        st = p.stat()
        rel_path = str(p.relative_to(ROOT_DIR))
        items.append(
            {
                "name": p.name,
                "path": str(p),
                "relPath": rel_path,
                "ext": p.suffix.lower(),
                "sizeKB": round(st.st_size / 1024.0, 1),
                "isDeliverable": _is_deliverable(rel_path.lower()),
            }
        )

    return {"ok": True, "id": conv_id, "target": target, "files": items}


class PanelHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_json(self, code: int, payload: Any) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, path: Path) -> None:
        if not path.exists():
            self.send_error(404, "HTML file not found")
            return
        body = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> Optional[Dict[str, Any]]:
        length = int(self.headers.get("Content-Length", "0") or 0)
        raw = self.rfile.read(length) if length > 0 else b"{}"
        if not raw.strip():
            return {}
        try:
            parsed = json.loads(raw.decode("utf-8"))
            return parsed if isinstance(parsed, dict) else None
        except Exception:
            return None

    def do_GET(self) -> None:
        parsed_url = urlparse(self.path)
        req_path = parsed_url.path
        if req_path in ("/", "/index.html"):
            self._send_html(HTML_PATH)
        elif req_path == "/styles.css":
            if not CSS_PATH.exists():
                self.send_error(404, "styles.css not found")
                return
            body = CSS_PATH.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/css; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif req_path == "/app.js":
            if not JS_PATH.exists():
                self.send_error(404, "app.js not found")
                return
            body = JS_PATH.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "application/javascript; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif req_path == "/harita":
            self._send_html(MAP_HTML_PATH)
        elif req_path == "/api/terminology/status":
            code, res = audit_api.get_terminology_status(ROOT_DIR, SCRIPTS_DIR)
            self._send_json(code, res)
        elif req_path == "/api/audit/files":
            qs = parse_qs(parsed_url.query)
            c_str = (qs.get("course") or [""])[0].strip()
            s_str = (qs.get("status") or [""])[0].strip()
            self._send_json(
                200,
                audit_api.list_audit_files(
                    ROOT_DIR, SCRIPTS_DIR, COURSES, course_filter=c_str, status_filter=s_str
                ),
            )
        elif req_path == "/api/exam-packs":
            qs = parse_qs(parsed_url.query)
            c_str = (qs.get("course") or [""])[0].strip()
            self._send_json(200, audit_api.list_exam_packs(ROOT_DIR, COURSES, course_filter=c_str))
        elif req_path == "/api/status":
            force = "force=1" in parsed_url.query
            self._send_json(200, build_status_payload(force_tasks=force))
        elif req_path == "/api/queue":
            self._send_json(200, _build_queue_payload())
        elif req_path == "/api/projects":
            try:
                self._send_json(200, build_projects_payload())
            except Exception as exc:
                self._send_json(200, {"ok": False, "message": f"Proje durumu okunamadi: {exc}"})
        elif req_path == "/api/staging":
            self._send_json(200, phase3_api.list_staging(ROOT_DIR, SCRIPTS_DIR))
        elif req_path == "/api/git/log":
            qs = parse_qs(parsed_url.query)
            chash = (qs.get("commit") or [""])[0].strip() or None
            limit_raw = (qs.get("limit") or ["20"])[0].strip()
            limit = int(limit_raw) if limit_raw.isdigit() else 20
            code, res = phase3_api.get_git_log(ROOT_DIR, limit=limit, commit_hash=chash)
            self._send_json(code, res)
        elif req_path == "/api/quarantine":
            self._send_json(200, phase3_api.list_quarantine(ROOT_DIR, SCRIPTS_DIR))
        elif req_path == "/api/review":
            self._send_json(200, phase4_api.list_reviews(ROOT_DIR, SCRIPTS_DIR))
        elif req_path == "/api/search":
            qs = parse_qs(parsed_url.query)
            q_str = (qs.get("q") or [""])[0].strip()
            c_str = (qs.get("course") or [""])[0].strip()
            top_raw = (qs.get("top") or ["8"])[0].strip()
            top_n = int(top_raw) if top_raw.isdigit() else 8
            code, res = phase4_api.search_knowledge(ROOT_DIR, q_str, course=c_str, top=top_n)
            self._send_json(code, res)
        elif req_path == "/api/deadlines":
            code, res = phase4_api.get_or_update_deadlines(ROOT_DIR, SCRIPTS_DIR, None)
            self._send_json(code, res)
        elif req_path == "/api/metrics":
            payload = phase5_api.get_metrics(SCRIPTS_DIR, SESSIONS_PATH, QUOTA_PATH)
            payload["notifications"] = payload.get("notifications", [])
            payload["notificationSettings"] = phase5_api.get_notification_settings(CONFIG_PATH)
            self._send_json(200, payload)
        elif req_path == "/api/models/config":
            cfg_p = _resolve_runtime_cfg_path()
            self._send_json(200, phase5_api.get_model_settings(cfg_p))
        elif req_path == "/api/usage/live":
            qs = parse_qs(parsed_url.query)
            force_ref = (qs.get("refresh") or ["0"])[0].strip() in ("1", "true", "yes")
            self._send_json(200, _get_live_usage_snapshot(force=force_ref))
        elif req_path == "/api/conversation":
            qs = parse_qs(parsed_url.query)
            cid = (qs.get("id") or [""])[0].strip()
            res = get_conversation_detail(cid)
            self._send_json(200 if res.get("ok") else 404, res)
        elif req_path == "/api/session-files":
            qs = parse_qs(parsed_url.query)
            cid = (qs.get("id") or [""])[0].strip()
            res = get_session_files(cid)
            if res.get("ok"):
                _SESSION_FILES_CACHE[cid] = len(res.get("files", []))
            self._send_json(200 if res.get("ok") else 404, res)
        elif req_path == "/api/read-file":
            qs = parse_qs(parsed_url.query)
            raw_path = (qs.get("path") or [""])[0].strip()
            p = Path(raw_path)
            if not raw_path or not p.exists() or not p.is_file() or not _is_inside_root(p):
                msg = f"Dosya okunamadı: {raw_path}"
                panel_log("HATA", msg)
                self._send_json(404, {"ok": False, "message": msg})
                return
            content = _read_text_safe(p)
            self._send_json(
                200,
                {
                    "ok": True,
                    "name": p.name,
                    "path": str(p),
                    "relPath": str(p.relative_to(ROOT_DIR)),
                    "ext": p.suffix.lower(),
                    "content": content,
                },
            )
        elif req_path == "/api/raw-file":
            qs = parse_qs(parsed_url.query)
            raw_path = (qs.get("path") or [""])[0].strip()
            p = Path(raw_path)
            if not raw_path or not p.exists() or not p.is_file() or not _is_inside_root(p):
                msg = f"Dosya bulunamadı: {raw_path}"
                panel_log("HATA", msg)
                self._send_json(404, {"ok": False, "message": msg})
                return
            try:
                body = p.read_bytes()
                ctype, _ = mimetypes.guess_type(str(p))
                if p.suffix.lower() == ".pdf":
                    ctype = "application/pdf"
                elif not ctype:
                    ctype = "application/octet-stream"
                safe_name = p.name.replace('"', "")
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Disposition", f'inline; filename="{safe_name}"')
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except Exception as exc:
                msg = f"Dosya sunulamadı ({p.name}): {exc}"
                panel_log("HATA", msg)
                self._send_json(500, {"ok": False, "message": msg})
        else:
            self.send_error(404, "Not Found")

    def do_POST(self) -> None:
        req_path = urlparse(self.path).path
        if req_path not in (
            "/api/action",
            "/api/lock/clear",
            "/api/lock/pause",
            "/api/quota/probe",
            "/api/queue/reorder",
            "/api/staging/commit",
            "/api/git/revert",
            "/api/quarantine",
            "/api/review/approve",
            "/api/deadlines",
            "/api/study-aid",
            "/api/dry-run",
            "/api/notify/test",
            "/api/models/config",
            "/api/actions/fix-latex",
            "/api/actions/audit-excel",
            "/api/actions/dispatch-agent",
            "/api/telegram/ingest",
            "/api/audit/select",
            "/api/audit/run-selected",
            "/api/audit/run-terminology",
            "/api/exam-packs/build",
        ):
            self.send_error(404, "Not Found")
            return

        body = self._read_json_body()
        if body is None:
            self._send_json(400, {"ok": False, "message": "Geçersiz JSON"})
            return

        if req_path == "/api/review/approve":
            code, res = phase4_api.approve_or_discard_review(ROOT_DIR, SCRIPTS_DIR, COURSES, body)
            panel_log("OK" if res.get("ok") else "HATA", f"review/approve: {res.get('message', '')}")
            self._send_json(code, res)
            return

        if req_path == "/api/deadlines":
            code, res = phase4_api.get_or_update_deadlines(ROOT_DIR, SCRIPTS_DIR, body)
            panel_log("OK" if res.get("ok") else "HATA", f"deadlines: {res.get('message', '')}")
            self._send_json(code, res)
            return

        if req_path == "/api/study-aid":
            c_name = str(body.get("course", "")).strip()
            kind = str(body.get("kind", "formula")).strip()
            code, res = phase4_api.generate_study_aid(ROOT_DIR, c_name, kind)
            panel_log("OK" if res.get("ok") else "HATA", f"study-aid: {res.get('message', res.get('out_path', ''))}")
            self._send_json(code, res)
            return

        if req_path == "/api/dry-run":
            mode = str(body.get("mode", "NewFileWatch")).strip() or "NewFileWatch"
            course = str(body.get("course", "")).strip()
            code, res = phase5_api.run_dry_run(CONFIG_PATH, mode=mode, course=course)
            panel_log("OK" if res.get("ok") else "HATA", f"dry-run ({mode}): {len(res.get('items', []))} öğe")
            self._send_json(code, res)
            return

        if req_path == "/api/notify/test":
            code, res = phase5_api.handle_notify_post(CONFIG_PATH, SCRIPTS_DIR, body)
            panel_log("OK" if res.get("ok") else "HATA", f"notify: {res.get('message', res.get('suppressed_reason', ''))}")
            self._send_json(code, res)
            return

        if req_path == "/api/models/config":
            cfg_p = _resolve_runtime_cfg_path()
            code, res = phase5_api.save_model_settings(cfg_p, body)
            panel_log("OK" if res.get("ok") else "HATA", f"models/config: {res.get('message', '')}")
            self._send_json(code, res)
            return

        if req_path == "/api/actions/fix-latex":
            code, res = phase6_api.handle_fix_latex(ROOT_DIR, SCRIPTS_DIR, CONFIG_PATH, body)
            panel_log("OK" if res.get("ok") else "HATA", f"fix-latex: {res.get('message', '')}")
            self._send_json(code, res)
            return

        if req_path == "/api/actions/audit-excel":
            code, res = phase6_api.handle_audit_excel(ROOT_DIR, SCRIPTS_DIR, body)
            panel_log("OK" if res.get("ok") else "HATA", f"audit-excel ({res.get('verdict', '?')}): {res.get('message', '')}")
            self._send_json(code, res)
            return

        if req_path == "/api/telegram/ingest":
            code, res = phase6_api.handle_telegram_ingest(ROOT_DIR, SCRIPTS_DIR, COURSES, body)
            panel_log("OK" if res.get("ok") else "HATA", f"telegram-ingest: {res.get('message', '')}")
            self._send_json(code, res)
            return

        if req_path == "/api/audit/select":
            code, res = audit_api.select_audit_files(ROOT_DIR, SCRIPTS_DIR, body)
            panel_log("OK" if res.get("ok") else "HATA", f"audit/select: {res.get('message', '')}")
            self._send_json(code, res)
            return

        if req_path == "/api/audit/run-selected":
            cfg_p = _resolve_runtime_cfg_path()
            code, res = audit_api.run_selected_audit(ROOT_DIR, SCRIPTS_DIR, cfg_p, body)
            panel_log("OK" if res.get("ok") else "HATA", f"audit/run-selected: {res.get('message', '')}")
            self._send_json(code, res)
            return

        if req_path == "/api/audit/run-terminology":
            cfg_p = _resolve_runtime_cfg_path()
            code, res = audit_api.run_selected_terminology(ROOT_DIR, SCRIPTS_DIR, cfg_p, body)
            panel_log("OK" if res.get("ok") else "HATA", f"audit/run-terminology: {res.get('message', '')}")
            self._send_json(code, res)
            return

        if req_path == "/api/exam-packs/build":
            cfg_p = _resolve_runtime_cfg_path()
            plan_p = str(body.get("planPath") or body.get("plan") or "").strip()
            code, res = audit_api.compile_exam_pack(ROOT_DIR, cfg_p, plan_p)
            panel_log("OK" if res.get("ok") else "HATA", f"exam-packs/build: {res.get('message', '')}")
            self._send_json(code, res)
            return

        if req_path == "/api/actions/dispatch-agent":
            cfg_p = _resolve_runtime_cfg_path()
            code, res = audit_api.dispatch_agent_job(ROOT_DIR, SCRIPTS_DIR, cfg_p, COURSES, body)
            panel_log("OK" if res.get("ok") else "HATA", f"dispatch-agent: {res.get('message', '')}")
            self._send_json(code, res)
            return

        if req_path == "/api/staging/commit":
            code, res = phase3_api.commit_or_update_staging(ROOT_DIR, SCRIPTS_DIR, body)
            panel_log("OK" if res.get("ok") else "HATA", f"staging/commit: {res.get('message', '')}")
            self._send_json(code, res)
            return

        if req_path == "/api/git/revert":
            chash = str(body.get("hash", body.get("commit", ""))).strip()
            code, res = phase3_api.revert_git_commit(ROOT_DIR, chash)
            panel_log("OK" if res.get("ok") else "HATA", f"git/revert: {res.get('message', '')}")
            self._send_json(code, res)
            return

        if req_path == "/api/quarantine":
            code, res = phase3_api.act_quarantine(ROOT_DIR, SCRIPTS_DIR, body)
            panel_log("OK" if res.get("ok") else "HATA", f"quarantine: {res.get('message', '')}")
            self._send_json(code, res)
            return

        if req_path == "/api/lock/clear":
            code, res = clear_stale_lock()
            panel_log("OK" if res.get("ok") else "UYARI", f"lock/clear: {res.get('message')}")
            self._send_json(code, res)
            return

        if req_path == "/api/lock/pause":
            paused_arg = body.get("paused") if "paused" in body else None
            code, res = set_pause_lock(paused_arg)
            panel_log("OK" if res.get("ok") else "HATA", f"lock/pause: {res.get('message')}")
            self._send_json(code, res)
            return

        if req_path == "/api/quota/probe":
            code, res = probe_or_lock_quota(body)
            panel_log("OK" if res.get("ok") else "HATA", f"quota/probe: {res.get('message')}")
            self._send_json(code, res)
            return

        if req_path == "/api/queue/reorder":
            code, res = reorder_queue(body)
            panel_log("OK" if res.get("ok") else "HATA", f"queue/reorder: {res.get('message')}")
            self._send_json(code, res)
            return

        action = str(body.get("action", "")).strip()
        if action in ("open_file", "reveal_file"):
            raw_path = str(body.get("path", "")).strip()
            p = Path(raw_path)
            if not raw_path or not p.exists() or not _is_inside_root(p):
                msg = f"Dosya bulunamadı veya geçersiz yol: {raw_path}"
                panel_log("HATA", msg)
                self._send_json(400, {"ok": False, "message": msg})
                return
            try:
                msg = _open_visible(p) if action == "open_file" else _reveal_in_explorer(p)
                panel_log("OK", msg)
                self._send_json(200, {"ok": True, "message": msg})
            except DesktopContextError as exc:
                err_msg = str(exc)
                panel_log("HATA", err_msg)
                self._send_json(409, {"ok": False, "message": err_msg})
            except Exception as exc:
                err_msg = f"İşlem başarısız ({p.name}): {exc}"
                panel_log("HATA", err_msg)
                self._send_json(500, {"ok": False, "message": err_msg})
            return

        if action == "shutdown_server":
            panel_log("UYARI", "Sunucu kapatma isteği alındı.")
            self._send_json(200, {"ok": True, "message": "Sunucu kapatılıyor."})
            if _SERVER_INSTANCE is not None:
                threading.Thread(target=_SERVER_INSTANCE.shutdown, daemon=True).start()
            return

        result = handle_action(action)
        panel_log("OK" if result.get("ok") else "HATA", f"{action}: {result.get('message')}")
        self._send_json(200 if result.get("ok") else 400, result)


def main() -> None:
    global _SERVER_INSTANCE
    parser = argparse.ArgumentParser(description="Autonomous Knowledge Engine Live Dashboard Server")
    parser.add_argument("--config", default=None, help="Path to config.yaml")
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--allow-headless", action="store_true")
    args = parser.parse_args()

    load_runtime_config(args.config)
    bind_host = args.host or HOST
    bind_port = args.port or PORT

    ok_desk, desk_name = _is_interactive_desktop()
    if not args.allow_headless and not ok_desk:
        print(
            f"HATA: Panel sunucusu görünür kullanıcı masaüstünde (Default) başlatılmalıdır; "
            f"mevcut oturum masaüstü '{desk_name}'. Port {bind_port} bağlanmadan çıkılıyor.",
            file=sys.stderr,
        )
        sys.exit(2)

    server = ThreadingHTTPServer((bind_host, bind_port), PanelHandler)
    _SERVER_INSTANCE = server
    print(f"{TITLE} dinleniyor: http://{bind_host}:{bind_port} (Masaüstü: {desk_name})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        _SERVER_INSTANCE = None
        server.server_close()


if __name__ == "__main__":
    main()

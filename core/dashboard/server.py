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
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlparse

APP_DIR = Path(__file__).resolve().parent
CORE_ROOT = APP_DIR.parent.parent
ORCHESTRATOR_DIR = CORE_ROOT / "core" / "orchestrator"
HTML_PATH = APP_DIR / "index.html"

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
LOCK_PATH = SCRIPTS_DIR / ".running.lock"
QUOTA_PATH = SCRIPTS_DIR / ".gemini-quota-pause.json"
QUEUE_PATH = SCRIPTS_DIR / "oncelik-kuyrugu.json"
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
_TASK_CACHE_TTL = 15.0

_PANEL_LOGS_LOCK = threading.Lock()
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
    global LOG_PATH, OUT_LOG_PATH, ERR_LOG_PATH, LOCK_PATH, QUOTA_PATH, QUEUE_PATH, SESSIONS_PATH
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
    LOCK_PATH = SCRIPTS_DIR / ".running.lock"
    QUOTA_PATH = SCRIPTS_DIR / ".gemini-quota-pause.json"
    QUEUE_PATH = SCRIPTS_DIR / "oncelik-kuyrugu.json"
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
        cand_ws = ROOT_DIR / "workspace.json"
        ws_file = cand_ws if cand_ws.is_file() else (CORE_ROOT / "workspace.example.json")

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
    if not LOCK_PATH.exists():
        return {"active": False}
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
        "pid": pid,
        "alive": alive,
        "mode": mode or activity.get("mode"),
        "target": activity.get("target"),
        "model": activity.get("model"),
        "startedAt": started_at,
        "ageMinutes": age_min,
        "raw": raw,
    }


def _get_quota_status() -> Dict[str, Any]:
    data = _read_json_safe(QUOTA_PATH, None)
    if not isinstance(data, dict):
        return {"paused": False}
    pause_until_str = data.get("PauseUntil")
    remaining_sec = 0
    paused = False
    if pause_until_str:
        try:
            dt = datetime.fromisoformat(pause_until_str)
            now = datetime.now(dt.tzinfo) if dt.tzinfo else datetime.now()
            diff = int((dt - now).total_seconds())
            if diff > 0:
                paused = True
                remaining_sec = diff
        except Exception:
            pass
    return {
        "paused": paused,
        "pausedAt": data.get("PausedAt"),
        "pauseUntil": pause_until_str,
        "remainingSec": remaining_sec,
        "reason": data.get("Reason"),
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


def _get_tasks_cached(force: bool = False) -> Dict[str, Any]:
    now = time.time()
    with _TASK_CACHE_LOCK:
        if not force and (now - _TASK_CACHE["updatedAt"] < _TASK_CACHE_TTL) and _TASK_CACHE["items"]:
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


def build_status_payload(force_tasks: bool = False) -> Dict[str, Any]:
    tasks_info = _get_tasks_cached(force=force_tasks)
    queue_raw = _read_json_safe(QUEUE_PATH, [])
    sessions_raw = _read_json_safe(SESSIONS_PATH, [])
    if not isinstance(queue_raw, list):
        queue_raw = [queue_raw] if isinstance(queue_raw, dict) else []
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
        has_db = bool(cid and (CLI_CONV_DIR / f"{cid}.db").exists())
        item = dict(s)
        item["hasTranscript"] = has_db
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

    return {
        "title": TITLE,
        "taskPrefix": TASK_PREFIX,
        "workspaceName": ROOT_DIR.name,
        "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "desktop": desk_name,
        "interactiveDesktop": ok_desk,
        "lock": _get_lock_status(),
        "agyProcesses": _get_agy_processes(),
        "quota": _get_quota_status(),
        "tasks": tasks_info["items"],
        "tasksError": tasks_info["error"],
        "queue": queue_raw,
        "pendingFiles": _get_pending_files(),
        "sessions": recent_sessions,
        "logs": {
            "izleyici": _tail_lines(LOG_PATH, 80),
            "canliCikti": _tail_lines(OUT_LOG_PATH, 25),
            "canliHata": _tail_lines(ERR_LOG_PATH, 25),
            "panel": panel_lines,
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

    if not messages:
        return {
            "ok": False,
            "message": "Bu oturum için konuşma metni bulunamadı (oturum başlamadan hata vermiş olabilir).",
        }

    target = meta.get("Target", "Bilinmeyen Hedef")
    ts = meta.get("Timestamp", "")
    model = meta.get("Model", "")
    resume_cmd = meta.get("ResumeCmd", f"agy --conversation {conv_id}")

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


def _launch_ps_hidden(script: Path, args: Optional[List[str]] = None) -> None:
    cmd = [
        "powershell",
        "-NoProfile",
        "-WindowStyle",
        "Hidden",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(script),
        "-ConfigPath",
        str(CONFIG_PATH),
    ]
    if args:
        cmd.extend(args)
    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) | getattr(
        subprocess, "DETACHED_PROCESS", 0x00000008
    )
    cwd = str(SCRIPTS_DIR) if SCRIPTS_DIR.exists() else str(CORE_ROOT)
    subprocess.Popen(cmd, cwd=cwd, creationflags=creation_flags)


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


def handle_action(action: str) -> Dict[str, Any]:
    if action in ("run_newfile", "run_organize", "run_audit"):
        lock = _get_lock_status()
        if lock["active"] and lock.get("alive"):
            return {"ok": False, "message": f"İzleyici zaten çalışıyor (PID: {lock.get('pid')})."}
        if lock["active"] and not lock.get("alive"):
            LOCK_PATH.unlink(missing_ok=True)
        mode_map = {
            "run_newfile": "NewFileWatch",
            "run_organize": "Organize",
            "run_audit": "DailyAudit",
        }
        mode = mode_map[action]
        _launch_ps_hidden(WATCHER_PS1, ["-ConfigPath", str(CONFIG_PATH), "-Mode", mode])
        return {"ok": True, "message": f"{mode} modu arka planda başlatıldı."}

    if action == "reset_quota":
        if QUOTA_PATH.exists():
            QUOTA_PATH.unlink()
            return {"ok": True, "message": "Gemini kota bekleme kilidi temizlendi."}
        return {"ok": True, "message": "Aktif kota beklemesi zaten yok."}

    if action == "clear_lock":
        lock = _get_lock_status()
        if not lock["active"]:
            return {"ok": True, "message": "Aktif kilit dosyası yok."}
        if lock.get("alive"):
            return {"ok": False, "message": f"PID {lock.get('pid')} hâlâ çalışıyor; canlı süreç kilidi silinmedi."}
        LOCK_PATH.unlink(missing_ok=True)
        return {"ok": True, "message": "Bayat kilit dosyası temizlendi."}

    if action == "refresh_map":
        _launch_ps_hidden(MAP_PS1, ["-ConfigPath", str(CONFIG_PATH)])
        return {"ok": True, "message": "Dosya haritası yenileme arka planda başlatıldı."}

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

    def _add_file(p: Path) -> None:
        try:
            rp = p.resolve()
            if not rp.exists() or not rp.is_file() or not _is_inside_root(rp):
                return
            rel = str(rp.relative_to(ROOT_DIR))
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

    # 2b) Generic course/item folder scan under 02_Odev_Cozumleri
    for course in COURSES:
        m_gen = re.search(rf"{re.escape(course)}\s*/\s*([^\s(|]+)", target, re.I)
        if m_gen:
            item_stem = Path(m_gen.group(1)).stem
            cand_dir = ROOT_DIR / course / "02_Odev_Cozumleri" / item_stem
            if cand_dir.is_dir():
                for f in cand_dir.iterdir():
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

    def do_GET(self) -> None:
        if self.path in ("/", "/index.html"):
            self._send_html(HTML_PATH)
        elif self.path == "/harita":
            self._send_html(MAP_HTML_PATH)
        elif self.path.startswith("/api/status"):
            force = "force=1" in self.path
            self._send_json(200, build_status_payload(force_tasks=force))
        elif self.path.startswith("/api/conversation"):
            qs = parse_qs(urlparse(self.path).query)
            cid = (qs.get("id") or [""])[0].strip()
            res = get_conversation_detail(cid)
            self._send_json(200 if res.get("ok") else 404, res)
        elif self.path.startswith("/api/session-files"):
            qs = parse_qs(urlparse(self.path).query)
            cid = (qs.get("id") or [""])[0].strip()
            res = get_session_files(cid)
            if res.get("ok"):
                _SESSION_FILES_CACHE[cid] = len(res.get("files", []))
            self._send_json(200 if res.get("ok") else 404, res)
        elif self.path.startswith("/api/read-file"):
            qs = parse_qs(urlparse(self.path).query)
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
        elif self.path.startswith("/api/raw-file"):
            qs = parse_qs(urlparse(self.path).query)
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
        if self.path != "/api/action":
            self.send_error(404, "Not Found")
            return
        length = int(self.headers.get("Content-Length", "0") or 0)
        raw = self.rfile.read(length) if length > 0 else b"{}"
        try:
            body = json.loads(raw.decode("utf-8"))
        except Exception:
            self._send_json(400, {"ok": False, "message": "Geçersiz JSON"})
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

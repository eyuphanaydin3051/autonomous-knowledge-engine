"""Action router and security/queue helpers for Telegram integration (Phase 6A).

Implements:
- Config & `.env` loading (credentials read strictly from `.env` / environment)
- Positive-integer user authorization gate (`is_authorized_user`)
- Hibernate stale-command guard (`is_stale_command`)
- Scoped FastLane job enqueue (`enqueue_scoped_telegram_job`)
- Tier 1 (0-token dashboard/state commands)
- Tier 2 (inline approval button specs, callback routing, <=50 MB file ingestion)
- Tier 3 (read-only health chat & `agy --conversation` reply continuation)
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import threading
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, Union

logger = logging.getLogger("ake.telegram.router")

CORE_ROOT = Path(__file__).resolve().parent.parent.parent.parent

MAX_TELEGRAM_FILE_BYTES = 50 * 1024 * 1024  # 50 MB
DEFAULT_STALE_MINUTES = 15
DEFAULT_POLL_INTERVAL_SEC = 2
DEFAULT_DASHBOARD_HOST = "127.0.0.1"
DEFAULT_DASHBOARD_PORT = 8765
DEFAULT_LIGHT_PRIMARY = "gemini-4-hydrogen-low"
DEFAULT_LIGHT_FALLBACKS: Tuple[str, ...] = (
    "claude-sonnet-5-5-low",
    "claude-sonnet-5-5-medium",
)

EXEMPT_STALE_KINDS = frozenset({"file_upload", "staging_approval", "callback"})
TIER1_COMMANDS = frozenset(
    {"durum", "status", "son", "kuyruk", "onaylar", "gece_baslat", "start", "help"}
)

_PLACEHOLDER_EXACT = frozenset(
    {"", "NONE", "NULL", "PLACEHOLDER", "CHANGEME", "CHANGE_ME", "TODO"}
)
_SAFE_COURSE_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,64}$")
_CONV_CMD_RE = re.compile(
    r"agy\s+--conversation\s+([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}|[0-9a-fA-F\-]{8,64})",
    re.IGNORECASE,
)
_CONV_FIELD_RE = re.compile(
    r"ConversationId\s*[:=]\s*([0-9a-fA-F\-]{8,64})",
    re.IGNORECASE,
)

_STATE_LOCK = threading.Lock()
_CALLBACK_REF_LOCK = threading.Lock()
_CALLBACK_REF_MAP: Dict[str, str] = {}
_CALLBACK_REF_MAX = 512

_KIND_ALIASES = {
    "staging": "staging",
    "s": "staging",
    "review": "review",
    "r": "review",
    "quarantine": "quarantine",
    "q": "quarantine",
    "tikz": "tikz",
    "t": "tikz",
    "excel": "excel",
    "x": "excel",
    "git": "git",
    "g": "git",
}
_KIND_SHORT = {
    "staging": "s",
    "review": "r",
    "quarantine": "q",
    "tikz": "t",
    "excel": "x",
    "git": "g",
}
_ACTION_SHORT = {
    "approve": "ok",
    "change_course": "crs",
    "set_course": "sc",
    "retry": "ret",
    "reject": "rej",
    "revert": "rev",
}
_ACTION_LONG = {v: k for k, v in _ACTION_SHORT.items()}


# ---------------------------------------------------------------------------
# Generic Parsing, IO, and Path Helpers
# ---------------------------------------------------------------------------


def _strip_quotes(value: str) -> str:
    s = value.strip()
    if len(s) >= 2 and (
        (s[0] == '"' and s[-1] == '"') or (s[0] == "'" and s[-1] == "'")
    ):
        return s[1:-1]
    return s


def _strip_inline_yaml_comment(value: str) -> str:
    in_single = False
    in_double = False
    for idx, ch in enumerate(value):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            if idx == 0 or value[idx - 1].isspace():
                return value[:idx].strip()
    return value.strip()


def _parse_simple_yaml(text: str) -> Dict[str, Any]:
    """Minimal stdlib YAML parser fallback when PyYAML is unavailable."""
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
            val = _strip_quotes(_strip_inline_yaml_comment(stripped[2:]))
            if isinstance(parent, list):
                parent.append(val)
            continue
        if ":" not in stripped:
            continue
        k, v = stripped.split(":", 1)
        k = _strip_quotes(k.strip())
        v = _strip_inline_yaml_comment(v.strip())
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
                    [_strip_quotes(x) for x in inner.split(",") if x.strip()]
                    if inner
                    else []
                )
            elif v.lower() == "true":
                parsed_val = True
            elif v.lower() == "false":
                parsed_val = False
            elif v.lower() in ("null", "none", "~"):
                parsed_val = None
            elif v.isdigit():
                parsed_val = int(v)
            else:
                parsed_val = _strip_quotes(v)
            if isinstance(parent, dict):
                parent[k] = parsed_val
    return root


def load_yaml_file(path: Optional[Path]) -> Dict[str, Any]:
    """Load a YAML mapping safely using PyYAML with stdlib fallback."""
    if path is None or not path.is_file():
        return {}
    try:
        raw_text = path.read_text(encoding="utf-8-sig")
    except OSError:
        return {}
    if not raw_text.strip():
        return {}
    try:
        import yaml  # type: ignore

        loaded = yaml.safe_load(raw_text)
        return loaded if isinstance(loaded, dict) else {}
    except ImportError:
        return _parse_simple_yaml(raw_text)
    except Exception:
        return _parse_simple_yaml(raw_text)


def _read_text_safe(path: Path) -> str:
    if not path.is_file():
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


def _write_json_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    os.replace(str(tmp_path), str(path))


def _is_inside(parent: Path, child: Path, allow_equal: bool = False) -> bool:
    try:
        p_res = parent.resolve()
        c_res = child.resolve()
        p_str = str(p_res)
        c_str = str(c_res)
        if os.name == "nt":
            p_str = p_str.lower()
            c_str = c_str.lower()
        if not allow_equal and p_str == c_str:
            return False
        return os.path.commonpath([p_str, c_str]) == p_str
    except Exception:
        return False


def is_missing_or_placeholder(value: Optional[str]) -> bool:
    """Return True if credential string is empty or a template placeholder."""
    if value is None:
        return True
    s = str(value).strip()
    if not s:
        return True
    upper = s.upper()
    if upper in _PLACEHOLDER_EXACT:
        return True
    if "YOUR_" in upper or "<YOUR_" in upper:
        return True
    if s.startswith("<") and s.endswith(">"):
        return True
    return False


# ---------------------------------------------------------------------------
# Config & .env Loading
# ---------------------------------------------------------------------------


def resolve_config_path(
    config_arg: Optional[Union[str, Path]] = None,
    core_root: Path = CORE_ROOT,
) -> Optional[Path]:
    """Resolve `config.yaml` from CLI arg, `AKE_CONFIG`, or repository root."""
    candidate_str = (
        str(config_arg).strip() if config_arg is not None else ""
    ) or os.environ.get("AKE_CONFIG", "").strip()

    if candidate_str:
        p = Path(os.path.expandvars(candidate_str))
        if p.is_absolute():
            return p.resolve() if p.exists() else p
        cwd_cand = (Path.cwd() / p).resolve()
        if cwd_cand.is_file():
            return cwd_cand
        core_cand = (core_root / p).resolve()
        if core_cand.is_file():
            return core_cand
        return cwd_cand

    for name in ("config.yaml", "config.example.yaml"):
        cand = core_root / name
        if cand.is_file():
            return cand.resolve()
    return None


def _parse_dotenv_file(env_path: Path) -> Dict[str, str]:
    parsed: Dict[str, str] = {}
    if not env_path.is_file():
        return parsed
    content = _read_text_safe(env_path)
    if not content:
        return parsed
    for line in content.splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        if s.startswith("export "):
            s = s[7:].strip()
        ek, ev = s.split("=", 1)
        ek = ek.strip()
        ev = _strip_quotes(ev.strip())
        if ek:
            parsed[ek] = ev
    return parsed


def load_env_map(
    config_path: Optional[Path] = None,
    workspace_root: Optional[Path] = None,
    core_root: Path = CORE_ROOT,
    env_path: Optional[Path] = None,
) -> Dict[str, str]:
    """Load `.env` files with `os.environ` taking precedence for secrets."""
    candidates: List[Path] = [core_root / ".env"]
    if workspace_root is not None:
        candidates.append(workspace_root / ".env")
    if config_path is not None:
        candidates.append(config_path.parent / ".env")
    if env_path is not None:
        candidates.append(Path(env_path))

    seen: set = set()
    env_map: Dict[str, str] = {}
    for cand in candidates:
        try:
            resolved = cand.resolve()
            key = str(resolved).lower() if os.name == "nt" else str(resolved)
        except OSError:
            key = str(cand)
        if key in seen:
            continue
        seen.add(key)
        env_map.update(_parse_dotenv_file(cand))

    for k, v in os.environ.items():
        if v != "":
            env_map[k] = v
    return env_map


def _coerce_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("true", "1", "yes", "on"):
            return True
        if low in ("false", "0", "no", "off"):
            return False
    return default


def _coerce_positive_number(
    value: Any, default: Union[int, float], as_int: bool = False
) -> Union[int, float]:
    if value is None or isinstance(value, bool):
        return default
    try:
        num = int(float(value)) if as_int else float(value)
        return num if num > 0 else default
    except (TypeError, ValueError):
        return default


def load_telegram_runtime_config(
    config_arg: Optional[Union[str, Path]] = None,
    env_path: Optional[Path] = None,
    core_root: Path = CORE_ROOT,
) -> Dict[str, Any]:
    """Load Telegram, dashboard, model, and workspace config plus `.env` secrets."""
    cfg_path = resolve_config_path(config_arg, core_root=core_root)
    cfg = load_yaml_file(cfg_path)
    base_dir = cfg_path.parent if cfg_path is not None else core_root

    ws_raw = str(cfg.get("workspace_root") or "./workspace")
    ws_path = Path(os.path.expandvars(ws_raw))
    if not ws_path.is_absolute():
        ws_path = (base_dir / ws_path).resolve()
    else:
        ws_path = ws_path.resolve()

    state_raw = str(cfg.get("state_dir") or ".agent/scripts")
    state_path = Path(os.path.expandvars(state_raw))
    if not state_path.is_absolute():
        state_path = (ws_path / state_path).resolve()
    else:
        state_path = state_path.resolve()

    tg_cfg = cfg.get("telegram") if isinstance(cfg.get("telegram"), dict) else {}
    tg_enabled = _coerce_bool(tg_cfg.get("enabled"), False)
    poll_interval = _coerce_positive_number(
        tg_cfg.get("poll_interval_sec"), DEFAULT_POLL_INTERVAL_SEC, as_int=False
    )
    stale_minutes = _coerce_positive_number(
        tg_cfg.get("stale_command_minutes"), DEFAULT_STALE_MINUTES, as_int=False
    )

    dash_cfg = cfg.get("dashboard") if isinstance(cfg.get("dashboard"), dict) else {}
    dash_host = str(dash_cfg.get("host") or DEFAULT_DASHBOARD_HOST).strip() or DEFAULT_DASHBOARD_HOST
    connect_host = "127.0.0.1" if dash_host in ("0.0.0.0", "::", "") else dash_host
    dash_port = int(
        _coerce_positive_number(dash_cfg.get("port"), DEFAULT_DASHBOARD_PORT, as_int=True)
    )
    dashboard_url = f"http://{connect_host}:{dash_port}"

    models_cfg = cfg.get("models") if isinstance(cfg.get("models"), dict) else {}
    light_primary = str(models_cfg.get("light_primary") or DEFAULT_LIGHT_PRIMARY).strip()
    if not light_primary:
        light_primary = DEFAULT_LIGHT_PRIMARY
    raw_fb = models_cfg.get("light_fallbacks")
    if isinstance(raw_fb, list) and raw_fb:
        light_fallbacks = [str(x).strip() for x in raw_fb if str(x).strip()]
    else:
        light_fallbacks = list(DEFAULT_LIGHT_FALLBACKS)

    paths_cfg = cfg.get("paths") if isinstance(cfg.get("paths"), dict) else {}
    agy_exe = str(paths_cfg.get("agy_exe") or "auto").strip() or "auto"

    env_map = load_env_map(
        config_path=cfg_path,
        workspace_root=ws_path,
        core_root=core_root,
        env_path=env_path,
    )
    bot_token = env_map.get("TELEGRAM_BOT_TOKEN", "").strip()
    allowed_user_id_raw = env_map.get("TELEGRAM_ALLOWED_USER_ID", "").strip()

    return {
        "config_path": str(cfg_path) if cfg_path is not None else None,
        "config_exists": bool(cfg_path is not None and cfg_path.is_file()),
        "workspace_root": ws_path,
        "state_dir": state_path,
        "telegram": {
            "enabled": tg_enabled,
            "poll_interval_sec": poll_interval,
            "stale_command_minutes": stale_minutes,
        },
        "dashboard": {
            "host": dash_host,
            "port": dash_port,
            "base_url": dashboard_url,
        },
        "models": {
            "light_primary": light_primary,
            "light_fallbacks": light_fallbacks,
        },
        "paths": {
            "agy_exe": agy_exe,
        },
        "env": {
            "bot_token": bot_token,
            "allowed_user_id_raw": allowed_user_id_raw,
        },
    }


# ---------------------------------------------------------------------------
# Security Gate & Hibernate Stale-Command Guard
# ---------------------------------------------------------------------------


def _parse_strict_int(value: Any) -> Optional[int]:
    if value is None or isinstance(value, (bool, float)):
        return None
    if isinstance(value, int):
        return value
    s = str(value).strip()
    if not s or not re.fullmatch(r"[+-]?\d+", s):
        return None
    try:
        return int(s)
    except ValueError:
        return None


def is_authorized_user(user_id: Any, allowed_user_id_raw: Any) -> bool:
    """Return True ONLY when `allowed_user_id_raw` is a positive int matching `user_id`."""
    allowed_int = _parse_strict_int(allowed_user_id_raw)
    if allowed_int is None or allowed_int <= 0:
        return False
    user_int = _parse_strict_int(user_id)
    if user_int is None:
        return False
    return user_int == allowed_int


def _log_unauthorized(action: str, user_id: Any, chat_id: Any = None) -> None:
    logger.warning(
        "Unauthorized Telegram access silently rejected (action=%s, user_id=%r, chat_id=%r)",
        action,
        user_id,
        chat_id,
    )


def _normalize_dt_pair(
    msg_dt: datetime, now_dt: Optional[datetime]
) -> Tuple[datetime, datetime]:
    if now_dt is None:
        now_dt = (
            datetime.now(timezone.utc)
            if msg_dt.tzinfo is not None
            else datetime.now()
        )
    if msg_dt.tzinfo is None and now_dt.tzinfo is not None:
        msg_dt = msg_dt.replace(tzinfo=timezone.utc)
    elif msg_dt.tzinfo is not None and now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=timezone.utc)
    if msg_dt.tzinfo is not None and now_dt.tzinfo is not None:
        msg_dt = msg_dt.astimezone(timezone.utc)
        now_dt = now_dt.astimezone(timezone.utc)
    return msg_dt, now_dt


def is_stale_command(
    msg_dt: Optional[datetime],
    now_dt: Optional[datetime] = None,
    stale_minutes: Union[int, float] = DEFAULT_STALE_MINUTES,
    kind: str = "command",
) -> bool:
    """Guard against queued commands firing after sleep/hibernate.

    Exempts `file_upload`, `staging_approval`, and `callback` so valid uploads
    and staging approvals after sleep/hibernate continue to execute.
    """
    normalized_kind = str(kind or "command").strip().lower()
    if normalized_kind in EXEMPT_STALE_KINDS:
        return False
    if msg_dt is None:
        return False
    norm_msg, norm_now = _normalize_dt_pair(msg_dt, now_dt)
    age_sec = (norm_now - norm_msg).total_seconds()
    return age_sec > float(stale_minutes) * 60.0


# ---------------------------------------------------------------------------
# Scoped FastLane Enqueue
# ---------------------------------------------------------------------------


def resolve_workspace_target(
    workspace_root: Union[str, Path], allowed_target: Union[str, Path]
) -> Path:
    """Resolve `allowed_target` inside `workspace_root`, rejecting path traversal."""
    raw_target = str(allowed_target or "").strip()
    if not raw_target or "\x00" in raw_target:
        raise ValueError("allowed_target must be a non-empty path inside workspace_root.")

    ws_root = Path(workspace_root).resolve()
    cand = Path(raw_target)
    resolved = cand.resolve() if cand.is_absolute() else (ws_root / cand).resolve()

    if not _is_inside(ws_root, resolved, allow_equal=False):
        raise ValueError(
            f"Path traversal rejected: '{allowed_target}' resolves outside workspace_root '{ws_root}'."
        )
    return resolved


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


def enqueue_scoped_telegram_job(
    state_dir: Union[str, Path],
    workspace_root: Union[str, Path],
    course: str,
    allowed_target: Union[str, Path],
    job_type: str,
    prompt_context: str = "",
) -> Dict[str, Any]:
    """Enqueue a scoped FastLane job from Telegram into queue state files."""
    course_clean = str(course or "").strip()
    if not course_clean or course_clean in (".", "..") or not _SAFE_COURSE_RE.fullmatch(course_clean):
        raise ValueError(f"Invalid course identifier: {course!r}")

    resolved_target = resolve_workspace_target(workspace_root, allowed_target)
    state_path = Path(state_dir).resolve()
    overrides_path = state_path / "kuyruk-ayarlar.json"
    queue_path = state_path / "oncelik-kuyrugu.json"

    key = _override_key(course_clean, resolved_target.name)
    key_lower = key.lower()
    resolved_str = str(resolved_target)
    resolved_norm = resolved_str.lower() if os.name == "nt" else resolved_str

    now_local = datetime.now()
    now_utc = datetime.now(timezone.utc)
    clean_job_type = str(job_type or "Konu").strip() or "Konu"
    clean_prompt = str(prompt_context or "").strip()

    entry: Dict[str, Any] = {
        "Tier": "1_Yeni_Konu",
        "Lane": "FastLane",
        "Course": course_clean,
        "IsNew": True,
        "IsUrgent": True,
        "IsPinned": False,
        "IsDeferred": False,
        "UrgentTelegram": True,
        "Category": clean_job_type,
        "JobType": clean_job_type,
        "FileName": resolved_target.name,
        "Source": "urgent_telegram",
        "AllowedTarget": resolved_str,
        "PromptContext": clean_prompt,
        "LastWrite": now_local.strftime("%Y-%m-%d %H:%M:%S"),
        "QueuedAt": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }

    with _STATE_LOCK:
        # 1. Update kuyruk-ayarlar.json -> urgent_telegram
        raw_ovr = _read_json_safe(overrides_path, {})
        if not isinstance(raw_ovr, dict):
            raw_ovr = {}
        overrides: Dict[str, Any] = dict(raw_ovr)
        for bucket in ("pinned", "deferred", "removed", "urgent_telegram"):
            val = overrides.get(bucket)
            overrides[bucket] = list(val) if isinstance(val, list) else []

        overrides["urgent_telegram"] = [
            item
            for item in overrides["urgent_telegram"]
            if _override_entry_key(item).lower() != key_lower
        ]
        overrides["urgent_telegram"].append(key)
        _write_json_atomic(overrides_path, overrides)

        # 2. Prepend FastLane entry to oncelik-kuyrugu.json
        raw_q = _read_json_safe(queue_path, [])
        if isinstance(raw_q, dict):
            raw_q = [raw_q]
        if not isinstance(raw_q, list):
            raw_q = []

        filtered_q: List[Dict[str, Any]] = []
        for item in raw_q:
            if not isinstance(item, dict):
                continue
            ic = str(item.get("Course") or item.get("course") or "").strip()
            ifn = str(item.get("FileName") or item.get("fileName") or "").strip()
            iat = str(item.get("AllowedTarget") or "").strip()
            iat_norm = iat.lower() if os.name == "nt" else iat
            if _override_key(ic, ifn).lower() == key_lower or (
                iat_norm and iat_norm == resolved_norm
            ):
                continue
            filtered_q.append(item)

        updated_q = [entry] + filtered_q
        _write_json_atomic(queue_path, updated_q)

    return {
        "ok": True,
        "key": key,
        "Lane": "FastLane",
        "Source": "urgent_telegram",
        "AllowedTarget": resolved_str,
        "entry": entry,
    }


# ---------------------------------------------------------------------------
# Dashboard HTTP Client (stdlib urllib.request)
# ---------------------------------------------------------------------------


def _normalize_dashboard_url(dashboard_url: Optional[str]) -> str:
    raw = (dashboard_url or "").strip()
    if not raw:
        return f"http://{DEFAULT_DASHBOARD_HOST}:{DEFAULT_DASHBOARD_PORT}"
    return raw.rstrip("/")


def _http_json(
    method: str,
    url: str,
    payload: Optional[Dict[str, Any]] = None,
    timeout: int = 10,
) -> Tuple[bool, Optional[int], Any, Optional[str]]:
    headers: Dict[str, str] = {
        "Accept": "application/json",
        "User-Agent": "AKE-TelegramBot/1.0",
    }
    data_bytes: Optional[bytes] = None
    if payload is not None:
        data_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"

    req = urllib.request.Request(
        url=url, data=data_bytes, headers=headers, method=method.upper()
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            code = getattr(resp, "status", None) or resp.getcode()
            raw_body = resp.read().decode("utf-8", errors="replace").strip()
            parsed: Any = {}
            if raw_body:
                try:
                    parsed = json.loads(raw_body)
                except ValueError:
                    parsed = {"raw": raw_body}
            return 200 <= int(code) < 300, int(code), parsed, None
    except urllib.error.HTTPError as exc:
        raw_err = ""
        parsed_err: Any = None
        try:
            raw_err = exc.read().decode("utf-8", errors="replace").strip()
            if raw_err:
                parsed_err = json.loads(raw_err)
        except Exception:
            pass
        msg = (
            str(parsed_err.get("message"))
            if isinstance(parsed_err, dict) and parsed_err.get("message")
            else f"HTTP {exc.code}: {exc.reason}"
        )
        return False, int(exc.code), parsed_err, msg
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return False, None, None, str(exc)


# ---------------------------------------------------------------------------
# Tier 1: 0-Token Commands (Dashboard API + Local State Fallback)
# ---------------------------------------------------------------------------


def _read_local_lock(state_dir: Path) -> Dict[str, Any]:
    lock_path = state_dir / ".running.lock"
    pause_path = state_dir / ".pause.lock"
    paused = pause_path.exists()
    if not lock_path.exists():
        return {"active": False, "paused": paused, "pid": None, "mode": None}
    raw = _read_text_safe(lock_path).strip()
    pid = None
    mode = None
    m_pid = re.search(r"PID[:=]\s*(\d+)", raw, re.I)
    if m_pid:
        pid = int(m_pid.group(1))
    elif raw.isdigit():
        pid = int(raw)
    m_mode = re.search(r"Mode[:=]\s*([^\r\n|;]+)", raw, re.I)
    if m_mode:
        mode = m_mode.group(1).strip()
    return {"active": True, "paused": paused, "pid": pid, "mode": mode}


def _read_local_quota(state_dir: Path) -> Dict[str, Any]:
    data = _read_json_safe(state_dir / ".gemini-quota-pause.json", None)
    if not isinstance(data, dict):
        return {"paused": False, "reason": None, "manualLock": False}
    return {
        "paused": bool(data.get("manual_lock") or data.get("retry_after") or data.get("PauseUntil")),
        "reason": data.get("reason") or data.get("Reason"),
        "manualLock": bool(data.get("manual_lock", False)),
    }


def _read_local_staging_pending(workspace_root: Optional[Path]) -> List[Dict[str, Any]]:
    if workspace_root is None:
        return []
    staging_dir = Path(workspace_root) / ".agent" / "staging"
    if not staging_dir.is_dir():
        return []
    pending: List[Dict[str, Any]] = []
    for job_dir in sorted(staging_dir.iterdir(), key=lambda p: p.name):
        if not job_dir.is_dir():
            continue
        manifest = _read_json_safe(job_dir / "manifest.json", None)
        if not isinstance(manifest, dict):
            continue
        status = str(manifest.get("status") or "pending").lower()
        if status in ("ready_for_approval", "pending"):
            item = dict(manifest)
            item.setdefault("jobId", str(item.get("job_id") or job_dir.name))
            pending.append(item)
    return pending


def _read_local_reviews(
    workspace_root: Optional[Path], state_dir: Optional[Path]
) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    seen: set = set()
    if workspace_root is not None:
        review_dir = Path(workspace_root) / "_Inceleme_Gerekli"
        if review_dir.is_dir():
            for p in sorted(review_dir.rglob("*"), key=lambda x: x.name.lower()):
                if p.is_file():
                    seen.add(p.name.lower())
                    items.append({"fileName": p.name, "predictedCourse": ""})
    if state_dir is not None:
        triage = _read_json_safe(Path(state_dir) / "triyaj-kayitlari.json", [])
        if isinstance(triage, list):
            for rec in triage:
                if not isinstance(rec, dict):
                    continue
                if rec.get("needs_review") is not True and rec.get("needsReview") is not True:
                    continue
                fname = str(
                    rec.get("fileName") or rec.get("FileName") or rec.get("filename") or ""
                ).strip()
                if fname and fname.lower() not in seen:
                    seen.add(fname.lower())
                    items.append(
                        {
                            "fileName": fname,
                            "predictedCourse": str(
                                rec.get("predictedCourse") or rec.get("Course") or ""
                            ),
                        }
                    )
    return items


def _read_local_quarantine(
    workspace_root: Optional[Path], state_dir: Optional[Path]
) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    seen: set = set()
    if workspace_root is not None:
        q_dir = Path(workspace_root) / "_Karantina"
        if q_dir.is_dir():
            for p in sorted(q_dir.rglob("*"), key=lambda x: x.name.lower()):
                if p.is_file():
                    seen.add(p.name.lower())
                    items.append({"filename": p.name, "status": "quarantined"})
    if state_dir is not None:
        records = _read_json_safe(Path(state_dir) / "karantina-kayitlari.json", [])
        if isinstance(records, list):
            for rec in records:
                if not isinstance(rec, dict):
                    continue
                if str(rec.get("status") or "").lower() == "quarantined":
                    fname = str(rec.get("filename") or "").strip()
                    if fname and fname.lower() not in seen:
                        seen.add(fname.lower())
                        items.append(rec)
    return items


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
        f"• Aktif agy süreci: {len(procs)}",
        f"• Kota durumu: {quota_txt}",
        f"• Kuyruk: {len(queue_items)} öğe",
        f"• Onay bekleyen — Staging: {payload.get('stagingPendingCount', 0)}, İnceleme: {payload.get('reviewPendingCount', 0)}, Karantina: {payload.get('quarantineCount', 0)}",
    ]
    if sessions:
        last = sessions[0]
        if isinstance(last, dict):
            cid = str(last.get("ConversationId") or "").strip()
            target = str(last.get("Target") or "Bilinmiyor").strip()
            code = last.get("ExitCode")
            lines.append(f"• Son oturum: {target} (Kod: {code})")
            if cid:
                lines.append(f"  agy --conversation {cid}")
    return "\n".join(lines)


def _format_son(sessions: List[Dict[str, Any]], log_lines: List[str], offline: bool = False) -> str:
    header = "🕒 Son İşlemler" + (" (yerel - panel çevrimdışı)" if offline else "")
    lines = [header]
    if sessions:
        for s in sessions[:5]:
            if not isinstance(s, dict):
                continue
            ts = str(s.get("Timestamp") or "").strip()
            target = str(s.get("Target") or "Bilinmeyen").strip()
            model = str(s.get("Model") or "").strip()
            code = s.get("ExitCode")
            dur = s.get("DurationSec")
            cid = str(s.get("ConversationId") or "").strip()
            dur_str = f" | {dur}s" if dur is not None else ""
            lines.append(f"• [{ts}] {target} ({model}, Kod: {code}{dur_str})")
            if cid:
                lines.append(f"  agy --conversation {cid}")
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


def handle_command(
    command: str,
    *,
    user_id: Any,
    allowed_user_id_raw: Any,
    args: Optional[Sequence[str]] = None,
    msg_dt: Optional[datetime] = None,
    now_dt: Optional[datetime] = None,
    stale_minutes: Union[int, float] = DEFAULT_STALE_MINUTES,
    dashboard_url: Optional[str] = None,
    state_dir: Optional[Union[str, Path]] = None,
    workspace_root: Optional[Union[str, Path]] = None,
    chat_id: Any = None,
    timeout: int = 8,
) -> Optional[Dict[str, Any]]:
    """Handle Tier 1 (0-token) slash commands with auth & hibernate stale guard."""
    if not is_authorized_user(user_id, allowed_user_id_raw):
        _log_unauthorized(f"command:{command}", user_id, chat_id=chat_id)
        return None

    cmd_clean = str(command or "").strip().lstrip("/")
    if "@" in cmd_clean:
        cmd_clean = cmd_clean.split("@", 1)[0]
    cmd_clean = cmd_clean.lower()

    if is_stale_command(
        msg_dt, now_dt=now_dt, stale_minutes=stale_minutes, kind="command"
    ):
        logger.info("Skipped stale command '/%s' (stale_minutes=%s)", cmd_clean, stale_minutes)
        msg = (
            f"⏳ '/{cmd_clean}' komutu zaman aşımına uğradı (>{stale_minutes} dk) "
            "ve uyku/hibernate güvenliği nedeniyle çalıştırılmadı."
        )
        return {
            "ok": False,
            "stale": True,
            "skipped": True,
            "command": cmd_clean,
            "tokens_used": 0,
            "text": msg,
            "message": msg,
        }

    base_url = _normalize_dashboard_url(dashboard_url)
    state_p = Path(state_dir).resolve() if state_dir is not None else None
    ws_p = Path(workspace_root).resolve() if workspace_root is not None else None

    if cmd_clean in ("start", "help"):
        help_text = (
            "🤖 Autonomous Knowledge Engine — Telegram Bot\n\n"
            "0-Token Komutlar:\n"
            "• /durum — Sistem, kilit, kota ve kuyruk özeti\n"
            "• /son — Son oturumlar ve log satırları\n"
            "• /kuyruk — Öncelik kuyruğu (FastLane / HeavyLane)\n"
            "• /onaylar — Bekleyen staging, inceleme ve karantina öğeleri\n"
            "• /gece_baslat — NightPipeline otomasyonunu başlatır\n\n"
            "• PDF veya fotoğraf göndererek <= 50 MB dosya aktarabilirsiniz.\n"
            "• Oturum kartını yanıtlayarak konuşmaya devam edebilir veya serbest metinle salt-okunur sağlık özeti alabilirsiniz."
        )
        return {
            "ok": True,
            "command": cmd_clean,
            "source": "local",
            "tokens_used": 0,
            "text": help_text,
            "message": help_text,
        }

    if cmd_clean in ("durum", "status"):
        ok, _code, data, _err = _http_json("GET", f"{base_url}/api/status", timeout=timeout)
        if ok and isinstance(data, dict):
            txt = _format_durum(data, offline=False)
            return {
                "ok": True,
                "command": cmd_clean,
                "source": "dashboard",
                "tokens_used": 0,
                "data": data,
                "text": txt,
                "message": txt,
            }
        if state_p is not None:
            sessions = _read_json_safe(state_p / "oturumlar.json", [])
            if not isinstance(sessions, list):
                sessions = []
            queue_items = _read_json_safe(state_p / "oncelik-kuyrugu.json", [])
            if not isinstance(queue_items, list):
                queue_items = []
            staging_pending = _read_local_staging_pending(ws_p)
            review_items = _read_local_reviews(ws_p, state_p)
            quarantine_items = _read_local_quarantine(ws_p, state_p)
            local_payload = {
                "lock": _read_local_lock(state_p),
                "quota": _read_local_quota(state_p),
                "queue": queue_items,
                "agyProcesses": [],
                "stagingPendingCount": len(staging_pending),
                "reviewPendingCount": len(review_items),
                "quarantineCount": len(quarantine_items),
                "sessions": list(reversed(sessions[-5:])),
            }
            txt = _format_durum(local_payload, offline=True)
            return {
                "ok": True,
                "command": cmd_clean,
                "source": "local_fallback",
                "tokens_used": 0,
                "data": local_payload,
                "text": txt,
                "message": txt,
            }
        err_txt = "⚠️ Dashboard paneline ulaşılamadı ve yerel state_dir belirtilmedi."
        return {
            "ok": False,
            "command": cmd_clean,
            "source": "offline",
            "tokens_used": 0,
            "text": err_txt,
            "message": err_txt,
        }

    if cmd_clean == "son":
        ok, _code, data, _err = _http_json("GET", f"{base_url}/api/status", timeout=timeout)
        if ok and isinstance(data, dict):
            sessions = data.get("sessions") if isinstance(data.get("sessions"), list) else []
            logs_obj = data.get("logs") if isinstance(data.get("logs"), dict) else {}
            log_lines = logs_obj.get("izleyici") if isinstance(logs_obj.get("izleyici"), list) else []
            txt = _format_son(sessions, log_lines, offline=False)
            return {
                "ok": True,
                "command": cmd_clean,
                "source": "dashboard",
                "tokens_used": 0,
                "data": {"sessions": sessions[:5]},
                "text": txt,
                "message": txt,
            }
        if state_p is not None:
            sessions = _read_json_safe(state_p / "oturumlar.json", [])
            if not isinstance(sessions, list):
                sessions = []
            sessions_rev = list(reversed([s for s in sessions if isinstance(s, dict)][-5:]))
            log_text = _read_text_safe(state_p / "izleyici.log")
            log_lines = log_text.splitlines()[-5:] if log_text else []
            txt = _format_son(sessions_rev, log_lines, offline=True)
            return {
                "ok": True,
                "command": cmd_clean,
                "source": "local_fallback",
                "tokens_used": 0,
                "data": {"sessions": sessions_rev},
                "text": txt,
                "message": txt,
            }
        err_txt = "⚠️ Dashboard paneline ulaşılamadı ve yerel state_dir belirtilmedi."
        return {
            "ok": False,
            "command": cmd_clean,
            "source": "offline",
            "tokens_used": 0,
            "text": err_txt,
            "message": err_txt,
        }

    if cmd_clean == "kuyruk":
        ok, _code, data, _err = _http_json("GET", f"{base_url}/api/queue", timeout=timeout)
        if ok and isinstance(data, dict):
            queue_items = data.get("queue") if isinstance(data.get("queue"), list) else []
            txt = _format_kuyruk(queue_items, offline=False)
            return {
                "ok": True,
                "command": cmd_clean,
                "source": "dashboard",
                "tokens_used": 0,
                "data": data,
                "text": txt,
                "message": txt,
            }
        if state_p is not None:
            queue_raw = _read_json_safe(state_p / "oncelik-kuyrugu.json", [])
            if not isinstance(queue_raw, list):
                queue_raw = [queue_raw] if isinstance(queue_raw, dict) else []
            queue_items = [x for x in queue_raw if isinstance(x, dict)]
            txt = _format_kuyruk(queue_items, offline=True)
            return {
                "ok": True,
                "command": cmd_clean,
                "source": "local_fallback",
                "tokens_used": 0,
                "data": {"queue": queue_items},
                "text": txt,
                "message": txt,
            }
        err_txt = "⚠️ Dashboard paneline ulaşılamadı ve yerel state_dir belirtilmedi."
        return {
            "ok": False,
            "command": cmd_clean,
            "source": "offline",
            "tokens_used": 0,
            "text": err_txt,
            "message": err_txt,
        }

    if cmd_clean == "onaylar":
        ok_s, _, d_s, _ = _http_json("GET", f"{base_url}/api/staging", timeout=timeout)
        ok_r, _, d_r, _ = _http_json("GET", f"{base_url}/api/review", timeout=timeout)
        ok_q, _, d_q, _ = _http_json("GET", f"{base_url}/api/quarantine", timeout=timeout)
        if ok_s or ok_r or ok_q:
            raw_s = d_s.get("items", []) if isinstance(d_s, dict) else []
            staging_pending = [
                x
                for x in raw_s
                if isinstance(x, dict)
                and str(x.get("status") or "").lower() in ("ready_for_approval", "pending")
            ]
            review_items = [
                x for x in (d_r.get("items", []) if isinstance(d_r, dict) else []) if isinstance(x, dict)
            ]
            raw_q = d_q.get("items", []) if isinstance(d_q, dict) else []
            quarantine_items = [
                x
                for x in raw_q
                if isinstance(x, dict)
                and str(x.get("status") or "").lower() == "quarantined"
                and x.get("existsOnDisk", True) is not False
            ]
            txt, buttons = _format_onaylar(
                staging_pending, review_items, quarantine_items, offline=False
            )
            return {
                "ok": True,
                "command": cmd_clean,
                "source": "dashboard",
                "tokens_used": 0,
                "data": {
                    "staging": staging_pending,
                    "review": review_items,
                    "quarantine": quarantine_items,
                },
                "buttons": buttons,
                "text": txt,
                "message": txt,
            }
        if state_p is not None or ws_p is not None:
            staging_pending = _read_local_staging_pending(ws_p)
            review_items = _read_local_reviews(ws_p, state_p)
            quarantine_items = _read_local_quarantine(ws_p, state_p)
            txt, buttons = _format_onaylar(
                staging_pending, review_items, quarantine_items, offline=True
            )
            return {
                "ok": True,
                "command": cmd_clean,
                "source": "local_fallback",
                "tokens_used": 0,
                "data": {
                    "staging": staging_pending,
                    "review": review_items,
                    "quarantine": quarantine_items,
                },
                "buttons": buttons,
                "text": txt,
                "message": txt,
            }
        err_txt = "⚠️ Dashboard paneline ulaşılamadı ve yerel dizinler belirtilmedi."
        return {
            "ok": False,
            "command": cmd_clean,
            "source": "offline",
            "tokens_used": 0,
            "text": err_txt,
            "message": err_txt,
        }

    if cmd_clean == "gece_baslat":
        ok, code, data, err = _http_json(
            "POST",
            f"{base_url}/api/action",
            payload={"action": "run_night_pipeline"},
            timeout=timeout,
        )
        if ok and isinstance(data, dict):
            msg = str(data.get("message") or "NightPipeline başlatıldı.")
            return {
                "ok": bool(data.get("ok", True)),
                "command": cmd_clean,
                "source": "dashboard",
                "tokens_used": 0,
                "status_code": code,
                "data": data,
                "text": f"🌙 {msg}",
                "message": msg,
            }
        err_msg = err or (
            str(data.get("message")) if isinstance(data, dict) and data.get("message") else "Dashboard çevrimdışı."
        )
        return {
            "ok": False,
            "command": cmd_clean,
            "source": "dashboard",
            "tokens_used": 0,
            "status_code": code,
            "text": f"⚠️ NightPipeline başlatılamadı: {err_msg}",
            "message": err_msg,
        }

    unknown_msg = f"❓ Bilinmeyen komut: /{cmd_clean}. Kullanılabilir komutlar için /help yazın."
    return {
        "ok": False,
        "command": cmd_clean,
        "source": "local",
        "tokens_used": 0,
        "text": unknown_msg,
        "message": unknown_msg,
    }


# ---------------------------------------------------------------------------
# Tier 2: Inline Approval Buttons, Callbacks, & <=50 MB File Ingestion
# ---------------------------------------------------------------------------


def _encode_callback_data(kind: str, action: str, item_id: str) -> str:
    long_data = f"{kind}:{action}:{item_id}"
    if len(long_data.encode("utf-8")) <= 64:
        return long_data

    short_k = _KIND_SHORT.get(kind, kind[:1])
    short_a = _ACTION_SHORT.get(action, action[:3])
    short_data = f"{short_k}:{short_a}:{item_id}"
    if len(short_data.encode("utf-8")) <= 64:
        return short_data

    digest = hashlib.sha1(item_id.encode("utf-8")).hexdigest()[:12]
    ref_token = f"ref_{digest}"
    with _CALLBACK_REF_LOCK:
        if len(_CALLBACK_REF_MAP) >= _CALLBACK_REF_MAX:
            oldest_key = next(iter(_CALLBACK_REF_MAP))
            _CALLBACK_REF_MAP.pop(oldest_key, None)
        _CALLBACK_REF_MAP[ref_token] = item_id
    return f"{short_k}:{short_a}:{ref_token}"


def _decode_callback_data(callback_data: str) -> Tuple[str, str, str, Optional[str]]:
    """Decode `kind:action:item_id` or `kind:set_course:course:item_id` safely."""
    parts = str(callback_data or "").split(":", 3)
    if len(parts) < 3:
        raise ValueError(f"Invalid callback_data format: {callback_data!r}")
    raw_kind = parts[0].strip().lower()
    raw_action = parts[1].strip().lower()
    kind = _KIND_ALIASES.get(raw_kind, raw_kind)
    action = _ACTION_LONG.get(raw_action, raw_action)

    course: Optional[str] = None
    if action == "set_course" and len(parts) == 4:
        course = parts[2].strip()
        raw_item = parts[3].strip()
    else:
        raw_item = ":".join(parts[2:]).strip()

    if raw_item.startswith("ref_"):
        with _CALLBACK_REF_LOCK:
            resolved = _CALLBACK_REF_MAP.get(raw_item, raw_item)
        item_id = resolved
    else:
        item_id = raw_item
    return kind, action, item_id, course


def build_approval_buttons(kind: str, item_id: str) -> List[List[Dict[str, str]]]:
    """Build inline approval button rows (`text` + <=64B `callback_data`) by kind."""
    norm_kind = _KIND_ALIASES.get(str(kind or "").strip().lower(), "")
    clean_id = str(item_id or "").strip()
    if not clean_id:
        raise ValueError("item_id must be non-empty.")

    if norm_kind in ("staging", "review", "quarantine"):
        return [
            [
                {
                    "text": "✅ Onayla ve Taşı",
                    "callback_data": _encode_callback_data(norm_kind, "approve", clean_id),
                },
                {
                    "text": "📂 Dersi Değiştir",
                    "callback_data": _encode_callback_data(norm_kind, "change_course", clean_id),
                },
            ],
            [
                {
                    "text": "🔄 Tekrar Dene",
                    "callback_data": _encode_callback_data(norm_kind, "retry", clean_id),
                },
                {
                    "text": "❌ Reddet",
                    "callback_data": _encode_callback_data(norm_kind, "reject", clean_id),
                },
            ],
        ]

    if norm_kind == "tikz":
        return [
            [
                {
                    "text": "✅ Drive'a Uygula",
                    "callback_data": _encode_callback_data("tikz", "approve", clean_id),
                },
                {
                    "text": "↩️ Geri Al",
                    "callback_data": _encode_callback_data("tikz", "revert", clean_id),
                },
            ]
        ]

    if norm_kind == "excel":
        return [
            [
                {
                    "text": "✅ Dosyayı Güncelle",
                    "callback_data": _encode_callback_data("excel", "approve", clean_id),
                },
                {
                    "text": "❌ İptal",
                    "callback_data": _encode_callback_data("excel", "reject", clean_id),
                },
            ]
        ]

    raise ValueError(f"Unsupported approval button kind: {kind!r}")


def _lookup_review_course(base_url: str, item_id: str, timeout: int) -> str:
    ok, _code, data, _err = _http_json("GET", f"{base_url}/api/review", timeout=timeout)
    if not ok or not isinstance(data, dict):
        return ""
    for entry in data.get("items", []):
        if not isinstance(entry, dict):
            continue
        fname = str(entry.get("fileName") or "").strip()
        if fname == item_id:
            return str(entry.get("predictedCourse") or "").strip()
    return ""


def _fetch_courses(base_url: str, timeout: int) -> List[str]:
    ok, _code, data, _err = _http_json("GET", f"{base_url}/api/status", timeout=timeout)
    if ok and isinstance(data, dict) and isinstance(data.get("courses"), list):
        return [str(c).strip() for c in data["courses"] if str(c).strip()]
    return []


def handle_callback(
    callback_data: str,
    *,
    user_id: Any,
    allowed_user_id_raw: Any,
    dashboard_url: Optional[str] = None,
    course: Optional[str] = None,
    msg_dt: Optional[datetime] = None,
    now_dt: Optional[datetime] = None,
    stale_minutes: Union[int, float] = DEFAULT_STALE_MINUTES,
    chat_id: Any = None,
    timeout: int = 10,
) -> Optional[Dict[str, Any]]:
    """Forward authorized inline approval/reject/revert callbacks to Dashboard API."""
    if not is_authorized_user(user_id, allowed_user_id_raw):
        _log_unauthorized("callback", user_id, chat_id=chat_id)
        return None

    # Exempt per Hibernate Stale-Command Guard ("callback" / "staging_approval")
    if is_stale_command(
        msg_dt, now_dt=now_dt, stale_minutes=stale_minutes, kind="callback"
    ):
        return None

    try:
        kind, action, item_id, cb_course = _decode_callback_data(callback_data)
    except ValueError as exc:
        return {"ok": False, "text": f"⚠️ {exc}", "message": str(exc)}

    selected_course = str(course or cb_course or "").strip()
    base_url = _normalize_dashboard_url(dashboard_url)

    endpoint = ""
    payload: Dict[str, Any] = {}

    if kind in ("staging", "excel"):
        endpoint = "/api/staging/commit"
        if action in ("approve", "reject"):
            payload = {"action": action, "jobId": item_id}
        elif action == "retry":
            payload = {"action": "reject", "jobId": item_id}
        elif action == "change_course":
            courses = _fetch_courses(base_url, timeout)
            msg = (
                f"📂 '{item_id}' için hedef dersi seçin veya yeniden yönlendirin."
                if courses
                else f"📂 '{item_id}' için ders bilgisi bulunamadı."
            )
            return {
                "ok": True,
                "kind": kind,
                "action": action,
                "item_id": item_id,
                "courses": courses,
                "text": msg,
                "message": msg,
            }
        else:
            return {
                "ok": False,
                "kind": kind,
                "action": action,
                "text": f"⚠️ Desteklenmeyen staging işlemi: {action}",
                "message": f"Unsupported action: {action}",
            }

    elif kind == "tikz":
        if action == "approve":
            endpoint = "/api/staging/commit"
            payload = {"action": "approve", "jobId": item_id}
        elif action == "revert":
            endpoint = "/api/git/revert"
            payload = {"hash": item_id}
        else:
            return {
                "ok": False,
                "kind": kind,
                "action": action,
                "text": f"⚠️ Desteklenmeyen TikZ işlemi: {action}",
                "message": f"Unsupported action: {action}",
            }

    elif kind == "git":
        if action == "revert":
            endpoint = "/api/git/revert"
            payload = {"hash": item_id}
        else:
            return {
                "ok": False,
                "kind": kind,
                "action": action,
                "text": f"⚠️ Desteklenmeyen Git işlemi: {action}",
                "message": f"Unsupported action: {action}",
            }

    elif kind == "review":
        if action == "change_course":
            courses = _fetch_courses(base_url, timeout)
            buttons: List[List[Dict[str, str]]] = []
            for c_name in courses[:8]:
                ref_id = item_id
                cb_str = f"r:sc:{c_name}:{ref_id}"
                if len(cb_str.encode("utf-8")) > 64:
                    cb_str = _encode_callback_data("review", "approve", ref_id)
                buttons.append([{"text": f"📂 {c_name}", "callback_data": cb_str}])
            msg = (
                f"📂 '{item_id}' için ders seçin:"
                if buttons
                else f"📂 '{item_id}' için ders listesi alınamadı."
            )
            return {
                "ok": True,
                "kind": kind,
                "action": action,
                "item_id": item_id,
                "buttons": buttons or None,
                "text": msg,
                "message": msg,
            }
        if action == "retry":
            endpoint = "/api/queue/reorder"
            payload = {"action": "rescan"}
        elif action in ("approve", "set_course"):
            endpoint = "/api/review/approve"
            if not selected_course:
                selected_course = _lookup_review_course(base_url, item_id, timeout)
            payload = {"action": "approve", "fileName": item_id}
            if selected_course:
                payload["course"] = selected_course
        elif action == "reject":
            endpoint = "/api/review/approve"
            payload = {"action": "discard", "fileName": item_id, "delete": True}
            if selected_course:
                payload["course"] = selected_course
        else:
            return {
                "ok": False,
                "kind": kind,
                "action": action,
                "text": f"⚠️ Desteklenmeyen inceleme işlemi: {action}",
                "message": f"Unsupported action: {action}",
            }

    elif kind == "quarantine":
        if action == "change_course":
            courses = _fetch_courses(base_url, timeout)
            buttons_q: List[List[Dict[str, str]]] = []
            for c_name in courses[:8]:
                cb_str = f"q:sc:{c_name}:{item_id}"
                if len(cb_str.encode("utf-8")) > 64:
                    cb_str = _encode_callback_data("quarantine", "approve", item_id)
                buttons_q.append([{"text": f"📂 {c_name}", "callback_data": cb_str}])
            msg = (
                f"📂 Karantina öğesi '{item_id}' için ders seçin:"
                if buttons_q
                else f"📂 '{item_id}' için ders listesi alınamadı."
            )
            return {
                "ok": True,
                "kind": kind,
                "action": action,
                "item_id": item_id,
                "buttons": buttons_q or None,
                "text": msg,
                "message": msg,
            }
        endpoint = "/api/quarantine"
        if action in ("approve", "set_course", "retry"):
            payload = {"action": "mark_safe", "filename": item_id}
            if selected_course:
                payload["course"] = selected_course
        elif action == "reject":
            payload = {"action": "delete", "filename": item_id}
        else:
            return {
                "ok": False,
                "kind": kind,
                "action": action,
                "text": f"⚠️ Desteklenmeyen karantina işlemi: {action}",
                "message": f"Unsupported action: {action}",
            }
    else:
        return {
            "ok": False,
            "kind": kind,
            "action": action,
            "text": f"⚠️ Bilinmeyen onay kategorisi: {kind}",
            "message": f"Unknown callback kind: {kind}",
        }

    ok, code, data, err = _http_json(
        "POST", f"{base_url}{endpoint}", payload=payload, timeout=timeout
    )
    resp_msg = (
        str(data.get("message"))
        if isinstance(data, dict) and data.get("message")
        else (err or ("İşlem tamamlandı." if ok else "İşlem başarısız."))
    )
    prefix = "✅ " if ok else "❌ "
    return {
        "ok": ok,
        "kind": kind,
        "action": action,
        "item_id": item_id,
        "endpoint": endpoint,
        "payload": payload,
        "status_code": code,
        "response": data,
        "text": f"{prefix}{resp_msg}",
        "message": resp_msg,
    }


def validate_telegram_file_size(
    file_size_bytes: Optional[int],
    file_bytes: Optional[bytes] = None,
    max_bytes: int = MAX_TELEGRAM_FILE_BYTES,
) -> Tuple[bool, Optional[str]]:
    """Enforce the <= 50 MB Telegram file ingestion size guard."""
    size_val: Optional[int] = None
    if file_bytes is not None:
        size_val = len(file_bytes)
    if file_size_bytes is not None:
        size_val = max(size_val or 0, int(file_size_bytes))

    if size_val is not None and size_val > max_bytes:
        size_mb = round(size_val / (1024 * 1024), 2)
        limit_mb = int(max_bytes / (1024 * 1024))
        return False, (
            f"Dosya boyutu {limit_mb} MB sınırını aşıyor ({size_mb} MB). "
            "Lütfen daha küçük bir PDF/fotoğraf gönderin."
        )
    return True, None


def ingest_telegram_file(
    *,
    file_name: str,
    file_size: Optional[int] = None,
    mime_type: str = "",
    kind: str = "document",
    caption: str = "",
    course: str = "",
    file_bytes: Optional[bytes] = None,
    local_path: Optional[Union[str, Path]] = None,
    file_id: str = "",
    dashboard_url: Optional[str] = None,
    timeout: int = 30,
) -> Dict[str, Any]:
    """Validate <= 50 MB limit and forward PDF/photo payload to `POST /api/telegram/ingest`."""
    valid_size, size_err = validate_telegram_file_size(file_size, file_bytes=file_bytes)
    if not valid_size:
        return {
            "ok": False,
            "rejected": True,
            "reason": "file_too_large",
            "file_name": file_name,
            "file_size": file_size if file_size is not None else (len(file_bytes) if file_bytes else None),
            "text": f"❌ {size_err}",
            "message": size_err,
        }

    base_url = _normalize_dashboard_url(dashboard_url)
    effective_size = (
        int(file_size)
        if file_size is not None
        else (len(file_bytes) if file_bytes is not None else 0)
    )
    payload: Dict[str, Any] = {
        "source": "telegram",
        "kind": str(kind or "document").strip().lower(),
        "fileName": str(file_name or "telegram_upload").strip(),
        "fileSize": effective_size,
        "mimeType": str(mime_type or "").strip(),
        "caption": str(caption or "").strip(),
        "course": str(course or "").strip(),
        "fileId": str(file_id or "").strip(),
    }
    if local_path is not None:
        payload["localPath"] = str(local_path)
    if file_bytes is not None:
        payload["contentBase64"] = base64.b64encode(file_bytes).decode("ascii")

    ok, code, data, err = _http_json(
        "POST",
        f"{base_url}/api/telegram/ingest",
        payload=payload,
        timeout=timeout,
    )
    msg = (
        str(data.get("message"))
        if isinstance(data, dict) and data.get("message")
        else (err or ("Dosya işleme kuyruğuna alındı." if ok else "Dosya aktarılamadı."))
    )
    return {
        "ok": ok,
        "rejected": False,
        "endpoint": "/api/telegram/ingest",
        "status_code": code,
        "file_name": payload["fileName"],
        "file_size": effective_size,
        "response": data,
        "text": f"{'✅ ' if ok else '❌ '}{msg}",
        "message": msg,
    }


def handle_file_message(
    *,
    user_id: Any,
    allowed_user_id_raw: Any,
    file_name: str,
    file_size: Optional[int] = None,
    mime_type: str = "",
    kind: str = "document",
    caption: str = "",
    course: str = "",
    file_bytes: Optional[bytes] = None,
    local_path: Optional[Union[str, Path]] = None,
    file_id: str = "",
    msg_dt: Optional[datetime] = None,
    now_dt: Optional[datetime] = None,
    stale_minutes: Union[int, float] = DEFAULT_STALE_MINUTES,
    dashboard_url: Optional[str] = None,
    chat_id: Any = None,
    timeout: int = 30,
) -> Optional[Dict[str, Any]]:
    """Authorize and ingest Telegram PDF/photo uploads (exempt from stale guard)."""
    if not is_authorized_user(user_id, allowed_user_id_raw):
        _log_unauthorized("file_upload", user_id, chat_id=chat_id)
        return None

    # Exempt per Hibernate Stale-Command Guard ("file_upload")
    if is_stale_command(
        msg_dt, now_dt=now_dt, stale_minutes=stale_minutes, kind="file_upload"
    ):
        return None

    return ingest_telegram_file(
        file_name=file_name,
        file_size=file_size,
        mime_type=mime_type,
        kind=kind,
        caption=caption,
        course=course,
        file_bytes=file_bytes,
        local_path=local_path,
        file_id=file_id,
        dashboard_url=dashboard_url,
        timeout=timeout,
    )


# ---------------------------------------------------------------------------
# Tier 3: Read-Only Health Chat + Reply Continuation
# ---------------------------------------------------------------------------


def extract_conversation_id(text: Optional[str]) -> Optional[str]:
    """Detect `agy --conversation <uuid>` or `ConversationId` in replied text."""
    if not text or not isinstance(text, str):
        return None
    m_cmd = _CONV_CMD_RE.search(text)
    if m_cmd:
        return m_cmd.group(1).strip()
    m_field = _CONV_FIELD_RE.search(text)
    if m_field:
        return m_field.group(1).strip()
    return None


def build_read_only_health_prompt(
    user_text: str, status_snapshot: Dict[str, Any]
) -> str:
    """Construct a strict read-only system health summary prompt for light_primary."""
    snapshot_json = json.dumps(status_snapshot, ensure_ascii=False, indent=2)
    if len(snapshot_json) > 6000:
        snapshot_json = snapshot_json[:6000] + "\n..."
    return (
        "You are the read-only system health assistant for Autonomous Knowledge Engine.\n"
        "STRICT SECURITY RULES:\n"
        "- READ-ONLY MODE: You are STRICTLY FORBIDDEN from deleting, moving, renaming, "
        "editing, or creating any files or directories, and strictly forbidden from running "
        "destructive commands.\n"
        "- Answer concisely in Turkish using ONLY the status telemetry below.\n\n"
        f"User question: {user_text.strip()}\n\n"
        f"System status telemetry:\n{snapshot_json}\n"
    )


def _resolve_agy_executable(agy_exe_cfg: str = "auto") -> Optional[str]:
    cand = str(agy_exe_cfg or "auto").strip()
    if cand and cand.lower() != "auto":
        p = Path(os.path.expandvars(cand))
        return str(p) if p.is_file() else None
    found = shutil.which("agy") or shutil.which("agy.exe")
    if found:
        return found
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app:
        local_cand = Path(local_app) / "agy" / "bin" / "agy.exe"
        if local_cand.is_file():
            return str(local_cand)
    return None


def _parse_agy_json_output(raw_stdout: str) -> Tuple[Optional[str], Optional[str]]:
    text = (raw_stdout or "").strip()
    if not text:
        return None, None
    for line in reversed(text.splitlines()):
        s = line.strip()
        if not s.startswith("{"):
            continue
        try:
            obj = json.loads(s)
        except ValueError:
            continue
        if isinstance(obj, dict):
            resp = obj.get("response")
            cid = obj.get("conversation_id")
            return (
                str(resp).strip() if resp is not None else None,
                str(cid).strip() if cid is not None else None,
            )
    return text, None


def _run_light_model_chain(
    *,
    prompt: str,
    models: Sequence[str],
    conversation_id: Optional[str] = None,
    agy_exe_cfg: str = "auto",
    runner: Optional[Callable[[List[str]], Tuple[int, str, str]]] = None,
    timeout: int = 60,
) -> Dict[str, Any]:
    exe_path = "agy" if runner is not None else _resolve_agy_executable(agy_exe_cfg)
    if exe_path is None:
        return {
            "ok": False,
            "executed": False,
            "reason": "agy_not_found",
            "model": models[0] if models else DEFAULT_LIGHT_PRIMARY,
            "response": None,
            "conversation_id": conversation_id,
        }

    for model_name in models:
        args = [
            exe_path,
            "-p",
            prompt,
            "--model",
            model_name,
            "--output-format",
            "json",
        ]
        if conversation_id:
            args.extend(["--conversation", conversation_id])

        if runner is not None:
            rc, stdout, stderr = runner(args)
        else:
            kwargs: Dict[str, Any] = {
                "capture_output": True,
                "text": True,
                "encoding": "utf-8",
                "errors": "replace",
                "timeout": timeout,
            }
            if os.name == "nt":
                kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            try:
                proc = subprocess.run(args, **kwargs)
                rc, stdout, stderr = proc.returncode, proc.stdout or "", proc.stderr or ""
            except (subprocess.TimeoutExpired, OSError) as exc:
                rc, stdout, stderr = 1, "", str(exc)

        parsed_resp, parsed_cid = _parse_agy_json_output(stdout)
        if rc == 0 and parsed_resp:
            return {
                "ok": True,
                "executed": True,
                "model": model_name,
                "response": parsed_resp,
                "conversation_id": parsed_cid or conversation_id,
                "stderr": stderr.strip(),
            }

    return {
        "ok": False,
        "executed": True,
        "reason": "model_chain_failed",
        "model": models[0] if models else DEFAULT_LIGHT_PRIMARY,
        "response": None,
        "conversation_id": conversation_id,
    }


def _collect_health_snapshot(
    dashboard_url: Optional[str],
    state_dir: Optional[Union[str, Path]],
    workspace_root: Optional[Union[str, Path]],
    timeout: int = 6,
) -> Dict[str, Any]:
    base_url = _normalize_dashboard_url(dashboard_url)
    ok, _code, data, _err = _http_json("GET", f"{base_url}/api/status", timeout=timeout)
    if ok and isinstance(data, dict):
        return {
            "source": "dashboard",
            "lock": data.get("lock"),
            "quota": data.get("quota"),
            "queueCount": len(data.get("queue", [])) if isinstance(data.get("queue"), list) else 0,
            "stagingPendingCount": data.get("stagingPendingCount", 0),
            "reviewPendingCount": data.get("reviewPendingCount", 0),
            "quarantineCount": data.get("quarantineCount", 0),
            "recentSessions": (data.get("sessions") or [])[:3],
        }
    state_p = Path(state_dir).resolve() if state_dir is not None else None
    ws_p = Path(workspace_root).resolve() if workspace_root is not None else None
    if state_p is not None:
        sessions = _read_json_safe(state_p / "oturumlar.json", [])
        queue_items = _read_json_safe(state_p / "oncelik-kuyrugu.json", [])
        return {
            "source": "local_state",
            "lock": _read_local_lock(state_p),
            "quota": _read_local_quota(state_p),
            "queueCount": len(queue_items) if isinstance(queue_items, list) else 0,
            "stagingPendingCount": len(_read_local_staging_pending(ws_p)),
            "reviewPendingCount": len(_read_local_reviews(ws_p, state_p)),
            "quarantineCount": len(_read_local_quarantine(ws_p, state_p)),
            "recentSessions": list(reversed(sessions[-3:])) if isinstance(sessions, list) else [],
        }
    return {"source": "minimal", "note": "Dashboard and state_dir unavailable"}


def _lookup_session_metadata(
    state_dir: Optional[Union[str, Path]], conv_id: str
) -> Dict[str, Any]:
    if state_dir is None:
        return {}
    sessions = _read_json_safe(Path(state_dir) / "oturumlar.json", [])
    if not isinstance(sessions, list):
        return {}
    for entry in reversed(sessions):
        if isinstance(entry, dict) and str(entry.get("ConversationId") or "").strip() == conv_id:
            return dict(entry)
    return {}


def handle_health_chat(
    text: str,
    *,
    user_id: Any,
    allowed_user_id_raw: Any,
    reply_to_text: Optional[str] = None,
    config: Optional[Dict[str, Any]] = None,
    dashboard_url: Optional[str] = None,
    state_dir: Optional[Union[str, Path]] = None,
    workspace_root: Optional[Union[str, Path]] = None,
    msg_dt: Optional[datetime] = None,
    now_dt: Optional[datetime] = None,
    stale_minutes: Union[int, float] = DEFAULT_STALE_MINUTES,
    execute: bool = False,
    runner: Optional[Callable[[List[str]], Tuple[int, str, str]]] = None,
    chat_id: Any = None,
    timeout: int = 60,
) -> Optional[Dict[str, Any]]:
    """Tier 3: reply continuation (`agy --conversation`) or read-only health chat."""
    if not is_authorized_user(user_id, allowed_user_id_raw):
        _log_unauthorized("health_chat", user_id, chat_id=chat_id)
        return None

    if is_stale_command(
        msg_dt, now_dt=now_dt, stale_minutes=stale_minutes, kind="command"
    ):
        msg = (
            f"⏳ Mesaj zaman aşımına uğradı (>{stale_minutes} dk) ve uyku/hibernate "
            "güvenliği nedeniyle çalıştırılmadı."
        )
        return {
            "ok": False,
            "stale": True,
            "skipped": True,
            "text": msg,
            "message": msg,
        }

    cfg_models = (
        config.get("models")
        if isinstance(config, dict) and isinstance(config.get("models"), dict)
        else {}
    )
    light_primary = str(cfg_models.get("light_primary") or DEFAULT_LIGHT_PRIMARY).strip()
    raw_fb = cfg_models.get("light_fallbacks")
    if isinstance(raw_fb, list) and raw_fb:
        light_fallbacks = [str(x).strip() for x in raw_fb if str(x).strip()]
    else:
        light_fallbacks = list(DEFAULT_LIGHT_FALLBACKS)
    model_chain = [light_primary] + [m for m in light_fallbacks if m != light_primary]

    cfg_paths = (
        config.get("paths")
        if isinstance(config, dict) and isinstance(config.get("paths"), dict)
        else {}
    )
    agy_exe_cfg = str(cfg_paths.get("agy_exe") or "auto").strip() or "auto"

    eff_dash_url = dashboard_url
    if not eff_dash_url and isinstance(config, dict) and isinstance(config.get("dashboard"), dict):
        eff_dash_url = config["dashboard"].get("base_url")
    eff_state_dir = state_dir or (config.get("state_dir") if isinstance(config, dict) else None)
    eff_ws_root = workspace_root or (config.get("workspace_root") if isinstance(config, dict) else None)

    conv_id = extract_conversation_id(reply_to_text)
    if conv_id is not None:
        session_meta = _lookup_session_metadata(eff_state_dir, conv_id)
        resume_cmd = f"agy --conversation {conv_id}"
        continuation_meta = {
            "conversation_id": conv_id,
            "resume_cmd": resume_cmd,
            "target": session_meta.get("Target"),
            "original_model": session_meta.get("Model"),
        }
        cont_prompt = (
            "READ-ONLY / SCOPED FOLLOW-UP: Do not delete or move unrelated workspace files.\n"
            f"User follow-up: {str(text or '').strip()}"
        )
        run_res: Dict[str, Any] = {"ok": False, "executed": False}
        if execute or runner is not None:
            run_res = _run_light_model_chain(
                prompt=cont_prompt,
                models=model_chain,
                conversation_id=conv_id,
                agy_exe_cfg=agy_exe_cfg,
                runner=runner,
                timeout=timeout,
            )

        if run_res.get("ok") and run_res.get("response"):
            reply_txt = str(run_res["response"])
        else:
            reply_txt = (
                f"🔗 Oturum devam bağlamı algılandı (`{conv_id}`).\n"
                f"Komut: `{resume_cmd}`\n"
                f"İstek kaydedildi: {str(text or '').strip()}"
            )

        return {
            "ok": True,
            "mode": "continuation",
            "read_only": True,
            "conversation_id": conv_id,
            "resume_cmd": resume_cmd,
            "continuation": continuation_meta,
            "model": run_res.get("model") or light_primary,
            "fallbacks": light_fallbacks,
            "prompt": cont_prompt,
            "executed": bool(run_res.get("executed")),
            "text": reply_txt,
            "message": reply_txt,
        }

    # Read-only health summary path
    snapshot = _collect_health_snapshot(eff_dash_url, eff_state_dir, eff_ws_root)
    prompt = build_read_only_health_prompt(str(text or ""), snapshot)

    run_res = {"ok": False, "executed": False}
    if execute or runner is not None:
        run_res = _run_light_model_chain(
            prompt=prompt,
            models=model_chain,
            conversation_id=None,
            agy_exe_cfg=agy_exe_cfg,
            runner=runner,
            timeout=timeout,
        )

    if run_res.get("ok") and run_res.get("response"):
        reply_txt = str(run_res["response"])
    else:
        reply_txt = (
            "🩺 Salt-Okunur Sistem Özeti:\n"
            f"• Kaynak: {snapshot.get('source')}\n"
            f"• Kuyruk: {snapshot.get('queueCount', 0)} öğe\n"
            f"• Bekleyen Onaylar — Staging: {snapshot.get('stagingPendingCount', 0)}, "
            f"İnceleme: {snapshot.get('reviewPendingCount', 0)}, "
            f"Karantina: {snapshot.get('quarantineCount', 0)}"
        )

    return {
        "ok": True,
        "mode": "health_chat",
        "read_only": True,
        "model": run_res.get("model") or light_primary,
        "fallbacks": light_fallbacks,
        "prompt": prompt,
        "snapshot": snapshot,
        "executed": bool(run_res.get("executed")),
        "text": reply_txt,
        "message": reply_txt,
    }

"""Config, .env, workspace profile, auth gate and stale-command guard."""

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

from tgbot.domain.models import (  # noqa: F401
    DEFAULT_LIGHT_FALLBACKS,
    DEFAULT_LIGHT_PRIMARY,
)

logger = logging.getLogger("ake.telegram.router")

CORE_ROOT = Path(__file__).resolve().parents[5]  # repository root (tgbot/services -> repo)


MAX_TELEGRAM_FILE_BYTES = 50 * 1024 * 1024  # 50 MB


DEFAULT_STALE_MINUTES = 15


DEFAULT_POLL_INTERVAL_SEC = 2


DEFAULT_DASHBOARD_HOST = "127.0.0.1"


DEFAULT_DASHBOARD_PORT = 8765


EXEMPT_STALE_KINDS = frozenset({"file_upload", "staging_approval", "callback", "inbox"})


_PLACEHOLDER_EXACT = frozenset(
    {"", "NONE", "NULL", "PLACEHOLDER", "CHANGEME", "CHANGE_ME", "TODO"}
)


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


_PROFILE_CACHE: Dict[str, Any] = {}


def _workspace_profile() -> Dict[str, Any]:
    """Active profile's workspace.json (courses, course_skill_rules ...); cached.

    Course IDs and course-specific skill routing are profile data and must never be
    hard-coded in the open-source core.
    """
    if "data" in _PROFILE_CACHE:
        return _PROFILE_CACHE["data"]
    data: Dict[str, Any] = {}
    try:
        cfg_p = resolve_config_path(None)
        cfg = load_yaml_file(cfg_p) if cfg_p else {}
        cands: List[Path] = []
        if cfg_p:
            cands.append(Path(cfg_p).parent / "workspace.json")
        ws_root = str(cfg.get("workspace_root") or os.environ.get("AKE_WORKSPACE_ROOT") or "").strip()
        if ws_root:
            cands.append(Path(ws_root) / ".agent" / "config" / "workspace.json")
        for cand in cands:
            if cand.is_file():
                loaded = json.loads(cand.read_text(encoding="utf-8-sig"))
                if isinstance(loaded, dict):
                    data = loaded
                    break
    except Exception:
        data = {}
    _PROFILE_CACHE["data"] = data
    return data


def _profile_courses() -> List[str]:
    return [str(c).strip() for c in (_workspace_profile().get("courses") or []) if str(c).strip()]


def _profile_course_skill(course: str, text_low: str) -> str:
    """Course-specific skill from workspace.json `course_skill_rules` (first match wins).

    Rule: {"course": "XX_101", "skill": "...", "keywords": [...], "match_digits": bool}
    """
    rules = _workspace_profile().get("course_skill_rules") or []
    for rule in rules:
        if not isinstance(rule, dict):
            continue
        rc = str(rule.get("course") or "").strip()
        skill = str(rule.get("skill") or "").strip()
        if not rc or not skill:
            continue
        hit = course == rc
        if not hit and rule.get("match_digits"):
            digits = re.sub(r"[^0-9]", "", rc)
            hit = bool(digits) and digits in text_low
        if not hit:
            continue
        kws = [str(k).lower() for k in (rule.get("keywords") or []) if str(k).strip()]
        if kws and not any(k in text_low for k in kws):
            continue
        return skill
    return ""

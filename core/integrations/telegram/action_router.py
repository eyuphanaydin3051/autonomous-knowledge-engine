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

logger = logging.getLogger("ake.telegram.router")

CORE_ROOT = Path(__file__).resolve().parent.parent.parent.parent
_TG_DIR = str(Path(__file__).resolve().parent)
if _TG_DIR not in sys.path:
    sys.path.insert(0, _TG_DIR)
import dev_sessions  # type: ignore

MAX_TELEGRAM_FILE_BYTES = 50 * 1024 * 1024  # 50 MB
DEFAULT_STALE_MINUTES = 15
DEFAULT_POLL_INTERVAL_SEC = 2
DEFAULT_DASHBOARD_HOST = "127.0.0.1"
DEFAULT_DASHBOARD_PORT = 8765
DEFAULT_LIGHT_PRIMARY = "gemini-helium-low"
DEFAULT_LIGHT_FALLBACKS: Tuple[str, ...] = (
    "gemini-helium-medium",
    "claude:haiku",
)

EXEMPT_STALE_KINDS = frozenset({"file_upload", "staging_approval", "callback", "inbox"})
EXEMPT_STALE_COMMANDS = frozenset(
    {
        "durum",
        "status",
        "kota",
        "usage",
        "limit",
        "son",
        "kuyruk",
        "onaylar",
        "ara",
        "takvim",
        "paket",
        "denetim",
        "iptal",
        "durdur",
        "temizle",
        "sifirla",
        "reset",
        "model",
        "oturumlar",
        "bitir",
        "start",
        "help",
    }
)
TIER1_COMMANDS = frozenset(
    {
        "durum",
        "status",
        "kota",
        "usage",
        "limit",
        "son",
        "kuyruk",
        "onaylar",
        "gece_baslat",
        "ara",
        "takvim",
        "paket",
        "denetim",
        "geri_al",
        "ajan",
        "devret",
        "iptal",
        "durdur",
        "temizle",
        "sifirla",
        "reset",
        "model",
        "gelistir",
        "bakim",
        "oturumlar",
        "bitir",
        "start",
        "help",
    }
)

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

_PLACEHOLDER_EXACT = frozenset(
    {"", "NONE", "NULL", "PLACEHOLDER", "CHANGEME", "CHANGE_ME", "TODO"}
)
_SAFE_COURSE_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,64}$")
_CONV_CMD_RE = re.compile(
    r"(?:agy\s+--conversation|claude\s+--resume)\s+([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}|[0-9a-fA-F\-]{8,64})",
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

_PENDING_DISPATCH_LOCK = threading.Lock()
_PENDING_DISPATCH_MAP: Dict[str, Dict[str, Any]] = {}
_PENDING_FILE_SEND_LOCK = threading.Lock()
_PENDING_FILE_SEND_MAP: Dict[str, str] = {}
_STALE_ACTION_LOCK = threading.Lock()
_STALE_ACTION_MAP: Dict[str, Dict[str, Any]] = {}
_CHAT_MEMORY_LOCK = threading.Lock()
_CHAT_MEMORY: Dict[str, Dict[str, Any]] = {}


def _clear_chat_memory(chat_key: Any) -> None:
    k = str(chat_key or "default")
    with _CHAT_MEMORY_LOCK:
        _CHAT_MEMORY.pop(k, None)


def _get_chat_memory(chat_key: Any) -> Dict[str, Any]:
    k = str(chat_key or "default")
    with _CHAT_MEMORY_LOCK:
        mem = _CHAT_MEMORY.get(k)
        return dict(mem) if isinstance(mem, dict) else {
            "last_course": "",
            "last_files": [],
            "recent_turns": [],
            "conversation_id": "",
            "last_reply": "",
            "last_media_files": [],
        }


def _update_chat_memory(
    chat_key: Any,
    *,
    course: str = "",
    clear_course: bool = False,
    files: Optional[Sequence[str]] = None,
    user_text: str = "",
    inbox_token: Optional[str] = None,
    inbox_file_name: Optional[str] = None,
    conversation_id: Optional[str] = None,
    last_reply: Optional[str] = None,
    last_media_files: Optional[Sequence[str]] = None,
) -> None:
    k = str(chat_key or "default")
    with _CHAT_MEMORY_LOCK:
        cur = _CHAT_MEMORY.get(k)
        if not isinstance(cur, dict):
            cur = {
                "last_course": "",
                "last_files": [],
                "recent_turns": [],
                "last_inbox_token": "",
                "last_inbox_name": "",
                "conversation_id": "",
                "last_reply": "",
                "last_media_files": [],
            }
        if clear_course:
            cur["last_course"] = ""
        elif course:
            cur["last_course"] = course
        if files:
            cur["last_files"] = list(files)[:5]
        if inbox_token is not None:
            cur["last_inbox_token"] = inbox_token
        if inbox_file_name is not None:
            cur["last_inbox_name"] = inbox_file_name
        if conversation_id is not None:
            cur["conversation_id"] = conversation_id
        if last_reply is not None:
            cur["last_reply"] = str(last_reply)[:6000]
        if last_media_files is not None:
            cur["last_media_files"] = list(last_media_files)[:6]
        if user_text and user_text.strip():
            turns = list(cur.get("recent_turns") or [])
            turns.append(user_text.strip()[:300])
            cur["recent_turns"] = turns[-4:]
        _CHAT_MEMORY[k] = cur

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
    "audit": "audit",
    "au": "audit",
    "pack": "pack",
    "pk": "pack",
    "inbox": "inbox",
    "ib": "inbox",
    "dispatch": "dispatch",
    "dp": "dispatch",
    "stale": "stale",
    "sl": "stale",
    "queue": "queue",
    "qu": "queue",
    "sys": "sys",
    "sy": "sys",
    "file_send": "file_send",
    "fs": "file_send",
    "model": "model",
    "md": "model",
    "dev": "dev",
    "dv": "dev",
    "usage": "usage",
    "us": "usage",
}
_KIND_SHORT = {
    "staging": "s",
    "review": "r",
    "quarantine": "q",
    "tikz": "t",
    "excel": "x",
    "git": "g",
    "audit": "au",
    "pack": "pk",
    "inbox": "ib",
    "dispatch": "dp",
    "stale": "sl",
    "queue": "qu",
    "sys": "sy",
    "file_send": "fs",
    "model": "md",
    "dev": "dv",
    "usage": "us",
}
_ACTION_SHORT = {
    "approve": "ok",
    "change_course": "crs",
    "change_type": "cty",
    "set_type": "sty",
    "set_course": "sc",
    "retry": "ret",
    "reject": "rej",
    "revert": "rev",
    "add": "ad",
    "run": "rn",
    "run_model": "rm",
    "build": "bd",
    "cancel": "cn",
    "course": "cr",
    "type": "tp",
    "urgent": "ug",
    "auto": "at",
    "agent": "ag",
    "remove": "rmv",
    "stop": "stp",
    "download": "dl",
    "set": "st",
    "reply": "rp",
    "switch": "sw",
    "close": "cl",
    "list": "ls",
    "refresh": "rf",
    "system": "sys",
}

CHAT_MODEL_PRESETS = (
    ("h_med", "gemini-helium-medium", "⚡ Helium Medium (Hızlı)"),
    ("h_high", "gemini-helium-high", "🧠 Helium High (Dengeli)"),
    ("n_med", "gemini-4-neon-medium", "🔬 Neon Medium (Derin Çözüm)"),
    # Claude models run only through Claude Code (claude.exe); they share the project quota.
    ("cc_s", "claude:sonnet:high", "🟣 Sonnet 5.5 High (Claude Code)"),
    ("cc_o", "claude:opus:medium", "🟣 Opus 5.5 Medium (Claude Code)"),
)
_CHAT_MODEL_BY_KEY = {k: (m, lbl) for k, m, lbl in CHAT_MODEL_PRESETS}
_CHAT_MODEL_LABEL_BY_ID = {m: lbl for _, m, lbl in CHAT_MODEL_PRESETS}


def _get_selected_chat_model(state_dir: Optional[Union[str, Path]], fallback_default: str = "gemini-helium-medium") -> str:
    if state_dir is not None:
        cfg_file = Path(str(state_dir)).resolve() / "telegram-chat-model.json"
        data = _read_json_safe(cfg_file, {})
        if isinstance(data, dict):
            m = str(data.get("model") or "").strip()
            if m:
                return m
    return fallback_default


def _set_selected_chat_model(state_dir: Optional[Union[str, Path]], model_id: str) -> None:
    if state_dir is not None:
        cfg_file = Path(str(state_dir)).resolve() / "telegram-chat-model.json"
        _write_json_atomic(
            cfg_file,
            {
                "model": model_id,
                "label": _CHAT_MODEL_LABEL_BY_ID.get(model_id, model_id),
                "updatedAt": datetime.now().astimezone().isoformat(timespec="seconds"),
            },
        )


def _match_model_preset_query(query: str) -> Optional[Tuple[str, str]]:
    q = str(query or "").strip().lower()
    if not q:
        return None
    if q in _CHAT_MODEL_BY_KEY:
        return _CHAT_MODEL_BY_KEY[q]
    for _, mid, lbl in CHAT_MODEL_PRESETS:
        if q == mid.lower():
            return mid, lbl
    if "neon" in q:
        return _CHAT_MODEL_BY_KEY["n_med"]
    via_cc = ("claude code" in q) or ("claude.exe" in q) or q.startswith("claude:") or ("cc" in q.split())
    if "opus" in q:
        return _CHAT_MODEL_BY_KEY["cc_o" if via_cc else "o_med"]
    if "sonnet" in q:
        return _CHAT_MODEL_BY_KEY["cc_s" if via_cc else "s_high"]
    if ("helium" in q or "hydrogen" in q) and ("high" in q or "yüksek" in q or "yuksek" in q):
        return _CHAT_MODEL_BY_KEY["h_high"]
    if "helium" in q or "hydrogen" in q or "hızlı" in q or "hizli" in q or "default" in q or "varsay" in q:
        return _CHAT_MODEL_BY_KEY["h_med"]
    return None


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
    model: str = "",
    skill: str = "",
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
        "Model": str(model or "").strip(),
        "Skill": str(skill or "").strip(),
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


def _session_provider(session: Dict[str, Any]) -> str:
    """Which CLI ran a session record: the recorded Provider, else the model spec.
    Only `claude:<model>` runs on Claude Code; `claude-opus-...` style ids are agy's Claude models."""
    prov = str(session.get("Provider") or "").strip().lower()
    if prov in ("claude", "agy"):
        return prov
    return _parse_model_spec(str(session.get("Model") or ""))[0]


def _resume_hint(session: Dict[str, Any]) -> str:
    """Resume command for a session record, by engine (Claude Code or agy)."""
    cid = str(session.get("ConversationId") or "").strip()
    if not cid:
        return ""
    if _session_provider(session) == "claude":
        return f"claude --resume {cid}"
    return f"agy --conversation {cid}"


def _short_target(session: Dict[str, Any], limit: int = 90) -> str:
    t = str(session.get("Target") or "Bilinmiyor").strip().splitlines()[0].strip()
    return t if len(t) <= limit else t[: limit - 1] + "…"


def _engine_icon(session: Dict[str, Any]) -> str:
    return "🟣" if _session_provider(session) == "claude" else "🔷"


def _count_claude_jobs(timeout: int = 6) -> Optional[int]:
    """Number of headless `claude.exe -p` agent jobs (ignores 0-token /usage probes)."""
    if os.name != "nt":
        return None
    ps = (
        "@(Get-CimInstance Win32_Process -Filter \"name='claude.exe'\" | "
        "Where-Object { $_.CommandLine -match ' -p ' -and $_.CommandLine -notmatch '/usage' }).Count"
    )
    try:
        cp = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
            capture_output=True, text=True, timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return int((cp.stdout or "").strip().splitlines()[-1])
    except Exception:
        return None


def _claude_side_status(state_p: Optional[Path], ws_p: Optional[Path]) -> Dict[str, Any]:
    """0-token Claude Code side of /durum: jobs, rate-limit pause, scheduler quota read, project phases."""
    out: Dict[str, Any] = {"jobs": _count_claude_jobs(), "pause_until": "", "quota_line": "", "last_action": "", "projects": []}
    if state_p is not None:
        pause = _read_json_safe(state_p / ".claude-quota-pause.json", {})
        if isinstance(pause, dict) and pause.get("retry_after"):
            try:
                until = datetime.fromisoformat(str(pause["retry_after"]))
                if until > datetime.now(until.tzinfo or None):
                    out["pause_until"] = until.strftime("%H:%M")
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


def _format_wake_prefix(msg_dt: Optional[datetime]) -> str:
    if msg_dt is None:
        return "☀️ Bilgisayar uyandı; bekleyen komutunuz işlendi.\n\n"
    try:
        local_dt = msg_dt.astimezone() if msg_dt.tzinfo is not None else msg_dt
        hhmm = local_dt.strftime("%H:%M")
    except Exception:
        hhmm = "??:??"
    return f"☀️ Bilgisayar uyandı; saat {hhmm}'te gönderdiğiniz komut işlendi.\n\n"


def _register_stale_action(action_spec: Dict[str, Any]) -> Tuple[str, List[List[Dict[str, str]]]]:
    token = uuid.uuid4().hex[:10]
    with _STALE_ACTION_LOCK:
        if len(_STALE_ACTION_MAP) >= 128:
            oldest = next(iter(_STALE_ACTION_MAP))
            _STALE_ACTION_MAP.pop(oldest, None)
        _STALE_ACTION_MAP[token] = dict(action_spec)
    buttons = [
        [
            {"text": "🔄 Şimdi Çalıştır", "callback_data": f"sl:rn:{token}"},
            {"text": "❌ İptal", "callback_data": f"sl:cn:{token}"},
        ]
    ]
    return token, buttons


_USAGE_QUERY_EXACT_RE = re.compile(
    r"^\s*(?:kota|kotam|limitim|limitlerim|usage|agy\s+usage)\s*\??\s*$",
    re.IGNORECASE,
)
_USAGE_QUERY_CONTEXT_RE = re.compile(
    r"(?:"
    r"(?:haftal[ıi]k|5\s*saat(?:lik)?|be[şs]\s*saat(?:lik)?|agy|model|hesap|token)\s+(?:limit|kota)"
    r"|(?:limit|kota)(?:[ıi]?m[ıi]?|lar[ıi]m[ıi]?|lerim[ıi]?)?\s+(?:ne\s*durumda|ne\s*kadar|ka[çc]|g[oö]ster|nedir|kald[ıi]|reset|yenilen)"
    r"|kalan\s+(?:limit|kota)"
    r"|\b(?:agy\s+usage|kota\s+durumu|kota\s+g[oö]ster|limit\s+durumu|limitleri\s+g[oö]ster)\b"
    r")",
    re.IGNORECASE,
)


def is_usage_query(text: str) -> bool:
    """Detect natural-language quota/usage questions without catching math/engineering 'limit' queries."""
    s = str(text or "").strip()
    if not s or len(s) > 90:
        return False
    return bool(_USAGE_QUERY_EXACT_RE.match(s) or _USAGE_QUERY_CONTEXT_RE.search(s))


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
                    if now_local < until_dt.astimezone(now_local.tzinfo):
                        result["paused"] = True
                        result["pause_until"] = until_dt.astimezone(now_local.tzinfo).strftime("%H:%M")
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


# agy models first; the trailing Claude Code model is a gated backup (_claude_backup_gate).
_DEV_FALLBACK_MODELS = ("gemini-4-neon-medium", "gemini-helium-high", "claude:sonnet:high")


def _dev_model_chain(selected: str) -> List[str]:
    sel = str(selected or "").strip() or "gemini-4-neon-medium"
    if any(k in sel.lower() for k in ("helium", "hydrogen")):
        sel = "gemini-4-neon-medium"
    return [sel] + [m for m in _DEV_FALLBACK_MODELS if m != sel]


def _dev_turn_chain(state_p: Optional[Path], sess: Optional[Dict[str, Any]], fallback: str = "") -> List[str]:
    """Model chain for a dev-session turn: the user's current /model choice wins over the
    model stored on the session (TG-027); the stored model is used only when nothing is selected."""
    selected = ""
    if state_p is not None:
        try:
            selected = str(_get_selected_chat_model(state_p, fallback_default="") or "").strip()
        except Exception:
            selected = ""
    stored = str((sess or {}).get("model") or "").strip()
    return _dev_model_chain(selected or stored or fallback)


# Plain (non-reply) messages go to the pinned dev session only while it is fresh (TG-027).
_DEV_SESSION_IMPLICIT_MAX_IDLE_SEC = 6 * 3600


def _dev_session_is_fresh(sess: Optional[Dict[str, Any]]) -> bool:
    if not isinstance(sess, dict):
        return False
    raw = str(sess.get("updated_at") or sess.get("created_at") or "").strip()
    try:
        ts = datetime.fromisoformat(raw)
    except Exception:
        return False
    if ts.tzinfo is None:
        ts = ts.astimezone()
    return (datetime.now().astimezone() - ts).total_seconds() <= _DEV_SESSION_IMPLICIT_MAX_IDLE_SEC


def _start_dev_session(
    state_p: Path,
    ws_p: Path,
    chat_key: Any,
    req_text: str,
    *,
    kind: str = "gelistir",
    agy_exe_cfg: str = "auto",
    runner: Optional[Callable[[List[str]], Tuple[int, str, str]]] = None,
) -> Dict[str, Any]:
    """Open a pinned dev/maintenance session (no course) and run its first turn."""
    chain = _dev_model_chain(_get_selected_chat_model(state_p, fallback_default="gemini-4-neon-medium"))
    sess = dev_sessions.create_session(
        state_p,
        chat_id=chat_key,
        title=req_text,
        model=chain[0],
        kind=kind,
        pin=True,
    )
    res_dev = dev_sessions.run_dev_turn(
        state_dir=state_p,
        workspace_root=ws_p,
        engine_root=CORE_ROOT,
        session_id=sess["session_id"],
        user_message=req_text,
        model_chain=chain,
        agy_exe_cfg=agy_exe_cfg,
        run_chain_fn=_run_light_model_chain,
        runner=runner,
        timeout=900,
    )
    return _with_model_fallback_note(res_dev, chain[0])


def _build_system_task_card(user_text: str, *, chat_key: Any, reason_note: str = "") -> Dict[str, Any]:
    """Approval card for automation-system work: dev session without a course, or re-route as a course job."""
    token = uuid.uuid4().hex[:10]
    kind = _dev_session_kind(user_text)
    spec = {
        "course": "",
        "skill": "",
        "model": "",
        "targetFiles": [],
        "prompt": user_text.strip(),
        "userText": user_text.strip(),
        "devKind": kind,
        "notifyTelegram": True,
        "source": "telegram",
    }
    with _PENDING_DISPATCH_LOCK:
        if len(_PENDING_DISPATCH_MAP) >= 128:
            _PENDING_DISPATCH_MAP.pop(next(iter(_PENDING_DISPATCH_MAP)), None)
        _PENDING_DISPATCH_MAP[token] = spec
    title = "Bakım" if kind == "bakim" else "Geliştirme"
    text = (
        f"🛠️ Sistem {title} Görevi Algılandı (ders yok):\n"
        f"• Görev: {user_text.strip()[:280]}\n"
        "• Kapsam: otomasyon sistemi (bot, izleyici, zamanlayıcı, panel); ders klasörüne iş açılmaz.\n"
        f"• Beceriler: akademik-izleyici-bakim / telegram-bot-bakim{reason_note}\n\n"
        f"Onaylarsanız /{kind} oturumu açılır (tam yetkili, sonuç buraya gelir). Bu aslında bir ders işiyse '📂 Ders Görevi' seçin."
    )
    buttons = [
        [{"text": f"🛠️ {title} Oturumu Başlat", "callback_data": f"dp:sys:{token}"}],
        [
            {"text": "📂 Ders Görevi", "callback_data": f"dp:crs:{token}"},
            {"text": "❌ İptal", "callback_data": f"dp:cn:{token}"},
        ],
    ]
    _update_chat_memory(chat_key, user_text=user_text.strip())
    return {
        "ok": True,
        "mode": "system_task_proposal",
        "intent": "system_task",
        "requires_approval": True,
        "dispatch_token": token,
        "spec": spec,
        "buttons": buttons,
        "text": text,
        "message": text,
    }


def handle_command(
    command: str,
    *,
    user_id: Any,
    allowed_user_id_raw: Any,
    args: Optional[Sequence[str]] = None,
    reply_to_text: Optional[str] = None,
    msg_dt: Optional[datetime] = None,
    now_dt: Optional[datetime] = None,
    stale_minutes: Union[int, float] = DEFAULT_STALE_MINUTES,
    dashboard_url: Optional[str] = None,
    state_dir: Optional[Union[str, Path]] = None,
    workspace_root: Optional[Union[str, Path]] = None,
    chat_id: Any = None,
    timeout: int = 8,
) -> Optional[Dict[str, Any]]:
    """Handle Tier 1 (0-token) slash commands with auth & smart hibernate stale guard."""
    if not is_authorized_user(user_id, allowed_user_id_raw):
        _log_unauthorized(f"command:{command}", user_id, chat_id=chat_id)
        return None

    cmd_clean = str(command or "").strip().lstrip("/")
    if "@" in cmd_clean:
        cmd_clean = cmd_clean.split("@", 1)[0]
    cmd_clean = cmd_clean.lower()

    was_delayed = is_stale_command(
        msg_dt, now_dt=now_dt, stale_minutes=stale_minutes, kind="command"
    )
    wake_prefix = ""
    if was_delayed:
        if cmd_clean in EXEMPT_STALE_COMMANDS:
            wake_prefix = _format_wake_prefix(msg_dt)
        else:
            logger.info("Deferred stale action command '/%s' with retry buttons (stale_minutes=%s)", cmd_clean, stale_minutes)
            token, buttons = _register_stale_action(
                {
                    "type": "command",
                    "command": cmd_clean,
                    "args": list(args or []),
                    "user_id": user_id,
                    "dashboard_url": dashboard_url,
                    "state_dir": str(state_dir) if state_dir else None,
                    "workspace_root": str(workspace_root) if workspace_root else None,
                }
            )
            msg = (
                f"⏳ '/{cmd_clean}' eylem komutu bilgisayar uykudayken gelmiş (>{stale_minutes} dk).\n"
                "Güvenlik gereği otomatik çalıştırılmadı. Şimdi çalıştırmak ister misiniz?"
            )
            return {
                "ok": False,
                "stale": True,
                "skipped": True,
                "stale_token": token,
                "command": cmd_clean,
                "tokens_used": 0,
                "buttons": buttons,
                "text": msg,
                "message": msg,
            }

    base_url = _normalize_dashboard_url(dashboard_url)
    state_p = Path(state_dir).resolve() if state_dir is not None else None
    ws_p = Path(workspace_root).resolve() if workspace_root is not None else None
    arg_list = [str(a).strip() for a in (args or []) if str(a).strip()]

    if cmd_clean in ("start", "help"):
        help_text = wake_prefix + COMMAND_CATALOG_TEXT
        return {
            "ok": True,
            "command": cmd_clean,
            "source": "local",
            "tokens_used": 0,
            "text": help_text,
            "message": help_text,
        }

    if cmd_clean in ("kota", "usage", "limit"):
        return _handle_usage_command(state_dir=state_p, now_dt=now_dt, wake_prefix=wake_prefix)

    if cmd_clean == "model":
        arg_text = " ".join(arg_list).strip()
        if arg_text:
            matched = _match_model_preset_query(arg_text)
            if matched:
                mid, lbl = matched
                _set_selected_chat_model(state_p, mid)
                return _build_model_picker_response(
                    state_p,
                    wake_prefix=wake_prefix,
                    status_note=f"✅ Model değiştirildi: {lbl}",
                )
            return _build_model_picker_response(
                state_p,
                wake_prefix=wake_prefix,
                status_note=f"⚠️ '{arg_text}' tanınmadı. Aşağıdan bir model seçin:",
            )
        return _build_model_picker_response(state_p, wake_prefix=wake_prefix)

    if cmd_clean == "oturumlar":
        return _build_dev_sessions_list_response(state_p, chat_id or user_id, wake_prefix=wake_prefix)

    if cmd_clean == "bitir":
        chat_k = chat_id or user_id
        closed_dev = dev_sessions.close_session(state_p, chat_k) if state_p else None
        closed_agent = dev_sessions.clear_active_agent_session(state_p, chat_k) if state_p else None
        closed_parts: List[str] = []
        if closed_dev:
            closed_parts.append(
                f"Geliştirme oturumu kapatıldı: [{closed_dev['session_id']}] {closed_dev.get('title', '')}"
            )
        if closed_agent:
            ag_cid = str(closed_agent.get("conversation_id") or "")[:8]
            ag_tgt = str(closed_agent.get("target") or "").strip()[:60]
            closed_parts.append(
                f"Ajan oturumu kapatıldı: [{ag_cid}] {ag_tgt}".strip()
            )
        if closed_parts:
            msg_txt = (
                f"{wake_prefix}✅ " + "\n✅ ".join(closed_parts) + "\n"
                "Normal ders asistanı moduna dönüldü."
            )
        else:
            msg_txt = f"{wake_prefix}ℹ️ Şu an aktif/sabitlenmiş bir geliştirme veya ajan oturumu yok."
        return {
            "ok": True,
            "command": "bitir",
            "tokens_used": 0,
            "text": msg_txt,
            "message": msg_txt,
        }

    if cmd_clean in ("gelistir", "bakim"):
        req_text = " ".join(arg_list).strip()
        if not req_text:
            return _build_dev_sessions_list_response(
                state_p,
                chat_id or user_id,
                wake_prefix=wake_prefix,
                header_note=f"🛠️ Kullanım: /{cmd_clean} <bakım veya geliştirme talebiniz>",
            )
        if state_p is None or ws_p is None:
            return {
                "ok": False,
                "command": cmd_clean,
                "text": "⚠️ Çalışma alanı veya state dizini bulunamadı.",
                "message": "State dir missing.",
            }
        res_dev = _start_dev_session(state_p, ws_p, chat_id or user_id, req_text, kind=cmd_clean)
        if wake_prefix and res_dev.get("text"):
            res_dev["text"] = wake_prefix + res_dev["text"]
        return res_dev

    if cmd_clean in ("iptal", "durdur"):
        return _build_cancel_menu(
            query_hint=" ".join(arg_list).strip(),
            user_id=user_id,
            chat_id=chat_id,
            dashboard_url=base_url,
            state_dir=state_p,
            workspace_root=ws_p,
            wake_prefix=wake_prefix,
            timeout=timeout,
        )

    if cmd_clean in ("temizle", "sifirla", "reset"):
        _clear_chat_memory(chat_id or user_id)
        clean_text = (
            "🧹 Sohbet geçmişi ve bot bağlam hafızası temizlendi.\n\n"
            + COMMAND_CATALOG_TEXT
        )
        return {
            "ok": True,
            "command": cmd_clean,
            "source": "local",
            "tokens_used": 0,
            "clear_chat": True,
            "text": clean_text,
            "message": clean_text,
        }

    if cmd_clean in ("ajan", "devret"):
        task_parts: List[str] = []
        arg_text = " ".join(arg_list).strip()
        if arg_text:
            task_parts.append(arg_text)
        if reply_to_text and str(reply_to_text).strip():
            task_parts.append(f"Yanıtlanan bağlam:\n{str(reply_to_text).strip()[:1200]}")
        full_task = "\n\n".join(task_parts).strip()
        if not full_task:
            usage = (
                "🤖 Ajan Görev Devri Kullanımı:\n"
                "• `/ajan <görev açıklaması>` (veya `/devret <görev>`)\n"
                "• Örnek: `/ajan <DERS> MT2 paketini syllabus ile karşılaştır`\n"
                "• İpucu: Önceki bir mesajı yanıtlayarak (Reply) sadece `/ajan` da yazabilirsiniz."
            )
            return {
                "ok": False,
                "command": cmd_clean,
                "tokens_used": 0,
                "text": usage,
                "message": usage,
            }
        courses = _fetch_courses(base_url, timeout=4) or _profile_courses()
        card = _build_agent_dispatch_card(
            full_task,
            courses=courses,
            dashboard_url=base_url,
            workspace_root=ws_p,
            chat_key=chat_id or user_id,
        )
        card["command"] = cmd_clean
        card["tokens_used"] = 0
        if wake_prefix:
            card["text"] = wake_prefix + card["text"]
        return card

    if cmd_clean == "ara":
        query_str = " ".join(arg_list).strip()
        if not query_str:
            usage = "🔍 Kullanım: `/ara <sorgu>` (ör. `/ara ileri yerine koyma` veya `/ara Rankine`)"
            return {"ok": False, "command": cmd_clean, "tokens_used": 0, "text": usage, "message": usage}
        qs = urllib.parse.urlencode({"q": query_str, "top": 5})
        ok, _code, data, err = _http_json("GET", f"{base_url}/api/search?{qs}", timeout=timeout)
        hits: List[Dict[str, Any]] = []
        source_lbl = "dashboard"
        if ok and isinstance(data, dict):
            hits = data.get("results") or data.get("hits") or data.get("items") or []
        elif ws_p is not None:
            source_lbl = "local_fallback"
            hits = _local_search_workspace_files(ws_p, query_str, limit=5)

        if not hits:
            txt = wake_prefix + f"🔍 '{query_str}' için notlarda eşleşme bulunamadı."
            return {"ok": True, "command": cmd_clean, "source": source_lbl, "tokens_used": 0, "data": {"results": []}, "text": txt, "message": txt}

        lines = [f"{wake_prefix}🔍 FTS5 Arama Sonuçları: \"{query_str}\" ({len(hits)} sonuç)"]
        for idx, h in enumerate(hits[:5], start=1):
            if not isinstance(h, dict):
                continue
            fname = str(h.get("fileName") or h.get("title") or h.get("relPath") or h.get("path") or "?").strip()
            course = str(h.get("course") or "").strip()
            snippet = str(h.get("snippet") or h.get("excerpt") or h.get("content") or "").strip()
            snippet = re.sub(r"<[^>]+>", "", snippet)
            snippet = re.sub(r"\s+", " ", snippet)[:220]
            c_tag = f"[{course}] " if course else ""
            lines.append(f"\n{idx}. {c_tag}{fname}\n   {snippet}")
        txt = "\n".join(lines)
        return {"ok": True, "command": cmd_clean, "source": source_lbl, "tokens_used": 0, "data": {"results": hits[:5]}, "text": txt, "message": txt}

    if cmd_clean == "takvim":
        ok, _code, data, _err = _http_json("GET", f"{base_url}/api/deadlines", timeout=timeout)
        items: List[Dict[str, Any]] = []
        source_lbl = "dashboard"
        if ok and isinstance(data, dict):
            items = data.get("deadlines") or data.get("items") or []
        elif state_p is not None:
            source_lbl = "local_fallback"
            raw_dl = _read_json_safe(state_p / "deadlines.json", [])
            if isinstance(raw_dl, dict):
                items = raw_dl.get("deadlines") or raw_dl.get("items") or []
            elif isinstance(raw_dl, list):
                items = raw_dl

        if not items:
            txt = wake_prefix + "📅 Yaklaşan teslim kaydı bulunamadı."
            return {"ok": True, "command": cmd_clean, "source": source_lbl, "tokens_used": 0, "data": {"deadlines": []}, "text": txt, "message": txt}

        lines = [f"{wake_prefix}📅 Yaklaşan Teslimler ({len(items)} kayıt):"]
        for it in items[:10]:
            if not isinstance(it, dict):
                continue
            c = str(it.get("course") or "Genel").strip()
            title = str(it.get("title") or it.get("name") or "?").strip()
            due = str(it.get("due") or it.get("dueDate") or it.get("date") or "?").strip()
            status = str(it.get("status") or "").strip()
            st_tag = f" ({status})" if status else ""
            lines.append(f"• [{c}] {title} — {due}{st_tag}")
        txt = "\n".join(lines)
        return {"ok": True, "command": cmd_clean, "source": source_lbl, "tokens_used": 0, "data": {"deadlines": items[:10]}, "text": txt, "message": txt}

    if cmd_clean == "paket":
        course_arg = arg_list[0] if arg_list else ""
        qs = urllib.parse.urlencode({"course": course_arg}) if course_arg else ""
        url = f"{base_url}/api/exam-packs" + (f"?{qs}" if qs else "")
        ok, _code, data, _err = _http_json("GET", url, timeout=timeout)
        packs: List[Dict[str, Any]] = []
        if ok and isinstance(data, dict):
            packs = data.get("packs") or []
        if not packs:
            txt = wake_prefix + (
                f"📦 {course_arg or 'Tüm dersler'} için mevcut sınav paketi planı bulunamadı."
            )
            return {"ok": True, "command": cmd_clean, "tokens_used": 0, "data": {"packs": []}, "text": txt, "message": txt}

        lines = [f"{wake_prefix}📦 Sınav Paketleri ({len(packs)} plan):"]
        buttons: List[List[Dict[str, str]]] = []
        for idx, pk in enumerate(packs[:6], start=1):
            c = str(pk.get("course") or "?")
            name = str(pk.get("name") or "?")
            plan_rel = str(pk.get("planRelPath") or "")
            chk = pk.get("checkedSections", 0)
            has_pdf = "✅ PDF Hazır" if pk.get("hasPdf") else "⏳ Derlenmemiş"
            lines.append(f"{idx}. [{c}] {name} (✓ {chk} bölüm, {has_pdf})")
            if plan_rel:
                buttons.append(
                    [
                        {
                            "text": f"🔨 Derle & Gönder: {c} / {name[:24]}",
                            "callback_data": _encode_callback_data("pack", "build", plan_rel),
                        }
                    ]
                )
        txt = "\n".join(lines)
        return {
            "ok": True,
            "command": cmd_clean,
            "source": "dashboard",
            "tokens_used": 0,
            "data": {"packs": packs[:6]},
            "buttons": buttons or None,
            "text": txt,
            "message": txt,
        }

    if cmd_clean == "denetim":
        course_arg = arg_list[0] if arg_list else ""
        params: Dict[str, str] = {"status": "unaudited"}
        if course_arg:
            params["course"] = course_arg
        qs = urllib.parse.urlencode(params)
        ok, _code, data, _err = _http_json("GET", f"{base_url}/api/audit/files?{qs}", timeout=timeout)
        if not ok or not isinstance(data, dict):
            txt = wake_prefix + "⚠️ Denetim listesi alınamadı (Dashboard paneli çevrimdışı olabilir)."
            return {"ok": False, "command": cmd_clean, "tokens_used": 0, "text": txt, "message": txt}

        summary = data.get("summary") or {}
        files = data.get("files") or []
        lines = [
            f"{wake_prefix}🔍 Gece Denetimi (DailyAudit) Özeti:",
            f"• Toplam: {summary.get('total', 0)} | ✅ Denetlendi: {summary.get('audited', 0)} | ⏳ Bekliyor: {summary.get('pending', 0)} | 🔄 Değişti: {summary.get('modified', 0)} | 🌙 Geceye Seçili: {summary.get('forced', 0)}",
        ]
        buttons = []
        if files:
            lines.append("\nDenetlenmemiş / Değişmiş Dosyalar (ilk 5):")
            for f in files[:5]:
                rel = str(f.get("relPath") or "")
                fname = str(f.get("fileName") or rel)
                c = str(f.get("course") or "")
                st = "🔄 Değişti" if f.get("status") == "modified_needs_reaudit" else "⏳ Bekliyor"
                force_tag = " [🌙 Seçili]" if f.get("forceNextAudit") else ""
                lines.append(f"• [{c}] {fname} ({st}){force_tag}")
                if rel:
                    buttons.append(
                        [
                            {
                                "text": f"🌙 Geceye Ekle: {fname[:26]}",
                                "callback_data": _encode_callback_data("audit", "add", rel),
                            },
                            {
                                "text": "▶️ Şimdi Denetle",
                                "callback_data": _encode_callback_data("audit", "run", rel),
                            },
                        ]
                    )
        else:
            lines.append("\n✅ Denetlenmemiş veya değişmiş dosya bulunmuyor.")
        txt = "\n".join(lines)
        return {
            "ok": True,
            "command": cmd_clean,
            "source": "dashboard",
            "tokens_used": 0,
            "data": data,
            "buttons": buttons or None,
            "text": txt,
            "message": txt,
        }

    if cmd_clean == "geri_al":
        ok, _code, data, _err = _http_json("GET", f"{base_url}/api/git/log?limit=5", timeout=timeout)
        commits: List[Dict[str, Any]] = []
        if ok and isinstance(data, dict):
            commits = data.get("commits") or data.get("items") or []
        if not commits:
            txt = wake_prefix + "🕰️ Git snapshot geçmişi bulunamadı veya panel çevrimdışı."
            return {"ok": False, "command": cmd_clean, "tokens_used": 0, "text": txt, "message": txt}

        lines = [f"{wake_prefix}🕰️ Son 5 Git Snapshot Oturumu (Tek Tıkla Geri Al):"]
        buttons = []
        for idx, cm in enumerate(commits[:5], start=1):
            if not isinstance(cm, dict):
                continue
            chash = str(cm.get("hash") or cm.get("shortHash") or "").strip()
            short_h = chash[:8]
            msg_c = str(cm.get("message") or cm.get("subject") or "?").strip()
            dt_c = str(cm.get("date") or cm.get("relativeDate") or "").strip()
            lines.append(f"{idx}. `{short_h}` — {msg_c[:70]}" + (f" ({dt_c})" if dt_c else ""))
            if chash:
                buttons.append(
                    [
                        {
                            "text": f"↩️ Geri Al ({short_h}): {msg_c[:26]}",
                            "callback_data": _encode_callback_data("git", "revert", chash),
                        }
                    ]
                )
        txt = "\n".join(lines)
        return {
            "ok": True,
            "command": cmd_clean,
            "source": "dashboard",
            "tokens_used": 0,
            "data": {"commits": commits[:5]},
            "buttons": buttons or None,
            "text": txt,
            "message": txt,
        }

    if cmd_clean in ("durum", "status"):
        ok, _code, data, _err = _http_json("GET", f"{base_url}/api/status", timeout=timeout)
        if ok and isinstance(data, dict):
            data["claude"] = _claude_side_status(state_p, ws_p)
            data["agyUsage"] = fetch_agy_usage()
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
                "claude": _claude_side_status(state_p, ws_p),
                "agyUsage": fetch_agy_usage(),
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
    if action in ("set_course", "set_type") and len(parts) == 4:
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

    if norm_kind == "review":
        rows = build_approval_buttons("staging", clean_id)
        for row in rows:
            for btn in row:
                btn["callback_data"] = _encode_callback_data("review", _decode_callback_data(btn["callback_data"])[1], clean_id)
        rows.insert(1, [{
            "text": "🏷️ Türü Seç",
            "callback_data": _encode_callback_data("review", "change_type", clean_id),
        }])
        return rows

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


_STATUS_CACHE: Dict[str, Any] = {}
_STATUS_CACHE_LOCK = threading.Lock()
_STATUS_CACHE_TTL = 20.0


def _get_status_cached(base_url: str, timeout: int) -> Tuple[bool, Any]:
    """One `/api/status` fetch shared by course lookup and the health snapshot (20 s TTL).

    A chat message used to fetch the ~70 KB payload twice before the model even started.
    """
    now = time.time()
    with _STATUS_CACHE_LOCK:
        hit = _STATUS_CACHE.get(base_url)
        if hit and now - hit[0] < _STATUS_CACHE_TTL:
            return True, hit[1]
    ok, _code, data, _err = _http_json("GET", f"{base_url}/api/status", timeout=timeout)
    if ok and isinstance(data, dict):
        with _STATUS_CACHE_LOCK:
            _STATUS_CACHE[base_url] = (time.time(), data)
    return ok, data


def _fetch_courses(base_url: str, timeout: int) -> List[str]:
    ok, data = _get_status_cached(base_url, timeout)
    if ok and isinstance(data, dict) and isinstance(data.get("courses"), list):
        return [str(c).strip() for c in data["courses"] if str(c).strip()]
    return []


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


def handle_callback(
    callback_data: str,
    *,
    user_id: Any,
    allowed_user_id_raw: Any,
    dashboard_url: Optional[str] = None,
    state_dir: Optional[Union[str, Path]] = None,
    workspace_root: Optional[Union[str, Path]] = None,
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
        if action == "change_type":
            tur_etiket = (
                ("Odev", "📝 Ödev"), ("DersNotu", "📘 Ders notu"), ("ProjeBelgesi", "📁 Proje belgesi"),
                ("Feedback", "💬 Feedback"), ("Cozum", "✅ Çözüm"), ("Diger", "🗑️ Diğer"),
            )
            buttons_t: List[List[Dict[str, str]]] = []
            for tur_kod, tur_lbl in tur_etiket:
                cb_str = f"r:sty:{tur_kod}:{item_id}"
                if len(cb_str.encode("utf-8")) > 64:
                    ref_token = "ref_" + hashlib.sha1(item_id.encode("utf-8")).hexdigest()[:12]
                    with _CALLBACK_REF_LOCK:
                        _CALLBACK_REF_MAP[ref_token] = item_id
                    cb_str = f"r:sty:{tur_kod}:{ref_token}"
                buttons_t.append([{"text": tur_lbl, "callback_data": cb_str}])
            msg = f"🏷️ '{item_id}' hangi tür dosya? (Karar kaydedilir; benzer adlı dosyalar bir daha sorulmaz.)"
            return {
                "ok": True,
                "kind": kind,
                "action": action,
                "item_id": item_id,
                "buttons": buttons_t,
                "text": msg,
                "message": msg,
            }
        if action == "set_type":
            chosen_type = str(cb_course or "").strip()
            real_course = _lookup_review_course(base_url, item_id, timeout)
            endpoint = "/api/review/approve"
            payload = {"action": "approve", "fileName": item_id, "tur": chosen_type}
            if real_course:
                payload["course"] = real_course
        elif action == "change_course":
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
        elif action == "retry":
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
    elif kind == "audit":
        if action == "add":
            endpoint = "/api/audit/select"
            payload = {"files": [item_id], "force": True}
        elif action == "run":
            endpoint = "/api/audit/run-selected"
            payload = {"files": [item_id]}
        else:
            return {
                "ok": False,
                "kind": kind,
                "action": action,
                "text": f"⚠️ Desteklenmeyen denetim işlemi: {action}",
                "message": f"Unsupported audit action: {action}",
            }

    elif kind == "dev":
        if state_dir is None:
            return {"ok": False, "kind": kind, "action": action, "text": "⚠️ state_dir bulunamadı.", "message": "state_dir missing"}
        state_p_cb = Path(str(state_dir)).resolve()
        ws_p_cb = Path(str(workspace_root)).resolve() if workspace_root else CORE_ROOT
        chat_k_cb = chat_id or user_id
        if action == "list":
            return _build_dev_sessions_list_response(state_p_cb, chat_k_cb)
        if action == "refresh":
            return _build_dev_sessions_list_response(state_p_cb, chat_k_cb, edit_message=True)
        if action == "close":
            if item_id in ("_active", "_agent"):
                closed_dev = None if item_id == "_agent" else dev_sessions.close_session(state_p_cb, chat_k_cb)
                closed_ag = dev_sessions.clear_active_agent_session(state_p_cb, chat_k_cb)
                parts_c: List[str] = []
                if closed_dev:
                    parts_c.append(f"Geliştirme oturumu kapatıldı: [{closed_dev['session_id']}]")
                if closed_ag:
                    parts_c.append(f"Ajan oturumu kapatıldı: [{str(closed_ag.get('conversation_id') or '')[:8]}]")
                txt = (
                    "✅ " + "\n✅ ".join(parts_c) + "\nNormal ders asistanı moduna dönüldü."
                    if parts_c
                    else "ℹ️ Şu an aktif bir oturum yok."
                )
                return {"ok": True, "kind": kind, "action": action, "text": txt, "message": txt}
            closed = dev_sessions.close_session(state_p_cb, chat_k_cb, session_id=item_id)
            txt = (
                f"✅ Geliştirme oturumu kapatıldı: [{item_id}]\nNormal ders asistanı moduna dönüldü."
                if closed
                else f"ℹ️ Oturum zaten kapalı veya bulunamadı: [{item_id}]"
            )
            return {"ok": True, "kind": kind, "action": action, "text": txt, "message": txt}
        if action == "switch":
            sw = dev_sessions.set_active_session(state_p_cb, chat_k_cb, item_id)
            if not sw:
                return {"ok": False, "kind": kind, "action": action, "text": f"⚠️ Oturum bulunamadı: {item_id}", "message": "Not found"}
            reopened = bool(sw.get("_reopened"))
            hdr = (
                f"🔄 Kapalı geliştirme oturumu yeniden açıldı: [{sw['session_id']}]"
                if reopened
                else f"📌 Aktif geliştirme oturumu seçildi: [{sw['session_id']}]"
            )
            cid_short = str(sw.get("conversation_id") or "").strip()[:8]
            cid_note = f" | Konuşma: {cid_short}" if cid_short else ""
            txt = (
                f"{hdr}\n"
                f"Konu: {sw.get('title', '')}\n"
                f"Durum: {sw.get('status')} | Model: {sw.get('model')}{cid_note}\n\n"
                "Bundan sonra yazdığınız mesajlar doğrudan bu agy geliştirme konuşmasına devam edecek. Çıkmak için /bitir yazın."
            )
            return {
                "ok": True,
                "kind": kind,
                "action": action,
                "dev_session_id": sw["session_id"],
                "buttons": [
                    [
                        {"text": "✅ Oturumu Kapat (/bitir)", "callback_data": f"dv:cl:{sw['session_id']}"},
                        {"text": "📋 Oturumlar", "callback_data": "dv:ls:all"},
                    ]
                ],
                "text": txt,
                "message": "Geliştirme oturumu aktif edildi.",
            }
        if action == "agent":
            cid = str(item_id or "").strip()
            if not cid:
                return {"ok": False, "kind": kind, "action": action, "text": "⚠️ Geçersiz ajan oturumu ID'si.", "message": "Invalid cid"}
            meta = _lookup_session_metadata(state_p_cb, cid)
            ag = dev_sessions.set_active_agent_session(
                state_p_cb,
                chat_k_cb,
                conversation_id=cid,
                target=str(meta.get("Target") or "").strip(),
                model=str(meta.get("Model") or "").strip(),
                timestamp=str(meta.get("Timestamp") or "").strip(),
                source=str(meta.get("Source") or "").strip(),
            )
            tgt = ag.get("target") or "(Başlıksız ajan oturumu)"
            mdl = ag.get("model") or "varsayılan"
            ts = ag.get("timestamp") or ""
            ts_line = f" | Tarih: {ts}" if ts else ""
            txt = (
                f"🔄 Ajan oturumu yeniden aktif edildi: [{cid[:8]}]\n"
                f"Görev: {tgt}\n"
                f"Model: {mdl}{ts_line}\n\n"
                "Bundan sonra yazdığınız mesajlar (veya gönderdiğiniz dosyalar) baştan oturum açmadan doğrudan bu agy konuşmasına eklenecek. Normal sohbete dönmek için /bitir yazın."
            )
            return {
                "ok": True,
                "kind": kind,
                "action": action,
                "agent_conversation_id": cid,
                "buttons": [
                    [
                        {"text": "✅ Oturumu Kapat (/bitir)", "callback_data": "dv:cl:_agent"},
                        {"text": "📋 Oturumlar", "callback_data": "dv:ls:all"},
                    ]
                ],
                "text": txt,
                "message": f"Ajan oturumu [{cid[:8]}] aktif edildi.",
            }
        if action == "reply":
            choice = selected_course or "1"
            sess = dev_sessions.get_session(state_p_cb, item_id)
            if not sess:
                return {"ok": False, "kind": kind, "action": action, "text": f"⚠️ Oturum bulunamadı: {item_id}", "message": "Not found"}
            dev_sessions.set_active_session(state_p_cb, chat_id or user_id, item_id)
            chain = _dev_turn_chain(state_p_cb, sess)
            return _with_model_fallback_note(dev_sessions.run_dev_turn(
                state_dir=state_p_cb,
                workspace_root=ws_p_cb,
                engine_root=CORE_ROOT,
                session_id=item_id,
                user_message=f"Kullanıcı hızlı seçenek butonuna bastı: Seçenek {choice}. Buna göre devam et.",
                model_chain=chain,
                run_chain_fn=_run_light_model_chain,
                timeout=900,
            ), chain[0])
        return {"ok": False, "kind": kind, "action": action, "text": f"⚠️ Bilinmeyen dev işlemi: {action}", "message": action}

    elif kind == "usage":
        return _handle_usage_command(state_dir=state_dir, now_dt=now_dt, edit_message=True)

    elif kind == "model":
        preset = _CHAT_MODEL_BY_KEY.get(item_id)
        if not preset:
            return {
                "ok": False,
                "kind": kind,
                "action": action,
                "text": "⚠️ Geçersiz model seçimi.",
                "message": "Geçersiz model.",
            }
        mid, lbl = preset
        _set_selected_chat_model(state_dir, mid)
        return _build_model_picker_response(
            state_dir,
            status_note=f"✅ Aktif sohbet modeli güncellendi: {lbl}",
        )

    elif kind == "file_send":
        with _PENDING_FILE_SEND_LOCK:
            file_path_str = _PENDING_FILE_SEND_MAP.get(item_id, "")
        fp = Path(file_path_str) if file_path_str else None
        if fp is None or not fp.is_file():
            return {
                "ok": False,
                "kind": kind,
                "action": action,
                "text": "⚠️ Dosya bağlantısının süresi dolmuş veya dosya bulunamadı. Lütfen dosya adını tekrar yazın.",
                "message": "Dosya bulunamadı.",
            }
        size_kb = fp.stat().st_size / 1024.0
        size_txt = f"{size_kb/1024.0:.2f} MB" if size_kb >= 1024.0 else f"{size_kb:.1f} KB"
        return {
            "ok": True,
            "kind": kind,
            "action": action,
            "send_document_path": str(fp),
            "text": f"📎 Gönderiliyor: {fp.name} ({size_txt})",
            "message": f"Gönderiliyor: {fp.name}",
        }

    elif kind == "pack":
        if action == "build":
            ok_b, code_b, data_b, err_b = _http_json(
                "POST",
                f"{base_url}/api/exam-packs/build",
                payload={"planPath": item_id},
                timeout=180,
            )
            resp_msg = (
                str(data_b.get("message"))
                if isinstance(data_b, dict) and data_b.get("message")
                else (err_b or ("Sınav paketi derlendi." if ok_b else "Derleme başarısız."))
            )
            pdf_path = str(data_b.get("pdfPath") or "").strip() if isinstance(data_b, dict) else ""
            return {
                "ok": ok_b,
                "kind": kind,
                "action": action,
                "item_id": item_id,
                "status_code": code_b,
                "send_document_path": pdf_path if (ok_b and pdf_path and Path(pdf_path).is_file()) else None,
                "text": f"{'✅ ' if ok_b else '❌ '}{resp_msg}",
                "message": resp_msg,
            }
        return {
            "ok": False,
            "kind": kind,
            "action": action,
            "text": f"⚠️ Desteklenmeyen paket işlemi: {action}",
            "message": f"Unsupported pack action: {action}",
        }

    elif kind == "dispatch":
        if action == "cancel":
            with _PENDING_DISPATCH_LOCK:
                _PENDING_DISPATCH_MAP.pop(item_id, None)
            msg = "❌ Ajan görevi iptal edildi."
            return {"ok": True, "kind": kind, "action": action, "text": msg, "message": msg}

        if action == "change_course":
            with _PENDING_DISPATCH_LOCK:
                spec = _PENDING_DISPATCH_MAP.get(item_id)
            if not spec:
                msg = "⚠️ Bu ajan görevi zaten çalıştırılmış veya süresi dolmuş."
                return {"ok": False, "kind": kind, "action": action, "text": msg, "message": msg}
            courses = _fetch_courses(base_url, timeout=4) or _profile_courses()
            c_rows: List[List[Dict[str, str]]] = []
            row_buf: List[Dict[str, str]] = []
            for c_name in courses[:9]:
                row_buf.append({"text": f"📂 {c_name}", "callback_data": f"dp:sc:{c_name}:{item_id}"})
                if len(row_buf) == 3:
                    c_rows.append(row_buf)
                    row_buf = []
            if row_buf:
                c_rows.append(row_buf)
            c_rows.append([{"text": "🛠️ Sistem (ders yok)", "callback_data": f"dp:sys:{item_id}"}])
            msg = "📂 Bu ajan görevi için doğru dersi seçin:"
            return {"ok": True, "kind": kind, "action": action, "buttons": c_rows, "text": msg, "message": msg}

        if action == "set_course":
            with _PENDING_DISPATCH_LOCK:
                spec = _PENDING_DISPATCH_MAP.get(item_id)
                if spec and selected_course:
                    spec["course"] = selected_course
                    _sk = _profile_course_skill(selected_course, str(spec.get("prompt") or "").lower())
                    if _sk:
                        spec["skill"] = _sk
                    elif not spec.get("skill"):
                        spec["skill"] = "konu-anlatimi"
                    if not spec.get("model"):
                        spec["model"] = "gemini-4-neon-medium"
                    _PENDING_DISPATCH_MAP[item_id] = spec
            if not spec:
                msg = "⚠️ Bu ajan görevi artık mevcut değil."
                return {"ok": False, "kind": kind, "action": action, "text": msg, "message": msg}
            _update_chat_memory(chat_id or user_id, course=selected_course)
            files_desc = ", ".join(Path(f).name for f in (spec.get("targetFiles") or [])) or "(Ders klasörü geneli)"
            card_text = (
                f"📂 Ders güncellendi: {spec['course']}\n"
                f"• Hedef Dosya(lar): {files_desc}\n"
                f"• Beceri: {spec.get('skill')}\n\n"
                "Şimdi modeli seçerek başlatabilirsiniz:"
            )
            buttons = [
                [
                    {"text": "🟣 Claude Opus (Proje)", "callback_data": f"dp:rm:co:{item_id}"},
                    {"text": "⚡ Helium (Hızlı)", "callback_data": f"dp:rm:h:{item_id}"},
                ],
                [
                    {"text": "🧠 Neon (Derin)", "callback_data": f"dp:rm:n:{item_id}"},
                    {"text": "🔥 Neon High", "callback_data": f"dp:rm:nh:{item_id}"},
                    {"text": "❌ İptal", "callback_data": f"dp:cn:{item_id}"},
                ],
            ]
            return {"ok": True, "kind": kind, "action": action, "buttons": buttons, "text": card_text, "message": f"Ders: {spec['course']}"}

        if action == "system":
            with _PENDING_DISPATCH_LOCK:
                spec = _PENDING_DISPATCH_MAP.pop(item_id, None)
            if not spec:
                msg = "⚠️ Bu görev zaten çalıştırılmış veya süresi dolmuş."
                return {"ok": False, "kind": kind, "action": action, "text": msg, "message": msg}
            st_p = Path(state_dir).resolve() if state_dir else None
            ws_p_sys = Path(workspace_root).resolve() if workspace_root else None
            if st_p is None or ws_p_sys is None:
                msg = "⚠️ Çalışma alanı veya state dizini bulunamadı."
                return {"ok": False, "kind": kind, "action": action, "text": msg, "message": msg}
            req = str(spec.get("userText") or spec.get("prompt") or "").strip()
            dev_kind = str(spec.get("devKind") or _dev_session_kind(req))
            _update_chat_memory(chat_id or user_id, clear_course=True)
            res_sys = _start_dev_session(st_p, ws_p_sys, chat_id or user_id, req, kind=dev_kind)
            res_sys.setdefault("kind", kind)
            res_sys.setdefault("action", action)
            return res_sys

        chosen_model_override: Optional[str] = None
        dispatch_token = item_id
        if action == "run_model":
            if ":" not in item_id:
                return {"ok": False, "kind": kind, "action": action, "text": "⚠️ Geçersiz model seçimi.", "message": "Invalid model choice"}
            m_code, dispatch_token = item_id.split(":", 1)
            model_map = {
                "co": "claude:opus:medium",
                "cs": "claude:sonnet:medium",
                "h": "gemini-helium-high",
                "n": "gemini-4-neon-medium",
                "nh": "gemini-4-neon-high",
            }
            chosen_model_override = model_map.get(m_code.strip().lower())

        if action in ("run", "run_model"):
            with _PENDING_DISPATCH_LOCK:
                spec = _PENDING_DISPATCH_MAP.pop(dispatch_token, None)
            if not spec:
                msg = "⚠️ Bu ajan görevi zaten çalıştırılmış veya süresi dolmuş."
                return {"ok": False, "kind": kind, "action": action, "text": msg, "message": msg}
            if not str(spec.get("course") or "").strip():
                with _PENDING_DISPATCH_LOCK:
                    _PENDING_DISPATCH_MAP[dispatch_token] = spec
                courses = _fetch_courses(base_url, timeout=4) or _profile_courses()
                c_rows: List[List[Dict[str, str]]] = []
                row_buf: List[Dict[str, str]] = []
                for c_name in courses[:9]:
                    row_buf.append({"text": f"📂 {c_name}", "callback_data": f"dp:sc:{c_name}:{dispatch_token}"})
                    if len(row_buf) == 3:
                        c_rows.append(row_buf)
                        row_buf = []
                if row_buf:
                    c_rows.append(row_buf)
                c_rows.append([{"text": "❌ İptal", "callback_data": f"dp:cn:{dispatch_token}"}])
                msg = "❓ Hedef ders henüz belirlenmedi (varsayılan ders kapalı). Lütfen önce doğru dersi seçin:"
                return {"ok": False, "kind": kind, "action": "change_course", "buttons": c_rows, "text": msg, "message": msg}
            if chosen_model_override:
                spec = dict(spec)
                spec["model"] = chosen_model_override
            ok_d, code_d, data_d, err_d = _http_json(
                "POST",
                f"{base_url}/api/actions/dispatch-agent",
                payload=spec,
                timeout=max(timeout, 15),
            )
            # Local fallback: if dashboard server (8765) is offline, dispatch directly via audit_api
            if not ok_d and code_d is None and workspace_root is not None and state_dir is not None:
                try:
                    dash_dir = str(CORE_ROOT / "core" / "dashboard")
                    if dash_dir not in sys.path:
                        sys.path.insert(0, dash_dir)
                    import audit_api as _local_audit_api  # type: ignore

                    cand_cfg = Path(workspace_root) / ".agent" / "config" / "config.yaml"
                    if cand_cfg.is_file():
                        cfg_p = cand_cfg
                    else:
                        cfg_p = resolve_config_path(None, core_root=CORE_ROOT)
                    fb_code, fb_data = _local_audit_api.dispatch_agent_job(
                        Path(workspace_root),
                        Path(state_dir),
                        cfg_p,
                        [str(spec.get("course") or "")],
                        spec,
                    )
                    ok_d, code_d, data_d, err_d = (200 <= fb_code < 300), fb_code, fb_data, None
                except Exception as fb_exc:
                    err_d = f"{err_d} | yerel yedek hatası: {fb_exc}"
            resp_msg = (
                str(data_d.get("message"))
                if isinstance(data_d, dict) and data_d.get("message")
                else (err_d or ("Ajan görevi başlatıldı." if ok_d else "Ajan görevi başlatılamadı."))
            )
            return {
                "ok": ok_d,
                "kind": kind,
                "action": action,
                "item_id": dispatch_token,
                "model": spec.get("model"),
                "status_code": code_d,
                "response": data_d,
                "text": f"{'🚀 ' if ok_d else '❌ '}{resp_msg}\nTamamlandığında özet sonuç buraya gönderilecek." if ok_d else f"❌ {resp_msg}",
                "message": resp_msg,
            }
        return {"ok": False, "kind": kind, "action": action, "text": f"⚠️ Geçersiz dispatch işlemi: {action}", "message": action}

    elif kind == "stale":
        with _STALE_ACTION_LOCK:
            spec = _STALE_ACTION_MAP.pop(item_id, None)
        if action == "cancel":
            msg = "❌ Ertelenen komut iptal edildi."
            return {"ok": True, "kind": kind, "action": action, "text": msg, "message": msg}
        if action == "run":
            if not spec:
                msg = "⚠️ Bu bekleyen komut zaten işlenmiş veya temizlenmiş."
                return {"ok": False, "kind": kind, "action": action, "text": msg, "message": msg}
            if spec.get("type") == "command":
                return handle_command(
                    str(spec.get("command") or ""),
                    user_id=user_id,
                    allowed_user_id_raw=allowed_user_id_raw,
                    args=spec.get("args") or [],
                    msg_dt=None,
                    dashboard_url=spec.get("dashboard_url") or dashboard_url,
                    state_dir=spec.get("state_dir") or state_dir,
                    workspace_root=spec.get("workspace_root") or workspace_root,
                    chat_id=chat_id,
                    timeout=timeout,
                )
            if spec.get("type") == "chat":
                return handle_health_chat(
                    str(spec.get("text") or ""),
                    user_id=user_id,
                    allowed_user_id_raw=allowed_user_id_raw,
                    reply_to_text=spec.get("reply_to_text"),
                    dashboard_url=spec.get("dashboard_url") or dashboard_url,
                    state_dir=spec.get("state_dir") or state_dir,
                    workspace_root=spec.get("workspace_root") or workspace_root,
                    msg_dt=None,
                    execute=True,
                    chat_id=chat_id,
                )
        return {"ok": False, "kind": kind, "action": action, "text": "⚠️ Geçersiz işlem.", "message": "Invalid stale action"}

    elif kind == "queue":
        if action == "remove":
            # item_id = "Course|FileName"
            parts_q = item_id.split("|", 1)
            q_course = parts_q[0].strip() if len(parts_q) == 2 else ""
            q_file = parts_q[1].strip() if len(parts_q) == 2 else item_id.strip()
            ok_q, code_q, data_q, err_q = _http_json(
                "POST",
                f"{base_url}/api/queue/reorder",
                payload={"action": "remove", "course": q_course, "fileName": q_file},
                timeout=timeout,
            )
            # Also remove from local queue JSON if dashboard is offline
            if not ok_q and code_q is None and state_dir is not None:
                q_path = Path(state_dir) / "oncelik-kuyrugu.json"
                raw_q = _read_json_safe(q_path, [])
                if isinstance(raw_q, list):
                    new_q = [
                        x for x in raw_q
                        if not (
                            isinstance(x, dict)
                            and str(x.get("FileName") or "").lower() == q_file.lower()
                            and (not q_course or str(x.get("Course") or "").lower() == q_course.lower())
                        )
                    ]
                    _write_json_atomic(q_path, new_q)
                    ok_q, data_q = True, {"ok": True, "message": f"Kuyruktan çıkarıldı: {q_course}/{q_file}"}
            resp_msg = (
                str(data_q.get("message"))
                if isinstance(data_q, dict) and data_q.get("message")
                else (err_q or (f"Kuyruktan çıkarıldı: {q_file}" if ok_q else "Kuyruktan çıkarılamadı."))
            )
            return {"ok": ok_q, "kind": kind, "action": action, "text": f"{'🗑️ ' if ok_q else '❌ '}{resp_msg}", "message": resp_msg}
        return {"ok": False, "kind": kind, "action": action, "text": f"⚠️ Desteklenmeyen kuyruk işlemi: {action}", "message": action}

    elif kind == "sys":
        if action == "stop" and str(item_id or "").strip() == "bot":
            killed = request_chain_cancel()
            msg = (
                f"Bot model işi durduruldu (PID: {', '.join(map(str, killed))}); yedek modelle yeniden başlatılmayacak."
                if killed else "Durdurulacak bot model işi bulunamadı."
            )
            return {"ok": True, "kind": kind, "action": action, "text": f"⏹️ {msg}", "message": msg}
        if action == "stop":
            ok_s, code_s, data_s, err_s = _http_json(
                "POST",
                f"{base_url}/api/action",
                payload={"action": "stop_active_run"},
                timeout=timeout,
            )
            resp_msg = (
                str(data_s.get("message"))
                if isinstance(data_s, dict) and data_s.get("message")
                else (err_s or ("Aktif işlem durduruldu." if ok_s else "Aktif işlem durdurulamadı."))
            )
            return {"ok": ok_s, "kind": kind, "action": action, "text": f"{'⏹️ ' if ok_s else '❌ '}{resp_msg}", "message": resp_msg}
        return {"ok": False, "kind": kind, "action": action, "text": f"⚠️ Desteklenmeyen sistem işlemi: {action}", "message": action}

    elif kind == "inbox":
        # Format: ib:<action>:<val>:<token> or ib:<action>:<token>
        return _handle_inbox_callback(
            action=action,
            raw_item=item_id,
            workspace_root=workspace_root,
            state_dir=state_dir,
            dashboard_url=base_url,
            timeout=timeout,
            chat_key=chat_id or user_id,
        )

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


# ---------------------------------------------------------------------------
# Interactive Telegram File Inbox (.agent/staging/telegram_inbox/)
# ---------------------------------------------------------------------------

_INBOX_LOCK = threading.Lock()


def _inbox_dir(workspace_root: Optional[Union[str, Path]]) -> Path:
    ws = Path(workspace_root).resolve() if workspace_root else CORE_ROOT / "workspace"
    d = ws / ".agent" / "staging" / "telegram_inbox"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _build_inbox_keyboard(
    token: str,
    courses: Sequence[str],
    selected_course: str = "",
) -> List[List[Dict[str, str]]]:
    all_courses = [c for c in courses if c][:6]
    if not all_courses:
        all_courses = _profile_courses()

    rows: List[List[Dict[str, str]]] = []
    # Split courses into rows of 3 so ALL configured courses are visible
    for i in range(0, len(all_courses), 3):
        chunk = all_courses[i : i + 3]
        r_btns: List[Dict[str, str]] = []
        for c in chunk:
            lbl = f"✅ {c}" if selected_course.lower() == c.lower() else c
            r_btns.append({"text": lbl, "callback_data": f"ib:cr:{c}:{token}"})
        rows.append(r_btns)

    rows.append(
        [
            {"text": "📘 Konu Notu", "callback_data": f"ib:tp:Konu:{token}"},
            {"text": "📝 Ödev/Soru", "callback_data": f"ib:tp:Odev:{token}"},
            {"text": "⚡ Acil (FastLane)", "callback_data": f"ib:ug:{token}"},
        ]
    )
    rows.append(
        [
            {"text": "🤖 Sadece Ajanla İncele", "callback_data": f"ib:ag:{token}"},
            {"text": "❌ İptal Et (Kuyruğa Alma)", "callback_data": f"ib:cn:{token}"},
        ]
    )
    return rows


def cancel_telegram_inbox_file(
    workspace_root: Optional[Union[str, Path]],
    token: str,
) -> Tuple[bool, str]:
    """Cancel a pending staged inbox file and delete its temp copy so it won't auto-queue."""
    if not token:
        return False, ""
    inbox_path = _inbox_dir(workspace_root)
    meta_file = inbox_path / f"{token}.meta.json"
    with _INBOX_LOCK:
        meta = _read_json_safe(meta_file, None)
        if not isinstance(meta, dict) or meta.get("finalized"):
            return False, ""
        fname = str(meta.get("fileName") or token)
        staged_p = Path(str(meta.get("stagedPath") or ""))
        meta["finalized"] = True
        meta["cancelled"] = True
        _write_json_atomic(meta_file, meta)
    try:
        if staged_p.is_file():
            staged_p.unlink(missing_ok=True)
        meta_file.unlink(missing_ok=True)
    except OSError:
        pass
    return True, fname


def claim_inbox_file_for_agent(
    workspace_root: Optional[Union[str, Path]],
    token: str,
) -> Optional[Dict[str, Any]]:
    """Move a pending inbox file out of auto-queue and into `.agent/staging/telegram_agent_files/` for `/ajan`."""
    if not token:
        return None
    inbox_path = _inbox_dir(workspace_root)
    meta_file = inbox_path / f"{token}.meta.json"
    with _INBOX_LOCK:
        meta = _read_json_safe(meta_file, None)
        if not isinstance(meta, dict) or meta.get("finalized"):
            return None
        staged_p = Path(str(meta.get("stagedPath") or ""))
        if not staged_p.is_file():
            return None
        meta["finalized"] = True
        meta["claimed_by_agent"] = True
        _write_json_atomic(meta_file, meta)

    ws = Path(workspace_root).resolve() if workspace_root else CORE_ROOT / "workspace"
    agent_dir = ws / ".agent" / "staging" / "telegram_agent_files"
    agent_dir.mkdir(parents=True, exist_ok=True)
    dest_p = agent_dir / staged_p.name
    try:
        shutil.move(str(staged_p), str(dest_p))
        meta_file.unlink(missing_ok=True)
    except OSError:
        dest_p = staged_p
    try:
        rel_p = str(dest_p.resolve().relative_to(ws)).replace("\\", "/")
    except Exception:
        rel_p = str(dest_p)
    return {
        "fileName": str(meta.get("fileName") or dest_p.name),
        "relPath": rel_p,
        "absPath": str(dest_p),
        "selectedCourse": str(meta.get("selectedCourse") or ""),
    }


def _build_cancel_menu(
    *,
    query_hint: str,
    user_id: Any,
    chat_id: Any,
    dashboard_url: str,
    state_dir: Optional[Path],
    workspace_root: Optional[Path],
    wake_prefix: str = "",
    timeout: int = 8,
) -> Dict[str, Any]:
    """Cancel pending inbox file immediately and show 1-click cancel buttons for queue & active run."""
    lines: List[str] = []
    buttons: List[List[Dict[str, str]]] = []
    mem = _get_chat_memory(chat_id or user_id)

    # 1) Immediately cancel any pending Telegram inbox file (stops 2-min auto-queue!)
    pending_tok = str(mem.get("last_inbox_token") or "").strip()
    if pending_tok:
        cancelled_ok, cancelled_name = cancel_telegram_inbox_file(workspace_root, pending_tok)
        _update_chat_memory(chat_id or user_id, inbox_token="", inbox_file_name="")
        if cancelled_ok:
            lines.append(f"✅ Bekleyen dosya alımı iptal edildi ve silindi: {cancelled_name} (kuyruğa alınmayacak).")

    # 2) Check queue items (dashboard or local fallback)
    ok_q, _c, d_q, _e = _http_json("GET", f"{dashboard_url}/api/queue", timeout=timeout)
    q_items: List[Dict[str, Any]] = []
    if ok_q and isinstance(d_q, dict) and isinstance(d_q.get("queue"), list):
        q_items = [x for x in d_q["queue"] if isinstance(x, dict)]
    elif state_dir is not None:
        raw_q = _read_json_safe(state_dir / "oncelik-kuyrugu.json", [])
        if isinstance(raw_q, list):
            q_items = [x for x in raw_q if isinstance(x, dict)]

    hint_low = query_hint.lower().strip()
    if q_items:
        # Prioritize items matching query_hint if user named a specific file
        ordered_q = sorted(
            q_items,
            key=lambda x: 0 if (hint_low and str(x.get("FileName") or "").lower() in hint_low) else 1,
        )
        lines.append(f"\n📋 Kuyruktaki Öğeler ({len(ordered_q)}) — çıkarmak için dokunun:")
        for item in ordered_q[:5]:
            c = str(item.get("Course") or "").strip()
            fn = str(item.get("FileName") or "").strip()
            if fn:
                lines.append(f"• {c}/{fn}")
                buttons.append(
                    [
                        {
                            "text": f"🗑️ Kuyruktan Çıkar: {fn[:28]}",
                            "callback_data": _encode_callback_data("queue", "remove", f"{c}|{fn}"),
                        }
                    ]
                )

    # 3) Check if an active process is running
    ok_s, _cs, d_s, _es = _http_json("GET", f"{dashboard_url}/api/status", timeout=timeout)
    lock_active = False
    lock_pid = None
    if ok_s and isinstance(d_s, dict) and isinstance(d_s.get("lock"), dict):
        lock_active = bool(d_s["lock"].get("active") and d_s["lock"].get("alive", True))
        lock_pid = d_s["lock"].get("pid")
    elif state_dir is not None:
        lk = _read_local_lock(state_dir)
        lock_active = bool(lk.get("active"))
        lock_pid = lk.get("pid")

    if lock_active:
        lines.append(f"\n⚙️ Aktif çalışan izleyici süreci mevcut (PID: {lock_pid or '?'}).")
        buttons.append([{"text": "⏹️ Aktif İşlemi Durdur", "callback_data": "sy:stp:active"}])

    # 4) Model jobs run by the bot itself (chat, /gelistir, Telegram agent) — TG-028
    bot_jobs = _bot_child_model_pids()
    if bot_jobs:
        lines.append(f"\n🤖 Botun çalıştırdığı model işi: {len(bot_jobs)} (PID: {', '.join(map(str, bot_jobs))}).")
        buttons.append([{"text": "⏹️ Bot İşini Durdur", "callback_data": "sy:stp:bot"}])

    if not lines:
        lines.append("ℹ️ İptal edilecek bekleyen dosya, kuyruk öğesi veya aktif işlem bulunmuyor.")

    txt = wake_prefix + "\n".join(lines)
    return {
        "ok": True,
        "command": "iptal",
        "tokens_used": 0,
        "buttons": buttons or None,
        "text": txt,
        "message": txt,
    }


def stage_telegram_inbox_file(
    *,
    user_id: Any,
    allowed_user_id_raw: Any,
    workspace_root: Optional[Union[str, Path]],
    dashboard_url: Optional[str] = None,
    file_name: str,
    file_size: Optional[int] = None,
    mime_type: str = "",
    kind: str = "document",
    caption: str = "",
    file_bytes: bytes,
    file_id: str = "",
    chat_id: Any = None,
) -> Optional[Dict[str, Any]]:
    """Stage incoming file into `.agent/staging/telegram_inbox/` and return interactive keyboard."""
    if not is_authorized_user(user_id, allowed_user_id_raw):
        _log_unauthorized("file_upload", user_id, chat_id=chat_id)
        return None

    valid_sz, sz_err = validate_telegram_file_size(file_size, file_bytes=file_bytes)
    if not valid_sz:
        return {"ok": False, "rejected": True, "text": f"❌ {sz_err}", "message": sz_err}

    token = uuid.uuid4().hex[:8]
    inbox_path = _inbox_dir(workspace_root)
    safe_base = re.sub(r"[^A-Za-z0-9_.\-]", "_", Path(file_name or "upload.bin").name) or "upload.bin"
    staged_file = inbox_path / f"{token}_{safe_base}"
    meta_file = inbox_path / f"{token}.meta.json"

    with _INBOX_LOCK:
        staged_file.write_bytes(file_bytes)
        meta = {
            "token": token,
            "fileName": file_name or safe_base,
            "stagedPath": str(staged_file),
            "fileSize": len(file_bytes),
            "mimeType": mime_type,
            "kind": kind,
            "caption": caption,
            "fileId": file_id,
            "selectedCourse": "",
            "docType": "",
            "urgent": False,
            "finalized": False,
            "createdAt": datetime.now(timezone.utc).isoformat(),
        }
        _write_json_atomic(meta_file, meta)

    base_url = _normalize_dashboard_url(dashboard_url)
    courses = _fetch_courses(base_url, timeout=4)
    if not courses:
        courses = _profile_courses()

    detected_course = _detect_course_in_text(f"{file_name} {caption}", courses)
    if detected_course:
        with _INBOX_LOCK:
            meta["selectedCourse"] = detected_course
            _write_json_atomic(meta_file, meta)

    _update_chat_memory(
        chat_id or user_id,
        course=detected_course,
        inbox_token=token,
        inbox_file_name=file_name or safe_base,
    )

    size_kb = round(len(file_bytes) / 1024.0, 1)
    course_hint = f"\nAlgılanan ders: {detected_course}" if detected_course else ""
    text = (
        f"📥 Dosya alındı: {file_name or safe_base} ({size_kb} KB){course_hint}\n"
        "• Kuyruğa almak için önce dersi, sonra türü seçin (varsayılan ders ataması kapalıdır)\n"
        "• Ajanla incelemek için doğrudan /ajan <sorunuz> yazın (otomatik bağlanır, kuyruğa alınmaz)\n"
        "• Vazgeçmek için ❌ İptal Et'e basın:"
    )
    return {
        "ok": True,
        "staged": True,
        "inbox_token": token,
        "staged_path": str(staged_file),
        "buttons": _build_inbox_keyboard(token, courses, selected_course=detected_course),
        "text": text,
        "message": text,
    }


def finalize_telegram_inbox_file(
    *,
    workspace_root: Optional[Union[str, Path]],
    dashboard_url: Optional[str],
    token: str,
    course: Optional[str] = None,
    doc_type: Optional[str] = None,
    urgent: Optional[bool] = None,
    auto_timeout: bool = False,
    timeout: int = 30,
) -> Optional[Dict[str, Any]]:
    """Finalize a staged inbox file into the ingestion pipeline (idempotent)."""
    inbox_path = _inbox_dir(workspace_root)
    meta_file = inbox_path / f"{token}.meta.json"

    with _INBOX_LOCK:
        meta = _read_json_safe(meta_file, None)
        if not isinstance(meta, dict) or meta.get("finalized"):
            return None
        cand_course = str(course if course is not None else meta.get("selectedCourse") or "").strip()
        if cand_course == "__AUTO__":
            cand_course = ""
        if not cand_course:
            base_url = _normalize_dashboard_url(dashboard_url)
            courses = _fetch_courses(base_url, timeout=4) or _profile_courses()
            fname_hint = str(meta.get("fileName") or "")
            cap_hint = str(meta.get("caption") or "")
            cand_course = _detect_course_in_text(f"{fname_hint} {cap_hint}", courses)
        if not cand_course:
            base_url = _normalize_dashboard_url(dashboard_url)
            courses = _fetch_courses(base_url, timeout=4) or _profile_courses()
            fname_lbl = str(meta.get("fileName") or token)
            if auto_timeout:
                msg = (
                    f"❓ `{fname_lbl}` için ders belirlenemedi (varsayılan ders kapalı olduğu için kuyruğa alınmadı).\n"
                    "Lütfen aşağıdan doğru dersi seçin veya ❌ İptal Et'e basın:"
                )
            else:
                msg = (
                    f"❓ `{fname_lbl}` için önce hedef dersi seçmelisiniz (varsayılan ders kapalı).\n"
                    "Aşağıdan dersi seçtikten sonra türü/acil seçeneğini seçin:"
                )
            return {
                "ok": False,
                "needs_course": True,
                "buttons": _build_inbox_keyboard(token, courses, selected_course=""),
                "text": msg,
                "message": msg,
            }
        meta["selectedCourse"] = cand_course
        if doc_type is not None:
            meta["docType"] = doc_type
        if urgent is not None:
            meta["urgent"] = bool(urgent)
        meta["finalized"] = True
        _write_json_atomic(meta_file, meta)

    staged_p = Path(str(meta.get("stagedPath") or ""))
    if not staged_p.is_file():
        return {"ok": False, "text": "⚠️ Geçici dosya artık bulunamadı.", "message": "Staged file missing"}

    raw_bytes = staged_p.read_bytes()
    eff_course = str(meta.get("selectedCourse") or "").strip()
    if eff_course == "__AUTO__":
        eff_course = ""
    eff_type = str(meta.get("docType") or "").strip()
    is_urgent = bool(meta.get("urgent"))

    extra_tags: List[str] = []
    if eff_type:
        extra_tags.append(f"[Tür: {eff_type}]")
    if is_urgent:
        extra_tags.append("[ACİL FastLane]")
    if auto_timeout:
        extra_tags.append("[Otomatik Triyaj]")
    base_caption = str(meta.get("caption") or "").strip()
    full_caption = " ".join(extra_tags + ([base_caption] if base_caption else [])).strip()

    res = ingest_telegram_file(
        file_name=str(meta.get("fileName") or staged_p.name),
        file_size=len(raw_bytes),
        mime_type=str(meta.get("mimeType") or ""),
        kind=str(meta.get("kind") or "document"),
        caption=full_caption,
        course=eff_course,
        file_bytes=raw_bytes,
        file_id=str(meta.get("fileId") or ""),
        dashboard_url=dashboard_url,
        timeout=timeout,
    )

    try:
        staged_p.unlink(missing_ok=True)
        meta_file.unlink(missing_ok=True)
    except OSError:
        pass

    if auto_timeout:
        prefix = "⏱️ 2 dk içinde seçim yapılmadı; otomatik triyaj ile kuyruğa alındı.\n"
        res["text"] = prefix + str(res.get("text") or "")
    return res


def _handle_inbox_callback(
    *,
    action: str,
    raw_item: str,
    workspace_root: Optional[Union[str, Path]],
    state_dir: Optional[Union[str, Path]],
    dashboard_url: str,
    timeout: int = 15,
    chat_key: Any = None,
) -> Dict[str, Any]:
    _ = state_dir
    inbox_path = _inbox_dir(workspace_root)

    if action == "course":
        # raw_item = "<course>:<token>"
        if ":" not in raw_item:
            return {"ok": False, "text": "⚠️ Geçersiz ders seçimi.", "message": "Invalid course callback"}
        chosen_course, token = raw_item.split(":", 1)
        meta_file = inbox_path / f"{token}.meta.json"
        with _INBOX_LOCK:
            meta = _read_json_safe(meta_file, None)
            if not isinstance(meta, dict) or meta.get("finalized"):
                msg = "ℹ️ Bu dosya zaten işleme alındı."
                return {"ok": True, "text": msg, "message": msg}
            meta["selectedCourse"] = chosen_course
            _write_json_atomic(meta_file, meta)
        courses = _fetch_courses(dashboard_url, timeout=4) or _profile_courses()
        msg = f"📂 Ders seçildi: **{chosen_course}** (`{meta.get('fileName')}`).\nŞimdi alttaki satırdan türü veya ⚡ Acil seçeneğini seçin:"
        return {
            "ok": True,
            "kind": "inbox",
            "action": action,
            "buttons": _build_inbox_keyboard(token, courses, selected_course=chosen_course),
            "text": msg,
            "message": f"Ders seçildi: {chosen_course}",
        }

    if action == "auto":
        token = raw_item.strip()
        res = finalize_telegram_inbox_file(
            workspace_root=workspace_root,
            dashboard_url=dashboard_url,
            token=token,
            course="__AUTO__",
            timeout=timeout,
        )
        if res is None:
            msg = "ℹ️ Bu dosya zaten kuyruğa alınmış."
            return {"ok": True, "text": msg, "message": msg}
        return res

    if action == "type":
        if ":" not in raw_item:
            return {"ok": False, "text": "⚠️ Geçersiz tür seçimi.", "message": "Invalid type callback"}
        doc_type, token = raw_item.split(":", 1)
        res = finalize_telegram_inbox_file(
            workspace_root=workspace_root,
            dashboard_url=dashboard_url,
            token=token,
            doc_type=doc_type,
            timeout=timeout,
        )
        if res is None:
            msg = "ℹ️ Bu dosya zaten kuyruğa alınmış."
            return {"ok": True, "text": msg, "message": msg}
        return res

    if action == "urgent":
        token = raw_item.strip()
        res = finalize_telegram_inbox_file(
            workspace_root=workspace_root,
            dashboard_url=dashboard_url,
            token=token,
            urgent=True,
            timeout=timeout,
        )
        if res is None:
            msg = "ℹ️ Bu dosya zaten kuyruğa alınmış."
            return {"ok": True, "text": msg, "message": msg}
        return res

    if action == "cancel":
        token = raw_item.strip()
        ok_c, fname = cancel_telegram_inbox_file(workspace_root, token)
        msg = f"❌ Dosya iptal edildi ve silindi: {fname} (kuyruğa alınmayacak)." if ok_c else "ℹ️ Bu dosya zaten işlenmiş veya iptal edilmiş."
        return {"ok": True, "kind": "inbox", "action": action, "text": msg, "message": msg}

    if action == "agent":
        token = raw_item.strip()
        claimed = claim_inbox_file_for_agent(workspace_root, token)
        if not claimed:
            msg = "ℹ️ Bu dosya zaten işlenmiş veya iptal edilmiş."
            return {"ok": True, "kind": "inbox", "action": action, "text": msg, "message": msg}
        courses = _fetch_courses(dashboard_url, timeout=4) or _profile_courses()
        c_guess = claimed.get("selectedCourse") or _detect_course_in_text(claimed["fileName"], courses) or ""
        # The user's own chat memory, so the next /ajan sees this file and course (TG-031).
        _update_chat_memory(
            chat_key or "default",
            course=c_guess,
            files=[claimed["relPath"]],
            inbox_token="",
            inbox_file_name="",
        )
        c_note = f" ({c_guess})" if c_guess else " (ders henüz belirlenmedi — /ajan komutunda belirtebilir veya seçebilirsiniz)"
        msg = (
            f"🤖 Dosya kuyruğa alınmadan ajan incelemesine ayrıldı: {claimed['fileName']}{c_note}.\n"
            "Şimdi `/ajan <ne yapmak istediğinizi>` yazın — bu dosya otomatik olarak göreve eklenecektir."
        )
        return {"ok": True, "kind": "inbox", "action": action, "text": msg, "message": msg}

    return {"ok": False, "text": f"⚠️ Desteklenmeyen inbox işlemi: {action}", "message": action}


# ---------------------------------------------------------------------------
# 3-Way Intent Router (Path A: Content/FTS5, Path B: Agent Dispatch, Path C: Status/Help)
# ---------------------------------------------------------------------------

_PATH_C_PATTERNS = re.compile(
    r"(?i)\b("
    r"komutlar[ıi]|komut\s+listesi|ne\s+yapabilirsin|neler\s+yapabilirsin|yard[ıi]m|"
    r"sistem\s+durumu|[sş]u\s*an\s+ne\s+[çc]al[ıi][sş][ıi]yor|kuyrukta\s+ne\s+var|"
    r"kota\s+durumu|son\s+oturum|kilit\s+durumu|bot\s+komut"
    r")\b"
)

_PATH_B_PATTERNS = re.compile(
    r"(?i)("
    r"ajanlara\s+devret|ajana\s+devret|ajan[ıi]\s+ba[sş]lat|bu\s+istemi\s+ajan|"
    r"kontrol\s+ettir|denetlet|incelet|kar[sş][ıi]la[sş]t[ıi]rt|d[uü]zelttir|d[uü]zelt|d[uü]zenle|"
    r"[oö]ne\s+al|kuyru[gğ]a\s+ekle|derle|sil\b|ta[sş][ıi]\b|rollback|geri\s+al|"
    r"\bekle(?:y(?:ip|ince|erek|in)|nsin|\b)|\b[çc][ıi]kart(?:[ıi]p|[ıi]nca|[ıi]n|\b)|"
    r"\bkald[ıi]r(?:[ıi]p|[ıi]nca|[ıi]n|\b)|\bde[gğ]i[sş]tir(?:ip|ince|in|\b)|"
    r"\bs[ıi]k[ıi][sş]t[ıi]r(?:[ıi]p|[ıi]nca|[ıi]n|\b)|revize\s+et|"
    r"g[uü]ncelle|yeniden\s+yaz|haz[ıi]rla|olu[sş]tur|[uü]ret|latex\s+ile|latex'?te|latexde|[çc]evir|d[oö]n[uü][sş]t[uü]r|"
    r"(?:pdf|word|excel|pptx|sunum|rapor|tex|latex|dosya)\s+(?:olarak|yap|halinde|[sş]eklinde|[çc][ıi]kar)|"
    r"[çc][oö]z[uü]p\s+[^\n]{0,40}?(?:pdf|latex|tex|dosya|rapor|excel|word)"
    r")"
)

_APPROVAL_BUTTON_CUE_RE = re.compile(
    r"(?i)(a[sş]a[gğ][ıi]daki\s+onay\s+buton|onay\s+butonundan\s+model\s+se[çc])"
)

_STOPWORDS_TR = frozenset(
    {
        "ve", "veya", "ile", "bir", "bu", "şu", "o", "mi", "mı", "mu", "mü",
        "ne", "nasıl", "neden", "var", "yok", "için", "göre", "de", "da", "ki",
        "paketinde", "dosyasında", "notlarımda", "hakkında", "yanlış", "doğru",
        "uygun", "nedir", "özetle", "kontrol", "et", "ettir", "misin", "mısın",
    }
)


_CANCEL_PATTERNS = re.compile(
    r"(?i)(^|\b)(iptal\s+et|i[sş]lemi\s+iptal|kuyruktan\s+[çc][ıi]kar|dosyas[ıi]n[ıi]\s+iptal|durdur|s[ıi]ra\s+almay[ıi]\s+iptal|s[ıi]radan\s+[çc][ıi]kar)(\b|$)"
)

_FILE_SEND_VERB_RE = re.compile(
    r"(?i)(g[oö]nder|yolla|payla[sş]|indir|\bat\b|atar\s*m[ıi]s[ıi]n|verir\s*misin|getir)"
)
_FILE_SEND_NOUN_RE = re.compile(
    r"(?i)(pdf|xlsm|xlsx|excel|pptx|sunum|docx|word|rapor|[çc][oö]z[uü]m|dosya|kod|script|hw\s*\d+|p\d+\.\d+|paket|[oö]dev|proje)"
)
_SENDABLE_EXTS = frozenset(
    {".pdf", ".xlsm", ".xlsx", ".pptx", ".docx", ".md", ".tex", ".m", ".py", ".zip", ".png", ".jpg", ".jpeg", ".csv", ".txt"}
)
_EXT_HINT_PATTERNS = (
    (re.compile(r"(?i)\bpdf"), {".pdf"}),
    (re.compile(r"(?i)(excel|xlsm|xlsx|tablo)"), {".xlsm", ".xlsx"}),
    (re.compile(r"(?i)(pptx|sunum|slayt)"), {".pptx"}),
    (re.compile(r"(?i)(docx|word)"), {".docx"}),
    (re.compile(r"(?i)(latex|\.tex\b|tex\b)"), {".tex"}),
    (re.compile(r"(?i)(matlab|\.m\b|m\s*dosya)"), {".m"}),
    (re.compile(r"(?i)(markdown|\.md\b)"), {".md"}),
)


def is_file_send_request(text: str) -> bool:
    clean = str(text or "").strip()
    if not clean:
        return False
    # Exclude explicit write/mutation/creation verbs that must go to write-approval dispatch
    if re.search(
        r"(?i)(derle|d[uü]zelt|d[uü]zenle|g[uü]ncelle|sil\b|olu[sş]tur|yaz\b|yaz[ıi]p|haz[ıi]rla|[çc]evir|d[oö]n[uü][sş]t[uü]r|[uü]ret|[çc][oö]z[uü]p|\bekle(?:y(?:ip|ince|erek|in)|nsin|\b)|\b[çc][ıi]kart(?:[ıi]p|[ıi]nca|[ıi]n|\b)|\bkald[ıi]r(?:[ıi]p|[ıi]nca|[ıi]n|\b)|\bde[gğ]i[sş]tir(?:ip|ince|in|\b)|\bs[ıi]k[ıi][sş]t[ıi]r(?:[ıi]p|[ıi]nca|[ıi]n|\b)|revize\s+et|\bd[ae]\s+olsun\b|pdf\s+(?:olarak|yap|[çc][ıi]kar|halinde|[sş]eklinde)|latex\s+ile|latex'?te|latexde|bu\s+sohbet|[çc][oö]zd[uü][gğ][uü]n)",
        clean,
    ):
        return False
    return bool(_FILE_SEND_VERB_RE.search(clean) and _FILE_SEND_NOUN_RE.search(clean))


def _normalize_match_key(s: str) -> str:
    tr_map = str.maketrans("çğıöşüÇĞİÖŞÜ", "cgiosuCGIOSU")
    return re.sub(r"[^a-z0-9]", "", s.translate(tr_map).lower())


def find_workspace_files_for_send(
    workspace_root: Union[str, Path],
    query: str,
    course: str = "",
    limit: int = 5,
) -> List[Dict[str, Any]]:
    root_res = Path(workspace_root).resolve()
    if not root_res.is_dir():
        return []

    wanted_exts: set[str] = set()
    for rx, exts in _EXT_HINT_PATTERNS:
        if rx.search(query):
            wanted_exts.update(exts)

    wants_solution = bool(re.search(r"(?i)([çc][oö]z[uü]m|teslim|final|rapor|sonu[çc]|paket)", query))
    wants_raw = bool(re.search(r"(?i)(soru|f[oö]y|ham|orijinal|slayt|ders\s+not)", query))

    # Extract meaningful tokens (including compound ones like hw5, p3.1, 414, 415)
    stop_extra = _STOPWORDS_TR | {
        "bana", "gonder", "gönder", "yolla", "paylas", "paylaş", "indir", "at", "ver",
        "dosya", "dosyasini", "dosyasını", "pdfini", "pdfi", "pdf", "exceli", "excelini",
        "excel", "cozum", "çözüm", "cozumunu", "çözümünü", "lutfen", "lütfen", "hemen",
        "misin", "mısın", "atar", "verir", "getir",
    }
    raw_tokens = re.findall(r"[A-Za-z0-9çğıöşüÇĞİÖŞÜ._\-]{2,}", query)
    # Also combine adjacent letter+number tokens like "hw 5" -> "hw5", "p 3.1" -> "p3.1"
    combined = re.findall(r"(?i)\b(hw|p|mt|q|ch|lab)\s*([0-9]+(?:\.[0-9]+)?)\b", query)
    norm_tokens: List[str] = []
    for a, b in combined:
        k = _normalize_match_key(f"{a}{b}")
        if k and k not in norm_tokens:
            norm_tokens.append(k)
    for tok in raw_tokens:
        tl = tok.lower()
        if tl in stop_extra:
            continue
        nk = _normalize_match_key(tok)
        if len(nk) >= 2 and nk not in norm_tokens:
            norm_tokens.append(nk)

    search_roots = [root_res / course] if (course and (root_res / course).is_dir()) else [root_res]
    scored: List[Tuple[int, float, Dict[str, Any]]] = []
    max_bytes = 50 * 1024 * 1024

    for sr in search_roots:
        for p in sr.rglob("*"):
            if not p.is_file():
                continue
            if any(part.startswith(".") or part in ("node_modules", "__pycache__", "eski dersler") for part in p.parts):
                continue
            # Old versions ("<ad> (<tarih> <sebep> oncesi).ext") are backups, never the file to send (TG-029).
            if "_Eski_Versiyonlar" in p.parts or re.search(r"(?i)\boncesi\)\.\w+$", p.name):
                continue
            ext = p.suffix.lower()
            if ext not in _SENDABLE_EXTS:
                continue
            try:
                st = p.stat()
            except OSError:
                continue
            if st.st_size <= 0 or st.st_size > max_bytes:
                continue

            try:
                rel = str(p.resolve().relative_to(root_res)).replace("\\", "/")
            except Exception:
                rel = p.name
            norm_name = _normalize_match_key(p.stem)
            norm_rel = _normalize_match_key(rel)

            score = 0
            matched_tokens = 0
            for tk in norm_tokens:
                if tk in norm_name:
                    score += 8
                    matched_tokens += 1
                elif tk in norm_rel:
                    score += 4
                    matched_tokens += 1

            if norm_tokens and matched_tokens == 0:
                continue

            if wanted_exts:
                if ext in wanted_exts:
                    score += 12
                else:
                    score -= 6

            rel_low = rel.lower()
            if "01_odtuclass_teslim" in rel_low or "pdf/odev_ve_projeler" in rel_low or "pdf/konu_anlatimlari" in rel_low or "sinav_paketleri" in rel_low:
                score += 6
            if wants_solution and ("00_ham_materyaller" in rel_low or "resmi_sablon" in rel_low):
                score -= 7
            if wants_raw and "00_ham_materyaller" in rel_low:
                score += 4
            if "calisma" in norm_name or "tmp" in norm_name or "backup" in norm_name:
                score -= 5

            if score <= 0:
                continue
            scored.append(
                (
                    score,
                    st.st_mtime,
                    {
                        "name": p.name,
                        "relPath": rel,
                        "absPath": str(p.resolve()),
                        "sizeBytes": st.st_size,
                        "ext": ext,
                        "score": score,
                    },
                )
            )

    scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return [item for _, _, item in scored[:limit]]


def _handle_file_send_request(
    text: str,
    *,
    courses: Sequence[str],
    workspace_root: Optional[Union[str, Path]],
    chat_key: Any = None,
    wake_prefix: str = "",
) -> Dict[str, Any]:
    if not workspace_root or not Path(workspace_root).is_dir():
        return {
            "ok": False,
            "mode": "file_send",
            "intent": "file_send",
            "text": f"{wake_prefix}⚠️ Çalışma alanı bulunamadı.",
            "message": "Workspace not found.",
        }
    mem = _get_chat_memory(chat_key)
    detected_course = _detect_course_in_text(text, courses) or str(mem.get("last_course") or "")
    matches = find_workspace_files_for_send(workspace_root, text, course=detected_course, limit=5)
    if not matches and detected_course:
        matches = find_workspace_files_for_send(workspace_root, text, course="", limit=5)

    if not matches:
        return {
            "ok": False,
            "mode": "file_send",
            "intent": "file_send",
            "tokens_used": 0,
            "text": f"{wake_prefix}🔍 '{text.strip()[:80]}' ile eşleşen gönderilebilir dosya bulunamadı.",
            "message": "Dosya bulunamadı.",
        }

    # Direct send if unique or clearly best match
    top = matches[0]
    if len(matches) == 1 or (top["score"] >= matches[1]["score"] + 4):
        size_kb = top["sizeBytes"] / 1024.0
        size_txt = f"{size_kb/1024.0:.2f} MB" if size_kb >= 1024.0 else f"{size_kb:.1f} KB"
        if detected_course:
            _update_chat_memory(chat_key, course=detected_course, files=[top["relPath"]], user_text=text.strip())
        return {
            "ok": True,
            "mode": "file_send",
            "intent": "file_send",
            "tokens_used": 0,
            "course": detected_course or None,
            "send_document_path": top["absPath"],
            "text": f"{wake_prefix}📎 Gönderiliyor: {top['name']} ({size_txt})\n📂 {top['relPath']}",
            "message": f"Gönderiliyor: {top['name']}",
        }

    # Multiple close matches -> let user pick via inline buttons
    buttons: List[List[Dict[str, str]]] = []
    lines = [f"{wake_prefix}📂 Birden fazla eşleşen dosya bulundu. Göndermemi istediğinizi seçin:"]
    with _PENDING_FILE_SEND_LOCK:
        if len(_PENDING_FILE_SEND_MAP) > 60:
            for old_k in list(_PENDING_FILE_SEND_MAP.keys())[:30]:
                _PENDING_FILE_SEND_MAP.pop(old_k, None)
        for idx, m in enumerate(matches, start=1):
            tok = uuid.uuid4().hex[:8]
            _PENDING_FILE_SEND_MAP[tok] = m["absPath"]
            size_kb = m["sizeBytes"] / 1024.0
            size_txt = f"{size_kb/1024.0:.1f} MB" if size_kb >= 1024.0 else f"{size_kb:.0f} KB"
            lines.append(f"{idx}. {m['relPath']} ({size_txt})")
            buttons.append([{"text": f"📎 {idx}. {m['name'][:42]}", "callback_data": f"fs:dl:{tok}"}])

    return {
        "ok": True,
        "mode": "file_send",
        "intent": "file_send",
        "tokens_used": 0,
        "course": detected_course or None,
        "buttons": buttons,
        "text": "\n".join(lines),
        "message": "Dosya seçimi bekleniyor.",
    }


def _detect_course_in_text(text: str, courses: Sequence[str], *, allow_bare_digits: bool = True) -> str:
    if not text:
        return ""
    low = text.lower()
    # 1) Explicit course code matches (e.g. "XX_101", "XX 101", "XX101") — pick earliest occurrence in text
    explicit_matches: List[Tuple[int, str]] = []
    for c in courses:
        cl = c.lower()
        for variant in (cl, cl.replace("_", " "), cl.replace("_", "-")):
            pos = low.find(variant)
            if pos != -1:
                explicit_matches.append((pos, c))
        # Match compact form like "xx101" with word boundary
        compact = cl.replace("_", "")
        m_compact = re.search(rf"(?<![a-z0-9]){re.escape(compact)}(?![0-9])", low)
        if m_compact:
            explicit_matches.append((m_compact.start(), c))
    if explicit_matches:
        explicit_matches.sort(key=lambda x: x[0])
        return explicit_matches[0][1]

    # Generic department + 3-digit code (e.g. "ABC 101")
    m_code = re.search(r"\b(ME|ENG|EE|CS|MATH)[\s_\-]?(\d{3})\b", text, re.IGNORECASE)
    if m_code:
        return f"{m_code.group(1).upper()}_{m_code.group(2)}"

    # 2) Bare 3-digit course numbers (e.g. "101", "101f26phase1.pdf") — only when allowed and not a physical quantity!
    if allow_bare_digits:
        _unit_after_re = r"(?!\s*(?:k|°c|°f|pa|kpa|mpa|gpa|bar|n|kn|mn|m|mm|cm|km|kg|g|mg|s|ms|hz|khz|mhz|w|kw|mw|j|kj|mj|v|mv|a|ma|rpm|rad|deg|%)\b)"
        digit_matches: List[Tuple[int, str]] = []
        for c in courses:
            digits = re.sub(r"[^0-9]", "", c)
            if digits and len(digits) >= 3:
                m_dig = re.search(rf"(?<!\d){re.escape(digits)}(?!\d){_unit_after_re}", low)
                if m_dig:
                    digit_matches.append((m_dig.start(), c))
        if digit_matches:
            digit_matches.sort(key=lambda x: x[0])
            return digit_matches[0][1]

    return ""


# System / automation scope (no course): the message is about the engine itself, not course content.
# "sistem" is excluded when it is the engineering term (system-dynamics courses: "sistem dinamiği", "sistem modeli" ...).
_SYSTEM_NOUN_RE = re.compile(
    r"(?i)("
    r"\bsistem(?!\s*(?:dinami|model|matris|denklem|yan[ıi]t|cevab|tepki|parametre|tanımlama|tanimlama|kimli|fonksiyon|transfer|blok|[çc]izge|grafi))|"
    r"otomasyon|izleyici|watcher|\bbot(?:u|un|a|ta|tan|lar|daki)?\b|telegram|zamanlay[ıi]c[ıi]|zamanlanm[ıi][sş]\s+g[oö]rev|"
    r"g[oö]rev\s+zamanlay|scheduler|\bpanel(?:i|e|de|den|in)?\b|dashboard|\blog(?:u|lar|da|lara)?\b|k[oö]k\s+neden|"
    r"\bbetik|\bscript|\bskill|beceri(?:si|ler|yi)?\b|model\s+zinciri|sa[gğ]l[ıi]k\s+bek[çc]isi|\bagy\b|claude\s+code|"
    r"son\s+\d+\s+g[oö]rev|g[oö]revler(?:i)?\s+ba[sş]ar[ıi]s[ıi]z|ba[sş]ar[ıi]s[ıi]z\s+mesaj"
    r")"
)
_SYSTEM_ACTION_RE = re.compile(
    r"(?i)("
    r"d[uü]zelt|[çc][oö]z\b|[çc][oö]z[uü]n|[çc][oö]zs|de[gğ]i[sş]tir|geli[sş]tir|iyile[sş]tir|onar|ekle\b|ekleyin|kald[ıi]r|"
    r"g[uü]ncelle|yeniden\s+ba[sş]lat|ayarla|belirle|incele\s+ve|analiz\s+et|"
    r"izin\s+veriyorum|yetki\s+veriyorum|sistem\s+y[oö]netimi"
    r")"
)


_TELEGRAM_DELIVERY_RE = re.compile(
    r"(?i)\btelegram'?d[ae]n\s+(?:\S+\s+){0,3}(?:at|g[oö]nder|yolla|ilet|payla[sş]|ver)\w*|"
    r"(?i)\btelegram'?[ae]\s+(?:\S+\s+){0,3}(?:at|g[oö]nder|yolla|ilet|payla[sş]|ver)\w*"
)


def is_system_scope_request(text: str) -> bool:
    """True when the user asks to fix/change/develop the automation system itself (bot, watcher,
    scheduler, panel, logs ...) rather than course content. Course numbers inside such a message
    (e.g. "310 projesini bitirip 414'e geçiyor") describe the subject, not the target course."""
    clean = str(text or "").strip()
    if not clean:
        return False
    # Delivery phrases like "telegramdan at pdfi" / "telegrama gönder" specify the delivery channel,
    # not a request to modify the Telegram bot itself.
    cleaned_for_scope = _TELEGRAM_DELIVERY_RE.sub(" ", clean)
    return bool(_SYSTEM_NOUN_RE.search(cleaned_for_scope) and _SYSTEM_ACTION_RE.search(cleaned_for_scope))


def _dev_session_kind(text: str) -> str:
    return "bakim" if re.search(
        r"(?i)(hata|ba[sş]ar[ıi]s[ıi]z|k[oö]k\s+neden|d[uü]zelt|onar|[çc][oö]k|[çc]al[ıi][sş]m[ıi]yor|tak[ıi]l)", str(text or "")
    ) else "gelistir"


def classify_intent(text: str, courses: Sequence[str] = ()) -> str:
    """Classify free-text message into `cancel_action`, Path A (`content_query`), Path B (`agent_dispatch`), or Path C (`system_status_help`)."""
    clean = str(text or "").strip()
    if not clean:
        return "system_status_help"
    if _CANCEL_PATTERNS.search(clean):
        return "cancel_action"
    # Automation-system work (bot / watcher / scheduler / panel) -> dev session, never a course job
    if is_system_scope_request(clean):
        return "system_task"
    # Explicit system / command help queries -> Path C
    if _PATH_C_PATTERNS.search(clean) and not _PATH_B_PATTERNS.search(clean):
        return "system_status_help"
    # Action / delegation / mutation requests -> Path B (requires inline approval)
    if _PATH_B_PATTERNS.search(clean):
        return "agent_dispatch"
    # Course/content/exam/homework/formula questions -> Path A (FTS5 + file read)
    detected_course = _detect_course_in_text(clean, courses)
    content_hints = re.search(
        r"(?i)(paket|[oö]rnek|syllabus|notlar|form[uü]l|teorem|[çc][oö]z[uü]m|[oö]dev|soru|b[oö]l[uü]m|konu|mt1|mt2|final|midterm|vize|lecture|lect|chapter|yerine\s+koyma|termodinamik|matris|lu\s+ayr)",
        clean,
    )
    if detected_course or content_hints:
        return "content_query"
    # Default to Path A if it looks like a technical question (>3 words), else Path C
    if len(clean.split()) >= 4 and "?" in clean:
        return "content_query"
    return "system_status_help"


def _extract_search_keywords(text: str) -> List[str]:
    tokens = re.findall(r"[A-Za-z0-9çğıöşüÇĞİÖŞÜ._\-]{2,}", text)
    out: List[str] = []
    for tok in tokens:
        tl = tok.lower()
        if tl in _STOPWORDS_TR:
            continue
        if tl not in [x.lower() for x in out]:
            out.append(tok)
    return out[:8]


def _local_search_workspace_files(
    workspace_root: Path,
    query: str,
    course: str = "",
    limit: int = 5,
) -> List[Dict[str, Any]]:
    """Fallback local keyword search across `.md` and `.tex` files when FTS5 API is unavailable or empty."""
    keywords = [k.lower() for k in _extract_search_keywords(query)]
    if not keywords:
        return []
    root_res = Path(workspace_root).resolve()
    search_roots = [root_res / course] if (course and (root_res / course).is_dir()) else [root_res]
    scored: List[Tuple[int, Dict[str, Any]]] = []

    for sr in search_roots:
        for p in sr.rglob("*"):
            if not p.is_file() or p.suffix.lower() not in (".md", ".tex"):
                continue
            if any(part.startswith(".") for part in p.parts):
                continue
            try:
                if p.stat().st_size > 1_500_000:
                    continue
                content = p.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            low_content = content.lower()
            low_name = p.name.lower()
            score = 0
            first_pos = -1
            for kw in keywords:
                if kw in low_name:
                    score += 4
                pos = low_content.find(kw)
                if pos != -1:
                    score += 2
                    if first_pos == -1 or pos < first_pos:
                        first_pos = pos
            if score <= 0:
                continue
            start = max(0, first_pos - 220) if first_pos >= 0 else 0
            end = min(len(content), start + 900)
            excerpt = content[start:end].strip()
            try:
                rel = str(p.resolve().relative_to(root_res)).replace("\\", "/")
            except Exception:
                rel = p.name
            inferred_course = rel.split("/", 1)[0] if "/" in rel else course
            scored.append(
                (
                    score,
                    {
                        "course": inferred_course,
                        "fileName": p.name,
                        "relPath": rel,
                        "absPath": str(p.resolve()),
                        "snippet": excerpt,
                        "score": score,
                    },
                )
            )

    scored.sort(key=lambda x: x[0], reverse=True)
    return [item for _, item in scored[:limit]]


def _search_content_context(
    query: str,
    *,
    course: str,
    dashboard_url: Optional[str],
    workspace_root: Optional[Union[str, Path]],
    limit: int = 5,
) -> List[Dict[str, Any]]:
    """Query FTS5 `/api/search` first, then augment with local `.md`/`.tex` file search."""
    base_url = _normalize_dashboard_url(dashboard_url)
    keywords = _extract_search_keywords(query)
    fts_query = " ".join(keywords[:5]) if keywords else query.strip()

    results: List[Dict[str, Any]] = []
    seen_paths: set = set()

    if fts_query:
        params: Dict[str, Any] = {"q": fts_query, "top": limit}
        if course:
            params["course"] = course
        ok, _code, data, _err = _http_json(
            "GET",
            f"{base_url}/api/search?{urllib.parse.urlencode(params)}",
            timeout=6,
        )
        if ok and isinstance(data, dict):
            raw_hits = data.get("results") or data.get("hits") or data.get("items") or []
            for h in raw_hits:
                if not isinstance(h, dict):
                    continue
                rp = str(h.get("relPath") or h.get("path") or h.get("fileName") or "").strip()
                if rp and rp.lower() not in seen_paths:
                    seen_paths.add(rp.lower())
                    results.append(h)

    if len(results) < 3 and workspace_root is not None:
        local_hits = _local_search_workspace_files(
            Path(workspace_root), query, course=course, limit=limit
        )
        for lh in local_hits:
            rp = str(lh.get("relPath") or "").lower()
            if rp not in seen_paths:
                seen_paths.add(rp)
                results.append(lh)
            if len(results) >= limit:
                break

    return results[:limit]


def _build_agent_dispatch_card(
    user_text: str,
    *,
    courses: Sequence[str],
    dashboard_url: Optional[str],
    workspace_root: Optional[Union[str, Path]],
    config: Optional[Dict[str, Any]] = None,
    chat_key: Any = None,
) -> Dict[str, Any]:
    """Build structured Path B agent task card + model selection buttons with chat memory."""
    mem = _get_chat_memory(chat_key)
    # If user just uploaded a file into Telegram inbox and immediately ran /ajan, claim it automatically!
    claimed_inbox: Optional[Dict[str, Any]] = None
    pending_inbox_tok = str(mem.get("last_inbox_token") or "").strip()
    if pending_inbox_tok:
        claimed_inbox = claim_inbox_file_for_agent(workspace_root, pending_inbox_tok)
        if claimed_inbox:
            _update_chat_memory(chat_key, inbox_token="", inbox_file_name="")
    if claimed_inbox is None:
        # File set aside earlier with "🤖 Ajan" (ib:ag): it sits in telegram_agent_files (TG-031).
        for lf in mem.get("last_files") or []:
            lf_s = str(lf or "").strip()
            if "telegram_agent_files" in lf_s.replace("\\", "/"):
                claimed_inbox = {
                    "relPath": lf_s,
                    "fileName": Path(lf_s).name,
                    "selectedCourse": str(mem.get("last_course") or "").strip(),
                }
                break

    explicit_course = _detect_course_in_text(user_text, courses)
    if not explicit_course and claimed_inbox:
        explicit_course = claimed_inbox.get("selectedCourse") or _detect_course_in_text(claimed_inbox["fileName"], courses)
    last_course = str(mem.get("last_course") or "").strip()
    last_reply_ctx = str(mem.get("last_reply") or "").strip()
    reply_marked_ambiguous = bool(re.search(r"\[DERS:\s*BEL[İI]RS[İI]Z\]", last_reply_ctx, re.IGNORECASE))
    if not explicit_course and last_reply_ctx and not reply_marked_ambiguous:
        explicit_course = _detect_course_in_text(last_reply_ctx, courses, allow_bare_digits=False)
    low = user_text.lower()
    refers_to_chat = bool(
        re.search(r"(?i)(bu\s+sohbet|az\s+[oö]nce|[çc][oö]zd[uü][gğ][uü]n|yukar[ıi]da|[çc][oö]z[uü]m[uü]|bu\s+soru)", user_text)
    )

    def _pick_course_from_hits(hit_list: Sequence[Dict[str, Any]]) -> str:
        votes: Dict[str, int] = {}
        first_seen: Dict[str, int] = {}
        for idx, h in enumerate(hit_list):
            hc = str(h.get("course") or "").strip()
            if not hc:
                rp = str(h.get("relPath") or h.get("path") or "").replace("\\", "/")
                first_part = rp.split("/", 1)[0] if "/" in rp else ""
                if first_part in courses:
                    hc = first_part
            if hc and hc in courses:
                votes[hc] = votes.get(hc, 0) + 1
                first_seen.setdefault(hc, idx)
        if not votes:
            return ""
        return max(votes.keys(), key=lambda c_key: (votes[c_key], -first_seen[c_key]))

    _generic_dispatch_words = _STOPWORDS_TR | {
        "soru", "soruyu", "sorular", "soruları", "çöz", "coz", "çözüp", "cozup",
        "çözüm", "cozum", "çözümü", "cozumu", "çözdüğün", "cozdugun",
        "pdf", "latex", "tex", "olarak", "gönder", "gonder", "at", "yolla",
        "bana", "sohbet", "sohbetteki", "kullan", "hazırla", "hazirla",
        "oluştur", "olustur", "üret", "uret", "derle", "düzenle", "duzenle",
        "dosya", "dosyayı", "dosyayi", "ödev", "odev", "ödevi", "odevi",
    }

    # Smart course & target file resolution (NO silent default fallback to courses[0]!):
    # 1) Explicit course mentioned in user_text, inbox file, or previous assistant reply
    # 2) FTS5/local search using technical content of last_reply_ctx (when reply isn't marked ambiguous)
    # 3) Global FTS5 search using non-generic keywords of user_text
    # 4) Previous chat turn's active course ONLY when user explicitly refers to previous chat and reply wasn't ambiguous
    # 5) If still unknown -> course = "" (ask user to choose via inline buttons!)
    if explicit_course:
        course = explicit_course
        hits = _search_content_context(
            user_text, course=course, dashboard_url=dashboard_url, workspace_root=workspace_root, limit=3
        )
    else:
        hits = []
        inferred_from_hits = ""
        if last_reply_ctx and not reply_marked_ambiguous:
            reply_hits = _search_content_context(
                last_reply_ctx[:900], course="", dashboard_url=dashboard_url, workspace_root=workspace_root, limit=5
            )
            inferred_from_hits = _pick_course_from_hits(reply_hits)
            if reply_hits:
                hits = reply_hits

        non_generic_user_kw = [
            tok for tok in _extract_search_keywords(user_text)
            if tok.lower() not in _generic_dispatch_words
        ]
        if not inferred_from_hits and non_generic_user_kw:
            user_hits = _search_content_context(
                " ".join(non_generic_user_kw), course="", dashboard_url=dashboard_url, workspace_root=workspace_root, limit=4
            )
            inferred_from_hits = _pick_course_from_hits(user_hits)
            if not hits and user_hits:
                hits = user_hits

        if inferred_from_hits:
            course = inferred_from_hits
        elif last_course and refers_to_chat and not reply_marked_ambiguous:
            course = last_course
            scoped_hits = _search_content_context(
                user_text, course=last_course, dashboard_url=dashboard_url, workspace_root=workspace_root, limit=3
            )
            if scoped_hits:
                hits = scoped_hits
        else:
            course = ""

    # Infer skill. The follow-up card appends "(bu sohbetteki çözümü kullan)"; its "çöz" must not
    # turn every approved task into homework, so keyword checks run on the text without it.
    low = low.replace("(bu sohbetteki çözümü kullan)", "").strip()
    has_pdf_kw = any(k in low for k in ("latex", "pdflatex", "pdf olarak", "pdf oluştur", "pdf olustur", "pdf üret", "pdf uret", "pdf at", "pdf gönder", "pdf gonder", "pdf iste"))
    has_hw_kw = any(k in low for k in ("ödev", "odev", "soru", "hw", "homework", "problem", "çöz", "coz"))
    project_file_rel = ""
    if course and workspace_root is not None:
        _pf = Path(workspace_root) / course / "04_Proje" / "proje_kisitlari.json"
        _proj_ctx = f"{low}\n{str(last_reply_ctx or '').lower()}"
        if _pf.is_file() and re.search(r"\bfaz\s*\d|04_proje|proje_kisitlari|\bproje", _proj_ctx):
            project_file_rel = f"{course}/04_Proje/proje_kisitlari.json"
    if project_file_rel:
        # Project phase work: route as a project job so the dashboard applies the progress
        # watchdog, hard cap and kaldigi_yer checkpoint instead of the 900 s homework limit.
        skill = f"{course.lower()}-proje"
    elif has_pdf_kw and has_hw_kw:
        skill = "soru-cozucu + latex-asistan-v2"
    elif has_pdf_kw:
        skill = "latex-asistan-v2"
    elif any(k in low for k in ("paket", "mt1", "mt2", "syllabus", "kapsam", "sınav", "sinav")):
        skill = "sinav-paketi"
    elif _profile_course_skill(course, low):
        skill = _profile_course_skill(course, low)
    elif has_hw_kw:
        skill = "soru-cozucu"
    elif any(k in low for k in ("sunum", "slayt", "pptx")):
        skill = "pptx-sunum-asistani"
    else:
        skill = "konu-anlatimi"

    # Resolve model from config
    cfg_models = config.get("models") if isinstance(config, dict) and isinstance(config.get("models"), dict) else {}
    model = str(cfg_models.get("audit_primary") or "gemini-4-neon-medium").strip()
    if any(k in low for k in ("derin", "detaylı", "karşılaştır", "syllabus", "kontrol")):
        model = "gemini-4-neon-high"

    last_media_ctx = [p for p in (mem.get("last_media_files") or []) if p and Path(str(p)).is_file()]

    target_files: List[str] = []
    if project_file_rel:
        target_files.append(project_file_rel)
    if claimed_inbox and claimed_inbox.get("relPath"):
        target_files.append(claimed_inbox["relPath"])
    if refers_to_chat and last_media_ctx:
        for mp in last_media_ctx:
            if mp not in target_files:
                target_files.append(mp)
    if not (refers_to_chat and last_reply_ctx):
        for h in hits:
            rp = str(h.get("relPath") or h.get("path") or "").strip()
            if project_file_rel and "/04_proje/" not in rp.replace("\\", "/").lower():
                continue
            if rp and rp not in target_files:
                target_files.append(rp)
    if not target_files and mem.get("last_files") and (not explicit_course or explicit_course == last_course):
        target_files = list(mem["last_files"])[:3]

    # Attach previous conversation context (including last assistant reply so agent never loses the solved content!)
    prompt_to_send = user_text.strip()
    prev_turns = [t for t in (mem.get("recent_turns") or []) if t and t != prompt_to_send]
    ctx_parts: List[str] = []
    if prev_turns and (not explicit_course or explicit_course == last_course or refers_to_chat):
        ctx_parts.append("Önceki kullanıcı mesajları:\n" + "\n".join(f"- {t}" for t in prev_turns[-2:]))
    if last_reply_ctx and (refers_to_chat or not explicit_course or explicit_course == last_course):
        ctx_parts.append("Önceki sohbette üretilen yanıt/çözüm (bunu esas al):\n" + last_reply_ctx[:5000])
    if ctx_parts:
        prompt_to_send = f"{prompt_to_send}\n\n" + "\n\n".join(ctx_parts)

    _update_chat_memory(chat_key, course=course, files=target_files, user_text=user_text.strip())

    token = uuid.uuid4().hex[:10]
    spec = {
        "course": course,
        "skill": skill,
        "model": model,
        "targetFiles": target_files,
        "prompt": prompt_to_send,
        "userText": user_text.replace("(bu sohbetteki çözümü kullan)", "").strip(),
        "notifyTelegram": True,
        "source": "telegram",
    }
    with _PENDING_DISPATCH_LOCK:
        if len(_PENDING_DISPATCH_MAP) >= 128:
            oldest = next(iter(_PENDING_DISPATCH_MAP))
            _PENDING_DISPATCH_MAP.pop(oldest, None)
        _PENDING_DISPATCH_MAP[token] = spec

    inbox_note = (
        f"\n📎 Az önce attığınız `{claimed_inbox['fileName']}` dosyası otomatik olarak göreve eklendi ve kuyruğa alınması iptal edildi."
        if claimed_inbox
        else ""
    )
    files_desc = ", ".join(Path(f).name for f in target_files) if target_files else "(Ders klasörü geneli)"

    if not course:
        c_rows: List[List[Dict[str, str]]] = []
        row_buf: List[Dict[str, str]] = []
        for c_name in list(courses)[:9]:
            row_buf.append({"text": f"📂 {c_name}", "callback_data": f"dp:sc:{c_name}:{token}"})
            if len(row_buf) == 3:
                c_rows.append(row_buf)
                row_buf = []
        if row_buf:
            c_rows.append(row_buf)
        c_rows.append([
            {"text": "🛠️ Sistem (ders yok)", "callback_data": f"dp:sys:{token}"},
            {"text": "❌ İptal", "callback_data": f"dp:cn:{token}"},
        ])
        ask_text = (
            "❓ Ajan Görev Devri — Hedef Ders Belirlenemedi:\n"
            f"• Beceri: {skill}\n"
            f"• Görev: {user_text.strip()[:280]}"
            f"{inbox_note}\n\n"
            "Varsayılan ders ataması kapalıdır. Yanlış derse dosya yazmamak için önce aşağıdan doğru dersi seçin (ardından model seçimi açılacak). Görev otomasyon sistemiyle ilgiliyse '🛠️ Sistem (ders yok)' seçin:"
        )
        return {
            "ok": True,
            "mode": "agent_dispatch_course_prompt",
            "intent": "agent_dispatch",
            "requires_approval": True,
            "needs_course": True,
            "dispatch_token": token,
            "spec": spec,
            "buttons": c_rows,
            "text": ask_text,
            "message": ask_text,
        }

    card_text = (
        "🤖 Ajan Görev Devri — Model Seçin:\n"
        f"• Ders: {course}\n"
        f"• Hedef Dosya(lar): {files_desc}\n"
        f"• Beceri: {skill}\n"
        f"• Görev: {user_text.strip()[:280]}"
        f"{inbox_note}\n\n"
        "Hangi modelle başlatılsın? (Claude Opus: projeler / Helium: hızlı / Neon: derin analiz)"
    )
    buttons = [
        [
            {"text": "🟣 Claude Opus (Proje)", "callback_data": f"dp:rm:co:{token}"},
            {"text": "⚡ Helium (Hızlı)", "callback_data": f"dp:rm:h:{token}"},
        ],
        [
            {"text": "🧠 Neon (Derin)", "callback_data": f"dp:rm:n:{token}"},
            {"text": "🔥 Neon High", "callback_data": f"dp:rm:nh:{token}"},
        ],
        [
            {"text": f"📂 Ders: {course}", "callback_data": f"dp:crs:{token}"},
            {"text": "🛠️ Sistem (ders yok)", "callback_data": f"dp:sys:{token}"},
        ],
        [{"text": "❌ İptal", "callback_data": f"dp:cn:{token}"}],
    ]
    return {
        "ok": True,
        "mode": "agent_dispatch_proposal",
        "intent": "agent_dispatch",
        "requires_approval": True,
        "needs_course": False,
        "dispatch_token": token,
        "spec": spec,
        "buttons": buttons,
        "text": card_text,
        "message": card_text,
    }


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


def _parse_model_spec(model_spec: str) -> Tuple[str, str, str]:
    raw = str(model_spec or "").strip()
    m_claude = re.match(r"^claude:([^:]+)(?::([^:]+))?$", raw, re.IGNORECASE)
    if m_claude:
        return "claude", m_claude.group(1).strip(), (m_claude.group(2) or "").strip()
    m_agy = re.match(r"^agy:(.+)$", raw, re.IGNORECASE)
    if m_agy:
        return "agy", m_agy.group(1).strip(), ""
    return "agy", raw, ""


def _resolve_claude_executable(claude_exe_cfg: str = "auto") -> Optional[str]:
    cand = str(claude_exe_cfg or "auto").strip()
    if cand and cand.lower() != "auto":
        p = Path(os.path.expandvars(cand))
        return str(p) if p.is_file() else None
    found = shutil.which("claude") or shutil.which("claude.exe")
    if found:
        return found
    user_prof = os.environ.get("USERPROFILE", "").strip()
    if user_prof:
        local_bin = Path(user_prof) / ".local" / "bin" / "claude.exe"
        if local_bin.is_file():
            return str(local_bin)
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app:
        local_cand = Path(local_app) / "Programs" / "claude" / "claude.exe"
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
            cid = obj.get("conversation_id") or obj.get("session_id")
            if obj.get("is_error") is True:
                return None, (str(cid).strip() if cid is not None else None)
            resp = obj.get("response")
            if resp is None:
                resp = obj.get("result")
            return (
                str(resp).strip() if resp is not None else None,
                str(cid).strip() if cid is not None else None,
            )
    return text, None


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


def _kill_process_tree(pid: int) -> None:
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(pid)],
                capture_output=True, timeout=20,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        else:
            os.kill(pid, 9)
    except Exception as exc:  # pragma: no cover - best effort
        logger.warning("kill_process_tree(%s) failed: %s", pid, exc)


# --- User stop of a running model job (TG-028) ---
# A stopped job must not be retried with the next model in the chain or as a fresh conversation.
_CHAIN_CANCEL_AT: float = 0.0
# Exit codes of a hard kill on Windows: Stop-Process / TerminateProcess(-1), Ctrl+C / console close.
_KILL_EXIT_CODES = {-1, 4294967295, 3221225786, -9, 137}


def _bot_child_model_pids() -> List[int]:
    """agy.exe / claude.exe processes started by this bot process (its model jobs)."""
    if os.name != "nt":
        return []
    ps = (
        f"@(Get-CimInstance Win32_Process -Filter \"ParentProcessId={os.getpid()}\" | "
        "Where-Object { $_.Name -match '^(agy|claude)\\.exe$' } | ForEach-Object { $_.ProcessId }) -join ','"
    )
    try:
        out = subprocess.run(
            ["powershell.exe", "-NoProfile", "-Command", ps],
            capture_output=True, text=True, timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).stdout
    except Exception:
        return []
    return [int(x) for x in re.findall(r"\d+", out or "")]


def request_chain_cancel() -> List[int]:
    """Mark running chains as cancelled and kill this bot's model processes. Returns killed PIDs."""
    global _CHAIN_CANCEL_AT
    _CHAIN_CANCEL_AT = time.time()
    pids = _bot_child_model_pids()
    for pid in pids:
        _kill_process_tree(pid)
    return pids


def _attempt_was_cancelled(attempt_started: float, rc: int, stdout: str, stderr: str) -> bool:
    if _CHAIN_CANCEL_AT >= attempt_started:
        return True
    return rc in _KILL_EXIT_CODES and not (stdout or "").strip() and not (stderr or "").strip()


def _run_watched_process(
    args: List[str],
    run_kwargs: Dict[str, Any],
    *,
    hard_timeout: int,
    watchdog: Callable[[float], Optional[str]],
    first_check_sec: int,
    interval_sec: int,
) -> Tuple[int, str, str, bool, str]:
    """Run a long agent job under a progress watchdog instead of a fixed timeout.

    The watchdog is called at `first_check_sec` and then every `interval_sec`; it returns None to
    let the job continue or a short reason to stop it. `hard_timeout` is an absolute ceiling.
    Returns (rc, stdout, stderr, stopped, stop_reason).
    """
    popen_kwargs = {k: v for k, v in run_kwargs.items() if k not in ("capture_output", "timeout")}
    proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **popen_kwargs)
    started = time.time()
    next_check = float(max(5, first_check_sec))
    stop_reason = ""
    while True:
        elapsed = time.time() - started
        wait = max(1.0, min(next_check, float(hard_timeout)) - elapsed)
        try:
            out, err = proc.communicate(timeout=wait)
            return proc.returncode, out or "", err or "", False, ""
        except subprocess.TimeoutExpired:
            pass
        elapsed = time.time() - started
        if elapsed >= hard_timeout:
            stop_reason = f"mutlak ust sinir ({int(hard_timeout // 60)} dk)"
            break
        if elapsed >= next_check:
            try:
                verdict = watchdog(elapsed)
            except Exception as exc:
                logger.warning("Agent watchdog error (job continues): %s", exc)
                verdict = None
            if verdict:
                stop_reason = str(verdict)
                break
            next_check = elapsed + max(5, interval_sec)
    _kill_process_tree(proc.pid)
    try:
        out, err = proc.communicate(timeout=30)
    except Exception:
        out, err = "", ""
    return 1, out or "", f"{err or ''}\n[watchdog] {stop_reason}".strip(), True, stop_reason


def _model_label(model_id: str) -> str:
    return _CHAT_MODEL_LABEL_BY_ID.get(str(model_id or ""), str(model_id or "?"))


def _model_fallback_note(requested: str, run_res: Dict[str, Any]) -> str:
    """One-line warning when the selected model did not answer, so a fallback is never silent."""
    if not run_res or not run_res.get("ok"):
        return ""
    used = str(run_res.get("model") or "")
    if not requested or not used or used == requested:
        return ""
    reason = ""
    for sk in run_res.get("skipped_models") or []:
        if isinstance(sk, dict) and sk.get("model") == requested:
            reason = str(sk.get("reason") or "")
            break
    if not reason:
        reason = "yanıt vermedi"
    hint = ""
    if _parse_model_spec(requested)[0] != "claude" and requested.lower().startswith("claude-") and "kota" in reason:
        hint = " agy'nin Claude kotası dolu olabilir; /model → 🟣 (Claude Code) seçeneğini deneyebilirsiniz."
    return f"⚠️ Seçili model {_model_label(requested)} kullanılamadı ({reason}) → {_model_label(used)} ile yanıtlandı.{hint}"


def _with_model_fallback_note(res: Dict[str, Any], requested: str) -> Dict[str, Any]:
    """Append the fallback note to a dev-session result (run_dev_turn exposes skipped_models)."""
    if not isinstance(res, dict):
        return res
    note = _model_fallback_note(requested, {"ok": res.get("ok"), "model": res.get("model"), "skipped_models": res.get("skipped_models")})
    if note and res.get("text"):
        res["text"] = f"{res['text']}\n\n{note}"
        res["model_fallback_note"] = note
    return res


def _run_light_model_chain(
    *,
    prompt: str,
    models: Sequence[str],
    conversation_id: Optional[str] = None,
    agy_exe_cfg: str = "auto",
    claude_exe_cfg: str = "auto",
    runner: Optional[Callable[[List[str]], Tuple[int, str, str]]] = None,
    timeout: int = 120,
    cwd: Optional[Union[str, Path]] = None,
    allow_tools: bool = False,
    stop_on_timeout: bool = False,
    watchdog: Optional[Callable[[float], Optional[str]]] = None,
    watch_first_sec: int = 900,
    watch_interval_sec: int = 600,
) -> Dict[str, Any]:
    """Run a model chain. With `watchdog` (Claude jobs only), `timeout` is the absolute ceiling and
    the watchdog decides at each check whether the job keeps running."""
    agy_exe_path = "agy" if runner is not None else _resolve_agy_executable(agy_exe_cfg)
    claude_exe_path = "claude" if runner is not None else _resolve_claude_executable(claude_exe_cfg)
    if agy_exe_path is None and claude_exe_path is None:
        return {
            "ok": False,
            "executed": False,
            "timed_out": False,
            "reason": "agy_not_found",
            "model": models[0] if models else DEFAULT_LIGHT_PRIMARY,
            "response": None,
            "conversation_id": conversation_id,
        }

    last_cid: Optional[str] = conversation_id
    last_err: str = ""
    last_is_rate_limit: bool = False
    skipped: List[Dict[str, str]] = []
    for model_name in models:
        provider, cli_model, effort = _parse_model_spec(model_name)
        exe_path = claude_exe_path if provider == "claude" else agy_exe_path
        if exe_path is None:
            skipped.append({"model": model_name, "reason": "CLI bulunamadı"})
            continue
        backup_ctx: Optional[Dict[str, Any]] = None
        if provider == "claude" and runner is None and models and _parse_model_spec(models[0])[0] != "claude":
            allowed, why, backup_ctx = _claude_backup_gate(claude_exe_cfg)
            logger.info("Claude backup %s for %s: %s", "ALLOWED" if allowed else "BLOCKED", model_name, why)
            if not allowed:
                last_err = f"Claude yedegi kullanilmadi: {why}"
                skipped.append({"model": model_name, "reason": "Claude yedeği engellendi"})
                continue
        attempt_started = time.time()
        grace = min(20, max(10, timeout // 30)) if allow_tools else 0
        if provider == "claude":
            args = [
                exe_path,
                "-p",
                prompt,
                "--model",
                cli_model,
                "--output-format",
                "json",
            ]
            if effort:
                args.extend(["--effort", effort])
            if allow_tools:
                args.append("--dangerously-skip-permissions")
            if conversation_id:
                args.extend(["--resume", conversation_id])
        else:
            args = [
                exe_path,
                "-p",
                prompt,
                "--model",
                cli_model,
                "--output-format",
                "json",
            ]
            if allow_tools:
                args.extend(["--dangerously-skip-permissions", "--print-timeout", f"{max(30, timeout - grace)}s"])
            if conversation_id:
                args.extend(["--conversation", conversation_id])

        timed_out_exc = False
        stop_reason = ""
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
            if provider == "claude":
                kwargs["stdin"] = subprocess.DEVNULL
            if cwd and Path(str(cwd)).is_dir():
                kwargs["cwd"] = str(Path(str(cwd)).resolve())
            if os.name == "nt":
                kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            try:
                if watchdog is not None and provider == "claude":
                    rc, stdout, stderr, timed_out_exc, stop_reason = _run_watched_process(
                        args,
                        kwargs,
                        hard_timeout=timeout,
                        watchdog=watchdog,
                        first_check_sec=watch_first_sec,
                        interval_sec=watch_interval_sec,
                    )
                else:
                    proc = subprocess.run(args, **kwargs)
                    rc, stdout, stderr = proc.returncode, proc.stdout or "", proc.stderr or ""
            except subprocess.TimeoutExpired as exc:
                timed_out_exc = True
                rc, stdout, stderr = 1, "", str(exc)
            except OSError as exc:
                rc, stdout, stderr = 1, "", str(exc)

        if backup_ctx:
            _claude_backup_book(claude_exe_cfg, backup_ctx)
        parsed_resp, parsed_cid = _parse_agy_json_output(stdout)
        if rc == 0 and parsed_resp:
            return {
                "ok": True,
                "executed": True,
                "timed_out": False,
                "backup": bool(backup_ctx is not None),
                "provider": provider,
                "model": model_name,
                "response": parsed_resp,
                "conversation_id": parsed_cid or conversation_id,
                "stderr": stderr.strip(),
                "skipped_models": skipped,
            }

        if runner is None and _attempt_was_cancelled(attempt_started, rc, stdout, stderr):
            logger.info("Model job %s stopped by user (rc=%s); chain not continued.", model_name, rc)
            return {
                "ok": False,
                "executed": True,
                "timed_out": False,
                "cancelled": True,
                "is_rate_limit": False,
                "reason": "cancelled",
                "model": model_name,
                "response": None,
                "conversation_id": parsed_cid or conversation_id,
                "stderr": "",
                "skipped_models": skipped,
            }

        attempt_elapsed = time.time() - attempt_started
        combined_err = f"{stderr}\n{stdout}"
        if parsed_cid:
            last_cid = parsed_cid
        if combined_err.strip():
            last_err = combined_err.strip()[:600]
        is_quota_err = bool(
            re.search(
                r"(?i)(quota|429|rate[\s_-]*limit|usage[\s_-]*limit|hit\s+your\s+limit|limit\s+reached|resource_exhausted|overloaded|model\s+not\s+found|unavailable)",
                combined_err,
            )
        )
        if is_quota_err:
            last_is_rate_limit = True
        hit_timeout = timed_out_exc or (
            allow_tools
            and attempt_elapsed >= max(45, timeout - grace - 15)
            and not is_quota_err
        )
        skipped.append({
            "model": model_name,
            "reason": "kota/limit dolu" if is_quota_err else ("zaman aşımı" if hit_timeout else f"hata (çıkış kodu {rc})"),
        })
        if stop_on_timeout and hit_timeout:
            return {
                "ok": False,
                "executed": True,
                "timed_out": True,
                "is_rate_limit": False,
                "reason": "watchdog" if stop_reason else "timeout",
                "watchdog_reason": stop_reason,
                "model": model_name,
                "response": None,
                "conversation_id": last_cid,
                "stderr": last_err,
            }

    return {
        "ok": False,
        "executed": True,
        "timed_out": False,
        "is_rate_limit": last_is_rate_limit,
        "reason": "rate_limit" if last_is_rate_limit else "model_chain_failed",
        "model": models[0] if models else DEFAULT_LIGHT_PRIMARY,
        "response": None,
        "conversation_id": last_cid,
        "stderr": last_err,
        "skipped_models": skipped,
    }


def _collect_health_snapshot(
    dashboard_url: Optional[str],
    state_dir: Optional[Union[str, Path]],
    workspace_root: Optional[Union[str, Path]],
    timeout: int = 6,
) -> Dict[str, Any]:
    base_url = _normalize_dashboard_url(dashboard_url)
    ok, data = _get_status_cached(base_url, timeout)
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


def _short_model_badge(model_name: str) -> str:
    low = str(model_name or "").strip().lower()
    if not low:
        return "—"
    if "neon" in low:
        return "Neon"
    if "helium" in low or "hydrogen" in low:
        return "Helium"
    if "opus" in low:
        return "Opus"
    if "sonnet" in low:
        return "Sonnet"
    if "gemini" in low:
        return "Gemini"
    return str(model_name).strip()[:12]


def _clean_one_line(text: str, limit: int) -> str:
    s = re.sub(r"[*`#]+", "", str(text or ""))
    s = re.sub(r"\s+", " ", s).strip()
    if len(s) <= limit:
        return s
    cut = s[: max(10, limit - 1)].rstrip()
    if " " in cut and len(cut) > 25:
        cut = cut.rsplit(" ", 1)[0].rstrip(" ,;:-")
    return cut + "…"


def _format_short_dur(sec: Any) -> str:
    try:
        val = int(round(float(sec)))
    except Exception:
        return ""
    if val <= 0:
        return ""
    if val < 60:
        return f"{val}sn"
    mins, rem = divmod(val, 60)
    return f"{mins}dk {rem}sn" if rem else f"{mins}dk"


def _parse_agent_target(target: str) -> Tuple[str, str, str]:
    """Split `Telegram Ajan (XX_101): <desc>` into (course, kind_label, clean_desc)."""
    raw = str(target or "").strip()
    m = re.match(r"^Telegram\s+(PDF Denetim|Ajan)\s*\(([^)]+)\)\s*:\s*(.*)$", raw, flags=re.IGNORECASE)
    if m:
        return m.group(2).strip(), m.group(1).strip(), m.group(3).strip()
    m_course = re.search(r"\b([A-Z]{2,4}[_\s]\d{3})\b", raw)
    course = m_course.group(1).replace(" ", "_") if m_course else ""
    if "terminoloji" in raw.lower():
        return course, "Terminoloji", raw
    if "denetim" in raw.lower() or "audit" in raw.lower():
        return course, "Denetim", raw
    return course, "Ajan", raw or "(Başlıksız)"


def _short_agent_btn_label(idx: int, target: str, is_active: bool) -> str:
    prefix = "📌" if is_active else "▶️"
    course, kind_lbl, desc = _parse_agent_target(target)
    if kind_lbl == "PDF Denetim" and course:
        tag = f"PDF {course}"
    elif course:
        tag = course
    elif kind_lbl == "Terminoloji":
        tag = "Terminoloji"
    else:
        tag = (desc or "Ajan")[:12].strip()
    return f"{prefix} A{idx} · {tag}"[:26]


def _render_sessions_text(
    dev_items: List[Dict[str, Any]],
    active_sid: str,
    agent_items: List[Dict[str, Any]],
    active_agent_cid: str,
    *,
    header_note: str = "",
    desc_lim: int = 115,
    sum_lim: int = 115,
    include_summaries: bool = True,
) -> str:
    lines: List[str] = []
    if header_note:
        lines.append(header_note)
        lines.append("")

    status_emoji = {
        "WAITING_USER": "❓ Cevap Bekliyor",
        "RUNNING": "⏳ Çalışıyor",
        "OPEN": "🟢 Açık",
        "DONE": "✅ Kapalı",
    }

    # --- Section 1: Last 5 Dev/Maintenance Sessions ---
    lines.append("🛠️ Geliştirme & Bakım Oturumları (Son 5):")
    if not dev_items:
        lines.append("  (Kayıt yok — /gelistir <talep> ile açabilirsiniz)")
    else:
        for idx, it in enumerate(dev_items, start=1):
            sid = it["session_id"]
            is_act = sid == active_sid
            pin_mark = " 📌 AKTİF" if is_act else ""
            st_val = str(it.get("status") or "OPEN")
            st_lbl = status_emoji.get(st_val, "🟢 Açık")
            upd_raw = str(it.get("updated_at") or it.get("created_at") or "").strip()
            upd_short = upd_raw[5:16].replace("T", " ") if len(upd_raw) >= 16 else upd_raw
            mdl_short = _short_model_badge(str(it.get("model") or ""))
            turns = it.get("turns", 0)
            req_full = str(it.get("last_user_text") or it.get("title") or "").strip()
            req_clean = _clean_one_line(req_full, desc_lim)
            lines.append(f"G{idx}. [{sid}]{pin_mark} · {st_lbl} · {upd_short} · {mdl_short} · Tur: {turns}")
            lines.append(f"   📝 Talep: {req_clean or '(Belirtilmemiş)'}")
            if include_summaries:
                ag_sum = str(it.get("last_agent_summary") or "").strip()
                if ag_sum:
                    lines.append(f"   💡 Sonuç: {_clean_one_line(ag_sum, sum_lim)}")

    lines.append("")

    # --- Section 2: Last 10 Agent Sessions ---
    lines.append("🤖 Ajan Oturumları (Son 10):")
    if not agent_items:
        lines.append("  (Kayıtlı ajan oturumu yok)")
    else:
        for idx, ag in enumerate(agent_items, start=1):
            cid = str(ag.get("conversation_id") or "").strip()
            is_act = bool(active_agent_cid and cid == active_agent_cid)
            pin_mark = " 📌 AKTİF" if is_act else ""
            ec = ag.get("exit_code")
            ec_icon = "✅" if (ec is None or ec == 0) else "❌"
            course, kind_lbl, desc = _parse_agent_target(str(ag.get("target") or ""))
            ts_raw = str(ag.get("timestamp") or "").strip()
            ts_short = ts_raw[5:16] if len(ts_raw) >= 16 else ts_raw
            mdl_short = _short_model_badge(str(ag.get("model") or ""))
            dur_short = _format_short_dur(ag.get("duration_sec"))

            meta_parts = [ec_icon]
            if course:
                meta_parts.append(course)
            meta_parts.append(kind_lbl)
            if ts_short:
                meta_parts.append(ts_short)
            if mdl_short and mdl_short != "—":
                meta_parts.append(mdl_short)
            if dur_short:
                meta_parts.append(dur_short)

            lines.append(f"A{idx}. [{cid[:8]}]{pin_mark} · " + " · ".join(meta_parts))
            lines.append(f"   📝 Görev: {_clean_one_line(desc, desc_lim)}")
            if include_summaries:
                ag_sum = str(ag.get("summary") or "").strip()
                if ag_sum:
                    lines.append(f"   💡 Sonuç: {_clean_one_line(ag_sum, sum_lim)}")
                ag_files = ag.get("files") or []
                if ag_files:
                    lines.append(f"   📄 Dosya: {', '.join(ag_files[:2])}")

    lines.append("\n💡 Bir oturuma bastığınızda kapalı olsa bile yeniden aktif edilir; sonraki mesajlarınız doğrudan o konuşmaya devam eder. Normal sohbete dönmek için /bitir yazın.")
    return "\n".join(lines)


def _build_dev_sessions_list_response(
    state_dir: Optional[Union[str, Path]],
    chat_key: Any,
    *,
    wake_prefix: str = "",
    header_note: str = "",
    edit_message: bool = False,
) -> Dict[str, Any]:
    if state_dir is None:
        return {"ok": False, "text": "⚠️ state_dir bulunamadı.", "message": "state_dir missing"}
    dev_items, active_sid = dev_sessions.list_sessions(state_dir, chat_key, limit=5)
    agent_items = dev_sessions.list_agent_sessions(state_dir, limit=10)
    active_agent = dev_sessions.get_active_agent_session(state_dir, chat_key)
    active_agent_cid = str((active_agent or {}).get("conversation_id") or "").strip()

    if not dev_items and not agent_items:
        lines: List[str] = []
        if header_note:
            lines.append(header_note)
            lines.append("")
        lines.append("📋 Kayıtlı geliştirme veya ajan oturumu bulunamadı.")
        lines.append("Yeni başlatmak için: /gelistir <talep> veya /ajan <görev>")
        txt = wake_prefix + "\n".join(lines)
        return {
            "ok": True,
            "command": "oturumlar",
            "tokens_used": 0,
            "edit_message": edit_message,
            "text": txt,
            "message": txt,
        }

    buttons: List[List[Dict[str, str]]] = []
    for idx, it in enumerate(dev_items, start=1):
        sid = it["session_id"]
        st_val = str(it.get("status") or "OPEN")
        if st_val != "DONE":
            buttons.append(
                [
                    {"text": f"▶️ G{idx} · Devam ({sid})", "callback_data": f"dv:sw:{sid}"},
                    {"text": "✅ Kapat", "callback_data": f"dv:cl:{sid}"},
                ]
            )
        else:
            buttons.append(
                [
                    {"text": f"🔄 G{idx} · Yeniden Aç ({sid})", "callback_data": f"dv:sw:{sid}"},
                ]
            )

    ag_row: List[Dict[str, str]] = []
    for idx, ag in enumerate(agent_items, start=1):
        cid = str(ag.get("conversation_id") or "").strip()
        is_act = bool(active_agent_cid and cid == active_agent_cid)
        ag_row.append(
            {
                "text": _short_agent_btn_label(idx, str(ag.get("target") or ""), is_act),
                "callback_data": f"dv:ag:{cid}",
            }
        )
        if len(ag_row) == 2:
            buttons.append(ag_row)
            ag_row = []
    if ag_row:
        buttons.append(ag_row)

    ctrl_row: List[Dict[str, str]] = []
    if active_sid or active_agent_cid:
        ctrl_row.append({"text": "✅ Aktif Oturumu Kapat (/bitir)", "callback_data": "dv:cl:_active"})
    ctrl_row.append({"text": "🔄 Yenile", "callback_data": "dv:rf:all"})
    buttons.append(ctrl_row)

    # Fit cleanly inside Telegram's 4096-char single-message limit while maximizing detail
    body = _render_sessions_text(
        dev_items, active_sid, agent_items, active_agent_cid,
        header_note=header_note, desc_lim=125, sum_lim=120, include_summaries=True,
    )
    if len(wake_prefix) + len(body) > 3950:
        body = _render_sessions_text(
            dev_items, active_sid, agent_items, active_agent_cid,
            header_note=header_note, desc_lim=95, sum_lim=85, include_summaries=True,
        )
    if len(wake_prefix) + len(body) > 3950:
        body = _render_sessions_text(
            dev_items, active_sid, agent_items, active_agent_cid,
            header_note=header_note, desc_lim=110, sum_lim=0, include_summaries=False,
        )

    txt = wake_prefix + body
    return {
        "ok": True,
        "command": "oturumlar",
        "tokens_used": 0,
        "edit_message": edit_message,
        "buttons": buttons or None,
        "text": txt,
        "message": txt,
    }


def handle_health_chat(
    text: str,
    *,
    user_id: Any,
    allowed_user_id_raw: Any,
    reply_to_text: Optional[str] = None,
    reply_to_message_id: Optional[int] = None,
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
    timeout: int = 120,
    attached_files: Optional[Sequence[str]] = None,
) -> Optional[Dict[str, Any]]:
    """Tier 3: Direct file send, write-approved agent dispatch, or unrestricted read-only workspace agent."""
    if not is_authorized_user(user_id, allowed_user_id_raw):
        _log_unauthorized("health_chat", user_id, chat_id=chat_id)
        return None

    eff_dash_url = dashboard_url
    if not eff_dash_url and isinstance(config, dict) and isinstance(config.get("dashboard"), dict):
        eff_dash_url = config["dashboard"].get("base_url")
    eff_state_dir = state_dir or (config.get("state_dir") if isinstance(config, dict) else None)
    eff_ws_root = workspace_root or (config.get("workspace_root") if isinstance(config, dict) else None)

    base_url = _normalize_dashboard_url(eff_dash_url)
    courses = _fetch_courses(base_url, timeout=4) or _profile_courses()
    intent = classify_intent(str(text or ""), courses=courses)

    was_delayed = is_stale_command(
        msg_dt, now_dt=now_dt, stale_minutes=stale_minutes, kind="command"
    )
    wake_prefix = ""
    if was_delayed:
        if intent in ("agent_dispatch", "system_task"):
            token, buttons = _register_stale_action(
                {
                    "type": "chat",
                    "text": str(text or ""),
                    "reply_to_text": reply_to_text,
                    "dashboard_url": eff_dash_url,
                    "state_dir": str(eff_state_dir) if eff_state_dir else None,
                    "workspace_root": str(eff_ws_root) if eff_ws_root else None,
                }
            )
            msg = (
                f"⏳ Eylem mesajınız bilgisayar uykudayken gelmiş (>{stale_minutes} dk).\n"
                "Güvenlik gereği otomatik çalıştırılmadı. Şimdi işleme almak ister misiniz?"
            )
            return {
                "ok": False,
                "stale": True,
                "skipped": True,
                "stale_token": token,
                "buttons": buttons,
                "text": msg,
                "message": msg,
            }
        wake_prefix = _format_wake_prefix(msg_dt)

    cfg_models = (
        config.get("models")
        if isinstance(config, dict) and isinstance(config.get("models"), dict)
        else {}
    )
    light_primary = _get_selected_chat_model(
        eff_state_dir,
        fallback_default=str(cfg_models.get("light_primary") or DEFAULT_LIGHT_PRIMARY).strip(),
    )
    raw_fb = cfg_models.get("light_fallbacks")
    if isinstance(raw_fb, list) and raw_fb:
        light_fallbacks = [str(x).strip() for x in raw_fb if str(x).strip()]
    else:
        light_fallbacks = list(DEFAULT_LIGHT_FALLBACKS)
    cfg_default_light = str(cfg_models.get("light_primary") or DEFAULT_LIGHT_PRIMARY).strip()
    if cfg_default_light != light_primary and cfg_default_light not in light_fallbacks:
        light_fallbacks = [cfg_default_light] + light_fallbacks
    model_chain = [light_primary] + [m for m in light_fallbacks if m != light_primary]

    cfg_paths = (
        config.get("paths")
        if isinstance(config, dict) and isinstance(config.get("paths"), dict)
        else {}
    )
    agy_exe_cfg = str(cfg_paths.get("agy_exe") or "auto").strip() or "auto"

    reply_dev_sess = (
        dev_sessions.find_session_by_message_id(eff_state_dir, reply_to_message_id)
        if (eff_state_dir is not None and reply_to_message_id)
        else None
    )

    conv_id = extract_conversation_id(reply_to_text)
    if conv_id is None and reply_dev_sess is None and eff_state_dir is not None:
        if reply_to_message_id:
            conv_id = dev_sessions.find_agent_conv_by_message_id(eff_state_dir, reply_to_message_id)
        if conv_id is None and intent != "cancel_action" and not is_file_send_request(str(text or "")):
            active_agent_sess = dev_sessions.get_active_agent_session(eff_state_dir, chat_id or user_id)
            if isinstance(active_agent_sess, dict):
                conv_id = str(active_agent_sess.get("conversation_id") or "").strip() or None

    if conv_id is not None and reply_dev_sess is None:
        session_meta = _lookup_session_metadata(eff_state_dir, conv_id)
        if not session_meta and eff_state_dir is not None:
            ag_cur = dev_sessions.get_active_agent_session(eff_state_dir, chat_id or user_id)
            if isinstance(ag_cur, dict) and str(ag_cur.get("conversation_id") or "") == conv_id:
                session_meta = {
                    "Target": ag_cur.get("target"),
                    "Model": ag_cur.get("model"),
                    "Timestamp": ag_cur.get("timestamp"),
                }
        resume_cmd = f"agy --conversation {conv_id}"
        orig_model = str(session_meta.get("Model") or "").strip()
        continuation_meta = {
            "conversation_id": conv_id,
            "resume_cmd": resume_cmd,
            "target": session_meta.get("Target"),
            "original_model": orig_model or None,
        }

        # Auto-attach any pending/staged Telegram inbox files or attached media
        chat_key = chat_id or user_id
        mem_c = _get_chat_memory(chat_key)
        cont_file_paths: List[str] = []
        pending_tok = str(mem_c.get("last_inbox_token") or "").strip()
        if pending_tok and eff_ws_root is not None:
            claimed = claim_inbox_file_for_agent(eff_ws_root, pending_tok)
            if claimed:
                _update_chat_memory(chat_key, inbox_token="", inbox_file_name="")
                abs_p = str(claimed.get("absPath") or "").strip()
                if abs_p:
                    cont_file_paths.append(abs_p)
        if eff_ws_root is not None:
            ws_p = Path(eff_ws_root).resolve()
            for lf in mem_c.get("last_files") or []:
                lf_s = str(lf or "").strip()
                if "telegram_agent_files" in lf_s.replace("\\", "/"):
                    cand_p = Path(lf_s)
                    if not cand_p.is_absolute():
                        cand_p = (ws_p / cand_p).resolve()
                    if cand_p.is_file() and str(cand_p) not in cont_file_paths:
                        cont_file_paths.append(str(cand_p))
        for af in attached_files or []:
            af_s = str(af or "").strip()
            if af_s and af_s not in cont_file_paths:
                cont_file_paths.append(af_s)

        files_block = ""
        if cont_file_paths:
            files_block = (
                "\nAttached / staged user file(s) from Telegram:\n"
                + "\n".join(f"- {p}" for p in cont_file_paths)
                + "\n"
            )

        cont_models = list(model_chain)
        if orig_model and orig_model not in cont_models:
            cont_models = [orig_model] + cont_models
        elif orig_model and cont_models and cont_models[0] != orig_model:
            cont_models = [orig_model] + [m for m in cont_models if m != orig_model]

        cont_prompt = (
            "SCOPED FOLLOW-UP (Telegram conversation continuation): Stay strictly within the scope "
            "of this conversation and the user's request; do not delete or modify unrelated workspace files."
            f"{files_block}\n"
            f"User follow-up: {str(text or '').strip()}"
        )
        t_before_cont = time.time()
        run_res: Dict[str, Any] = {"ok": False, "executed": False}
        if execute or runner is not None:
            run_res = _run_light_model_chain(
                prompt=cont_prompt,
                models=cont_models,
                conversation_id=conv_id,
                agy_exe_cfg=agy_exe_cfg,
                runner=runner,
                timeout=max(timeout, 600),
                cwd=eff_ws_root,
                allow_tools=True,
                stop_on_timeout=True,
            )

        used_cont_model = str(run_res.get("model") or cont_models[0])
        if eff_state_dir is not None:
            dev_sessions.touch_active_agent_session(
                eff_state_dir,
                chat_id or user_id,
                conversation_id=conv_id,
                model=used_cont_model,
                increment_turn=bool(run_res.get("ok")),
            )

        # Detect any newly created or revised PDF during this continuation turn
        revised_pdf_path: Optional[str] = None
        if execute and eff_ws_root is not None:
            try:
                ws_scan = Path(eff_ws_root).resolve()
                newest_mtime = 0.0
                for p_pdf in ws_scan.rglob("*.pdf"):
                    parts_low = {pt.lower() for pt in p_pdf.parts}
                    if parts_low & {".agent", ".git", "node_modules", "__pycache__", ".venv"}:
                        continue
                    try:
                        mt = p_pdf.stat().st_mtime
                    except OSError:
                        continue
                    if mt >= (t_before_cont - 2.0) and mt > newest_mtime:
                        newest_mtime = mt
                        revised_pdf_path = str(p_pdf)
            except Exception:
                revised_pdf_path = None

        if run_res.get("ok") and run_res.get("response"):
            reply_txt = wake_prefix + (
                f"🤖 [Ajan: {conv_id[:8]}] ({used_cont_model})\n\n"
                f"{str(run_res['response']).strip()}\n\n"
                "💬 Ajan oturumu aktif — ekleme/revizyon için yazın, normal sohbete dönmek için /bitir."
            )
        else:
            reply_txt = wake_prefix + (
                f"🔗 Oturum devam bağlamı algılandı (`{conv_id}`).\n"
                f"Komut: `{resume_cmd}`\n"
                f"İstek kaydedildi: {str(text or '').strip()}"
            )

        cont_buttons = [
            [
                {"text": "✅ Oturumu Kapat (/bitir)", "callback_data": "dv:cl:_agent"},
                {"text": "📋 Oturumlar", "callback_data": "dv:ls:all"},
            ]
        ]

        return {
            "ok": True,
            "mode": "continuation",
            "read_only": False,
            "conversation_id": conv_id,
            "agent_conversation_id": conv_id,
            "resume_cmd": resume_cmd,
            "continuation": continuation_meta,
            "attached_files": cont_file_paths,
            "model": used_cont_model,
            "fallbacks": cont_models[1:],
            "prompt": cont_prompt,
            "executed": bool(run_res.get("executed")),
            "send_document_path": revised_pdf_path,
            "buttons": cont_buttons,
            "text": reply_txt,
            "message": reply_txt,
        }

    # --- TWO-WAY DEV SESSION ROUTING (Reply to bot dev message OR active pinned dev session) ---
    if eff_state_dir is not None and not attached_files:
        target_dev_sess = reply_dev_sess
        if target_dev_sess is None and intent != "cancel_action" and not is_file_send_request(str(text or "")):
            target_dev_sess = dev_sessions.get_active_session(eff_state_dir, chat_id or user_id)
            if target_dev_sess is not None and not _dev_session_is_fresh(target_dev_sess):
                # A days-old pinned session must not swallow unrelated questions; Reply still resumes it.
                dev_sessions.close_session(eff_state_dir, chat_id or user_id, target_dev_sess["session_id"])
                target_dev_sess = None
        if target_dev_sess is not None:
            dev_sessions.set_active_session(eff_state_dir, chat_id or user_id, target_dev_sess["session_id"])
            dev_chain = _dev_turn_chain(eff_state_dir, target_dev_sess, light_primary)
            res_dev = dev_sessions.run_dev_turn(
                state_dir=eff_state_dir,
                workspace_root=eff_ws_root or CORE_ROOT,
                engine_root=CORE_ROOT,
                session_id=target_dev_sess["session_id"],
                user_message=str(text or "").strip(),
                model_chain=dev_chain,
                agy_exe_cfg=agy_exe_cfg,
                run_chain_fn=_run_light_model_chain,
                runner=runner,
                timeout=900,
            )
            res_dev = _with_model_fallback_note(res_dev, dev_chain[0])
            if wake_prefix and res_dev.get("text"):
                res_dev["text"] = wake_prefix + res_dev["text"]
            return res_dev

    # --- DIRECT FILE SEND (0-token instant PDF/Excel/PPTX/code delivery) ---
    if not attached_files and is_file_send_request(str(text or "")):
        return _handle_file_send_request(
            str(text or ""),
            courses=courses,
            workspace_root=eff_ws_root,
            chat_key=chat_id or user_id,
            wake_prefix=wake_prefix,
        )

    # --- CANCEL / STOP ACTION (Natural language "iptal et", "kuyruktan çıkar", "durdur") ---
    if intent == "cancel_action":
        return _build_cancel_menu(
            query_hint=str(text or ""),
            user_id=user_id,
            chat_id=chat_id,
            dashboard_url=base_url,
            state_dir=Path(eff_state_dir).resolve() if eff_state_dir else None,
            workspace_root=Path(eff_ws_root).resolve() if eff_ws_root else None,
            wake_prefix=wake_prefix,
        )

    # --- SYSTEM TASK: automation work without a course -> approval card for a dev session ---
    if not attached_files and intent == "system_task":
        card = _build_system_task_card(str(text or ""), chat_key=chat_id or user_id)
        if wake_prefix:
            card["text"] = wake_prefix + card["text"]
        return card

    # --- PATH B: Write-Approved Agent Dispatch (Inline Approval Required) ---
    if not attached_files and intent == "agent_dispatch":
        card = _build_agent_dispatch_card(
            str(text or ""),
            courses=courses,
            dashboard_url=eff_dash_url,
            workspace_root=eff_ws_root,
            config=config,
            chat_key=chat_id or user_id,
        )
        if wake_prefix:
            card["text"] = wake_prefix + card["text"]
        return card

    # --- Fast deterministic path for agy quota/usage queries (0-token) ---
    if not attached_files and is_usage_query(str(text or "")):
        return _handle_usage_command(
            agy_exe_cfg=agy_exe_cfg,
            state_dir=state_dir,
            now_dt=now_dt,
            wake_prefix=wake_prefix,
            runner=runner,
        )

    # --- Fast deterministic path for pure command list questions (0-token) ---
    if not attached_files and re.search(r"(?i)(komutlar[ıi]\s+[oö]zetle|komut\s+listesi|hangi\s+komutlar)", str(text or "")):
        reply_txt = wake_prefix + COMMAND_CATALOG_TEXT
        return {
            "ok": True,
            "mode": "system_status_help",
            "intent": "system_status_help",
            "read_only": True,
            "tokens_used": 0,
            "executed": False,
            "text": reply_txt,
            "message": reply_txt,
        }

    # --- UNRESTRICTED READ-ONLY WORKSPACE AGENT (Okuma Serbest, Yazma Onaylı) ---
    chat_key = chat_id or user_id
    mem = _get_chat_memory(chat_key)
    active_cid = str(mem.get("conversation_id") or "").strip() or None
    explicit_user_course = _detect_course_in_text(str(text or ""), courses)
    snapshot = _collect_health_snapshot(eff_dash_url, eff_state_dir, eff_ws_root)
    snap_compact = json.dumps(
        {
            "lock": snapshot.get("lock"),
            "quota": snapshot.get("quota"),
            "queueCount": snapshot.get("queueCount", 0),
            "stagingPendingCount": snapshot.get("stagingPendingCount", 0),
            "reviewPendingCount": snapshot.get("reviewPendingCount", 0),
            "quarantineCount": snapshot.get("quarantineCount", 0),
        },
        ensure_ascii=False,
    )

    attached_block = ""
    if attached_files:
        file_lines = "\n".join(f"- {fp}" for fp in attached_files)
        attached_block = (
            "\nUser attached the following image/file(s) — READ AND INSPECT EVERY ONE OF THEM using your file reading tool:\n"
            f"{file_lines}\n"
        )

    reply_ctx_block = f"\nUser is replying to previous message:\n{reply_to_text[:600]}\n" if reply_to_text else ""

    ws_disp = str(eff_ws_root or "<workspace>")
    if explicit_user_course:
        course_protocol_block = (
            f"- COURSE & RESOURCE PROTOCOL: The user explicitly referenced **{explicit_user_course}**. "
            f"BEFORE solving or answering, inspect relevant lecture notes, formulas, policy, and solved examples inside `{ws_disp}\\{explicit_user_course}\\` so your answer strictly follows that course's notation and methods. "
            f"Start your answer with `{explicit_user_course.replace('_', ' ')} — ...`."
        )
    else:
        course_protocol_block = (
            f"- MANDATORY 3-STEP COURSE & RESOURCE PROTOCOL (NO DEFAULT COURSE! Active courses: {', '.join(courses)}):\n"
            f"  1. IDENTIFY THE COURSE FIRST: Analyze the question and every attached image/file (topic, equations, symbols, terminology) and, if needed, inspect course folder names/syllabi in `{ws_disp}\\`. NEVER assume a default course (like the first configured one) and NEVER blindly inherit a previous chat turn's course if the topic changed.\n"
            f"  2. USE THAT COURSE'S OWN RESOURCES BEFORE SOLVING: Once you identify the course (e.g., `XX_101`), search and read the relevant lecture notes, formulas, notation, and examples inside `{ws_disp}\\<COURSE>\\` BEFORE writing your solution. Do NOT search unrelated course folders.\n"
            "  3. STATE THE COURSE EXPLICITLY (OR ASK IF AMBIGUOUS): Begin your answer with the exact course code (e.g., `XX 101 — ...`). If the question/image genuinely does NOT contain enough information to determine which course it belongs to, do NOT guess a default — start with `[DERS: BELIRSIZ]` and ask the user which course it belongs to."
        )

    agent_prompt = (
        "You are the Autonomous Knowledge Engine (AKE) Telegram assistant operating directly inside the user's university academic workspace.\n"
        "MODE: READ-FREE, WRITE-APPROVED (Okuma Serbest, Yazma Onaylı).\n"
        f"- You have FULL READ ACCESS to the entire workspace (`{ws_disp}`): freely search directories, read `.md`, `.tex`, `.pdf`, `.xlsx`/`.xlsm`, `.m`, `.py`, `.json`, and images, or run read-only inspection commands to verify facts accurately.\n"
        "- STRICT WRITE PROHIBITION: Do NOT edit, create, move, delete, or compile any workspace files in this read-only chat turn. If the user's request includes creating/editing/compiling a file or PDF, simply end with one short sentence: 'Dosya oluşturma, PDF derleme ve Telegram'dan gönderim için aşağıdaki onay butonundan model seçebilirsiniz.' NEVER claim that you cannot send files on Telegram and NEVER ask the user to manually type `/ajan`, because 1-click approval buttons and automatic Telegram PDF delivery are attached automatically.\n"
        f"{course_protocol_block}\n"
        "- FAST PATH: If the message is small talk, an acknowledgement, a remark about the system/device, or otherwise needs no course material, answer directly from this prompt and the telemetry below WITHOUT reading files or running tools; the course protocol above applies only to academic or project questions. For project/status questions, read only the relevant `*/04_Proje/proje_kisitlari.json` and README files, not lecture notes.\n"
        "- Answer concisely and accurately in Turkish. Cite filenames (plain names, NOT `file:///` links).\n"
        "- TELEGRAM FORMATTING: Never output raw LaTeX (`$...$`, `$$...$$`, `\\frac`, `\\begin{bmatrix}`) or `file:///` links. Use clean plain text and readable Unicode math symbols (d₁, d₂, ×, ≈, ⇒, ∑, √, ², ⁻⁶, ≤, ≥).\n"
        f"- Live system telemetry (if needed): {snap_compact}\n"
        f"{reply_ctx_block}"
        f"{attached_block}\n"
        f"User message: {str(text or '').strip()}\n"
    )

    eff_timeout = timeout
    if attached_files or any(k in light_primary.lower() for k in ("neon", "opus", "sonnet")):
        eff_timeout = max(timeout, 240)

    run_res: Dict[str, Any] = {"ok": False, "executed": False}
    if execute or runner is not None:
        run_res = _run_light_model_chain(
            prompt=agent_prompt,
            models=model_chain,
            conversation_id=active_cid,
            agy_exe_cfg=agy_exe_cfg,
            runner=runner,
            timeout=eff_timeout,
            cwd=eff_ws_root,
            allow_tools=True,
        )
        # If resuming an old conversation failed, retry once as a fresh conversation
        if (not run_res.get("ok")) and active_cid:
            run_res = _run_light_model_chain(
                prompt=agent_prompt,
                models=model_chain,
                conversation_id=None,
                agy_exe_cfg=agy_exe_cfg,
                runner=runner,
                timeout=eff_timeout,
                cwd=eff_ws_root,
                allow_tools=True,
            )

    new_cid = str(run_res.get("conversation_id") or active_cid or "").strip()
    resp_text_clean = str(run_res.get("response") or "").strip() if run_res.get("ok") else ""
    reply_ambiguous = bool(re.search(r"\[DERS:\s*BEL[İI]RS[İI]Z\]", resp_text_clean, re.IGNORECASE))
    reply_course = "" if reply_ambiguous else _detect_course_in_text(resp_text_clean, courses, allow_bare_digits=False)
    refers_to_prev = bool(
        reply_to_text
        or re.search(r"(?i)(bu\s+sohbet|az\s+[oö]nce|[çc][oö]zd[uü][gğ][uü]n|yukar[ıi]da|devam|bunu|ayn[ıi]\s+soru)", str(text or ""))
    )
    if explicit_user_course:
        detected_course = explicit_user_course
    elif reply_course:
        detected_course = reply_course
    elif (not reply_ambiguous) and refers_to_prev and not attached_files:
        detected_course = str(mem.get("last_course") or "")
    else:
        detected_course = ""

    _update_chat_memory(
        chat_key,
        course=detected_course,
        clear_course=(reply_ambiguous or (not detected_course and bool(attached_files))),
        user_text=str(text or "").strip(),
        conversation_id=new_cid,
        last_reply=resp_text_clean if resp_text_clean else None,
        last_media_files=list(attached_files) if attached_files else None,
    )

    if run_res.get("ok") and run_res.get("response"):
        reply_txt = wake_prefix + str(run_res["response"])
        fb_note = _model_fallback_note(model_chain[0] if model_chain else light_primary, run_res)
        if fb_note:
            reply_txt = f"{reply_txt}\n\n{fb_note}"
    else:
        reply_txt = wake_prefix + (
            "⚠️ Yanıt oluşturulurken zaman aşımı veya model hatası oluştu. Lütfen tekrar deneyin veya `/ajan <görev>` ile doğrudan ajana devredin."
        )

    # If the user also requested a write/PDF/LaTeX action in this read-only turn (or the agent explicitly pointed to the approval button), attach 1-click write-approval buttons!
    followup_buttons: Optional[List[List[Dict[str, str]]]] = None
    needs_approval_buttons = bool(
        _PATH_B_PATTERNS.search(str(text or ""))
        or _APPROVAL_BUTTON_CUE_RE.search(resp_text_clean)
    )
    if run_res.get("ok") and resp_text_clean and needs_approval_buttons:
        card = _build_agent_dispatch_card(
            f"{str(text or '').strip()} (bu sohbetteki çözümü kullan)",
            courses=courses,
            dashboard_url=eff_dash_url,
            workspace_root=eff_ws_root,
            config=config,
            chat_key=chat_key,
        )
        followup_buttons = card.get("buttons")
        card_course = str((card.get("spec") or {}).get("course") or "").strip()
        if card.get("needs_course") or not card_course:
            reply_txt = (
                f"{reply_txt}\n\n"
                "❓ Hedef ders otomatik belirlenemedi (varsayılan ders kapalı). PDF/dosya işlemini başlatmak için aşağıdan doğru dersi seçin:"
            )
        else:
            reply_txt = (
                f"{reply_txt}\n\n"
                f"📂 Hedef ders: {card_course} (yanlışsa '📂 Ders: {card_course}' butonundan değiştirebilirsiniz)"
            )

    return {
        "ok": bool(run_res.get("ok")),
        "mode": "read_free_agent",
        "intent": "media_qa" if attached_files else "read_free_agent",
        "read_only": True,
        "course": detected_course or None,
        "conversation_id": new_cid or None,
        "model": run_res.get("model") or light_primary,
        "fallbacks": light_fallbacks,
        "executed": bool(run_res.get("executed")),
        "buttons": followup_buttons,
        "text": reply_txt,
        "message": reply_txt,
    }

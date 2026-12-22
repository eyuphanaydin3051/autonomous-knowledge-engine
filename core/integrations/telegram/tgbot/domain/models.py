"""Model catalogue and selection rules (agy runs only gemini-*; Claude runs only via claude.exe as claude:<model>:<effort>)."""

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

logger = logging.getLogger("ake.telegram.router")

DEFAULT_LIGHT_PRIMARY = "gemini-helium-low"

# Family -> pinned Claude version (shared with watcher.ps1). claude.exe resolves the bare
# aliases by its own installed version, so an old CLI would silently keep running old models.
_CLAUDE_MODELS_FILE = Path(__file__).resolve().parents[4] / "claude-models.json"


def _load_claude_models() -> Dict[str, Dict[str, str]]:
    try:
        return json.loads(_CLAUDE_MODELS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning("claude-models.json unreadable (%s); bare CLI aliases are used", exc)
        return {}


CLAUDE_MODELS = _load_claude_models()


def claude_cli_model(name: str) -> str:
    """`opus` -> `claude-opus-X-Y`; full ids and unknown names are returned unchanged."""
    return CLAUDE_MODELS.get(str(name or "").strip().lower(), {}).get("id") or name


def claude_version_label(family: str) -> str:
    return CLAUDE_MODELS.get(family, {}).get("label") or family.capitalize()


# Gemini chains stay inside agy; Claude Code quota is kept for project work (no hidden claude:haiku backup).
DEFAULT_LIGHT_FALLBACKS: Tuple[str, ...] = (
    "gemini-helium-medium",
    "gemini-helium-high",
)

# Old ids still found in state files / session records -> current ids.
#  * agy Hydrogen was renamed to gemini-helium-* (INC-039)
#  * agy's own Claude models are no longer used: Claude runs only via claude.exe
_LEGACY_MODEL_ALIASES = {
    "gemini-4-hydrogen-low": "gemini-helium-low",
    "gemini-4-hydrogen-medium": "gemini-helium-medium",
    "gemini-4-hydrogen-high": "gemini-helium-high",
    "gemini-hydrogen-low": "gemini-helium-low",
    "gemini-hydrogen-medium": "gemini-helium-medium",
    "gemini-hydrogen-high": "gemini-helium-high",
}
_AGY_CLAUDE_ID_RE = re.compile(r"^claude-(opus|sonnet|haiku)-[0-9-]*?-?(low|medium|high)?$", re.IGNORECASE)


def normalize_model_id(model_id: str) -> str:
    """Map legacy ids to current ones; anything else is returned unchanged (trimmed)."""
    raw = str(model_id or "").strip()
    low = raw.lower()
    if low in _LEGACY_MODEL_ALIASES:
        return _LEGACY_MODEL_ALIASES[low]
    m = _AGY_CLAUDE_ID_RE.match(raw)
    if m:
        family = m.group(1).lower()
        effort = (m.group(2) or "").lower()
        return f"claude:{family}:{effort}" if effort else f"claude:{family}"
    return raw


def model_rule_violation(model_id: str) -> Optional[str]:
    """Engine rule: agy runs only gemini-* models; Claude runs only through claude.exe (`claude:` spec)."""
    provider, cli_model, _effort = _parse_model_spec(model_id)
    if provider == "agy" and not cli_model.lower().startswith("gemini-"):
        return "agy yalnız Gemini modellerini çalıştırır"
    if provider == "claude" and not cli_model:
        return "Claude model adı eksik"
    return None


CHAT_MODEL_PRESETS = (
    ("h_med", "gemini-helium-medium", "⚡ Helium Medium (Hızlı)"),
    ("h_high", "gemini-helium-high", "🧠 Helium High (Dengeli)"),
    ("n_med", "gemini-4-neon-medium", "🔬 Neon Medium (Derin Çözüm)"),
    # Claude models run only through Claude Code (claude.exe); they share the project quota.
    ("cc_s", "claude:sonnet:high", f"🟣 {claude_version_label('sonnet')} High (Claude Code)"),
    ("cc_o", "claude:opus:medium", f"🟣 {claude_version_label('opus')} Medium (Claude Code)"),
)


_CHAT_MODEL_BY_KEY = {k: (m, lbl) for k, m, lbl in CHAT_MODEL_PRESETS}


_CHAT_MODEL_LABEL_BY_ID = {m: lbl for _, m, lbl in CHAT_MODEL_PRESETS}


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
    # Claude runs only through Claude Code (claude.exe); the old agy presets o_med/s_high are gone.
    if "opus" in q:
        return _CHAT_MODEL_BY_KEY["cc_o"]
    if "sonnet" in q:
        return _CHAT_MODEL_BY_KEY["cc_s"]
    if ("helium" in q or "hydrogen" in q) and ("high" in q or "yüksek" in q or "yuksek" in q):
        return _CHAT_MODEL_BY_KEY["h_high"]
    if "helium" in q or "hydrogen" in q or "hızlı" in q or "hizli" in q or "default" in q or "varsay" in q:
        return _CHAT_MODEL_BY_KEY["h_med"]
    return None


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


def _engine_icon(session: Dict[str, Any]) -> str:
    return "🟣" if _session_provider(session) == "claude" else "🔷"


# agy models first; the trailing Claude Code model is a gated backup (_claude_backup_gate).
_DEV_FALLBACK_MODELS = ("gemini-4-neon-medium", "gemini-helium-high", "claude:sonnet:high")


def _dev_model_chain(selected: str) -> List[str]:
    sel = str(selected or "").strip() or "gemini-4-neon-medium"
    if any(k in sel.lower() for k in ("helium", "hydrogen")):
        sel = "gemini-4-neon-medium"
    return [sel] + [m for m in _DEV_FALLBACK_MODELS if m != sel]


def _parse_model_spec(model_spec: str) -> Tuple[str, str, str]:
    raw = str(model_spec or "").strip()
    m_claude = re.match(r"^claude:([^:]+)(?::([^:]+))?$", raw, re.IGNORECASE)
    if m_claude:
        return "claude", m_claude.group(1).strip(), (m_claude.group(2) or "").strip()
    m_agy = re.match(r"^agy:(.+)$", raw, re.IGNORECASE)
    if m_agy:
        return "agy", m_agy.group(1).strip(), ""
    return "agy", raw, ""


def _model_label(model_id: str) -> str:
    return _CHAT_MODEL_LABEL_BY_ID.get(str(model_id or ""), str(model_id or "?"))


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

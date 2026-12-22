"""Wait for the real reset time when a provider's quota is used up, instead of retrying on a timer.

Shared by the Python router and (through `core/orchestrator/quota_wait.py`) the PowerShell watcher.
Both read and write the same pause files in the state directory. Everything here costs 0 tokens.
"""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Tuple

from tgbot.services.usage import _parse_claude_reset_text, fetch_agy_usage, fetch_claude_usage_status

logger = logging.getLogger("ake.telegram.router")

PAUSE_FILES = {"gemini": ".gemini-quota-pause.json", "claude": ".claude-quota-pause.json"}
UNKNOWN_RESET_MIN = {"gemini": 30, "claude": 20}  # short wait when no reset time is known
RECHECK_AFTER = timedelta(minutes=60)  # how often a running wait is compared with real usage
MAX_WAIT = timedelta(days=8)  # longer than a weekly window means the text was misread
MARGIN = timedelta(minutes=1)
REOPEN_MIN_PCT = 5.0

_QUOTA_RE = re.compile(
    r"(?i)(resource_exhausted|\b429\b|quota|rate[\s_-]*limit|usage[\s_-]*limit|limit\s+reached"
    r"|(?:hit|reached)\s+your\s+(?:[\w-]+\s+){0,3}limit)"
)
_OVERLOAD_RE = re.compile(r"(?i)overloaded")  # busy servers, not a used-up quota
_DURATION_RE = re.compile(r"(?i)resets?\s+in\s+(?:(\d+)d)?\s*(?:(\d+)h)?\s*(?:(\d+)m)?\s*(?:(\d+)s)?")
_CLOCK_RE = re.compile(r"(?i)\bresets?\s+(?:at\s+)?([^\r\n\"]+)")
# A limit of one model family says nothing about the others, so it must not hold the whole provider.
_FAMILY_LIMIT_RE = re.compile(r"(?i)your\s+(?:[\w-]+\s+)?(?:opus|sonnet|haiku|fable)\s+(?:[\w-]+\s+)?limit")


class Wait(NamedTuple):
    until: datetime
    source: str  # "mesaj" (error text), "usage" (live quota) or "bilinmiyor" (short default)


def is_quota_error(text: str) -> bool:
    return bool(_QUOTA_RE.search(text or ""))


def parse_reset(text: str, now: datetime) -> Optional[datetime]:
    """Reset time stated by the CLI: "Resets in 19h54m26s" (agy) or "resets 3:20pm (Zone)" (Claude)."""
    found = _DURATION_RE.search(text or "")
    if found and any(found.groups()):
        days, hours, minutes, seconds = (int(g or 0) for g in found.groups())
        return now + timedelta(days=days, hours=hours, minutes=minutes, seconds=seconds)
    found = _CLOCK_RE.search(text or "")
    iso = _parse_claude_reset_text(found.group(1), now) if found else None
    if not iso:
        return None
    until = datetime.fromisoformat(iso)
    # A bare clock time that has just passed is read as tomorrow; the window is in fact open again.
    has_date = re.match(r"\s*[A-Za-z]{3,}\.?\s+\d", found.group(1))
    if not has_date and until - now > timedelta(hours=23):
        return now
    return until


def read_windows(provider: str, agy_exe: str = "auto", claude_exe: str = "auto") -> List[Tuple[float, Optional[datetime]]]:
    """(remaining %, reset time) of every quota window of the provider; empty when it cannot be read."""
    if provider == "gemini":
        usage = fetch_agy_usage(agy_exe, timeout=20)
        raw = [
            (0.0 if b.get("disabled") else float(b.get("remaining_fraction") or 0.0) * 100, b.get("reset_time"))
            for group in usage.get("groups") or [] if "gemini" in str(group.get("name")).lower()
            for b in group.get("buckets") or []
        ]
    else:
        usage = fetch_claude_usage_status(claude_exe, timeout=20)
        raw = [(usage.get(f"{w}_remaining_pct"), usage.get(f"{w}_reset_iso")) for w in ("session", "weekly")]
        if any(pct is None for pct, _ in raw):
            return []
    return [(float(pct), _parse_iso(reset)) for pct, reset in raw]


def resolve_wait(
    provider: str,
    error_text: str,
    windows: Callable[[], List[Tuple[float, Optional[datetime]]]],
    now: Optional[datetime] = None,
) -> Optional[Wait]:
    """How long to leave the provider alone, or None when the error is not about quota."""
    now = now or datetime.now().astimezone()
    short = Wait(now + timedelta(minutes=UNKNOWN_RESET_MIN[provider]), "bilinmiyor")
    if not is_quota_error(error_text):
        return short if provider == "claude" and _OVERLOAD_RE.search(error_text or "") else None
    if provider == "claude" and _FAMILY_LIMIT_RE.search(error_text):
        return short
    until, source = parse_reset(error_text, now), "mesaj"
    if until is None:
        # Several windows can be empty at once; work can only go on after the last of them resets.
        resets = [reset for pct, reset in windows() if pct <= 1.0 and reset and reset > now]
        until, source = (max(resets), "usage") if resets else (None, "")
    if until is None or until - now > MAX_WAIT:
        return short
    return Wait(until + MARGIN, source)


def record_wait(provider: str, error_text: str, state_dir: Path, **exes: str) -> Optional[Wait]:
    """Write the pause file for a quota error. Returns the wait, or None if it is not a quota error."""
    wait = resolve_wait(provider, error_text, lambda: read_windows(provider, **exes))
    if wait is None:
        return None
    path = Path(state_dir) / PAUSE_FILES[provider]
    now_iso = datetime.now().astimezone().isoformat()
    data: Dict[str, Any] = {
        "paused_at": now_iso,
        "checked_at": now_iso,
        "retry_after": wait.until.isoformat(),
        "provider": provider,
        "reason": f"{provider.upper()}_QUOTA_EXHAUSTED",
        "source": wait.source,
        "manual_lock": bool(_read(path).get("manual_lock")),
    }
    _write(path, data)
    return wait


def waiting_until(provider: str, state_dir: Optional[Path], **exes: str) -> Optional[datetime]:
    """End of the current wait, or None when the provider may be used.

    Once an hour the wait is compared with real usage, so a quota that comes back early (plan
    change, manual reset) is not left idle.
    """
    if state_dir is None:
        return None
    path = Path(state_dir) / PAUSE_FILES[provider]
    data = _read(path)
    until, now = _parse_iso(data.get("retry_after")), datetime.now().astimezone()
    # The panel's manual lock steers the watcher only; chats and projects keep their own choice.
    if until is None or until <= now or data.get("manual_lock"):
        return None
    checked = _parse_iso(data.get("checked_at") or data.get("paused_at"))
    if checked is None or now - checked >= RECHECK_AFTER:
        windows = read_windows(provider, **exes)
        if windows and all(pct >= REOPEN_MIN_PCT for pct, _ in windows):
            path.unlink(missing_ok=True)
            logger.info("%s quota is back before %s; wait removed.", provider, until)
            return None
        _write(path, {**data, "checked_at": now.isoformat()})
    return until


def format_until(until: datetime) -> str:
    """"15:20" today, "23.12 15:20" on another day."""
    local = until.astimezone()
    return local.strftime("%H:%M" if local.date() == datetime.now().date() else "%d.%m %H:%M")


def is_future(value: Any) -> bool:
    until = _parse_iso(value)
    return until is not None and until > datetime.now().astimezone()


def _parse_iso(value: Any) -> Optional[datetime]:
    try:
        # PowerShell writes 7 fractional digits; Python 3.9 accepts at most 6.
        text = re.sub(r"(\.\d{6})\d+", r"\1", str(value).replace("Z", "+00:00"))
        return datetime.fromisoformat(text).astimezone()
    except ValueError:
        return None


def _read(path: Path) -> Dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write(path: Path, data: Dict[str, Any]) -> None:
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)

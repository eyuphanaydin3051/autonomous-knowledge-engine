#!/usr/bin/env python3
"""Notification bridge & CLI for Autonomous Knowledge Engine (stdlib-only).

Supports Telegram, Discord, and ntfy providers with quiet-hours suppression,
credential/placeholder safety checks, dry-run mode, and JSONL attempt logging.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, time as dt_time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

CORE_ROOT = Path(__file__).resolve().parent.parent.parent
SUPPORTED_PROVIDERS = ("telegram", "discord", "ntfy")
MAX_LOG_LINES = 500
DEFAULT_HTTP_TIMEOUT_SEC = 10
# Retry policy for transient delivery failures (HTTP 429 / 5xx / network).
HTTP_MAX_ATTEMPTS = 3
HTTP_MAX_RETRY_AFTER_SEC = 60
_PLACEHOLDER_EXACT = frozenset({"", "NONE", "NULL", "PLACEHOLDER", "CHANGEME", "CHANGE_ME", "TODO"})


def _utc_now_iso() -> str:
    return datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")


def _strip_quotes(value: str) -> str:
    s = value.strip()
    if len(s) >= 2 and ((s[0] == '"' and s[-1] == '"') or (s[0] == "'" and s[-1] == "'")):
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


def parse_simple_yaml(text: str) -> Dict[str, Any]:
    """Minimal YAML parser fallback when PyYAML is unavailable."""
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
            parsed_val: Any
            if v.startswith("[") and v.endswith("]"):
                inner = v[1:-1].strip()
                parsed_val = (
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


def _load_yaml_file(path: Optional[Path]) -> Dict[str, Any]:
    if path is None or not path.is_file():
        return {}
    raw_text = path.read_text(encoding="utf-8-sig")
    try:
        import yaml  # type: ignore

        loaded = yaml.safe_load(raw_text)
        return loaded if isinstance(loaded, dict) else {}
    except ImportError:
        return parse_simple_yaml(raw_text)
    except Exception:
        return parse_simple_yaml(raw_text)


def _resolve_config_path(config_arg: Optional[str]) -> Optional[Path]:
    candidate_str = (config_arg or "").strip() or os.environ.get("AKE_CONFIG", "").strip()
    if candidate_str:
        p = Path(os.path.expandvars(candidate_str))
        if p.is_absolute():
            return p.resolve() if p.exists() else p
        cwd_cand = (Path.cwd() / p).resolve()
        if cwd_cand.is_file():
            return cwd_cand
        core_cand = (CORE_ROOT / p).resolve()
        if core_cand.is_file():
            return core_cand
        return cwd_cand

    for name in ("config.yaml", "config.example.yaml"):
        cand = CORE_ROOT / name
        if cand.is_file():
            return cand.resolve()
    return None


def _resolve_workspace_and_state(
    cfg: Dict[str, Any],
    config_path: Optional[Path],
    state_dir_override: Optional[str],
) -> Tuple[Path, Path]:
    base_dir = config_path.parent if config_path is not None else CORE_ROOT

    ws_raw = str(cfg.get("workspace_root") or "./workspace")
    ws_path = Path(os.path.expandvars(ws_raw))
    if not ws_path.is_absolute():
        ws_path = (base_dir / ws_path).resolve()
    else:
        ws_path = ws_path.resolve()

    if state_dir_override and state_dir_override.strip():
        state_path = Path(os.path.expandvars(state_dir_override.strip()))
        if not state_path.is_absolute():
            state_path = (Path.cwd() / state_path).resolve()
        else:
            state_path = state_path.resolve()
    else:
        state_raw = str(cfg.get("state_dir") or ".agent/scripts")
        state_path = Path(os.path.expandvars(state_raw))
        if not state_path.is_absolute():
            state_path = (ws_path / state_path).resolve()
        else:
            state_path = state_path.resolve()

    return ws_path, state_path


def _parse_dotenv_file(env_path: Path) -> Dict[str, str]:
    parsed: Dict[str, str] = {}
    if not env_path.is_file():
        return parsed
    try:
        content = env_path.read_text(encoding="utf-8-sig")
    except OSError:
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


def load_merged_env(
    config_path: Optional[Path],
    workspace_root: Optional[Path],
    core_root: Path = CORE_ROOT,
) -> Dict[str, str]:
    """Load .env files (core_root, workspace_root, config_dir) with os.environ override."""
    candidates: List[Path] = [core_root / ".env"]
    if workspace_root is not None:
        candidates.append(workspace_root / ".env")
        candidates.append(workspace_root / ".agent" / "config" / ".env")
    if config_path is not None:
        candidates.append(config_path.parent / ".env")

    seen: set = set()
    env_map: Dict[str, str] = {}
    for cand in candidates:
        try:
            key = str(cand.resolve()).lower() if os.name == "nt" else str(cand.resolve())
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


def _parse_hhmm(value: str) -> Optional[int]:
    if not isinstance(value, str):
        return None
    s = value.strip()
    if ":" not in s:
        return None
    parts = s.split(":", 1)
    if len(parts) != 2:
        return None
    try:
        hour = int(parts[0].strip())
        minute = int(parts[1].strip())
    except ValueError:
        return None
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return hour * 60 + minute


def is_in_quiet_hours(
    now_time: Optional[Union[dt_time, datetime, str]],
    start_str: Optional[str],
    end_str: Optional[str],
) -> bool:
    """Return True if now_time falls inside [start_str, end_str), handling wrap-around."""
    if not start_str or not end_str:
        return False
    start_min = _parse_hhmm(str(start_str))
    end_min = _parse_hhmm(str(end_str))
    if start_min is None or end_min is None:
        return False
    if start_min == end_min:
        return False

    if now_time is None:
        dt_now = datetime.now()
        now_min = dt_now.hour * 60 + dt_now.minute
    elif isinstance(now_time, datetime):
        now_min = now_time.hour * 60 + now_time.minute
    elif isinstance(now_time, dt_time):
        now_min = now_time.hour * 60 + now_time.minute
    elif isinstance(now_time, str):
        parsed = _parse_hhmm(now_time)
        if parsed is None:
            return False
        now_min = parsed
    else:
        return False

    if start_min < end_min:
        return start_min <= now_min < end_min
    return now_min >= start_min or now_min < end_min


def _is_missing_or_placeholder(value: Optional[str]) -> bool:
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


def _append_notification_log(state_dir: Path, entry: Dict[str, Any]) -> None:
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        log_path = state_dir / "notifications.jsonl"
        line = json.dumps(entry, ensure_ascii=False)
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")

        lines = log_path.read_text(encoding="utf-8").splitlines()
        if len(lines) > MAX_LOG_LINES:
            trimmed = "\n".join(lines[-MAX_LOG_LINES:]) + "\n"
            tmp_path = log_path.with_suffix(".jsonl.tmp")
            tmp_path.write_text(trimmed, encoding="utf-8")
            os.replace(str(tmp_path), str(log_path))
    except OSError:
        pass


def _retry_after_seconds(err_body: str) -> Optional[float]:
    """Return Telegram's `parameters.retry_after` (seconds) from an error body, if present."""
    try:
        data = json.loads(err_body)
        val = (data.get("parameters") or {}).get("retry_after")
        if val is not None:
            return float(val)
    except Exception:
        pass
    return None


def _retry_delay(attempt: int, status_code: Optional[int], err_body: str) -> Optional[float]:
    """Delay before the next attempt, or None when the failure is not transient."""
    if attempt >= HTTP_MAX_ATTEMPTS:
        return None
    jitter = random.uniform(0.0, 1.0)
    if status_code == 429:
        ra = _retry_after_seconds(err_body)
        base = ra if ra is not None else 2.0 * attempt
        if base > HTTP_MAX_RETRY_AFTER_SEC:
            return None
        return base + jitter
    if status_code is None or status_code >= 500:
        return 2.0 * attempt + jitter
    return None


def _urlopen_with_retry(
    url: str,
    body_bytes: bytes,
    headers: Dict[str, str],
    timeout: int,
) -> Tuple[bool, Optional[int], Optional[str], int]:
    """POST with bounded retries. Returns (ok, status_code, error_detail, attempts)."""
    attempt = 0
    while True:
        attempt += 1
        req = urllib.request.Request(url=url, data=body_bytes, headers=headers, method="POST")
        status_code: Optional[int] = None
        err_body = ""
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                status_code = getattr(resp, "status", None)
                if status_code is None:
                    status_code = resp.getcode()
                ok = 200 <= int(status_code) < 300
                if ok:
                    return True, int(status_code), None, attempt
                detail = f"HTTP {status_code}"
        except urllib.error.HTTPError as exc:
            status_code = int(exc.code)
            try:
                err_body = exc.read().decode("utf-8", errors="replace").strip()
            except Exception:
                pass
            detail = f"HTTP {exc.code}: {exc.reason}"
            if err_body:
                detail = f"{detail} ({err_body[:200]})"
        except (urllib.error.URLError, OSError, ValueError) as exc:
            detail = str(exc)
        delay = _retry_delay(attempt, status_code, err_body)
        if delay is None:
            return False, status_code, detail, attempt
        time.sleep(delay)


def _post_http(
    url: str,
    body_bytes: bytes,
    headers: Dict[str, str],
    timeout: int = DEFAULT_HTTP_TIMEOUT_SEC,
) -> Tuple[bool, Optional[int], Optional[str]]:
    ok, status_code, detail, _attempts = _urlopen_with_retry(url, body_bytes, headers, timeout)
    return ok, status_code, detail


def dispatch_notification(
    *,
    config_path: Optional[str] = None,
    state_dir_override: Optional[str] = None,
    event: str = "notification",
    title: str = "",
    message: str = "",
    provider_override: Optional[str] = None,
    webhook_url_override: Optional[str] = None,
    force: bool = False,
    dry_run: bool = False,
    now_time: Optional[Union[dt_time, datetime, str]] = None,
) -> Dict[str, Any]:
    """Evaluate policy, dispatch HTTP notification, and record JSONL telemetry."""
    resolved_cfg_path = _resolve_config_path(config_path)
    cfg = _load_yaml_file(resolved_cfg_path)
    workspace_root, state_dir = _resolve_workspace_and_state(
        cfg, resolved_cfg_path, state_dir_override
    )
    env_map = load_merged_env(resolved_cfg_path, workspace_root, CORE_ROOT)

    notif_cfg = cfg.get("notifications")
    if not isinstance(notif_cfg, dict):
        notif_cfg = {}

    enabled = bool(notif_cfg.get("enabled", False))
    raw_provider = (
        provider_override
        if provider_override is not None and provider_override.strip()
        else str(notif_cfg.get("provider") or "telegram")
    )
    provider = raw_provider.strip().lower()
    quiet_start = str(notif_cfg.get("quiet_hours_start") or "").strip()
    quiet_end = str(notif_cfg.get("quiet_hours_end") or "").strip()

    result: Dict[str, Any] = {
        "timestamp": _utc_now_iso(),
        "ok": True,
        "delivered": False,
        "dry_run": bool(dry_run),
        "force": bool(force),
        "event": event,
        "provider": provider,
        "title": title,
        "suppressed_reason": None,
        "status_code": None,
        "error": None,
        "state_dir": str(state_dir),
    }

    if provider not in SUPPORTED_PROVIDERS:
        result["ok"] = False
        result["error"] = f"Unsupported provider: {provider}"
        _append_notification_log(state_dir, result)
        return result

    if not enabled and not force:
        result["suppressed_reason"] = "disabled"
        _append_notification_log(state_dir, result)
        return result

    if not force and is_in_quiet_hours(now_time, quiet_start, quiet_end):
        result["suppressed_reason"] = "quiet_hours"
        _append_notification_log(state_dir, result)
        return result

    if dry_run:
        result["suppressed_reason"] = "dry_run"
        _append_notification_log(state_dir, result)
        return result

    webhook_override = (webhook_url_override or "").strip()
    target_url = ""
    body_bytes = b""
    headers: Dict[str, str] = {"User-Agent": "AKE-Notifier/1.0"}

    if provider == "telegram":
        token = env_map.get("TELEGRAM_BOT_TOKEN", "").strip()
        chat_id = env_map.get("TELEGRAM_ALLOWED_USER_ID", "").strip()
        if _is_missing_or_placeholder(token) or _is_missing_or_placeholder(chat_id):
            result["suppressed_reason"] = "missing_credentials"
            _append_notification_log(state_dir, result)
            return result

        api_base = (
            webhook_override
            or env_map.get("AKE_TELEGRAM_API_BASE", "").strip()
            or "https://api.telegram.org"
        ).rstrip("/")
        if _is_missing_or_placeholder(api_base):
            result["suppressed_reason"] = "missing_credentials"
            _append_notification_log(state_dir, result)
            return result

        target_url = f"{api_base}/bot{token}/sendMessage"
        clean_msg = message
        try:
            tg_dir = str(CORE_ROOT / "core" / "integrations" / "telegram")
            if tg_dir not in sys.path:
                sys.path.insert(0, tg_dir)
            import tg_formatter  # type: ignore

            clean_msg = tg_formatter.format_for_telegram(message)
        except Exception:
            pass
        text_body = f"[{title}]\n{clean_msg}" if title else clean_msg
        if len(text_body) > 4000:
            text_body = text_body[:3980] + "\n…(kısaltıldı)"
        payload = {"chat_id": chat_id, "text": text_body}
        body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"

    elif provider == "discord":
        webhook = webhook_override or env_map.get("DISCORD_WEBHOOK_URL", "").strip()
        if _is_missing_or_placeholder(webhook):
            result["suppressed_reason"] = "missing_credentials"
            _append_notification_log(state_dir, result)
            return result

        target_url = webhook
        content_body = f"**{title}**\n{message}" if title else message
        payload = {"content": content_body}
        body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"

    elif provider == "ntfy":
        ntfy_url = webhook_override or env_map.get("NTFY_TOPIC_URL", "").strip()
        if _is_missing_or_placeholder(ntfy_url):
            result["suppressed_reason"] = "missing_credentials"
            _append_notification_log(state_dir, result)
            return result

        target_url = ntfy_url
        body_bytes = (message or "").encode("utf-8")
        headers["Content-Type"] = "text/plain; charset=utf-8"
        safe_title = " ".join((title or "").splitlines()).strip()
        if safe_title:
            headers["Title"] = safe_title

    success, status_code, err_msg = _post_http(target_url, body_bytes, headers)
    result["delivered"] = success
    result["ok"] = success
    result["status_code"] = status_code
    result["error"] = err_msg

    _append_notification_log(state_dir, result)
    return result


def send_telegram_document(
    file_path: Union[str, Path],
    *,
    caption: str = "",
    config_path: Optional[str] = None,
    timeout: int = 90,
) -> Dict[str, Any]:
    """Send a local file (e.g. compiled PDF) directly to the authorized Telegram user via sendDocument."""
    fp = Path(str(file_path)).resolve()
    if not fp.is_file():
        return {"ok": False, "error": f"File not found: {fp}"}
    if fp.stat().st_size > 50 * 1024 * 1024:
        return {"ok": False, "error": "File exceeds Telegram 50 MB limit"}

    resolved_cfg_path = _resolve_config_path(config_path)
    cfg = _load_yaml_file(resolved_cfg_path)
    ws_root, _ = _resolve_workspace_and_state(cfg, resolved_cfg_path, None)
    env_map = load_merged_env(resolved_cfg_path, ws_root, CORE_ROOT)

    token = env_map.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = env_map.get("TELEGRAM_ALLOWED_USER_ID", "").strip()
    if _is_missing_or_placeholder(token) or _is_missing_or_placeholder(chat_id):
        return {"ok": False, "error": "missing_credentials"}

    api_base = (env_map.get("AKE_TELEGRAM_API_BASE", "").strip() or "https://api.telegram.org").rstrip("/")
    target_url = f"{api_base}/bot{token}/sendDocument"

    import time as _time

    boundary = f"----AKEBoundary{int(_time.time() * 1000)}"
    parts: List[bytes] = []
    parts.append(
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="chat_id"\r\n\r\n'
        f"{chat_id}\r\n".encode("utf-8")
    )
    if caption:
        parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="caption"\r\n\r\n'
            f"{caption[:950]}\r\n".encode("utf-8")
        )
    file_bytes = fp.read_bytes()
    safe_name = fp.name.replace('"', "_")
    parts.append(
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="document"; filename="{safe_name}"\r\n'
        f"Content-Type: application/octet-stream\r\n\r\n".encode("utf-8")
        + file_bytes
        + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    body_bytes = b"".join(parts)

    headers = {
        "User-Agent": "AKE-Notifier/1.0",
        "Content-Type": f"multipart/form-data; boundary={boundary}",
    }
    ok, status_code, detail, attempts = _urlopen_with_retry(target_url, body_bytes, headers, timeout)
    result: Dict[str, Any] = {"ok": ok, "status_code": status_code, "file": str(fp)}
    if attempts > 1:
        result["attempts"] = attempts
    if not ok:
        result["error"] = detail or "send_failed"
    return result


def _add_common_arguments(
    subparser: argparse.ArgumentParser,
    *,
    default_event: str,
    default_title: str,
    default_message: str,
) -> None:
    subparser.add_argument("--config", default="", help="Path to config.yaml.")
    subparser.add_argument("--state-dir", default="", help="Override state directory.")
    subparser.add_argument("--event", default=default_event, help="Event identifier.")
    subparser.add_argument("--title", default=default_title, help="Notification title.")
    subparser.add_argument("--message", default=default_message, help="Notification body.")
    subparser.add_argument(
        "--provider",
        choices=SUPPORTED_PROVIDERS,
        default=None,
        help="Override notification provider (telegram, discord, ntfy).",
    )
    subparser.add_argument(
        "--webhook-url",
        default="",
        help="Override Discord webhook URL, ntfy topic URL, or Telegram API base URL.",
    )
    subparser.add_argument(
        "--force",
        action="store_true",
        help="Bypass disabled check and quiet hours.",
    )
    subparser.add_argument(
        "--dry-run",
        action="store_true",
        help="Evaluate and log without making an HTTP request.",
    )
    subparser.add_argument(
        "--json",
        action="store_true",
        help="Output result as JSON.",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Autonomous Knowledge Engine notification bridge."
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    p_send = subparsers.add_parser("send", help="Send a notification.")
    _add_common_arguments(
        p_send,
        default_event="notification",
        default_title="AKE Notification",
        default_message="",
    )

    p_test = subparsers.add_parser("test", help="Send a test notification.")
    _add_common_arguments(
        p_test,
        default_event="test_notification",
        default_title="AKE Test Notification",
        default_message="Test notification from Autonomous Knowledge Engine.",
    )

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    result = dispatch_notification(
        config_path=args.config or None,
        state_dir_override=args.state_dir or None,
        event=args.event,
        title=args.title,
        message=args.message,
        provider_override=args.provider,
        webhook_url_override=args.webhook_url or None,
        force=bool(args.force),
        dry_run=bool(args.dry_run),
    )

    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        if result["delivered"]:
            print(f"[OK] Delivered ({result['provider']}) event={result['event']}")
        elif result["suppressed_reason"]:
            print(
                f"[SKIP] Suppressed ({result['suppressed_reason']}) "
                f"provider={result['provider']} event={result['event']}"
            )
        else:
            print(
                f"[ERR] Failed ({result['provider']}) event={result['event']}: "
                f"{result.get('error') or 'unknown error'}"
            )

    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())

"""Phase 5 API module for Autonomous Knowledge Engine (AKE) Dashboard.

Provides backend handlers for:
- Dry-run orchestration preview via `watcher.ps1 -DryRun`
- Telemetry and model/course/daily metrics aggregation from `metrics.jsonl`,
  `oturumlar.json`, `notifications.jsonl`, and `.gemini-quota-pause.json`
- Notification settings inspection/update in `config.yaml` (with `.env`
  presence booleans only, never exposing raw secrets) and test dispatch
  via `notifier.py`
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

CORE_ROOT = Path(__file__).resolve().parent.parent.parent
ORCHESTRATOR_DIR = CORE_ROOT / "core" / "orchestrator"

_CONFIG_LOCK = threading.Lock()

VALID_DRY_RUN_MODES: Tuple[str, ...] = (
    "CourseLoop",
    "HomeworkLoop",
    "NewFileWatch",
    "DailyAudit",
    "Organize",
    "NightPipeline",
)
VALID_NOTIFY_PROVIDERS: Tuple[str, ...] = ("telegram", "discord", "ntfy")

_SAFE_COURSE_RE = re.compile(r"^$|^[A-Za-z0-9_.\-]{1,40}$")
_HH_MM_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
_DRY_RUN_MARKER = "DRY_RUN_JSON:"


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


def _parse_json_stdout(stdout: str) -> Any:
    text = (stdout or "").strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except Exception:
        pass
    for line in reversed(text.splitlines()):
        s = line.strip()
        if not s:
            continue
        if s.startswith("{") or s.startswith("["):
            try:
                return json.loads(s)
            except Exception:
                continue
    return None


def _extract_dry_run_json(stdout: str) -> Any:
    text = stdout or ""
    idx = text.find(_DRY_RUN_MARKER)
    if idx != -1:
        after = text[idx + len(_DRY_RUN_MARKER) :].lstrip()
        if after:
            try:
                return json.loads(after)
            except Exception:
                pass
            decoder = json.JSONDecoder()
            for pos, ch in enumerate(after):
                if ch in ("{", "["):
                    try:
                        obj, _end = decoder.raw_decode(after[pos:])
                        return obj
                    except Exception:
                        continue
    return _parse_json_stdout(text)


def _parse_timestamp_dt(value: Any) -> Optional[datetime]:
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value), tz=timezone.utc)
        except Exception:
            return None
    if not isinstance(value, str):
        return None
    s = value.strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(s[: len(fmt) + 2 if fmt == "%Y-%m-%d" else 19], fmt).replace(
                tzinfo=timezone.utc
            )
        except Exception:
            continue
    return None


def _parse_timestamp_epoch(value: Any) -> float:
    dt = _parse_timestamp_dt(value)
    return dt.timestamp() if dt is not None else 0.0


def _extract_date_str(value: Any, dt: Optional[datetime] = None) -> str:
    if isinstance(value, str):
        m = re.match(r"^(\d{4}-\d{2}-\d{2})", value.strip())
        if m:
            return m.group(1)
    if dt is not None:
        return dt.strftime("%Y-%m-%d")
    return ""


def _coerce_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("true", "1", "yes", "on", "evet"):
            return True
        if low in ("false", "0", "no", "off", "hayir", "hayır"):
            return False
    return default


def _coerce_int(value: Any, default: int = 0) -> int:
    if value is None or isinstance(value, bool):
        return default
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _coerce_float(value: Any, default: Optional[float] = None) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _subprocess_env_utf8() -> Dict[str, str]:
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _load_yaml_dict(path: Path) -> Dict[str, Any]:
    raw_text = _read_text_safe(path)
    if not raw_text.strip():
        return {}
    try:
        import yaml  # type: ignore

        loaded = yaml.safe_load(raw_text)
        return loaded if isinstance(loaded, dict) else {}
    except ImportError:
        pass

    root: Dict[str, Any] = {}
    stack: List[Tuple[int, Any]] = [(-1, root)]
    lines = raw_text.splitlines()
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


def _read_dotenv_file(path: Path) -> Dict[str, str]:
    values: Dict[str, str] = {}
    text = _read_text_safe(path)
    if not text:
        return values
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and ((val[0] == '"' and val[-1] == '"') or (val[0] == "'" and val[-1] == "'")):
            val = val[1:-1]
        if key:
            values[key] = val
    return values


def _collect_env_map(config_path: Path) -> Tuple[Dict[str, str], bool]:
    merged: Dict[str, str] = {}
    env_found = False
    candidates: List[Path] = []
    cfg_dir = Path(config_path).resolve().parent
    for cand in (CORE_ROOT / ".env", cfg_dir / ".env"):
        if cand not in candidates:
            candidates.append(cand)
    for cand in candidates:
        if cand.is_file():
            env_found = True
            merged.update(_read_dotenv_file(cand))
    for key in (
        "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_ALLOWED_USER_ID",
        "TELEGRAM_CHAT_ID",
        "DISCORD_WEBHOOK_URL",
        "NTFY_TOPIC_URL",
    ):
        env_val = os.environ.get(key)
        if env_val is not None and env_val.strip():
            merged[key] = env_val.strip()
    return merged, env_found


# ---------------------------------------------------------------------------
# 1. Dry-Run Preview API
# ---------------------------------------------------------------------------


def run_dry_run(
    config_path: Path, mode: str = "NewFileWatch", course: str = ""
) -> Tuple[int, Dict[str, Any]]:
    """Execute `watcher.ps1 -DryRun` and return structured preview JSON."""
    cleaned_mode = str(mode or "NewFileWatch").strip()
    if cleaned_mode not in VALID_DRY_RUN_MODES:
        return 400, {
            "ok": False,
            "mode": cleaned_mode,
            "course": "",
            "items": [],
            "summary": {},
            "rawText": "",
            "message": (
                f"Geçersiz dry-run modu: '{cleaned_mode}'. "
                f"Desteklenen modlar: {', '.join(VALID_DRY_RUN_MODES)}"
            ),
        }

    cleaned_course = str(course or "").strip()
    if cleaned_course in (".", "..") or not _SAFE_COURSE_RE.fullmatch(cleaned_course):
        return 400, {
            "ok": False,
            "mode": cleaned_mode,
            "course": cleaned_course,
            "items": [],
            "summary": {},
            "rawText": "",
            "message": f"Geçersiz ders filtresi: {cleaned_course}",
        }

    cfg_resolved = Path(config_path).resolve()
    watcher_ps1 = ORCHESTRATOR_DIR / "watcher.ps1"
    if not watcher_ps1.is_file():
        return 500, {
            "ok": False,
            "mode": cleaned_mode,
            "course": cleaned_course,
            "items": [],
            "summary": {},
            "rawText": "",
            "message": f"watcher.ps1 bulunamadı: {watcher_ps1}",
        }

    cmd: List[str] = [
        "powershell",
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(watcher_ps1),
        "-ConfigPath",
        str(cfg_resolved),
        "-Mode",
        cleaned_mode,
    ]
    if cleaned_course:
        cmd.extend(["-Course", cleaned_course])
    cmd.append("-DryRun")

    kwargs: Dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": 45,
        "cwd": str(ORCHESTRATOR_DIR),
        "env": _subprocess_env_utf8(),
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    try:
        proc = subprocess.run(cmd, **kwargs)
    except subprocess.TimeoutExpired:
        return 500, {
            "ok": False,
            "mode": cleaned_mode,
            "course": cleaned_course,
            "items": [],
            "summary": {},
            "rawText": "",
            "message": "Dry-run önizlemesi zaman aşımına uğradı (45s).",
        }
    except OSError as exc:
        return 500, {
            "ok": False,
            "mode": cleaned_mode,
            "course": cleaned_course,
            "items": [],
            "summary": {},
            "rawText": "",
            "message": f"PowerShell çalıştırılamadı: {exc}",
        }

    stdout = proc.stdout or ""
    stderr = proc.stderr or ""
    raw_text = stdout if stdout.strip() else stderr

    if proc.returncode != 0:
        err_detail = stderr.strip() or stdout.strip() or f"Çıkış kodu: {proc.returncode}"
        return 500, {
            "ok": False,
            "mode": cleaned_mode,
            "course": cleaned_course,
            "items": [],
            "summary": {},
            "rawText": raw_text,
            "message": f"Dry-run başarısız oldu: {err_detail}",
        }

    parsed = _extract_dry_run_json(stdout)
    if parsed is None:
        return 500, {
            "ok": False,
            "mode": cleaned_mode,
            "course": cleaned_course,
            "items": [],
            "summary": {},
            "rawText": raw_text,
            "message": "Dry-run çıktısından geçerli JSON ayrıştırılamadı.",
        }

    items: List[Any] = []
    summary: Dict[str, Any] = {}
    if isinstance(parsed, dict):
        for key in ("items", "actions", "queue", "plan"):
            if isinstance(parsed.get(key), list):
                items = list(parsed[key])
                break
        if isinstance(parsed.get("summary"), dict):
            summary = dict(parsed["summary"])
        else:
            for k, v in parsed.items():
                if k not in ("items", "actions", "queue", "plan", "ok", "mode", "course", "rawText"):
                    summary[k] = v
        summary.setdefault("total", len(items))
    elif isinstance(parsed, list):
        items = list(parsed)
        summary = {"total": len(items)}
    else:
        return 500, {
            "ok": False,
            "mode": cleaned_mode,
            "course": cleaned_course,
            "items": [],
            "summary": {},
            "rawText": raw_text,
            "message": "Dry-run JSON çıktısı beklenen biçimde değil.",
        }

    return 200, {
        "ok": True,
        "mode": cleaned_mode,
        "course": cleaned_course,
        "items": items,
        "summary": summary,
        "rawText": stdout,
    }


# ---------------------------------------------------------------------------
# 2. Telemetry & Metrics API
# ---------------------------------------------------------------------------


def _infer_course_from_target(target: str) -> str:
    if not target:
        return ""
    head = target.split("/", 1)[0].strip()
    if head and head not in (".", "..") and re.fullmatch(r"[A-Za-z0-9_.\-]{1,40}", head):
        return head
    return ""


def _normalize_telemetry_record(raw: Dict[str, Any], source: str) -> Dict[str, Any]:
    ts_raw = (
        raw.get("timestamp")
        or raw.get("Timestamp")
        or raw.get("ts")
        or raw.get("created_at")
        or raw.get("date")
        or ""
    )
    dt = _parse_timestamp_dt(ts_raw)
    epoch = dt.timestamp() if dt is not None else 0.0
    ts_str = str(ts_raw).strip() if ts_raw else (dt.strftime("%Y-%m-%dT%H:%M:%SZ") if dt else "")
    date_str = _extract_date_str(ts_str, dt)

    target = str(raw.get("target") or raw.get("Target") or "").strip()
    course = str(raw.get("course") or raw.get("Course") or "").strip()
    if not course:
        course = _infer_course_from_target(target)
    if not course:
        course = "Genel"

    model = str(
        raw.get("model")
        or raw.get("Model")
        or raw.get("selected_model")
        or raw.get("selectedModel")
        or ""
    ).strip() or "unknown"

    primary_model = str(
        raw.get("primary_model") or raw.get("primaryModel") or ""
    ).strip()

    mode = str(raw.get("mode") or raw.get("Mode") or "").strip()
    conv_id = str(
        raw.get("conversation_id")
        or raw.get("ConversationId")
        or raw.get("session_id")
        or raw.get("run_id")
        or ""
    ).strip()

    exit_code_val = raw.get("exit_code") if "exit_code" in raw else raw.get("ExitCode")
    exit_code: Optional[int] = _coerce_int(exit_code_val, 0) if exit_code_val is not None else None

    if "success" in raw:
        success = _coerce_bool(raw.get("success"), False)
    elif "ok" in raw:
        success = _coerce_bool(raw.get("ok"), False)
    elif exit_code is not None:
        success = exit_code == 0
    else:
        status_str = str(raw.get("status") or raw.get("Status") or "").strip().lower()
        success = status_str in ("ok", "success", "succeeded", "completed", "done")

    if any(k in raw for k in ("fallback_used", "fallbackUsed", "is_fallback", "fallback", "used_fallback")):
        fallback_used = _coerce_bool(
            raw.get("fallback_used")
            if "fallback_used" in raw
            else raw.get("fallbackUsed")
            if "fallbackUsed" in raw
            else raw.get("is_fallback")
            if "is_fallback" in raw
            else raw.get("fallback")
            if "fallback" in raw
            else raw.get("used_fallback"),
            False,
        )
    elif primary_model and model != "unknown" and primary_model != model:
        fallback_used = True
    else:
        attempt_val = _coerce_int(raw.get("attempt") or raw.get("attempt_index"), 0)
        fallback_used = attempt_val > 1

    duration_sec = _coerce_float(
        raw.get("duration_sec")
        if "duration_sec" in raw
        else raw.get("DurationSec")
        if "DurationSec" in raw
        else raw.get("duration"),
        None,
    )
    if duration_sec is not None and duration_sec < 0:
        duration_sec = 0.0

    pdf_retries = max(
        0,
        _coerce_int(
            raw.get("pdf_retries")
            if "pdf_retries" in raw
            else raw.get("pdfRetries")
            if "pdfRetries" in raw
            else raw.get("pdf_retry_count")
            if "pdf_retry_count" in raw
            else raw.get("latex_retries"),
            0,
        ),
    )

    total_tokens = raw.get("total_tokens") if "total_tokens" in raw else raw.get("TotalTokens")

    return {
        "timestamp": ts_str,
        "date": date_str,
        "course": course,
        "target": target,
        "mode": mode,
        "model": model,
        "primary_model": primary_model,
        "success": success,
        "exit_code": exit_code,
        "duration_sec": round(duration_sec, 2) if duration_sec is not None else None,
        "fallback_used": fallback_used,
        "pdf_retries": pdf_retries,
        "total_tokens": _coerce_int(total_tokens, 0) if total_tokens is not None else None,
        "conversation_id": conv_id,
        "source": source,
        "_epoch": epoch,
    }


def _read_jsonl_safe(path: Path) -> List[Dict[str, Any]]:
    text = _read_text_safe(path)
    if not text:
        return []
    entries: List[Dict[str, Any]] = []
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
            if isinstance(obj, dict):
                entries.append(obj)
        except Exception:
            continue
    return entries


def _read_quota_state(quota_path: Optional[Path]) -> Dict[str, Any]:
    if quota_path is None or not quota_path.is_file():
        return {
            "active": False,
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
    data = _read_json_safe(quota_path, None)
    if not isinstance(data, dict):
        return {
            "active": False,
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
    backoff_step = _coerce_int(data.get("backoff_step"), 0)
    error_code = data.get("error_code")
    manual_lock = bool(data.get("manual_lock", False))
    reason = data.get("reason") or data.get("Reason")
    remaining_sec = 0
    dt = _parse_timestamp_dt(retry_after)
    if dt is not None:
        diff = int((dt - datetime.now(timezone.utc)).total_seconds())
        if diff > 0:
            remaining_sec = diff
    paused = bool(manual_lock or remaining_sec > 0)
    return {
        "active": paused,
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


def get_metrics(
    state_dir: Path,
    sessions_path: Optional[Path] = None,
    quota_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Aggregate run telemetry, model/course/daily breakdowns, notifications, and quota state."""
    state_dir = Path(state_dir).resolve()
    metrics_path = state_dir / "metrics.jsonl"
    notifications_path = state_dir / "notifications.jsonl"
    resolved_sessions = Path(sessions_path).resolve() if sessions_path is not None else (state_dir / "oturumlar.json")
    resolved_quota = Path(quota_path).resolve() if quota_path is not None else (state_dir / ".gemini-quota-pause.json")

    raw_metrics = _read_jsonl_safe(metrics_path)
    normalized_records: List[Dict[str, Any]] = []
    seen_cids = set()
    seen_sigs = set()

    for idx, entry in enumerate(raw_metrics):
        rec = _normalize_telemetry_record(entry, source="metrics")
        rec["_seq"] = idx
        normalized_records.append(rec)
        if rec["conversation_id"]:
            seen_cids.add(rec["conversation_id"])
        sig = (rec["timestamp"][:16], rec["target"], rec["model"])
        seen_sigs.add(sig)

    sessions_raw = _read_json_safe(resolved_sessions, [])
    if isinstance(sessions_raw, dict):
        sessions_raw = [sessions_raw]
    if isinstance(sessions_raw, list):
        seq_base = len(normalized_records)
        for offset, entry in enumerate(sessions_raw):
            if not isinstance(entry, dict):
                continue
            rec = _normalize_telemetry_record(entry, source="sessions")
            cid = rec["conversation_id"]
            sig = (rec["timestamp"][:16], rec["target"], rec["model"])
            if cid and cid in seen_cids:
                continue
            if sig in seen_sigs:
                continue
            rec["_seq"] = seq_base + offset
            normalized_records.append(rec)
            seen_sigs.add(sig)

    total_runs = len(normalized_records)
    success_count = sum(1 for r in normalized_records if r["success"])
    failed_count = total_runs - success_count
    fallback_count = sum(1 for r in normalized_records if r["fallback_used"])
    total_pdf_retries = sum(r["pdf_retries"] for r in normalized_records)

    durations = [r["duration_sec"] for r in normalized_records if r["duration_sec"] is not None]
    avg_duration_sec = round(sum(durations) / len(durations), 2) if durations else 0.0
    success_rate_pct = round((success_count / total_runs) * 100.0, 1) if total_runs > 0 else 0.0
    fallback_rate_pct = round((fallback_count / total_runs) * 100.0, 1) if total_runs > 0 else 0.0

    model_buckets: Dict[str, Dict[str, Any]] = {}
    course_buckets: Dict[str, Dict[str, int]] = {}
    daily_buckets: Dict[str, Dict[str, int]] = {}

    for rec in normalized_records:
        m_name = rec["model"]
        m_b = model_buckets.setdefault(
            m_name,
            {"model": m_name, "total": 0, "success": 0, "failed": 0, "_dur_sum": 0.0, "_dur_n": 0},
        )
        m_b["total"] += 1
        if rec["success"]:
            m_b["success"] += 1
        else:
            m_b["failed"] += 1
        if rec["duration_sec"] is not None:
            m_b["_dur_sum"] += rec["duration_sec"]
            m_b["_dur_n"] += 1

        c_name = rec["course"]
        c_b = course_buckets.setdefault(c_name, {"course": c_name, "total": 0, "success": 0, "failed": 0})
        c_b["total"] += 1
        if rec["success"]:
            c_b["success"] += 1
        else:
            c_b["failed"] += 1

        d_name = rec["date"]
        if d_name:
            d_b = daily_buckets.setdefault(d_name, {"date": d_name, "total": 0, "success": 0, "fallback": 0})
            d_b["total"] += 1
            if rec["success"]:
                d_b["success"] += 1
            if rec["fallback_used"]:
                d_b["fallback"] += 1

    models_list: List[Dict[str, Any]] = []
    for m_b in model_buckets.values():
        avg_m = round(m_b["_dur_sum"] / m_b["_dur_n"], 2) if m_b["_dur_n"] > 0 else 0.0
        models_list.append(
            {
                "model": m_b["model"],
                "total": m_b["total"],
                "success": m_b["success"],
                "failed": m_b["failed"],
                "avg_duration_sec": avg_m,
            }
        )
    models_list.sort(key=lambda item: (-item["total"], item["model"]))

    courses_list = sorted(course_buckets.values(), key=lambda item: (-item["total"], item["course"]))
    daily_list = sorted(daily_buckets.values(), key=lambda item: item["date"])

    sorted_recent = sorted(
        normalized_records,
        key=lambda r: (r["_epoch"], r["_seq"]),
        reverse=True,
    )[:20]
    recent_list: List[Dict[str, Any]] = []
    for r in sorted_recent:
        clean_entry = {k: v for k, v in r.items() if not k.startswith("_")}
        recent_list.append(clean_entry)

    raw_notifs = _read_jsonl_safe(notifications_path)
    notif_sortable: List[Tuple[float, int, Dict[str, Any]]] = []
    for idx, n_entry in enumerate(raw_notifs):
        n_ts = _parse_timestamp_epoch(
            n_entry.get("timestamp") or n_entry.get("ts") or n_entry.get("created_at")
        )
        notif_sortable.append((n_ts, idx, n_entry))
    notif_sortable.sort(key=lambda row: (row[0], row[1]), reverse=True)
    notifications_list = [row[2] for row in notif_sortable[:20]]

    return {
        "ok": True,
        "total_runs": total_runs,
        "success_count": success_count,
        "failed_count": failed_count,
        "success_rate_pct": success_rate_pct,
        "fallback_count": fallback_count,
        "fallback_rate_pct": fallback_rate_pct,
        "avg_duration_sec": avg_duration_sec,
        "total_pdf_retries": total_pdf_retries,
        "models": models_list,
        "courses": courses_list,
        "daily": daily_list,
        "recent": recent_list,
        "notifications": notifications_list,
        "quota": _read_quota_state(resolved_quota),
    }


# ---------------------------------------------------------------------------
# 3. Notification Settings & Test Dispatch API
# ---------------------------------------------------------------------------


def get_notification_settings(config_path: Path) -> Dict[str, Any]:
    """Read `notifications` config and `.env` presence flags without exposing secrets."""
    cfg_resolved = Path(config_path).resolve()
    with _CONFIG_LOCK:
        cfg = _load_yaml_dict(cfg_resolved)

    notif = cfg.get("notifications")
    if not isinstance(notif, dict):
        notif = {}

    enabled = _coerce_bool(notif.get("enabled"), False)
    provider = str(notif.get("provider") or "telegram").strip().lower()
    if provider not in VALID_NOTIFY_PROVIDERS:
        provider = "telegram"
    quiet_start = str(notif.get("quiet_hours_start") or "01:00").strip()
    if not _HH_MM_RE.fullmatch(quiet_start):
        quiet_start = "01:00"
    quiet_end = str(notif.get("quiet_hours_end") or "08:00").strip()
    if not _HH_MM_RE.fullmatch(quiet_end):
        quiet_end = "08:00"

    env_map, env_file_exists = _collect_env_map(cfg_resolved)
    has_telegram_token = bool(env_map.get("TELEGRAM_BOT_TOKEN", "").strip())
    has_telegram_user_id = bool(
        env_map.get("TELEGRAM_ALLOWED_USER_ID", "").strip()
        or env_map.get("TELEGRAM_CHAT_ID", "").strip()
    )
    has_discord_webhook = bool(env_map.get("DISCORD_WEBHOOK_URL", "").strip())
    has_ntfy_topic = bool(env_map.get("NTFY_TOPIC_URL", "").strip())

    return {
        "ok": True,
        "enabled": enabled,
        "provider": provider,
        "quiet_hours_start": quiet_start,
        "quiet_hours_end": quiet_end,
        "env_file_exists": env_file_exists,
        "has_telegram_token": has_telegram_token,
        "has_telegram_user_id": has_telegram_user_id,
        "has_discord_webhook": has_discord_webhook,
        "has_ntfy_topic": has_ntfy_topic,
        "telegram_configured": has_telegram_token and has_telegram_user_id,
        "discord_configured": has_discord_webhook,
        "ntfy_configured": has_ntfy_topic,
    }


def _dump_simple_yaml_block(key: str, data: Dict[str, Any]) -> str:
    lines = [f"{key}:"]
    for sub_k, sub_v in data.items():
        if isinstance(sub_v, bool):
            val_str = "true" if sub_v else "false"
        elif isinstance(sub_v, (int, float)):
            val_str = str(sub_v)
        else:
            escaped = str(sub_v).replace('"', '\\"')
            val_str = f'"{escaped}"'
        lines.append(f"  {sub_k}: {val_str}")
    return "\n".join(lines)


def _save_notifications_config(config_path: Path, updates: Dict[str, Any]) -> None:
    cfg_resolved = Path(config_path).resolve()
    cfg_resolved.parent.mkdir(parents=True, exist_ok=True)

    with _CONFIG_LOCK:
        try:
            import yaml  # type: ignore

            raw_text = _read_text_safe(cfg_resolved)
            loaded = yaml.safe_load(raw_text) if raw_text.strip() else {}
            if not isinstance(loaded, dict):
                loaded = {}
            cur_notif = loaded.get("notifications")
            if not isinstance(cur_notif, dict):
                cur_notif = {}
            cur_notif.update(updates)
            loaded["notifications"] = cur_notif
            dumped = yaml.safe_dump(
                loaded,
                allow_unicode=True,
                sort_keys=False,
                default_flow_style=False,
            )
            tmp_path = cfg_resolved.with_suffix(cfg_resolved.suffix + ".tmp")
            tmp_path.write_text(dumped, encoding="utf-8")
            os.replace(str(tmp_path), str(cfg_resolved))
            return
        except ImportError:
            pass

        raw_text = _read_text_safe(cfg_resolved)
        loaded = _load_yaml_dict(cfg_resolved)
        cur_notif = loaded.get("notifications") if isinstance(loaded.get("notifications"), dict) else {}
        merged_notif = dict(cur_notif)
        merged_notif.update(updates)
        block_text = _dump_simple_yaml_block("notifications", merged_notif)

        lines = raw_text.splitlines() if raw_text else []
        new_lines: List[str] = []
        in_block = False
        replaced = False
        for line in lines:
            if not in_block and re.match(r"^notifications\s*:\s*(?:#.*)?$", line):
                in_block = True
                replaced = True
                new_lines.extend(block_text.splitlines())
                continue
            if in_block:
                stripped = line.strip()
                if stripped == "" or line.startswith((" ", "\t")) or stripped.startswith("#"):
                    continue
                in_block = False
            new_lines.append(line)

        if not replaced:
            if new_lines and new_lines[-1].strip():
                new_lines.append("")
            new_lines.extend(block_text.splitlines())

        out_text = "\n".join(new_lines).rstrip() + "\n"
        tmp_path = cfg_resolved.with_suffix(cfg_resolved.suffix + ".tmp")
        tmp_path.write_text(out_text, encoding="utf-8")
        os.replace(str(tmp_path), str(cfg_resolved))


def handle_notify_post(
    config_path: Path, state_dir: Path, body: Dict[str, Any]
) -> Tuple[int, Dict[str, Any]]:
    """Save notification settings in `config.yaml` and/or trigger `notifier.py test`."""
    if not isinstance(body, dict):
        return 400, {"ok": False, "message": "Geçersiz istek gövdesi."}

    cfg_resolved = Path(config_path).resolve()
    state_resolved = Path(state_dir).resolve()
    action = str(body.get("action") or "").strip().lower()

    has_config_fields = any(
        k in body for k in ("enabled", "provider", "quiet_hours_start", "quiet_hours_end")
    )

    if action == "save" or has_config_fields:
        updates: Dict[str, Any] = {}
        if "enabled" in body:
            updates["enabled"] = _coerce_bool(body.get("enabled"), False)
        if "provider" in body:
            prov = str(body.get("provider") or "").strip().lower()
            if prov not in VALID_NOTIFY_PROVIDERS:
                return 400, {
                    "ok": False,
                    "message": (
                        f"Geçersiz bildirim sağlayıcısı: '{prov}'. "
                        f"Geçerli seçenekler: {', '.join(VALID_NOTIFY_PROVIDERS)}"
                    ),
                }
            updates["provider"] = prov
        if "quiet_hours_start" in body:
            qs = str(body.get("quiet_hours_start") or "").strip()
            if not _HH_MM_RE.fullmatch(qs):
                return 400, {
                    "ok": False,
                    "message": "quiet_hours_start HH:MM (00:00-23:59) biçiminde olmalıdır.",
                }
            updates["quiet_hours_start"] = qs
        if "quiet_hours_end" in body:
            qe = str(body.get("quiet_hours_end") or "").strip()
            if not _HH_MM_RE.fullmatch(qe):
                return 400, {
                    "ok": False,
                    "message": "quiet_hours_end HH:MM (00:00-23:59) biçiminde olmalıdır.",
                }
            updates["quiet_hours_end"] = qe

        if updates:
            try:
                _save_notifications_config(cfg_resolved, updates)
            except OSError as exc:
                return 500, {
                    "ok": False,
                    "message": f"Bildirim ayarları kaydedilemedi: {exc}",
                }

        settings = get_notification_settings(cfg_resolved)
        if action == "save":
            return 200, {
                "ok": True,
                "saved": True,
                "settings": settings,
                "message": "Bildirim ayarları kaydedildi.",
            }
    else:
        settings = get_notification_settings(cfg_resolved)

    if action not in ("", "test"):
        return 400, {
            "ok": False,
            "message": f"Bilinmeyen bildirim işlemi: {action}",
            "settings": settings,
        }

    notifier_py = ORCHESTRATOR_DIR / "notifier.py"
    if not notifier_py.is_file():
        return 500, {
            "ok": False,
            "message": f"notifier.py bulunamadı: {notifier_py}",
            "settings": settings,
        }

    title = str(body.get("title") or "AKE Bildirim Testi").strip()
    message = str(body.get("message") or "Autonomous Knowledge Engine test bildirimi.").strip()

    cmd: List[str] = [
        sys.executable,
        str(notifier_py),
        "test",
        "--config",
        str(cfg_resolved),
        "--state-dir",
        str(state_resolved),
        "--event",
        "test_notification",
        "--title",
        title,
        "--message",
        message,
    ]

    if "provider" in body and str(body.get("provider") or "").strip():
        prov_arg = str(body.get("provider") or "").strip().lower()
        if prov_arg not in VALID_NOTIFY_PROVIDERS:
            return 400, {
                "ok": False,
                "message": f"Geçersiz bildirim sağlayıcısı: '{prov_arg}'",
                "settings": settings,
            }
        cmd.extend(["--provider", prov_arg])

    webhook_raw = str(body.get("webhook_url") or body.get("webhookUrl") or "").strip()
    if webhook_raw:
        if not re.match(r"^https?://[^\s\r\n]+$", webhook_raw, re.I):
            return 400, {
                "ok": False,
                "message": "Geçersiz webhook_url biçimi (http:// veya https:// beklenir).",
                "settings": settings,
            }
        cmd.extend(["--webhook-url", webhook_raw])

    cmd.extend(["--force", "--json"])

    kwargs: Dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": 30,
        "cwd": str(ORCHESTRATOR_DIR),
        "env": _subprocess_env_utf8(),
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    try:
        proc = subprocess.run(cmd, **kwargs)
    except subprocess.TimeoutExpired:
        return 500, {
            "ok": False,
            "message": "notifier.py zaman aşımına uğradı (30s).",
            "settings": settings,
        }
    except OSError as exc:
        return 500, {
            "ok": False,
            "message": f"notifier.py çalıştırılamadı: {exc}",
            "settings": settings,
        }

    stdout = proc.stdout or ""
    stderr = proc.stderr or ""
    parsed = _parse_json_stdout(stdout)

    if proc.returncode != 0 and not isinstance(parsed, dict):
        err_msg = stderr.strip() or stdout.strip() or f"notifier.py hata ile sonlandı (kod {proc.returncode})."
        return 500, {
            "ok": False,
            "message": err_msg,
            "settings": settings,
        }

    if isinstance(parsed, dict):
        resp = dict(parsed)
        resp.setdefault("ok", proc.returncode == 0)
        resp["settings"] = settings
        return 200, resp

    return 200, {
        "ok": True,
        "raw": stdout.strip(),
        "settings": settings,
    }


# Model id = family + sep + effort ("gemini-helium-high", "claude:opus:medium").
# Families with no efforts are used as-is ("claude:haiku"). Efforts mirror `agy models`.
MODEL_FAMILIES: List[Dict[str, Any]] = [
    {"id": "gemini-helium", "label": "agy · Helium (Hızlı & Ekonomik)", "sep": "-",
     "efforts": ["low", "medium", "high", "xhigh"]},
    {"id": "gemini-4-neon", "label": "agy · Neon (Dengeli & Güçlü)", "sep": "-",
     "efforts": ["low", "medium", "high", "xhigh"]},
    {"id": "gemini-4-carbon", "label": "agy · Carbon (Derin Analiz & Ağır)", "sep": "-",
     "efforts": ["low", "medium", "high"]},
    {"id": "claude:opus", "label": "Claude Code · Opus (proje kotası)", "sep": ":",
     "efforts": ["low", "medium", "high"]},
    {"id": "claude:sonnet", "label": "Claude Code · Sonnet (proje kotası)", "sep": ":",
     "efforts": ["low", "medium", "high"]},
    {"id": "claude:haiku", "label": "Claude Code · Haiku (proje kotası)", "sep": ":",
     "efforts": []},
]

MODEL_EFFORTS: List[Dict[str, str]] = [
    {"id": "low", "label": "Low (Düşük)"},
    {"id": "medium", "label": "Medium (Orta)"},
    {"id": "high", "label": "High (Yüksek)"},
    {"id": "xhigh", "label": "XHigh (Çok Yüksek)"},
]

MODEL_ROLE_SPECS: List[Dict[str, str]] = [
    {
        "key": "homework_primary",
        "fallback_key": "homework_fallbacks",
        "label": "Ödev Çözümleri",
        "desc": "Problem seti, ödev ve iki aşamalı soru çözümleri",
        "default": "gemini-4-neon-high",
    },
    {
        "key": "project_primary",
        "fallback_key": "project_fallbacks",
        "label": "Proje & Excel İşlemleri",
        "desc": "Çok aşamalı proje analizi, Excel şablonları ve teknik raporlar",
        "default": "gemini-4-carbon-high",
    },
    {
        "key": "audit_primary",
        "fallback_key": "audit_fallbacks",
        "label": "Gece Konu/Ödev & Diyagram Denetimi",
        "desc": "DailyAudit / NightPipeline kalite, TikZ diyagram ve cerrahi düzeltme",
        "default": "gemini-4-neon-medium",
    },
    {
        "key": "report_audit_primary",
        "fallback_key": "report_audit_fallbacks",
        "label": "Gece Proje Rapor Denetimi",
        "desc": "Profil rapor denetimi (LaTeX/Word teknik proje raporları)",
        "default": "gemini-4-carbon-high",
    },
    {
        "key": "standard_primary",
        "fallback_key": "standard_fallbacks",
        "label": "Konu Anlatımı & Günlük Özet PDF",
        "desc": "Standart ders notu, konu özeti ve günlük özet PDF derleme",
        "default": "gemini-helium-medium",
    },
    {
        "key": "light_primary",
        "fallback_key": "light_fallbacks",
        "label": "Hafif İşler, Formül & Kota Testi",
        "desc": "Formül kağıtları, kısa özetler, triyaj ve kota probe testi",
        "default": "gemini-helium-low",
    },
    {
        "key": "terminology_primary",
        "fallback_key": "terminology_fallbacks",
        "label": "Terminoloji Denetimi",
        "desc": "TerminologyAudit mikro karar turu (0-token tarama sonrası paket kararları)",
        "default": "gemini-helium-low",
    },
]

_FAMILY_BY_ID = {f["id"]: f for f in MODEL_FAMILIES}
_VALID_FAMILY_IDS = set(_FAMILY_BY_ID)
_VALID_EFFORT_IDS = {e["id"] for e in MODEL_EFFORTS}
# Allows agy ids (gemini-helium-high) and Claude Code ids (claude:sonnet:medium).
_VALID_MODEL_TOKEN_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._:\-]{1,63}$")


def _build_model_id(fam: str, eff: str) -> str:
    spec = _FAMILY_BY_ID.get(fam)
    if not spec:
        return ""
    if not spec["efforts"]:
        return fam
    if eff not in spec["efforts"]:
        return ""
    return f"{fam}{spec['sep']}{eff}"


def _split_model_id(model_id: str) -> Tuple[str, str]:
    raw = str(model_id or "").strip()
    for fam, spec in _FAMILY_BY_ID.items():
        if not spec["efforts"]:
            if raw == fam:
                return fam, ""
            continue
        for eff in spec["efforts"]:
            if raw == f"{fam}{spec['sep']}{eff}":
                return fam, eff
    return "", ""


def get_model_settings(config_path: Path) -> Dict[str, Any]:
    """Read `models` section from `config.yaml` with parsed family/effort metadata."""
    cfg_resolved = Path(config_path).resolve()
    with _CONFIG_LOCK:
        cfg = _load_yaml_dict(cfg_resolved)

    models_cfg = cfg.get("models")
    if not isinstance(models_cfg, dict):
        models_cfg = {}

    roles: List[Dict[str, Any]] = []
    for spec in MODEL_ROLE_SPECS:
        k = spec["key"]
        fb_k = spec["fallback_key"]
        val = str(models_cfg.get(k) or spec["default"]).strip()
        fam, eff = _split_model_id(val)
        fb_raw = models_cfg.get(fb_k)
        fallbacks = [str(x).strip() for x in fb_raw if str(x).strip()] if isinstance(fb_raw, list) else []
        roles.append(
            {
                "key": k,
                "fallbackKey": fb_k,
                "label": spec["label"],
                "desc": spec["desc"],
                "model": val,
                # Unknown ids stay as they are: the UI shows them as "custom" and saves them unchanged.
                "family": fam,
                "effort": eff,
                "isCustom": not bool(fam),
                "fallbacks": fallbacks,
            }
        )

    return {
        "ok": True,
        "configPath": str(cfg_resolved),
        "families": MODEL_FAMILIES,
        "efforts": MODEL_EFFORTS,
        "roles": roles,
    }


def save_model_settings(config_path: Path, body: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
    """Validate and atomically save `models` settings into `config.yaml`."""
    if not isinstance(body, dict):
        return 400, {"ok": False, "message": "Geçersiz istek gövdesi."}

    roles_payload = body.get("roles")
    if not isinstance(roles_payload, dict) or not roles_payload:
        return 400, {"ok": False, "message": "Güncellenecek model rolü bulunamadı."}

    spec_by_key = {s["key"]: s for s in MODEL_ROLE_SPECS}
    updates: Dict[str, Any] = {}

    for role_key, role_val in roles_payload.items():
        if role_key not in spec_by_key:
            continue
        spec = spec_by_key[role_key]
        if isinstance(role_val, dict):
            fam = str(role_val.get("family") or "").strip()
            eff = str(role_val.get("effort") or "").strip().lower()
            explicit = str(role_val.get("model") or "").strip()
            built = _build_model_id(fam, eff) if fam in _VALID_FAMILY_IDS else ""
            if built:
                model_id = built
            elif explicit and _VALID_MODEL_TOKEN_RE.match(explicit):
                model_id = explicit
            else:
                return 400, {
                    "ok": False,
                    "message": f"Geçersiz model/effort seçimi ({spec['label']}).",
                }
            updates[role_key] = model_id
            if "fallbacks" in role_val:
                fb_in = role_val.get("fallbacks")
                if isinstance(fb_in, str):
                    fb_list = [x.strip() for x in fb_in.split(",") if x.strip()]
                elif isinstance(fb_in, list):
                    fb_list = [str(x).strip() for x in fb_in if str(x).strip()]
                else:
                    fb_list = []
                for fb_item in fb_list:
                    if not _VALID_MODEL_TOKEN_RE.match(fb_item):
                        return 400, {
                            "ok": False,
                            "message": f"Geçersiz yedek model adı: {fb_item}",
                        }
                updates[spec["fallback_key"]] = fb_list
        elif isinstance(role_val, str) and _VALID_MODEL_TOKEN_RE.match(role_val.strip()):
            updates[role_key] = role_val.strip()

    if not updates:
        return 400, {"ok": False, "message": "Geçerli bir model değişikliği gönderilmedi."}

    cfg_resolved = Path(config_path).resolve()
    cfg_resolved.parent.mkdir(parents=True, exist_ok=True)
    with _CONFIG_LOCK:
        try:
            import yaml  # type: ignore

            raw_text = _read_text_safe(cfg_resolved)
            loaded = yaml.safe_load(raw_text) if raw_text.strip() else {}
            if not isinstance(loaded, dict):
                loaded = {}
            models_blk = loaded.get("models")
            if not isinstance(models_blk, dict):
                models_blk = {}
                loaded["models"] = models_blk
            for k, v in updates.items():
                models_blk[k] = v
            dumped = yaml.safe_dump(
                loaded,
                allow_unicode=True,
                sort_keys=False,
                default_flow_style=False,
            )
            tmp_path = cfg_resolved.with_suffix(cfg_resolved.suffix + ".tmp")
            tmp_path.write_text(dumped, encoding="utf-8")
            os.replace(str(tmp_path), str(cfg_resolved))
        except Exception as exc:
            return 500, {"ok": False, "message": f"config.yaml yazılamadı: {exc}"}

    fresh = get_model_settings(cfg_resolved)
    fresh["message"] = "Model ayarları config.yaml dosyasına kaydedildi. Bir sonraki turda anında geçerli olacaktır."
    return 200, fresh

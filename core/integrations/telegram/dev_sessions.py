#!/usr/bin/env python3
"""Persistent two-way Telegram <-> `agy` development & maintenance session manager.

Stores active and recent dev sessions in `state_dir/telegram-dev-sessions.json`:
- Maps Telegram bot `message_id`s to `session_id` / `conversation_id` so replying
  to any bot question/report routes directly to that exact `agy` conversation.
- Tracks an active/pinned session per chat so when a dev session is `WAITING_USER`
  (or pinned), plain messages route straight into that `agy` conversation without
  needing a Telegram Reply.
- Supports `[SORU]` protocol: if `agy` needs clarification or approval, it prefixes
  its response with `[SORU]` and numbered options; the bot marks the session
  `WAITING_USER` and attaches quick-reply buttons alongside free-text reply support.
"""

from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import uuid
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, Union

_DEV_SESSIONS_LOCK = threading.Lock()
_DEV_SESSIONS_FILENAME = "telegram-dev-sessions.json"
_MAX_STORED_SESSIONS = 40

_QUESTION_TAG_RE = re.compile(r"(?im)^\s*\[(?:SORU|ONAY|ASK_USER)\]\s*")
_NUMBERED_OPT_RE = re.compile(r"(?m)^\s*([1-5])\s*[\)\.\-:]\s+(.+?)\s*$")


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _sessions_path(state_dir: Union[str, Path]) -> Path:
    return Path(str(state_dir)).resolve() / _DEV_SESSIONS_FILENAME


def _load_store(state_dir: Union[str, Path]) -> Dict[str, Any]:
    path = _sessions_path(state_dir)
    if not path.is_file():
        return {
            "active_by_chat": {},
            "active_agent_by_chat": {},
            "msg_map": {},
            "agent_msg_map": {},
            "sessions": {},
        }
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data.setdefault("active_by_chat", {})
            data.setdefault("active_agent_by_chat", {})
            data.setdefault("msg_map", {})
            data.setdefault("agent_msg_map", {})
            data.setdefault("sessions", {})
            return data
    except Exception:
        pass
    return {
        "active_by_chat": {},
        "active_agent_by_chat": {},
        "msg_map": {},
        "agent_msg_map": {},
        "sessions": {},
    }


def _save_store(state_dir: Union[str, Path], data: Dict[str, Any]) -> None:
    path = _sessions_path(state_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Trim oldest DONE sessions if exceeding cap
    sessions = data.get("sessions") or {}
    if len(sessions) > _MAX_STORED_SESSIONS:
        ordered = sorted(
            sessions.items(),
            key=lambda kv: str((kv[1] or {}).get("updated_at") or ""),
            reverse=True,
        )
        kept = dict(ordered[:_MAX_STORED_SESSIONS])
        data["sessions"] = kept
        valid_ids = set(kept.keys())
        data["msg_map"] = {
            k: v for k, v in (data.get("msg_map") or {}).items() if v in valid_ids
        }
        data["active_by_chat"] = {
            k: v for k, v in (data.get("active_by_chat") or {}).items() if v in valid_ids
        }
    agent_map = data.get("agent_msg_map")
    if isinstance(agent_map, dict) and len(agent_map) > 120:
        keys = list(agent_map.keys())[-120:]
        data["agent_msg_map"] = {k: agent_map[k] for k in keys}
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def create_session(
    state_dir: Union[str, Path],
    *,
    chat_id: Any,
    title: str,
    model: str,
    kind: str = "gelistir",
    pin: bool = True,
) -> Dict[str, Any]:
    sid = f"dev_{uuid.uuid4().hex[:6]}"
    now = _now_iso()
    rec: Dict[str, Any] = {
        "session_id": sid,
        "conversation_id": "",
        "chat_id": str(chat_id or "default"),
        "kind": kind,
        "title": title.strip()[:120] or "Bakım / Geliştirme",
        "model": model,
        "status": "OPEN",
        "turns": 0,
        "created_at": now,
        "updated_at": now,
        "last_user_text": "",
        "last_agent_summary": "",
        "telegram_msg_ids": [],
    }
    with _DEV_SESSIONS_LOCK:
        store = _load_store(state_dir)
        store["sessions"][sid] = rec
        if pin:
            ck = str(chat_id or "default")
            store["active_by_chat"][ck] = sid
            store["active_agent_by_chat"].pop(ck, None)
        _save_store(state_dir, store)
    return dict(rec)


def get_session(state_dir: Union[str, Path], session_id: str) -> Optional[Dict[str, Any]]:
    with _DEV_SESSIONS_LOCK:
        store = _load_store(state_dir)
        rec = store["sessions"].get(session_id)
        return dict(rec) if isinstance(rec, dict) else None


def get_active_session(state_dir: Union[str, Path], chat_id: Any) -> Optional[Dict[str, Any]]:
    ck = str(chat_id or "default")
    with _DEV_SESSIONS_LOCK:
        store = _load_store(state_dir)
        sid = store["active_by_chat"].get(ck)
        if not sid:
            return None
        rec = store["sessions"].get(sid)
        if not isinstance(rec, dict) or rec.get("status") == "DONE":
            return None
        return dict(rec)


def find_session_by_message_id(
    state_dir: Union[str, Path], message_id: Optional[int]
) -> Optional[Dict[str, Any]]:
    if not message_id:
        return None
    mk = str(int(message_id))
    with _DEV_SESSIONS_LOCK:
        store = _load_store(state_dir)
        sid = store["msg_map"].get(mk)
        if not sid:
            return None
        rec = store["sessions"].get(sid)
        return dict(rec) if isinstance(rec, dict) else None


def register_bot_message_id(
    state_dir: Union[str, Path], session_id: str, message_id: Optional[int]
) -> None:
    if not session_id or not message_id:
        return
    mk = str(int(message_id))
    with _DEV_SESSIONS_LOCK:
        store = _load_store(state_dir)
        rec = store["sessions"].get(session_id)
        if isinstance(rec, dict):
            mids = list(rec.get("telegram_msg_ids") or [])
            if int(message_id) not in mids:
                mids.append(int(message_id))
            rec["telegram_msg_ids"] = mids[-30:]
            rec["updated_at"] = _now_iso()
            store["msg_map"][mk] = session_id
            _save_store(state_dir, store)


def set_active_session(
    state_dir: Union[str, Path], chat_id: Any, session_id: Optional[str]
) -> Optional[Dict[str, Any]]:
    ck = str(chat_id or "default")
    with _DEV_SESSIONS_LOCK:
        store = _load_store(state_dir)
        if not session_id:
            store["active_by_chat"].pop(ck, None)
            _save_store(state_dir, store)
            return None
        rec = store["sessions"].get(session_id)
        if not isinstance(rec, dict):
            return None
        was_done = rec.get("status") == "DONE"
        if was_done:
            rec["status"] = "OPEN"
        rec["updated_at"] = _now_iso()
        store["active_by_chat"][ck] = session_id
        store["active_agent_by_chat"].pop(ck, None)
        _save_store(state_dir, store)
        out = dict(rec)
        out["_reopened"] = was_done
        return out


def set_active_agent_session(
    state_dir: Union[str, Path],
    chat_id: Any,
    *,
    conversation_id: str,
    target: str = "",
    model: str = "",
    timestamp: str = "",
    source: str = "",
) -> Dict[str, Any]:
    """Pin an existing `oturumlar.json` agent conversation as active for follow-up messages."""
    ck = str(chat_id or "default")
    cid = str(conversation_id or "").strip()
    now = _now_iso()
    rec: Dict[str, Any] = {
        "conversation_id": cid,
        "target": str(target or "").strip()[:160],
        "model": str(model or "").strip(),
        "timestamp": str(timestamp or "").strip(),
        "source": str(source or "").strip(),
        "turns": 0,
        "activated_at": now,
        "updated_at": now,
    }
    with _DEV_SESSIONS_LOCK:
        store = _load_store(state_dir)
        existing = store["active_agent_by_chat"].get(ck)
        if isinstance(existing, dict) and str(existing.get("conversation_id") or "") == cid:
            rec["turns"] = int(existing.get("turns") or 0)
        store["active_by_chat"].pop(ck, None)
        store["active_agent_by_chat"][ck] = rec
        _save_store(state_dir, store)
    return dict(rec)


def get_active_agent_session(
    state_dir: Union[str, Path], chat_id: Any
) -> Optional[Dict[str, Any]]:
    ck = str(chat_id or "default")
    with _DEV_SESSIONS_LOCK:
        store = _load_store(state_dir)
        rec = store["active_agent_by_chat"].get(ck)
        if not isinstance(rec, dict) or not str(rec.get("conversation_id") or "").strip():
            return None
        return dict(rec)


def clear_active_agent_session(
    state_dir: Union[str, Path], chat_id: Any
) -> Optional[Dict[str, Any]]:
    ck = str(chat_id or "default")
    with _DEV_SESSIONS_LOCK:
        store = _load_store(state_dir)
        old = store["active_agent_by_chat"].pop(ck, None)
        if old is not None:
            _save_store(state_dir, store)
        return dict(old) if isinstance(old, dict) else None


def touch_active_agent_session(
    state_dir: Union[str, Path],
    chat_id: Any,
    *,
    conversation_id: Optional[str] = None,
    model: Optional[str] = None,
    increment_turn: bool = False,
) -> Optional[Dict[str, Any]]:
    ck = str(chat_id or "default")
    with _DEV_SESSIONS_LOCK:
        store = _load_store(state_dir)
        rec = store["active_agent_by_chat"].get(ck)
        if not isinstance(rec, dict):
            return None
        if conversation_id and str(rec.get("conversation_id") or "").strip() != str(conversation_id).strip():
            return None
        if model:
            rec["model"] = str(model).strip()
        if increment_turn:
            rec["turns"] = int(rec.get("turns") or 0) + 1
        rec["updated_at"] = _now_iso()
        _save_store(state_dir, store)
        return dict(rec)


def register_agent_bot_message_id(
    state_dir: Union[str, Path], conversation_id: str, message_id: Optional[int]
) -> None:
    cid = str(conversation_id or "").strip()
    if not cid or not message_id:
        return
    mk = str(int(message_id))
    with _DEV_SESSIONS_LOCK:
        store = _load_store(state_dir)
        store["agent_msg_map"][mk] = cid
        _save_store(state_dir, store)


def find_agent_conv_by_message_id(
    state_dir: Union[str, Path], message_id: Optional[int]
) -> Optional[str]:
    if not message_id:
        return None
    mk = str(int(message_id))
    with _DEV_SESSIONS_LOCK:
        store = _load_store(state_dir)
        cid = str(store["agent_msg_map"].get(mk) or "").strip()
        return cid or None


def _load_dispatch_report_summaries(state_dir: Path) -> Dict[str, str]:
    """Extract concise result summaries from recent `agent-dispatch-*.md` files keyed by ConversationId."""
    out: Dict[str, str] = {}
    try:
        files = sorted(
            state_dir.glob("agent-dispatch-*.md"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )[:30]
    except Exception:
        return out
    cid_re = re.compile(r"agy\s+--conversation\s+([0-9a-fA-F-]{8,})")
    for fp in files:
        try:
            txt = fp.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue
        m_cid = cid_re.search(txt)
        if not m_cid:
            continue
        cid = m_cid.group(1).strip()
        if cid in out:
            continue
        m_res = re.search(r"##\s+Sonuç\s*\n+([\s\S]+?)(?:\n##\s+|$)", txt)
        if not m_res:
            continue
        body = m_res.group(1).strip()
        # Take first meaningful non-empty line(s)
        summary_lines: List[str] = []
        for ln in body.splitlines():
            clean_ln = re.sub(r"[*_`#]+", "", ln).strip()
            clean_ln = re.sub(r"^[-•]\s*", "", clean_ln).strip()
            if not clean_ln:
                if summary_lines:
                    break
                continue
            summary_lines.append(clean_ln)
            if len(" ".join(summary_lines)) >= 140:
                break
        if summary_lines:
            out[cid] = " ".join(summary_lines)[:220]
    return out


def list_agent_sessions(
    state_dir: Union[str, Path], limit: int = 10
) -> List[Dict[str, Any]]:
    """Return latest unique agent sessions from `state_dir/oturumlar.json` that have a valid ConversationId."""
    state_p = Path(str(state_dir)).resolve()
    path = state_p / "oturumlar.json"
    if not path.is_file():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return []
    if not isinstance(raw, list):
        return []
    report_summaries: Optional[Dict[str, str]] = None
    seen: set = set()
    out: List[Dict[str, Any]] = []
    for entry in reversed(raw):
        if not isinstance(entry, dict):
            continue
        cid = str(entry.get("ConversationId") or "").strip()
        if not cid or cid in seen:
            continue
        seen.add(cid)
        summary = str(entry.get("Summary") or "").strip()
        if not summary:
            if report_summaries is None:
                report_summaries = _load_dispatch_report_summaries(state_p)
            summary = report_summaries.get(cid, "")
        files = entry.get("Files") if isinstance(entry.get("Files"), list) else []
        out.append(
            {
                "conversation_id": cid,
                "target": str(entry.get("Target") or "").strip(),
                "model": str(entry.get("Model") or "").strip(),
                "timestamp": str(entry.get("Timestamp") or "").strip(),
                "exit_code": entry.get("ExitCode"),
                "duration_sec": entry.get("DurationSec"),
                "source": str(entry.get("Source") or "").strip(),
                "summary": summary,
                "files": [str(f).strip() for f in files if str(f).strip()][:4],
            }
        )
        if len(out) >= max(1, int(limit)):
            break
    return out


def close_session(
    state_dir: Union[str, Path], chat_id: Any, session_id: Optional[str] = None
) -> Optional[Dict[str, Any]]:
    ck = str(chat_id or "default")
    with _DEV_SESSIONS_LOCK:
        store = _load_store(state_dir)
        sid = session_id or store["active_by_chat"].get(ck)
        if not sid:
            return None
        rec = store["sessions"].get(sid)
        if isinstance(rec, dict):
            rec["status"] = "DONE"
            rec["updated_at"] = _now_iso()
        if store["active_by_chat"].get(ck) == sid:
            store["active_by_chat"].pop(ck, None)
        _save_store(state_dir, store)
        return dict(rec) if isinstance(rec, dict) else None


def list_sessions(
    state_dir: Union[str, Path], chat_id: Any, limit: int = 8
) -> Tuple[List[Dict[str, Any]], str]:
    ck = str(chat_id or "default")
    with _DEV_SESSIONS_LOCK:
        store = _load_store(state_dir)
        active_sid = str(store["active_by_chat"].get(ck) or "")
        items = [
            dict(v)
            for v in (store.get("sessions") or {}).values()
            if isinstance(v, dict)
        ]
    # Sort open/waiting first, then by updated_at descending
    status_rank = {"WAITING_USER": 0, "RUNNING": 1, "OPEN": 2, "DONE": 3}
    items.sort(
        key=lambda r: (
            status_rank.get(str(r.get("status") or "OPEN"), 2),
            "" if not r.get("updated_at") else r["updated_at"],
        ),
        reverse=False,
    )
    # Within same rank, newest first
    items.sort(key=lambda r: str(r.get("updated_at") or ""), reverse=True)
    items.sort(key=lambda r: status_rank.get(str(r.get("status") or "OPEN"), 2))
    return items[:limit], active_sid


def update_session_state(
    state_dir: Union[str, Path],
    session_id: str,
    *,
    status: Optional[str] = None,
    conversation_id: Optional[str] = None,
    model: Optional[str] = None,
    last_user_text: Optional[str] = None,
    last_agent_summary: Optional[str] = None,
    increment_turn: bool = False,
) -> Optional[Dict[str, Any]]:
    with _DEV_SESSIONS_LOCK:
        store = _load_store(state_dir)
        rec = store["sessions"].get(session_id)
        if not isinstance(rec, dict):
            return None
        if status is not None:
            rec["status"] = status
        if conversation_id:
            rec["conversation_id"] = conversation_id
        if model:
            rec["model"] = model
        if last_user_text is not None:
            rec["last_user_text"] = last_user_text[:400]
        if last_agent_summary is not None:
            rec["last_agent_summary"] = last_agent_summary[:400]
        if increment_turn:
            rec["turns"] = int(rec.get("turns") or 0) + 1
        rec["updated_at"] = _now_iso()
        _save_store(state_dir, store)
        return dict(rec)


def _create_git_safety_snapshot(repo_dir: Path, label: str) -> str:
    """Best-effort lightweight git status/stash note before dev modifications."""
    if not (repo_dir / ".git").exists():
        return ""
    try:
        kwargs: Dict[str, Any] = {
            "cwd": str(repo_dir),
            "capture_output": True,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "timeout": 10,
        }
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        st = subprocess.run(["git", "status", "--porcelain"], **kwargs)
        dirty = bool((st.stdout or "").strip())
        if dirty:
            return f"Git ({repo_dir.name}): çalışma ağacında mevcut değişiklikler var."
        head = subprocess.run(["git", "rev-parse", "--short", "HEAD"], **kwargs)
        sha = (head.stdout or "").strip()
        return f"Git ({repo_dir.name}) HEAD: {sha}" if sha else ""
    except Exception:
        return ""


def _parse_question_and_options(response_text: str) -> Tuple[bool, List[Tuple[str, str]]]:
    """Detect `[SORU]` / `[ONAY]` tag and extract numbered quick-reply options (1..5)."""
    txt = str(response_text or "").strip()
    is_q = bool(_QUESTION_TAG_RE.search(txt))
    options: List[Tuple[str, str]] = []
    if is_q:
        for m in _NUMBERED_OPT_RE.finditer(txt):
            num = m.group(1)
            label = re.sub(r"[*_`]", "", m.group(2)).strip()
            if num not in [o[0] for o in options]:
                options.append((num, label[:36]))
            if len(options) >= 4:
                break
    return is_q, options


def build_dev_prompt(
    user_message: str,
    *,
    session: Dict[str, Any],
    workspace_root: Union[str, Path],
    engine_root: Union[str, Path],
    is_first_turn: bool,
) -> str:
    if not is_first_turn:
        return (
            "TELEGRAM DEV SESSION FOLLOW-UP (User replied via Telegram):\n"
            f"User reply: {user_message.strip()}\n\n"
            "Rules reminder:\n"
            "- If you still need clarification or approval before editing, start your reply with `[SORU]` and numbered options (`1) ...`, `2) ...`).\n"
            f"- Otherwise execute the requested fix/feature, run `python -m py_compile` / unit tests to verify, and update `{workspace_root}\\.agent\\skills\\telegram-bot-bakim\\SKILL.md` (or `akademik-izleyici-bakim\\SKILL.md`) if relevant.\n"
            "- CRITICAL SELF-RESTART RULE: Do NOT kill `bot.py` (its scheduled task) synchronously inside your turn (or your Telegram reply will be cut off!). If `bot.py`, `action_router.py` or anything under `tgbot/` changed, end your response with `[RESTART_BOT]` on its own line; if `audit_api.py` or `notifier.py` changed, end with `[RESTART_DASHBOARD]`. The bot host will send your reply FIRST and then safely restart itself.\n"
            "- TELEGRAM FORMATTING: Plain Turkish text, no `file:///` links, no raw LaTeX.\n"
        )

    git_note = _create_git_safety_snapshot(Path(str(engine_root)), session["session_id"])
    return (
        "You are an Antigravity Maintenance & Development Engineer connected TWO-WAY to the user's Telegram chat.\n"
        f"Session ID: {session['session_id']} | Mode: /{session.get('kind', 'gelistir')}\n"
        f"Academic Workspace: {workspace_root}\n"
        f"Engine Repo: {engine_root}\n"
        f"{git_note}\n\n"
        "MANDATORY SKILLS TO CONSULT FIRST:\n"
        f"- For Telegram bot issues/features, read `{workspace_root}\\.agent\\skills\\telegram-bot-bakim\\SKILL.md`.\n"
        f"- For Academic Watcher / scheduler issues, read `{workspace_root}\\.agent\\skills\\akademik-izleyici-bakim\\SKILL.md`.\n\n"
        "TWO-WAY INTERACTION PROTOCOL:\n"
        "1. If the user's request is ambiguous, risky, or has design choices, DO NOT edit files yet. Start your response with `[SORU]` on the first line, ask concise questions with numbered options (`1) ...`, `2) ...`), and stop — the user will reply right from Telegram and resume this exact conversation.\n"
        "2. If the request is clear, diagnose (check `telegram-messages.jsonl`, `telegram-bot.log`, code), apply clean edits, verify with `python -m py_compile` / unit tests, and update the relevant `SKILL.md` incident/feature log.\n"
        "3. CRITICAL SELF-RESTART RULE: NEVER kill the running `bot.py` process directly inside your turn, otherwise your final reply won't reach Telegram! Instead, if you edited `bot.py`, `action_router.py`, `tg_formatter.py` or anything under `tgbot/`, put `[RESTART_BOT]` on the very last line of your response. If you edited `audit_api.py` or `notifier.py` or `server.py`, put `[RESTART_DASHBOARD]` on the very last line. The host will deliver your reply first and then trigger a safe delayed restart.\n"
        "4. TELEGRAM FORMATTING: Reply concisely in Turkish plain text (no `file:///` links, no raw LaTeX).\n\n"
        f"User request:\n{user_message.strip()}\n"
    )


def _task_prefix() -> str:
    """`scheduler.task_prefix` of the running configuration (`AKE_CONFIG`)."""
    try:
        text = Path(os.environ["AKE_CONFIG"]).read_text(encoding="utf-8-sig")
    except (KeyError, OSError):
        return "AKE_"
    found = re.search(r"(?m)^\s*task_prefix\s*:\s*[\"']?([A-Za-z0-9_-]+)", text)
    return found.group(1) if found else "AKE_"


def schedule_delayed_restart(
    *,
    restart_bot: bool = False,
    restart_dashboard: bool = False,
    delay_sec: int = 3,
) -> None:
    """Trigger detached PowerShell restart AFTER Telegram reply has been sent."""
    if not restart_bot and not restart_dashboard:
        return
    cmds: List[str] = [f"Start-Sleep -Seconds {max(2, int(delay_sec))}"]
    _ws = os.environ.get("AKE_WORKSPACE_ROOT", "").rstrip("\\/")
    _pythonw = str(Path(sys.executable).with_name("pythonw.exe"))
    if restart_dashboard:
        cmds.append(
            "Get-CimInstance Win32_Process | "
            "Where-Object { $_.Name -eq 'pythonw.exe' -and $_.CommandLine -match 'izleyici-paneli-sunucu' } | "
            "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }; "
            "Start-Sleep -Milliseconds 800; "
            f"$c = '\"{_pythonw}\" \"{_ws}\\Akademik_Izleyici_Paneli\\izleyici-paneli-sunucu.py\"'; "
            "Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{ CommandLine = $c } | Out-Null"
        )
    if restart_bot:
        cmds.append(
            f"$lp = '{_ws}\\.agent\\scripts\\.telegram-bot.lock'; "
            "if (Test-Path $lp) { $r = (Get-Content $lp -Raw).Trim(); "
            "if ($r -match 'PID=(\\d+)') { Stop-Process -Id ([int]$Matches[1]) -Force -ErrorAction SilentlyContinue; Start-Sleep -Milliseconds 800 }; "
            "Remove-Item $lp -Force -ErrorAction SilentlyContinue }; "
            f"Start-ScheduledTask -TaskName '{_task_prefix()}Telegram_Bot'"
        )
    ps_script = "; ".join(cmds)
    full_cmd = f'powershell.exe -NoProfile -WindowStyle Hidden -Command "{ps_script}"'
    try:
        subprocess.Popen(
            ["powershell.exe", "-NoProfile", "-WindowStyle", "Hidden", "-Command",
             f"Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{{ CommandLine = '{full_cmd.replace(chr(39), chr(39)*2)}' }} | Out-Null"],
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
        )
    except Exception:
        pass


def run_dev_turn(
    *,
    state_dir: Union[str, Path],
    workspace_root: Union[str, Path],
    engine_root: Union[str, Path],
    session_id: str,
    user_message: str,
    model_chain: Sequence[str],
    agy_exe_cfg: str = "auto",
    run_chain_fn: Callable[..., Dict[str, Any]],
    runner: Optional[Callable[[List[str]], Tuple[int, str, str]]] = None,
    timeout: int = 900,
) -> Dict[str, Any]:
    """Execute one turn inside a persistent dev/maintenance `agy` conversation."""
    rec = get_session(state_dir, session_id)
    if rec is None:
        return {
            "ok": False,
            "text": f"⚠️ Geliştirme oturumu bulunamadı (`{session_id}`). Yeni başlatmak için `/gelistir <talep>` yazın.",
            "message": "Oturum bulunamadı.",
        }

    existing_cid = str(rec.get("conversation_id") or "").strip() or None
    # A conversation id belongs to one engine (agy or Claude Code); after a /model switch it
    # cannot be resumed by the other CLI, so start fresh there (TG-027).
    def _engine(m: Any) -> str:
        return "claude" if str(m or "").strip().lower().startswith("claude:") else "agy"
    if existing_cid and model_chain and _engine(model_chain[0]) != _engine(rec.get("model")):
        existing_cid = None
    is_first = not bool(existing_cid)
    prompt = build_dev_prompt(
        user_message,
        session=rec,
        workspace_root=workspace_root,
        engine_root=engine_root,
        is_first_turn=is_first,
    )

    update_session_state(
        state_dir,
        session_id,
        status="RUNNING",
        last_user_text=user_message.strip(),
    )

    # Run inside workspace_root with full tools and add engine_root via prompt/cwd
    run_res = run_chain_fn(
        prompt=prompt,
        models=model_chain,
        conversation_id=existing_cid,
        agy_exe_cfg=agy_exe_cfg,
        runner=runner,
        timeout=timeout,
        cwd=workspace_root,
        allow_tools=True,
    )
    if run_res.get("cancelled"):
        # Stopped by the user: no fresh-conversation retry (TG-028).
        update_session_state(state_dir, session_id, status="OPEN")
        return {
            "ok": False,
            "cancelled": True,
            "dev_session_id": session_id,
            "conversation_id": existing_cid,
            "model": str(run_res.get("model") or ""),
            "text": f"⏹️ Geliştirme oturumu (`{session_id}`) işi durduruldu; yeniden başlatılmadı.",
            "message": "Durduruldu.",
        }
    if (not run_res.get("ok")) and existing_cid:
        # Fallback to fresh conversation if resume failed
        run_res = run_chain_fn(
            prompt=build_dev_prompt(
                user_message,
                session=rec,
                workspace_root=workspace_root,
                engine_root=engine_root,
                is_first_turn=True,
            ),
            models=model_chain,
            conversation_id=None,
            agy_exe_cfg=agy_exe_cfg,
            runner=runner,
            timeout=timeout,
            cwd=workspace_root,
            allow_tools=True,
        )

    raw_resp = str(run_res.get("response") or "").strip()
    new_cid = str(run_res.get("conversation_id") or existing_cid or "").strip()
    used_model = str(run_res.get("model") or (model_chain[0] if model_chain else "gemini-4-neon-medium"))

    restart_bot = "[RESTART_BOT]" in raw_resp
    restart_dashboard = "[RESTART_DASHBOARD]" in raw_resp
    clean_resp = raw_resp.replace("[RESTART_BOT]", "").replace("[RESTART_DASHBOARD]", "").strip()

    if not run_res.get("ok") or not clean_resp:
        update_session_state(
            state_dir,
            session_id,
            status="OPEN",
            conversation_id=new_cid,
            model=used_model,
        )
        return {
            "ok": False,
            "dev_session_id": session_id,
            "conversation_id": new_cid or None,
            "model": used_model,
            "text": f"⚠️ Geliştirme oturumu (`{session_id}`) yanıt üretemedi veya zaman aşımına uğradı. Tekrar deneyebilir ya da `/bitir` ile kapatabilirsiniz.",
            "message": "Geliştirme oturumu hatası.",
        }

    is_question, quick_opts = _parse_question_and_options(clean_resp)
    new_status = "WAITING_USER" if is_question else "OPEN"
    update_session_state(
        state_dir,
        session_id,
        status=new_status,
        conversation_id=new_cid,
        model=used_model,
        last_agent_summary=clean_resp[:360],
        increment_turn=True,
    )

    buttons: List[List[Dict[str, str]]] = []
    if is_question and quick_opts:
        row: List[Dict[str, str]] = []
        for num, lbl in quick_opts:
            row.append({"text": f"{num}) {lbl[:24]}", "callback_data": f"dv:rp:{session_id}:{num}"})
            if len(row) == 2:
                buttons.append(row)
                row = []
        if row:
            buttons.append(row)
    buttons.append(
        [
            {"text": "✅ Oturumu Kapat (/bitir)", "callback_data": f"dv:cl:{session_id}"},
            {"text": "📋 Oturumlar", "callback_data": "dv:ls:all"},
        ]
    )

    header_icon = "❓" if is_question else "🛠️"
    status_hint = (
        "Cevap bekleniyor — doğrudan yazın, butona basın veya bu mesajı yanıtlayın."
        if is_question
        else "Oturum açık — devam için yazın, kapatmak için /bitir."
    )
    restart_note = ""
    if restart_bot or restart_dashboard:
        targets = []
        if restart_bot:
            targets.append("Telegram botu")
        if restart_dashboard:
            targets.append("Panel sunucusu")
        restart_note = f"\n\n🔄 {' ve '.join(targets)} birkaç saniye içinde otomatik yeniden başlatılacak."

    full_text = (
        f"{header_icon} [{session_id}] ({used_model})\n\n"
        f"{clean_resp}"
        f"{restart_note}\n\n"
        f"💬 {status_hint}"
    )

    return {
        "ok": True,
        "mode": "dev_session",
        "intent": "dev_session",
        "dev_session_id": session_id,
        "conversation_id": new_cid or None,
        "dev_status": new_status,
        "model": used_model,
        "skipped_models": run_res.get("skipped_models") or [],
        "restart_bot": restart_bot,
        "restart_dashboard": restart_dashboard,
        "buttons": buttons,
        "text": full_text,
        "message": f"Dev oturumu [{session_id}] yanıtlandı.",
    }

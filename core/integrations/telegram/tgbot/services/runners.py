"""Model CLI runners (agy for gemini-*, claude.exe for claude:*), fallback chain, cancel and Claude backup gate."""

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
    DEFAULT_LIGHT_PRIMARY,
    model_rule_violation,
    normalize_model_id,
    _model_label,
    _parse_model_spec,
    claude_cli_model,
)
from tgbot.services.cli import (  # noqa: F401
    _parse_agy_json_output,
    _resolve_agy_executable,
    _resolve_claude_executable,
)
from tgbot.services.claude_gate import (  # noqa: F401
    _claude_backup_book,
    _claude_backup_gate,
    _backup_settings,
)
from tgbot.services import quota_wait

logger = logging.getLogger("ake.telegram.router")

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
    models = [normalize_model_id(m) for m in models if str(m or "").strip()]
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
    state_dir = _backup_settings()[1] if runner is None else None
    exes = {"agy_exe": agy_exe_cfg, "claude_exe": claude_exe_cfg}
    for model_name in models:
        provider, cli_model, effort = _parse_model_spec(model_name)
        violation = model_rule_violation(model_name)
        if violation:
            logger.warning("Model %s refused: %s", model_name, violation)
            last_err = violation
            skipped.append({"model": model_name, "reason": violation})
            continue
        exe_path = claude_exe_path if provider == "claude" else agy_exe_path
        if exe_path is None:
            skipped.append({"model": model_name, "reason": "CLI bulunamadı"})
            continue
        quota_pool = "claude" if provider == "claude" else "gemini"
        wait_until = quota_wait.waiting_until(quota_pool, state_dir, **exes)
        if wait_until is not None:
            last_is_rate_limit = True
            last_err = f"Kota dolu, yenilenme: {quota_wait.format_until(wait_until)}"
            skipped.append({"model": model_name, "reason": last_err})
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
                claude_cli_model(cli_model),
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
        is_quota_err = quota_wait.is_quota_error(combined_err) or bool(
            re.search(r"(?i)(overloaded|model\s+not\s+found|unavailable)", combined_err)
        )
        if is_quota_err:
            last_is_rate_limit = True
            if state_dir is not None:
                quota_wait.record_wait(quota_pool, combined_err, state_dir, **exes)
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

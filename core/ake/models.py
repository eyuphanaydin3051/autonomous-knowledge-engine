"""Run a prompt through a model chain, with quota pauses and fallback.

Model spec:  claude:<model>[:<effort>]  |  agy:<model>  |  <custom provider>:<model>
Custom providers are command templates in config.yaml -> models.providers.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Tuple

from .config import REPO_ROOT, Config
from .store import Store

QUOTA_RE = re.compile(r"rate[\s_-]*limit|usage[\s_-]*limit|\b429\b|overloaded|quota|limit\s+reached|hit\s+your\s+limit"
                      r"|resource[\s_-]*exhausted", re.IGNORECASE)
MAX_ARG = 24000  # Windows refuses command lines over 32767 characters
USAGE_TTL = 600
TIMEOUT_CODE = 124


class Cancelled(Exception):
    """The user cancelled the job while a process was running."""


def never() -> bool:
    return False


@dataclass
class Result:
    ok: bool
    text: str = ""
    error: str = ""
    model: str = ""
    session: str = ""
    quota: bool = False  # nothing but quota stood in the way: try again later


def _kill_tree(proc: "subprocess.Popen[bytes]") -> None:
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)
    else:
        import signal
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    proc.wait(timeout=30)


def run_process(cmd: List[str], cwd: Path, log: Path, stdin: str = "", timeout: float = 1800,
                cancelled: Callable[[], bool] = never) -> Tuple[int, str, str]:
    """Run without a shell or window. Output goes to files, so a chatty child cannot block on a full pipe."""
    log.parent.mkdir(parents=True, exist_ok=True)
    in_path, out_path, err_path = (log.parent / f"{log.name}.{s}.txt" for s in ("in", "out", "err"))
    in_path.write_text(stdin, encoding="utf-8")
    kwargs: Dict[str, Any] = (
        {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {"start_new_session": True})
    with in_path.open("rb") as fin, out_path.open("wb") as fout, err_path.open("wb") as ferr:
        proc = subprocess.Popen(cmd, cwd=str(cwd), stdin=fin, stdout=fout, stderr=ferr, **kwargs)
        deadline = time.monotonic() + timeout
        try:
            while True:
                try:
                    code = proc.wait(timeout=0.5)
                    break
                except subprocess.TimeoutExpired:
                    if cancelled():
                        raise Cancelled() from None
                    if time.monotonic() > deadline:
                        code = TIMEOUT_CODE
                        break
        finally:
            if proc.poll() is None:
                _kill_tree(proc)
    out = out_path.read_text(encoding="utf-8", errors="replace")
    err = err_path.read_text(encoding="utf-8", errors="replace")
    if code == TIMEOUT_CODE:
        err = f"zaman aşımı ({timeout / 60:.0f} dk)\n{err}"
    return code, out, err


def _claude_id(name: str) -> str:
    """Family name -> pinned model id; anything else is passed on unchanged."""
    models = json.loads((REPO_ROOT / "core" / "claude-models.json").read_text(encoding="utf-8"))
    return str(models[name]["id"]) if name in models else name


def parse_output(out: str) -> Tuple[str, str, bool]:
    """(text, session id, is_error) from a CLI's JSON; plain text is passed through."""
    for chunk in [out, *reversed(out.splitlines())]:
        try:
            data = json.loads(chunk)
        except ValueError:
            continue
        if isinstance(data, dict):
            return (str(data.get("result") or data.get("response") or ""),
                    str(data.get("session_id") or data.get("conversation_id") or ""),
                    bool(data.get("is_error")))
    return out, "", False


def parse_usage(text: str) -> Dict[str, int]:
    """Remaining percentages from the text of Claude Code's `/usage`."""
    usage: Dict[str, int] = {}
    for key, label in (("session", r"Current\s+session"), ("weekly", r"Current\s+week(?:\s*\([^)]*\))?")):
        found = re.search(label + r"\s*:\s*(\d+)\s*%\s*used", text, re.IGNORECASE)
        if found:
            usage[key] = 100 - int(found.group(1))
    return usage


class ModelRunner:
    def __init__(self, cfg: Config, store: Store) -> None:
        self.cfg = cfg
        self.store = store

    # -- quota --------------------------------------------------------------
    def paused_until(self, provider: str) -> float:
        return float(self.store.get(f"pause:{provider}", "0"))

    def _pause(self, provider: str) -> None:
        minutes = float(self.cfg.data["quota"]["pause_minutes"])
        self.store.set(f"pause:{provider}", time.time() + minutes * 60)
        self.store.log(f"{provider}: kota/limit hatası, {minutes:.0f} dk bekletiliyor", level="warn")

    def claude_usage(self) -> Dict[str, int]:
        """`claude -p /usage` costs no tokens; cached for ten minutes."""
        cached = json.loads(self.store.get("claude_usage", "{}"))
        if time.time() - cached.get("ts", 0) < USAGE_TTL:
            return cached
        usage: Dict[str, int] = {}
        exe = shutil.which("claude")
        if exe:
            try:
                flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
                proc = subprocess.run([exe, "-p", "/usage", "--no-session-persistence", "--output-format", "text"],
                                      stdin=subprocess.DEVNULL, capture_output=True, timeout=30, creationflags=flags)
                usage = parse_usage(proc.stdout.decode("utf-8", "replace"))
            except (OSError, subprocess.TimeoutExpired):
                pass
        usage["ts"] = int(time.time())
        self.store.set("claude_usage", json.dumps(usage))
        return usage

    def _blocked(self, provider: str) -> str:
        if self.paused_until(provider) > time.time():
            return "kota beklemesinde"
        if provider != "claude":
            return ""
        quota = self.cfg.data["quota"]
        for key in ("session", "weekly"):
            floor = float(quota[f"claude_min_{key}_remaining_pct"])
            if not floor:
                continue
            left = self.claude_usage().get(key)
            if left is None:
                return "kota okunamadı"
            if left < floor:
                return f"{key} kotasının %{left} kadarı kaldı (alt sınır %{floor:.0f})"
        return ""

    # -- running ------------------------------------------------------------
    def _command(self, spec: str, prompt: str, full: bool, session: str) -> Tuple[List[str], str]:
        """(command, stdin); an empty command means the provider is unknown or not installed."""
        provider, _, rest = spec.partition(":")
        if provider == "claude":
            model, _, effort = rest.partition(":")
            cmd = ["claude", "-p", "--model", _claude_id(model), "--output-format", "json"]
            cmd += ["--dangerously-skip-permissions"] if full else ["--permission-mode", "acceptEdits"]
            cmd += ["--effort", effort] if effort else []
            cmd += ["--resume", session] if session else []
        elif provider == "agy":
            if len(prompt) > MAX_ARG:
                prompt = "Bu klasördeki _ake/prompt.md dosyasını oku ve içindeki görevi eksiksiz yap."
            cmd = ["agy", "-p", prompt, "--model", rest, "--output-format", "json"]
            cmd += ["--dangerously-skip-permissions"] if full else ["--mode", "accept-edits"]
            cmd += ["--conversation", session] if session else []
            prompt = ""
        else:
            template = (self.cfg.data["models"]["providers"].get(provider) or {}).get("command") or []
            cmd = [str(part).replace("{model}", rest).replace("{prompt_file}", "_ake/prompt.md") for part in template]
        exe = shutil.which(cmd[0]) if cmd else None
        return ([exe, *cmd[1:]], prompt) if exe else ([], "")

    def run(self, chain: List[str], prompt: str, cwd: Path, log_dir: Path, full: bool = False, timeout: float = 1800,
            last_model: str = "", last_session: str = "", cancelled: Callable[[], bool] = never) -> Result:
        errors: List[str] = []
        only_quota = True
        for number, spec in enumerate(chain):
            provider = spec.partition(":")[0]
            # A revision continues the same conversation; if that session is gone, start a fresh one.
            sessions = [last_session, ""] if last_session and spec == last_model else [""]
            for session in sessions:
                reason = self._blocked(provider)
                if reason:
                    errors.append(f"{spec}: {reason}")
                    break
                cmd, stdin = self._command(spec, prompt, full, session)
                if not cmd:
                    errors.append(f"{spec}: araç kurulu değil veya sağlayıcı tanımsız")
                    only_quota = False
                    break
                log = log_dir / f"{time.time_ns()}-{number}"
                code, out, err = run_process(cmd, cwd, log, stdin, timeout, cancelled)
                text, new_session, is_error = parse_output(out)
                if code == 0 and not is_error:
                    return Result(True, text=text, model=spec, session=new_session)
                errors.append(f"{spec}: {(err.strip() or text.strip() or f'çıkış kodu {code}')[:400]}")
                if code != TIMEOUT_CODE and QUOTA_RE.search(f"{err}\n{text}"):
                    self._pause(provider)
                    break
                only_quota = False
                if code == TIMEOUT_CODE:
                    break
        return Result(False, error=" | ".join(errors), quota=only_quota)

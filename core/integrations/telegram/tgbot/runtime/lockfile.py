"""Single-instance lock (`.telegram-bot.lock`, content `PID=<n>` — read by the health watcher and panel)."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Callable, Optional

LOCK_FILENAME = ".telegram-bot.lock"


def _windows_process_image(pid: int) -> Optional[str]:
    """Executable path of a live process, or None when it is not running."""
    try:
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.windll.kernel32
        handle = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return None
        try:
            code = wintypes.DWORD(0)
            if not k32.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value != 259:  # STILL_ACTIVE
                return None
            buf = ctypes.create_unicode_buffer(1024)
            size = wintypes.DWORD(len(buf))
            if k32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                return buf.value
            return ""
        finally:
            k32.CloseHandle(handle)
    except Exception:
        return None


def is_bot_process(pid: int) -> bool:
    """Alive AND a Python interpreter: a recycled PID owned by another program is not our bot."""
    if pid <= 0:
        return False
    if os.name == "nt":
        image = _windows_process_image(pid)
        if image is None:
            return False
        return image == "" or "python" in Path(image).name.lower()
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def read_lock_pid(lock_path: Path) -> Optional[int]:
    try:
        raw = lock_path.read_text(encoding="utf-8", errors="ignore").strip()
        return int(raw.split("|", 1)[0].replace("PID=", "").strip())
    except Exception:
        return None


def acquire(state_dir: Path, *, pid: Optional[int] = None, alive: Callable[[int], bool] = is_bot_process) -> Optional[Path]:
    """Take the lock; None when another live bot holds it."""
    pid = os.getpid() if pid is None else pid
    state_dir.mkdir(parents=True, exist_ok=True)
    lock_path = state_dir / LOCK_FILENAME
    if lock_path.is_file():
        existing = read_lock_pid(lock_path)
        if existing is not None and existing != pid and alive(existing):
            return None
    lock_path.write_text(f"PID={pid}", encoding="utf-8")
    return lock_path


def release(lock_path: Optional[Path], *, pid: Optional[int] = None) -> None:
    pid = os.getpid() if pid is None else pid
    try:
        if lock_path is not None and lock_path.is_file() and read_lock_pid(lock_path) == pid:
            lock_path.unlink()
    except OSError:
        pass

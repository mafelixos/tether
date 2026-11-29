"""Start and stop the background server. No startup items, no admin needed."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import List, Optional

from .paths import pid_file


def build_exec_args(windows_hidden: bool = False) -> List[str]:
    """The command the background process runs (the foreground `run` mode)."""
    if getattr(sys, "frozen", False):
        return [sys.executable, "run"]
    python = sys.executable
    if windows_hidden and os.name == "nt":
        windowless = Path(python).with_name("pythonw.exe")
        if windowless.is_file():
            python = str(windowless)
    return [python, "-m", "tether", "run"]


def start_detached(exec_args: Optional[List[str]] = None) -> bool:
    """Start the server in the background, with no terminal attached."""
    args = list(exec_args or build_exec_args(windows_hidden=True))
    kwargs = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW | subprocess.DETACHED_PROCESS
    else:
        kwargs["start_new_session"] = True  # survives closing the Terminal window
    try:
        subprocess.Popen(args, **kwargs)
        return True
    except OSError:
        return False


def _pid_alive(pid: int) -> bool:
    if os.name == "nt":
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == 259  # still running
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def stop_pid(pid: Optional[int], wait_seconds: float = 3.0) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        return False
    deadline = time.time() + wait_seconds
    while time.time() < deadline and _pid_alive(pid):
        time.sleep(0.1)
    if not _pid_alive(pid):
        try:
            pid_file().unlink()
        except OSError:
            pass
    return True
"""Start and stop the background server. No startup items, no admin needed."""

from __future__ import annotations

import os
import re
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


def start_detached(
    exec_args: Optional[List[str]] = None,
    settle_seconds: float = 1.0,
    env: Optional[dict] = None,
    cwd: Optional[str] = None,
) -> bool:
    """Start the server in the background, with no terminal attached.

    Returns False when the process could not be started *or* died straight
    away, which is what happens when the private copy of Tether is missing or
    the interpreter is wrong.  Reporting that here is much more useful than
    claiming success and leaving the user with a plugin that can't connect.
    """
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
    if env is not None:
        kwargs["env"] = env
    if cwd is not None:
        kwargs["cwd"] = cwd
    try:
        child = subprocess.Popen(args, **kwargs)
    except OSError:
        return False

    # A child that exits immediately never becomes a server.  Watching for a
    # moment costs a second and turns a silent failure into a clear message.
    deadline = time.time() + settle_seconds
    while time.time() < deadline:
        if child.poll() is not None:
            return False
        time.sleep(0.05)
    return child.poll() is None


def _pid_is_zombie(pid: int) -> bool:
    """True when the process has exited but its parent hasn't collected it.

    A zombie holds no port and no files; only its number is still reserved.
    Without this check a stopped server looks alive forever on Linux while its
    parent is still running.
    """
    try:
        stat = Path("/proc") / str(pid) / "stat"
        if stat.is_file():
            data = stat.read_text(encoding="utf-8", errors="replace")
            close = data.rfind(")")
            return close > 0 and data[close + 2 : close + 3] == "Z"
    except OSError:
        return False
    try:  # macOS and other systems without /proc
        done = subprocess.run(
            ["ps", "-p", str(pid), "-o", "stat="],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        return done.stdout.strip().startswith("Z")
    except (OSError, subprocess.SubprocessError):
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
    return not _pid_is_zombie(pid)


def _process_command(pid: int) -> str:
    """The command line of a process, or "" when it can't be read."""
    if os.name == "nt":
        return _windows_command(pid)
    try:
        # Linux keeps every process's arguments here; it needs no subprocess.
        raw = Path("/proc") / str(pid) / "cmdline"
        if raw.is_file():
            return raw.read_bytes().replace(b"\0", b" ").decode("utf-8", "replace")
    except OSError:
        return ""
    try:
        done = subprocess.run(
            ["ps", "-p", str(pid), "-o", "args="],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        return done.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def _windows_python_command(pid: int) -> str:
    """The command line of a Python process, or "" when it can't be read.

    The image path only says ``python.exe``; the arguments are what tell us
    whether this is a Tether server or an unrelated Python program.
    """
    try:
        done = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                "(Get-CimInstance Win32_Process -Filter \"ProcessId=%d\").CommandLine"
                % pid,
            ],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        return done.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def _windows_command(pid: int) -> str:
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
        if not handle:
            return ""
        try:
            size = wintypes.DWORD(1024)
            buffer = ctypes.create_unicode_buffer(size.value)
            if not kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
                return ""
            image = buffer.value
            # A source install runs as ``python.exe -m tether run``.  The
            # image path is just python.exe, so ask Windows for the command
            # line instead of guessing from the executable name.
            if Path(image).name.lower().startswith(("python", "pythonw")):
                return _windows_python_command(pid)
            return image
        finally:
            kernel32.CloseHandle(handle)
    except (AttributeError, OSError, ValueError):
        return ""


def looks_like_tether(pid: int) -> bool:
    """True when the process at ``pid`` is a Tether server.

    A pid file outlives the process it names, and operating systems reuse pid
    numbers.  Without this check ``tether stop`` could stop an unrelated
    program that happened to inherit the number.  When the command line can't
    be read at all, the benefit of the doubt goes to stopping.
    """
    text = _process_command(pid).strip()
    if not text:
        return True
    # A server is either ``python -m tether run`` or a program called
    # ``tether`` (or ``tether.exe``) with the ``run`` argument.  Matching a
    # bare "tether" substring would also match an unrelated path such as
    # ``~/tether/tool.py`` after the operating system reused the pid.
    if re.search(r"(?:^|\s)-m\s+tether\s+run(?:\s|$)", text, re.IGNORECASE):
        return True
    return bool(
        re.search(
            r'(?:^|[\s/\\"])tether(?:\.exe)?(?:"|\s)+run(?:\s|$)',
            text,
            re.IGNORECASE,
        )
    )


def _forget_pid() -> None:
    try:
        pid_file().unlink()
    except OSError:
        pass


def stop_pid(pid: Optional[int], wait_seconds: float = 3.0) -> bool:
    """Stop a Tether server.  Returns True when it is no longer running."""
    if not pid:
        return False
    if not _pid_alive(pid):
        _forget_pid()  # a stale pid file; there is nothing to stop
        return False
    if not looks_like_tether(pid):
        # The number now belongs to something else.  Leave it alone.
        _forget_pid()
        return False

    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        return False

    deadline = time.time() + wait_seconds
    while time.time() < deadline:
        if not _pid_alive(pid):
            _forget_pid()
            return True
        time.sleep(0.1)

    # It ignored the polite request.  A server stuck in a bad loop should not
    # keep holding the port until the next reboot.
    try:
        os.kill(pid, getattr(signal, "SIGKILL", signal.SIGTERM))
    except OSError:
        pass
    deadline = time.time() + wait_seconds
    while time.time() < deadline:
        if not _pid_alive(pid):
            _forget_pid()
            return True
        time.sleep(0.1)
    return False

"""Create a `tether` command without administrator permissions.

Everything goes into folders the user owns:
  ~/.local/bin/tether         the command
  ~/.zshrc (or bash profile)  one marked block so the shell finds it

The command runs Tether's own copy of its code (see appcopy.py), so it keeps
working after the folder Tether was downloaded into is deleted.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Dict, Optional

from .paths import app_dir

MARKER = "managed by Tether"
BLOCK_START = "# >>> tether >>>"
BLOCK_END = "# <<< tether <<<"
BLOCK_PATTERN = re.compile(re.escape(BLOCK_START) + r".*?" + re.escape(BLOCK_END) + r"\n?", re.DOTALL)


def bin_dir() -> Path:
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA")
        return (Path(base) if base else Path.home() / "AppData" / "Local") / "Tether" / "bin"
    return Path.home() / ".local" / "bin"


def command_path() -> Path:
    name = "tether"
    if os.name == "nt":
        name += ".exe" if getattr(sys, "frozen", False) else ".cmd"
    return bin_dir() / name


def _python() -> str:
    """The base Python, not a virtual environment that might be deleted."""
    base = getattr(sys, "base_executable", "") or sys.executable
    return base if Path(base).exists() else sys.executable


def render_script(python: str, package_parent: str) -> str:
    """A tiny launcher that runs `python -m tether` from anywhere."""
    if os.name == "nt":
        return (
            "@echo off\r\n"
            "rem %s\r\n"
            'set "PYTHONPATH=%s;%%PYTHONPATH%%"\r\n'
            '"%s" -m tether %%*\r\n'
        ) % (MARKER, package_parent, python)
    return (
        "#!/bin/sh\n"
        "# %s\n"
        'PYTHONPATH=%s${PYTHONPATH:+:$PYTHONPATH} exec %s -m tether "$@"\n'
    ) % (MARKER, shlex.quote(package_parent), shlex.quote(python))


def _is_ours(path: Path, config: Dict[str, object]) -> bool:
    if str(path) == str(config.get("command_path") or ""):
        return True
    try:
        return MARKER.encode("utf-8") in path.read_bytes()[:2000]
    except OSError:
        return False


def _replace_atomically(target: Path, write) -> None:
    fd, temp_name = tempfile.mkstemp(prefix=".tether-", suffix=".tmp", dir=str(target.parent))
    os.close(fd)
    try:
        write(Path(temp_name))
        os.chmod(temp_name, 0o755)
        os.replace(temp_name, target)
    except BaseException:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


def install_command(config: Dict[str, object]) -> Optional[Path]:
    """Create the command. Returns None if another program owns that name."""
    target = command_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        # A running program can be renamed but not deleted on Windows.  Remove
        # the copy left by an earlier uninstall now that it isn't running.
        old = target.with_name(target.name + ".old")
        try:
            old.unlink()
        except OSError:
            pass
    if target.exists() and not _is_ours(target, config):
        return None

    if getattr(sys, "frozen", False):
        source = Path(sys.executable).resolve()
        if not (target.exists() and target.resolve() == source):
            _replace_atomically(target, lambda temp: shutil.copy2(source, temp))
    else:
        text = render_script(_python(), str(app_dir()))

        def write_script(temp: Path) -> None:
            with open(temp, "w", encoding="utf-8", newline="") as handle:
                handle.write(text)

        _replace_atomically(target, write_script)
    config["command_path"] = str(target)
    return target


def on_path() -> bool:
    """True when the folder holding the command is already on PATH."""
    wanted = str(bin_dir()).rstrip("\\/")
    entries = os.environ.get("PATH", "").split(os.pathsep)
    return any(entry.rstrip("\\/") == wanted for entry in entries if entry)


def _rc_file() -> Optional[Path]:
    shell = Path(os.environ.get("SHELL", "")).name
    home = Path.home()
    if shell == "zsh" or (not shell and sys.platform == "darwin"):
        return home / ".zshrc"
    if shell == "bash":
        return home / (".bash_profile" if sys.platform == "darwin" else ".bashrc")
    return None


def add_to_path() -> Optional[Path]:
    """Add the command folder to PATH in the user's shell file.

    Returns the file that has the line, or None when it can't be done.
    """
    if os.name == "nt":
        return None
    rc = _rc_file()
    if rc is None:
        return None
    try:
        text = rc.read_text(encoding="utf-8") if rc.exists() else ""
    except (OSError, UnicodeError):
        return None
    if BLOCK_START in text:
        return rc
    if text and not text.endswith("\n"):
        text += "\n"
    # The folder the command really lives in; "$HOME/.local/bin" is only right
    # when that is where Tether put it.
    block = '%s\nexport PATH="%s:$PATH"\n%s\n' % (BLOCK_START, bin_dir(), BLOCK_END)
    try:
        rc.write_text(text + block, encoding="utf-8")
    except OSError:
        return None
    return rc


def remove_command(config: Dict[str, object]) -> None:
    """Remove only what Tether created."""
    target = command_path()
    if target.exists() and _is_ours(target, config):
        try:
            target.unlink()
        except OSError:
            # Windows locks the running executable.  Renaming it out of the
            # way still removes the command; install_command() deletes the
            # .old copy on the next launch.
            if os.name == "nt":
                old = target.with_name(target.name + ".old")
                try:
                    if old.exists():
                        old.unlink()
                    os.replace(target, old)
                except OSError:
                    pass
    rc = _rc_file()
    if rc and rc.exists():
        try:
            text = rc.read_text(encoding="utf-8")
            cleaned = BLOCK_PATTERN.sub("", text)
            if cleaned != text:
                rc.write_text(cleaned, encoding="utf-8")
        except (OSError, UnicodeError):
            pass
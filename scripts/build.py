"""Build a single-file Tether executable for the current platform.

PyInstaller is a build tool only. It is installed by the release workflow,
never by people who just want to run Tether.
"""

from __future__ import annotations

import os
import platform
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def executable_name() -> str:
    machine = platform.machine().lower()
    if machine in ("arm64", "aarch64"):
        arch = "arm64"
    elif machine in ("x86_64", "x86-64", "amd64", "x64"):
        arch = "x64"
    else:
        raise SystemExit("Unsupported CPU: %s" % machine)
    if os.name == "nt":
        return "tether-windows-%s.exe" % arch
    if sys.platform == "darwin":
        return "tether-macos-%s" % arch
    return "tether-linux-%s" % arch


def main() -> int:
    separator = ";" if os.name == "nt" else ":"
    

    plugin_src = ROOT / "plugin" / "Tether.server.lua"
    
    command = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--onefile",
        "--noconfirm",
        "--clean",
        "--name",
        executable_name(),
        "--distpath",
        str(ROOT / "dist"),
        "--workpath",
        str(ROOT / "build" / "pyinstaller"),
        "--specpath",
        str(ROOT / "build"),
        "--paths",
        str(ROOT),
        "--add-data",
        f"{plugin_src}{separator}plugin",
        str(ROOT / "tether" / "__main__.py"),
    ]
    return subprocess.call(command, cwd=str(ROOT))


if __name__ == "__main__":
    raise SystemExit(main())

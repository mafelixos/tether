"""Build a single-file Tether executable for the current platform.

PyInstaller is a build tool only. It is installed by the release workflow,
never by people who just want to run Tether.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def executable_name() -> str:
    if os.name == "nt":
        return "tether-windows.exe"
    if sys.platform == "darwin":
        return "tether-macos"
    return "tether-linux"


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

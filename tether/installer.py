"""Install, refresh, and remove the Studio plugin.

The plugin in the repository contains placeholders.  The installed copy gets
the real token, port, and version.  A real token is never committed.
"""

from __future__ import annotations

import os
import re
import secrets
import sys
import tempfile
from pathlib import Path
from typing import Dict, Optional

from . import VERSION
from .paths import (
    DEFAULT_PORT,
    PLUGIN_FILE_NAME,
    PluginDirNotFound,
    detect_plugins_dir,
    plugin_target,
)

VERSION_PATTERN = re.compile(r'^local TETHER_VERSION = ".*"$', re.MULTILINE)
TOKEN_PATTERN = re.compile(r'^local TETHER_TOKEN = ".*"$', re.MULTILINE)
PORT_PATTERN = re.compile(r"^local TETHER_PORT = \d+$", re.MULTILINE)
INSTALLED_VERSION_PATTERN = re.compile(r'^local TETHER_VERSION = "([^"]*)"$', re.MULTILINE)


def new_token() -> str:
    return secrets.token_hex(32)


def ensure_token(config: Dict[str, object]) -> str:
    token = str(config.get("token") or "")
    if not token:
        token = new_token()
        config["token"] = token
    return token


def plugin_source_path() -> Path:
    """Find the plugin that ships with this package or executable."""
    candidates = []
    override = os.environ.get("TETHER_PLUGIN_PATH")
    if override:
        candidates.append(Path(override).expanduser())
    frozen_root = getattr(sys, "_MEIPASS", None)
    if frozen_root:
        candidates.append(Path(frozen_root) / "plugin" / PLUGIN_FILE_NAME)
        candidates.append(Path(frozen_root) / PLUGIN_FILE_NAME)
    candidates.append(Path(__file__).resolve().parent.parent / "plugin" / PLUGIN_FILE_NAME)
    candidates.append(Path(__file__).resolve().parent / PLUGIN_FILE_NAME)
    candidates.append(Path(sys.prefix) / "share" / "tether" / PLUGIN_FILE_NAME)
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise FileNotFoundError("The Tether plugin file is missing.")


def render_plugin(text: str, token: str, port: int, version: str = VERSION) -> str:
    """Fill the three placeholder lines.  Raises when the source is damaged."""
    replacements = [
        (VERSION_PATTERN, 'local TETHER_VERSION = "%s"' % version.replace('"', "")),
        (TOKEN_PATTERN, 'local TETHER_TOKEN = "%s"' % token.replace('"', "")),
        (PORT_PATTERN, "local TETHER_PORT = %d" % int(port)),
    ]
    rendered = text
    for pattern, replacement in replacements:
        rendered, count = pattern.subn(replacement, rendered)
        if count != 1:
            raise ValueError("The Tether plugin file is damaged.")
    return rendered


def _atomic_write(target: Path, text: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=".tether-", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, target)
    except BaseException:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


def install_plugin(
    config: Dict[str, object],
    plugins_dir: Optional[str] = None,
    source: Optional[Path] = None,
    version: Optional[str] = None,
) -> Path:
    """Copy the plugin into Studio's folder, replacing an older Tether copy.

    ``version`` is the version being installed.  It is passed explicitly
    during an update, because the running process still has the old one.
    """
    folder = Path(plugins_dir) if plugins_dir else detect_plugins_dir(
        str(config.get("plugins_dir") or "")
    )
    token = ensure_token(config)
    port = int(config.get("port") or DEFAULT_PORT)
    source_path = Path(source) if source else plugin_source_path()
    text = source_path.read_text(encoding="utf-8")
    _atomic_write(
        folder / PLUGIN_FILE_NAME, render_plugin(text, token, port, version or VERSION)
    )
    config["plugins_dir"] = str(folder)
    config["installed_version"] = version or VERSION
    return folder / PLUGIN_FILE_NAME


def refresh_installed_plugin(config: Dict[str, object]) -> Optional[Path]:
    """Update an existing installed copy after the port or version changes."""
    target = plugin_target(str(config.get("plugins_dir") or ""))
    if target is None or not target.is_file():
        return None
    try:
        current = target.read_text(encoding="utf-8")
    except OSError:
        return None
    if "local TETHER_TOKEN" not in current:
        return None
    token = ensure_token(config)
    port = int(config.get("port") or DEFAULT_PORT)
    _atomic_write(target, render_plugin(current, token, port))
    config["installed_version"] = VERSION
    return target


def installed_version(config: Dict[str, object]) -> Optional[str]:
    target = plugin_target(str(config.get("plugins_dir") or ""))
    if target is None or not target.is_file():
        return None
    try:
        text = target.read_text(encoding="utf-8")
    except OSError:
        return None
    match = INSTALLED_VERSION_PATTERN.search(text)
    return match.group(1) if match else None


def uninstall_plugin(config: Dict[str, object]) -> bool:
    """Remove only Tether's own plugin file."""
    target = plugin_target(str(config.get("plugins_dir") or ""))
    if target is None or not target.is_file():
        return False
    try:
        text = target.read_text(encoding="utf-8")
    except OSError:
        return False
    if "local TETHER_VERSION" not in text or "Tether.server.lua" not in text:
        return False
    try:
        target.unlink()
    except OSError:
        return False
    return True


__all__ = [
    "PluginDirNotFound",
    "ensure_token",
    "install_plugin",
    "installed_version",
    "new_token",
    "plugin_source_path",
    "refresh_installed_plugin",
    "render_plugin",
    "uninstall_plugin",
]

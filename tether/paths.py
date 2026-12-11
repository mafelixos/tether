"""Platform folders, config files, and Roblox plugin folder discovery.

Everything here is standard library only.  Tests can point Tether at a
temporary place with the TETHER_CONFIG_DIR / TETHER_DATA_DIR variables.
"""

from __future__ import annotations

import copy
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Dict, Optional, Tuple

APP_NAME = "Tether"
PLUGIN_FILE_NAME = "Tether.server.lua"
DEFAULT_PORT = 34872
LOCAL_HOST = "127.0.0.1"  # this computer only
LAN_HOST = "0.0.0.0"  # every network this computer is on

DEFAULT_CONFIG: Dict[str, object] = {
    "token": "",
    "port": DEFAULT_PORT,
    "host": LOCAL_HOST,
    "sync_path": "",
    "plugins_dir": "",
    "installed_version": "",
    "command_path": "",
    "projects": {},
    "active": "",
    # The last update check, so a slow network doesn't delay every command.
    "update_checked": 0,
    "update_available": "",
}


class TetherError(Exception):
    """A calm, user-facing error."""


class PluginDirNotFound(TetherError):
    """Raised when Roblox Studio's Plugins folder cannot be found."""


def _home() -> Path:
    return Path.home()


def config_dir() -> Path:
    override = os.environ.get("TETHER_CONFIG_DIR")
    if override:
        return Path(override).expanduser()
    if os.name == "nt":
        base = os.environ.get("APPDATA")
        return Path(base) / APP_NAME if base else _home() / "AppData" / "Roaming" / APP_NAME
    if sys.platform == "darwin":
        return _home() / "Library" / "Application Support" / APP_NAME
    base = os.environ.get("XDG_CONFIG_HOME")
    return (Path(base) if base else _home() / ".config") / "tether"


def data_dir() -> Path:
    override = os.environ.get("TETHER_DATA_DIR")
    if override:
        return Path(override).expanduser()
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA")
        return Path(base) / APP_NAME if base else _home() / "AppData" / "Local" / APP_NAME
    if sys.platform == "darwin":
        return _home() / "Library" / "Application Support" / APP_NAME
    base = os.environ.get("XDG_DATA_HOME")
    return (Path(base) if base else _home() / ".local" / "share") / "tether"


def config_file() -> Path:
    return config_dir() / "config.json"


def log_file() -> Path:
    return data_dir() / "tether.log"


def pid_file() -> Path:
    return data_dir() / "server.pid"


def lock_file() -> Path:
    return data_dir() / "server.lock"


def backups_dir() -> Path:
    return data_dir() / "backups"


def app_dir() -> Path:
    """Tether's own private copy of its code, so the download can be deleted."""
    return data_dir() / "app"


def load_config_checked(
    path: Optional[Path] = None,
) -> Tuple[Dict[str, object], bool]:
    """Read the config and say whether the file itself could be used.

    ``load_config`` has to be forgiving, so a missing or damaged file becomes
    defaults.  Callers that write the config back need to know the difference;
    saving those defaults would wipe a file that is only temporarily unreadable.
    """
    target = Path(path) if path else config_file()
    config = copy.deepcopy(DEFAULT_CONFIG)
    try:
        text = target.read_text(encoding="utf-8")
    except FileNotFoundError:
        # Nothing to protect: saving the defaults is exactly what a first run
        # should do.
        return config, True
    except OSError:
        return config, False
    try:
        raw = json.loads(text)
    except ValueError:
        return config, False
    if not isinstance(raw, dict):
        return config, False
    for key in DEFAULT_CONFIG:
        if key in raw:
            config[key] = raw[key]
    try:
        config["port"] = int(config["port"])
    except (TypeError, ValueError):
        config["port"] = DEFAULT_PORT
    if not 1024 <= config["port"] <= 65535:
        config["port"] = DEFAULT_PORT
    if config.get("host") not in (LOCAL_HOST, LAN_HOST):
        config["host"] = LOCAL_HOST
    if not isinstance(config.get("projects"), dict):
        config["projects"] = {}
    if not isinstance(config.get("active"), str):
        config["active"] = ""
    return config, True


def load_config(path: Optional[Path] = None) -> Dict[str, object]:
    """Read the config, filling in defaults for anything missing or broken."""
    return load_config_checked(path)[0]


def save_config(config: Dict[str, object], path: Optional[Path] = None) -> Path:
    """Write the config atomically and keep the token file private."""
    target = Path(path) if path else config_file()
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=".tether-", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(config, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, target)
        if os.name != "nt":
            os.chmod(target, 0o600)
    except BaseException:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise
    return target


def resolve_sync_path(value: str) -> Path:
    """The folder to sync. There is no default: the user chooses one."""
    return Path(value).expanduser().resolve()


def _plugin_dir_from_parent(parent: Path) -> Optional[Path]:
    """Use <parent>/Plugins, creating it when only the parent exists."""
    plugins = parent / "Plugins"
    if plugins.is_dir():
        return plugins
    if parent.is_dir():
        try:
            plugins.mkdir()
        except OSError as exc:
            raise PluginDirNotFound(
                "Couldn't create Roblox Studio's Plugins folder."
            ) from exc
        return plugins
    return None


def _linux_candidates() -> list[Path]:
    """Known Studio compatibility layers.  Only existing folders are used."""
    home = _home()
    user = home.name
    prefixes = [
        home / ".local" / "share" / "vinegar" / "prefix",
        home / ".var" / "app" / "org.vinegarhq.Vinegar" / "data" / "vinegar" / "prefix",
        home / ".local" / "share" / "grapejuice" / "wineprefix",
        home / ".wine",
        home / "Games" / "roblox",
    ]
    candidates: list[Path] = []
    for prefix in prefixes:
        users = prefix / "drive_c" / "users"
        if not users.is_dir():
            continue
        # The Wine user may not match the Linux user name.
        for child in sorted(users.iterdir()):
            if not child.is_dir():
                continue
            candidates.append(child / "AppData" / "Local" / "Roblox")
    # Vinegar also supports a direct "Roblox" folder inside its prefix.
    candidates.append(
        home / ".local" / "share" / "vinegar" / "prefix" / "drive_c" / "users" / user
        / "AppData" / "Local" / "Roblox"
    )
    return candidates


def detect_plugins_dir(override: Optional[str] = None) -> Path:
    """Find (or create) Roblox Studio's Plugins folder.

    Raises PluginDirNotFound with a calm explanation when nothing exists.
    """
    if override:
        plugins = Path(override).expanduser()
        if plugins.is_dir():
            return plugins
        if plugins.parent.is_dir():
            try:
                plugins.mkdir(parents=True)
            except OSError as exc:
                raise PluginDirNotFound("Couldn't create that Plugins folder.") from exc
            return plugins
        raise PluginDirNotFound("That Plugins folder doesn't exist.")

    if os.name == "nt":
        local = os.environ.get("LOCALAPPDATA")
        if not local:
            raise PluginDirNotFound("Couldn't find Roblox Studio's Plugins folder.")
        found = _plugin_dir_from_parent(Path(local) / "Roblox")
        if found:
            return found
        raise PluginDirNotFound("Couldn't find Roblox Studio's Plugins folder.")

    if sys.platform == "darwin":
        found = _plugin_dir_from_parent(_home() / "Documents" / "Roblox")
        if found:
            return found
        raise PluginDirNotFound("Couldn't find Roblox Studio's Plugins folder.")

    for parent in _linux_candidates():
        found = _plugin_dir_from_parent(parent)
        if found:
            return found
    raise PluginDirNotFound(
        "Couldn't find Roblox Studio's Plugins folder. Use --plugins-dir to choose it."
    )


def plugin_target(plugins_dir: Optional[str]) -> Optional[Path]:
    """The installed plugin path, or None when no folder is known yet."""
    if not plugins_dir:
        return None
    return Path(plugins_dir).expanduser() / PLUGIN_FILE_NAME
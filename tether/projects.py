"""Named projects. Each project is a folder that Tether can sync.

Only one project is active at a time. The server always syncs the active
project's folder, which is mirrored into config["sync_path"].
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Dict, List, Tuple

from .paths import TetherError

NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,39}$")


class ProjectError(TetherError):
    """A project command that can't be done. The message is for the user."""


def _projects(config: Dict[str, object]) -> Dict[str, Dict[str, str]]:
    found = config.get("projects")
    if not isinstance(found, dict):
        found = {}
        config["projects"] = found
    return found


def sync_active(config: Dict[str, object]) -> None:
    """Keep config["sync_path"] equal to the active project's folder."""
    entry = _projects(config).get(str(config.get("active") or ""))
    if entry and entry.get("folder"):
        config["sync_path"] = entry["folder"]


def ensure_projects(config: Dict[str, object]) -> Dict[str, Dict[str, str]]:
    """Build the project list from the old single folder when needed."""
    found = _projects(config)
    for key in list(found):
        if not isinstance(found[key], dict):
            del found[key]
    if not found:
        folder = str(config.get("sync_path") or "")
        if folder:
            found["default"] = {"folder": folder}
    if config.get("active") not in found:
        config["active"] = next(iter(found), "")
    sync_active(config)
    return found


def active_name(config: Dict[str, object]) -> str:
    ensure_projects(config)
    return str(config.get("active") or "")


def check_name(name: str) -> None:
    if not name or not NAME_PATTERN.match(name):
        raise ProjectError(
            "Project names can use letters, numbers, dots, dashes and underscores."
        )


def check_folder(folder: Path) -> Path:
    """Resolve a folder and refuse ones that are far too broad."""
    resolved = Path(folder).expanduser().resolve()
    if resolved == Path.home().resolve() or resolved == Path(resolved.anchor):
        raise ProjectError("That folder is too broad. Choose a folder just for your scripts.")
    return resolved


def list_projects(config: Dict[str, object]) -> List[Tuple[str, str, bool]]:
    found = ensure_projects(config)
    active = config.get("active")
    return [
        (name, str(entry.get("folder") or ""), name == active)
        for name, entry in sorted(found.items())
    ]


def add_project(config: Dict[str, object], name: str, folder: Path) -> Path:
    found = ensure_projects(config)
    check_name(name)
    if name in found:
        raise ProjectError('A project named "%s" already exists.' % name)
    resolved = check_folder(folder)
    found[name] = {"folder": str(resolved)}
    if not config.get("active"):
        config["active"] = name
    sync_active(config)
    return resolved


def use_project(config: Dict[str, object], name: str) -> None:
    found = ensure_projects(config)
    if name not in found:
        raise ProjectError('There is no project named "%s".' % name)
    config["active"] = name
    sync_active(config)


def remove_project(config: Dict[str, object], name: str) -> None:
    found = ensure_projects(config)
    if name not in found:
        raise ProjectError('There is no project named "%s".' % name)
    if len(found) == 1:
        raise ProjectError("You can't remove your only project.")
    del found[name]
    if config.get("active") == name:
        config["active"] = next(iter(found))
        sync_active(config)


def set_active_folder(config: Dict[str, object], folder: Path) -> Tuple[str, Path]:
    """Point the active project at a folder, creating "default" if there is none."""
    found = ensure_projects(config)
    resolved = check_folder(folder)
    name = str(config.get("active") or "")
    if not name:
        name = "default"
        found[name] = {}
        config["active"] = name
    found[name]["folder"] = str(resolved)
    sync_active(config)
    return name, resolved
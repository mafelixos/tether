"""Zip backups of a project's scripts."""

from __future__ import annotations

import os
import re
import time
import zipfile
from pathlib import Path
from typing import List, Optional, Tuple

from .paths import backups_dir

KEEP = 10
_NAME = re.compile(r"^(?P<name>.+)-\d{8}-\d{6}\.zip$")


def list_backups(project: Optional[str] = None) -> List[Path]:
    """Backups, oldest first. Pass a project name to see only its backups."""
    folder = backups_dir()
    if not folder.is_dir():
        return []
    found = []
    for path in sorted(folder.glob("*.zip")):
        match = _NAME.match(path.name)
        if match and (project is None or match.group("name") == project):
            found.append(path)
    return found


def prune(project: str) -> None:
    """Keep only the newest backups of this project."""
    for old in list_backups(project)[:-KEEP]:
        try:
            old.unlink()
        except OSError:
            pass


def create_backup(project: str, folder: Path) -> Tuple[Path, int]:
    """Zip every .lua or .luau file. Returns (zip path, file count)."""
    folder = Path(folder)
    if not folder.is_dir():
        raise FileNotFoundError("The project folder doesn't exist.")
    backups_dir().mkdir(parents=True, exist_ok=True)
    target = backups_dir() / ("%s-%s.zip" % (project, time.strftime("%Y%m%d-%H%M%S")))

    try:
        with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
            count = _fill(archive, folder)
    except OSError:
        # A file changed or vanished while the zip was being written.  A
        # half-written backup that looks complete is worse than none.
        try:
            target.unlink()
        except OSError:
            pass
        raise

    if count == 0:
        target.unlink()
        return target, 0
    prune(project)
    return target, count


def _fill(archive: zipfile.ZipFile, folder: Path) -> int:
    """Write every script in the folder into the archive. Returns the count."""
    count = 0
    for dirpath, dirnames, filenames in os.walk(folder, followlinks=False):
        # Skip only what is never a project: Git's own folder and the
        # short-lived folders Tether writes while saving a script.  Other
        # dot-folders can hold scripts and belong in the backup.
        dirnames[:] = sorted(
            name
            for name in dirnames
            if name != ".git" and not name.startswith(".tether-")
        )
        for name in sorted(filenames):
            full = Path(dirpath) / name
            if not name.lower().endswith((".lua", ".luau")) or full.is_symlink():
                continue
            archive.write(full, full.relative_to(folder).as_posix())
            count += 1
    return count
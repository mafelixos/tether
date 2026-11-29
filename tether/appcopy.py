"""Keep a private copy of Tether in the user's data folder.

The installed `tether` command runs from this copy, so the folder Tether was
downloaded into can be deleted once `tether install` has finished.
"""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

from .paths import PLUGIN_FILE_NAME, app_dir


def source_package() -> Path:
    """The folder this running code was loaded from."""
    return Path(__file__).resolve().parent


def running_from_copy() -> bool:
    return source_package().parent == app_dir().resolve()


def app_files_present() -> bool:
    if getattr(sys, "frozen", False):
        return True  # a single-file program carries everything with it
    return (app_dir() / "tether" / "__init__.py").is_file()


def install_app_files(plugin_source: Path) -> Path:
    """Copy the package and the plugin template into the app folder."""
    target = app_dir()
    if getattr(sys, "frozen", False) or running_from_copy():
        return target

    target.mkdir(parents=True, exist_ok=True)
    staging = target / "tether.new"
    final = target / "tether"
    if staging.exists():
        shutil.rmtree(staging)
    shutil.copytree(
        source_package(),
        staging,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    if final.exists():
        shutil.rmtree(final)
    os.replace(staging, final)

    plugin_folder = target / "plugin"
    plugin_folder.mkdir(exist_ok=True)
    shutil.copy2(plugin_source, plugin_folder / PLUGIN_FILE_NAME)
    return target


def remove_app_files() -> None:
    shutil.rmtree(app_dir(), ignore_errors=True)
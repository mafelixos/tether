"""Build the source archive attached to a release.

`tether update` installs a source copy from this file, so it only contains
the two folders an update needs.  The release workflow uploads it next to the
single-file programs, and GitHub publishes its SHA-256 for the updater.
"""

from __future__ import annotations

import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _skip(info: tarfile.TarInfo):
    name = info.name
    if "__pycache__" in name or name.endswith((".pyc", ".pyo")):
        return None
    return info


def main() -> int:
    dist = ROOT / "dist"
    dist.mkdir(exist_ok=True)
    target = dist / "tether-source.tar.gz"
    with tarfile.open(target, "w:gz") as archive:
        for folder in ("tether", "plugin"):
            archive.add(ROOT / folder, arcname=folder, filter=_skip)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

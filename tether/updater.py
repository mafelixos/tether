"""Check GitHub for a newer Tether release, and install it.

Tether is installed in one of two ways, and both can update themselves:

* a single-file program (the release downloads), where the command itself is
  replaced with the new build;
* a source copy, where the private copy in ``app_dir()`` is replaced from the
  source archive attached to the release.

Every download is streamed to a temporary file beside its destination, checked
against the size and SHA-256 the release publishes, and only then swapped in.
A failed download therefore leaves the working copy untouched.

Only the standard library is used.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import shutil
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Dict, List, Optional

from . import VERSION

# Set this to your repository, for example "yourname/tether".
REPO = "mafelixos/tether"

PLUGIN_ASSET = "Tether.server.lua"
SOURCE_ASSET = "tether-source.tar.gz"
MAX_DOWNLOAD_BYTES = 200 * 1024 * 1024
CHUNK = 64 * 1024
CHECK_INTERVAL = 24 * 60 * 60


class UpdateError(Exception):
    """A problem the user can understand and act on."""


def configured() -> bool:
    return "OWNER" not in REPO


def clean_version(text: str) -> str:
    """``v.1.2.0`` and ``v1.2.0`` both become ``1.2.0``."""
    return text.strip().lstrip("vV").lstrip(".")


def parse_version(text: str) -> tuple:
    core = re.split(r"[-+]", text.strip().lstrip("vV").lstrip("."), maxsplit=1)[0]
    return tuple(int(number) for number in re.findall(r"\d+", core))


def is_newer(latest: str, current: str = VERSION) -> bool:
    a, b = parse_version(latest), parse_version(current)
    size = max(len(a), len(b), 3)
    a += (0,) * (size - len(a))
    b += (0,) * (size - len(b))
    return a > b


# -- the release ---------------------------------------------------------


def _asset(item) -> Optional[Dict[str, object]]:
    if not isinstance(item, dict):
        return None
    name = item.get("name")
    url = item.get("browser_download_url")
    if not isinstance(name, str) or not isinstance(url, str):
        return None
    digest = item.get("digest")
    sha256 = ""
    if isinstance(digest, str) and digest.startswith("sha256:"):
        sha256 = digest.split(":", 1)[1].strip().lower()
    size = item.get("size")
    return {
        "name": name,
        "url": url,
        "sha256": sha256,
        "size": int(size) if isinstance(size, int) else 0,
    }


def latest_release(timeout: float = 5.0) -> Optional[Dict[str, object]]:
    """Return the latest release, or None when it can't be checked.

    The result is ``{"tag", "url", "assets"}``; each asset carries its name,
    download URL, byte size, and SHA-256 (when GitHub publishes one).
    """
    request = urllib.request.Request(
        "https://api.github.com/repos/%s/releases/latest" % REPO,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "tether/" + VERSION,
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            data = json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    tag, url = data.get("tag_name"), data.get("html_url")
    if not isinstance(tag, str) or not isinstance(url, str):
        return None
    assets: List[Dict[str, object]] = []
    for item in data.get("assets") or []:
        parsed = _asset(item)
        if parsed:
            assets.append(parsed)
    return {"tag": tag, "url": url, "assets": assets}


def find_asset(release: Dict[str, object], name: str) -> Optional[Dict[str, object]]:
    for asset in release.get("assets") or []:
        if asset.get("name") == name:
            return asset
    return None


def _platform_parts(system: Optional[str] = None):
    system = (system or sys.platform).lower()
    if system in ("nt", "win", "win32", "windows"):
        return "windows", ".exe"
    if system in ("darwin", "macos", "mac"):
        return "macos", ""
    return "linux", ""


def _arch(machine: Optional[str] = None) -> str:
    """``arm64``, ``x64``, or "" for a CPU Tether has no build for."""
    machine = (machine or platform.machine()).lower()
    if machine in ("arm64", "aarch64"):
        return "arm64"
    if machine in ("x86_64", "x86-64", "amd64", "x64"):
        return "x64"
    return ""


def platform_asset(system: Optional[str] = None, machine: Optional[str] = None) -> str:
    """The release asset name for this operating system and CPU, or ""."""
    arch = _arch(machine)
    if not arch:
        return ""
    os_part, extension = _platform_parts(system)
    return "tether-%s-%s%s" % (os_part, arch, extension)


def legacy_asset(system: Optional[str] = None) -> str:
    """Older releases named assets without the CPU architecture."""
    os_part, extension = _platform_parts(system)
    return "tether-%s%s" % (os_part, extension)


def pick_asset(
    assets, system: Optional[str] = None, machine: Optional[str] = None
) -> Optional[Dict[str, object]]:
    wanted = platform_asset(system, machine)
    if not wanted:
        return None
    for asset in assets:
        if asset.get("name") == wanted:
            return asset
    fallback = legacy_asset(system)
    for asset in assets:
        if asset.get("name") == fallback:
            return asset
    return None


# -- downloading ---------------------------------------------------------


def download(
    url: str,
    dest: Path,
    sha256: str = "",
    size: int = 0,
    timeout: float = 60.0,
    max_bytes: int = MAX_DOWNLOAD_BYTES,
) -> Path:
    """Download ``url`` beside ``dest`` and return the temporary file.

    The caller moves the result into place.  The checksum is checked before
    anything is returned, so a damaged download can never be installed.
    """
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    handle_fd, temp_name = tempfile.mkstemp(
        prefix=".tether-download-", dir=str(dest.parent)
    )
    temp = Path(temp_name)
    hasher = hashlib.sha256()
    total = 0
    try:
        request = urllib.request.Request(
            url, headers={"User-Agent": "tether/" + VERSION}
        )
        with urllib.request.urlopen(request, timeout=timeout) as response:
            with os.fdopen(handle_fd, "wb") as handle:
                handle_fd = -1  # the file object owns it now
                while True:
                    chunk = response.read(CHUNK)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > max_bytes or (size and total > size):
                        raise UpdateError("That download is larger than expected.")
                    hasher.update(chunk)
                    handle.write(chunk)
                handle.flush()
                os.fsync(handle.fileno())
        if size and total != size:
            raise UpdateError("That download was incomplete. Try again.")
        if sha256 and hasher.hexdigest().lower() != sha256.lower():
            raise UpdateError("That download didn't match its checksum. Try again.")
        if os.name != "nt":
            os.chmod(temp, 0o755)
        return temp
    except UpdateError:
        _remove(temp)
        raise
    except (urllib.error.URLError, OSError, ValueError) as exc:
        _remove(temp)
        raise UpdateError("Couldn't download the update: %s" % exc)
    finally:
        if handle_fd >= 0:
            try:
                os.close(handle_fd)
            except OSError:
                pass


def download_asset(
    asset: Dict[str, object], dest: Path, timeout: float = 60.0
) -> Path:
    return download(
        str(asset["url"]),
        dest,
        sha256=str(asset.get("sha256") or ""),
        size=int(asset.get("size") or 0),
        timeout=timeout,
    )


def download_plugin(
    release: Dict[str, object], folder: Path, timeout: float = 30.0
) -> Optional[Path]:
    """The release's plugin template, or None when it isn't attached."""
    asset = find_asset(release, PLUGIN_ASSET)
    if asset is None:
        return None
    return download_asset(asset, Path(folder) / PLUGIN_ASSET, timeout=timeout)


def _remove(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


# -- installing ----------------------------------------------------------


def swap_binary(new_path: Path, target: Path) -> Optional[Path]:
    """Replace ``target`` with ``new_path``.

    Windows locks a running program, so the old one is renamed first and
    removed on the next launch.  Returns the path that still needs removing.
    """
    new_path, target = Path(new_path), Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    old: Optional[Path] = None
    if os.name == "nt":
        old = target.with_name(target.name + ".old")
        if old.exists():
            try:
                old.unlink()
            except OSError:
                raise UpdateError(
                    "An older update is still in the way. Restart, then try again."
                )
        if target.exists():
            os.replace(target, old)
    try:
        os.replace(new_path, target)
    except OSError:
        # Put the old build back rather than leaving no command at all.
        if old is not None and old.exists() and not target.exists():
            os.replace(old, target)
        raise
    if os.name != "nt":
        os.chmod(target, 0o755)
    return old


def cleanup_old_binary(target: Path) -> None:
    """Remove the previous build left behind by a Windows update."""
    if os.name != "nt":
        return
    old = Path(target).with_name(Path(target).name + ".old")
    try:
        old.unlink()
    except OSError:
        pass


def install_binary(release: Dict[str, object], target: Path) -> Path:
    """Download the build for this computer and put it at ``target``."""
    asset = pick_asset(release.get("assets") or [])
    if asset is None:
        raise UpdateError(
            "There is no Tether build for this computer. Download it from %s"
            % release.get("url", "")
        )
    temp = download_asset(asset, Path(target))
    try:
        swap_binary(temp, target)
    finally:
        _remove(temp)
    return Path(target)


def extract_source(archive: Path, dest: Path) -> Path:
    """Unpack only ``tether/`` and ``plugin/`` from a source archive.

    The GitHub tarball has a single top-level folder; the archive Tether
    publishes does not.  Both are accepted.  Paths outside those two folders
    are ignored, and links or ``..`` entries are refused.
    """
    dest = Path(dest)
    try:
        with tarfile.open(archive, "r:*") as tar:
            entries = []
            for member in tar.getmembers():
                name = member.name.replace("\\", "/")
                parts = [part for part in name.split("/") if part not in ("", ".")]
                if parts:
                    entries.append((member, parts))
            if not entries:
                raise UpdateError("That update archive is empty.")
            for member, parts in entries:
                if any(part == ".." for part in parts):
                    raise UpdateError("That update archive has an unsafe path.")
                if parts[0] not in ("tether", "plugin"):
                    # A GitHub tarball has one folder on top, named after the
                    # release.  Drop it, whatever it happens to be called.
                    parts = parts[1:]
                if not parts or parts[0] not in ("tether", "plugin"):
                    continue
                if member.issym() or member.islnk() or member.isdev():
                    continue
                target = dest.joinpath(*parts)
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                if not member.isfile():
                    continue
                source = tar.extractfile(member)
                if source is None:
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with source, open(target, "wb") as handle:
                    shutil.copyfileobj(source, handle)
    except (tarfile.TarError, OSError, EOFError) as exc:
        raise UpdateError("That update archive is damaged: %s" % exc)
    return dest


def source_version(folder: Path) -> str:
    """The ``VERSION`` in an unpacked source tree, or "" when it isn't there."""
    try:
        text = (Path(folder) / "tether" / "__init__.py").read_text(encoding="utf-8")
    except OSError:
        return ""
    match = re.search(r'^VERSION\s*=\s*"([^"]+)"', text, re.MULTILINE)
    return match.group(1) if match else ""


def swap_source(staging: Path, app_dir: Path) -> Path:
    """Replace ``app_dir/tether`` with ``staging/tether`` and keep the old one."""
    staging, app_dir = Path(staging), Path(app_dir)
    new = staging / "tether"
    if not new.is_dir():
        raise UpdateError("That update is missing Tether's code.")
    final = app_dir / "tether"
    old = app_dir / "tether.old"
    shutil.rmtree(old, ignore_errors=True)
    if final.exists():
        os.replace(final, old)
    try:
        os.replace(new, final)
    except OSError:
        if old.exists() and not final.exists():
            os.replace(old, final)
        raise
    plugin_folder = app_dir / "plugin"
    plugin_folder.mkdir(parents=True, exist_ok=True)
    source = staging / "plugin" / PLUGIN_ASSET
    if source.is_file():
        shutil.copy2(source, plugin_folder / PLUGIN_ASSET)
    return final


def install_source(release: Dict[str, object], app_dir: Path) -> Path:
    """Download and unpack the release source, then swap it into place.

    Returns the path of the new plugin template.
    """
    app_dir = Path(app_dir)
    app_dir.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".tether-source-", dir=str(app_dir)))
    try:
        asset = find_asset(release, SOURCE_ASSET)
        if asset is not None:
            archive = download_asset(asset, staging / SOURCE_ASSET, timeout=120.0)
        else:
            tag = str(release.get("tag") or "")
            url = "https://github.com/%s/archive/refs/tags/%s.tar.gz" % (REPO, tag)
            archive = download(url, staging / SOURCE_ASSET, timeout=120.0)
        extract_source(archive, staging)
        expected = clean_version(str(release.get("tag") or ""))
        found = source_version(staging)
        if found != expected:
            raise UpdateError(
                "That update is for %s, not %s." % (found or "another version", expected)
            )
        plugin = staging / "plugin" / PLUGIN_ASSET
        if not plugin.is_file():
            raise UpdateError("That update is missing the Studio plugin.")
        swap_source(staging, app_dir)
        return app_dir / "plugin" / PLUGIN_ASSET
    finally:
        shutil.rmtree(staging, ignore_errors=True)


# -- the update check ----------------------------------------------------


def check_cached(
    config: Dict[str, object],
    max_age: int = CHECK_INTERVAL,
    timeout: float = 2.0,
) -> str:
    """Return the newer version, checking GitHub at most once per ``max_age``.

    The answer is kept in ``config`` so a slow or offline network does not make
    every command wait.  A failed check keeps the previous answer.
    """
    now = int(time.time())
    try:
        checked = int(config.get("update_checked") or 0)
    except (TypeError, ValueError):
        checked = 0
    if checked and now - checked < max_age:
        return str(config.get("update_available") or "")
    release = latest_release(timeout=timeout)
    if release is None:
        return str(config.get("update_available") or "")
    config["update_checked"] = now
    tag = str(release.get("tag") or "")
    config["update_available"] = clean_version(tag) if is_newer(tag) else ""
    return str(config["update_available"])

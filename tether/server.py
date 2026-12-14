"""The local Tether server.

By default it listens on 127.0.0.1 only. It can also listen on the network,
but every request needs the shared access key, browser traffic is rejected,
and every file stays inside the sync folder.

Sync model
----------
Two-way sync is only safe when all three versions of a script are known: the
last version both sides agreed on ("base"), the file on disk, and the source
in Studio.  The plugin sends its whole set of scripts to ``/reconcile`` when
it connects; the server compares the three and answers with a plan instead of
letting whichever side spoke last win.

``base`` is saved next to the config, so restarting the server (or switching
projects and back) does not turn every script into a conflict.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import signal
import socket
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Set, Tuple
from urllib.parse import parse_qs, urlsplit

from . import VERSION
from .names import case_key, decode_name, encode_name, is_reserved
from .paths import (
    DEFAULT_PORT,
    LAN_HOST,
    LOCAL_HOST,
    data_dir,
    lock_file,
    log_file,
    pid_file,
    resolve_sync_path,
    save_config,
)

# The body has to fit one script plus its JSON envelope (and a batch of small
# scripts), so it is a little larger than the per-script limit.
MAX_CONTENT_BYTES = 5 * 1024 * 1024
MAX_BODY_BYTES = 8 * 1024 * 1024
MAX_FILES = 50_000
MAX_PAGE_FILES = 200
MAX_PAGE_BYTES = 400_000
MAX_BATCH_FILES = 500
MAX_PATH_LENGTH = 1024
MAX_EVENTS = 20_000
# Content is the bulk of an event, so the queue is capped by bytes too.
MAX_EVENT_BYTES = 32 * 1024 * 1024
# A slow or stuck client must not hold a thread forever.
REQUEST_TIMEOUT_SECONDS = 30
MAX_CONNECTIONS = 32
# A rename or delete that touches more than this many files is shown to the
# user before it happens, so a mistake cannot wipe a whole project.
BULK_DELETE_FILES = 20
# One Studio window syncs a folder at a time.  A session that has not been
# heard from for this long is treated as closed, so its replacement can sync.
SESSION_TIMEOUT = 45.0
BAD_NAME_CHARS = set('\\:*?"<>|')

LOGGER = logging.getLogger("tether")

# Loopback requests must never be handed to an http_proxy from the
# environment: a proxy cannot reach this computer's own server.
_LOOPBACK_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

# Longest first: ".server.lua" must win over ".lua".
SCRIPT_SUFFIXES: Tuple[Tuple[str, str], ...] = (
    (".server.lua", "server"),
    (".server.luau", "server"),
    (".client.lua", "client"),
    (".client.luau", "client"),
    (".lua", "module"),
    (".luau", "module"),
)


class InvalidPath(ValueError):
    """A path that is not a safe script path inside the sync folder."""


class TooManyFiles(ValueError):
    """The sync folder contains more files than Tether will handle."""


class NameClash(ValueError):
    """Two files would have the same name on Windows or macOS."""


# -- Script paths ------------------------------------------------------------


def script_info(name: str) -> Optional[Tuple[str, str]]:
    """Split a script file name into (stem, kind).  kind is server/client/module."""
    if not isinstance(name, str):
        return None
    lowered = name.lower()
    for suffix, kind in SCRIPT_SUFFIXES:
        if lowered.endswith(suffix) and len(name) > len(suffix):
            return name[: -len(suffix)], kind
    return None


def is_script_path(path: str) -> bool:
    return script_info(path.rsplit("/", 1)[-1]) is not None


def extension_for(kind: str, language: str = "lua") -> str:
    if kind == "server":
        return ".server." + language
    if kind == "client":
        return ".client." + language
    return "." + language


def logical_key(path: str) -> Optional[str]:
    """A key for a script that ignores which extension it uses.

    ``Main.server.lua`` and ``Main.server.luau`` are the same script, so a
    project written with Rojo's ``.luau`` files does not become a second set
    of scripts the first time Studio saves one.
    """
    if not isinstance(path, str) or "/" not in path:
        return None
    head, _, name = path.rpartition("/")
    info = script_info(name)
    if not info:
        return None
    stem, kind = info
    return "%s/%s|%s" % (head, stem, kind)


def key_of(path: str) -> Optional[str]:
    """The logical key used by state maps, tolerating a bare file name."""
    if "/" not in path:
        info = script_info(path)
        return "%s|%s" % (info[0], info[1]) if info else None
    return logical_key(path)


def content_hash(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def _encodable(value: str) -> bool:
    """True when ``value`` has real UTF-8 bytes.

    JSON can carry a lone surrogate.  Python can hold one in a string, but it
    cannot be written to a file or encoded into a response, so the HTTP
    endpoints refuse it rather than failing later with a 500.
    """
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _split_relative(path: str) -> List[str]:
    if not isinstance(path, str) or not path or "\x00" in path:
        raise InvalidPath("That name can't be synced.")
    if len(path) > MAX_PATH_LENGTH:
        raise InvalidPath("That name is too long.")
    if path.startswith("/") or path.startswith("\\"):
        raise InvalidPath("Absolute paths aren't allowed.")
    if re.match(r"^[A-Za-z]:", path):
        raise InvalidPath("Drive letters aren't allowed.")
    parts = path.split("/")
    for part in parts:
        if part in ("", ".", ".."):
            raise InvalidPath("That path isn't allowed.")
        if any(char in BAD_NAME_CHARS or char in "/" for char in part):
            raise InvalidPath("That name contains an unsupported character.")
        if part != part.rstrip(" ."):
            raise InvalidPath("That name contains an unsupported character.")
        if any(ord(char) < 0x20 or ord(char) == 0x7F for char in part):
            raise InvalidPath("That name contains an unsupported character.")
        # JSON can carry lone surrogates.  They are not real characters, cannot
        # be written as UTF-8, and Path.resolve() would fail on them.
        if any(0xD800 <= ord(char) <= 0xDFFF for char in part):
            raise InvalidPath("That name contains an unsupported character.")
        if is_reserved(part):
            raise InvalidPath("That name is reserved on Windows.")
    if not is_script_path(parts[-1]):
        raise InvalidPath("Only .lua and .luau files are synced.")
    return parts


def safe_path(root: Path, relative: str) -> Tuple[str, Path]:
    """Validate a relative path and return (normalised, resolved) paths.

    Symlinks are resolved, so a link that points outside the sync folder is
    rejected even though the path itself looks harmless.
    """
    parts = _split_relative(relative)
    normalised = "/".join(parts)
    resolved_root = root.resolve()
    candidate = resolved_root.joinpath(*parts).resolve()
    try:
        candidate.relative_to(resolved_root)
    except ValueError as exc:
        raise InvalidPath("That path isn't allowed.") from exc
    if candidate == resolved_root:
        raise InvalidPath("That path isn't allowed.")
    return normalised, candidate


# -- Old names ---------------------------------------------------------------


def _legacy_segment(segment: str) -> str:
    """Undo the escape, then apply the old lossy sanitizer.

    Before encodable names, Tether replaced ``/\\:*?"<>|`` with ``_``.  This
    lets the first connect after an upgrade recognise the old file and rename
    it instead of creating a second copy of the same script.
    """
    match = re.match(r"^(.*) \(([A-Za-z0-9_]+)\)$", segment)
    if match:
        body, suffix = match.group(1), " (%s)" % match.group(2)
    else:
        body, suffix = segment, ""
    decoded = decode_name(body)
    if decoded is not None:
        body = decoded
    return re.sub(r'[/\\:*?"<>|]', "_", body) + suffix


def legacy_key(path: str) -> Optional[str]:
    info = script_info(path.rsplit("/", 1)[-1])
    if not info:
        return None
    stem, kind = info
    head = path.rsplit("/", 1)[0] if "/" in path else ""
    head = "/".join(_legacy_segment(part) for part in head.split("/") if part)
    stem = _legacy_segment(stem)
    return ("%s/%s|%s" % (head, stem, kind)) if head else ("%s|%s" % (stem, kind))


# -- The sync folder ---------------------------------------------------------


class SyncFolder:
    """All reads and writes to the folder the user chose to sync."""

    def __init__(self, root: Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self._index_lock = threading.Lock()
        # Serialise the check-then-write steps, so two threads cannot both
        # decide a name is free and then write over each other.
        self._write_lock = threading.Lock()
        self._case_index: Dict[str, str] = {}
        self._clash: Optional[Tuple[str, str]] = None
        self.refresh_index()

    # -- index of names, so Windows/macOS can't silently merge two files --
    def refresh_index(self) -> None:
        self._set_index(self._walk())

    def _set_index(self, paths: Iterable[str]) -> None:
        """Rebuild the case index from the paths that were just listed."""
        index: Dict[str, str] = {}
        clash: Optional[Tuple[str, str]] = None
        for path in paths:
            folded = case_key(path)
            if folded in index and index[folded] != path:
                clash = (index[folded], path)
                break
            index[folded] = path
        with self._index_lock:
            self._case_index = index
            self._clash = clash

    def _check_clash(self) -> None:
        if self._clash is not None:
            first, second = self._clash
            raise NameClash(
                "These two files would overwrite each other: %s and %s"
                % (first, second)
            )

    def _note_path(self, path: str) -> None:
        with self._index_lock:
            self._case_index[case_key(path)] = path

    def _forget_path(self, path: str) -> None:
        with self._index_lock:
            self._case_index.pop(case_key(path), None)

    def _ensure_free(self, normalised: str, resolved: Path) -> None:
        folded = case_key(normalised)
        with self._index_lock:
            existing = self._case_index.get(folded)
        if existing is None:
            # A file may have been added by another program since the index
            # was last built.  Rebuild it once before trusting that the name
            # is free, so two names cannot quietly merge on Windows or macOS.
            self.refresh_index()
            with self._index_lock:
                existing = self._case_index.get(folded)
        if existing is not None and existing != normalised:
            raise NameClash(
                "%s already exists as %s; names may differ only in upper/lower case"
                % (normalised, existing)
            )
        if resolved.exists() and resolved.is_dir():
            raise InvalidPath("A folder is using that name.")

    # -- reading --
    def list_files(self) -> List[Dict[str, str]]:
        paths = sorted(self._walk())
        # Rebuild the index from this very listing.  The watcher runs once a
        # second, so a case-only collision added just before a reconcile would
        # otherwise be missing from the cached index and both files would sync.
        self._set_index(paths)
        self._check_clash()
        if len(paths) > MAX_FILES:
            raise TooManyFiles("Too many files.")
        found: List[Dict[str, str]] = []
        for path in paths:
            try:
                normalised, resolved = safe_path(self.root, path)
                content = resolved.read_text(encoding="utf-8")
            except (InvalidPath, OSError, UnicodeError):
                continue
            found.append({"path": normalised, "content": content})
            if len(found) > MAX_FILES:
                raise TooManyFiles("Too many files.")
        found.sort(key=lambda item: item["path"])
        return found

    def list_page(self, offset: int, limit: int, max_bytes: int):
        """One page of files: (files, next offset or None, total)."""
        paths = sorted(self._walk())
        self._set_index(paths)
        self._check_clash()
        if len(paths) > MAX_FILES:
            raise TooManyFiles("Too many files.")
        total = len(paths)
        files: List[Dict[str, str]] = []
        used = 0
        index = max(0, offset)
        while index < total and len(files) < limit:
            try:
                normalised, resolved = safe_path(self.root, paths[index])
                content = resolved.read_text(encoding="utf-8")
            except (InvalidPath, OSError, UnicodeError):
                index += 1
                continue
            if files and used + len(content) > max_bytes:
                break
            files.append({"path": normalised, "content": content})
            used += len(content)
            index += 1
        return files, (index if index < total else None), total

    def read(self, relative: str) -> str:
        _, resolved = safe_path(self.root, relative)
        return resolved.read_text(encoding="utf-8")

    def mtime(self, relative: str) -> int:
        _, resolved = safe_path(self.root, relative)
        return resolved.stat().st_mtime_ns

    # -- writing --
    def write_checked(self, relative: str, content: str) -> Tuple[str, Path, bool]:
        """Write a script. The last value says whether the file really changed."""
        with self._write_lock:
            return self._write_checked_locked(relative, content)

    def _write_checked_locked(
        self, relative: str, content: str
    ) -> Tuple[str, Path, bool]:
        self._check_clash()
        normalised, resolved = safe_path(self.root, relative)
        if not isinstance(content, str):
            raise InvalidPath("That content isn't valid.")
        try:
            encoded = content.encode("utf-8")
        except UnicodeEncodeError as exc:
            # JSON can carry a lone surrogate (for example "\ud800"), which
            # cannot be written as UTF-8.  Treat it as bad input, not a crash.
            raise InvalidPath("That content isn't valid.") from exc
        if len(encoded) > MAX_CONTENT_BYTES:
            raise TooManyFiles("That script is too large.")
        self._ensure_free(normalised, resolved)
        try:
            if resolved.is_file() and resolved.stat().st_size == len(encoded):
                if resolved.read_bytes() == encoded:
                    self._note_path(normalised)
                    return normalised, resolved, False  # already identical
        except OSError:
            pass
        resolved.parent.mkdir(parents=True, exist_ok=True)
        # Write beside the target, then rename, so a reader never sees half a file.
        fd, temp_name = tempfile.mkstemp(
            prefix=".tether-", suffix=".tmp", dir=str(resolved.parent)
        )
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(encoded)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_name, resolved)
        except BaseException:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
            raise
        self._note_path(normalised)
        return normalised, resolved, True

    def write(self, relative: str, content: str) -> Tuple[str, Path]:
        normalised, resolved, _ = self.write_checked(relative, content)
        return normalised, resolved

    def rename(self, old: str, new: str) -> Optional[Tuple[str, str, Path]]:
        """Rename a script file. Never overwrites and never leaves the folder."""
        with self._write_lock:
            return self._rename_locked(old, new)

    def _rename_locked(self, old: str, new: str) -> Optional[Tuple[str, str, Path]]:
        self._check_clash()
        old_name, old_path = safe_path(self.root, old)
        new_name, new_path = safe_path(self.root, new)
        if old_name == new_name or not old_path.is_file():
            return None
        # A name that only changes case is a rename, not a collision.
        same_letters = case_key(old_name) == case_key(new_name)
        destination_exists = new_path.exists()
        same_file = False
        if destination_exists:
            try:
                same_file = old_path.samefile(new_path)
            except OSError:
                same_file = False
        if same_letters:
            # On Windows and macOS the two names are the same file.  On a
            # case-sensitive file system they can be two different files, and
            # this rename must never overwrite the other one.
            if destination_exists and not same_file:
                return None
        else:
            self._ensure_free(new_name, new_path)
            if destination_exists:
                return None
        new_path.parent.mkdir(parents=True, exist_ok=True)
        if same_letters and old_name != new_name and destination_exists:
            # Windows and macOS treat the two names as the same file; go
            # through a temporary name so the case really changes.
            temporary = old_path.with_name(old_path.name + ".tether-case")
            try:
                os.rename(old_path, temporary)
                os.rename(temporary, new_path)
            except OSError:
                try:
                    os.rename(temporary, old_path)
                except OSError:
                    pass
                return None
        else:
            os.rename(old_path, new_path)
        self._forget_path(old_name)
        self._note_path(new_name)
        self._prune(old_path.parent)
        return old_name, new_name, new_path

    def delete(self, relative: str) -> bool:
        """Remove a script file.  Returns True when something was removed."""
        with self._write_lock:
            return self._delete_locked(relative)

    def _delete_locked(self, relative: str) -> bool:
        self._check_clash()
        normalised, resolved = safe_path(self.root, relative)
        try:
            if not resolved.is_file():
                return False
            resolved.unlink()
        except OSError:
            return False
        self._forget_path(normalised)
        self._prune(resolved.parent)
        return True

    def _prune(self, folder: Path) -> None:
        """Remove folders left empty by a move or a delete.

        Only a folder that is completely empty goes, so anything else the user
        keeps next to their scripts stays where it is.
        """
        try:
            root = self.root.resolve()
            current = Path(folder).resolve()
        except OSError:
            return
        while current != root:
            try:
                current.relative_to(root)
            except ValueError:
                return  # outside the sync folder; leave it alone
            try:
                current.rmdir()  # fails unless the folder is really empty
            except OSError:
                return
            current = current.parent

    def snapshot(self) -> Dict[str, int]:
        result: Dict[str, int] = {}
        for path in self._walk():
            try:
                normalised, resolved = safe_path(self.root, path)
                result[normalised] = resolved.stat().st_mtime_ns
            except (InvalidPath, OSError):
                continue
        return result

    def _walk(self):
        for dirpath, dirnames, filenames in os.walk(self.root, followlinks=False):
            dirnames[:] = sorted(name for name in dirnames if not name.startswith(".tether-"))
            for name in sorted(filenames):
                if script_info(name) is not None:
                    full = Path(dirpath) / name
                    try:
                        relative = full.relative_to(self.root).as_posix()
                        # os.walk decodes an unreadable byte as a surrogate
                        # escape.  Such a name cannot be UTF-8 JSON, so leave
                        # it out instead of letting every response fail.
                        relative.encode("utf-8")
                    except (ValueError, UnicodeEncodeError):
                        continue
                    yield relative


# -- Shared state ------------------------------------------------------------


def _place_number(place_id: object) -> int:
    if isinstance(place_id, bool):
        return 0
    if isinstance(place_id, int):
        return place_id
    if isinstance(place_id, str):
        try:
            return int(place_id.strip())
        except ValueError:
            return 0
    return 0


def _place_name(place_name: object) -> str:
    return place_name.strip() if isinstance(place_name, str) else ""


def _normalise_place(place: object) -> Optional[Dict[str, object]]:
    """A place as ``{"id": int, "name": str}``, or None when it names nothing."""
    if not isinstance(place, dict):
        return None
    number = _place_number(place.get("id"))
    name = _place_name(place.get("name"))
    if number <= 0 and not name:
        return None
    return {"id": number if number > 0 else 0, "name": name}


def _places_match(stored: Dict[str, object], current: Dict[str, object]) -> bool:
    """Same place?  Ids when both sides have one, otherwise names."""
    if int(stored.get("id") or 0) > 0 and int(current.get("id") or 0) > 0:
        return int(stored["id"]) == int(current["id"])
    stored_name = _place_name(stored.get("name"))
    current_name = _place_name(current.get("name"))
    if stored_name and current_name:
        return stored_name == current_name
    # One side cannot be compared with the other; do not prompt on a guess.
    return True


class TetherApp:
    """Shared state for the HTTP handlers and the disk watcher."""

    def __init__(
        self,
        folder: SyncFolder,
        token: str,
        version: str = VERSION,
        state_dir: Optional[Path] = None,
    ):
        self.folder = folder
        self.token = token
        self.version = version
        self.port = DEFAULT_PORT
        # True when listening on the network. Host names can't be checked then,
        # so the access key is the only gate.
        self.allow_any_host = False
        # Shown in the plugin's window.
        self.project = ""
        self.folder_label = ""
        # The newest release GitHub reported, for the plugin's update notice.
        self.latest_version = ""
        self.lock = threading.Lock()
        self.snapshot: Dict[str, int] = folder.snapshot()
        self.self_writes: Dict[str, str] = {}
        self.disk_hashes: Dict[str, str] = {}
        # key -> content hash of the last version both sides agreed on
        self.base: Dict[str, str] = {}
        # Which file each logical script lives in on disk.
        self.disk_paths: Dict[str, str] = {}
        # What the plugin sent last, so a conflict can be resolved without
        # uploading everything again.
        self.studio_paths: Dict[str, str] = {}
        self.studio_contents: Dict[str, str] = {}
        self.studio_complete = False
        self.conflicts: Dict[str, Dict[str, Optional[Dict[str, str]]]] = {}
        # Scripts the plugin told Studio about, but Studio has not confirmed
        # yet.  Until it does, a missing Studio script is a lost response, not
        # a deletion, so it is sent again instead of removing the disk file.
        self.pending_studio: Dict[str, str] = {}
        # Scripts the user moved out of the synced services.  Their disk files
        # stay put and are not sent to Studio or deleted until they come back.
        self.excluded: Set[str] = set()
        # revisioned disk -> Studio events, kept until the plugin acknowledges
        self.events: List[Dict[str, object]] = []
        self.event_bytes = 0
        self.revision = 0
        self.floor = 0
        # A new value on every start, so the plugin can tell a restarted server
        # from a slow one and compare the whole project again.
        self.epoch = secrets.token_hex(8)
        # The place this folder was last synced with, saved beside ``base``
        # so restarting the server does not forget it.  A different place
        # is asked about, never silently synced into this folder.
        self.place: Optional[Dict[str, object]] = None
        # The Studio window currently syncing (see claim_session).
        self.client_session = ""
        self.client_seen = 0.0
        # Incremented on every Studio write, so the watcher can tell that a
        # file changed while it was being read.
        self.write_generation = 0
        self.stopping = threading.Event()
        self._state_dir = Path(state_dir) if state_dir else None
        self._base_dirty = False
        self._last_save = 0.0
        self._load_base()
        self._prime_disk()

    def claim_session(self, session_id: object, takeover: bool = False) -> bool:
        """One Studio window at a time; True when this request may proceed.

        A request with no session id (an older plugin, or the command line)
        is always allowed and does not disturb the active session.  The
        active session stops being active after SESSION_TIMEOUT of silence,
        or at once when another window explicitly takes over.
        """
        if not isinstance(session_id, str) or not session_id:
            return True
        now = time.monotonic()
        with self.lock:
            if not self.client_session or self.client_session == session_id:
                self.client_session = session_id
                self.client_seen = now
                return True
            if takeover or now - self.client_seen > SESSION_TIMEOUT:
                self.client_session = session_id
                self.client_seen = now
                LOGGER.info("Another Studio window took over syncing")
                return True
            return False

    def backup_now(self) -> Dict[str, object]:
        """Zip the active project's scripts, the same as ``tether backup``."""
        from . import backup

        label = self.project or self.folder.root.name or "default"
        # Hold the lock so the zip is one consistent snapshot, not a mix
        # of before-and-after a sync write.
        with self.lock:
            target, count = backup.create_backup(label, self.folder.root)
        if count:
            LOGGER.info("Backup: %s (%d scripts)", target.name, count)
        return {
            "ok": count > 0,
            "project": label,
            "files": count,
            "file": target.name if count else "",
        }

    def check_for_update(self) -> None:
        """Ask GitHub once whether a newer release exists. Best effort."""
        try:
            from . import updater

            if not updater.configured():
                return
            release = updater.latest_release(timeout=3.0)
            if release is None:
                return
            tag = str(release.get("tag") or "")
            if updater.is_newer(tag):
                self.latest_version = updater.clean_version(tag)
        except Exception:
            LOGGER.debug("Could not check for updates", exc_info=True)

    # -- saved base ------------------------------------------------------
    def _base_path(self) -> Optional[Path]:
        if self._state_dir is None:
            return None
        digest = hashlib.sha256(str(self.folder.root.resolve()).encode("utf-8")).hexdigest()
        return self._state_dir / (digest[:32] + ".json")

    def _load_base(self) -> None:
        target = self._base_path()
        if target is None:
            return
        try:
            raw = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(raw, dict) or raw.get("folder") != str(self.folder.root.resolve()):
            return
        saved = raw.get("base")
        if isinstance(saved, dict):
            self.base = {
                str(key): str(value)
                for key, value in saved.items()
                if isinstance(key, str) and isinstance(value, str)
            }
        excluded = raw.get("excluded")
        if isinstance(excluded, list):
            self.excluded = {str(key) for key in excluded if isinstance(key, str)}
        self.place = _normalise_place(raw.get("place"))

    def save_base(self, force: bool = False) -> None:
        target = self._base_path()
        if target is None:
            return
        now = time.time()
        with self.lock:
            if not self._base_dirty:
                return
            if not force and now - self._last_save < 5:
                return
            payload = {
                "folder": str(self.folder.root.resolve()),
                "base": dict(self.base),
                "excluded": sorted(self.excluded),
                "place": self.place,
            }
        temp_name: Optional[str] = None
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            fd, temp_name = tempfile.mkstemp(
                prefix=".tether-", suffix=".tmp", dir=str(target.parent)
            )
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_name, target)
            temp_name = None
        except OSError:
            LOGGER.debug("Could not save the sync state", exc_info=True)
            if temp_name is not None:
                try:
                    os.unlink(temp_name)
                except OSError:
                    pass
            return
        # Only clear the flag once the write really happened, and only if no
        # change landed while it was being written.
        with self.lock:
            self._last_save = time.time()
            if (
                self.base == payload["base"]
                and self.excluded == set(payload["excluded"])
                and self.place == payload["place"]
            ):
                self._base_dirty = False

    def _set_base(self, key: Optional[str], content: Optional[str]) -> None:
        if not key:
            return
        with self.lock:
            if content is None:
                self.base.pop(key, None)
            else:
                self.base[key] = content_hash(content)
            self._base_dirty = True

    def _prime_disk(self) -> None:
        """Remember which file holds each script, and its content hash."""
        for path in self.folder._walk():
            key = key_of(path)
            if not key:
                continue
            try:
                content = self.folder.read(path)
            except (InvalidPath, OSError, UnicodeError):
                continue
            with self.lock:
                self.disk_paths[key] = path
                self.disk_hashes[path] = content_hash(content)

    # -- events ----------------------------------------------------------
    def _emit(self, event: Dict[str, object]) -> None:
        with self.lock:
            self.revision += 1
            event["revision"] = self.revision
            self.events.append(event)
            self.event_bytes += len(str(event.get("content") or ""))
            while self.events and (
                len(self.events) > MAX_EVENTS or self.event_bytes > MAX_EVENT_BYTES
            ):
                old = self.events.pop(0)
                self.event_bytes -= len(str(old.get("content") or ""))
                self.floor = max(self.floor, int(old["revision"]))
        kind = event.get("kind")
        if kind == "delete":
            LOGGER.info("Removed a script")
            LOGGER.debug("disk -> Studio: deleted %s", event.get("path"))
        else:
            LOGGER.info("Synced a script")
            LOGGER.debug("disk -> Studio: %s", event.get("to") or event.get("path"))

    def _drop_events_for(self, keys: Iterable[Optional[str]]) -> None:
        wanted = {key for key in keys if key}
        if not wanted:
            return
        with self.lock:
            kept = []
            for event in self.events:
                if event.get("key") in wanted or event.get("fromKey") in wanted:
                    self.event_bytes -= len(str(event.get("content") or ""))
                else:
                    kept.append(event)
            self.events = kept

    # -- requests ---------------------------------------------------------
    def list_files(self) -> List[Dict[str, str]]:
        return self.folder.list_files()

    def _record_write(self, normalised: str, resolved: Path, content: str) -> None:
        key = key_of(normalised)
        try:
            mtime = resolved.stat().st_mtime_ns
        except OSError:
            mtime = 0
        digest = content_hash(content)
        with self.lock:
            self.write_generation += 1
            self.snapshot[normalised] = mtime
            self.self_writes[normalised] = content
            self.disk_hashes[normalised] = digest
            if key:
                self.disk_paths[key] = normalised
                # Both sides agreed on this content the moment it was saved.
                self.base[key] = digest
                self._base_dirty = True
                self.studio_paths[key] = normalised
                self.studio_contents[key] = content
                self.pending_studio.pop(key, None)
                self.excluded.discard(key)
        # A Studio write wins over anything the watcher queued earlier.
        self._drop_events_for([key])
        self.folder.refresh_index()

    def _disk_target(self, relative: str) -> str:
        """The file this script already lives in when its extension differs.

        Studio always calls a Script ``Foo.server.lua``.  A project written
        with ``Foo.server.luau`` must keep its own file, or the folder would
        slowly fill with two copies of every script.
        """
        key = key_of(relative)
        if not key:
            return relative
        with self.lock:
            known = self.disk_paths.get(key)
        if not known or known == relative:
            return relative
        try:
            self.folder.read(known)
        except (InvalidPath, OSError, UnicodeError):
            return relative
        return known

    def _hold_studio_edit(
        self, key: Optional[str], studio_path: str, disk_path: str, content: str
    ) -> bool:
        """Keep a Studio edit for Review instead of writing it to disk.

        An existing Review item is updated.  A new one is created when the file
        on disk no longer matches the last agreed content, so an edit the
        watcher has not seen yet cannot be silently replaced by Studio.
        """
        if not key:
            return False
        studio_entry = {
            "path": studio_path,
            "content": content,
            "hash": content_hash(content),
        }
        try:
            current = self.folder.read(disk_path)
        except (InvalidPath, OSError, UnicodeError):
            current = None
        with self.lock:
            pair = self.conflicts.get(key)
            if pair is not None:
                pair["studio"] = studio_entry
                self.studio_paths[key] = studio_path
                self.studio_contents[key] = content
                self.pending_studio.pop(key, None)
                return True
            base_hash = self.base.get(key)
            if current is None:
                if base_hash is None:
                    return False  # a new script: write it normally
                disk_entry = None
            else:
                if current == content:
                    return False  # already identical, nothing to decide
                disk_entry = {
                    "path": disk_path,
                    "content": current,
                    "hash": content_hash(current),
                }
                if base_hash is None:
                    # Nothing has been agreed yet; this Studio write is the
                    # newer of the two, so let it replace the queued disk copy.
                    return False
                if disk_entry["hash"] == base_hash:
                    return False  # only Studio changed
            self.conflicts[key] = {
                "disk": disk_entry,
                "studio": studio_entry,
            }
            self.studio_paths[key] = studio_path
            self.studio_contents[key] = content
            self.pending_studio.pop(key, None)
        return True

    def write_file(self, relative: str, content: str) -> str:
        try:
            content.encode("utf-8")
        except UnicodeEncodeError as exc:
            # JSON can carry a lone surrogate, which cannot be written as UTF-8.
            raise InvalidPath("That content isn't valid.") from exc
        target = self._disk_target(relative)
        if self._hold_studio_edit(key_of(target), relative, target, content):
            return relative
        normalised, resolved, changed = self.folder.write_checked(target, content)
        self._record_write(normalised, resolved, content)
        if changed:
            LOGGER.info("Synced a script")
            LOGGER.debug("Studio -> disk: %s", normalised)
        return normalised

    def write_files(self, items) -> Tuple[int, List[Dict[str, str]], List[Dict[str, str]]]:
        """Write many scripts at once.

        Returns (how many really changed, per-file errors, path routes).  A bad
        entry is reported instead of being dropped silently.
        """
        changed_count = 0
        failures: List[Dict[str, str]] = []
        routes: List[Dict[str, str]] = []
        for relative, content in items:
            try:
                content.encode("utf-8")
            except UnicodeEncodeError:
                failures.append({
                    "path": relative,
                    "error": "That content isn't valid.",
                })
                continue
            target = self._disk_target(relative)
            if self._hold_studio_edit(key_of(target), relative, target, content):
                continue
            try:
                normalised, resolved, changed = self.folder.write_checked(target, content)
            except (InvalidPath, TooManyFiles, NameClash, OSError) as exc:
                failures.append({"path": relative, "error": str(exc)})
                continue
            if normalised != relative:
                routes.append({"from": relative, "to": normalised})
            self._record_write(normalised, resolved, content)
            if changed:
                changed_count += 1
        if changed_count:
            LOGGER.info(
                "Synced %d %s", changed_count, "script" if changed_count == 1 else "scripts"
            )
        return changed_count, failures, routes

    def _pair_renames(self, disk, studio, base, skip_keys):
        """Pair a script that vanished on one side with a new one on the other.

        A rename made while Tether was off looks like one deletion and one new
        script.  When the content is identical and exactly one pairing fits, it
        is a move, and treating it as one keeps the script's identity instead
        of deleting it and making a copy.

        Returns (renames on disk, renames for Studio).  Each entry is
        (old key, new key).
        """
        gone: Dict[str, str] = {}  # old key -> the side that still has it
        for key, digest in base.items():
            if key in skip_keys:
                continue
            d, s = disk.get(key), studio.get(key)
            if d is not None and s is None and d["hash"] == digest:
                gone[key] = "disk"
            elif s is not None and d is None and s["hash"] == digest:
                gone[key] = "studio"
        if not gone:
            return [], []

        # A key Tether has never seen, present on exactly one side.
        fresh: Dict[str, str] = {}
        hashes: Dict[str, str] = {}
        for key, entry in disk.items():
            if key not in base and key not in studio and key not in skip_keys:
                fresh[key] = "disk"
                hashes[key] = entry["hash"]
        for key, entry in studio.items():
            if key not in base and key not in disk and key not in skip_keys:
                fresh[key] = "studio"
                hashes[key] = entry["hash"]

        old_by_hash: Dict[str, List[str]] = {}
        for key in gone:
            old_by_hash.setdefault(base[key], []).append(key)
        new_by_hash: Dict[Tuple[str, str], List[str]] = {}
        for key, where in fresh.items():
            new_by_hash.setdefault((hashes[key], where), []).append(key)

        file_renames: List[Tuple[str, str]] = []
        studio_renames: List[Tuple[str, str]] = []
        used = set()
        for old_key, where in sorted(gone.items()):
            digest = base[old_key]
            if len(old_by_hash[digest]) != 1:
                continue  # two scripts with the same code: too ambiguous to guess
            other = "studio" if where == "disk" else "disk"
            candidates = [
                key for key in new_by_hash.get((digest, other), []) if key not in used
            ]
            if len(candidates) != 1:
                continue
            used.add(candidates[0])
            if where == "disk":
                file_renames.append((old_key, candidates[0]))
            else:
                studio_renames.append((old_key, candidates[0]))
        return file_renames, studio_renames

    def _rename_one(self, old: str, new: str) -> bool:
        info = script_info(new.rsplit("/", 1)[-1])
        if not info:
            raise InvalidPath("Only .lua and .luau files are synced.")
        stem, kind = info
        head = new.rsplit("/", 1)[0] if "/" in new else ""
        old_key = key_of(old)
        # Studio always names a Script ".server.lua", but a project written
        # with .luau files should keep .luau when it is renamed.
        target = old
        with self.lock:
            disk = self.disk_paths.get(old_key or "", "")
            conflict = self.conflicts.pop(old_key, None) if old_key else None
        if disk:
            try:
                self.folder.read(disk)
                target = disk
            except (InvalidPath, OSError, UnicodeError):
                pass
        language = "luau" if target.lower().endswith(".luau") else "lua"
        if new.lower().endswith(".luau"):
            language = "luau"
        destination = (head + "/" if head else "") + stem + extension_for(kind, language)
        result = self.folder.rename(target, destination)
        if result is None:
            if conflict is not None and old_key:
                with self.lock:
                    self.conflicts[old_key] = conflict
            raise InvalidPath("A file with that name already exists.")
        old_name, new_name, new_path = result
        try:
            mtime = new_path.stat().st_mtime_ns
        except OSError:
            mtime = 0
        old_key, new_key = key_of(old_name), key_of(new_name)
        with self.lock:
            self.snapshot.pop(old_name, None)
            self.snapshot[new_name] = mtime
            self.self_writes.pop(old_name, None)
            if old_key:
                self.disk_paths.pop(old_key, None)
                self.disk_hashes.pop(old_name, None)
                self.studio_paths.pop(old_key, None)
                self.studio_contents.pop(old_key, None)
                self.pending_studio.pop(old_key, None)
                self.excluded.discard(old_key)
            if new_key:
                self.disk_paths[new_key] = new_name
                self.studio_paths[new_key] = new_name
                self.pending_studio.pop(new_key, None)
                self.excluded.discard(new_key)
        try:
            content = self.folder.read(new_name)
        except (InvalidPath, OSError, UnicodeError):
            content = None
        with self.lock:
            if content is not None:
                self.disk_hashes[new_name] = content_hash(content)
                if new_key and conflict is None:
                    self.base[new_key] = self.disk_hashes[new_name]
            if old_key:
                self.base.pop(old_key, None)
            if conflict is not None and new_key:
                # Keep the Review item, under the script's new name.
                if content is not None:
                    conflict["disk"] = {
                        "path": new_name,
                        "content": content,
                        "hash": content_hash(content),
                    }
                if conflict.get("studio") is not None:
                    conflict["studio"]["path"] = new_name
                self.conflicts[new_key] = conflict
                self.base.pop(new_key, None)
            self._base_dirty = True
        self._drop_events_for([old_key, new_key])
        self.folder.refresh_index()
        return True

    def rename_files(self, pairs) -> Tuple[int, List[Dict[str, str]]]:
        """Rename scripts for the new file naming.

        Returns (how many were renamed, per-file errors).
        """
        renamed = 0
        failures: List[Dict[str, str]] = []
        for old, new in pairs:
            try:
                if self._rename_one(old, new):
                    renamed += 1
            except (InvalidPath, NameClash, OSError) as exc:
                failures.append({"path": old, "error": str(exc)})
        if renamed:
            LOGGER.info("Renamed %d %s", renamed, "script" if renamed == 1 else "scripts")
        return renamed, failures

    def delete_files(self, paths) -> Tuple[int, List[Dict[str, str]]]:
        """Delete script files the user deleted in Studio."""
        deleted = 0
        failures: List[Dict[str, str]] = []
        for raw in paths:
            try:
                normalised, _ = safe_path(self.folder.root, raw)
            except InvalidPath as exc:
                failures.append({"path": raw, "error": str(exc)})
                continue
            # Studio names the script ".lua"; the file may be ".luau".
            target = self._disk_target(normalised)
            key = key_of(target)
            held = False
            if key:
                with self.lock:
                    pair = self.conflicts.get(key)
                    if pair is not None:
                        # The user deleted Studio's side; keep the disk file
                        # and let Review settle the conflict.
                        pair["studio"] = None
                        self.studio_paths.pop(key, None)
                        self.studio_contents.pop(key, None)
                        self.pending_studio.pop(key, None)
                        held = True
                    elif key in self.excluded:
                        self.excluded.discard(key)
                        held = True
            if held:
                continue
            if not self.folder.delete(target):
                failures.append({"path": raw, "error": "That file no longer exists."})
                continue
            normalised = target
            with self.lock:
                self.snapshot.pop(normalised, None)
                self.self_writes.pop(normalised, None)
                self.disk_hashes.pop(normalised, None)
                if key:
                    self.base.pop(key, None)
                    self.disk_paths.pop(key, None)
                    self.studio_paths.pop(key, None)
                    self.studio_contents.pop(key, None)
                    self.pending_studio.pop(key, None)
                self._base_dirty = True
            self._drop_events_for([key])
            deleted += 1
        if deleted:
            LOGGER.info("Removed %d %s", deleted, "script" if deleted == 1 else "scripts")
        return deleted, failures

    def changes_since(self, since: int) -> Dict[str, object]:
        """A page of disk -> Studio events, without losing any of them."""
        with self.lock:
            if since > self.revision:
                # The plugin has seen a newer server than this one (it was
                # restarted).  Its number is meaningless here; compare again.
                return {
                    "revision": self.revision,
                    "epoch": self.epoch,
                    "reset": True,
                    "changes": [],
                }
            if since < self.floor:
                # The plugin was away long enough that the oldest change fell
                # out of the queue; it has to compare the whole project again.
                return {
                    "revision": self.revision,
                    "epoch": self.epoch,
                    "reset": True,
                    "changes": [],
                }
            page: List[Dict[str, object]] = []
            used = 0
            for event in self.events:
                if int(event["revision"]) <= since:
                    continue
                size = len(str(event.get("content") or ""))
                if page and (len(page) >= MAX_PAGE_FILES or used + size > MAX_PAGE_BYTES):
                    break
                page.append(event)
                used += size
            revision = int(page[-1]["revision"]) if page else since
            return {
                "revision": revision,
                "epoch": self.epoch,
                "reset": False,
                "changes": page,
            }

    def take_changes(
        self, limit: int = MAX_PAGE_FILES, max_bytes: int = MAX_PAGE_BYTES
    ) -> List[Dict[str, str]]:
        """Older callers get a page of writes and forget them.

        The plugin itself uses :meth:`changes_since` and acknowledges what it
        applied; this shape is kept for tests and for a plugin from an earlier
        release.
        """
        with self.lock:
            since = self.floor
        page = self.changes_since(since)["changes"]
        changes: List[Dict[str, str]] = []
        used = 0
        revision = since
        for event in page:
            if event.get("kind") != "write":
                continue
            size = len(str(event.get("content") or ""))
            if changes and (len(changes) >= limit or used + size > max_bytes):
                break
            changes.append({"path": event["path"], "content": event["content"]})
            used += size
            revision = int(event["revision"])
        if revision > since:
            self.acknowledge(revision)
        return changes

    def legacy_take_changes(self) -> List[Dict[str, str]]:
        """The old /changes shape, for a plugin from an earlier version."""
        with self.lock:
            changes = [
                {"path": event["path"], "content": event["content"]}
                for event in self.events
                if event.get("kind") == "write"
            ]
            self.events = []
            self.event_bytes = 0
            self.floor = self.revision
        return changes

    def acknowledge(self, revision: int) -> None:
        """The plugin applied every event up to ``revision``."""
        revision = max(0, int(revision))
        with self.lock:
            # A plugin from a previous server run may send a number this
            # server has never reached.  Never let that raise the floor above
            # the events that will be created here.
            revision = min(revision, self.revision)
            if revision <= self.floor:
                return
            applied = [event for event in self.events if int(event["revision"]) <= revision]
            remaining = [event for event in self.events if int(event["revision"]) > revision]
            self.events = remaining
            self.event_bytes = sum(
                len(str(event.get("content") or "")) for event in remaining
            )
            self.floor = max(self.floor, revision)
        for event in applied:
            kind = event.get("kind")
            key = event.get("key")
            from_key = event.get("fromKey")
            if from_key and from_key != key:
                with self.lock:
                    self.base.pop(from_key, None)
                    self.disk_paths.pop(from_key, None)
                    self.studio_paths.pop(from_key, None)
                    self.studio_contents.pop(from_key, None)
                    self.pending_studio.pop(from_key, None)
            if kind == "delete":
                self._set_base(key, None)
                if key:
                    with self.lock:
                        # Studio no longer has this script either, so do not
                        # keep pretending it does; a later file with the same
                        # content must be sent to Studio again.
                        self.studio_paths.pop(key, None)
                        self.studio_contents.pop(key, None)
                        self.pending_studio.pop(key, None)
            elif kind in ("write", "rename"):
                # The content the plugin actually applied, not what is on disk
                # now: the file may have changed again since the event.  Using
                # the event keeps that newer edit visible instead of treating
                # it as already agreed.
                content = event.get("content")
                if isinstance(content, str):
                    self._set_base(key, content)
                if key:
                    with self.lock:
                        self.pending_studio.pop(key, None)
        if applied:
            self.save_base(force=True)

    # -- the watcher ------------------------------------------------------
    def scan_once(self) -> None:
        current = self.folder.snapshot()
        with self.lock:
            snapshot = dict(self.snapshot)
            self_writes = dict(self.self_writes)
            generation = self.write_generation
            old_disk_paths = dict(self.disk_paths)

        candidates = set(self_writes)
        for path, mtime in current.items():
            if snapshot.get(path) != mtime:
                candidates.add(path)

        # Read outside the lock, then re-check the lock and the file's
        # modification time before queueing anything.  Without this a Studio
        # write that lands during the read can be undone by older disk content.
        loaded: List[Tuple[str, str, str, str, bool]] = []
        for path in sorted(candidates):
            if path not in current:
                continue
            try:
                content = self.folder.read(path)
                mtime_after = self.folder.mtime(path)
            except (InvalidPath, OSError, UnicodeError):
                continue
            if mtime_after != current[path]:
                continue  # it changed again; the next scan sees the settled file
            digest = content_hash(content)
            key = key_of(path)
            if not key:
                continue
            with self.lock:
                if self.write_generation != generation:
                    continue  # a Studio write happened while we were reading
                wrote = self.self_writes.get(path)
                if wrote is not None:
                    self.self_writes.pop(path, None)
                    if wrote == content:
                        self.snapshot[path] = current[path]
                        self.disk_paths[key] = path
                        self.disk_hashes[path] = digest
                        continue
                self.snapshot[path] = current[path]
                self.disk_paths[key] = path
                self.disk_hashes[path] = digest
                if key in self.excluded:
                    continue  # moved outside Tether's services: leave it alone
                if key in self.conflicts:
                    # Waiting in Review.  Remember the newer disk content, but
                    # never push it over Studio's side without a decision.
                    self.conflicts[key]["disk"] = {
                        "path": path,
                        "content": content,
                        "hash": digest,
                    }
                    continue
                base_hash = self.base.get(key)
                studio = self.studio_contents.get(key)
                if base_hash == digest and (studio is None or studio == content):
                    continue
                if studio is not None and studio == content:
                    self.base[key] = digest
                    self._base_dirty = True
                    self.studio_paths[key] = path
                    continue
            loaded.append((path, key, content, digest, key not in old_disk_paths))

        removed = sorted(set(snapshot) - set(current))
        with self.lock:
            keys_on_disk = {key_of(path) for path in current}
            keys_on_disk.discard(None)
            removed_entries = []
            for path in removed:
                key = key_of(path)
                digest = self.disk_hashes.get(path)
                base_hash = self.base.get(key) if key else None
                # A file that only changed its extension keeps the same key,
                # so it is a move, not a delete.
                if key and key in keys_on_disk:
                    continue
                if key and key in self.excluded:
                    # The exclusion is no longer needed once the file is gone.
                    self.excluded.discard(key)
                    self.base.pop(key, None)
                    self.snapshot.pop(path, None)
                    self.self_writes.pop(path, None)
                    self.disk_hashes.pop(path, None)
                    self.disk_paths.pop(key, None)
                    continue
                if key and key in self.conflicts:
                    # The disk side of a Review item was deleted.
                    self.conflicts[key]["disk"] = None
                    self.snapshot.pop(path, None)
                    self.self_writes.pop(path, None)
                    self.disk_hashes.pop(path, None)
                    self.disk_paths.pop(key, None)
                    continue
                removed_entries.append((path, key, digest, base_hash))
                self.snapshot.pop(path, None)
                self.self_writes.pop(path, None)
                self.disk_hashes.pop(path, None)
                if key:
                    self.disk_paths.pop(key, None)

        # Pair a removed file with a brand new file that has the same content:
        # that is a rename and the plugin should move the script, not make a
        # second copy.
        renamed_paths = set()
        index = 0
        while index < len(loaded):
            path, key, content, digest, is_new = loaded[index]
            if not is_new:
                index += 1
                continue
            matches = [
                position
                for position, (old_path, old_key, old_digest, old_base) in enumerate(
                    removed_entries
                )
                if old_digest == digest
                and old_key is not None
                and old_key != key
                and old_base is not None
            ]
            if len(matches) != 1:
                index += 1
                continue
            old_path, old_key, _, _ = removed_entries.pop(matches[0])
            renamed_paths.add(path)
            self._emit({
                "kind": "rename",
                "from": old_path,
                "to": path,
                "key": key,
                "fromKey": old_key,
                "content": content,
            })
            index += 1

        for path, key, content, digest, is_new in loaded:
            del digest, is_new
            if path in renamed_paths:
                continue
            with self.lock:
                studio_path = self.studio_paths.get(key)
            self._emit({
                "kind": "write",
                "path": path,
                "key": key,
                "content": content,
                "from": studio_path if studio_path and studio_path != path else None,
            })

        for path, key, digest, base_hash in removed_entries:
            if base_hash is None:
                continue  # never synced, so nothing to tell Studio
            del digest
            self._emit({"kind": "delete", "path": path, "key": key})

        if removed or set(current) - set(snapshot):
            # Keep the case index current for files added or removed outside
            # Tether, so the next Studio write sees the real names on disk.
            self.folder.refresh_index()

    def watch(self) -> None:
        while not self.stopping.wait(1.0):
            try:
                self.scan_once()
                self.save_base()
            except Exception:
                LOGGER.exception("Something went wrong")

    def stop(self) -> None:
        self.stopping.set()
        try:
            self.save_base(force=True)
        except Exception:
            LOGGER.debug("Could not save the sync state", exc_info=True)

    @staticmethod
    def _conflict_item(key: str, pair: Dict[str, Optional[Dict[str, str]]]) -> Dict[str, object]:
        """The Review card for one conflict, whichever sides still exist."""
        disk = pair.get("disk")
        studio = pair.get("studio")
        entry = disk or studio
        return {
            "path": entry["path"] if entry else key,
            "kind": "conflict",
            "diskPath": disk["path"] if disk else None,
            "studioPath": studio["path"] if studio else None,
            "diskContent": disk["content"] if disk else None,
            "studioContent": studio["content"] if studio else None,
        }

    # -- three-way compare ------------------------------------------------
    def reconcile(
        self,
        items,
        complete: bool = True,
        confirm_deletes: bool = False,
        keep_deletes: bool = False,
        start: bool = False,
        skipped: int = 0,
        excluded: Optional[List[str]] = None,
        place: Optional[Dict[str, object]] = None,
        confirm_place: bool = False,
    ) -> Dict[str, object]:
        """Compare base, disk, and Studio, and decide what each side needs.

        The plugin sends every Studio script it can see.  ``complete`` says
        whether that really was all of them; when it isn't, a missing script
        is never treated as a deletion.

        ``skipped`` counts Studio scripts whose names cannot become files.
        They are not in any page, so deletions wait for this comparison: a
        script may have been renamed to such a name.  New files still sync.

        ``excluded`` lists scripts the user moved out of the synced services.
        Their disk files are kept and ignored until the script appears in
        Studio again.

        A large project arrives in pages: the first call sets ``start`` so the
        previous list is forgotten, the middle calls add to it, and the last
        call sets ``complete`` with no files, using everything the server has
        remembered.  Disk is always read in full, so a page boundary cannot
        make a script look deleted.
        """
        # ``place`` names the Studio place asking to sync.  A folder keeps
        # the place it was last synced with: a different one (unconfirmed)
        # gets an empty plan back and nothing is written, deleted, or
        # renamed, so the plugin can ask the user first.  The very first
        # sync of a folder simply adopts the place without asking.
        current_place = _normalise_place(place)
        if current_place is not None:
            with self.lock:
                stored_place = self.place
                if (
                    stored_place is not None
                    and not confirm_place
                    and not _places_match(stored_place, current_place)
                ):
                    return {
                        "ok": True,
                        "epoch": self.epoch,
                        "revision": self.revision,
                        "placeChanged": {
                            "stored": dict(stored_place),
                            "current": dict(current_place),
                        },
                        "place": dict(stored_place),
                        "toStudio": [],
                        "deleteStudio": [],
                        "renames": [],
                        "review": [],
                        "paths": {},
                        "routes": [],
                        "errors": [],
                        "toDisk": 0,
                        "deleteDisk": 0,
                        "renamed": 0,
                        "bulkDelete": None,
                    }
                if stored_place != current_place:
                    self.place = current_place
                    self._base_dirty = True

        errors: List[Dict[str, str]] = []
        start_revision = self.revision
        skipped = max(0, int(skipped or 0))
        may_delete = complete and skipped == 0

        incoming: Dict[str, Dict[str, str]] = {}
        for path, content in items:
            try:
                normalised, _ = safe_path(self.folder.root, path)
            except InvalidPath as exc:
                errors.append({"path": path, "error": str(exc)})
                continue
            key = key_of(normalised)
            if not key:
                errors.append({"path": path, "error": "That isn't a script path."})
                continue
            if key in incoming:
                errors.append({
                    "path": path,
                    "error": "Two Studio scripts would get the same file name.",
                })
                continue
            try:
                encoded = content.encode("utf-8")
            except UnicodeEncodeError:
                errors.append({"path": path, "error": "That content isn't valid."})
                continue
            if len(encoded) > MAX_CONTENT_BYTES:
                errors.append({"path": path, "error": "That script is too large."})
                continue
            incoming[key] = {
                "path": normalised,
                "content": content,
                "hash": content_hash(content),
            }

        # Remember this page of Studio, and build the full picture from the
        # pages already received during this connection.  Keep the old maps
        # until list_files() has succeeded, so a clash cannot leave a Review
        # item unfrozen.
        old_conflicts: Optional[Dict[str, object]] = None
        old_paths: Optional[Dict[str, str]] = None
        old_contents: Optional[Dict[str, str]] = None
        with self.lock:
            if start:
                old_conflicts = self.conflicts
                old_paths = self.studio_paths
                old_contents = self.studio_contents
                self.studio_paths = {}
                self.studio_contents = {}
                self.conflicts = {}
            for key, entry in incoming.items():
                self.studio_paths[key] = entry["path"]
                self.studio_contents[key] = entry["content"]
                # The script is back inside the synced services.
                self.excluded.discard(key)
            studio: Dict[str, Dict[str, str]] = {}
            for key, content in self.studio_contents.items():
                studio[key] = {
                    "path": self.studio_paths.get(key, key),
                    "content": content,
                    "hash": content_hash(content),
                }

        # Remember the modification times from before the read, so the loop
        # below can tell whether a file changed while list_files() was reading
        # it.  Without that, the newer mtime would be marked as already seen.
        listed_before = self.folder.snapshot()
        try:
            listed = self.folder.list_files()
        except (NameClash, TooManyFiles) as exc:
            if start:
                with self.lock:
                    self.conflicts = old_conflicts
                    self.studio_paths = old_paths
                    self.studio_contents = old_contents
            return {
                "ok": False,
                "error": str(exc),
                "epoch": self.epoch,
                "revision": start_revision,
                "toStudio": [],
                "deleteStudio": [],
                "renames": [],
                "review": [],
                "paths": {},
                "routes": [],
                "errors": errors,
                "toDisk": 0,
                "deleteDisk": 0,
                "renamed": 0,
                "bulkDelete": None,
            }

        disk: Dict[str, Dict[str, str]] = {}
        duplicates: Dict[str, List[str]] = {}
        for item in listed:
            key = key_of(item["path"])
            if not key:
                continue
            if key in disk:
                duplicates.setdefault(key, [disk[key]["path"]]).append(item["path"])
                continue
            disk[key] = {
                "path": item["path"],
                "content": item["content"],
                "hash": content_hash(item["content"]),
            }
        for key, pair in duplicates.items():
            errors.append({
                "path": pair[1],
                "error": "%s and %s are the same script; keep one of them." % (pair[0], pair[1]),
            })
            disk.pop(key, None)
        skip_keys = set(duplicates)

        # Scripts the user moved out of the synced services: keep the disk
        # file, but do not send it to Studio or delete it.  A script that is
        # back in Studio is no longer excluded.
        if excluded is not None:
            for raw in excluded:
                try:
                    normalised, _ = safe_path(self.folder.root, raw)
                except InvalidPath:
                    continue
                key = key_of(normalised)
                if key and key in disk and key not in incoming:
                    with self.lock:
                        self.excluded.add(key)
                        self.base.pop(key, None)
        with self.lock:
            for key in list(self.excluded):
                if key not in disk:
                    self.excluded.discard(key)
            excluded_keys = set(self.excluded)
        skip_keys.update(excluded_keys)

        # Upgrade a folder written by an older Tether whose names were lossy.
        self._migrate_names(disk, studio, errors)

        with self.lock:
            base = dict(self.base)
            pending = dict(self.pending_studio)
            # Remember which file each script lives in, so a Studio write or
            # delete reaches the right extension.
            for key, entry in disk.items():
                self.disk_paths[key] = entry["path"]
                self.disk_hashes[entry["path"]] = entry["hash"]
                try:
                    current_mtime = self.folder.mtime(entry["path"])
                except (InvalidPath, OSError):
                    continue
                # Only record the mtime when it still belongs to the content
                # list_files() read.  If the file changed in between, leave the
                # old value so the watcher picks the newer content up.
                if listed_before.get(entry["path"]) == current_mtime:
                    self.snapshot[entry["path"]] = current_mtime

        to_studio: List[Dict[str, str]] = []
        delete_studio: List[Dict[str, str]] = []
        delete_disk: List[Dict[str, str]] = []
        to_disk: List[Tuple[Optional[Dict[str, str]], Dict[str, str]]] = []
        review: List[Dict[str, object]] = []
        conflicts: Dict[str, Dict[str, Optional[Dict[str, str]]]] = {}
        healed: Dict[str, str] = {}
        paths: Dict[str, str] = {}
        studio_renames: List[Dict[str, str]] = []
        forgotten: List[str] = []
        renamed = 0

        # A rename made while Tether was off arrives as a deletion plus a new
        # script.  Move it instead, so nothing is deleted and no confirmation
        # is needed for what is really a rename.  Only the last page knows the
        # whole Studio project, so never guess from a partial upload.
        if complete:
            file_renames, moves = self._pair_renames(disk, studio, base, skip_keys)
        else:
            file_renames, moves = [], []
        for old_key, new_key in file_renames:
            old_path = disk[old_key]["path"]
            try:
                moved = self._rename_one(old_path, studio[new_key]["path"])
            except (InvalidPath, NameClash, OSError) as exc:
                errors.append({"path": old_path, "error": str(exc)})
                continue
            if moved:
                skip_keys.update((old_key, new_key))
                renamed += 1
                # The file may keep .luau while Studio says .lua; tell the
                # plugin where the script really lives.
                with self.lock:
                    disk_name = self.studio_paths.get(new_key, "")
                if disk_name and disk_name != studio[new_key]["path"]:
                    paths[studio[new_key]["path"]] = disk_name
        for old_key, new_key in moves:
            entry = disk[new_key]
            with self.lock:
                self.base.pop(old_key, None)
                self.disk_paths.pop(old_key, None)
                self.studio_paths.pop(old_key, None)
                self.studio_contents.pop(old_key, None)
                self.pending_studio.pop(old_key, None)
                self.excluded.discard(old_key)
                self.base[new_key] = entry["hash"]
                self.disk_paths[new_key] = entry["path"]
                self.disk_hashes[entry["path"]] = entry["hash"]
                self.studio_paths[new_key] = entry["path"]
                self.studio_contents[new_key] = entry["content"]
                self.pending_studio.pop(new_key, None)
                self.excluded.discard(new_key)
                self._base_dirty = True
            self._drop_events_for([old_key, new_key])
            studio_renames.append({
                "from": studio[old_key]["path"],
                "to": entry["path"],
                "content": entry["content"],
            })
            skip_keys.update((old_key, new_key))
            renamed += 1

        for key in sorted(set(disk) | set(studio) | set(base)):
            if key in skip_keys:
                continue
            d = disk.get(key)
            s = studio.get(key)
            b = base.get(key)
            pending_hash = pending.get(key)
            if d is not None and s is not None:
                if d["hash"] == s["hash"]:
                    healed[key] = d["hash"]
                    if d["path"] != s["path"]:
                        paths[s["path"]] = d["path"]
                else:
                    # Base is the last agreed content.  A pending send is the
                    # best guess for a script that was never agreed before.
                    tentative = b if b is not None else pending_hash
                    if tentative is None:
                        conflicts[key] = {"disk": d, "studio": s}
                    elif d["hash"] == tentative:
                        to_disk.append((d, s))
                    elif s["hash"] == tentative:
                        to_studio.append(d)
                    else:
                        conflicts[key] = {"disk": d, "studio": s}
            elif d is not None:
                if pending_hash is not None:
                    # We sent this to Studio and never saw it arrive.  Send it
                    # again instead of treating the missing copy as a delete.
                    if not complete:
                        continue
                    to_studio.append(d)
                elif b is None:
                    if not complete:
                        continue  # Studio may have this script in a later page
                    to_studio.append(d)
                elif not complete:
                    continue  # Studio may simply not have reported it
                elif b == d["hash"]:
                    if may_delete:
                        delete_disk.append(d)
                else:
                    conflicts[key] = {"disk": d, "studio": None}
            elif s is not None:
                if pending_hash is not None and pending_hash == s["hash"]:
                    # Studio applied what we sent and the disk file is gone.
                    if not complete:
                        continue
                    if may_delete:
                        delete_studio.append(s)
                elif b is None:
                    if not complete:
                        continue  # an earlier page may still name this file
                    to_disk.append((None, s))
                elif not complete:
                    continue
                elif s["hash"] == b:
                    if may_delete:
                        delete_studio.append(s)
                else:
                    conflicts[key] = {"disk": None, "studio": s}
            else:
                healed.pop(key, None)
                if complete:
                    # Gone from both sides while Tether was off: forget it, or
                    # a script with that name later would look like a conflict
                    # with a script that no longer exists.
                    forgotten.append(key)

        for key, pair in conflicts.items():
            review.append(self._conflict_item(key, pair))

        # A mistake that deletes a whole project should be confirmed first.
        # The rule is a plain count so it is easy to explain: more than
        # BULK_DELETE_FILES at once is a question, not an action.
        total_deletes = len(delete_disk) + len(delete_studio)
        bulk = (
            total_deletes > BULK_DELETE_FILES
            and not confirm_deletes
            and not keep_deletes
        )
        bulk_payload = None
        if bulk:
            bulk_payload = {
                "disk": [entry["path"] for entry in delete_disk],
                "studio": [entry["path"] for entry in delete_studio],
            }
            delete_disk = []
            delete_studio = []
        elif keep_deletes:
            for entry in delete_disk:
                to_studio.append(entry)
            for entry in delete_studio:
                to_disk.append((None, entry))
            delete_disk = []
            delete_studio = []

        # Apply what the disk side can do without the plugin.  The list_files()
        # read above may be a moment old, so re-read every file just before
        # touching it.  If it changed, the plan is stale: keep both sides and
        # let Review settle it instead of deleting the newer edit.
        written = 0
        for disk_entry, studio_entry in to_disk:
            target = disk_entry["path"] if disk_entry else studio_entry["path"]
            key = key_of(target)
            try:
                current = self.folder.read(target)
            except (InvalidPath, OSError, UnicodeError):
                current = None
            expected = disk_entry["hash"] if disk_entry else None
            current_hash = content_hash(current) if current is not None else None
            if current is None and expected is not None:
                pair = {"disk": None, "studio": studio_entry}
            elif current is not None and expected is None:
                pair = {
                    "disk": {"path": target, "content": current, "hash": current_hash},
                    "studio": studio_entry,
                }
            elif current is not None and current_hash != expected:
                pair = {
                    "disk": {"path": target, "content": current, "hash": current_hash},
                    "studio": studio_entry,
                }
            else:
                pair = None
            if pair is not None:
                if key:
                    conflicts[key] = pair
                    review.append(self._conflict_item(key, pair))
                continue
            try:
                normalised, resolved, _ = self.folder.write_checked(
                    target, studio_entry["content"]
                )
            except (InvalidPath, TooManyFiles, NameClash, OSError) as exc:
                errors.append({"path": target, "error": str(exc)})
                continue
            self._record_write(normalised, resolved, studio_entry["content"])
            written += 1

        removed = 0
        for entry in delete_disk:
            key = key_of(entry["path"])
            try:
                current = self.folder.read(entry["path"])
            except (InvalidPath, OSError, UnicodeError):
                current = None
            if current is not None and content_hash(current) != entry["hash"]:
                pair = {
                    "disk": {
                        "path": entry["path"],
                        "content": current,
                        "hash": content_hash(current),
                    },
                    "studio": None,
                }
                if key:
                    conflicts[key] = pair
                    review.append(self._conflict_item(key, pair))
                continue
            if not self.folder.delete(entry["path"]):
                errors.append({
                    "path": entry["path"],
                    "error": "That file no longer exists.",
                })
                continue
            with self.lock:
                if key:
                    self.base.pop(key, None)
                    self.disk_paths.pop(key, None)
                    self.studio_paths.pop(key, None)
                    self.studio_contents.pop(key, None)
                    self.pending_studio.pop(key, None)
                self.disk_hashes.pop(entry["path"], None)
                self.snapshot.pop(entry["path"], None)
                self._base_dirty = True
            self._drop_events_for([key])
            removed += 1

        with self.lock:
            for key in forgotten:
                self.base.pop(key, None)
                gone_path = self.disk_paths.pop(key, None)
                if gone_path:
                    self.disk_hashes.pop(gone_path, None)
                self.studio_paths.pop(key, None)
                self.studio_contents.pop(key, None)
                self.pending_studio.pop(key, None)
            for key, digest in healed.items():
                self.base[key] = digest
                self.pending_studio.pop(key, None)
            for entry in to_studio:
                key = key_of(entry["path"])
                if key:
                    # Not in base yet: Studio has not confirmed it.  Remember
                    # that a send is outstanding so a missing Studio copy is
                    # retried instead of being treated as a deletion.
                    self.pending_studio[key] = entry["hash"]
                    self.disk_paths[key] = entry["path"]
                    self.self_writes[entry["path"]] = entry["content"]
                    try:
                        current_mtime = self.folder.mtime(entry["path"])
                    except (InvalidPath, OSError):
                        pass
                    else:
                        # Same rule as above: never mark a newer edit as seen
                        # just because the older content is being sent now.
                        if listed_before.get(entry["path"]) == current_mtime:
                            self.snapshot[entry["path"]] = current_mtime
                    self.disk_hashes[entry["path"]] = entry["hash"]
            for entry in delete_studio:
                key = key_of(entry["path"])
                if key:
                    self.base.pop(key, None)
                    self.studio_paths.pop(key, None)
                    self.studio_contents.pop(key, None)
                    self.pending_studio.pop(key, None)
            self.studio_complete = complete
            if complete:
                self.conflicts = conflicts
            else:
                self.conflicts.update(conflicts)
            if healed or to_studio or delete_studio or to_disk or removed or forgotten:
                self._base_dirty = True

        self.save_base(force=True)
        return {
            "ok": not errors,
            "epoch": self.epoch,
            "revision": start_revision,
            "toStudio": [
                {"path": entry["path"], "content": entry["content"]}
                for entry in to_studio
            ],
            "deleteStudio": [entry["path"] for entry in delete_studio],
            "renames": studio_renames,
            "routes": [
                {"from": studio_entry["path"], "to": disk_entry["path"]}
                for disk_entry, studio_entry in to_disk
                if disk_entry and disk_entry["path"] != studio_entry["path"]
            ],
            "paths": paths,
            "review": review,
            "bulkDelete": bulk_payload,
            "place": self.place,
            "toDisk": written,
            "deleteDisk": removed,
            "renamed": renamed,
            "errors": errors,
        }

    def _migrate_names(self, disk, studio, errors) -> int:
        """Rename files left by an older Tether to the new reversible names."""
        disk_only = [key for key in disk if key not in studio]
        studio_by_legacy: Dict[str, List[str]] = {}
        for key in studio:
            if key in disk:
                continue
            studio_by_legacy.setdefault(legacy_key(studio[key]["path"]), []).append(key)
        migrated = 0
        for disk_key in disk_only:
            entry = disk[disk_key]
            legacy = legacy_key(entry["path"])
            candidates = studio_by_legacy.get(legacy) or []
            if len(candidates) != 1:
                continue
            if len([key for key in disk_only if legacy_key(disk[key]["path"]) == legacy]) != 1:
                continue
            studio_key = candidates[0]
            if studio_key in disk:
                continue
            try:
                result = self.folder.rename(entry["path"], studio[studio_key]["path"])
            except (InvalidPath, NameClash, OSError) as exc:
                errors.append({"path": entry["path"], "error": str(exc)})
                continue
            if result is None:
                continue
            old_name, new_name, _ = result
            with self.lock:
                if disk_key in self.base:
                    self.base[studio_key] = self.base.pop(disk_key)
                self.pending_studio.pop(disk_key, None)
                self.pending_studio.pop(studio_key, None)
                self.disk_paths.pop(disk_key, None)
                self.disk_paths[studio_key] = new_name
                digest = self.disk_hashes.pop(old_name, None)
                if digest:
                    self.disk_hashes[new_name] = digest
                self.snapshot.pop(old_name, None)
                try:
                    self.snapshot[new_name] = self.folder.mtime(new_name)
                except (InvalidPath, OSError):
                    pass
            entry["path"] = new_name
            disk[studio_key] = disk.pop(disk_key)
            studio_by_legacy.pop(legacy, None)
            migrated += 1
        if migrated:
            LOGGER.info("Updated %d old file name(s)", migrated)
        return migrated

    def resolve(
        self, path: str, choice: str, content: Optional[str] = None
    ) -> Dict[str, object]:
        """Settle one conflict: the user chose Studio or disk.

        The disk side is read again now, and the plugin sends the current
        Studio source with the decision, so an edit made while the Review item
        was waiting is not replaced by an older snapshot.
        """
        if isinstance(content, str) and not _encodable(content):
            return {"ok": False, "error": "That content isn't valid."}
        if not isinstance(path, str) or not _encodable(path):
            return {"ok": False, "error": "That name isn't valid."}
        key = key_of(path)
        if key is None:
            return {
                "ok": False,
                "error": "That conflict is no longer there. Connect again to compare.",
            }
        with self.lock:
            pair = self.conflicts.get(key)
            if pair is None:
                return {
                    "ok": False,
                    "error": "That conflict is no longer there. Connect again to compare.",
                }
            disk_entry = pair.get("disk")
            studio_entry = pair.get("studio")

        # The user may have edited the disk file after the comparison.
        if disk_entry is not None:
            try:
                current = self.folder.read(disk_entry["path"])
            except (InvalidPath, OSError, UnicodeError):
                current = None
            if current is None:
                disk_entry = None
            elif current != disk_entry.get("content"):
                disk_entry = {
                    "path": disk_entry["path"],
                    "content": current,
                    "hash": content_hash(current),
                }

        # The plugin sends what Studio has right now, which may be newer than
        # the copy the server saw during the comparison.
        if choice == "studio" and isinstance(content, str):
            studio_path = studio_entry["path"] if studio_entry else path
            studio_entry = {
                "path": studio_path,
                "content": content,
                "hash": content_hash(content),
            }

        if choice == "studio":
            if studio_entry is None:
                if disk_entry is None:
                    with self.lock:
                        self.conflicts.pop(key, None)
                    return {"ok": True}
                if not self.folder.delete(disk_entry["path"]):
                    return {"ok": False, "error": "Couldn't remove that file."}
                with self.lock:
                    self.base.pop(key, None)
                    self.disk_paths.pop(key, None)
                    self.disk_hashes.pop(disk_entry["path"], None)
                    self.snapshot.pop(disk_entry["path"], None)
                    self.studio_paths.pop(key, None)
                    self.studio_contents.pop(key, None)
                    self.pending_studio.pop(key, None)
                    self.conflicts.pop(key, None)
                    self._base_dirty = True
                self._drop_events_for([key])
                self.save_base(force=True)
                return {"ok": True}
            target = disk_entry["path"] if disk_entry else (studio_entry["path"] or path)
            try:
                normalised, resolved, _ = self.folder.write_checked(
                    target, studio_entry["content"]
                )
            except (InvalidPath, TooManyFiles, NameClash, OSError) as exc:
                return {"ok": False, "error": str(exc)}
            self._record_write(normalised, resolved, studio_entry["content"])
            with self.lock:
                self.conflicts.pop(key, None)
                self._base_dirty = True
            self.save_base(force=True)
            return {"ok": True}

        # choice == "disk"
        if disk_entry is None:
            with self.lock:
                self.base.pop(key, None)
                self.studio_paths.pop(key, None)
                self.studio_contents.pop(key, None)
                self.pending_studio.pop(key, None)
                self.conflicts.pop(key, None)
                self._base_dirty = True
            self.save_base(force=True)
            deleted = [studio_entry["path"]] if studio_entry else []
            return {"ok": True, "deleteStudio": deleted}

        # Keep the disk content.  Treat Studio's current content as the last
        # agreed version, so if the plugin fails to apply this the next
        # comparison sends the disk side again instead of trusting Studio.
        with self.lock:
            if studio_entry is not None:
                self.base[key] = studio_entry["hash"]
            else:
                self.base.pop(key, None)
            self.pending_studio[key] = disk_entry["hash"]
            self.disk_paths[key] = disk_entry["path"]
            self.studio_paths[key] = disk_entry["path"]
            self.conflicts.pop(key, None)
            self._base_dirty = True
        self.save_base(force=True)
        return {
            "ok": True,
            "applyStudio": {
                "path": disk_entry["path"],
                "content": disk_entry["content"],
            },
        }


# -- HTTP --------------------------------------------------------------------


class _HTTPError(Exception):
    def __init__(self, code: int, message: str, error_code: Optional[str] = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.error_code = error_code


class TetherHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "Tether/" + VERSION
    # A client that connects and then stalls must not hold a thread forever.
    timeout = REQUEST_TIMEOUT_SECONDS

    # Keep the terminal and the log file quiet about individual requests.
    def log_message(self, fmt, *args):
        LOGGER.debug("HTTP %s", fmt % args)

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    def _handle(self, method: str) -> None:
        try:
            self._check_browser_traffic()
            parts = urlsplit(self.path)
            path = parts.path
            query = parse_qs(parts.query)
            app = self.server.app
            authorized = self._token_ok()
            if path != "/health" and not authorized:
                LOGGER.debug("A request without the right key was refused")
                raise _HTTPError(401, "Unauthorized.")

            # One Studio window at a time.  /health stays open to every
            # window, so a waiting one can still show the project.
            if path != "/health" and not app.claim_session(
                self.headers.get("X-Tether-Session") or "",
                takeover=self.headers.get("X-Tether-Takeover") == "1",
            ):
                raise _HTTPError(
                    409,
                    "Another Studio window is syncing this folder.",
                    "busy",
                )

            if method == "GET" and path == "/health":
                payload = {
                    "ok": True,
                    "version": VERSION,
                    "port": app.port,
                    "authorized": authorized,
                    "latest": getattr(app, "latest_version", ""),
                }
                if authorized:
                    payload["project"] = getattr(app, "project", "")
                    payload["folder"] = getattr(app, "folder_label", "")
                    stored = getattr(app, "place", None)
                    payload["place"] = (
                        str(stored.get("name") or "") if isinstance(stored, dict) else ""
                    )
                self._json(200, payload)
            elif method == "GET" and path == "/files":
                if "offset" in query or "limit" in query:
                    offset = self._number(query, "offset", 0, 0, 10_000_000)
                    limit = self._number(query, "limit", MAX_PAGE_FILES, 1, MAX_PAGE_FILES)
                    files, following, total = app.folder.list_page(offset, limit, MAX_PAGE_BYTES)
                    self._json(200, {"files": files, "next": following, "total": total})
                else:
                    self._json(200, app.list_files())
            elif method == "GET" and path == "/changes":
                if "since" in query:
                    since = self._number(query, "since", 0, 0, 1_000_000_000)
                    self._json(200, app.changes_since(since))
                else:
                    # Older plugins ask for a bare list and pop it.  Keep that
                    # shape for them; the current plugin always sends ?since.
                    self._json(200, app.legacy_take_changes())
            elif method == "POST" and path == "/changes/ack":
                body = self._read_json()
                revision = body.get("revision")
                if not isinstance(revision, int):
                    raise _HTTPError(400, "That request isn't valid.")
                app.acknowledge(max(0, revision))
                self._json(200, {"ok": True})
            elif method == "POST" and path == "/studio-change":
                body = self._read_json()
                relative = body.get("path")
                content = body.get("content")
                if (
                    not isinstance(relative, str)
                    or not isinstance(content, str)
                    or not _encodable(relative)
                    or not _encodable(content)
                ):
                    raise _HTTPError(400, "That request isn't valid.")
                app.write_file(relative, content)
                self._json(200, {"ok": True})
            elif method == "POST" and path == "/studio-changes":
                body = self._read_json()
                items = self._items(body, "files")
                changed, failures, routes = app.write_files(items)
                self._json(200, {
                    "ok": not failures,
                    "received": len(items),
                    "changed": changed,
                    "errors": failures,
                    "routes": routes,
                })
            elif method == "POST" and path == "/studio-renames":
                body = self._read_json()
                entries = body.get("renames")
                if not isinstance(entries, list) or len(entries) > MAX_BATCH_FILES:
                    raise _HTTPError(400, "That request isn't valid.")
                pairs = []
                for entry in entries:
                    if (
                        not isinstance(entry, dict)
                        or not isinstance(entry.get("from"), str)
                        or not isinstance(entry.get("to"), str)
                        or not _encodable(entry["from"])
                        or not _encodable(entry["to"])
                    ):
                        raise _HTTPError(400, "That request isn't valid.")
                    pairs.append((entry["from"], entry["to"]))
                renamed, failures = app.rename_files(pairs)
                self._json(200, {"ok": not failures, "renamed": renamed, "errors": failures})
            elif method == "POST" and path == "/studio-deletes":
                body = self._read_json()
                paths = body.get("paths")
                if not isinstance(paths, list) or len(paths) > MAX_BATCH_FILES:
                    raise _HTTPError(400, "That request isn't valid.")
                if not all(isinstance(item, str) and _encodable(item) for item in paths):
                    raise _HTTPError(400, "That request isn't valid.")
                if len(paths) > BULK_DELETE_FILES:
                    # A large deletion must become a Review question, even if
                    # the plugin forgot to hold it back.
                    raise _HTTPError(
                        409, "That is too many deletions at once; compare again."
                    )
                deleted, failures = app.delete_files(paths)
                self._json(200, {"ok": not failures, "deleted": deleted, "errors": failures})
            elif method == "POST" and path == "/reconcile":
                body = self._read_json()
                items = self._items(body, "files")
                complete = body.get("complete", True) is True
                skipped = body.get("skipped", 0)
                if not isinstance(skipped, int) or skipped < 0:
                    skipped = 0
                excluded = body.get("excluded")
                if not isinstance(excluded, list) or not all(
                    isinstance(item, str) for item in excluded
                ):
                    excluded = None
                # A page from before a restart must not be mixed into this
                # run's comparison.  Plugins that send no epoch (older
                # ones) are simply not checked.
                epoch = body.get("epoch")
                if isinstance(epoch, str) and epoch and epoch != app.epoch:
                    raise _HTTPError(409, "The server restarted; compare again.")
                place = body.get("place")
                if not isinstance(place, dict):
                    place = None
                plan = app.reconcile(
                    items,
                    complete,
                    confirm_deletes=body.get("confirmDeletes", False) is True,
                    keep_deletes=body.get("keepDeletes", False) is True,
                    start=body.get("start", False) is True,
                    skipped=skipped,
                    excluded=excluded,
                    place=place,
                    confirm_place=body.get("confirmPlace", False) is True,
                )
                self._json(200, plan)
            elif method == "POST" and path == "/backup":
                # Manual only, from the plugin's Settings or Review tab.
                # The body carries nothing; it is read to keep the
                # connection's framing simple.
                self._read_json()
                try:
                    payload = app.backup_now()
                except OSError:
                    raise _HTTPError(500, "Couldn't create the backup.")
                self._json(200, payload)
            elif method == "POST" and path == "/resolve":
                body = self._read_json()
                review_path = body.get("path")
                choice = body.get("choice")
                content = body.get("content")
                if (
                    not isinstance(review_path, str)
                    or choice not in ("studio", "disk")
                    or (content is not None and not isinstance(content, str))
                ):
                    raise _HTTPError(400, "That request isn't valid.")
                self._json(200, app.resolve(review_path, choice, content))
            elif method == "POST" and path == "/shutdown":
                # A graceful stop, so the saved base is up to date on every
                # platform (Windows has no SIGTERM handler to rely on).
                app.stop()
                threading.Thread(target=self.server.shutdown, daemon=True).start()
                self._json(200, {"ok": True})
            else:
                raise _HTTPError(404, "Not found.")
        except _HTTPError as exc:
            payload: Dict[str, object] = {"error": exc.message}
            if exc.error_code:
                payload["code"] = exc.error_code
            self._json(exc.code, payload)
        except InvalidPath:
            self._json(400, {"error": "That path isn't allowed."})
        except NameClash as exc:
            self._json(409, {"error": str(exc)})
        except TooManyFiles:
            self._json(413, {"error": "That's too much to sync at once."})
        except Exception:
            LOGGER.exception("Something went wrong")
            self._json(500, {"error": "Something went wrong."})

    def _items(self, body: Dict[str, object], field: str):
        entries = body.get(field)
        if not isinstance(entries, list) or len(entries) > MAX_BATCH_FILES:
            raise _HTTPError(400, "That request isn't valid.")
        items = []
        for entry in entries:
            if (
                not isinstance(entry, dict)
                or not isinstance(entry.get("path"), str)
                or not isinstance(entry.get("content"), str)
                or not _encodable(entry["path"])
            ):
                raise _HTTPError(400, "That request isn't valid.")
            items.append((entry["path"], entry["content"]))
        return items

    @staticmethod
    def _number(query, name: str, default: int, low: int, high: int) -> int:
        try:
            value = int(query.get(name, [default])[0])
        except (TypeError, ValueError):
            raise _HTTPError(400, "That request isn't valid.")
        return max(low, min(high, value))

    def _check_browser_traffic(self) -> None:
        if self.headers.get("Origin"):
            raise _HTTPError(403, "Browser requests aren't allowed.")
        if getattr(self.server.app, "allow_any_host", False):
            return
        host = (self.headers.get("Host") or "").strip().lower()
        if host.startswith("["):
            hostname = host[1:host.find("]")] if "]" in host else host
        else:
            hostname = host.rsplit(":", 1)[0] if ":" in host else host
        if hostname not in ("localhost", "127.0.0.1"):
            raise _HTTPError(403, "That host isn't allowed.")

    def _token_ok(self) -> bool:
        expected = str(getattr(self.server.app, "token", "") or "")
        provided = self.headers.get("X-Tether-Token") or ""
        if not expected:
            return False
        try:
            return hmac.compare_digest(
                provided.encode("utf-8"), expected.encode("utf-8")
            )
        except (UnicodeError, TypeError):
            return False

    def _read_json(self) -> Dict[str, object]:
        if self.headers.get("Transfer-Encoding"):
            raise _HTTPError(400, "That request isn't valid.")
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            raise _HTTPError(400, "That request isn't valid.")
        try:
            length = int(raw_length)
        except ValueError as exc:
            raise _HTTPError(400, "That request isn't valid.") from exc
        if length < 0:
            raise _HTTPError(400, "That request isn't valid.")
        if length > MAX_BODY_BYTES:
            raise _HTTPError(413, "That's too much to sync at once.")
        data = self.rfile.read(length)
        try:
            decoded = json.loads(data.decode("utf-8"))
        except (UnicodeError, ValueError) as exc:
            raise _HTTPError(400, "That request isn't valid.") from exc
        if not isinstance(decoded, dict):
            raise _HTTPError(400, "That request isn't valid.")
        return decoded

    def _json(self, code: int, payload) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(data)
        self.close_connection = True


class TetherHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    # On Windows this option lets another program share our port, which would
    # defeat the "port is busy, use the next one" logic.
    allow_reuse_address = os.name != "nt"

    def __init__(self, address, app: TetherApp):
        self.app = app
        self._connection_lock = threading.Lock()
        self._connections = 0
        super().__init__(address, TetherHandler)

    def process_request(self, request, client_address):
        with self._connection_lock:
            if self._connections >= MAX_CONNECTIONS:
                self.shutdown_request(request)
                return
            self._connections += 1
        try:
            super().process_request(request, client_address)
        except Exception:
            with self._connection_lock:
                self._connections -= 1
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            with self._connection_lock:
                self._connections -= 1


class SingleInstance:
    """A cross-platform lock file so only one Tether server runs."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.handle = None

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(self.path, "a+", encoding="utf-8")
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0, os.SEEK_END)
                if handle.tell() == 0:
                    handle.write(" ")
                    handle.flush()
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            handle.seek(0)
            handle.truncate()
            handle.write(str(os.getpid()))
            handle.flush()
            self.handle = handle
            return True
        except OSError:
            handle.close()
            return False

    def release(self) -> None:
        if self.handle is None:
            return
        try:
            if os.name == "nt":
                import msvcrt

                self.handle.seek(0)
                msvcrt.locking(self.handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            self.handle.close()
        finally:
            self.handle = None


def setup_logging(debug: bool = False, foreground: bool = True) -> None:
    LOGGER.setLevel(logging.DEBUG if debug else logging.INFO)
    for handler in list(LOGGER.handlers):
        LOGGER.removeHandler(handler)
        try:
            handler.close()
        except Exception:
            pass
    LOGGER.propagate = False

    log_file().parent.mkdir(parents=True, exist_ok=True)
    file_handler = RotatingFileHandler(
        str(log_file()), maxBytes=1_000_000, backupCount=3, encoding="utf-8"
    )
    file_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    LOGGER.addHandler(file_handler)

    if foreground or debug:
        console = logging.StreamHandler()
        console.setFormatter(logging.Formatter("%(message)s"))
        LOGGER.addHandler(console)


def read_pid() -> Optional[int]:
    try:
        return int(pid_file().read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


def check_health(port: int, token: str, timeout: float = 1.5) -> Optional[dict]:
    """Ask a running server for its version.  Returns None when it isn't there."""
    request = urllib.request.Request(
        "http://127.0.0.1:%d/health" % port,
        headers={"X-Tether-Token": token},
    )
    try:
        with _LOOPBACK_OPENER.open(request, timeout=timeout) as response:
            data = json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def request_shutdown(port: int, token: str, timeout: float = 2.0) -> bool:
    """Ask a running server to stop gracefully, saving its state first."""
    request = urllib.request.Request(
        "http://127.0.0.1:%d/shutdown" % port,
        data=b"{}",
        method="POST",
        headers={
            "X-Tether-Token": token,
            "Content-Type": "application/json",
        },
    )
    try:
        with _LOOPBACK_OPENER.open(request, timeout=timeout) as response:
            data = json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, ValueError):
        return False
    return isinstance(data, dict) and data.get("ok") is True


def find_running_server(
    token: str, ports: Iterable[int], timeout: float = 0.4
) -> Optional[dict]:
    """The first port in ``ports`` with a Tether server that knows our key."""
    for port in ports:
        health = check_health(port, token, timeout=timeout)
        if health and health.get("authorized") is True:
            health["port"] = health.get("port", port)
            return health
    return None


def port_is_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind(("127.0.0.1", port))
        except (OSError, OverflowError):
            # An out-of-range port is just as unavailable as a busy one.
            return False
    return True


def lan_address() -> Optional[str]:
    """This computer's address on the local network, or None if not found."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        # A reserved documentation address. Connecting a UDP socket only picks
        # a route; no traffic is sent.
        sock.connect(("192.0.2.1", 9))
        found = sock.getsockname()[0]
    except OSError:
        return None
    finally:
        sock.close()
    if not found or found.startswith("127.") or found == "0.0.0.0":
        return None
    return found


def run_server(
    config: Dict[str, object],
    port: Optional[int] = None,
    debug: bool = False,
    foreground: bool = True,
) -> int:
    """Run until stopped.  Returns 0 quietly when Tether is already running."""
    setup_logging(debug=debug, foreground=foreground)
    lock = SingleInstance(lock_file())
    if not lock.acquire():
        LOGGER.debug("Already running")
        return 0

    server = None
    app = None
    try:
        folder_value = str(config.get("sync_path") or "")
        if not folder_value:
            LOGGER.error("No folder is set")
            return 1
        sync_path = resolve_sync_path(folder_value)
        sync_path.mkdir(parents=True, exist_ok=True)
        token = str(config.get("token") or "")
        if not token:
            LOGGER.error("Something went wrong")
            return 1

        host = str(config.get("host") or LOCAL_HOST)
        if host not in (LOCAL_HOST, LAN_HOST):
            host = LOCAL_HOST

        app = TetherApp(
            SyncFolder(sync_path), token, state_dir=data_dir() / "projects"
        )
        app.allow_any_host = host != LOCAL_HOST
        app.project = str(config.get("active") or "")
        shown = str(sync_path)
        home = str(Path.home())
        # "/home/user2" is not inside "/home/user".
        if shown == home:
            app.folder_label = "~"
        elif shown.startswith(home + os.sep):
            app.folder_label = "~" + shown[len(home):]
        else:
            app.folder_label = shown
        preferred = int(port or config.get("port") or DEFAULT_PORT)
        chosen = preferred
        # A port number is at most 65535; stop before bind() is asked to try
        # 65536, which raises OverflowError instead of OSError.
        for candidate in range(preferred, min(preferred + 50, 65536)):
            try:
                server = TetherHTTPServer((host, candidate), app)
                chosen = candidate
                break
            except (OSError, OverflowError):
                continue
        if server is None:
            LOGGER.error("Something went wrong")
            return 1
        app.port = chosen

        if chosen != preferred:
            config["port"] = chosen
            save_config(config)
            try:
                from . import installer

                installer.refresh_installed_plugin(config)
            except Exception:
                LOGGER.debug("Could not refresh the plugin", exc_info=True)
            # Say it loudly: a running plugin keeps the old port until Studio
            # is restarted, so the user needs to know why it can't connect.
            LOGGER.info("Port %d was busy; using %d", preferred, chosen)

        pid_file().parent.mkdir(parents=True, exist_ok=True)
        pid_file().write_text(str(os.getpid()), encoding="utf-8")

        watcher = threading.Thread(target=app.watch, name="tether-watch", daemon=True)
        watcher.start()

        def update_loop():
            from . import updater

            while not app.stopping.is_set():
                app.check_for_update()
                if app.stopping.wait(updater.CHECK_INTERVAL):
                    return

        threading.Thread(
            target=update_loop, name="tether-update", daemon=True
        ).start()

        def stop_server(signum, frame):
            threading.Thread(target=server.shutdown, daemon=True).start()

        for name in ("SIGTERM", "SIGINT"):
            if hasattr(signal, name):
                try:
                    signal.signal(getattr(signal, name), stop_server)
                except (ValueError, OSError):
                    pass

        LOGGER.info("Ready")
        try:
            server.serve_forever(poll_interval=0.2)
        except KeyboardInterrupt:
            pass
        finally:
            app.stop()
            server.server_close()
            LOGGER.info("Stopped")
        return 0
    finally:
        try:
            pid_file().unlink()
        except OSError:
            pass
        lock.release()

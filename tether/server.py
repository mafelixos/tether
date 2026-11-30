"""The local Tether server.

By default it listens on 127.0.0.1 only. It can also listen on the network,
but every request needs the shared access key, browser traffic is rejected,
and every file stays inside the sync folder.
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import re
import signal
import socket
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlsplit

from . import VERSION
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

MAX_BODY_BYTES = 5 * 1024 * 1024
MAX_CONTENT_BYTES = 5 * 1024 * 1024
MAX_FILES = 50_000
MAX_PAGE_FILES = 200
MAX_PAGE_BYTES = 400_000
MAX_BATCH_FILES = 500
MAX_PATH_LENGTH = 1024
BAD_NAME_CHARS = set('\\:*?"<>|')

LOGGER = logging.getLogger("tether")


class InvalidPath(ValueError):
    """A path that is not a safe .lua path inside the sync folder."""


class TooManyFiles(ValueError):
    """The sync folder contains more files than Tether will handle."""


def _is_lua(name: str) -> bool:
    return name.lower().endswith(".lua")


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
    if not _is_lua(parts[-1]):
        raise InvalidPath("Only .lua files are synced.")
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


class SyncFolder:
    """All reads and writes to the folder the user chose to sync."""

    def __init__(self, root: Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def list_files(self) -> List[Dict[str, str]]:
        found: List[Dict[str, str]] = []
        for path in self._walk():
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

    def write_checked(self, relative: str, content: str) -> Tuple[str, Path, bool]:
        """Write a script. The last value says whether the file really changed."""
        normalised, resolved = safe_path(self.root, relative)
        if not isinstance(content, str):
            raise InvalidPath("That content isn't valid.")
        encoded = content.encode("utf-8")
        if len(encoded) > MAX_CONTENT_BYTES:
            raise TooManyFiles("That script is too large.")
        try:
            if resolved.is_file() and resolved.stat().st_size == len(encoded):
                if resolved.read_bytes() == encoded:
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
        return normalised, resolved, True

    def write(self, relative: str, content: str) -> Tuple[str, Path]:
        normalised, resolved, _ = self.write_checked(relative, content)
        return normalised, resolved

    def rename(self, old: str, new: str) -> Optional[Tuple[str, str, Path]]:
        """Rename a script file. Never overwrites and never leaves the folder."""
        old_name, old_path = safe_path(self.root, old)
        new_name, new_path = safe_path(self.root, new)
        if old_name == new_name or not old_path.is_file() or new_path.exists():
            return None
        new_path.parent.mkdir(parents=True, exist_ok=True)
        os.rename(old_path, new_path)
        return old_name, new_name, new_path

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
                if name.lower().endswith(".lua"):
                    full = Path(dirpath) / name
                    try:
                        yield full.relative_to(self.root).as_posix()
                    except ValueError:
                        continue


class TetherApp:
    """Shared state for the HTTP handlers and the disk watcher."""

    def __init__(self, folder: SyncFolder, token: str, version: str = VERSION):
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
        self.lock = threading.Lock()
        self.snapshot: Dict[str, int] = folder.snapshot()
        self.self_writes: Dict[str, str] = {}
        self.pending: Dict[str, Dict[str, str]] = {}
        self.stopping = threading.Event()

    # -- requests ---------------------------------------------------------
    def list_files(self) -> List[Dict[str, str]]:
        return self.folder.list_files()

    def _record_write(self, normalised: str, resolved: Path, content: str, changed: bool) -> None:
        try:
            mtime = resolved.stat().st_mtime_ns
        except OSError:
            mtime = 0
        with self.lock:
            self.snapshot[normalised] = mtime
            if changed:
                self.self_writes[normalised] = content
            # A Studio write wins over anything the watcher queued earlier.
            self.pending.pop(normalised, None)

    def write_file(self, relative: str, content: str) -> None:
        normalised, resolved, changed = self.folder.write_checked(relative, content)
        self._record_write(normalised, resolved, content, changed)
        if changed:
            LOGGER.info("Synced a script")
            LOGGER.debug("Studio -> disk: %s", normalised)

    def write_files(self, items) -> int:
        """Write many scripts at once. Returns how many files actually changed."""
        changed_count = 0
        for relative, content in items:
            try:
                normalised, resolved, changed = self.folder.write_checked(relative, content)
            except (InvalidPath, TooManyFiles, OSError):
                continue  # one bad entry shouldn't drop the rest
            self._record_write(normalised, resolved, content, changed)
            if changed:
                changed_count += 1
        if changed_count:
            LOGGER.info(
                "Synced %d %s", changed_count, "script" if changed_count == 1 else "scripts"
            )
        return changed_count

    def rename_files(self, pairs) -> int:
        """Rename scripts for the new file naming. Returns how many were renamed."""
        renamed = 0
        for old, new in pairs:
            try:
                result = self.folder.rename(old, new)
            except (InvalidPath, OSError):
                continue
            if result is None:
                continue
            old_name, new_name, new_path = result
            try:
                mtime = new_path.stat().st_mtime_ns
            except OSError:
                mtime = 0
            with self.lock:
                self.snapshot.pop(old_name, None)
                self.snapshot[new_name] = mtime
                self.self_writes.pop(old_name, None)
                self.pending.pop(old_name, None)
            renamed += 1
        if renamed:
            LOGGER.info("Renamed %d %s", renamed, "script" if renamed == 1 else "scripts")
        return renamed

    def take_changes(
        self, limit: int = MAX_PAGE_FILES, max_bytes: int = MAX_PAGE_BYTES
    ) -> List[Dict[str, str]]:
        """Hand out pending changes a page at a time; the rest wait."""
        with self.lock:
            changes: List[Dict[str, str]] = []
            used = 0
            for path in list(self.pending):
                change = self.pending[path]
                size = len(change["content"])
                if changes and (len(changes) >= limit or used + size > max_bytes):
                    break
                changes.append(change)
                used += size
                del self.pending[path]
            return changes

    # -- disk watcher -----------------------------------------------------
    def scan_once(self) -> None:
        current = self.folder.snapshot()
        with self.lock:
            snapshot = dict(self.snapshot)
            self_writes = dict(self.self_writes)

        candidates = set(self_writes)
        for path, mtime in current.items():
            if snapshot.get(path) != mtime:
                candidates.add(path)

        for path in sorted(candidates):
            try:
                content = self.folder.read(path)
            except (InvalidPath, OSError, UnicodeError):
                continue
            if path in self_writes:
                if content == self_writes[path]:
                    with self.lock:
                        self.self_writes.pop(path, None)
                        self.snapshot[path] = current.get(path, 0)
                    continue
                # The file changed again after Tether wrote it.
                with self.lock:
                    self.self_writes.pop(path, None)
            if snapshot.get(path) == current.get(path):
                continue
            with self.lock:
                self.pending[path] = {"path": path, "content": content}
                self.snapshot[path] = current.get(path, 0)
            LOGGER.info("Synced a script")
            LOGGER.debug("disk -> Studio: %s", path)

        removed = set(snapshot) - set(current)
        if removed:
            with self.lock:
                for path in removed:
                    self.snapshot.pop(path, None)
                    self.self_writes.pop(path, None)

    def watch(self) -> None:
        while not self.stopping.wait(1.0):
            try:
                self.scan_once()
            except Exception:
                LOGGER.exception("Something went wrong")

    def stop(self) -> None:
        self.stopping.set()


class _HTTPError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class TetherHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "Tether/" + VERSION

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
            self._check_token()
            parts = urlsplit(self.path)
            path = parts.path
            query = parse_qs(parts.query)
            app = self.server.app
            if method == "GET" and path == "/health":
                self._json(200, {
                    "ok": True,
                    "version": VERSION,
                    "port": app.port,
                    "project": getattr(app, "project", ""),
                    "folder": getattr(app, "folder_label", ""),
                })
            elif method == "GET" and path == "/files":
                if "offset" in query or "limit" in query:
                    offset = self._number(query, "offset", 0, 0, 10_000_000)
                    limit = self._number(query, "limit", MAX_PAGE_FILES, 1, MAX_PAGE_FILES)
                    files, following, total = app.folder.list_page(offset, limit, MAX_PAGE_BYTES)
                    self._json(200, {"files": files, "next": following, "total": total})
                else:
                    self._json(200, app.list_files())
            elif method == "GET" and path == "/changes":
                self._json(200, app.take_changes())
            elif method == "POST" and path == "/studio-change":
                body = self._read_json()
                relative = body.get("path")
                content = body.get("content")
                if not isinstance(relative, str) or not isinstance(content, str):
                    raise _HTTPError(400, "That request isn't valid.")
                app.write_file(relative, content)
                self._json(200, {"ok": True})
            elif method == "POST" and path == "/studio-changes":
                body = self._read_json()
                entries = body.get("files")
                if not isinstance(entries, list) or len(entries) > MAX_BATCH_FILES:
                    raise _HTTPError(400, "That request isn't valid.")
                items = []
                for entry in entries:
                    if (
                        not isinstance(entry, dict)
                        or not isinstance(entry.get("path"), str)
                        or not isinstance(entry.get("content"), str)
                    ):
                        raise _HTTPError(400, "That request isn't valid.")
                    items.append((entry["path"], entry["content"]))
                changed = app.write_files(items)
                self._json(200, {"ok": True, "received": len(items), "changed": changed})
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
                    ):
                        raise _HTTPError(400, "That request isn't valid.")
                    pairs.append((entry["from"], entry["to"]))
                self._json(200, {"ok": True, "renamed": app.rename_files(pairs)})
            else:
                raise _HTTPError(404, "Not found.")
        except _HTTPError as exc:
            self._json(exc.code, {"error": exc.message})
        except InvalidPath:
            self._json(400, {"error": "That path isn't allowed."})
        except TooManyFiles:
            self._json(413, {"error": "That's too much to sync at once."})
        except Exception:
            LOGGER.exception("Something went wrong")
            self._json(500, {"error": "Something went wrong."})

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

    def _check_token(self) -> None:
        expected = getattr(self.server.app, "token", "")
        provided = self.headers.get("X-Tether-Token") or ""
        if not expected or not hmac.compare_digest(provided, expected):
            LOGGER.debug("A request without the right key was refused")
            raise _HTTPError(401, "Unauthorized.")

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
        super().__init__(address, TetherHandler)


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
    LOGGER.handlers.clear()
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
        with urllib.request.urlopen(request, timeout=timeout) as response:
            data = json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def port_is_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind(("127.0.0.1", port))
        except OSError:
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

        app = TetherApp(SyncFolder(sync_path), token)
        app.allow_any_host = host != LOCAL_HOST
        app.project = str(config.get("active") or "")
        shown = str(sync_path)
        home = str(Path.home())
        app.folder_label = ("~" + shown[len(home):]) if shown.startswith(home) else shown
        preferred = int(port or config.get("port") or DEFAULT_PORT)
        chosen = preferred
        for candidate in range(preferred, preferred + 50):
            try:
                server = TetherHTTPServer((host, candidate), app)
                chosen = candidate
                break
            except OSError:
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
            LOGGER.debug("Port %d was busy; using %d", preferred, chosen)

        pid_file().parent.mkdir(parents=True, exist_ok=True)
        pid_file().write_text(str(os.getpid()), encoding="utf-8")

        watcher = threading.Thread(target=app.watch, name="tether-watch", daemon=True)
        watcher.start()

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
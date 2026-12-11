"""The `tether` command."""

from __future__ import annotations

import argparse
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Dict, Optional

from . import VERSION
from . import appcopy, backup, installer, projects, service, shim, updater
from .paths import (
    DEFAULT_PORT,
    LAN_HOST,
    LOCAL_HOST,
    PluginDirNotFound,
    TetherError,
    app_dir,
    backups_dir,
    config_dir,
    config_file,
    data_dir,
    detect_plugins_dir,
    load_config,
    load_config_checked,
    lock_file,
    log_file,
    pid_file,
    plugin_target,
    resolve_sync_path,
    save_config,
)
from .server import check_health, lan_address, port_is_free, read_pid, request_shutdown, run_server

NO_FOLDER = "No folder is set yet. Go to your scripts folder and run: tether set folder"


def _add_common(parser: argparse.ArgumentParser, suppress: bool = False) -> None:
    default = argparse.SUPPRESS if suppress else None
    parser.add_argument("--path", default=default, help="folder to sync for the current project")
    parser.add_argument("--port", type=int, default=default, help="server port (default 34872)")
    parser.add_argument("--plugins-dir", default=default, help="Roblox Studio Plugins folder")
    parser.add_argument(
        "--debug",
        action="store_true",
        default=(argparse.SUPPRESS if suppress else False),
        help="show technical detail",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tether",
        description="Two-way script sync between a folder and Roblox Studio.",
    )
    _add_common(parser)
    subparsers = parser.add_subparsers(dest="command")

    common = argparse.ArgumentParser(add_help=False)
    _add_common(common, suppress=True)

    subparsers.add_parser("install", parents=[common], help="install the plugin and the tether command")
    subparsers.add_parser("uninstall", parents=[common], help="remove the plugin and the tether command")
    subparsers.add_parser("start", parents=[common], help="start Tether in the background")
    subparsers.add_parser("run", parents=[common], help="run Tether in this terminal")
    subparsers.add_parser("stop", parents=[common], help="stop Tether")
    subparsers.add_parser("status", parents=[common], help="show whether Tether is set up")
    subparsers.add_parser("doctor", parents=[common], help="check everything and print a report")

    set_parser = subparsers.add_parser(
        "set", parents=[common], help="change a setting (port, folder, or listen)"
    )
    set_parser.add_argument(
        "setting", nargs="?", choices=["port", "folder", "listen"],
        help="what to change; leave out to see the current settings",
    )
    set_parser.add_argument(
        "value", nargs="?",
        help="the new value (folder defaults to the current folder; listen is lan or local)",
    )

    pair_parser = subparsers.add_parser(
        "pair", parents=[common], help="show what another computer needs to connect"
    )
    pair_parser.add_argument(
        "--reset", action="store_true", help="create a new access key"
    )

    project_parser = subparsers.add_parser("project", parents=[common], help="manage projects")
    actions = project_parser.add_subparsers(dest="action")
    actions.add_parser("list", help="show your projects")
    add_parser = actions.add_parser("add", help="add a project")
    add_parser.add_argument("name")
    add_parser.add_argument("--folder", help="the project's folder (default: the current folder)")
    use_parser = actions.add_parser("use", help="switch to a project")
    use_parser.add_argument("name")
    remove_parser = actions.add_parser("remove", help="forget a project (its files are kept)")
    remove_parser.add_argument("name")

    backup_parser = subparsers.add_parser(
        "backup", parents=[common], help="zip the current project's scripts"
    )
    backup_parser.add_argument(
        "--list", action="store_true", dest="show_list", help="show existing backups"
    )

    logs_parser = subparsers.add_parser("logs", parents=[common], help="show the Tether log")
    logs_parser.add_argument("-n", "--lines", type=int, default=50, help="how many lines (default 50)")
    logs_parser.add_argument("-f", "--follow", action="store_true", help="keep showing new lines")

    update_parser = subparsers.add_parser(
        "update", parents=[common], help="install the latest version"
    )
    update_parser.add_argument(
        "--check", action="store_true", help="only check, don't install"
    )
    return parser


def _apply_options(args: argparse.Namespace, config: Dict[str, object]) -> Dict[str, object]:
    path = getattr(args, "path", None)
    if path:
        projects.set_active_folder(config, Path(path))
    port = getattr(args, "port", None)
    if port is not None:
        try:
            port = int(port)
        except (TypeError, ValueError):
            port = 0
        if not 1024 <= port <= 65535:
            raise TetherError("Choose a port between 1024 and 65535.")
        config["port"] = port
    plugins_dir = getattr(args, "plugins_dir", None)
    if plugins_dir:
        # Store an absolute path: a later command may run from another folder,
        # and a relative "plugins" would then point somewhere else.
        config["plugins_dir"] = str(Path(plugins_dir).expanduser().resolve())
    return config


def _folder(config: Dict[str, object]) -> Optional[Path]:
    """The folder being synced, or None when the user hasn't chosen one."""
    value = str(config.get("sync_path") or "")
    return resolve_sync_path(value) if value else None


def _listen_text(config: Dict[str, object]) -> str:
    return "your network" if config.get("host") == LAN_HOST else "this computer only"


def _is_installed(config: Dict[str, object]) -> bool:
    if not config.get("token"):
        return False
    target = plugin_target(str(config.get("plugins_dir") or ""))
    return bool(target and target.is_file())


def _plugin_version(config: Dict[str, object]) -> Optional[str]:
    found = installer.installed_version(config)
    if found:
        return found
    try:
        folder = detect_plugins_dir(str(config.get("plugins_dir") or ""))
    except PluginDirNotFound:
        return None
    target = folder / "Tether.server.lua"
    if not target.is_file():
        return None
    return installer.installed_version({"plugins_dir": str(folder)})


def _stop_running() -> bool:
    """Stop an old server so new settings take effect.

    Returns False when a server is still answering afterwards: starting a
    second one would leave two servers fighting over the same folder.
    """
    old = load_config()  # the settings on disk, before this command changes them
    token = str(old.get("token") or "")
    port = int(old.get("port") or DEFAULT_PORT)
    if not token:
        # The config may be damaged, but the pid file still names the server
        # we started.  Stop it by pid so a new key or port can take effect.
        pid = read_pid()
        if pid:
            service.stop_pid(pid)
        return True
    if not check_health(port, token):
        return True
    service.stop_pid(read_pid())
    for _ in range(30):
        if not check_health(port, token):
            return True
        time.sleep(0.1)
    return False


def _start_background(
    config: Dict[str, object],
    exec_args: Optional[list] = None,
    env: Optional[dict] = None,
    cwd: Optional[str] = None,
) -> int:
    token = str(config.get("token") or "")
    port = int(config.get("port") or DEFAULT_PORT)
    health = check_health(port, token)
    if health:
        if health.get("authorized"):
            print("Tether is already running.")
            return 0
        # Another Tether server has this port with a different key.  Starting
        # here would either fail to bind or leave the plugin unable to connect.
        print("Another Tether server is using port %d with a different key." % port)
        print("Run 'tether doctor' to choose a free port or fix the key.")
        return 1
    if not service.start_detached(exec_args, env=env, cwd=cwd):
        # The new process died straight away, so there is nothing to wait for.
        print("Couldn't start Tether.")
        print("Run 'tether doctor' to find out why, or 'tether run' to see the error.")
        return 1
    for _ in range(20):
        time.sleep(0.25)
        # The server may pick another port if the first one is busy.
        port = int(load_config().get("port") or DEFAULT_PORT)
        if check_health(port, token):
            print("Tether is running.")
            return 0
    print("Tether is starting. If the plugin can't connect, run: tether doctor")
    return 0


def _apply_settings(config: Dict[str, object]) -> None:
    """Save settings and refresh the plugin. Restart Tether if it was running."""
    old = load_config()
    token = str(old.get("token") or "")
    was_running = bool(token and check_health(int(old.get("port") or DEFAULT_PORT), token))
    stopped = _stop_running() if was_running else True
    installer.ensure_token(config)
    save_config(config)
    try:
        installer.refresh_installed_plugin(config)
    except (OSError, ValueError):
        pass
    if was_running and stopped:
        _start_background(config)
    elif was_running:
        print("Tether is still running with the old settings. Restart it with: tether stop")


def command_install(config: Dict[str, object], args: argparse.Namespace) -> int:
    # Install never picks a folder. That only happens when the user asks
    # (tether set folder, or --path).
    folder = _folder(config)
    if folder is not None:
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError:
            print("Couldn't create the sync folder.")
            return 1

    try:
        plugin_source = installer.plugin_source_path()
        appcopy.install_app_files(plugin_source)
    except OSError:
        print("Couldn't copy Tether's files.")
        return 1

    try:
        target = installer.install_plugin(
            config, str(config.get("plugins_dir") or ""), plugin_source
        )
    except PluginDirNotFound as exc:
        print(str(exc))
        return 1
    except (OSError, ValueError):
        print("Couldn't install the Studio plugin.")
        return 1

    command = None
    command_failed = False
    try:
        command = shim.install_command(config)
    except OSError:
        command_failed = True

    _stop_running()
    save_config(config)

    print("Tether %s" % VERSION)
    print("Plugin installed: %s" % target)
    if folder is None:
        print("Folder: not set yet")
    else:
        print("Syncing: %s" % folder)
    if command_failed:
        print("Couldn't create the tether command.")
    elif command is None:
        print("A different 'tether' command already exists, so it was left alone.")
    elif shim.on_path():
        print("Command ready: tether")
    elif shim.add_to_path():
        print("Command ready. Open a new Terminal window to use: tether")
    else:
        print("Command created: %s" % command)
        print('Add this to your shell file: export PATH="%s:$PATH"' % shim.bin_dir())
    print("Tether keeps its own copy, so you can delete the folder you installed from.")
    if folder is None:
        print("Next, go to your scripts folder and run: tether set folder")
        print("Then run: tether start")
    else:
        print("Start Tether with: tether start")
    return 0


def command_uninstall(config: Dict[str, object], args: argparse.Namespace) -> int:
    _stop_running()
    shim.remove_command(config)
    installer.uninstall_plugin(config)

    for path in (config_file(), log_file(), pid_file(), lock_file()):
        try:
            path.unlink()
        except OSError:
            pass
    appcopy.remove_app_files()
    for folder in (config_dir(), data_dir()):
        try:
            folder.rmdir()
        except OSError:
            pass
    print("Tether removed.")
    return 0


def command_status(config: Dict[str, object], args: argparse.Namespace) -> int:
    port = int(config.get("port") or DEFAULT_PORT)
    token = str(config.get("token") or "")
    health = check_health(port, token) if token else None
    version = _plugin_version(config)

    print("Tether %s" % VERSION)
    if health:
        print("Server: running on port %s" % health.get("port", port))
    else:
        print("Server: not running")
    print("Listening: %s" % _listen_text(config))
    if version is None:
        print("Plugin: not installed")
    elif version == VERSION:
        print("Plugin: installed %s" % version)
    else:
        print("Plugin: installed %s (update available)" % version)
    name = str(config.get("active") or "")
    if name:
        print("Project: %s" % name)
    folder = _folder(config)
    print("Folder: %s" % (folder if folder else "not set"))
    if updater.configured():
        available = updater.check_cached(config)
        if getattr(args, "config_ok", True):
            try:
                save_config(config)
            except OSError:
                pass
        if available:
            print("Update available: %s (run: tether update)" % available)
    return 0


def command_stop(config: Dict[str, object], args: argparse.Namespace) -> int:
    port = int(config.get("port") or DEFAULT_PORT)
    token = str(config.get("token") or "")
    if not token or not check_health(port, token):
        print("Tether is not running.")
        return 0
    # Ask the server to stop itself, so it saves its state first.  This also
    # works on Windows, where a signal would terminate it without cleanup.
    if request_shutdown(port, token):
        deadline = time.time() + 5
        while time.time() < deadline:
            if not check_health(port, token, timeout=0.3):
                print("Tether stopped.")
                return 0
            time.sleep(0.1)
    if service.stop_pid(read_pid()):
        print("Tether stopped.")
        return 0
    print("Tether is still running.")
    print("If it was started with 'tether run', stop it in that window.")
    return 1


def command_doctor(config: Dict[str, object], args: argparse.Namespace) -> int:
    failures = 0

    def report(ok: bool, label: str, detail: str = "", fix: str = "") -> None:
        nonlocal failures
        mark = "ok" if ok else "fail"
        line = "[%s] %s" % (mark, label)
        if detail:
            line += ": " + detail
        print(line)
        if not ok:
            failures += 1
            if fix:
                print("      " + fix)

    token = str(config.get("token") or "")
    report(bool(token), "Config", "found" if token else "missing", "Run: tether install")
    report(appcopy.app_files_present(), "Tether files",
           "installed" if appcopy.app_files_present() else "missing", "Run: tether install")

    folder = _folder(config)
    if folder is None:
        report(False, "Sync folder", "not set", "Go to your scripts folder and run: tether set folder")
    else:
        writable = False
        try:
            folder.mkdir(parents=True, exist_ok=True)
            probe = folder / ".tether-write-test"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink()
            writable = True
        except OSError:
            writable = False
        report(writable, "Sync folder", str(folder), "Choose a writable folder with: tether set folder")

    try:
        plugins = detect_plugins_dir(str(config.get("plugins_dir") or ""))
        plugin = plugins / "Tether.server.lua"
        installed = plugin.is_file()
        report(installed, "Studio plugin", "installed" if installed else "not installed",
               "Run: tether install")
        if installed:
            version = installer.installed_version({"plugins_dir": str(plugins)})
            report(version == VERSION, "Plugin version",
                   str(version or "unknown"), "Run: tether install to update")
    except PluginDirNotFound:
        report(False, "Studio plugin", "Plugins folder not found",
               "Use --plugins-dir to choose it, then run: tether install")

    port = int(config.get("port") or DEFAULT_PORT)
    health = check_health(port, token) if token else None
    report(bool(health), "Server", "running" if health else "not running",
           "Run: tether start")
    if not health:
        report(port_is_free(port), "Port", "free" if port_is_free(port) else "in use",
               "Stop the program using that port, or run: tether set port <number>")
    report(True, "Listening", _listen_text(config))

    return 1 if failures else 0


def _prepare(config: Dict[str, object]) -> Optional[int]:
    """Shared setup for start and run. Returns an exit code only on failure."""
    folder = _folder(config)
    if folder is None:
        print(NO_FOLDER)
        return 1
    try:
        folder.mkdir(parents=True, exist_ok=True)
    except OSError:
        print("Couldn't create the sync folder.")
        return 1
    config["sync_path"] = str(folder)
    projects.ensure_projects(config)
    installer.ensure_token(config)
    save_config(config)
    try:
        installer.refresh_installed_plugin(config)
    except Exception:
        pass
    return None


def command_run(config: Dict[str, object], args: argparse.Namespace) -> int:
    failed = _prepare(config)
    if failed is not None:
        return failed
    return run_server(
        config,
        port=int(config.get("port") or DEFAULT_PORT),
        debug=bool(getattr(args, "debug", False)),
        foreground=True,
    )


def command_start(config: Dict[str, object], args: argparse.Namespace) -> int:
    # A new --path must take effect now, not after the user remembers to
    # restart.  _stop_running reads the old config from disk, which still has
    # the old settings, so it stops the server that is actually running.
    if getattr(args, "path", None):
        old = load_config()
        token = str(old.get("token") or "")
        if token and check_health(int(old.get("port") or DEFAULT_PORT), token):
            if not _stop_running():
                print("Tether is still running with the old folder. Restart it with: tether stop")
                return 1
    failed = _prepare(config)
    if failed is not None:
        return failed
    return _start_background(config)


def command_set(config: Dict[str, object], args: argparse.Namespace) -> int:
    setting = getattr(args, "setting", None)
    value = getattr(args, "value", None)

    if setting is None:
        folder = _folder(config)
        print("port:    %s" % int(config.get("port") or DEFAULT_PORT))
        print("listen:  %s" % _listen_text(config))
        print("project: %s" % (config.get("active") or "none"))
        print("folder:  %s" % (folder if folder else "not set"))
        return 0

    if setting == "port":
        if value is None:
            print("Usage: tether set port <number>")
            return 1
        try:
            port = int(value)
        except ValueError:
            port = 0
        if not 1024 <= port <= 65535:
            print("Choose a port between 1024 and 65535.")
            return 1
        config["port"] = port
        _apply_settings(config)
        print("Port set to %d." % port)
        print("Restart Roblox Studio so the plugin picks up the new port.")
        return 0

    if setting == "listen":
        if value not in ("lan", "local"):
            print("Usage: tether set listen lan    (or: tether set listen local)")
            return 1
        config["host"] = LAN_HOST if value == "lan" else LOCAL_HOST
        _apply_settings(config)
        if value == "lan":
            print("Tether now accepts connections from other computers on your network.")
            print("They must send this computer's access key. To see it, run: tether pair")
            print("Only use this on a network you trust: the traffic isn't encrypted.")
        else:
            print("Tether now accepts connections from this computer only.")
        return 0

    # setting == "folder": the folder the terminal is in, unless one is given
    folder = Path(value).expanduser() if value else Path.cwd()
    try:
        name, resolved = projects.set_active_folder(config, folder)
        resolved.mkdir(parents=True, exist_ok=True)
    except projects.ProjectError as exc:
        print(str(exc))
        return 1
    except OSError:
        print("Couldn't use that folder.")
        return 1
    _apply_settings(config)
    print('Project "%s" now syncs: %s' % (name, resolved))
    return 0


def command_pair(config: Dict[str, object], args: argparse.Namespace) -> int:
    token = str(config.get("token") or "")
    if not token:
        print("Run: tether install")
        return 1

    reset = bool(getattr(args, "reset", False))
    if reset:
        config["token"] = installer.new_token()
        _apply_settings(config)
        token = str(config["token"])
        print("A new access key was created.")
        print("Restart Roblox Studio on this computer, and enter the new key on any other computer.")

    if config.get("host") != LAN_HOST:
        print("Tether only accepts connections from this computer right now.")
        print("To allow other computers, run: tether set listen lan")
        return 0 if reset else 1

    port = int(load_config().get("port") or DEFAULT_PORT)  # the server may have moved
    address = lan_address() or "<this computer's address>"
    print("Connect from another computer")
    print("  Address:     %s:%d" % (address, port))
    print("  Access key:  %s" % token)
    print("")
    print("On that computer, install the Tether plugin, open the Tether window,")
    print("and enter the address and the access key.")
    print("Anyone who has the key can read and change your scripts. Keep it private.")
    return 0


def command_project(config: Dict[str, object], args: argparse.Namespace) -> int:
    action = getattr(args, "action", None) or "list"
    name = getattr(args, "name", None)
    before = str(config.get("active") or "")

    if action == "list":
        entries = projects.list_projects(config)
        if not entries:
            print("No projects yet. Go to your scripts folder and run: tether set folder")
            return 0
        for entry_name, folder, active in entries:
            print("%s %s  %s" % ("*" if active else " ", entry_name, folder))
        return 0

    try:
        if action == "add":
            folder = Path(getattr(args, "folder", None) or Path.cwd())
            resolved = projects.add_project(config, name, folder)
            resolved.mkdir(parents=True, exist_ok=True)
            print('Project "%s" added: %s' % (name, resolved))
            if config.get("active") != name:
                print("Switch to it with: tether project use %s" % name)
        elif action == "use":
            if name == before:
                print('Already using "%s".' % name)
                return 0
            projects.use_project(config, name)
            print('Now syncing "%s": %s' % (name, _folder(config)))
        elif action == "remove":
            projects.remove_project(config, name)
            print('Project "%s" removed. Your files were not touched.' % name)
    except projects.ProjectError as exc:
        print(str(exc))
        return 1
    except OSError:
        print("Couldn't use that folder.")
        return 1

    if str(config.get("active") or "") != before:
        _apply_settings(config)
    else:
        save_config(config)
    return 0


def _size_text(path: Path) -> str:
    try:
        return "%d KB" % max(1, path.stat().st_size // 1024)
    except OSError:
        return "?"


def command_backup(config: Dict[str, object], args: argparse.Namespace) -> int:
    label = projects.active_name(config) or "default"

    if getattr(args, "show_list", False):
        found = backup.list_backups(label)
        if not found:
            print("No backups yet.")
            return 0
        for path in reversed(found):
            print("%s  (%s)" % (path.name, _size_text(path)))
        print("Folder: %s" % backups_dir())
        return 0

    folder = _folder(config)
    if folder is None:
        print(NO_FOLDER)
        return 1
    try:
        target, count = backup.create_backup(label, folder)
    except OSError:
        print("Couldn't create the backup.")
        return 1
    if count == 0:
        print("There are no scripts to back up.")
        return 0
    print("Backed up %d %s: %s" % (count, "script" if count == 1 else "scripts", target))
    return 0


def command_logs(config: Dict[str, object], args: argparse.Namespace) -> int:
    path = log_file()
    lines = max(1, int(getattr(args, "lines", 50) or 50))
    if not path.is_file():
        print("No log yet.")
        return 0
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        print("Couldn't read the log.")
        return 1
    for line in text.splitlines()[-lines:]:
        print(line)
    if not getattr(args, "follow", False):
        return 0

    handle = None
    try:
        handle = open(path, "rb")
        handle.seek(0, os.SEEK_END)
        while True:
            line = handle.readline()
            if line:
                print(line.decode("utf-8", "replace"), end="", flush=True)
                continue
            time.sleep(0.5)
            try:
                rotated = path.stat().st_size < handle.tell()
            except OSError:
                rotated = False
            if rotated:  # the log file was replaced; start on the new one
                handle.close()
                handle = open(path, "rb")
    except OSError:
        print("Couldn't read the log.")
        return 1
    finally:
        if handle is not None:
            handle.close()


def command_update(config: Dict[str, object], args: argparse.Namespace) -> int:
    if not updater.configured():
        print("Update checks aren't set up for this copy of Tether.")
        return 1
    release = updater.latest_release()
    if release is None:
        print("Couldn't check for updates right now.")
        return 1

    latest = updater.clean_version(str(release.get("tag") or ""))
    if not updater.is_newer(str(release.get("tag") or "")):
        config["update_checked"] = int(time.time())
        config["update_available"] = ""
        save_config(config)
        print("Tether %s is up to date." % VERSION)
        return 0

    if getattr(args, "check", False):
        config["update_checked"] = int(time.time())
        config["update_available"] = latest
        save_config(config)
        print("A newer version is available: %s (you have %s)." % (latest, VERSION))
        print("Run: tether update")
        return 0

    print("Updating Tether %s to %s..." % (VERSION, latest))
    token = str(config.get("token") or "")
    port = int(config.get("port") or DEFAULT_PORT)
    was_running = bool(token and check_health(port, token))
    if was_running and not _stop_running():
        print("Tether is still running, so it can't be replaced. Run: tether stop")
        return 1

    plugin_folder: Optional[Path] = None
    restart_args: Optional[list] = None
    restart_env: Optional[dict] = None
    restart_cwd: Optional[str] = None
    try:
        if getattr(sys, "frozen", False):
            # A single-file program: replace the program that is running.
            target = Path(sys.executable)
            # Fetch the plugin before touching the binary.  If the download
            # fails, the old version stays installed and the update can be
            # retried; otherwise the next run would say "up to date" with an
            # old plugin.
            plugin_folder = Path(tempfile.mkdtemp(prefix="tether-plugin-"))
            plugin_source = updater.download_plugin(release, plugin_folder)
            updater.install_binary(release, target)
            restart_args = [str(target), "run"]
        else:
            # A source copy: replace the private copy Tether runs from.
            plugin_source = updater.install_source(release, app_dir())
            try:
                shim.install_command(config)
            except OSError:
                pass
            # Restart from the new copy, not from the checkout this command
            # may have been run from.  The current directory comes before
            # PYTHONPATH in ``python -m``, so move there as well.
            restart_env = os.environ.copy()
            existing = restart_env.get("PYTHONPATH", "")
            restart_env["PYTHONPATH"] = str(app_dir()) + (
                os.pathsep + existing if existing else ""
            )
            restart_cwd = str(app_dir())
    except (updater.UpdateError, OSError, ValueError) as exc:
        print("Couldn't update Tether: %s" % exc)
        if plugin_folder is not None:
            shutil.rmtree(plugin_folder, ignore_errors=True)
        if was_running:
            _start_background(config)
        return 1

    # The update itself is done.  A missing Studio folder must not make it
    # look as though the new version wasn't installed.  Install the plugin
    # before deleting the temporary folder that holds the downloaded copy.
    try:
        if plugin_source is not None:
            installer.install_plugin(
                config,
                str(config.get("plugins_dir") or ""),
                Path(plugin_source),
                version=latest,
            )
        else:
            print("The new plugin wasn't attached to the release; the old one is still installed.")
    except TetherError as exc:
        print("Tether %s is installed, but the plugin wasn't updated: %s" % (latest, exc))
    except (OSError, ValueError) as exc:
        print("Tether %s is installed, but the plugin wasn't updated: %s" % (latest, exc))
    finally:
        if plugin_folder is not None:
            shutil.rmtree(plugin_folder, ignore_errors=True)

    config["update_checked"] = int(time.time())
    config["update_available"] = ""
    save_config(config)

    if was_running:
        _start_background(config, restart_args, restart_env, cwd=restart_cwd)
    print("Tether %s is installed." % latest)
    print("Restart Studio so it loads the new plugin.")
    return 0


def main(argv=None) -> int:
    # A Windows update renames the old build out of the way; remove it now
    # that this launch is running from the new one.
    try:
        if getattr(sys, "frozen", False):
            updater.cleanup_old_binary(Path(sys.executable))
    except Exception:
        pass
    parser = build_parser()
    args = parser.parse_args(argv)
    config, config_ok = load_config_checked()
    # Remember whether the file was usable.  Commands that save the config
    # must not write defaults over a corrupt file.
    args.config_ok = config_ok
    projects.ensure_projects(config)
    try:
        _apply_options(args, config)
    except TetherError as exc:
        print(str(exc))
        return 1

    command = args.command
    if command is None:
        command = "status" if _is_installed(config) else "install"

    handlers = {
        "install": command_install,
        "uninstall": command_uninstall,
        "status": command_status,
        "stop": command_stop,
        "doctor": command_doctor,
        "start": command_start,
        "run": command_run,
        "set": command_set,
        "pair": command_pair,
        "project": command_project,
        "backup": command_backup,
        "logs": command_logs,
        "update": command_update,
    }
    try:
        return handlers[command](config, args)
    except KeyboardInterrupt:
        return 0
    except TetherError as exc:
        print(str(exc))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
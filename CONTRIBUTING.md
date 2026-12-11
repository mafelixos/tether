# Contributing to Tether

Thanks for helping. Tether is a small project with one simple rule: keep it
easy for a stranger to install and use.

## Development setup

You need Python 3.9 or newer. Runtime code uses the standard library only, so
there is nothing to install for normal use.

```sh
git clone https://github.com/YOUR-NAME/tether
cd tether
python3 -m venv .venv
. .venv/bin/activate        # Windows: .venv\Scripts\activate
python -m pip install -e .
```

The editable install gives you the `tether` command from the checkout.

## How the code is organized

```
tether/
  __init__.py     the one VERSION string
  cli.py          every command, and the argument parser
  server.py       the HTTP server and the file watcher
  installer.py    copies the plugin into Studio and fills in its settings
  appcopy.py      keeps Tether's private copy, so the download can be deleted
  shim.py         creates the `tether` command and the PATH line
  service.py      starts and stops the background process
  projects.py     named projects and the active folder
  backup.py       zip backups
  updater.py      release check
  paths.py        config and data folders, and Studio plugin discovery
plugin/
  Tether.server.lua   the Studio plugin
tests/                unit tests
```

## How installing works

`tether install` does four things, and none of them should depend on the
folder Tether was downloaded into:

1. `appcopy.py` copies the `tether` package and the plugin template into
   Tether's data folder (`app/`).
2. `installer.py` writes the plugin into Studio's Plugins folder, filling in
   the key, port, and version.
3. `shim.py` creates the `tether` command. It runs Python with the `app/`
   folder on its path, never the download.
4. It saves settings. It never chooses a sync folder. Only `tether set folder`
   (or `--path`) does that.

If you add something the installed command needs at runtime, make sure it ends
up in `app/`.

## Tests

```sh
python tests/run.py
```

That prints one line per test, grouped by file and class, with the time each
one took and the full traceback only for what failed. It uses the standard
library only, and turns colour off when the output is piped or `NO_COLOR` is
set.

The plain unittest command runs the same tests:

```sh
python -m unittest discover -s tests -v
```

Tests use the standard library only. They never write to a real Roblox folder
and never touch your real settings. Use temporary folders, and set
`TETHER_CONFIG_DIR` or `TETHER_DATA_DIR` when a test needs the config or data
location.

CI runs the tests on macOS, Windows, and Linux for every push.

## Trying a change

For server changes, run it in the foreground so you can see output:

```sh
tether run --debug
```

For plugin changes:

1. Edit `plugin/Tether.server.lua`.
2. Run `python3 -m tether install` from the checkout to copy it into Studio's
   Plugins folder.
3. Restart Roblox Studio, because plugins only load when Studio starts.

The file in the repository keeps placeholder values for the version, key, and
port. The installer fills them in, so keep these three lines exactly as
written, each on its own line:

```lua
local TETHER_VERSION = "0.0.0"
local TETHER_TOKEN = ""
local TETHER_PORT = 34872
```

## Guidelines

**Python**

- Runtime code in `tether/` uses the standard library only. Build tools belong
  in CI.
- Stay compatible with Python 3.9. Avoid things added later, such as `match`
  statements, `X | Y` types evaluated at runtime, and newer `pathlib`
  arguments. Files start with `from __future__ import annotations`.
- Keep Windows in mind: file locking, process handling, and paths all behave
  differently there.
- New settings go in `DEFAULT_CONFIG` in `paths.py`. Keep config values simple
  (strings, numbers, lists, dictionaries).
- A new command needs a parser entry and a handler in `cli.py`, a line in the
  README command table, and a test for any logic it adds.

**Lua (the plugin)**

- Use `task.wait`, never `wait`.
- Wrap every HTTP call in `pcall`.
- Don't use anything outside the standard Roblox services. The plugin has no
  dependencies.

**Messages**

- Keep user-facing messages short and calm.
- Messages inside the Studio window describe what is happening. They never
  show file paths, ports, or keys.
- One exception: an update notice may name the command that installs it
  (`tether update`), so the next step is obvious.
- Put any other how-to-fix detail in the README or in `tether doctor`.

**Security**

- Don't weaken the checks listed in [SECURITY.md](SECURITY.md). If you change
  how requests, paths, or the access key work, update that file and add tests.
- Anything that opens Tether up (like network mode) must stay opt-in and must
  keep requiring the access key.

## Pull requests

- Keep each pull request focused on one change.
- Add or update a test for behavior changes.
- Update the README when a command or the window changes.
- By contributing, you agree that your work is licensed under the MIT License.

## Releasing (maintainers)

1. Change `VERSION` in `tether/__init__.py` (and in `pyproject.toml` if the
   version is written there too).
2. Commit, then tag the commit: `git tag v1.1.0 && git push --tags`.
3. The release workflow builds the single-file programs and attaches them,
   along with `plugin/Tether.server.lua`, to a GitHub release. Write the
   release notes on that GitHub page.
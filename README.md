# Tether

Tether synchronizes Roblox scripts between Roblox Studio and a folder on your
computer, in both directions. It lets you write Luau in any editor, keep your
scripts under version control, and still see every change in Studio as it
happens.

It consists of a small local server and a Studio plugin. Studio's hierarchy is
mirrored as folders and `.lua` files, so a script in `ServerScriptService`
appears as `ServerScriptService/Main.server.lua` on disk. `.luau` files are
accepted as well, and a project written with them keeps that spelling. Tether
is written in Python using only the standard library.

Tether is an independent project. It is not affiliated with or endorsed by
Roblox or the Rojo project.

## Features

- Two-way sync of `Script`, `LocalScript`, and `ModuleScript` objects, using
  Rojo's file naming (`.server.lua`, `.client.lua`, and `.lua`; `.luau` works too)
- Studio hierarchy preserved as folders, including GUI containers
- Renames and deletions travel both ways
- Conflicting edits wait in a Review tab instead of overwriting either side
- Multiple projects, with one command to switch between them
- Zip backups of a project's scripts
- Optional access from another computer on the same network
- A Studio window with a live activity feed that follows the Studio theme and
  can be resized freely
- Installation without administrator permission

## Requirements

- Roblox Studio
- Python 3.9 or newer
- macOS or Windows. Linux is supported on a best-effort basis through
  compatibility layers such as Vinegar.

## Installation

Download or clone this repository, then run the following from its folder:

```sh
python3 -m tether install
```

On Windows, use `python -m tether install`.

The installer copies the plugin into Studio's Plugins folder, creates a
`tether` command, and stores a private copy of Tether in your user data folder.
After it finishes, the folder you installed from is no longer needed and can be
deleted. Open a new terminal window so the command is available.

The `tether` command is placed in `~/.local/bin` on macOS and Linux, and the
installer adds that folder to your shell's `PATH` if necessary. On Windows the
command lives in `%LOCALAPPDATA%\Tether\bin`, which the installer prints so you
can add it to `PATH`. Nothing requires administrator permission.

Single-file builds that do not need Python are attached to each GitHub release.
Run one with the `install` argument to set Tether up.

## Getting started

Tether does not choose a sync folder for you. Change to the folder that should
hold your scripts and run:

```sh
tether set folder
```

Then start the server:

```sh
tether start
```

Restart Roblox Studio so it loads the plugin, open the Tether window from the
Plugins tab, and select Connect. The first time, Studio asks whether the plugin
may make HTTP requests; choose Allow.

The server runs in the background and stops when you restart your computer or
run `tether stop`. Run `tether start` at the beginning of a work session.

## How syncing works

Each script becomes a file whose name shows what kind of script it is. This
follows the same convention as Rojo.

| Studio object | File name |
|---|---|
| `Script` | `Name.server.lua` |
| `LocalScript` | `Name.client.lua` |
| `ModuleScript` | `Name.lua` |

The path follows the script's location in Studio. Only services that contain
scripts get a folder.

```
ServerScriptService/
  Main.server.lua
ReplicatedStorage/
  Modules/
    Utils.lua
StarterPlayer/
  StarterPlayerScripts/
    Client.client.lua
StarterGui/
  MainMenu (ScreenGui)/
    Frame (Frame)/
      PlayButton.client.lua
```

The following services are synchronized: ServerScriptService,
ReplicatedStorage, ServerStorage, StarterPlayer, StarterGui, StarterPack,
ReplicatedFirst, and Workspace.

GUI objects between a service and a script become folders named
`Name (ClassName)`. Only scripts inside a GUI are synchronized, not its layout.

Studio allows names that a disk does not, so a name is escaped instead of being
replaced. A character that is not allowed in a file name is written as `~` and
two hex digits: `Foo?` becomes `Foo~3F`, and a name that ends in a dot or a
space keeps it the same way. Names Windows keeps for devices (`CON`, `NUL`,
`LPT1`) are escaped too. Two names that differ only in case would merge on
Windows and macOS, so the later one gets a numeric suffix. The escape can
always be undone, so a folder copied between computers never renames a script
by accident. Scripts that would still share a path receive a numeric suffix
before the extension (`Name_2.server.lua`).

A file created on disk becomes the kind of script its name indicates, in
whichever service it is placed. A plain `.lua` file is always a `ModuleScript`,
so a script that should run on its own needs `.server.lua` or `.client.lua`. A
`Script` and a `ModuleScript` with the same name can sit next to each other
(`Main.server.lua` and `Main.lua`). A `Script` whose `RunContext` is set to
Client is still stored as `.server.lua`. `.luau` works wherever `.lua` does; a
file written as `Main.server.luau` stays a `.luau` file even though Studio
always calls the script `Main.server.lua`.

### Conflicts and deletions

Tether remembers the last version both sides agreed on, so it can tell which
side changed since then:

- Changed on disk only: the file is written into Studio.
- Changed in Studio only: the script is written to disk.
- Changed on both sides: nothing is overwritten. The script appears in the
  Review tab, and you choose **Keep Studio** or **Keep disk**. Further edits on
  either side update that Review item instead of overwriting the other side.
- Renamed on either side: it is renamed on the other, not deleted and made again.
- Deleted on either side: it is deleted on the other.
- Moved out of the synchronized services: the disk file is left alone and stops
  syncing until the script comes back.

A rename made while Tether was off is recognised by its content and moved, so
it does not look like a deletion or ask for a large-delete confirmation. When
two scripts have exactly the same code, Tether cannot tell which one moved, so
it copies the new script and removes the old one instead of guessing. If that
affects more than 20 scripts, it asks first like any other large delete.

Deleting a lot at once takes a deliberate click. When opening a project would
remove more than 20 scripts, Tether asks first and shows how many files are
involved, so a half-finished folder or the wrong project cannot empty your
Studio place. Run `tether backup` before a large clean-up if you are unsure, or
use **Back up first** on the question itself, or **Back up now** in Settings.
Backups are always made by hand; Tether never backs up on its own.

### Large projects

Studio limits plugins to roughly 500 HTTP requests per minute, so the plugin
sends scripts in batches and stays under that limit on its own. Connecting a
project with thousands of scripts takes a short while. If the plugin has to
slow down, the Activity tab says so.

## Command reference

| Command | Description |
|---|---|
| `tether install` | Install the plugin and the `tether` command |
| `tether uninstall` | Remove the plugin, the command, and Tether's private copy |
| `tether start` | Start the server in the background |
| `tether run` | Run the server in the current terminal (`Ctrl+C` stops it) |
| `tether stop` | Stop the server |
| `tether status` | Show the server, plugin, and project status |
| `tether doctor` | Check the installation and report problems |
| `tether set` | Show the current settings |
| `tether set folder [path]` | Use the current folder, or `path`, for the active project |
| `tether set port <number>` | Change the port (1024 to 65535) |
| `tether set listen lan\|local` | Accept connections from the network, or from this computer only |
| `tether pair [--reset]` | Show the address and access key for another computer, or create a new key |
| `tether project` | List projects; the active one is marked with `*` |
| `tether project add <name> [--folder path]` | Add a project, using the current folder by default |
| `tether project use <name>` | Switch to a project |
| `tether project remove <name>` | Forget a project without touching its files |
| `tether backup [--list]` | Create a zip backup of the active project, or list backups |
| `tether logs [-n lines] [-f]` | Show the log; `-f` follows new output |
| `tether update` | Install the latest version (`--check` only checks) |

Running `tether` with no arguments installs it the first time and shows the
status afterwards. `install`, `start`, and `run` also accept `--path`, `--port`,
`--plugins-dir`, and `--debug`.

## Projects

A project is a named folder. One project is active at a time, and the server
synchronizes the active project's folder.

```sh
cd ~/Games/Obby/scripts
tether project add obby
tether project use obby
```

Switching projects restarts the server if it is running. The folder also
remembers the place it was last synced with. If a different place is open,
Tether changes nothing and asks in the Review tab: **Use this place** makes
the open place the folder's place from now on, and **Cancel** disconnects.
A brand-new project never asks — its first sync simply adopts the place.

Backups are written to Tether's data folder as `<project>-<date>-<time>.zip`,
and the newest ten are kept for each project.

## Using Tether across machines

By default the server accepts connections from the computer it runs on. To let
Studio on another computer connect, enable network access on the machine that
holds your scripts:

```sh
tether set listen lan
tether pair
```

`tether pair` prints an address and an access key. On the other computer,
install the plugin, open the Tether window, enter the address under Settings,
and paste the key into the Access key field that appears.

Every request except the open `/health` check must carry the access key;
requests without it are rejected. `/health` reports the version, port, whether
the key matched, and the latest release it knows about. When the key matches it
also names the open project and its folder. The connection is not encrypted, so
anyone who can observe the network could read the key and your scripts. Use this
only on networks you trust, or tunnel the connection through a VPN or SSH. Run
`tether pair --reset` to replace a key
that may have been exposed, and `tether set listen local` to turn network access
off. See [SECURITY.md](SECURITY.md) for details.

## The Studio plugin

The Tether button on the Plugins tab opens the window. It can be resized freely
and follows the Studio theme.

- **Sync** shows the connection state as a colored ring (green when connected,
  amber while connecting, red when something is wrong, gray when off) with a
  single button to connect or disconnect. A line under the state shows what is
  happening: progress while a large project is compared ("Comparing 1,240 of
  4,000 scripts"), how many edits are waiting to be sent while the server is
  off, or the script count and the time of the last sync. Only one Studio
  window syncs a folder at a time: a second window shows **Another window**
  and waits (its queued edits stay put), with a **Take over** button to hand
  syncing to it instead.
- **Review** holds the changes Tether will not make on its own. **Show changes**
  compares the two copies in place (`-` for the file on disk, `+` for the
  script in Studio), capped for long scripts, and **Open in Studio** goes to the
  script. Right-click a path to copy it. On a large-deletion question,
  **Back up first** zips the project's files before you choose. A different
  place landing here stops the sync until you choose **Use this place** or
  **Cancel**.
- **Activity** lists scripts sent and received, newest first. Click an entry to
  open that script in Studio, or right-click it to copy the path. Sync all
  sends every script in Studio again, and Clear empties the list.
- **Settings** contains the server address, the access key (shown only for an
  address other than this computer), the Connect prompt and Reconnect on
  launch switches, and the active project. **Copy diagnostics** puts the plugin
  and server versions, address, state, project, place, queue and the last few
  activity lines on the clipboard for a bug report. The access key is never
  included. **Back up now** makes the same zip backup as `tether backup`, and
  the project card shows the place the folder was last synced with.

When the plugin finds a running server and is not connected, it offers to
connect with a card in the corner of the window. Studio does not allow plugins
to draw over its main window, so the card appears inside the Tether window.

## Configuration and files

Settings are managed with `tether set` and `tether project`.

| | macOS | Windows | Linux |
|---|---|---|---|
| Settings | `~/Library/Application Support/Tether/config.json` | `%APPDATA%\Tether\config.json` | `~/.config/tether/config.json` |
| Private copy, log, backups | `~/Library/Application Support/Tether/` | `%LOCALAPPDATA%\Tether\` | `~/.local/share/tether/` |
| `tether` command | `~/.local/bin/tether` | `%LOCALAPPDATA%\Tether\bin\` | `~/.local/bin/tether` |

## Updating

```sh
tether update
```

This installs the latest release in place: it stops the server, replaces the
program (or Tether's private copy), refreshes the Studio plugin, and starts the
server again if it was running. Your settings, projects, and scripts are not
touched. Restart Studio afterwards so it loads the new plugin.

`tether update --check` only reports whether a newer release exists, and
`tether status` shows the same notice. Downloads are checked against the
SHA-256 published with the release before anything is replaced, so a broken or
interrupted download leaves the working copy alone.

### Files from earlier versions

Earlier versions stored every script as a plain `.lua` file. When the plugin
connects, it renames those files to the new names for any `Script` or
`LocalScript` that Studio already has with identical code. Files whose code
differs are left alone, and they are treated as `ModuleScript` files like any
other plain `.lua` file. Run `tether backup` before you update a project that
has unsynchronized edits on either side.

## Troubleshooting

### "No folder is set yet"

Change to your scripts folder and run `tether set folder`.

### The Tether button does not appear in Studio

Studio loads plugins only at startup, so restart it after installing. Run
`tether doctor` to confirm the plugin is installed, and check Studio's Output
window for errors.

### The window shows "Not connected"

Run `tether status`. If the server is not running, start it with
`tether start`. `tether doctor` reports anything that is missing.

### The window shows "Can't connect"

Either Studio blocked the plugin's HTTP requests or the plugin and server do
not share an access key. On the same computer, run `tether install`, restart
Studio, and choose Allow if prompted. For another computer, enter the key shown
by `tether pair`.

### `tether: command not found`

Open a new terminal window, or run `source ~/.zshrc` (or your shell's
equivalent). On Windows, add the folder printed by `tether install` to `PATH`,
or run `python -m tether` from the folder you downloaded.

### Scripts are not syncing

Confirm that the window shows Connected and that the script is in one of the
synchronized services. The Activity tab shows what was sent and received, and
`tether logs -f` follows the server log while you work.

### A file I created on disk became a ModuleScript

A plain `.lua` file is always a `ModuleScript`. Rename it to `.server.lua` for a
`Script` or `.client.lua` for a `LocalScript`.

### Something is waiting in the Review tab

Both sides changed the same script since the last sync, or opening the project
would delete a large number of scripts. Tether never guesses: choose **Keep
Studio** or **Keep disk** for a conflict, and confirm or cancel the deletion
for a large clean-up. **Show changes** shows what differs before you decide.
The sync carries on by itself afterwards.

### It asks about a different place

The folder was last synced with a different Studio place (the Review card
names both). Nothing was written or deleted. Open the place the folder
belongs to and connect again, or choose **Use this place** if the open place
is the right one now — that is remembered for next time.

### A script has a strange name on disk

That is the escape described under [How syncing works](#how-syncing-works). It
is deliberate and reversible; `Foo~3F.lua` is `Foo?` in Studio. Renaming the
file by hand would create a second script, so change the name in Studio instead.

### macOS asks for access to the Documents folder

Studio's Plugins folder is inside Documents. Allow access so the installer can
copy the plugin.

### Studio cannot connect after a port change

Studio reads the plugin only at startup. Restart Studio after running
`tether set port`. The server also moves to the next free port on its own if
its configured port is busy.

## Uninstalling

```sh
tether uninstall
```

This stops the server and removes the plugin, the `tether` command, Tether's
private copy, the line added to your shell configuration, and its settings.
Your scripts and backups are not touched.

## Security

Tether is local-only by default and requires an access key on every request
except the open `/health` check, which reports only the version, port, and
whether the key matched. See [SECURITY.md](SECURITY.md) for the full model and
how to report a vulnerability.

## Contributing

Contributions are welcome. See [CONTRIBUTING.md](CONTRIBUTING.md) for the
development setup, code layout, and guidelines.

## License

Tether is released under the MIT License. See `LICENSE`.
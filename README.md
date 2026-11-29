# Tether

Two-way script sync between a folder on your computer and Roblox Studio. Edit
in your favorite editor or in Studio, and both stay in step.

- **Two-way.** Changes flow from Studio to your files and back.
- **Easy.** A few commands to set up, and no config file to write.
- **Self-contained.** Installing keeps Tether's own copy, so you can delete the
  download afterward.
- **Safe by default.** Local-only, key-protected, and it never deletes your
  scripts.
- **Handy extras.** Multiple projects, backups, a log viewer, and optional
  access from another computer.

> Tether is an independent project. It is not affiliated with or endorsed by
> Roblox or by the Rojo project.

## Requirements

- Roblox Studio
- Python 3.9 or newer (nothing else to install)
- macOS or Windows. Linux works through compatibility layers such as Vinegar,
  on a best-effort basis.

You don't need administrator permission. Everything goes into folders you own.

## Quick start

**1. Install.** From the folder you downloaded Tether into:

```sh
python3 -m tether install
```

This copies the plugin into Studio's Plugins folder, creates the `tether`
command, and gives Tether its own private copy of its code. Afterward you can
**delete the folder you downloaded**. Then **open a new Terminal window** so
the command is found.

Install doesn't choose a folder for you. That's the next step.

**2. Choose your scripts folder.** Go to the folder you want to sync and run:

```sh
cd ~/MyGame/scripts
tether set folder
```

**3. Start Tether.**

```sh
tether start
```

**4. Connect from Studio.** Restart Roblox Studio (plugins load when Studio
starts), open the **Tether** window from the Plugins tab, and press
**Connect**. The first time, Studio asks whether the plugin may make HTTP
requests. Choose **Allow**.

Tether doesn't start by itself after a restart, so run `tether start` whenever
you sit down to work.

### Standalone download (no Python)

Each GitHub release includes a single-file program. On macOS:

```sh
chmod +x ~/Downloads/tether-macos
xattr -d com.apple.quarantine ~/Downloads/tether-macos
~/Downloads/tether-macos install
```

The last command copies the program to `~/.local/bin/tether` and installs the
plugin. Then continue from step 2 above.

## How scripts map to files

Each script becomes a `.lua` file, and its path follows its place in Studio.
Only services that contain scripts get a folder.

```
ServerScriptService/
  Main.lua
ReplicatedStorage/
  Modules/
    Utils.lua
StarterGui/
  MainMenu (ScreenGui)/
    Frame (Frame)/
      PlayButton.lua
```

- **GUI objects** between a service and a script become folders named
  `Name (ClassName)`. Only the scripts inside a GUI are synced, not its layout.
- **Synced services:** ServerScriptService, ReplicatedStorage, ServerStorage,
  StarterPlayer, StarterGui, StarterPack, ReplicatedFirst, and Workspace.
- **Names** with `/ \ : * ? " < > |` get an underscore. If two scripts would
  share a path, the later one gets `_2`, `_3`, and so on.
- **New files on disk** become a `LocalScript` (StarterGui, StarterPlayer,
  ReplicatedFirst), a `ModuleScript` (ReplicatedStorage, ServerStorage), or a
  `Script` (everything else). Change the class in Studio if you need to.
- Only `.lua` files are synced.

### What happens when you connect

- Scripts that exist only on disk are created in Studio.
- For a script that exists in both places, **Studio's copy replaces the file**.
- Tether never deletes anything. Deleting a script on one side doesn't delete
  it on the other, and a script deleted only in Studio comes back at the next
  connect. To remove one for good, delete it in both places.

If you're unsure, run `tether backup` before connecting.

## Commands

| Command | What it does |
|---|---|
| `tether install` | Installs the plugin and the `tether` command, and keeps a private copy of Tether |
| `tether start` | Starts Tether in the background |
| `tether run` | Runs Tether in this terminal (`Ctrl+C` stops it) |
| `tether stop` | Stops Tether |
| `tether status` | Shows whether Tether and the plugin are set up |
| `tether doctor` | Checks everything and says what's wrong |
| `tether set` | Shows the current settings |
| `tether set port <number>` | Changes the port (1024–65535) |
| `tether set folder [path]` | Sets the current project's folder to the folder your terminal is in, or to `path` |
| `tether set listen lan` | Lets other computers on your network connect (see below) |
| `tether set listen local` | Goes back to this computer only (the default) |
| `tether pair` | Shows the address and access key another computer needs |
| `tether pair --reset` | Creates a new access key |
| `tether project` | Lists projects (`*` marks the active one) |
| `tether project add <name> [--folder path]` | Adds a project, using the current folder by default |
| `tether project use <name>` | Switches to a project |
| `tether project remove <name>` | Forgets a project (its files are kept) |
| `tether backup` | Zips the current project's scripts |
| `tether backup --list` | Lists backups |
| `tether logs [-n lines] [-f]` | Shows the log; `-f` keeps following it |
| `tether update` | Checks for a newer version |
| `tether uninstall` | Removes the plugin, the command, and Tether's copy |

Running `tether` with no command installs it the first time, and shows the
status after that. `install`, `start`, and `run` also accept `--path`, `--port`,
`--plugins-dir`, and `--debug`.

## Projects

A project is a folder Tether can sync. One project is active at a time, and
`tether set folder` changes the active project's folder.

```sh
cd ~/Games/Obby/scripts
tether project add obby          # uses the current folder
tether project use obby          # switches, and restarts Tether if it's running
tether project                   # lists them
```

Open the matching place in Studio before you switch. Otherwise Tether copies
the scripts of the place that's open into the other project's folder.

## Using Tether from another computer

By default Tether only accepts connections from the computer it runs on. You
can open it up so Studio on a different computer can connect, for example when
your editor and Studio are on different machines.

**On the computer that holds your scripts:**

```sh
tether set listen lan
tether pair
```

`tether pair` prints an address and an **access key**. macOS may ask whether
Python can accept incoming connections. Choose **Allow**.

**On the computer that runs Studio:** install the Tether plugin
(`python3 -m tether install`), restart Studio, and open the Tether window. Enter
the address from `tether pair`. An **Access key** field appears. Paste the key
there, then press **Connect**.

Tether accepts a request from another computer only if it carries the access
key. That is how Tether tells your plugin apart from anything else on the
network.

**Know the risks.** The connection isn't encrypted, so on an untrusted network
(public Wi-Fi, a shared building) someone could read the key as it travels and
then read or change your scripts. Only use this on a network you trust, or send
it through a VPN or SSH tunnel. If the key leaks, run `tether pair --reset`.
`tether set listen local` turns the feature off.

## The Studio window

The **Tether** button on the Plugins tab opens and closes the window.

- **Status** (top right): *Not connected*, *Ready* (Tether is running but you
  haven't connected), *Connecting*, *Connected*, or *Can't connect*.
- **Server address:** where the plugin looks for Tether. You rarely need to
  change it. **Reset** puts back the default.
- **Access key:** only shows when the address isn't your own computer. See
  "Using Tether from another computer".
- **Connect / Disconnect:** turns syncing on or off. Tether remembers your
  choice and reconnects when Studio opens.
- **Stats:** scripts tracked, changes sent, and changes received.
- **Activity:** the latest 100 events, newest first. **Clear** empties the
  list.
- **Alerts:** turns the connect prompt on or off.
- **Sync all:** sends every script in Studio to disk again.

When Tether is running and you haven't connected, a card slides up in the
bottom-right corner of the Tether window asking whether to connect (opening the
window if it was closed). Studio doesn't let plugins draw over its main window,
so the card appears inside the Tether window. It asks again only after Tether
has stopped and started again.

The window follows your Studio theme, light or dark.

## Where things live

| What | macOS | Windows | Linux |
|---|---|---|---|
| Settings | `~/Library/Application Support/Tether/config.json` | `%APPDATA%\Tether\config.json` | `~/.config/tether/config.json` |
| Tether's copy, log, and backups | `~/Library/Application Support/Tether/` | `%LOCALAPPDATA%\Tether\` | `~/.local/share/tether/` |
| The `tether` command | `~/.local/bin/tether` | `%LOCALAPPDATA%\Tether\bin\` | `~/.local/bin/tether` |

Backups are zip files named after the project. Tether keeps the newest ten for
each project.

## Updating

Download the new version, then from its folder run:

```sh
python3 -m tether install
```

This replaces Tether's copy and the plugin, and keeps your settings and
projects. Restart Studio afterward. `tether update` tells you when a new
version exists.

## Troubleshooting

**"No folder is set yet."**
Go to your scripts folder and run `tether set folder`. Tether never picks a
folder for you.

**The window says "Not connected" or "Waiting for Tether to start."**
Run `tether status`. If the server isn't running, run `tether start`. Still
stuck? Run `tether doctor`. It lists what's missing and how to fix it.

**The Tether button isn't in Studio.**
Restart Studio completely after installing. Plugins only load at launch. Run
`tether doctor` to confirm the plugin is installed. If the plugin loads but
shows a problem, check Studio's Output window.

**The window says "Can't connect."**
Either Studio blocked the plugin's HTTP requests, or the plugin and server
don't share the same access key. For this computer, run `tether install`,
restart Studio, and choose **Allow** if Studio asks about HTTP requests. For
another computer, enter the key from `tether pair`.

**`tether: command not found`.**
Open a new Terminal window, or run `source ~/.zshrc`. On Windows, run
`python -m tether` from the folder you downloaded, or add the folder that
`tether install` printed to your PATH.

**Scripts aren't syncing.**
Make sure you're connected and the script lives in one of the synced services.
Check the Activity list, or run `tether logs -f` while you edit.

**macOS asks about the Documents folder.**
Studio's Plugins folder is inside Documents. Choose **Allow** so Terminal can
install the plugin.

**I changed the port and Studio can't connect.**
The plugin file is updated, but Studio only reads it at launch. Restart Studio.
Tether also picks the next free port by itself if its port is busy.

## Uninstall

```sh
tether uninstall
```

This stops Tether and removes the plugin, the `tether` command, Tether's copy of
its code, the line it added to your shell file, and its settings. Your scripts
and your backups are left alone.

## More

- [SECURITY.md](SECURITY.md): how Tether protects your computer
- [CONTRIBUTING.md](CONTRIBUTING.md): help build Tether

Tether is released under the MIT License (see `LICENSE`).
# Security

Tether is a small server that reads, writes, renames, and deletes `.lua` and
`.luau` files on your computer. It is built to be safe by default, but it is not
a sandbox and it is no substitute for reviewing code before you run it.

## Supported versions

Security fixes go into the latest release. Please update with `tether update`
before reporting a problem.

## Who can connect

- **By default, only your own computer.** The server listens on `127.0.0.1`, so
  other machines can't reach it.
- **On your network, only if you turn it on.** `tether set listen lan` makes the
  server reachable from other computers. `tether set listen local` turns that
  off again. See "Network mode" below before you use it.

## What Tether protects against

- **Programs and computers without the access key.** Every request except
  `GET /health` must carry a random access key in the `X-Tether-Token` header.
  The key is compared in constant time. A missing or wrong key gets
  `401 Unauthorized`. This is the main protection, and it is how Tether tells
  your plugin apart from anything else that can reach the server.
  `GET /health` is deliberately open so the plugin can tell "no server" apart
  from "wrong key": it returns `200` with the Tether version, the port, the
  latest version, and `"authorized": false` when the key is missing or wrong.
  The project name and folder are only included when the key is correct.
- **Web pages in your browser.** Browsers send an `Origin` header, and Tether
  rejects every request that has one. In the default local-only mode it also
  rejects requests whose `Host` header isn't `localhost` or `127.0.0.1`, which
  blocks DNS-rebinding tricks. In network mode the host name can't be checked,
  so the access key is what stops such a page.
- **Path tricks.** Tether only accepts `.lua` and `.luau` files. It rejects
  absolute paths, drive letters, `..`, backslashes, and the characters
  `: * ? " < > |`. Each path is resolved and must stay inside the sync folder,
  so a symlink can't lead outside it.
- **Oversized requests.** Request bodies are limited to 8 MB and single
  scripts to 5 MB, the server refuses to list more than 50,000 files, and it
  stops accepting new connections when too many are open at once.
- **Half-written files.** Writes go to a temporary file in the same folder and
  are then renamed into place.
- **A folder that's too broad.** `tether set folder` and `--path` refuse your
  home folder and your drive root, so Tether never crawls your whole disk.
- **A folder chosen for you.** Tether never picks a sync folder on its own.
  Nothing is read or written until you run `tether set folder`.
- **Surprising deletions.** Tether deletes a script when you delete it on the
  other side, and never on its own. When a connection would remove more than 20
  scripts at once, it stops and asks in the Review tab instead, so an emptied
  or replaced folder is caught before anything is removed. A small change
  (moving or deleting a few scripts) does travel to the other side, so keep a
  `tether backup` zip of your scripts.
- **Silent overwrites.** Tether remembers the version both sides last agreed
  on. If both changed, nothing is replaced: the script waits in the Review tab
  until you pick a side, and edits made on either side while it waits update
  that item instead of overwriting the other side.

## Network mode

When you run `tether set listen lan`, anyone on the same network who has the
access key can read and change the scripts in your sync folder.

- **The traffic isn't encrypted.** Studio's plugin talks plain HTTP, so on a
  network the access key and your scripts travel unprotected. Someone who can
  watch that network (public Wi-Fi, a shared or compromised network) could
  copy the key and then use it.
- **Use it only on a network you trust**, or send the connection through a VPN
  or an SSH tunnel.
- **Keep the key private.** `tether pair` prints it. If it leaks, run
  `tether pair --reset`, restart Studio, and enter the new key on your other
  computers.
- **Your firewall still applies.** Tether doesn't change firewall settings.
- **Turn it off when you're done.** `tether set listen local`.

## What Tether does not do

- **It doesn't encrypt traffic.** In local-only mode the traffic never leaves
  your computer. In network mode it does, unprotected.
- **It doesn't sandbox your scripts.** Files in the sync folder become scripts
  in your game. Anyone who can write to that folder can add code to your game,
  so treat it like any other source folder.
- **It doesn't protect against programs running as you.** If an attacker can
  already run code as your user, they can read your files, your settings, and
  the key.

## The access key

The key is created with Python's `secrets` module on first install and stored
in your settings file, which is readable only by you on macOS and Linux. It is
also written into the installed plugin so Studio and the server share it. The
copy of the plugin in this repository contains a placeholder and never a real
key.

A key you type into the Tether window for another computer is saved in Studio's
own plugin settings on that computer.

Don't share your settings file or your installed plugin file. If you think the
key leaked, run `tether pair --reset`.

## Privacy

- Tether has no telemetry and no accounts.
- `tether update` makes one request to GitHub's public API to look up the
  latest release, then downloads that release from GitHub. It sends a user
  agent with your Tether version and nothing else about you. Every download is
  checked against the SHA-256 the release publishes before it is installed.
- Normal log lines don't include script contents or file paths. Error
  tracebacks and `--debug` output can include file paths. Check a log before
  you share it. `tether logs` shows it.
- Backups are zip files of your scripts in Tether's data folder. They stay on
  your computer.

## Reporting a problem

Please don't open a public issue for a security problem. Use the
**Report a vulnerability** button under the **Security** tab of the GitHub
repository, which sends a private report to the maintainers. Include:

- what you found and why it matters
- how to reproduce it
- which version and operating system you used

We'll reply as soon as we can, and we'll credit you in the release notes if you
want.
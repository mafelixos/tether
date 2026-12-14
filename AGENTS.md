# AGENTS.md — Tether

## Project overview

Tether syncs Roblox scripts between a local folder and Roblox Studio, in both
directions. It has three parts:

- **`tether/`** — a Python package: the server (`server.py`), the command line
  (`cli.py`), the installer, and the file-name rules (`names.py`).
- **`plugin/Tether.server.lua`** — a Luau plugin that runs inside Roblox Studio.
- **`tests/`** — the unittest suite. Run it with `python3 tests/run.py` for a
  readable report, or `python3 -m unittest discover -s tests -v` for the plain
  one. Both run the same tests.

Goals, in order: **no bugs**, **very easy to use**, **zero config**.

---

## Server rules (`tether/server.py`)

- Python **standard library only**. No pip installs, no third-party packages.
- Listens on `http://localhost:34872` by default; the port can be changed.
- A project is a folder chosen by the user. Tether **never** picks one itself.
- Endpoints, all JSON:

  | Method | Path | Behavior |
  | --- | --- | --- |
  | `GET` | `/health` | Server and project info; `authorized` says whether the key matched |
  | `GET` | `/files` | Every script file in the folder as `{"path", "content"}` |
  | `POST` | `/studio-change` | Body `{"path", "content"}`, writes one script |
  | `POST` | `/studio-changes` | Body `{"files": [...]}`, writes many |
  | `POST` | `/studio-renames` | Body `{"renames": [{"from", "to"}]}` |
  | `POST` | `/studio-deletes` | Body `{"paths": [...]}` |
  | `GET` | `/changes?since=rev` | Changes after `rev`; without `since`, the older draining behavior |
  | `POST` | `/changes/ack` | Body `{"revision"}`, forgets everything up to it |
  | `POST` | `/reconcile` | Three-way compare, see below |
  | `POST` | `/resolve` | Body `{"path", "choice", "content"?}`, settles one conflict |
  | `POST` | `/backup` | Zips the active project's scripts; manual only, never automatic |
  | `POST` | `/shutdown` | Stop gracefully, saving state first |

- One Studio window at a time: every request except `/health` may carry
  `X-Tether-Session`; a second session is refused with HTTP 409 and
  `code: "busy"` until it takes over (`X-Tether-Takeover: 1`) or the active
  session has been quiet for 45 seconds. No session header (older plugin, the
  command line) is always allowed.

- Detect disk changes with a background thread that checks modified times
  every **1 second**.
- Read and write **UTF-8 only**. Accept `.lua` and `.luau` files.
- Reject paths containing `..` or starting with `/` with **HTTP 400**.
- Wrap every handler in `try/except` and return a JSON error with **HTTP 500**.
- Guard shared state with a `threading.Lock`.
- **Never** report a change for a file the server just wrote itself.
- Console lines start with `[tether]`, for example:
  `[tether] Studio -> disk: ServerScriptService/Main.lua`

### Three-way sync

- The server keeps `base`: the content hash both sides last agreed on, for each
  logical script key (`head/stem|kind`). That is what tells an edit from a
  deletion.
- `/reconcile` receives every Studio script, compares base, disk, and Studio,
  and answers with what each side needs.
- Studio uploads may arrive in pages: `start` forgets the previous list,
  `complete=false` never treats a missing script as a deletion.
- Only disk changed: write Studio. Only Studio changed: write disk. Both
  changed: a **review item** — never overwrite either side, and freeze both
  sides until the user decides.
- A `toStudio` send is not agreed until Studio confirms it. `pending_studio`
  remembers outstanding sends so a lost response is retried, not mistaken for
  a deletion.
- A deletion travels to the other side, but more than `BULK_DELETE_FILES` (20)
  at once becomes a `bulkDelete` question that waits for the user.
- A rename is a move, not a delete plus a create: identical content on the
  other side is paired into `renames` (or a disk move) once the whole upload
  is `complete`. Two scripts with the same code are never guessed at.
- `skipped` counts Studio scripts whose names cannot become files; it blocks
  deletions (a rename may have caused them) but not new files. `excluded`
  lists scripts moved outside the synced services; their disk files are kept
  and ignored until the script returns.
- `/changes` carries an `epoch`; a new server with lower revision numbers is
  detected and the plugin compares everything again. A `/reconcile` page may
  carry the epoch it belongs to; a stale one is refused with HTTP 409.
- Each folder remembers the place it was last synced with (`place` in the
  per-folder state file; ids compared when both sides have one, else names).
  A different place gets an empty plan with `placeChanged` and nothing is
  written, deleted, or renamed until the user confirms with `confirmPlace`.
  A folder with no stored place adopts the first place silently, and clients
  that omit `place` never prompt.
- `.lua` and `.luau` are one script: the logical key ignores the extension, and
  the file already on disk wins so a project keeps its spelling.

---

## Plugin rules (`plugin/Tether.server.lua`)

- Use `task.wait`, **never** `wait`.
- Wrap every HTTP call in `pcall`.
- If the server is unreachable, warn **once**, then retry quietly every
  **5 seconds**.
- One toolbar button, **"Tether"**, opens and closes the sync window and shows
  whether the window is open. The Connect button inside the window toggles
  syncing.
- On connect, reconcile every script; on `Source` change, wait **0.5s** and
  send; every **1 second** poll `GET /changes?since=<revision>` and apply the
  result, then acknowledge the revision.
- **Never** send back a change the plugin just wrote.
- Disconnect all connections when syncing is turned off.
- Conflicts and large deletions wait in the **Review** tab. Nothing is
  overwritten or deleted until the user chooses a side.
- Keep the plugin Lua 5.1-compatible inside the `-- @names:begin` block; that
  block is also run by `tests/test_names.py`.
- Keep the `-- @diff:begin` block Lua 5.1-compatible and free of Roblox APIs;
  `tests/test_diff.py` runs it with a real Lua interpreter. The whole plugin is
  parsed by `tests/test_plugin_syntax.py`.

---

## Update rules (`tether/updater.py`)

- `tether update` **installs**; `tether update --check` only reports.
  `tether status` and the plugin show a notice, never install on their own.
- Two install shapes, both update in place:
  - a single-file program: download the asset for this OS and CPU, verify it,
    and replace the running program;
  - a source copy: download the release source archive, verify its `VERSION`,
    swap `app_dir()/tether`, and keep `tether.old` for rollback.
- Stream every download to a temporary file beside its destination. Check the
  size and the SHA-256 the release publishes before replacing anything; a bad
  or interrupted download must leave the working copy untouched.
- Stop the server before replacing files, and start it again afterwards only
  if it was running.
- On Windows a running program can be renamed but not deleted: rename it to
  `.old`, then remove that on the next launch.
- Refresh the installed plugin after updating, and restart Studio to load it.
- Standard library only, like everything else.

---

## Script path mapping

- Services synced: `ServerScriptService`, `ReplicatedStorage`, `ServerStorage`,
  `StarterPlayer`, `StarterGui`, `StarterPack`, `ReplicatedFirst`, `Workspace`.
  Only services that contain scripts get a folder.
- Normal scripts use their full Studio path ending in `.server.lua`,
  `.client.lua`, or `.lua`.
  Example: `ServerScriptService/Main.server.lua`
- Scripts inside GUI objects: each GUI ancestor becomes a folder named
  `Name (ClassName)`.
  Example: `StarterGui/MainMenu (ScreenGui)/Frame (Frame)/PlayButton.client.lua`
- Only scripts inside GUIs are synced; ignore the visual layout.
- Names are escaped **reversibly**, never replaced with `_`, because a replaced
  character cannot be recovered. `tether/names.py` and the "Name encoding"
  block in the plugin must stay identical:
  - a byte that a file system rejects becomes `~` plus two hex digits
    (`Foo?` → `Foo~3F`);
  - a trailing dot or space is escaped the same way;
  - a Windows device name (`CON`, `NUL`, `LPT1`) is prefixed with `~R`;
  - a name ending in `.server` or `.client` has that dot escaped as `~2E`;
  - the escape marker itself (`~`) and `( )` are escaped, so decoding is
    unambiguous.
- Two names that differ only in case collide on Windows and macOS. The plugin
  gives the later one `_2`, `_3` and keeps a path-to-script table; two files on
  disk that differ only in case are reported as an error, not synced.

---

## Working style

- Build **one file at a time** and say which file you are working on.
- After writing a file, **re-read it** and check it against these rules.
- Keep code simple and commented.
- **Ask before adding features** not listed here.

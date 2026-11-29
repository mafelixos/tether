# AGENTS.md — Tether

## Project overview

Tether syncs Roblox scripts between a local folder and Roblox Studio, in both
directions. It has two parts:

- **`tether.py`** — a Python server that watches a local `src` folder.
- **`Tether.server.lua`** — a Luau plugin that runs inside Roblox Studio.

Goals, in order: **no bugs**, **very easy to use**, **zero config**.

---

## Server rules (`tether.py`)

- Python **standard library only**. No pip installs, no third-party packages.
- Listens on `http://localhost:34872`.
- Syncs the `src` folder next to `tether.py`. Create it if it is missing.
- Endpoints, all JSON:

  | Method | Path | Behavior |
  | --- | --- | --- |
  | `GET` | `/files` | Every `.lua` file in `src` as `{"path": "...", "content": "..."}` |
  | `POST` | `/studio-change` | Body `{"path", "content"}`, writes to `src/<path>` |
  | `GET` | `/changes` | Files changed on disk since the last call, then clears the list |

- Detect disk changes with a background thread that checks modified times
  every **1 second**.
- Read and write **UTF-8 only**.
- Reject paths containing `..` or starting with `/` with **HTTP 400**.
- Wrap every handler in `try/except` and return a JSON error with **HTTP 500**.
- Guard shared state with a `threading.Lock`.
- **Never** report a change for a file the server just wrote itself.
- Console lines start with `[tether]`, for example:
  `[tether] Studio -> disk: ServerScriptService/Main.lua`

---

## Plugin rules (`Tether.server.lua`)

- Use `task.wait`, **never** `wait`.
- Wrap every HTTP call in `pcall`.
- If the server is unreachable, warn **once**, then retry quietly every
  **5 seconds**.
- One toolbar button, **"Tether"**, toggles syncing and shows its state.
- On load, send all scripts; on `Source` change, wait **0.5s** and send; every
  **1 second** poll `GET /changes` and apply them.
- **Never** send back a change the plugin just wrote.
- Disconnect all connections when syncing is turned off.
- **Never** delete scripts automatically, in Studio or on disk.

---

## Script path mapping

- Services synced: `ServerScriptService`, `ReplicatedStorage`, `ServerStorage`,
  `StarterPlayer`, `StarterGui`, `StarterPack`, `ReplicatedFirst`, `Workspace`.
  Only services that contain scripts get a folder.
- Normal scripts use their full Studio path ending in `.lua`.
  Example: `ServerScriptService/Main.lua`
- Scripts inside GUI objects: each GUI ancestor becomes a folder named
  `Name (ClassName)`.
  Example: `StarterGui/MainMenu (ScreenGui)/Frame (Frame)/PlayButton.lua`
- Only scripts inside GUIs are synced; ignore the visual layout.
- Replace `/ \ : * ? " < > |` in names with `_`.
- If two scripts would get the same path, add `_2`, `_3` to the later ones and
  keep a path-to-script table.

---

## Working style

- Build **one file at a time** and say which file you are working on.
- After writing a file, **re-read it** and check it against these rules.
- Keep code simple and commented.
- **Ask before adding features** not listed here.

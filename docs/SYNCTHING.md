# Syncthing

Some command folders hold private data (personal info, work notes, credentials helpers, browser URLs). They are **not** pushed to GitHub — they are listed in `.gitignore` — and are shared between laptops with [Syncthing](https://syncthing.net/) instead.

## Folders to sync

| Folder | Content |
|---|---|
| `python/l` | URL command config (`urls.json`) |
| `python/cp` | Copy-to-clipboard scripts |
| `python/i` | Info topics |
| `python/ii` | Secondary info topics (personal) |

## Setup on a new laptop

1. Clone the repo to the same path as on the other laptops (e.g. `C:\code\WindowsRunTool`).
2. Install and start Syncthing (Windows or WSL).
3. Add the other laptops as devices.
4. For each folder above, accept the share from another device (or add it with the same folder ID) and point it at the matching path in the clone, e.g. `C:\code\WindowsRunTool\python\i` (or `/mnt/c/code/WindowsRunTool/python/i` in WSL).
5. Use folder type **Send & Receive**.

## Laptops that cannot run Syncthing: `p sync`

On a machine where Syncthing is not allowed (e.g. a managed work laptop), `p sync` does a two-way sync of `python/i`, `python/l` and `python/cp` with a hub instead. The hub is an always-on laptop that already has the folders through Syncthing and serves them over HTTPS (WebDAV) with `rclone serve webdav`, behind a password. `python/ii` is personal and is not synced this way.

1. Put `rclone.exe` (https://rclone.org/downloads/, Windows amd64 zip) in `portable_open_source_apps/rclone/` (git-ignored), or have `rclone` on PATH.
2. `p sync setup`: enter the hub URL, user and password. They are stored only in the local rclone config (`%APPDATA%\rclone\rclone.conf`, remote `wrtsync`, password obscured), never in this repo. Setup then does a first full merge (newer file wins, nothing is deleted).
3. `p sync` whenever you want to sync. If the same file changed on both sides, the newer wins and the other is kept as `<name>.conflictN`.
4. `p sync resync` does a full merge again if a normal run keeps failing.

The folder list is `FOLDERS` in `python/p/sync.py` and must match what the hub serves. The hub setup itself (server script, tunnel, HTTPS proxy) is kept outside this repo.

## `python/p` is not synced

`python/p` is tracked in git and is **not** shared with Syncthing. Private scripts in it are not committed, so copy them by hand to the laptops where you need them. Which ones you need depends on the working environment.

These are usually useful in every environment:

- `send.py`
- `stand.py`
- `stands.py`
- `fix.py`
- `ask.py`

Keep these private scripts out of git, for example by listing them in `.git/info/exclude`.

## Notes

- Keep these folders in `.gitignore` so private files are never committed.
- Bind the Syncthing GUI to `127.0.0.1:8384` (or enable TLS) so it is not reachable from the network.

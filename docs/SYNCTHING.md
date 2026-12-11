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

## Notes sync: `p sync`

`p sync` keeps `python/i`, `python/l` and `python/ii` in sync with a notes server (an HTTPS API run by the owner; it replaces Syncthing for these folders). The logic is in `python/notes_sync.py`.

- `i` and `l` are stored on the server as they are.
- `ii` is **encrypted on the laptop** before upload (AES-256-GCM; file names are hidden too). Only devices that hold the `ii` key can read it; the server, its backups and the network only see encrypted data. Devices without the key (e.g. a work laptop) do not get `ii` at all.
- Each device has its own token from the server owner, allowed to use only some folders. Token and `ii` key are kept in `%LOCALAPPDATA%\wrt-sync\config.json`, protected with Windows DPAPI (only this Windows user can read them). Nothing of this is in the repo.

Commands:

| Command | Does |
|---|---|
| `p sync setup` | server URL + device token (+ `ii` key if allowed), first sync, then optional automatic sync |
| `p sync` | sync now |
| `p sync status` | last run, automatic sync on/off |
| `p sync key` | add the `ii` key (recovery phrase), or show it to set up another device |
| `p sync auto` | automatic sync every 5 minutes (scheduled task `WRT-NotesSync`) on/off |
| `p sync force` | sync although many files are missing locally (they are deleted everywhere) |

How it behaves:

- Two-way, per file. If the same file changed on two devices, the server's copy keeps the name and this laptop's copy is kept next to it as `<name>.conflict-<device>-<time><ext>` (on every device). Compare, keep one, delete the other.
- An edit wins over a delete on another device.
- Safety stop: if more than half of a folder's files (and at least 10) are missing locally, nothing is deleted and the run stops; `p sync force` if it was intended.
- `ii` key check: a device whose key does not match the other devices' key stops before uploading anything.
- `__pycache__` and Syncthing's own files (`.stfolder`, `.stversions`, ...) are not synced.
- Needs the `cryptography` package (in `requirements.txt`).

The `ii` key is 32 random bytes; its recovery phrase is shown once when it is created (`p sync key`, "create a new key", on the first device only). Keep the phrase in a password manager: without it, `ii` cannot be read if all devices are lost.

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

'''
Two-way sync of the private folders python/i, python/l and python/cp with the hub
laptop over HTTPS (WebDAV), for laptops that cannot run Syncthing.

The hub side (rclone serve webdav + tunnel + Caddy) is set up outside this repo.
The URL, user and password are asked once by "p sync setup" and stored only in the
local rclone config (%APPDATA%/rclone/rclone.conf, password obscured), never in git.
See docs/SYNCTHING.md.
'''
from message import (MainCommandMessage, SubCommandMessage, get_open_source_app_dir)
import getpass
import os
import shutil
import subprocess

REMOTE = 'wrtsync'
# Top-level folder names, same on both sides. python/ii is personal and is not synced.
FOLDERS = ['i', 'l', 'cp']

PYTHON_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WORK_DIR = os.path.join(os.environ.get('LOCALAPPDATA', os.path.expanduser('~')), 'wrt-sync')
FILTERS_FILE = os.path.join(WORK_DIR, 'filters.txt')
HUB_MARKER = os.path.join(os.environ.get('LOCALAPPDATA', ''), 'laptop-sync', 'credentials.txt')


def _rclone():
    portable = os.path.join(get_open_source_app_dir(), 'rclone', 'rclone.exe')
    if os.path.isfile(portable):
        return portable
    found = shutil.which('rclone')
    if found:
        return found
    raise SystemExit(f'rclone not found. Put rclone.exe in {os.path.dirname(portable)} '
                     '(https://rclone.org/downloads/, Windows amd64 zip).')


def _remote_exists(rclone):
    out = subprocess.run([rclone, 'listremotes'], capture_output=True, text=True).stdout
    return f'{REMOTE}:' in out.split()


def _write_filters():
    os.makedirs(WORK_DIR, exist_ok=True)
    # Syncthing's own files (the hub also syncs these folders with Syncthing) stay out.
    excludes = ['__pycache__/**', '.stfolder/**', '.stversions/**', '.stignore', '~syncthing~*', '.syncthing.*']
    lines = [f'- {e}' for e in excludes] + [f'+ /{f}/**' for f in FOLDERS] + ['- **']
    content = '\n'.join(lines) + '\n'
    old = open(FILTERS_FILE).read() if os.path.isfile(FILTERS_FILE) else None
    if old != content:
        with open(FILTERS_FILE, 'w') as fh:
            fh.write(content)
        return True  # bisync needs a resync after the filters change
    return False


def _has_listings():
    return os.path.isdir(WORK_DIR) and any(n.endswith('.lst') for n in os.listdir(WORK_DIR))


def _bisync(resync):
    rclone = _rclone()
    if not _remote_exists(rclone):
        raise SystemExit('Not set up yet. Run: p sync setup')
    filters_changed = _write_filters()
    if filters_changed or not _has_listings():
        resync = True
    args = [rclone, 'bisync', PYTHON_DIR, f'{REMOTE}:',
            '--workdir', WORK_DIR,
            '--filters-file', FILTERS_FILE,
            '--resilient', '--recover',
            # Same file edited on both sides: the newer wins, the other is kept as *.conflictN.
            '--conflict-resolve', 'newer',
            '--create-empty-src-dirs',
            '-v', '--stats-one-line', '--stats', '0']
    if resync:
        # First run (or after an error that needs it): merge both sides, newer file wins.
        args += ['--resync', '--resync-mode', 'newer']
        print('Full merge (--resync) of both sides...')
    print(f'Syncing {", ".join("python/" + f for f in FOLDERS)} <-> {REMOTE}:')
    code = subprocess.run(args).returncode
    if code == 0:
        print('\nSync OK')
    else:
        print(f'\nSync FAILED (rclone exit {code}). Run "p sync" again; if it keeps failing, "p sync resync".')
    return code


def _not_on_hub():
    if os.path.isfile(HUB_MARKER):
        print('This laptop is the sync hub (it serves the folders); there is nothing to sync with.')
        input()
        return False
    return True


def main(message: MainCommandMessage):
    '''
Sync python/i, python/l and python/cp with the hub laptop (two-way).
First time: p sync setup
'''
    if _not_on_hub():
        _bisync(resync=False)
        input()


def setup(message: SubCommandMessage):
    '''
Ask for the hub URL, user and password (from serve.cmd -Credentials on the hub),
store them in the local rclone config and run the first full merge.
'''
    if not _not_on_hub():
        return
    rclone = _rclone()
    url = input('Hub URL (https://...): ').strip().rstrip('/')
    user = input('User: ').strip()
    password = getpass.getpass('Password: ')
    if _remote_exists(rclone):
        subprocess.run([rclone, 'config', 'delete', REMOTE], check=True)
    # --obscure: without it rclone stores a password that merely looks obscured
    # (e.g. the random base64 one serve.ps1 makes) as-is, and the login then fails.
    subprocess.run([rclone, 'config', 'create', REMOTE, 'webdav',
                    f'url={url}', 'vendor=rclone', f'user={user}', f'pass={password}', '--obscure'],
                   check=True, stdout=subprocess.DEVNULL)
    print('Checking the connection...')
    test = subprocess.run([rclone, 'lsf', f'{REMOTE}:'], capture_output=True, text=True)
    if test.returncode != 0:
        print(test.stderr.strip())
        print('\nCould not reach the hub with these settings. Run "p sync setup" again.')
        input()
        return
    print('Hub folders: ' + ' '.join(test.stdout.split()))
    _bisync(resync=True)
    input()


def resync(message: SubCommandMessage):
    '''
Full merge of both sides (newer file wins). Use when "p sync" keeps failing.
'''
    if _not_on_hub():
        _bisync(resync=True)
        input()

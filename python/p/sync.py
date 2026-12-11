'''
Sync python/i, python/l and python/ii with the notes server (two-way).
i and l are plain; ii is encrypted on this laptop and only synced where its key is.
The logic is in python/notes_sync.py; see docs/SYNCTHING.md.

  p sync            sync now
  p sync setup      server URL + device token (+ ii key), then first sync and automatic sync
  p sync status     last run, automatic sync on/off, devices folders
  p sync key        add the ii key (recovery phrase), or show it to set up another device
  p sync auto       turn automatic sync (every 5 minutes) on or off
  p sync force      sync even if many files are missing locally (deletes them on the server)
'''
from message import (MainCommandMessage, SubCommandMessage)
import getpass
import json
import os
import secrets

import notes_sync as ns


def _done():
    input('\nPress Enter to close')


def _sync(force=False):
    if not ns.load_config():
        print('Not set up yet. Run: p sync setup')
        return
    ok, summary = ns.run_locked(force=force)
    print('\n' + ('Sync OK: ' if ok else '') + summary)
    log = ns.LAST_FILE
    if os.path.isfile(log):
        conflicts = json.load(open(log, encoding='utf-8')).get('conflicts') or []
        for c in conflicts:
            print(f'  conflict copy: python/{c}  (compare with the original, keep one, delete the other)')


def main(message: MainCommandMessage):
    '''
Sync python/i, python/l and python/ii with the notes server (two-way).
First time: p sync setup
'''
    _sync()
    _done()


def force(message: SubCommandMessage):
    '''
Sync even when many files are missing locally (they are then deleted on the server too).
'''
    if input('Files missing here will be DELETED on the server and on every device. Type yes: ').strip().lower() == 'yes':
        _sync(force=True)
    _done()


def setup(message: SubCommandMessage):
    '''
Set up this laptop: server URL, device token (from "node admin.cjs add-device" on the hub),
the ii key if this device may use ii, then the first sync and automatic sync.
'''
    try:
        url = input(f'Server URL [{ns.DEFAULT_URL}]: ').strip() or ns.DEFAULT_URL
        token = getpass.getpass('Device token (fvn_..., input hidden): ').strip()
        try:
            me = ns.Server(url, token).me()
        except ns.requests.exceptions.SSLError:
            raise ns.SyncError('HTTPS certificate not trusted. On a company network run: pip install truststore  (then try again)')
        cols = {c['name']: c['encrypted'] for c in me['collections']}
        print(f'OK: this is device "{me["device"]}", folders: {", ".join(cols)}')
        cfg = ns.load_config() or {}
        cfg.update({'url': url, 'device': me['device'], 'token': ns.protect(token.encode())})
        ns.save_config(cfg)
        if cols.get('ii') and not cfg.get('ii_key'):
            _ask_key(cfg)
        print('\nFirst sync...')
        _sync()
        if input('\nAlso sync automatically every 5 minutes? [y/N] (otherwise only when you run p sync): ').strip().lower() in ('y', 'yes'):
            ns.install_task()
            print('Automatic sync is on (scheduled task ' + ns.TASK_NAME + ').')
    except (ns.SyncError, Exception) as e:
        print(f'\nSetup failed: {e}')
    _done()


def _ask_key(cfg):
    print('\nThis device may use ii, which is encrypted. It needs the ii key.')
    print('  1  I have the recovery phrase (another device already uses ii)')
    print('  2  Create a new key (ONLY on the very first device; it cannot read notes made with another key)')
    print('  3  Later (ii is not synced until then)')
    choice = input('Choice [1/2/3]: ').strip()
    if choice == '1':
        key = ns.key_from_phrase(getpass.getpass('Recovery phrase (input hidden): '))
    elif choice == '2':
        key = secrets.token_bytes(32)
        print('\nRECOVERY PHRASE - store it in your password manager NOW. Without it, ii cannot be')
        print('read if this laptop is lost. It is the key itself: never put it anywhere else.\n')
        print('   ' + ns.phrase_from_key(key) + '\n')
        if input('Type "saved" once it is in the password manager: ').strip().lower() != 'saved':
            print('Not saved: key discarded. Run "p sync key" again.')
            return
    else:
        return
    cfg['ii_key'] = ns.protect(key)
    ns.save_config(cfg)
    print('ii key stored (Windows DPAPI: only this Windows user can read it).')


def key(message: SubCommandMessage):
    '''
Add the ii key to this laptop, or show its recovery phrase to set up another device.
'''
    cfg = ns.load_config()
    if not cfg:
        print('Not set up yet. Run: p sync setup')
    elif not cfg.get('ii_key'):
        try:
            _ask_key(cfg)
        except ns.SyncError as e:
            print(e)
    elif input('Show the ii recovery phrase on screen? [y/N]: ').strip().lower() == 'y':
        print('\n   ' + ns.phrase_from_key(ns.get_key(cfg)) + '\n')
        input('Press Enter to clear the screen')
        os.system('cls')
    _done()


def status(message: SubCommandMessage):
    '''
Last sync, automatic sync on/off, which folders this device syncs.
'''
    cfg = ns.load_config()
    if not cfg:
        print('Not set up yet. Run: p sync setup')
        return _done()
    print(f'server:  {cfg["url"]}   device: {cfg.get("device")}')
    print(f'ii key:  {"yes" if cfg.get("ii_key") else "no"}')
    print(f'auto:    {"on, every 5 minutes" if ns.task_installed() else "off (p sync auto)"}')
    if os.path.isfile(ns.LAST_FILE):
        last = json.load(open(ns.LAST_FILE, encoding='utf-8'))
        print(f'last:    {last["at"]}  {"OK" if last["ok"] else "FAILED"}  {last["summary"]}  ({last["seconds"]} s)')
        for c in last.get('conflicts') or []:
            print(f'         conflict copy: python/{c}')
    print(f'log:     {ns.LOG_FILE}')
    _done()


def auto(message: SubCommandMessage):
    '''
Turn automatic sync (scheduled task, every 5 minutes) on or off.
'''
    if ns.task_installed():
        if input('Automatic sync is ON. Turn it off? [y/N]: ').strip().lower() == 'y':
            ns.uninstall_task()
            print('Automatic sync is off.')
    elif input('Automatic sync is OFF. Turn it on? [Y/n]: ').strip().lower() in ('', 'y', 'yes'):
        try:
            ns.install_task()
            print('Automatic sync is on.')
        except ns.SyncError as e:
            print(e)
    _done()

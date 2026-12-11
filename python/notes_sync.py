'''
Two-way sync of the private folders python/i, python/l, python/ii and python/cp with a
notes server (Family Vault notes API, see its NOTES.md for the API and formats).

- i and l are plain. ii is encrypted on this laptop before upload (AES-256-GCM,
  file names hidden too); the server never sees its content. Only devices that
  hold the ii key can read it. The work laptop has no ii key and no ii access.
- Server URL, device token and ii key are stored in %LOCALAPPDATA%/wrt-sync/config.json,
  token and key protected with Windows DPAPI (only this Windows user can read them).
- Per folder, the state of the last sync is kept in state-<col>.json; a three-way
  comparison (last sync / this laptop / server) decides what to upload, download
  or delete. If a file changed on both sides, the server's copy takes the name and
  this laptop's copy is kept next to it as <name>.conflict-<device>-<time><ext>.
- Safety stop: if more than half of the files of a folder (and at least 10) are gone
  locally, nothing is deleted and the run stops (run "p sync force" if intended).

Used by python/p/sync.py ("p sync ...") and by the scheduled task
("pythonw notes_sync.py auto"), which syncs every few minutes.
'''
import base64
import datetime
import hashlib
import json
import msvcrt
import os
import subprocess
import sys
import time

import requests

# Use the Windows certificate store (like browsers do), so HTTPS also works behind a
# company proxy that re-signs traffic with its own root certificate.
try:
    import truststore
    truststore.inject_into_ssl()
except ImportError:
    pass

PYTHON_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_DIR = os.path.join(os.environ.get('LOCALAPPDATA', os.path.expanduser('~')), 'wrt-sync')
CONFIG_FILE = os.path.join(STATE_DIR, 'config.json')
LOG_FILE = os.path.join(STATE_DIR, 'sync.log')
LOCK_FILE = os.path.join(STATE_DIR, 'sync.lock')
LAST_FILE = os.path.join(STATE_DIR, 'last-run.json')
TASK_NAME = 'WRT-NotesSync'
DEFAULT_URL = 'https://family.aryan.fi'
API = '/api/notes/v1'

# collection -> local folder (all under python/)
FOLDERS = {'i': 'i', 'l': 'l', 'ii': 'ii', 'cp': 'cp'}
SKIP_DIRS = {'__pycache__', '.stfolder', '.stversions', '.git'}
SKIP_FILES = {'.stignore', 'desktop.ini', 'thumbs.db'}
SKIP_PREFIXES = ('~syncthing~', '.syncthing.', '~$')
MAGIC = b'FVN1'
# Small encrypted note every ii device must be able to open; a device with a wrong
# key stops instead of uploading notes nobody else can read. Never written to disk.
KEY_CHECK_PATH = '.wrt-key-check'
DELETE_GUARD_MIN = 10


class SyncError(Exception):
    pass


# ------------------------------------------------------------------ logging --

_log_lines = []


def log(msg, quiet=False):
    line = f'{datetime.datetime.now():%Y-%m-%d %H:%M:%S}  {msg}'
    _log_lines.append(line)
    if not quiet:
        print(msg, flush=True)
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        if os.path.isfile(LOG_FILE) and os.path.getsize(LOG_FILE) > 1024 * 1024:
            with open(LOG_FILE, encoding='utf-8', errors='replace') as fh:
                tail = fh.readlines()[-2000:]
            with open(LOG_FILE, 'w', encoding='utf-8') as fh:
                fh.writelines(tail)
        with open(LOG_FILE, 'a', encoding='utf-8') as fh:
            fh.write(line + '\n')
    except OSError:
        pass


# ------------------------------------------------------------------- DPAPI --

def protect(data: bytes) -> str:
    import win32crypt
    return base64.b64encode(win32crypt.CryptProtectData(data, 'wrt-sync', None, None, None, 0)).decode()


def unprotect(text: str) -> bytes:
    import win32crypt
    return win32crypt.CryptUnprotectData(base64.b64decode(text), None, None, None, 0)[1]


# ------------------------------------------------------------------ config --

def load_config():
    if not os.path.isfile(CONFIG_FILE):
        return None
    with open(CONFIG_FILE, encoding='utf-8') as fh:
        return json.load(fh)


def save_config(cfg):
    os.makedirs(STATE_DIR, exist_ok=True)
    tmp = CONFIG_FILE + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as fh:
        json.dump(cfg, fh, indent=2)
    os.replace(tmp, CONFIG_FILE)


def get_token(cfg):
    return unprotect(cfg['token']).decode()


def get_key(cfg):
    return unprotect(cfg['ii_key']) if cfg.get('ii_key') else None


# ------------------------------------------------------------------ crypto --

def phrase_from_key(key: bytes) -> str:
    b32 = base64.b32encode(key).decode().rstrip('=')
    return '-'.join(b32[i:i + 4] for i in range(0, len(b32), 4))


def key_from_phrase(phrase: str) -> bytes:
    s = ''.join(ch for ch in phrase.upper() if ch.isalnum())
    s += '=' * (-len(s) % 8)
    try:
        key = base64.b32decode(s)
    except Exception:
        raise SyncError('That is not a valid recovery phrase.')
    if len(key) != 32:
        raise SyncError('That is not a valid recovery phrase (wrong length).')
    return key


class Cipher:
    '''ii format: FVN1 | nonce(12) | AES-256-GCM(plaintext, aad = FVN1|col|id).
    plaintext = len(header) as 4-byte big-endian | header JSON {path, mtime} | file bytes.'''

    def __init__(self, key: bytes, col: str):
        from cryptography.hazmat.primitives import hashes, hmac
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        from cryptography.hazmat.primitives.kdf.hkdf import HKDF

        def derive(info):
            return HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=info).derive(key)

        self._id_key = derive(b'fvn1 id')
        self._aes = AESGCM(derive(b'fvn1 enc'))
        self.col = col
        self._hmac_mod, self._hashes = hmac, hashes

    def note_id(self, path: str) -> str:
        h = self._hmac_mod.HMAC(self._id_key, self._hashes.SHA256())
        h.update(path.encode('utf-8'))
        return base64.urlsafe_b64encode(h.finalize()).decode().rstrip('=')

    def _aad(self, note_id):
        return MAGIC + self.col.encode() + note_id.encode()

    def seal(self, note_id: str, path: str, mtime_ms: int, content: bytes) -> bytes:
        header = json.dumps({'path': path, 'mtime': mtime_ms}, ensure_ascii=False).encode('utf-8')
        plain = len(header).to_bytes(4, 'big') + header + content
        nonce = os.urandom(12)
        return MAGIC + nonce + self._aes.encrypt(nonce, plain, self._aad(note_id))

    def seal_meta(self, note_id: str, path: str, size: int, mtime_ms: int) -> str:
        '''Small label for listings (X-Note-Meta): base64url(nonce | GCM(json{path,size,mtime}, aad=FVN1meta|col|id)).'''
        nonce = os.urandom(12)
        body = json.dumps({'path': path, 'size': size, 'mtime': mtime_ms}, ensure_ascii=False).encode('utf-8')
        sealed = nonce + self._aes.encrypt(nonce, body, b'FVN1meta' + self.col.encode() + note_id.encode())
        return base64.urlsafe_b64encode(sealed).decode().rstrip('=')

    def open_meta(self, note_id: str, meta: str):
        raw = base64.urlsafe_b64decode(meta + '=' * (-len(meta) % 4))
        body = self._aes.decrypt(raw[:12], raw[12:], b'FVN1meta' + self.col.encode() + note_id.encode())
        return json.loads(body.decode('utf-8'))

    def open(self, note_id: str, blob: bytes):
        if blob[:4] != MAGIC or len(blob) < 4 + 12 + 16:
            raise SyncError(f'{self.col}/{note_id}: not an encrypted note')
        try:
            plain = self._aes.decrypt(blob[4:16], blob[16:], self._aad(note_id))
        except Exception:
            raise SyncError(f'{self.col}/{note_id}: cannot decrypt (wrong key, or the note was tampered with)')
        n = int.from_bytes(plain[:4], 'big')
        header = json.loads(plain[4:4 + n].decode('utf-8'))
        if self.note_id(header['path']) != note_id:
            raise SyncError(f'{self.col}/{note_id}: path does not match its id')
        return header['path'], header.get('mtime'), plain[4 + n:]


class Plain:
    '''i, l: blob = file bytes, id = base64url(path).'''

    def note_id(self, path):
        return base64.urlsafe_b64encode(path.encode('utf-8')).decode().rstrip('=')

    def path_of(self, note_id):
        return base64.urlsafe_b64decode(note_id + '=' * (-len(note_id) % 4)).decode('utf-8')


# ------------------------------------------------------------------ server --

class Server:
    def __init__(self, url, token):
        self.base = url.rstrip('/') + API
        self.s = requests.Session()
        self.s.headers['Authorization'] = f'Bearer {token}'

    def _check(self, r, ok=(200,)):
        if r.status_code in ok:
            return r
        try:
            msg = r.json().get('error', r.text)
        except ValueError:
            msg = r.text[:200]
        raise SyncError(f'server said {r.status_code}: {msg}')

    def me(self):
        return self._check(self.s.get(self.base + '/me', timeout=20)).json()

    def changes(self, col, since):
        return self._check(self.s.get(f'{self.base}/{col}', params={'since': since}, timeout=60)).json()

    def get(self, col, note_id):
        r = self._check(self.s.get(f'{self.base}/{col}/{note_id}', timeout=(15, 600)))
        return r.content, int(r.headers['X-Version'])

    def put(self, col, note_id, blob, base, meta=None):
        headers = {'If-Match': str(base), 'Content-Type': 'application/octet-stream',
                   'X-Content-SHA256': hashlib.sha256(blob).hexdigest()}
        if meta:
            headers['X-Note-Meta'] = meta
        r = self.s.put(f'{self.base}/{col}/{note_id}', data=blob, timeout=(15, 900), headers=headers)
        if r.status_code == 409:
            return None, r.json()
        return self._check(r).json(), None

    def delete(self, col, note_id, base):
        r = self.s.delete(f'{self.base}/{col}/{note_id}', headers={'If-Match': str(base)}, timeout=30)
        if r.status_code == 409:
            return None, r.json()
        if r.status_code == 404:
            return {'version': base}, None
        return self._check(r).json(), None


# ------------------------------------------------------------------- local --

def sha256_file(path):
    h = hashlib.sha256()
    with open(path, 'rb') as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def scan(folder):
    '''-> {relative/path: (abs_path, size, mtime_ns)}'''
    out = {}
    if not os.path.isdir(folder):
        return out
    for root, dirs, files in os.walk(folder):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for name in files:
            low = name.lower()
            if low in SKIP_FILES or low.startswith(SKIP_PREFIXES) or low.endswith('.wrtsync-tmp'):
                continue
            full = os.path.join(root, name)
            rel = os.path.relpath(full, folder).replace(os.sep, '/')
            st = os.stat(full)
            out[rel] = (full, st.st_size, st.st_mtime_ns)
    return out


def safe_target(folder, rel):
    if not rel or rel.startswith('/') or ':' in rel or '\\' in rel or any(p in ('', '.', '..') for p in rel.split('/')):
        raise SyncError(f'refusing unsafe path from server: {rel!r}')
    return os.path.join(folder, *rel.split('/'))


def write_file(folder, rel, content, mtime_ms=None):
    target = safe_target(folder, rel)
    os.makedirs(os.path.dirname(target), exist_ok=True)
    tmp = target + '.wrtsync-tmp'
    with open(tmp, 'wb') as fh:
        fh.write(content)
    if mtime_ms:
        os.utime(tmp, ns=(int(mtime_ms) * 1_000_000, int(mtime_ms) * 1_000_000))
    os.replace(tmp, target)
    st = os.stat(target)
    return st.st_size, st.st_mtime_ns


def remove_file(folder, rel):
    target = safe_target(folder, rel)
    if os.path.isfile(target):
        os.remove(target)
    # drop now-empty parent folders (not the collection folder itself)
    d = os.path.dirname(target)
    while os.path.normcase(d) != os.path.normcase(folder) and os.path.isdir(d) and not os.listdir(d):
        os.rmdir(d)
        d = os.path.dirname(d)


def conflict_name(rel, device):
    stem, ext = os.path.splitext(rel)
    safe_dev = ''.join(ch if ch.isalnum() or ch in '-_' else '_' for ch in device)
    return f'{stem}.conflict-{safe_dev}-{datetime.datetime.now():%Y%m%d-%H%M%S}{ext}'


# -------------------------------------------------------------------- sync --

class CollectionSync:
    def __init__(self, server, col, key, device, force=False):
        self.server, self.col, self.device, self.force = server, col, device, force
        self.folder = os.path.join(PYTHON_DIR, FOLDERS[col])
        self.enc = Cipher(key, col) if key else None
        self.plain = Plain()
        self.state_file = os.path.join(STATE_DIR, f'state-{col}.json')
        self.state = {'seq': 0, 'files': {}}
        if os.path.isfile(self.state_file):
            with open(self.state_file, encoding='utf-8') as fh:
                self.state = json.load(fh)
        self.files = self.state['files']
        self.counts = {'up': 0, 'down': 0, 'deleted_remote': 0, 'deleted_local': 0, 'conflicts': 0}
        self.conflicts = []
        self.errors = 0
        self._dirty = 0

    def note_id(self, rel):
        return self.enc.note_id(rel) if self.enc else self.plain.note_id(rel)

    def save_state(self, force=False):
        self._dirty += 1
        if not force and self._dirty < 25:
            return
        self._dirty = 0
        tmp = self.state_file + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as fh:
            json.dump(self.state, fh)
        os.replace(tmp, self.state_file)

    # -- blobs --
    def seal(self, note_id, rel, content, mtime_ns):
        if self.enc:
            return self.enc.seal(note_id, rel, mtime_ns // 1_000_000, content)
        return content

    def unseal(self, note_id, blob):
        if self.enc:
            return self.enc.open(note_id, blob)
        return self.plain.path_of(note_id), None, blob

    # -- actions --
    def remember(self, note_id, rel, version, sha, size, mtime_ns, meta=True):
        self.files[note_id] = {'path': rel, 'version': version, 'sha': sha, 'size': size, 'mtime': mtime_ns}
        if self.enc and meta:
            self.files[note_id]['m'] = 1  # the server has the encrypted label for this version
        self.save_state()

    def upload(self, note_id, rel, base):
        full = safe_target(self.folder, rel)
        with open(full, 'rb') as fh:
            content = fh.read()
        st = os.stat(full)
        sha = hashlib.sha256(content).hexdigest()
        meta = self.enc.seal_meta(note_id, rel, len(content), st.st_mtime_ns // 1_000_000) if self.enc else None
        res, conflict = self.server.put(self.col, note_id, self.seal(note_id, rel, content, st.st_mtime_ns), base, meta)
        if conflict:
            return self.both_changed(note_id, rel, sha, conflict)
        self.remember(note_id, rel, res['version'], sha, st.st_size, st.st_mtime_ns)
        self.counts['up'] += 1
        log(f'  up    {self.col}/{rel}', quiet=True)

    def download(self, note_id, expected_rel=None):
        blob, version = self.server.get(self.col, note_id)
        rel, mtime_ms, content = self.unseal(note_id, blob)
        size, mtime_ns = write_file(self.folder, rel, content, mtime_ms)
        if expected_rel and expected_rel != rel:
            log(f'  note: {self.col}/{expected_rel} is now {rel} on the server')
        self.remember(note_id, rel, version, hashlib.sha256(content).hexdigest(), size, mtime_ns)
        self.counts['down'] += 1
        log(f'  down  {self.col}/{rel}', quiet=True)

    def both_changed(self, note_id, rel, local_sha, remote):
        '''Changed here and on the server. remote: {version, hash, deleted}.'''
        if remote.get('deleted'):
            # Edit beats delete: put it back.
            return self.upload(note_id, rel, remote['version'])
        if not self.enc and remote.get('hash') == local_sha:
            st = os.stat(safe_target(self.folder, rel))
            self.remember(note_id, rel, remote['version'], local_sha, st.st_size, st.st_mtime_ns)
            return
        blob, version = self.server.get(self.col, note_id)
        r_rel, mtime_ms, content = self.unseal(note_id, blob)
        if hashlib.sha256(content).hexdigest() == local_sha:
            st = os.stat(safe_target(self.folder, rel))
            self.remember(note_id, rel, version, local_sha, st.st_size, st.st_mtime_ns)
            return
        # Real conflict: keep ours under a new name, take the server's under the original name.
        cname = conflict_name(rel, self.device)
        os.replace(safe_target(self.folder, rel), safe_target(self.folder, cname))
        size, mtime_ns = write_file(self.folder, r_rel, content, mtime_ms)
        self.remember(note_id, r_rel, version, hashlib.sha256(content).hexdigest(), size, mtime_ns)
        self.counts['conflicts'] += 1
        self.conflicts.append(f'{self.col}/{cname}')
        log(f'  CONFLICT {self.col}/{rel}: server copy kept, this laptop\'s copy saved as {cname}')
        self.upload(self.note_id(cname), cname, 0)

    def check_key(self):
        '''Encrypted collections: make sure this device's key is the one the others use.'''
        cid = self.enc.note_id(KEY_CHECK_PATH)
        try:
            blob, _ = self.server.get(self.col, cid)
        except SyncError as e:
            if '404' not in str(e):
                raise
            if self.server.changes(self.col, 0)['items']:
                raise SyncError(f'{self.col}: the key on this laptop does not match the key the other devices use. '
                                'Nothing was synced. Fix it with: p sync key (enter the correct recovery phrase)')
            # First device: create the check note.
            self.server.put(self.col, cid, self.enc.seal(cid, KEY_CHECK_PATH, 0, b'ok'), 0)
            return cid
        self.enc.open(cid, blob)  # raises if the key is wrong
        return cid

    def run(self):
        os.makedirs(self.folder, exist_ok=True)
        skip_id = self.check_key() if self.enc else None
        changes = self.server.changes(self.col, self.state['seq'])
        remote = {it['id']: it for it in changes['items'] if it['id'] != skip_id
                  and not (it['id'] in self.files and self.files[it['id']]['version'] == it['version'])}

        local = {}
        for rel, info in scan(self.folder).items():
            nid = self.note_id(rel)
            if len(nid) > 256:
                log(f'  skip  {self.col}/{rel}: path too long to sync')
                continue
            local[nid] = (rel,) + info

        gone = [nid for nid in self.files if nid not in local and nid not in remote]
        if not self.force and len(self.files) >= DELETE_GUARD_MIN and len(gone) > len(self.files) / 2:
            raise SyncError(f'{self.col}: {len(gone)} of {len(self.files)} files are missing locally. '
                            'Stopped without deleting anything. If that is intended: p sync force')

        for nid in sorted(set(local) | set(self.files) | set(remote)):
            st, r, l = self.files.get(nid), remote.get(nid), local.get(nid)
            try:
                self.one(nid, st, r, l)
            except SyncError as e:
                log(f'  error {self.col}: {e}')
                self.errors += 1
            except (OSError, requests.RequestException) as e:
                log(f'  error {self.col}/{(l or [None])[0] or nid}: {e}')
                self.errors += 1

        if self.enc and not self.errors:
            self.backfill_meta(local)
        if not self.errors:
            self.state['seq'] = changes['seq']
        self.save_state(force=True)

    def backfill_meta(self, local):
        '''Notes uploaded before labels existed: upload them once more, now with the label.'''
        todo = [nid for nid, st in self.files.items() if not st.get('m') and nid in local]
        if todo:
            log(f'  {self.col}: adding encrypted labels to {len(todo)} notes', quiet=True)
        for nid in todo:
            try:
                self.upload(nid, self.files[nid]['path'], self.files[nid]['version'])
                self.counts['up'] -= 1  # not a change of content
            except (SyncError, OSError, requests.RequestException) as e:
                log(f'  error {self.col}: label for {self.files[nid]["path"]}: {e}')
                self.errors += 1
                return

    def local_changed(self, nid, st, l):
        '''-> (changed, sha) for an existing local file.'''
        rel, full, size, mtime = l
        if st and st['size'] == size and st['mtime'] == mtime and st['path'] == rel:
            return False, st['sha']
        sha = sha256_file(full)
        if st and st['sha'] == sha:
            st['mtime'], st['size'], st['path'] = mtime, size, rel  # only touched
            return False, sha
        return True, sha

    def one(self, nid, st, r, l):
        changed, sha = self.local_changed(nid, st, l) if l else (False, None)
        if r is None:                                   # server unchanged since last sync
            if l and changed:
                self.upload(nid, l[0], st['version'] if st else 0)
            elif st and not l:                          # deleted here
                res, conflict = self.server.delete(self.col, nid, st['version'])
                if conflict:                            # changed there meanwhile: take it back
                    return self.download(nid, st['path'])
                del self.files[nid]
                self.save_state()
                self.counts['deleted_remote'] += 1
                log(f'  del>  {self.col}/{st["path"]}', quiet=True)
            return
        if r['deleted']:                                # deleted on the server
            if l and changed:
                return self.upload(nid, l[0], r['version'])   # edit beats delete
            if l:
                remove_file(self.folder, l[0])
                self.counts['deleted_local'] += 1
                log(f'  <del  {self.col}/{l[0]}', quiet=True)
            self.files.pop(nid, None)
            self.save_state()
            return
        if not l or not changed:                        # changed (or new) on the server only
            return self.download(nid, st['path'] if st else None)
        self.both_changed(nid, l[0], sha, {'version': r['version'], 'hash': r['hash'], 'deleted': False})


def sync_all(force=False, quiet=False):
    cfg = load_config()
    if not cfg:
        raise SyncError('Not set up yet. Run: p sync setup')
    server = Server(cfg['url'], get_token(cfg))
    try:
        me = server.me()
    except requests.exceptions.SSLError as e:
        raise SyncError(f'HTTPS certificate not trusted ({e.__class__.__name__}). On a company network: pip install truststore')
    key = get_key(cfg)
    total = {'up': 0, 'down': 0, 'deleted_remote': 0, 'deleted_local': 0, 'conflicts': 0, 'errors': 0}
    conflicts, skipped = [], []
    for c in me['collections']:
        col = c['name']
        if col not in FOLDERS:
            continue
        if c['encrypted'] and not key:
            skipped.append(col)
            continue
        cs = CollectionSync(server, col, key if c['encrypted'] else None, me['device'], force)
        cs.run()
        for k, v in cs.counts.items():
            total[k] += v
        total['errors'] += cs.errors
        conflicts += cs.conflicts
        log(f'{col}: up {cs.counts["up"]}, down {cs.counts["down"]}, deleted there {cs.counts["deleted_remote"]}, '
            f'deleted here {cs.counts["deleted_local"]}, conflicts {cs.counts["conflicts"]}, errors {cs.errors}', quiet=quiet)
    if skipped:
        log(f'not synced (no key on this laptop): {", ".join(skipped)}. Add it with: p sync key', quiet=quiet)
    return total, conflicts


def run_locked(force=False, quiet=False):
    '''Run one sync unless another one is running. Returns (ok, summary).'''
    os.makedirs(STATE_DIR, exist_ok=True)
    fh = open(LOCK_FILE, 'a+')
    try:
        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        fh.close()
        log('another sync is running; skipped', quiet=quiet)
        return False, 'another sync is running'
    started = time.time()
    try:
        total, conflicts = sync_all(force=force, quiet=quiet)
        ok = total['errors'] == 0
        summary = (f'up {total["up"]}, down {total["down"]}, deleted {total["deleted_remote"] + total["deleted_local"]}, '
                   f'conflicts {total["conflicts"]}, errors {total["errors"]}')
    except (SyncError, requests.RequestException, OSError) as e:
        ok, conflicts, summary = False, [], f'FAILED: {e}'
        log(summary, quiet=quiet)
    finally:
        try:
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        fh.close()
    with open(LAST_FILE, 'w', encoding='utf-8') as out:
        json.dump({'at': datetime.datetime.now().isoformat(timespec='seconds'), 'ok': ok, 'summary': summary,
                   'seconds': round(time.time() - started, 1), 'conflicts': conflicts}, out, indent=2)
    if quiet and (conflicts or not ok):
        notify('Notes sync: ' + ('conflict in ' + ', '.join(conflicts) if conflicts else summary))
    return ok, summary


def notify(text):
    try:
        from windows_toasts import Toast, WindowsToaster
        toast = Toast()
        toast.text_fields = [text[:200]]
        WindowsToaster('WindowsRunTool').show_toast(toast)
    except Exception:
        pass


# ------------------------------------------------------------- scheduling --

def install_task(minutes=5):
    pyw = os.path.join(os.path.dirname(sys.executable), 'pythonw.exe')
    if not os.path.isfile(pyw):
        pyw = sys.executable
    cmd = f'"{pyw}" "{os.path.abspath(__file__)}" auto'
    r = subprocess.run(['schtasks', '/Create', '/F', '/SC', 'MINUTE', '/MO', str(minutes), '/TN', TASK_NAME, '/TR', cmd],
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise SyncError('Could not create the scheduled task: ' + (r.stderr or r.stdout).strip())


def uninstall_task():
    r = subprocess.run(['schtasks', '/Delete', '/F', '/TN', TASK_NAME], capture_output=True, text=True)
    return r.returncode == 0


def task_installed():
    return subprocess.run(['schtasks', '/Query', '/TN', TASK_NAME], capture_output=True, text=True).returncode == 0


if __name__ == '__main__':
    if len(sys.argv) > 1 and sys.argv[1] == 'auto':
        run_locked(quiet=True)

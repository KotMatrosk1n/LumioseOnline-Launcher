"""Signed release updates for the Lumiose launcher (stdlib only; contract: coord/release_manifest_spec.md).

Every start (launcher_app.main calls run(); the boot shim has already counted the start):
  1. boot.finish_journal() undoes an interrupted launcher apply (run() also does this first);
  2. release.json + release.json.sig: RSA-2048 / PKCS#1 v1.5 / SHA-256 over the exact bytes; channel bound; seq floor;
  3. channel (lumiose/channel.txt): live (default), beta, test, off. test and off fetch nothing and keep the mod and relay;
  4. launcher files (tools/lumiose/<name>.py, never the boot shim or a stdlib name) that differ: staged, byte- and
     compile-checked, applied with a journal, the Python layer restarts once. A failed stage stops here (no mod);
  5. the mod (subsdk9) to the card only when the release is newer than the card's prepared mod;
  6. the map pack over HTTPS: romfs.manifest removed before any file changes, written last;
  7. launcher.json and the relay address, from the verified release or the last verified state.

Outcomes: a fault (signature, manifest, a bad launcher file, an apply that was undone, an unexpected error) counts against a
waiting launcher update. An error (site unreachable, a download, a skipped stage) is neutral: the update is kept, not proven.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import shutil
import struct
import sys
import time
import urllib.request
from dataclasses import dataclass, field
from http.client import HTTPException
from pathlib import Path

import boot  # stable core: journal, rollback, start counting (standard library only)

# The public half of the key that signs mod updates (RSA-2048). Public values only; the private key is never in the launcher.
PUBLIC_KEY_N = 'bd8f0687e868978ae0af6f9924ab9eba3534e9a3ffaab92ac8df0509a675a77ab3674d4709321a0536105465957e86d57f963d760659d482ab8216feb4479cec99894bfd393a725c786cd39275862e74e2df5ac9f4e701ed07c18b79f119480c4cb491f31671f1b5a5ee00ba0370028d2434c8df3c557c80204e7177f85045d2e84643af420f80b8c5986d246789cd5971da7d7c27f60a05413a5195e3e10bb87e58bb9ace7cea2e15fd547a694901abb8c6e80b751190665124df4c46385b70d2c5c83f5864722a7d8dbc6db8587d51c2d73200c8248c671decb651ca07557f9d0273b6d2accb2694323bc3f25eece76293bc0b41717b53d6a9303fcbb1abb5'
PUBLIC_KEY_E = 65537

DEFAULT_RELEASE_BASE = 'https://lumioseonline.site/downloads/release/'
CHANNEL = 'live'
CHANNELS = ('live', 'beta', 'test', 'off')
WINDOWS = sys.platform == 'win32'
MANIFEST_NAME = 'release.json'
SIGNATURE_NAME = 'release.json.sig'
SIG_LEN = 256
DIGEST_INFO_SHA256 = bytes.fromhex('3031300d060960864801650304020105000420')

# Shipped with this build; the publisher sets them. MIN_SEQ refuses an old signed manifest on a fresh install.
MIN_SEQ = 1
BUILD_LAUNCHER_REV = 1
GAME_EXE = 'lasrecomp.exe'

MANIFEST_MAX = 1 << 20
MOD_SIZE_MAX = 16 << 20
LAUNCHER_FILE_MAX = 4 << 20
PACK_FILE_MAX = 16 << 20
PACK_MANIFEST_MAX = 65536
PACK_FILES_MAX = 250
PACK_MAGIC = b'LUMF'
PACK_PREFIXES = ('world/ik_scene/field/unity_output/lumiose_custom_/', 'field/model/lumiose_custom/')
PACK_EXTS = ('.bntx', '.trcol', '.trins', '.trmbf', '.trmdl', '.trmsh', '.trmtr', '.trscn')
PACK_CHARS = re.compile(r'[A-Za-z0-9_./-]+')

CARD_DIR = ('save', 'sdcard')                       # the SD card folder, relative to the install root
MOD_CARD_FILE = 'atmosphere/contents/0100F43008C44000/exefs/subsdk9'
LAUNCHER_RE = re.compile(r'tools/lumiose/([A-Za-z0-9][A-Za-z0-9_.-]{0,80})\.py')
STABLE_NAMES = {p.rsplit('/', 1)[1][:-3].lower() for p in boot.STABLE_FILES}   # entry, boot: never replaced
STDLIB_NAMES = {n.lower() for n in sys.stdlib_module_names}                    # json.py, os.py ... would shadow the stdlib
DEVICE_NAME = re.compile(r'(con|prn|aux|nul|com[0-9]|lpt[0-9])')               # Windows device names
RELAY_RE = re.compile(r'[A-Za-z0-9.-]{1,253}:[0-9]{1,5}')
VERSION_RE = re.compile(r'[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}')
WORK_REL = boot.WORK_REL
STATE_REL = boot.STATE_REL


class UpdateError(RuntimeError):
    pass


@dataclass(frozen=True)
class WindowsRecompOffer:
    path: Path
    version_code: int
    sha256: str


@dataclass
class Result:
    online: bool = False          # a release was read and its signature verified this start
    restart: bool = False         # the launcher files changed: the caller starts the Python layer again
    version: str = ''             # the mod's number, the one the launcher shows
    version_code: int = 0
    seq: int = 0
    server: str = ''              # relay address: the verified release's, else the last verified one, else ''
    mod_ready: bool = False       # the card holds the release's subsdk9
    notes: str = ''
    channel: str = CHANNEL
    fault: str = ''               # launcher-side: counts against a waiting launcher update
    launcher_error: bool = False  # a launcher file could not be fetched or applied (neutral, not a fault)
    errors: list = field(default_factory=list)   # the rest: mod, pack, a skipped game-running stage (logged, not blocking)
    messages: list = field(default_factory=list)
    windows_recomp: WindowsRecompOffer | None = None

    @property
    def verified(self) -> bool:
        """The update path worked this start: a signed release was read, the launcher code ran, and no launcher file
        failed. A mod or pack error does not count against it (the launcher itself is fine)."""
        return self.online and not self.fault and not self.launcher_error and not self.restart


# ---------- paths and small file helpers ----------

def _work(root: Path) -> Path:
    return root / WORK_REL


def _card(root: Path) -> Path:
    return root.joinpath(*CARD_DIR)


def _is_link(path: Path) -> bool:
    if path.is_symlink():
        return True
    if os.name == 'nt':
        try:
            return bool(getattr(os.lstat(path), 'st_file_attributes', 0) & 0x400)  # reparse point: symlink or junction
        except OSError:
            return False
    return False


def _check_dest(dest: Path, root: Path | None = None) -> None:
    """Refuse a target that is a folder or a link, or that sits below a link inside the install root."""
    if _is_link(dest) or (dest.exists() and dest.is_dir()):
        raise UpdateError('an update target is a folder or a link: ' + dest.name)
    if root is not None:
        for parent in dest.parents:
            if parent == root:
                break
            if _is_link(parent):
                raise UpdateError('an update target sits below a link')


def _read_json(path: Path, default=None):
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return default


def _replace(src: Path, dest: Path) -> None:
    try:
        os.replace(src, dest)
    except PermissionError:
        # Windows: a file that is in use cannot be overwritten but can be renamed; the new copy takes its name.
        old = dest.with_name(dest.name + '.old')
        old.unlink(missing_ok=True)
        os.replace(dest, old)
        os.replace(src, dest)


def _write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.tmp')
    with tmp.open('wb') as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    _replace(tmp, path)


def _write_json(path: Path, obj) -> None:
    _write_bytes(path, (json.dumps(obj, indent=1, sort_keys=True) + '\n').encode('utf-8'))


def _file_sha(path: Path) -> str:
    h = hashlib.sha256()
    with path.open('rb') as f:
        for block in iter(lambda: f.read(1 << 20), b''):
            h.update(block)
    return h.hexdigest()


def _matches(path: Path, sha: str, size: int) -> bool:
    try:
        if not path.is_file() or path.stat().st_size != size:
            return False
    except OSError:
        return False
    return _file_sha(path) == sha


def _state(root: Path) -> dict:
    try:
        data = _read_json(root / STATE_REL, {})
    except (ValueError, OSError):
        return {}  # a damaged or locked state counts as none; the seq floor still applies
    return data if isinstance(data, dict) else {}


def _save_state(root: Path, state: dict) -> None:
    _write_json(root / STATE_REL, state)


def server_from_state(root) -> str:
    return _state(Path(root)).get('server', '') or ''


def _decode_text(raw: bytes):
    """Text of a channel file: UTF-8 (with or without BOM), UTF-16 (with BOM or without), else None."""
    if raw[:2] in (b'\xff\xfe', b'\xfe\xff'):
        try:
            return raw.decode('utf-16')
        except UnicodeDecodeError:
            return None
    if raw[:3] == b'\xef\xbb\xbf':
        raw = raw[3:]
    if b'\x00' in raw:
        try:
            return raw.decode('utf-16-le')
        except UnicodeDecodeError:
            return None
    try:
        return raw.decode('utf-8')
    except UnicodeDecodeError:
        return None


def _channel_word(text: str) -> str:
    """The first word on the first line that has one: '#' starts a comment, case and spaces do not matter."""
    for line in text.splitlines():
        word = line.split('#', 1)[0].strip().lower()
        if word:
            return word
    return ''


def saved_channel(root):
    """The channel the last start used (lumiose/launcher-state.json), or None."""
    kept = _state(Path(root)).get('channel')
    return kept if kept in CHANNELS else None


def _kept_channel(root) -> str:
    """The channel in use: the one saved by the last start that read a valid channel (default live when none)."""
    kept = _state(Path(root)).get('channel')
    return kept if kept in CHANNELS else CHANNEL


def read_channel(root, log=None) -> str:
    """lumiose/channel.txt: live, beta, test or off. A file that is not understood keeps the channel in use (not live).
    A missing file also keeps the channel in use, so a test install whose file was deleted stays a test install."""
    base = Path(root) / 'lumiose'
    if log is not None and (base / 'channel.txt.txt').exists():
        log('lumiose/channel.txt.txt is not used: rename it to channel.txt (Notepad adds the second .txt).')
    try:
        raw = (base / 'channel.txt').read_bytes()
    except FileNotFoundError:
        return CHANNEL  # deleted: back to the default, live (launcher_app says so on the console)
    except OSError as exc:
        if log is not None:
            log('lumiose/channel.txt could not be read (%s): keeping the channel in use.' % exc)
        return _kept_channel(root)
    text = _decode_text(raw)
    word = _channel_word(text) if text is not None else ''
    if word in CHANNELS:
        return word
    kept = _kept_channel(root)
    if log is not None:
        log('lumiose/channel.txt is not understood (%r): keeping the channel in use (%s).' % (word[:24], kept))
    return kept


def active_mod_version(root) -> int | None:
    """The version of the mod prepared on this install (lumiose/update-state.json), as the release's version_code."""
    data = _read_json(Path(root) / 'lumiose' / 'update-state.json', None)
    version = data.get('version') if isinstance(data, dict) else None
    if isinstance(version, list) and len(version) == 4 and all(type(x) is int and 0 <= x <= 255 for x in version):
        return (version[0] << 24) | (version[1] << 16) | (version[2] << 8) | version[3]
    return None


def _version_text(code: int) -> str:
    return '%d.%d.%d.%d' % (code >> 24, (code >> 16) & 255, (code >> 8) & 255, code & 255)


def game_running(root) -> bool:
    """True only for a game that is running: Windows refuses write access to a running exe with a sharing violation
    (error 32). A read-only or access-denied file (error 5) is not a running game. Asked of the OS with GetLastError,
    because Python's PermissionError does not reliably carry the Windows code."""
    if os.name != 'nt':
        return False
    import ctypes
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.CreateFileW.restype = ctypes.c_void_p
    kernel.CreateFileW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
                                   ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p]
    generic_write, share_all, open_existing, normal = 0x40000000, 0x7, 3, 0x80
    handle = kernel.CreateFileW(str(Path(root) / GAME_EXE), generic_write, share_all, None, open_existing, normal, None)
    if handle is not None and handle != ctypes.c_void_p(-1).value:
        kernel.CloseHandle(ctypes.c_void_p(handle))
        return False
    return ctypes.get_last_error() == 32


def _url_ok(url, allow_http: bool) -> bool:
    if not isinstance(url, str):
        return False
    if url.startswith('https://'):
        return True
    return allow_http and url.startswith(('http://127.0.0.1:', 'http://localhost:'))


def _safe_rel(rel, limit=200) -> str:
    if not isinstance(rel, str) or not rel or len(rel) > limit or not rel.isascii():
        raise UpdateError('manifest path is not allowed')
    if '\\' in rel or rel.startswith('/') or ':' in rel or any(ord(c) < 32 for c in rel):
        raise UpdateError('manifest path is not allowed')
    if any(part in ('', '.', '..') for part in rel.split('/')):
        raise UpdateError('manifest path is not allowed')
    return rel


def launcher_path_ok(rel) -> bool:
    """tools/lumiose/<name>.py: not a test, not the boot shim or core (any case), not a stdlib or device name."""
    try:
        rel = _safe_rel(rel, 120)
    except UpdateError:
        return False
    m = LAUNCHER_RE.fullmatch(rel)
    if not m:
        return False
    name = m.group(1)
    low = name.lower()
    if name.endswith('.') or low.startswith('test_') or low in STABLE_NAMES or low in STDLIB_NAMES:
        return False
    return DEVICE_NAME.fullmatch(low) is None


PACK_PREFIX_OK = PACK_PREFIXES


def pack_path_ok(rel) -> bool:
    try:
        rel = _safe_rel(rel)
    except UpdateError:
        return False
    if not PACK_CHARS.fullmatch(rel) or not rel.startswith(PACK_PREFIX_OK) or not rel.endswith(PACK_EXTS):
        return False
    for part in rel.split('/'):
        if part.endswith('.') or DEVICE_NAME.fullmatch(part.split('.')[0].lower()):
            return False
    return True


def _hex64(value, what) -> str:
    if not isinstance(value, str) or not re.fullmatch(r'[0-9a-f]{64}', value):
        raise UpdateError(what + ' is not a SHA-256')
    return value


def _int(value, what, low, high) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or not low <= value <= high:
        raise UpdateError(what + ' is out of range')
    return value


def _pkcs1_block(digest: bytes, k: int) -> bytes:
    t = DIGEST_INFO_SHA256 + digest
    return b'\x00\x01' + b'\xff' * (k - 3 - len(t)) + b'\x00' + t


def verify_signature(data: bytes, signature: bytes, n_hex: str = PUBLIC_KEY_N, e: int = PUBLIC_KEY_E) -> bool:
    n = int(n_hex, 16)
    k = (n.bit_length() + 7) // 8
    if len(signature) != k:
        return False
    s = int.from_bytes(signature, 'big')
    if s >= n:
        return False
    em = pow(s, e, n).to_bytes(k, 'big')
    return hmac.compare_digest(em, _pkcs1_block(hashlib.sha256(data).digest(), k))


def parse_manifest(data: bytes, *, channel: str = CHANNEL, allow_http: bool = False) -> dict:
    """Check the fields and every path of a verified release.json. Raises UpdateError on anything unexpected."""
    if len(data) > MANIFEST_MAX:
        raise UpdateError('release manifest is too large')
    try:
        m = json.loads(data.decode('utf-8'))
    except (UnicodeDecodeError, ValueError) as exc:
        raise UpdateError('release manifest is not JSON') from exc
    if not isinstance(m, dict) or m.get('lumiose_release') != 1:
        raise UpdateError('unsupported release manifest format')
    if m.get('channel') != channel:
        raise UpdateError('release manifest is for another channel')
    if not isinstance(m.get('version'), str) or not VERSION_RE.fullmatch(m['version']):
        raise UpdateError('release version is invalid')
    _int(m.get('version_code'), 'version_code', 0, 0xFFFFFFFF)
    _int(m.get('min_version'), 'min_version', 0, 0xFFFFFFFF)
    _int(m.get('seq'), 'seq', 1, 2**31 - 1)
    if not _url_ok(m.get('obj_base'), allow_http) or not m['obj_base'].endswith('/'):
        raise UpdateError('object base address is not allowed')
    server = m.get('server')
    if server is not None and (not isinstance(server, str) or not RELAY_RE.fullmatch(server)):
        raise UpdateError('relay address is invalid')
    notes = m.get('notes', '')
    if not isinstance(notes, str) or len(notes.encode('utf-8')) > 400:
        raise UpdateError('release notes are invalid')

    mods = [m.get('mod')]
    if WINDOWS and 'windows_recomp' in m:
        recomp = m['windows_recomp']
        if not isinstance(recomp, dict):
            raise UpdateError('Windows Recomp release entry is invalid')
        _int(recomp.get('version_code'), 'Windows Recomp version', 1, 0xFFFFFFFF)
        mods.append(recomp.get('mod'))
    for mod in mods:
        if not isinstance(mod, dict) or mod.get('file') != 'subsdk9':
            raise UpdateError('release mod entry is invalid')
        _hex64(mod.get('sha256'), 'mod')
        _int(mod.get('size'), 'mod size', 1, MOD_SIZE_MAX)

    pack = m.get('pack')
    if pack is not None:
        if not isinstance(pack, dict) or not isinstance(pack.get('files'), list):
            raise UpdateError('release pack entry is invalid')
        _hex64(pack.get('manifest_sha256'), 'pack manifest')
        _int(pack.get('manifest_size'), 'pack manifest size', 1, PACK_MANIFEST_MAX)
        if not 1 <= len(pack['files']) <= PACK_FILES_MAX:
            raise UpdateError('pack file count is out of range')
        if 'file_count' in pack and pack['file_count'] != len(pack['files']):
            raise UpdateError('pack file count does not match its list')
        seen = set()
        for f in pack['files']:
            if not isinstance(f, dict):
                raise UpdateError('pack file entry is invalid')
            if not pack_path_ok(f.get('path')) or f['path'].lower() in seen:
                raise UpdateError('pack path is not allowed: ' + str(f.get('path'))[:80])
            seen.add(f['path'].lower())
            _hex64(f.get('sha256'), 'pack file')
            _int(f.get('size'), 'pack file size', 0, PACK_FILE_MAX)

    launcher = m.get('launcher')
    if not isinstance(launcher, dict) or not isinstance(launcher.get('files'), list):
        raise UpdateError('release launcher entry is invalid')
    _int(launcher.get('rev'), 'launcher rev', 0, 65535)
    names = set()
    for f in launcher['files']:
        if not isinstance(f, dict) or not launcher_path_ok(f.get('path')):
            raise UpdateError('launcher path is not allowed: ' + str(f.get('path') if isinstance(f, dict) else f)[:80])
        if f['path'].lower() in names:
            raise UpdateError('launcher path is listed twice (case-insensitively)')
        names.add(f['path'].lower())
        _hex64(f.get('sha256'), 'launcher file')
        _int(f.get('size'), 'launcher file size', 0, LAUNCHER_FILE_MAX)
    deletes = launcher.get('delete', [])
    if not isinstance(deletes, list):
        raise UpdateError('launcher delete list is invalid')
    for d in deletes:
        if not launcher_path_ok(d) or d.lower() in names:
            raise UpdateError('launcher delete path is not allowed: ' + str(d)[:80])
        names.add(d.lower())
    m['_notes'] = notes
    return m


def parse_pack_manifest(raw: bytes) -> list:
    """The relay's lumiose.manifest ('LUMF' format, protocol.build_pack_manifest) as (path, size, sha256) tuples."""
    try:
        if len(raw) < 8 or raw[:4] != PACK_MAGIC or raw[4] != 1 or raw[5] != 0:
            raise UpdateError('pack manifest has an unknown format')
        count = struct.unpack_from('<H', raw, 6)[0]
        off, out = 8, []
        for _ in range(count):
            n = raw[off]
            off += 1
            name = raw[off:off + n].decode('ascii')
            off += n
            size = struct.unpack_from('<I', raw, off)[0]
            off += 4
            sha = raw[off:off + 32].hex()
            off += 32
            out.append((name, size, sha))
        if off != len(raw):
            raise UpdateError('pack manifest has extra bytes')
    except (IndexError, struct.error, UnicodeDecodeError) as exc:
        raise UpdateError('pack manifest is damaged') from exc
    return out


# ---------- network ----------

def _open(url: str, timeout: float):
    return urllib.request.urlopen(urllib.request.Request(url, headers={'User-Agent': 'Lumiose-Launcher'}), timeout=timeout)


def _fetch_bounded(url: str, limit: int, timeout: float, deadline: float) -> bytes:
    """Read at most limit+1 bytes; a server that trickles is cut off at the deadline (OSError: neutral)."""
    chunks, total = [], 0
    with _open(url, timeout) as r:
        while total <= limit:
            if time.monotonic() > deadline:
                raise OSError('the release check took too long')
            block = r.read(min(65536, limit + 1 - total))
            if not block:
                break
            chunks.append(block)
            total += len(block)
    return b''.join(chunks)


def _download(obj_base: str, sha: str, size: int, dest: Path, timeout: float, label=None) -> None:
    """Fetch obj_base + sha into dest. Written as dest.part, checked by size and SHA-256, then moved into place.
    With a label, the progress is printed to the console (about every megabyte)."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + '.part')
    part.unlink(missing_ok=True)
    h, n, shown = hashlib.sha256(), 0, 0
    try:
        with _open(obj_base + sha, timeout) as r, part.open('wb') as out:
            while True:
                block = r.read(1 << 20)
                if not block:
                    break
                n += len(block)
                if n > size:
                    raise UpdateError('a download is larger than the manifest says')
                h.update(block)
                out.write(block)
                if label and n - shown >= (1 << 20) and size > (1 << 20):
                    shown = n
                    print('  %s: %.1f of %.1f MB' % (label, n / 1e6, size / 1e6), flush=True)
            out.flush()
            os.fsync(out.fileno())
        if n != size or h.hexdigest() != sha:
            raise UpdateError('a download does not match the manifest')
        _check_dest(dest)
        _replace(part, dest)
    except BaseException:
        part.unlink(missing_ok=True)
        raise


# ---------- the launcher apply (journal, pending record, rollback copies) and the boot core's wrappers ----------

def recover(root: Path, log=print) -> bool:
    """Undo an interrupted apply (the boot shim does this first; run() does it again, harmlessly)."""
    return boot.finish_journal(root)


def begin_start(root: Path, log=print) -> bool:
    """Count this start against a waiting update. True: the files were rolled back and the Python layer must restart."""
    return boot.count_start(root)


def mark_healthy(root: Path) -> None:
    boot.mark_healthy(root)


def _apply_launcher(root: Path, seq: int, staged: dict, deletes: list, *, pending_record=None, fail_after=None) -> list:
    """Order: journal (every old file copied to old/ first) -> replace the files -> pending.json -> remove the journal.

    A crash before the last step leaves the journal, so the next start restores the old set and removes any pending record.
    A crash after it leaves pending.json and the new files: the record allows the rollback. Nothing is in between."""
    work = _work(root)
    shutil.rmtree(work / 'old', ignore_errors=True)
    old = work / 'old'  # the `.old` set: previous files, kept until the update is HEALTHY
    entries = []
    for rel in list(staged) + deletes:
        dest = root / rel
        _check_dest(dest, root)
        existed = dest.exists()
        if existed:
            old.joinpath(rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(dest, old / rel)
        entries.append({'path': rel, 'existed': existed})
    _write_json(work / 'journal.json', {'version': 1, 'seq': seq, 'entries': entries})
    done = 0
    for rel in staged:
        dest = root / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        _replace(work / 'stage' / rel, dest)
        done += 1
        if fail_after is not None and done == fail_after:
            raise UpdateError('simulated failure during apply')
    for rel in deletes:
        if (root / rel).exists():
            (root / rel).unlink()
    if pending_record is not None:
        _write_json(work / 'pending.json', dict(pending_record, entries=entries))
    (work / 'journal.json').unlink()
    return entries


# ---------- the update run ----------

def _as_int(value, default=0):
    return value if type(value) is int else default


def _is_blacklisted(state: dict, seq: int, now: int, channel: str) -> bool:
    bad = state.get('bad_seqs')
    if not isinstance(bad, list):
        return False
    for b in bad:
        if not isinstance(b, dict) or b.get('seq') != seq or b.get('channel', channel) != channel:
            continue
        age = now - _as_int(b.get('time'), 0)
        if 0 <= age < boot.BAD_SEQ_RETRY_SECONDS:  # a time in the future is not "recent": it does not block forever
            return True
    return False


def _write_launcher_json(root: Path, state: dict) -> None:
    """launcher.json for the mod, written at every start from the state (never ahead of the files on disk)."""
    try:
        _write_json(_card(root) / 'lumiose' / 'launcher.json', {
            'rev': _as_int(state.get('launcher_rev'), BUILD_LAUNCHER_REV), 'seq': _as_int(state.get('applied_seq'), 0),
            'version': str(state.get('version', '') or ''), 'version_code': _as_int(state.get('version_code'), 0)})
    except OSError:
        pass


def run(root, *, base: str | None = None, channel: str | None = None, n: str = PUBLIC_KEY_N, e: int = PUBLIC_KEY_E,
        log=print, timeout: float = 20, may_restart: bool = True) -> Result:
    """Never raises: every failure is returned in the Result (fault or errors)."""
    root = Path(root)
    res = Result()
    try:
        recover(root, log)
    except OSError as exc:  # a locked journal: neutral, tried again on the next start
        res.errors.append('local file: %s' % exc)
        log('An unfinished launcher update could not be checked (%s).' % exc)
        return res
    except Exception as exc:
        res.fault = 'could not undo an unfinished launcher update: %s: %s' % (type(exc).__name__, exc)
        log(res.fault)
        return res
    try:
        return _run(root, res, base, channel, n, e, log, timeout, may_restart)
    except OSError as exc:  # a locked or unwritable file: neutral, the update is kept and tried again on the next start
        res.errors.append('local file: %s' % exc)
        log('The update check could not use a local file (%s); starting with the installed files.' % exc)
        return res
    except Exception as exc:  # a bug in the update code: a fault, so it counts against a waiting launcher update
        res.fault = 'update check failed unexpectedly: %s: %s' % (type(exc).__name__, exc)
        log(res.fault)
        return res


def _set_floor(state: dict, channel: str, seq: int) -> None:
    """The seq floor is kept per channel: moving from beta to live does not wait for live to pass beta's number."""
    floors = state.get('floors') if isinstance(state.get('floors'), dict) else {}
    floors[channel] = max(_as_int(floors.get(channel), 0), seq)
    state['floors'] = floors


def _stage_windows_recomp(root, release, obj_base, timeout, log):
    version = release['version_code']
    active = active_mod_version(root)
    if active is not None and version <= active:
        return None
    mod = release['mod']
    candidate = _work(root) / 'windows-recomp.subsdk9'
    _check_dest(candidate, root)
    if not _matches(candidate, mod['sha256'], mod['size']):
        log('Downloading Windows Recomp %s.' % _version_text(version))
        _download(obj_base, mod['sha256'], mod['size'], candidate, timeout, label='Windows Recomp mod')
    return WindowsRecompOffer(candidate, version, mod['sha256'])


def _run(root: Path, res: Result, base, channel, n, e, log, timeout, may_restart) -> Result:
    state = _state(root)
    prev_channel = state.get('channel')
    res.version = str(state.get('version', '') or '')
    res.version_code = _as_int(state.get('version_code'), 0)
    res.server = str(state.get('server', '') or '')
    ch = channel or read_channel(root, log)
    res.channel = ch
    state['channel'] = ch
    _save_state(root, state)  # the channel in use, kept for an unreadable channel file on a later start
    if ch in ('off', 'test'):
        log('Release updates are off for this install (channel %s): nothing fetched; the mod and the relay address are kept.' % ch)
        _write_launcher_json(root, state)
        return res

    base = base or os.environ.get('LUMIOSE_RELEASE_BASE') or DEFAULT_RELEASE_BASE
    allow_http = base.startswith(('http://127.0.0.1:', 'http://localhost:'))
    if not _url_ok(base, allow_http):
        raise UpdateError('release base address is not allowed')
    prefix = (base if base.endswith('/') else base + '/') + ch + '/'
    try:
        deadline = time.monotonic() + 30
        manifest_bytes = _fetch_bounded(prefix + MANIFEST_NAME, MANIFEST_MAX, timeout, deadline)
        signature = _fetch_bounded(prefix + SIGNATURE_NAME, SIG_LEN, timeout, deadline)
    except (OSError, HTTPException) as exc:
        res.errors.append('release site unreachable (%s)' % type(exc).__name__)
        log('Update check skipped (release site unreachable: %s). Starting with the installed files.' % type(exc).__name__)
        _write_launcher_json(root, state)
        return res
    if not verify_signature(manifest_bytes, signature, n, e):
        res.fault = 'release signature did not verify'
        log(res.fault + '; the release is ignored.')
        return res
    try:
        m = parse_manifest(manifest_bytes, channel=ch, allow_http=allow_http)
    except UpdateError as exc:
        res.fault = 'release manifest refused: %s' % exc
        log(res.fault)
        return res

    seq = m['seq']
    floors = state.get('floors') if isinstance(state.get('floors'), dict) else {}
    # the installed seq also floors this channel while the channel has not changed (installs from before per-channel floors)
    installed = _as_int(state.get('applied_seq'), 0) if prev_channel in (None, ch) else 0
    floor = max(MIN_SEQ, _as_int(floors.get(ch), 0), installed)
    if seq < floor:
        res.errors.append('older release refused')
        log('An older release (seq %d) was refused; the seq floor for %s is %d.' % (seq, ch, floor))
        _write_launcher_json(root, state)
        return res
    res.online, res.seq, res.version, res.version_code = True, seq, m['version'], m['version_code']
    res.notes = m['_notes']
    res.server = m.get('server') or res.server   # a verified release's address is used even when a stage errors
    obj_base = m['obj_base']
    rev = m['launcher']['rev']

    if game_running(root):
        res.errors.append('the game is running: the card and the launcher files were left alone')
        log(res.errors[-1] + '.')
        _write_launcher_json(root, state)
        return res

    now = int(time.time())
    blacklisted = _is_blacklisted(state, seq, now, ch)
    record = boot.pending(root)
    if record is not None and may_restart and seq > _as_int(record.get('seq'), 0):
        # N1: a higher seq replaces a waiting update that never got a good start. Its files go back first.
        log('Launcher seq %s never got a good start; release %d replaces it.' % (record.get('seq'), seq))
        boot.rollback(root, 'replaced by seq %d' % seq)
        state = _state(root)
        state['channel'] = ch
        record = None
    waiting = record is not None
    launcher_allowed = may_restart and not waiting and not blacklisted
    if blacklisted:
        log('Launcher seq %d failed to start before; its launcher files are skipped. Mod, pack and address still update.' % seq)
    elif waiting and may_restart:
        log('A launcher update is waiting for its first good start; the launcher files are left as they are.')

    # ---- 1. launcher files (the Python layer). Applied before the first game start, then restarted once.
    launcher_current = False
    if launcher_allowed:
        staged, deletes = {}, []
        stage = _work(root) / 'stage'
        try:
            for f in m['launcher']['files']:
                rel = f['path']
                if _matches(root / rel, f['sha256'], f['size']):
                    continue
                tmp = stage / rel
                _download(obj_base, f['sha256'], f['size'], tmp, timeout)
                compile(tmp.read_bytes(), rel, 'exec', dont_inherit=True)  # refuse a release that does not even parse
                staged[rel] = tmp
            deletes = [d for d in m['launcher']['delete'] if (root / d).exists()]
        except (OSError, HTTPException) as exc:  # a dropped connection too (N8): neutral, retried on the next start
            shutil.rmtree(stage, ignore_errors=True)
            res.launcher_error = True
            res.errors.append('launcher download: %s' % exc)
            log('Launcher files not fetched now (%s). The mod and the rest are not updated either: a stage stopped.' % exc)
            _write_launcher_json(root, state)
            return res
        except (UpdateError, SyntaxError) as exc:
            shutil.rmtree(stage, ignore_errors=True)
            res.fault = 'launcher file refused: %s' % exc
            log(res.fault)
            return res
        if staged or deletes:
            previous = dict(state)  # the whole state from before this update: a rollback puts it back exactly
            record = {'seq': seq, 'attempts': 0, 'previous_seq': _as_int(previous.get('applied_seq'), 0),
                      'previous_state': previous, 'channel': ch}
            try:
                _apply_launcher(root, seq, staged, deletes, pending_record=record)
            except Exception as exc:
                shutil.rmtree(stage, ignore_errors=True)
                try:
                    boot.finish_journal(root)  # a failed apply is undone now, so the set is consistent
                except Exception as undo:
                    log('Could not undo the failed apply: %s' % undo)
                res.launcher_error = True
                res.errors.append('launcher apply: %s' % exc)
                log('Launcher apply failed and was undone (%s). The previous launcher files are in place; the rest is not updated.' % exc)
                _write_launcher_json(root, state)
                return res
            shutil.rmtree(stage, ignore_errors=True)
            _set_floor(state, ch, seq)
            state.update(applied_seq=seq, version=m['version'], version_code=m['version_code'], rev=rev, launcher_rev=rev,
                         server=res.server or state.get('server', ''))
            _save_state(root, state)
            log('Launcher updated to %s (launcher rev %d). The Python layer restarts; the mod follows.' % (m['version'], rev))
            res.restart = True
            return res
        shutil.rmtree(stage, ignore_errors=True)
        launcher_current = True  # every listed file is on disk

    # ---- 2. mod (subsdk9): written only when the release is newer than the mod prepared on this card.
    # From here the launcher code has run: a closed window during these downloads is not a launcher fault (N4).
    boot.set_phase(root, 'prepare')
    card = _card(root)
    recomp = m.get('windows_recomp') if WINDOWS else None
    active = _read_json(root / 'lumiose/update-state.json', None) if WINDOWS else None
    # [Matroskin] Once migrated, keep using the Windows and relay offers if a later manifest omits the Windows entry.
    recomp_active = isinstance(active, dict) and active.get('windows_recomp') is True
    recomp_release = recomp is not None or recomp_active
    mod_kept = False
    try:
        if recomp is not None:
            # [Matroskin] Only the signed Windows entry enables migration. Stage it outside the card until preparation succeeds.
            res.windows_recomp = _stage_windows_recomp(root, recomp, obj_base, timeout, log)
        elif not recomp_active:
            mod = m['mod']
            mod_file = card.joinpath(*MOD_CARD_FILE.split('/'))
            if _matches(mod_file, mod['sha256'], mod['size']):
                res.mod_ready = True
            else:
                active = active_mod_version(root)
                if active is not None and m['version_code'] <= active:
                    mod_kept = True
                    log('The card keeps its mod (%s): this release (%s) is not newer.' % (
                        _version_text(active), _version_text(m['version_code'])))
                else:
                    print('Downloading the mod %s.' % m['version'], flush=True)
                    _download(obj_base, mod['sha256'], mod['size'], mod_file, timeout, label='mod')
                    res.mod_ready = True
                    log('Mod %s downloaded.' % m['version'])
    except (OSError, HTTPException, UpdateError) as exc:
        res.errors.append('mod download: %s' % exc)
        log('Mod update not fetched now (%s); the in-game update still applies.' % exc)

    # ---- 3. map pack over HTTPS. romfs.manifest is removed before any file changes and written last (the mod's rule).
    # Not when the card keeps a newer mod: the pack belongs to that mod, and two packs would swap at every start (N9).
    # [Matroskin] The base pack stays paired with the base mod. Recomp gets its pack from the relay.
    pack = m.get('pack') if not recomp_release else None
    if pack and mod_kept:
        log('The map pack is left alone: the card keeps its newer mod, and the pack goes with it.')
    elif pack:
        lumiose = card / 'lumiose'
        romfs = lumiose / 'romfs'
        manifest_path = lumiose / 'romfs.manifest'
        try:
            current = manifest_path.read_bytes() if manifest_path.is_file() else b''
            if current and hashlib.sha256(current).hexdigest() == pack['manifest_sha256']:
                raw = current
            else:
                tmp = _work(root) / 'pack' / 'lumiose.manifest'
                _download(obj_base, pack['manifest_sha256'], pack['manifest_size'], tmp, timeout)
                raw = tmp.read_bytes()
                listed = sorted((f['path'], f['size'], f['sha256']) for f in pack['files'])
                if sorted(parse_pack_manifest(raw)) != listed:
                    raise UpdateError('pack manifest does not list the release pack files')
            missing = [f for f in pack['files'] if not _matches(romfs.joinpath(*f['path'].split('/')), f['sha256'], f['size'])]
            if missing or raw != current:
                print('Map pack: %d of %d files to fetch.' % (len(missing), len(pack['files'])), flush=True)
                manifest_path.unlink(missing_ok=True)   # its presence means "the whole pack is there": remove it first
                for done, f in enumerate(missing, 1):
                    _download(obj_base, f['sha256'], f['size'], romfs.joinpath(*f['path'].split('/')), timeout)
                    if done % 10 == 0 or done == len(missing):
                        print('  map pack: %d of %d' % (done, len(missing)), flush=True)
                _write_bytes(manifest_path, raw)        # written last
                log('Map pack updated: %d file(s) fetched.' % len(missing))
        except (OSError, HTTPException, UpdateError) as exc:
            res.errors.append('map pack: %s' % exc)
            log('Map pack not fetched now (%s); the in-game pack download still applies.' % exc)
        finally:
            shutil.rmtree(_work(root) / 'pack', ignore_errors=True)

    # ---- 4. state and launcher.json: from what is actually on disk
    _set_floor(state, ch, seq)
    state.update(applied_seq=max(seq, _as_int(state.get('applied_seq'), 0)), version=m['version'],
                 version_code=m['version_code'], server=res.server or state.get('server', ''))
    if launcher_current:
        state['launcher_rev'] = rev
    _save_state(root, state)
    _write_launcher_json(root, state)
    return res

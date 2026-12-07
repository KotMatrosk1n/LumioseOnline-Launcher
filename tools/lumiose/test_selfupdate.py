"""Tests for selfupdate.py: signed releases served from 127.0.0.1, with a throwaway RSA-2048 test key made at run time.

The real signing key is never read here. Covers: bad signature, bad hash, crash mid-apply then recovery, rollback after two
failed starts, site offline (play anyway), path traversal in a manifest, lower seq, channel, only changed files fetched,
the full path (launcher restart, then mod and map pack), and a non-ASCII install folder.
"""
import hashlib
import http.server
import json
import os
from pathlib import Path
import random
import shutil
import struct
import tempfile
import threading
import unittest

import selfupdate as su

os.environ['no_proxy'] = '127.0.0.1,localhost'  # the test site is local; never send it through a proxy

# ---------- throwaway test key (RSA-2048, generated here, never stored) ----------

def _is_probable_prime(n, rounds=12):
    if n < 4:
        return n in (2, 3)
    for p in (2, 3, 5, 7, 11, 13, 17, 19, 23, 29, 31, 37):
        if n % p == 0:
            return n == p
    d, r = n - 1, 0
    while d % 2 == 0:
        d //= 2
        r += 1
    rng = random.Random(n & 0xFFFFFFFF)
    for _ in range(rounds):
        a = rng.randrange(2, n - 2)
        x = pow(a, d, n)
        if x in (1, n - 1):
            continue
        for _ in range(r - 1):
            x = pow(x, 2, n)
            if x == n - 1:
                break
        else:
            return False
    return True


def _prime(bits, rng):
    while True:
        c = rng.getrandbits(bits) | (1 << (bits - 1)) | 1
        if _is_probable_prime(c):
            return c


def make_key():
    rng = random.SystemRandom()
    e = 65537
    while True:
        p, q = _prime(1024, rng), _prime(1024, rng)
        n = p * q
        phi = (p - 1) * (q - 1)
        if n.bit_length() == 2048 and phi % e != 0:
            return n, pow(e, -1, phi)


def sign(data, n, d):
    k = (n.bit_length() + 7) // 8
    em = su._pkcs1_block(hashlib.sha256(data).digest(), k)
    return pow(int.from_bytes(em, 'big'), d, n).to_bytes(k, 'big')


TEST_N, TEST_D = make_key()
TEST_N_HEX = format(TEST_N, 'x')
WRONG_N, WRONG_D = make_key()   # a second key, to show a release signed by someone else is refused


def pack_manifest(entries):
    out = [struct.pack('<4sBBH', b'LUMF', 1, 0, len(entries))]
    for path, size, sha in entries:
        name = path.encode('ascii')
        out += [bytes((len(name),)), name, struct.pack('<I', size), bytes.fromhex(sha)]
    return b''.join(out)


class Recording(http.server.SimpleHTTPRequestHandler):
    requests = []

    def log_message(self, *args):
        pass

    def do_GET(self):
        Recording.requests.append(self.path)
        super().do_GET()


class Site:
    """A local release site: <dir>/live/release.json(.sig) and <dir>/obj/<sha256>, served on 127.0.0.1."""

    def __init__(self, directory):
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)
        Recording.requests = []
        handler = type('H', (Recording,), {})
        self.server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), lambda *a, **k: handler(*a, directory=str(self.dir), **k))
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def base(self):
        return 'http://127.0.0.1:%d/' % self.port

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def obj(self, data):
        sha = hashlib.sha256(data).hexdigest()
        (self.dir / 'obj').mkdir(exist_ok=True)
        (self.dir / 'obj' / sha).write_bytes(data)
        return sha

    def publish(self, manifest, *, key=(TEST_N, TEST_D), tamper_sig=False, channel='live'):
        raw = (json.dumps(manifest, indent=1, sort_keys=True, ensure_ascii=True) + '\n').encode('utf-8')
        sig = sign(raw, *key)
        if tamper_sig:
            sig = bytes([sig[0] ^ 1]) + sig[1:]
        d = self.dir / channel
        d.mkdir(parents=True, exist_ok=True)
        (d / 'release.json').write_bytes(raw)
        (d / 'release.json.sig').write_bytes(sig)
        return raw


def release(site, *, seq, launcher_files=None, deletes=(), mod=b'MOD' * 1000, pack_files=None, rev=2, version='1.6.1',
            version_code=0x0105090A):
    """Build the signed manifest for one release. launcher_files: {path: bytes}."""
    launcher_files = launcher_files or {}
    m = {'lumiose_release': 1, 'channel': 'live', 'version': version, 'version_code': version_code,
         'min_version': version_code, 'seq': seq, 'obj_base': site.base + 'obj/', 'server': '127.0.0.1:27777',
         'notes': 'test release %d' % seq,
         'mod': {'file': 'subsdk9', 'sha256': site.obj(mod), 'size': len(mod), 'nso_build_id': '00' * 20},
         'launcher': {'rev': rev, 'version': 'v0.1.38.4', 'game_code_revision': 'test-rev',
                      'files': [{'path': p, 'sha256': site.obj(b), 'size': len(b)} for p, b in launcher_files.items()],
                      'delete': list(deletes)}}
    if pack_files:
        listed = [{'path': p, 'sha256': site.obj(b), 'size': len(b)} for p, b in pack_files.items()]
        raw_pack = pack_manifest([(f['path'], f['size'], f['sha256']) for f in listed])
        m['pack'] = {'manifest_sha256': site.obj(raw_pack), 'manifest_size': len(raw_pack),
                     'file_count': len(listed), 'total_bytes': sum(f['size'] for f in listed), 'files': listed}

    site.publish(m)
    return m


def install_tree(root):
    """An installed launcher: the Python layer and nothing else that matters here."""
    (root / 'tools' / 'lumiose').mkdir(parents=True, exist_ok=True)
    (root / 'tools' / 'lumiose' / 'launcher_app.py').write_bytes(b'# old entry\n')
    (root / 'tools' / 'lumiose' / 'helper.py').write_bytes(b'# old helper\n')
    (root / 'lumiose').mkdir(exist_ok=True)
    return root


MOD_CARD = Path(*su.MOD_CARD_FILE.split('/'))  # relative to the card folder
OLD_HELPER = b'# old helper\n'


class SelfUpdateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = install_tree(Path(self.temp.name) / 'install')
        self.site = Site(Path(self.temp.name) / 'site')
        self.logs = []

    def tearDown(self):
        self.site.close()
        self.temp.cleanup()

    def log(self, message):
        self.logs.append(message)

    def run_update(self, **kw):
        return su.run(self.root, base=self.site.base, n=TEST_N_HEX, e=65537, log=self.log, timeout=5, **kw)

    NEW_ENTRY = b'# new entry\nVALUE = 2\n'

    def test_full_release_restarts_then_mod_and_pack_follow(self):
        pack = {'field/model/lumiose_custom/a.bntx': b'A' * 500, 'field/model/lumiose_custom/b.trmdl': b'B' * 300}
        release(self.site, seq=1, launcher_files={'tools/lumiose/launcher_app.py': self.NEW_ENTRY}, pack_files=pack)
        res = self.run_update()
        self.assertTrue(res.online)
        self.assertTrue(res.restart)
        self.assertEqual((self.root / 'tools/lumiose/launcher_app.py').read_bytes(), self.NEW_ENTRY)
        self.assertTrue((self.root / 'lumiose/launcher-update/pending.json').is_file())
        # the Python layer restarts: a new start counts once, then the rest of the release lands
        self.assertFalse(su.begin_start(self.root, self.log))
        res2 = self.run_update(may_restart=False)
        self.assertFalse(res2.restart)
        self.assertTrue(res2.mod_ready)
        card = self.root / 'save' / 'sdcard'
        self.assertEqual((card / MOD_CARD).read_bytes(), b'MOD' * 1000)
        self.assertEqual((card / 'lumiose/romfs/field/model/lumiose_custom/a.bntx').read_bytes(), b'A' * 500)
        self.assertEqual((card / 'lumiose/romfs.manifest').read_bytes()[:4], b'LUMF')
        self.assertEqual(json.loads((card / 'lumiose/launcher.json').read_text())['seq'], 1)
        su.mark_healthy(self.root)
        self.assertFalse((self.root / 'lumiose/launcher-update').exists())

    def test_only_changed_launcher_files_are_fetched(self):
        release(self.site, seq=1, launcher_files={'tools/lumiose/launcher_app.py': self.NEW_ENTRY,
                                                  'tools/lumiose/helper.py': b'# old helper\n'})
        self.run_update()
        Recording.requests.clear()
        su.begin_start(self.root, self.log)
        self.run_update(may_restart=False)
        fetched = ' '.join(Recording.requests)
        self.assertNotIn(hashlib.sha256(self.NEW_ENTRY).hexdigest(), fetched)
        self.assertNotIn(hashlib.sha256(OLD_HELPER).hexdigest(), fetched)
        self.assertEqual((self.root / 'tools/lumiose/helper.py').read_bytes(), b'# old helper\n')

    def test_bad_signature_changes_nothing(self):
        m = release(self.site, seq=1, launcher_files={'tools/lumiose/launcher_app.py': self.NEW_ENTRY})
        self.site.publish(m, tamper_sig=True)
        res = self.run_update()
        self.assertFalse(res.online)
        self.assertEqual((self.root / 'tools/lumiose/launcher_app.py').read_bytes(), b'# old entry\n')
        self.assertTrue(any('signature' in line for line in self.logs))

    def test_release_signed_by_another_key_is_refused(self):
        m = release(self.site, seq=1, launcher_files={'tools/lumiose/launcher_app.py': self.NEW_ENTRY})
        self.site.publish(m, key=(WRONG_N, WRONG_D))
        self.assertFalse(self.run_update().online)
        self.assertEqual((self.root / 'tools/lumiose/launcher_app.py').read_bytes(), b'# old entry\n')

    def test_bad_hash_leaves_the_installed_file(self):
        release(self.site, seq=1, launcher_files={'tools/lumiose/launcher_app.py': self.NEW_ENTRY})
        sha = hashlib.sha256(self.NEW_ENTRY).hexdigest()
        tampered = b'# tampered entry\n' + b'x' * (len(self.NEW_ENTRY) - len(b'# tampered entry\n'))
        self.assertEqual(len(tampered), len(self.NEW_ENTRY))
        (self.site.dir / 'obj' / sha).write_bytes(tampered)  # same name and size, other bytes: only the hash can catch it
        res = self.run_update()
        self.assertTrue(res.online)
        self.assertFalse(res.restart)
        self.assertEqual((self.root / 'tools/lumiose/launcher_app.py').read_bytes(), b'# old entry\n')
        self.assertFalse((self.root / 'lumiose/launcher-update/pending.json').exists())
        self.assertIn('does not match', res.fault)

    def test_crash_mid_apply_then_recovery_restores_everything(self):
        stage = self.root / 'lumiose/launcher-update/stage'
        (stage / 'tools/lumiose').mkdir(parents=True)
        (stage / 'tools/lumiose/launcher_app.py').write_bytes(self.NEW_ENTRY)
        (stage / 'tools/lumiose/newer.py').write_bytes(b'# brand new\n')
        with self.assertRaisesRegex(su.UpdateError, 'simulated'):
            su._apply_launcher(self.root, 1, {'tools/lumiose/launcher_app.py': stage / 'tools/lumiose/launcher_app.py',
                                              'tools/lumiose/newer.py': stage / 'tools/lumiose/newer.py'},
                               [], fail_after=1)
        self.assertEqual((self.root / 'tools/lumiose/launcher_app.py').read_bytes(), self.NEW_ENTRY)  # the crash left it half done
        self.assertTrue((self.root / 'lumiose/launcher-update/journal.json').is_file())
        self.assertTrue(su.recover(self.root, self.log))
        self.assertEqual((self.root / 'tools/lumiose/launcher_app.py').read_bytes(), b'# old entry\n')
        self.assertFalse((self.root / 'tools/lumiose/newer.py').exists())
        self.assertFalse((self.root / 'lumiose/launcher-update/journal.json').exists())

    def test_next_start_recovers_an_interrupted_apply_by_itself(self):
        stage = self.root / 'lumiose/launcher-update/stage/tools/lumiose'
        stage.mkdir(parents=True)
        (stage / 'launcher_app.py').write_bytes(self.NEW_ENTRY)
        (stage / 'other.py').write_bytes(b'# other\n')
        with self.assertRaises(su.UpdateError):
            su._apply_launcher(self.root, 1, {'tools/lumiose/launcher_app.py': stage / 'launcher_app.py',
                                              'tools/lumiose/other.py': stage / 'other.py'}, [], fail_after=2)
        release(self.site, seq=1, launcher_files={'tools/lumiose/launcher_app.py': self.NEW_ENTRY})
        res = self.run_update()
        self.assertTrue(res.restart)
        self.assertEqual((self.root / 'tools/lumiose/launcher_app.py').read_bytes(), self.NEW_ENTRY)

    def test_rollback_after_two_failed_starts(self):
        release(self.site, seq=1, launcher_files={'tools/lumiose/launcher_app.py': self.NEW_ENTRY})
        self.assertTrue(self.run_update().restart)
        self.assertFalse(su.begin_start(self.root, self.log))   # start 1 of the new launcher: never reached the game
        self.assertFalse(su.begin_start(self.root, self.log))   # start 2: failed too
        self.assertTrue(su.begin_start(self.root, self.log))    # the start after two failures restores the old files
        self.assertEqual((self.root / 'tools/lumiose/launcher_app.py').read_bytes(), b'# old entry\n')
        state = json.loads((self.root / 'lumiose/launcher-state.json').read_text())
        self.assertEqual([b['seq'] for b in state['bad_seqs']], [1])
        self.assertNotIn('applied_seq', state)
        res = self.run_update()
        self.assertTrue(res.online)   # the mod, pack and address still update ...
        self.assertFalse(res.restart)  # ... but the blacklisted launcher files are not applied again
        self.assertEqual((self.root / 'tools/lumiose/launcher_app.py').read_bytes(), b'# old entry\n')

    def test_healthy_start_keeps_the_update(self):
        release(self.site, seq=1, launcher_files={'tools/lumiose/launcher_app.py': self.NEW_ENTRY})
        self.run_update()
        su.begin_start(self.root, self.log)
        su.mark_healthy(self.root)
        self.assertFalse(su.begin_start(self.root, self.log))
        self.assertEqual((self.root / 'tools/lumiose/launcher_app.py').read_bytes(), self.NEW_ENTRY)

    def test_site_offline_plays_with_installed_files(self):
        import socket
        probe = socket.socket()
        probe.bind(('127.0.0.1', 0))
        port = probe.getsockname()[1]  # a port that nothing listens on
        probe.close()
        res = su.run(self.root, base='http://127.0.0.1:%d/' % port, n=TEST_N_HEX, e=65537, log=self.log, timeout=3)
        self.assertFalse(res.online)
        self.assertFalse(res.restart)
        self.assertEqual((self.root / 'tools/lumiose/launcher_app.py').read_bytes(), b'# old entry\n')
        self.assertTrue(any('unreachable' in line for line in self.logs))

    def test_lower_seq_is_refused(self):
        state = {'applied_seq': 5}
        (self.root / 'lumiose/launcher-state.json').write_text(json.dumps(state))
        release(self.site, seq=4, launcher_files={'tools/lumiose/launcher_app.py': self.NEW_ENTRY})
        self.assertFalse(self.run_update().online)
        self.assertEqual((self.root / 'tools/lumiose/launcher_app.py').read_bytes(), b'# old entry\n')

    def test_other_channel_manifest_is_refused(self):
        m = release(self.site, seq=1)
        self.site.publish(m, channel='live')
        raw = (self.site.dir / 'live' / 'release.json').read_bytes()
        with self.assertRaisesRegex(su.UpdateError, 'channel'):
            su.parse_manifest(raw, channel='beta', allow_http=True)

    def test_path_traversal_in_the_manifest_is_rejected(self):
        base = {'lumiose_release': 1, 'channel': 'live', 'version': '1.6.1', 'version_code': 1, 'min_version': 1, 'seq': 1,
                'obj_base': 'https://lumioseonline.site/downloads/release/obj/', 'notes': '',
                'mod': {'file': 'subsdk9', 'sha256': '0' * 64, 'size': 1},
                'launcher': {'rev': 1, 'files': [], 'delete': []}}
        bad_launcher_paths = ['../evil.py', 'tools/lumiose/../../evil.py', '/abs/evil.py', 'C:/evil.py', 'tools\\lumiose\\x.py',
                              'tools/lumiose/test_x.py', 'tools/lumiose/sub/x.py', 'save/x.py', 'lumiose/config.json',
                              'extracted/exefs/main', 'tools/lumiose/x.bin', 'tools/lumiose/./x.py', 'romfs/x.py',
                              'tools/lumiose/entry.py', 'tools/lumiose/boot.py']  # the boot shim is never replaced
        for bad in bad_launcher_paths:
            m = json.loads(json.dumps(base))
            m['launcher']['files'] = [{'path': bad, 'sha256': '1' * 64, 'size': 1}]
            with self.subTest(path=bad), self.assertRaises(su.UpdateError):
                su.parse_manifest(json.dumps(m).encode(), allow_http=False)
        m = json.loads(json.dumps(base))
        m['launcher']['delete'] = ['../../outside.py']
        with self.assertRaises(su.UpdateError):
            su.parse_manifest(json.dumps(m).encode())
        m = json.loads(json.dumps(base))
        m['pack'] = {'manifest_sha256': '2' * 64, 'manifest_size': 10, 'files': [
            {'path': 'field/model/lumiose_custom/../../../etc.bntx', 'sha256': '3' * 64, 'size': 1}]}
        with self.assertRaises(su.UpdateError):
            su.parse_manifest(json.dumps(m).encode())
        m = json.loads(json.dumps(base))
        m['obj_base'] = 'http://evil.example/'
        with self.assertRaises(su.UpdateError):
            su.parse_manifest(json.dumps(m).encode())
        ok = json.loads(json.dumps(base))
        ok['launcher']['files'] = [{'path': 'tools/lumiose/launcher_app.py', 'sha256': '1' * 64, 'size': 1}]
        self.assertEqual(su.parse_manifest(json.dumps(ok).encode())['seq'], 1)

    def test_non_ascii_install_folder(self):
        folder = Path(self.temp.name) / 'Покемон テスト é'
        root = install_tree(folder)
        self.root = root
        release(self.site, seq=1, launcher_files={'tools/lumiose/launcher_app.py': self.NEW_ENTRY},
                pack_files={'field/model/lumiose_custom/c.bntx': b'C' * 64})
        self.assertTrue(self.run_update().restart)
        self.assertFalse(su.begin_start(self.root, self.log))
        self.run_update(may_restart=False)
        self.assertEqual((root / 'save/sdcard/lumiose/romfs/field/model/lumiose_custom/c.bntx').read_bytes(), b'C' * 64)

    def test_a_pack_that_does_not_list_its_files_is_refused(self):
        pack = {'field/model/lumiose_custom/a.bntx': b'A' * 10}
        m = release(self.site, seq=1, pack_files=pack)
        bogus = pack_manifest([('field/model/lumiose_custom/other.bntx', 10, hashlib.sha256(b'A' * 10).hexdigest())])
        self.site.obj(bogus)
        m['pack']['manifest_sha256'] = hashlib.sha256(bogus).hexdigest()
        m['pack']['manifest_size'] = len(bogus)
        self.site.publish(m)
        res = self.run_update(may_restart=False)
        self.assertTrue(res.online)
        self.assertFalse((self.root / 'save/sdcard/lumiose/romfs.manifest').exists())
        self.assertTrue(any('does not list' in line for line in self.logs))


if __name__ == '__main__':
    unittest.main()

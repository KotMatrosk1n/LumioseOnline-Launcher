"""Tests for the 11-26 review fixes (C1, C2, H1, H5, H6, H8, M2, M3, M5, M6, M7, M9).

Each class names the finding it covers. Shim-level cases run the real entry.py and boot.py as processes; the updatable
launcher is a stub. Release-level cases use the throwaway key and the local site from test_selfupdate.
"""
import http.client
import json
import os
from pathlib import Path
import subprocess
import time
import sys
import tempfile
import unittest
from unittest.mock import patch

import boot
import selfupdate as su
import test_bootshim as tb
import test_selfupdate as ts

HERE = Path(__file__).resolve().parent
NEW_VC = 0x0105090A  # 1.5.9.10: the release in these tests


def write_update_state(root, version):
    (root / 'lumiose').mkdir(parents=True, exist_ok=True)
    (root / 'lumiose' / 'update-state.json').write_text(json.dumps({'version': list(version)}), encoding='utf-8')


class ReleaseFixes(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = ts.install_tree(Path(self.temp.name) / 'install')
        self.site = ts.Site(Path(self.temp.name) / 'site')
        self.logs = []
        ts.Recording.requests = []

    def tearDown(self):
        self.site.close()
        self.temp.cleanup()

    def run_update(self, **kw):
        return su.run(self.root, base=self.site.base, n=ts.TEST_N_HEX, e=65537, log=self.logs.append, timeout=5, **kw)

    def card_mod(self):
        return self.root / 'save/sdcard' / ts.MOD_CARD

    def pending_exists(self):
        return (self.root / 'lumiose/launcher-update/pending.json').is_file()


class C1NewerModIsKept(ReleaseFixes):
    def test_newer_card_mod_is_kept(self):
        write_update_state(self.root, (1, 5, 9, 11))   # the active prepared mod is 1.5.9.11, newer than the release
        self.card_mod().parent.mkdir(parents=True)
        self.card_mod().write_bytes(b'NEWER MOD')
        ts.release(self.site, seq=1, version_code=NEW_VC)
        res = self.run_update()
        self.assertTrue(res.online)
        self.assertEqual(self.card_mod().read_bytes(), b'NEWER MOD')
        self.assertTrue(any('keeps its mod' in line for line in self.logs), self.logs)

    def test_equal_version_is_kept_even_with_other_bytes(self):
        write_update_state(self.root, (1, 5, 9, 10))
        self.card_mod().parent.mkdir(parents=True)
        self.card_mod().write_bytes(b'SAME VERSION, OTHER BYTES')
        ts.release(self.site, seq=1, version_code=NEW_VC)
        self.run_update()
        self.assertEqual(self.card_mod().read_bytes(), b'SAME VERSION, OTHER BYTES')

    def test_older_active_mod_gets_the_release(self):
        write_update_state(self.root, (1, 5, 9, 9))
        ts.release(self.site, seq=1, version_code=NEW_VC)
        res = self.run_update()
        self.assertTrue(res.mod_ready)
        self.assertEqual(self.card_mod().read_bytes(), b'MOD' * 1000)

    def test_no_state_writes_the_release_mod(self):
        ts.release(self.site, seq=1, version_code=NEW_VC)
        self.assertTrue(self.run_update().mod_ready)
        self.assertTrue(self.card_mod().is_file())


class WindowsRecompRollout(ReleaseFixes):
    def publish_recomp(self, *, tamper_sig=False):
        manifest = ts.release(self.site, seq=2, version_code=NEW_VC)
        data = b'Windows Recomp payload'
        manifest['windows_recomp'] = {
            'version_code': NEW_VC + 1,
            'mod': {'file': 'subsdk9', 'sha256': self.site.obj(data), 'size': len(data)},
        }
        self.site.publish(manifest, tamper_sig=tamper_sig)
        return data, manifest['windows_recomp']['mod']['sha256']

    @patch.object(su, 'WINDOWS', True)
    def test_signed_windows_entry_stages_newer_mod_without_replacing_card(self):
        write_update_state(self.root, (1, 5, 9, 10))
        self.card_mod().parent.mkdir(parents=True)
        self.card_mod().write_bytes(b'existing Eden mod')
        ts.release(self.site, seq=1, version_code=NEW_VC)
        self.assertIsNone(self.run_update().windows_recomp)
        data, digest = self.publish_recomp()
        offer = self.run_update().windows_recomp
        self.assertEqual((offer.path.read_bytes(), offer.sha256, offer.version_code), (data, digest, NEW_VC + 1))
        self.assertEqual(self.card_mod().read_bytes(), b'existing Eden mod')
        self.assertEqual(su.active_mod_version(self.root), NEW_VC)

    @patch.object(su, 'WINDOWS', False)
    def test_other_platforms_keep_using_the_base_release(self):
        self.publish_recomp()
        res = self.run_update()
        self.assertIsNone(res.windows_recomp)
        self.assertTrue(res.mod_ready)
        self.assertEqual(self.card_mod().read_bytes(), b'MOD' * 1000)

    @patch.object(su, 'WINDOWS', True)
    def test_unsigned_or_unavailable_offer_leaves_the_card_alone(self):
        self.card_mod().parent.mkdir(parents=True)
        self.card_mod().write_bytes(b'existing Eden mod')
        self.publish_recomp(tamper_sig=True)
        result = self.run_update()
        self.assertIn('signature did not verify', result.fault)
        self.assertIsNone(result.windows_recomp)
        _, digest = self.publish_recomp()
        (self.site.dir / 'obj' / digest).unlink()
        self.assertIsNone(self.run_update().windows_recomp)
        self.assertEqual(self.card_mod().read_bytes(), b'existing Eden mod')

    @patch.object(su, 'WINDOWS', True)
    def test_equal_or_older_windows_release_is_not_staged(self):
        self.publish_recomp()
        for build in (11, 12):
            with self.subTest(build=build):
                write_update_state(self.root, (1, 5, 9, build))
                self.assertIsNone(self.run_update().windows_recomp)

    @patch.object(su, 'WINDOWS', True)
    def test_migrated_install_ignores_a_newer_base_mod_without_a_windows_offer(self):
        state = self.root / 'lumiose/update-state.json'
        state.write_text(json.dumps({'version': [1, 5, 9, 11], 'windows_recomp': True}))
        ts.release(self.site, seq=3, version_code=NEW_VC + 2)
        res = self.run_update()
        self.assertIsNone(res.windows_recomp)
        self.assertFalse(res.mod_ready)
        self.assertFalse(self.card_mod().exists())


class C2AndH1Health(ReleaseFixes):
    def test_an_unverified_update_path_is_a_launcher_fault(self):
        # the child start: a waiting update whose run() cannot verify the release (bad signature, bad manifest, bug)
        (self.root / 'lumiose/launcher-update').mkdir(parents=True)
        (self.root / 'lumiose/launcher-update/pending.json').write_text(json.dumps({'seq': 1, 'attempts': 1, 'entries': []}))
        import launcher_app
        fault = su.Result(fault='release signature did not verify')
        with patch.object(launcher_app, 'ROOT', self.root), patch.object(launcher_app.selfupdate, 'run', return_value=fault), \
             patch.object(launcher_app, 'launch') as launch, patch.object(launcher_app, 'log_event'), \
             patch.object(launcher_app, 'check_game_version'), patch.object(launcher_app, 'show_version'), patch.object(launcher_app.os, 'chdir'):
            (self.root / 'lumiose/config.json').write_text('{}')
            (self.root / 'lumiose/update-state.json').write_text('{}')
            (self.root / 'lumiose/launcher-code-revision.txt').write_text(launcher_app.GAME_CODE_REVISION)
            with self.assertRaises(boot.LauncherFault):
                launcher_app.main()
            launch.assert_not_called()

    def test_a_site_outage_is_neutral_not_a_fault(self):
        (self.root / 'lumiose/launcher-update').mkdir(parents=True)
        (self.root / 'lumiose/launcher-update/pending.json').write_text(json.dumps({'seq': 1, 'attempts': 0, 'entries': []}))
        self.site.close()
        import socket
        probe = socket.socket()
        probe.bind(('127.0.0.1', 0))
        port = probe.getsockname()[1]
        probe.close()
        res = su.run(self.root, base='http://127.0.0.1:%d/' % port, n=ts.TEST_N_HEX, e=65537, log=self.logs.append, timeout=3)
        self.assertFalse(res.fault)
        self.assertTrue(res.errors)
        self.assertFalse(res.verified)  # so it is NEUTRAL: not healthy, record kept
        self.assertFalse(res.restart)

    def test_a_mod_or_pack_error_does_not_block_healthy(self):
        # N1a: the launcher code ran fine; a mod or pack error is logged and does not count against HEALTHY
        ts.release(self.site, seq=1, version_code=NEW_VC, pack_files={'field/model/lumiose_custom/a.bntx': b'A' * 20})
        with patch.object(su, '_download', side_effect=OSError('disk full')):
            res = self.run_update(may_restart=False)
        self.assertTrue(res.errors)
        self.assertTrue(res.verified)

    def test_a_launcher_download_error_is_not_verified(self):
        ts.release(self.site, seq=1, version_code=NEW_VC, launcher_files={'tools/lumiose/launcher_app.py': b'# new\n'})
        with patch.object(su, '_download', side_effect=OSError('rate limited')):
            res = self.run_update()
        self.assertTrue(res.launcher_error)
        self.assertFalse(res.verified)


class H1PlayerErrorsAndBlacklist(tb.ShimTests):
    """Player-side failures never roll back, never blacklist; a blacklisted seq still lets the mod etc. through."""

    def test_player_error_keeps_the_update_and_blacklists_nothing(self):
        self.update(1, tb.stub('    raise boot.PlayerError("the game files are not 2.0.2")\n'))
        proc = self.shim()
        self.assertEqual(proc.returncode, 1)
        self.assertTrue((self.root / 'lumiose/launcher-update/pending.json').is_file())
        self.assertFalse(self.state().get('bad_seqs'))
        self.assertIn(b'2.0.2', proc.stderr)

    def test_prepare_phase_deaths_never_roll_back(self):
        new = tb.stub('    boot.set_phase(Path(__file__).resolve().parents[2], "prepare")\n    os._exit(3)\n')
        self.update(1, new)
        codes = [self.shim().returncode for _ in range(3)]
        self.assertEqual(codes[0], 3)
        self.assertEqual(codes[1:], [3, 3])
        self.assertEqual(self.launcher(), new)  # not rolled back, however many times it died while preparing
        self.assertFalse(self.state().get('bad_seqs'))

    def test_a_neutral_start_keeps_the_record_and_the_old_set(self):
        self.update(1, tb.stub('    return boot.NEUTRAL\n'))
        proc = self.shim()
        self.assertEqual(proc.returncode, 0)
        self.assertTrue((self.root / 'lumiose/launcher-update/pending.json').is_file())
        self.assertTrue((self.root / 'lumiose/launcher-update/old/tools/lumiose/launcher_app.py').is_file())

    def test_a_blacklisted_seq_still_updates_mod_pack_address_and_launcher_json(self):
        state = {'bad_seqs': [{'seq': 2, 'time': int(time.time())}], 'applied_seq': 0}  # blacklisted, not yet expired
        (self.root / 'lumiose/launcher-state.json').write_text(json.dumps(state), encoding='utf-8')
        ts.release(self.site, seq=2, launcher_files={'tools/lumiose/launcher_app.py': b'# bad release\n'},
                   pack_files={'field/model/lumiose_custom/a.bntx': b'A' * 40})
        res = su.run(self.root, base=self.site.base, n=ts.TEST_N_HEX, e=65537, log=self.logs.append, timeout=5)
        self.assertTrue(res.online)
        self.assertFalse(res.restart)
        self.assertEqual(self.launcher(), GOOD_TREE_LAUNCHER)  # the blacklisted launcher is not installed
        card = self.root / 'save/sdcard'
        self.assertEqual((card / ts.MOD_CARD).read_bytes(), b'MOD' * 1000)
        self.assertEqual((card / 'lumiose/romfs/field/model/lumiose_custom/a.bntx').read_bytes(), b'A' * 40)
        self.assertEqual(json.loads((card / 'lumiose/launcher.json').read_text())['seq'], 2)
        self.assertEqual(json.loads((self.root / 'lumiose/launcher-state.json').read_text())['server'], '127.0.0.1:27777')


GOOD_TREE_LAUNCHER = tb.GOOD


class H5PackManifestRemovedFirst(ReleaseFixes):
    def test_romfs_manifest_is_removed_before_any_pack_file_changes(self):
        romfs = self.root / 'save/sdcard/lumiose/romfs'
        (romfs / 'field/model/lumiose_custom').mkdir(parents=True)
        (self.root / 'save/sdcard/lumiose/romfs.manifest').write_bytes(b'OLD PACK LIST')
        (romfs / 'field/model/lumiose_custom/b.trmdl').write_bytes(b'OLD B')
        pack = {'field/model/lumiose_custom/a.bntx': b'NEW A' * 10, 'field/model/lumiose_custom/b.trmdl': b'NEW B' * 10}
        ts.release(self.site, seq=1, pack_files=pack)
        seen = []
        real = su._download

        def spy(obj_base, sha, size, dest, timeout, **kw):
            if 'romfs' in str(dest):
                seen.append((dest.name, (self.root / 'save/sdcard/lumiose/romfs.manifest').exists()))
            return real(obj_base, sha, size, dest, timeout)
        with patch.object(su, '_download', side_effect=spy):
            res = self.run_update(may_restart=False)
        self.assertTrue(res.online)
        self.assertTrue(seen)
        self.assertTrue(all(not present for _, present in seen), seen)  # the old manifest is gone before any file moves
        self.assertEqual((self.root / 'save/sdcard/lumiose/romfs.manifest').read_bytes()[:4], b'LUMF')  # written last


class H6ConsistentApply(ReleaseFixes):
    def test_failed_apply_is_undone_logged_and_stops_the_run(self):
        ts.release(self.site, seq=1, launcher_files={'tools/lumiose/launcher_app.py': b'# new\n'})
        real = su._apply_launcher
        with patch.object(su, '_apply_launcher', side_effect=lambda *a, **k: real(*a, fail_after=1, **{x: y for x, y in k.items() if x != 'fail_after'})):
            res = self.run_update()
        self.assertTrue(res.launcher_error)
        self.assertTrue(any('launcher apply' in e for e in res.errors), res.errors)
        self.assertFalse(res.fault)
        self.assertFalse(res.restart)
        self.assertEqual((self.root / 'tools/lumiose/launcher_app.py').read_bytes(), b'# old entry\n')
        self.assertFalse(self.pending_exists())
        self.assertFalse(self.card_mod().exists())   # M2: the mod stage did not run after a failed launcher stage

    def test_crash_between_pending_and_journal_removal_is_undone(self):
        work = self.root / 'lumiose/launcher-update'
        (work / 'old/tools/lumiose').mkdir(parents=True)
        (work / 'old/tools/lumiose/launcher_app.py').write_bytes(b'# old entry\n')
        (self.root / 'tools/lumiose/launcher_app.py').write_bytes(b'# new, half applied\n')
        entries = [{'path': 'tools/lumiose/launcher_app.py', 'existed': True}]
        (work / 'journal.json').write_text(json.dumps({'version': 1, 'seq': 1, 'entries': entries}))
        (work / 'pending.json').write_text(json.dumps({'seq': 1, 'attempts': 0, 'entries': entries, 'previous_state': {}}))
        self.assertTrue(boot.finish_journal(self.root))
        self.assertEqual((self.root / 'tools/lumiose/launcher_app.py').read_bytes(), b'# old entry\n')
        self.assertFalse(self.pending_exists())
        self.assertFalse((work / 'journal.json').exists())


class H8Channels(ReleaseFixes):
    def set_channel(self, value):
        (self.root / 'lumiose').mkdir(exist_ok=True)
        (self.root / 'lumiose/channel.txt').write_text(value + '\n', encoding='utf-8')

    def test_off_and_test_fetch_nothing_and_keep_the_mod_and_address(self):
        for value in ('off', 'test'):
            with self.subTest(channel=value):
                self.set_channel(value)
                ts.release(self.site, seq=1, version_code=NEW_VC)
                ts.Recording.requests = []
                res = su.run(self.root, base=self.site.base, n=ts.TEST_N_HEX, e=65537, log=self.logs.append, timeout=5)
                self.assertEqual(ts.Recording.requests, [])
                self.assertFalse(res.online)
                self.assertFalse(self.card_mod().exists())

    def test_beta_uses_the_beta_folder(self):
        self.set_channel('beta')
        m = ts.release(self.site, seq=1, version_code=NEW_VC)
        m['channel'] = 'beta'
        self.site.publish(m, channel='beta')
        res = self.run_update()
        self.assertTrue(res.online)
        self.assertEqual(res.channel, 'beta')

    def test_an_unknown_channel_is_live(self):
        self.set_channel('gamma')
        self.assertEqual(su.read_channel(self.root), 'live')


class M3LauncherJson(ReleaseFixes):
    def test_first_offline_start_writes_launcher_json_with_the_build_rev(self):
        self.site.close()
        import socket
        probe = socket.socket()
        probe.bind(('127.0.0.1', 0))
        port = probe.getsockname()[1]
        probe.close()
        su.run(self.root, base='http://127.0.0.1:%d/' % port, n=ts.TEST_N_HEX, e=65537, log=self.logs.append, timeout=3)
        data = json.loads((self.root / 'save/sdcard/lumiose/launcher.json').read_text(encoding='utf-8'))
        self.assertEqual(data['rev'], su.BUILD_LAUNCHER_REV)
        self.site = ts.Site(Path(self.temp.name) / 'site2')


class M5RunNeverRaises(ReleaseFixes):
    def test_an_unexpected_error_in_the_check_is_a_fault_and_keeps_the_address(self):
        (self.root / 'lumiose').mkdir(exist_ok=True)
        (self.root / 'lumiose/launcher-state.json').write_text(json.dumps({'server': '10.0.0.9:9'}), encoding='utf-8')
        ts.release(self.site, seq=1)
        with patch.object(su, 'parse_manifest', side_effect=ValueError('boom')):
            res = self.run_update()
        self.assertIn('unexpectedly', res.fault)
        self.assertEqual(res.server, '10.0.0.9:9')

    def test_a_dropped_connection_is_neutral(self):
        with patch.object(su, '_fetch_bounded', side_effect=http.client.IncompleteRead(b'')):
            res = self.run_update()
        self.assertFalse(res.fault)
        self.assertTrue(res.errors)

    def test_a_slow_release_check_hits_the_deadline(self):
        ts.release(self.site, seq=1)
        with self.assertRaises(OSError):
            su._fetch_bounded(self.site.base + 'live/release.json', 1 << 20, 5, deadline=0)


class M6Whitelist(unittest.TestCase):
    def test_case_stdlib_and_device_names_are_refused(self):
        for bad in ('Entry.py', 'BOOT.py', 'json.py', 'os.py', 'nul.py', 'CON.py', 'Lpt1.py', 'test_x.py', 'entry.py'):
            with self.subTest(name=bad):
                self.assertFalse(su.launcher_path_ok('tools/lumiose/' + bad))

    def test_ordinary_names_pass(self):
        for good in ('setup.py', 'launcher_app.py', 'selfupdate.py', 'platform_paths.py'):
            with self.subTest(name=good):
                self.assertTrue(su.launcher_path_ok('tools/lumiose/' + good))

    def test_the_real_payload_passes_and_is_not_a_stdlib_shadow(self):
        names = sorted(p.name for p in HERE.glob('*.py') if p.name not in ('entry.py', 'boot.py') and not p.name.startswith('test_'))
        self.assertTrue({'launcher_app.py', 'selfupdate.py', 'setup.py'}.issubset(names))
        for name in names:
            with self.subTest(name=name):
                self.assertTrue(su.launcher_path_ok('tools/lumiose/' + name), name)

    def test_pack_paths_refuse_wildcards_and_trailing_dots(self):
        base = 'field/model/lumiose_custom/'
        self.assertTrue(su.pack_path_ok(base + 'a_b-1.bntx'))
        for bad in (base + 'a*.bntx', base + 'a?.bntx', base + 'a..bntx.', base + 'nul.bntx', base + 'x.bntx.'):
            with self.subTest(path=bad):
                self.assertFalse(su.pack_path_ok(bad))

    def test_case_insensitive_duplicate_in_manifest_is_refused(self):
        m = {'lumiose_release': 1, 'channel': 'live', 'version': '1.6.1', 'version_code': 1, 'min_version': 1, 'seq': 1,
             'obj_base': 'https://lumioseonline.site/downloads/release/obj/', 'notes': '',
             'mod': {'file': 'subsdk9', 'sha256': '0' * 64, 'size': 1},
             'launcher': {'rev': 1, 'files': [{'path': 'tools/lumiose/setup.py', 'sha256': '1' * 64, 'size': 1},
                                              {'path': 'tools/lumiose/Setup.py', 'sha256': '2' * 64, 'size': 1}],
                          'delete': []}}
        with self.assertRaisesRegex(su.UpdateError, 'twice'):
            su.parse_manifest(json.dumps(m).encode())


class M7SeqFloor(ReleaseFixes):
    def test_a_fresh_install_refuses_a_release_below_the_shipped_floor(self):
        ts.release(self.site, seq=3, version_code=NEW_VC)
        with patch.object(su, 'MIN_SEQ', 5):
            res = self.run_update()
        self.assertIn('older release refused', res.errors)
        self.assertFalse(res.restart)
        self.assertFalse(self.card_mod().exists())


class M9GameRunning(ReleaseFixes):
    def test_a_running_game_leaves_the_card_and_launcher_alone(self):
        ts.release(self.site, seq=1, launcher_files={'tools/lumiose/launcher_app.py': b'# new\n'}, version_code=NEW_VC)
        with patch.object(su, 'game_running', return_value=True):
            res = self.run_update()
        self.assertTrue(any('game is running' in e for e in res.errors))
        self.assertFalse(res.restart)
        self.assertFalse(self.card_mod().exists())
        self.assertEqual((self.root / 'tools/lumiose/launcher_app.py').read_bytes(), b'# old entry\n')


if __name__ == '__main__':
    unittest.main()

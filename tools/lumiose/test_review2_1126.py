"""Tests for the second review (N1 to N9). Each class names the finding it covers.

The frozen files (boot.py, entry.py) are tested as processes with a stub launcher, and as units. The updatable code is tested
through selfupdate.run against the local throwaway-key site from test_selfupdate, and through launcher_app.main with the
game calls stubbed.
"""
import contextlib
import ctypes
import http.client
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import boot
import launcher_app
import selfupdate as su
import test_selfupdate as ts

HERE = Path(__file__).resolve().parent
DAY = 24 * 3600


def stub(body: str, mark: str = 'good') -> bytes:
    """A launcher_app.py stand-in: writes its mark when started, then runs body in main()."""
    return (
        'import os\n'
        'import boot\n'
        'from pathlib import Path\n'
        'def main():\n'
        '    Path(os.environ["SHIM_TEST_MARK"]).write_text("%s", encoding="utf-8")\n' % mark
        + body).encode('utf-8')


class ShimHarness(unittest.TestCase):
    """A real install with the real entry.py and boot.py and a stub launcher; each start is a process."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / 'install'
        (self.root / 'tools' / 'lumiose').mkdir(parents=True)
        (self.root / 'lumiose').mkdir()
        for name in ('entry.py', 'boot.py'):
            (self.root / 'tools' / 'lumiose' / name).write_bytes((HERE / name).read_bytes())
        (self.root / boot.RUNTIME_EXE).write_bytes(b'MZ.. LASRecomp/v0.1.38 ..')
        self.mark = Path(self.temp.name) / 'mark.txt'
        self.launcher(stub('    return boot.HEALTHY\n'))

    def tearDown(self):
        self.temp.cleanup()

    def launcher(self, content):
        (self.root / 'tools' / 'lumiose' / 'launcher_app.py').write_bytes(content)

    def shim(self, depth=None):
        env = {k: v for k, v in os.environ.items() if k not in ('LUMIOSE_LAUNCHER_RESTARTED', 'LUMIOSE_RESTART_DEPTH')}
        env['SHIM_TEST_MARK'] = str(self.mark)
        if depth is not None:
            env['LUMIOSE_RESTART_DEPTH'] = str(depth)
        return subprocess.run([sys.executable, str(self.root / 'tools' / 'lumiose' / 'entry.py')], cwd=str(self.root),
                              env=env, capture_output=True, timeout=120)

    def write_pending(self, **fields):
        record = {'seq': 1, 'attempts': 0, 'entries': [], 'previous_state': {}}
        record.update(fields)
        (self.root / 'lumiose/launcher-update').mkdir(parents=True, exist_ok=True)
        (self.root / 'lumiose/launcher-update/pending.json').write_text(json.dumps(record), encoding='utf-8')

    def pending_path(self):
        return self.root / 'lumiose/launcher-update/pending.json'

    def log_text(self):
        path = self.root / 'logs/lumiose-launch.log'
        return path.read_text(encoding='utf-8') if path.is_file() else ''


class N1bNeutralIsBounded(ShimHarness):
    """A launcher update that only gets NEUTRAL starts is rolled back after NEUTRAL_LIMIT starts over NEUTRAL_SECONDS."""

    def test_neutral_starts_below_the_limit_keep_the_update(self):
        self.write_pending()
        for _ in range(boot.NEUTRAL_LIMIT - 1):
            self.assertFalse(boot.note_neutral(self.root))
        self.assertTrue(self.pending_path().is_file())

    def test_many_neutral_starts_within_a_day_do_not_roll_back(self):
        self.write_pending(neutral=boot.NEUTRAL_LIMIT - 1, neutral_since=int(time.time()))
        self.assertFalse(boot.note_neutral(self.root))
        self.assertTrue(self.pending_path().is_file())

    def test_eight_neutral_starts_over_three_days_roll_back(self):
        self.write_pending(neutral=boot.NEUTRAL_LIMIT - 1, neutral_since=int(time.time()) - boot.NEUTRAL_SECONDS - 60)
        self.assertTrue(boot.note_neutral(self.root))
        self.assertFalse(self.pending_path().exists())
        state = json.loads((self.root / 'lumiose/launcher-state.json').read_text(encoding='utf-8'))
        self.assertEqual([b['seq'] for b in state['bad_seqs']], [1])

    def test_the_shim_rolls_a_stuck_update_back_on_a_neutral_start(self):
        self.launcher(stub('    return boot.NEUTRAL\n'))
        self.write_pending(neutral=boot.NEUTRAL_LIMIT - 1, neutral_since=int(time.time()) - boot.NEUTRAL_SECONDS - 60)
        proc = self.shim()
        self.assertEqual(proc.returncode, 0, proc.stderr.decode('utf-8', 'replace'))
        self.assertFalse(self.pending_path().exists())
        self.assertIn('rolled back', self.log_text())


class N1cHigherSeqReplaces(unittest.TestCase):
    """A higher seq replaces a waiting update that never got a good start; the same seq does not."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = ts.install_tree(Path(self.temp.name) / 'install')
        self.site = ts.Site(Path(self.temp.name) / 'site')
        self.logs = []

    def tearDown(self):
        self.site.close()
        self.temp.cleanup()

    def run_update(self, **kw):
        return su.run(self.root, base=self.site.base, n=ts.TEST_N_HEX, e=65537, log=self.logs.append, timeout=5, **kw)

    def test_a_higher_seq_replaces_the_stuck_update(self):
        ts.release(self.site, seq=1, launcher_files={'tools/lumiose/launcher_app.py': b'# seq one\n'})
        self.assertTrue(self.run_update().restart)            # seq 1 applied: waiting for its first good start
        ts.release(self.site, seq=2, launcher_files={'tools/lumiose/launcher_app.py': b'# seq two\n'})
        res = self.run_update()
        self.assertTrue(res.restart, self.logs)
        self.assertEqual((self.root / 'tools/lumiose/launcher_app.py').read_bytes(), b'# seq two\n')
        record = json.loads((self.root / 'lumiose/launcher-update/pending.json').read_text(encoding='utf-8'))
        self.assertEqual(record['seq'], 2)
        state = json.loads((self.root / 'lumiose/launcher-state.json').read_text(encoding='utf-8'))
        self.assertIn(1, [b['seq'] for b in state['bad_seqs']])

    def test_the_same_seq_does_not_replace_a_waiting_update(self):
        ts.release(self.site, seq=1, launcher_files={'tools/lumiose/launcher_app.py': b'# seq one\n'})
        self.assertTrue(self.run_update().restart)
        res = self.run_update()
        self.assertFalse(res.restart)
        self.assertEqual((self.root / 'tools/lumiose/launcher_app.py').read_bytes(), b'# seq one\n')


class N3DamagedPendingIsRepaired(ShimHarness):
    def test_a_damaged_record_is_removed_and_the_launcher_starts(self):
        (self.root / 'lumiose/launcher-update').mkdir(parents=True)
        self.pending_path().write_text('{not json', encoding='utf-8')
        proc = self.shim()
        self.assertEqual(proc.returncode, 0, proc.stderr.decode('utf-8', 'replace'))
        self.assertTrue(self.mark.exists())
        self.assertFalse(self.pending_path().exists())
        self.assertIn('treated as no waiting launcher update', self.log_text())

    def test_a_wrong_shape_record_is_repaired_too(self):
        (self.root / 'lumiose/launcher-update').mkdir(parents=True)
        self.pending_path().write_text('[1, 2]', encoding='utf-8')
        self.assertIsNone(boot.pending(self.root))
        self.assertFalse(self.pending_path().exists())

    def test_a_damaged_record_with_a_journal_restores_the_files(self):
        work = self.root / 'lumiose/launcher-update'
        (work / 'old/tools/lumiose').mkdir(parents=True)
        (work / 'old/tools/lumiose/launcher_app.py').write_bytes(b'# old\n')
        (self.root / 'tools/lumiose/launcher_app.py').write_bytes(b'# half applied\n')
        (work / 'journal.json').write_text(json.dumps({'version': 1, 'seq': 1, 'entries': [
            {'path': 'tools/lumiose/launcher_app.py', 'existed': True}]}), encoding='utf-8')
        self.pending_path().write_text('{broken', encoding='utf-8')
        self.assertIsNone(boot.pending(self.root))
        self.assertEqual((self.root / 'tools/lumiose/launcher_app.py').read_bytes(), b'# old\n')
        self.assertFalse((work / 'journal.json').exists())


class N4DownloadsAreNotLauncherFaults(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = ts.install_tree(Path(self.temp.name) / 'install')
        self.site = ts.Site(Path(self.temp.name) / 'site')

    def tearDown(self):
        self.site.close()
        self.temp.cleanup()

    def test_the_mod_download_moves_the_record_to_prepare_and_prints_progress(self):
        (self.root / 'lumiose/launcher-update').mkdir(parents=True)
        (self.root / 'lumiose/launcher-update/pending.json').write_text(
            json.dumps({'seq': 1, 'attempts': 1, 'entries': []}), encoding='utf-8')
        ts.release(self.site, seq=1, mod=b'M' * (2 << 20))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            res = su.run(self.root, base=self.site.base, n=ts.TEST_N_HEX, e=65537, log=lambda m: None, timeout=5,
                         may_restart=False)
        self.assertTrue(res.online)
        self.assertIn('mod:', out.getvalue())   # progress on the console
        record = json.loads((self.root / 'lumiose/launcher-update/pending.json').read_text(encoding='utf-8'))
        self.assertEqual(record['phase'], 'prepare')   # a window closed now is not a launcher fault
        self.assertEqual(record['attempts'], 1)

    def test_a_dropped_chunked_download_is_neutral_not_a_fault(self):
        # N8: IncompleteRead from a chunked response, in the launcher stage and in the mod stage
        ts.release(self.site, seq=1, launcher_files={'tools/lumiose/launcher_app.py': b'# new\n'})
        with patch.object(su, '_download', side_effect=http.client.IncompleteRead(b'')):
            res = su.run(self.root, base=self.site.base, n=ts.TEST_N_HEX, e=65537, log=lambda m: None, timeout=5)
        self.assertFalse(res.fault)
        self.assertTrue(res.launcher_error)
        self.assertFalse(res.restart)
        self.assertFalse(res.verified)

    def test_a_dropped_mod_download_is_neutral_not_a_fault(self):
        ts.release(self.site, seq=1)
        with patch.object(su, '_download', side_effect=http.client.IncompleteRead(b'')):
            res = su.run(self.root, base=self.site.base, n=ts.TEST_N_HEX, e=65537, log=lambda m: None, timeout=5,
                         may_restart=False)
        self.assertFalse(res.fault)
        self.assertTrue(any('mod download' in e for e in res.errors), res.errors)


class N5LocalFileErrorsArePlayerSide(ShimHarness):
    def test_a_damaged_config_is_a_player_error_even_with_a_waiting_update(self):
        (self.root / 'lumiose/update-state.json').write_text('{}', encoding='utf-8')
        (self.root / 'lumiose/config.json').write_text('{damaged', encoding='utf-8')
        (self.root / 'lumiose/launcher-code-revision.txt').write_text(launcher_app.GAME_CODE_REVISION, encoding='utf-8')
        self.write_pending(phase=None)
        ok = su.Result(online=True, seq=1)
        with patch.object(launcher_app, 'ROOT', self.root), patch.object(launcher_app.selfupdate, 'run', return_value=ok), \
             patch.object(launcher_app, 'check_game_version'), patch.object(launcher_app, 'show_version'), \
             patch.object(launcher_app, 'launch') as launch, patch.object(launcher_app.os, 'chdir'):
            with self.assertRaises(boot.PlayerError):
                launcher_app.main()
            launch.assert_not_called()

    def test_an_unwritable_revision_marker_after_the_launch_is_only_logged(self):
        (self.root / 'lumiose/update-state.json').write_text('{}', encoding='utf-8')
        (self.root / 'lumiose/config.json').write_text(json.dumps({'server': '10.0.0.9:9'}), encoding='utf-8')
        (self.root / 'lumiose/launcher-code-revision.txt').write_text('stale revision', encoding='utf-8')

        def fake_setup(cmd, cwd=None, env=None, **kw):  # the game-setup exe reports ready, as the real one does
            (self.root / env['LUMIOSE_SETUP_DONE']).write_text('ready', encoding='utf-8')
            (self.root / 'extracted').mkdir(exist_ok=True)
            (self.root / 'extracted' / (launcher_app.GAME_LIBRARY + '.id')).write_text('id', encoding='utf-8')
            return type('R', (), {'returncode': 0})()
        ok = su.Result(online=True, seq=1)
        with patch.object(launcher_app, 'ROOT', self.root), patch.object(launcher_app.selfupdate, 'run', return_value=ok),              patch.object(launcher_app, 'check_game_version'), patch.object(launcher_app, 'show_version'),              patch.object(launcher_app, 'launch'), patch.object(launcher_app.os, 'chdir'),              patch.object(launcher_app.os, 'replace', side_effect=OSError('locked')),              patch.object(launcher_app.subprocess, 'run', side_effect=fake_setup):
            status = launcher_app.main()
        self.assertEqual(status, boot.HEALTHY)


class N6ChannelFile(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / 'install'
        (self.root / 'lumiose').mkdir(parents=True)

    def tearDown(self):
        self.temp.cleanup()

    def channel(self, raw: bytes, log=None):
        (self.root / 'lumiose/channel.txt').write_bytes(raw)
        return su.read_channel(self.root, log)

    def test_text_encodings_comments_whitespace_and_case(self):
        self.assertEqual(self.channel('off'.encode('utf-16')), 'off')            # UTF-16 with BOM (Notepad)
        self.assertEqual(self.channel('off'.encode('utf-16-le')), 'off')         # UTF-16 without BOM
        self.assertEqual(self.channel('﻿test'.encode('utf-8')), 'test')     # UTF-8 with BOM
        self.assertEqual(self.channel(b'off # my test install\r\n'), 'off')
        self.assertEqual(self.channel(b'  TEST  \r\n'), 'test')
        self.assertEqual(self.channel(b'# a note\nbeta\n'), 'beta')

    def test_an_unknown_value_keeps_the_channel_in_use(self):
        (self.root / 'lumiose/launcher-state.json').write_text(json.dumps({'channel': 'off'}), encoding='utf-8')
        self.assertEqual(self.channel(b'gamma'), 'off')
        self.assertEqual(self.channel(b''), 'off')

    def test_an_unknown_value_with_no_saved_channel_is_live(self):
        self.assertEqual(self.channel(b'gamma'), 'live')

    def test_a_deleted_file_goes_back_to_live(self):  # R8: deleted = the default, live
        (self.root / 'lumiose/launcher-state.json').write_text(json.dumps({'channel': 'test'}), encoding='utf-8')
        self.assertEqual(su.read_channel(self.root), 'live')

    def test_channel_txt_txt_is_warned_about(self):
        (self.root / 'lumiose/channel.txt.txt').write_text('off', encoding='utf-8')
        lines = []
        self.assertEqual(su.read_channel(self.root, lines.append), 'live')
        self.assertTrue(any('channel.txt.txt' in line for line in lines), lines)

    def test_a_test_install_without_a_saved_address_stops_with_a_message(self):
        (self.root / 'lumiose/channel.txt').write_text('test', encoding='utf-8')
        (self.root / 'lumiose/update-state.json').write_text('{}', encoding='utf-8')
        (self.root / 'lumiose/config.json').write_text(json.dumps({'server': ''}), encoding='utf-8')
        (self.root / 'lumiose/launcher-code-revision.txt').write_text(launcher_app.GAME_CODE_REVISION, encoding='utf-8')
        with patch.object(launcher_app, 'ROOT', self.root), patch.object(launcher_app, 'check_game_version'), \
             patch.object(launcher_app, 'show_version'), patch.object(launcher_app, 'launch') as launch, \
             patch.object(launcher_app.os, 'chdir'):
            with self.assertRaisesRegex(boot.PlayerError, 'no relay address'):
                launcher_app.main()
            launch.assert_not_called()

    def test_a_test_install_keeps_its_own_saved_address(self):
        (self.root / 'lumiose/channel.txt').write_text('test', encoding='utf-8')
        (self.root / 'lumiose/update-state.json').write_text('{}', encoding='utf-8')
        (self.root / 'lumiose/config.json').write_text(json.dumps({'server': '10.0.0.9:9'}), encoding='utf-8')
        (self.root / 'lumiose/launcher-code-revision.txt').write_text(launcher_app.GAME_CODE_REVISION, encoding='utf-8')
        with patch.object(launcher_app, 'ROOT', self.root), patch.object(launcher_app, 'check_game_version'), \
             patch.object(launcher_app, 'show_version'), patch.object(launcher_app, 'launch'), \
             patch.object(launcher_app.os, 'chdir'):
            launcher_app.main()
        cfg = json.loads((self.root / 'lumiose/config.json').read_text(encoding='utf-8'))
        self.assertEqual(cfg['server'], '10.0.0.9:9')
        self.assertNotEqual(cfg['server'], launcher_app.DEFAULT_SERVER)

    def test_the_seq_floor_is_kept_per_channel(self):
        state = {'floors': {'beta': 50}, 'channel': 'live'}
        (self.root / 'lumiose/launcher-state.json').write_text(json.dumps(state), encoding='utf-8')
        site = ts.Site(self.root.parent / 'site')
        try:
            ts.release(site, seq=10)
            res = su.run(self.root, base=site.base, n=ts.TEST_N_HEX, e=65537, log=lambda m: None, timeout=5, channel='live')
            self.assertTrue(res.online)
            res = su.run(self.root, base=site.base, n=ts.TEST_N_HEX, e=65537, log=lambda m: None, timeout=5, channel='beta')
            self.assertFalse(res.online)   # beta's own floor (50) refuses seq 10
        finally:
            site.close()


class N7GameRunningMeansLocked(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        (self.root / 'lasrecomp.exe').write_bytes(b'MZ..')

    def tearDown(self):
        self.temp.cleanup()

    @unittest.skipUnless(os.name == 'nt', 'Windows file sharing')
    def test_a_read_only_exe_is_not_a_running_game(self):
        os.chmod(self.root / 'lasrecomp.exe', stat.S_IREAD)
        try:
            self.assertFalse(su.game_running(self.root))
        finally:
            os.chmod(self.root / 'lasrecomp.exe', stat.S_IREAD | stat.S_IWRITE)

    @unittest.skipUnless(os.name == 'nt', 'Windows file sharing')
    def test_an_exe_held_open_by_a_process_is_a_running_game(self):
        kernel = ctypes.windll.kernel32
        GENERIC_READ, FILE_SHARE_READ, OPEN_EXISTING, NORMAL = 0x80000000, 0x1, 3, 0x80
        handle = kernel.CreateFileW(str(self.root / 'lasrecomp.exe'), GENERIC_READ, FILE_SHARE_READ, None,
                                    OPEN_EXISTING, NORMAL, None)
        self.assertNotEqual(handle, ctypes.c_void_p(-1).value)
        try:
            self.assertTrue(su.game_running(self.root))
        finally:
            kernel.CloseHandle(handle)
        self.assertFalse(su.game_running(self.root))


class N9Leftovers(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = ts.install_tree(Path(self.temp.name) / 'install')
        self.site = ts.Site(Path(self.temp.name) / 'site')

    def tearDown(self):
        self.site.close()
        self.temp.cleanup()

    def run_update(self, **kw):
        return su.run(self.root, base=self.site.base, n=ts.TEST_N_HEX, e=65537, log=lambda m: None, timeout=5, **kw)

    def test_the_pack_is_left_alone_when_the_card_keeps_a_newer_mod(self):
        (self.root / 'lumiose').mkdir(exist_ok=True)
        (self.root / 'lumiose/update-state.json').write_text(json.dumps({'version': [1, 5, 9, 11]}), encoding='utf-8')
        card_mod = self.root / 'save/sdcard' / ts.MOD_CARD
        card_mod.parent.mkdir(parents=True)
        card_mod.write_bytes(b'NEWER')
        ts.release(self.site, seq=1, pack_files={'field/model/lumiose_custom/a.bntx': b'A' * 30})
        self.run_update(may_restart=False)
        self.assertFalse((self.root / 'save/sdcard/lumiose/romfs.manifest').exists())
        self.assertFalse((self.root / 'save/sdcard/lumiose/romfs').exists())

    def test_a_blacklist_entry_from_a_fast_clock_expires(self):
        (self.root / 'lumiose').mkdir(exist_ok=True)
        future = int(time.time()) + 10 * DAY   # written while the clock was ahead
        (self.root / 'lumiose/launcher-state.json').write_text(json.dumps({'bad_seqs': [{'seq': 1, 'time': future}]}), encoding='utf-8')
        ts.release(self.site, seq=1, launcher_files={'tools/lumiose/launcher_app.py': b'# new\n'})
        self.assertTrue(self.run_update().restart)

    def test_damaged_numbers_in_the_state_do_not_fault(self):
        (self.root / 'lumiose').mkdir(exist_ok=True)
        (self.root / 'lumiose/launcher-state.json').write_text(json.dumps({'applied_seq': 'x', 'version_code': 'y',
                                                                          'bad_seqs': 'oops', 'floors': 7}), encoding='utf-8')
        ts.release(self.site, seq=1)
        res = self.run_update(may_restart=False)
        self.assertFalse(res.fault)
        self.assertTrue(res.online)

    def test_a_rollback_restores_every_state_key_from_before_the_update(self):
        (self.root / 'lumiose').mkdir(exist_ok=True)
        (self.root / 'lumiose/launcher-state.json').write_text(json.dumps({'custom_later_key': 'keep me'}), encoding='utf-8')
        ts.release(self.site, seq=1, launcher_files={'tools/lumiose/launcher_app.py': b'# new\n'})
        self.assertTrue(self.run_update().restart)
        self.assertTrue(boot.rollback(self.root, 'test'))
        state = json.loads((self.root / 'lumiose/launcher-state.json').read_text(encoding='utf-8'))
        self.assertEqual(state['custom_later_key'], 'keep me')
        self.assertNotIn('applied_seq', state)


class FrozenRestartChain(ShimHarness):
    def test_the_shim_stops_restarting_itself_after_the_depth_limit(self):
        self.launcher(stub('    return boot.RESTART\n'))  # every start asks for another start
        proc = self.shim()
        self.assertEqual(proc.returncode, 1)
        self.assertIn(b'restarted itself too often', proc.stderr)

    def test_a_depth_already_at_the_limit_does_not_start_another_copy(self):
        self.launcher(stub('    return boot.RESTART\n'))
        proc = self.shim(depth=boot.MAX_RESTART_DEPTH)
        self.assertEqual(proc.returncode, 1)
        self.assertIn(b'restarted itself too often', proc.stderr)


if __name__ == '__main__':
    unittest.main()

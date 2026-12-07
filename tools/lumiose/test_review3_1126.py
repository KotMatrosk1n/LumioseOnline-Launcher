"""Tests for the third review (R1 to R4 frozen; R7, R8 updatable). Each class names the finding it covers.

Frozen files: entry.py and boot.py are tested as processes (a real stub launcher) and in-process with the install root
patched in, so a record write failure can be injected. Nothing here touches the real install folder.
"""
import contextlib
import importlib.util
import io
import json
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

import boot
import launcher_app
import selfupdate as su
import test_review2_1126 as r2
import test_selfupdate as ts

HERE = Path(__file__).resolve().parent


def load_entry():
    spec = importlib.util.spec_from_file_location('lumiose_entry_under_test', HERE / 'entry.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class R1NeutralRollbackRunsOnce(r2.ShimHarness):
    """The 8th NEUTRAL start after 3 days rolls the update back; the game is started once, not again by a restart."""

    def test_main_runs_exactly_once_when_the_neutral_rollback_fires(self):
        counter = Path(self.temp.name) / 'runs.txt'
        self.launcher(('import os\nfrom pathlib import Path\nimport boot\n'
                       'def main():\n'
                       '    with open(%r, "a", encoding="utf-8") as f:\n'
                       '        f.write("run\\n")\n'
                       '    return boot.NEUTRAL\n' % str(counter)).encode('utf-8'))
        self.write_pending(neutral=boot.NEUTRAL_LIMIT - 1,
                           neutral_since=int(__import__('time').time()) - boot.NEUTRAL_SECONDS - 60)
        proc = self.shim()
        self.assertEqual(proc.returncode, 0, proc.stderr.decode('utf-8', 'replace'))
        self.assertEqual(counter.read_text(encoding='utf-8').count('run'), 1)   # exactly one start of the game
        self.assertFalse(self.pending_path().exists())                          # the rollback happened ...
        self.assertIn('rolled back', self.log_text())                           # ... and says so
        self.assertNotIn('restarted', self.log_text())                          # ... without a second start


class R2RecordWritesNeverDecideTheStart(unittest.TestCase):
    """A record that cannot be written is logged; the start outcome is not changed, and no good update is rolled back."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / 'install'
        self.root.mkdir()
        (self.root / boot.RUNTIME_EXE).write_bytes(b'MZ.. LASRecomp/v0.1.38 ..')
        (self.root / 'lumiose/launcher-update').mkdir(parents=True)
        (self.root / 'lumiose/launcher-update/pending.json').write_text(
            json.dumps({'seq': 3, 'attempts': 0, 'entries': [], 'previous_state': {}}), encoding='utf-8')
        self.entry = load_entry()
        self.entry.ROOT = self.root

    def tearDown(self):
        self.temp.cleanup()
        sys.modules.pop('launcher_app', None)

    def start_with(self, result):
        sys.modules['launcher_app'] = types.SimpleNamespace(main=lambda: result)
        return self.entry.start()

    def test_neutral_start_with_an_unwritable_record_still_returns_normally(self):
        with patch.object(boot, '_write', side_effect=PermissionError(13, 'disk full')):
            self.assertEqual(self.start_with(boot.NEUTRAL), boot.NEUTRAL)
        self.assertTrue((self.root / 'lumiose/launcher-update/pending.json').is_file())  # kept, not rolled back
        self.assertIn('not recorded', (self.root / 'logs/lumiose-launch.log').read_text(encoding='utf-8'))

    def test_healthy_start_whose_record_cannot_be_cleared_is_still_healthy(self):
        with patch.object(boot, 'mark_healthy', side_effect=PermissionError(13, 'locked')):
            self.assertEqual(self.start_with(boot.HEALTHY), boot.HEALTHY)   # not a failed start, no rollback

    def test_mark_healthy_itself_does_not_raise_on_a_locked_record(self):
        with patch.object(Path, 'unlink', side_effect=PermissionError(13, 'locked')):
            boot.mark_healthy(self.root)   # must not raise
        self.assertIn('not cleared', (self.root / 'logs/lumiose-launch.log').read_text(encoding='utf-8'))

    def test_a_phase_that_cannot_be_recorded_is_logged_and_the_start_goes_on(self):
        with patch.object(boot, '_write', side_effect=PermissionError(13, 'locked')):
            boot.set_phase(self.root, 'prepare')   # must not raise
        self.assertIn('not recorded', (self.root / 'logs/lumiose-launch.log').read_text(encoding='utf-8'))

    def test_a_neutral_count_that_cannot_be_written_does_not_roll_back(self):
        with patch.object(boot, '_write', side_effect=PermissionError(13, 'locked')):
            self.assertFalse(boot.note_neutral(self.root))
        self.assertTrue((self.root / 'lumiose/launcher-update/pending.json').is_file())


class R3DamagedJournal(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / 'install'
        self.work = self.root / 'lumiose/launcher-update'
        (self.root / 'tools/lumiose').mkdir(parents=True)
        (self.work / 'old/tools/lumiose').mkdir(parents=True)
        (self.work / 'old/tools/lumiose/launcher_app.py').write_bytes(b'# old\n')
        (self.root / 'tools/lumiose/launcher_app.py').write_bytes(b'# half applied\n')

    def tearDown(self):
        self.temp.cleanup()

    def test_a_damaged_journal_with_a_valid_record_is_undone_from_the_record(self):
        (self.work / 'journal.json').write_text('{damaged', encoding='utf-8')
        (self.work / 'pending.json').write_text(json.dumps({'seq': 4, 'attempts': 0, 'previous_state': {}, 'entries': [
            {'path': 'tools/lumiose/launcher_app.py', 'existed': True}]}), encoding='utf-8')
        self.assertTrue(boot.finish_journal(self.root))
        self.assertEqual((self.root / 'tools/lumiose/launcher_app.py').read_bytes(), b'# old\n')
        self.assertFalse((self.work / 'journal.json').exists())
        self.assertFalse((self.work / 'pending.json').exists())

    def test_a_damaged_journal_with_no_record_is_set_aside_and_the_start_goes_on(self):
        (self.work / 'journal.json').write_text('[1, 2]', encoding='utf-8')   # wrong shape counts as damaged
        self.assertFalse(boot.finish_journal(self.root))                      # no exception
        self.assertFalse((self.work / 'journal.json').exists())
        self.assertTrue((self.root / 'lumiose/journal-damaged.json').is_file())
        self.assertEqual((self.root / 'tools/lumiose/launcher_app.py').read_bytes(), b'# half applied\n')  # not touched
        self.assertIn('set aside', (self.root / 'logs/lumiose-launch.log').read_text(encoding='utf-8'))

    def test_a_later_update_is_not_blocked_by_the_damaged_journal(self):
        (self.work / 'journal.json').write_text('{damaged', encoding='utf-8')
        boot.finish_journal(self.root)
        self.assertIsNone(boot.pending(self.root))
        self.assertFalse((self.work / 'journal.json').exists())


class R4LostOldSet(r2.ShimHarness):
    def test_a_fault_with_the_old_files_gone_reports_the_real_fault_and_clears_the_record(self):
        self.launcher(r2.stub('    raise RuntimeError("the real fault")\n'))
        self.write_pending(seq=5, entries=[{'path': 'tools/lumiose/launcher_app.py', 'existed': True}])
        proc = self.shim()
        self.assertEqual(proc.returncode, 1)
        self.assertIn(b'the real fault', proc.stderr)                  # the real fault, not "could not be restored"
        self.assertFalse(self.pending_path().exists())                  # the waiting state is cleared
        state = json.loads((self.root / 'lumiose/launcher-state.json').read_text(encoding='utf-8'))
        self.assertEqual([b['seq'] for b in state['bad_seqs']], [5])   # and the seq is not tried again for a day
        self.assertIn('rollback failed', self.log_text())


class R7LockedStateIsNotAFault(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = ts.install_tree(Path(self.temp.name) / 'install')
        self.site = ts.Site(Path(self.temp.name) / 'site')

    def tearDown(self):
        self.site.close()
        self.temp.cleanup()

    def test_a_locked_state_write_is_a_neutral_error(self):
        ts.release(self.site, seq=1)
        with patch.object(su, '_write_json', side_effect=PermissionError(13, 'locked')):
            res = su.run(self.root, base=self.site.base, n=ts.TEST_N_HEX, e=65537, log=lambda m: None, timeout=5)
        self.assertFalse(res.fault)
        self.assertTrue(any('local file' in e for e in res.errors), res.errors)
        self.assertFalse(res.verified)

    def test_a_locked_state_read_is_not_a_fault(self):
        ts.release(self.site, seq=1)
        (self.root / 'lumiose').mkdir(exist_ok=True)
        (self.root / 'lumiose/launcher-state.json').write_text('{}', encoding='utf-8')
        with patch.object(su, '_read_json', side_effect=PermissionError(13, 'locked')):
            res = su.run(self.root, base=self.site.base, n=ts.TEST_N_HEX, e=65537, log=lambda m: None, timeout=5)
        self.assertFalse(res.fault)

    def test_a_locked_journal_on_the_first_step_is_neutral(self):
        with patch.object(su, 'recover', side_effect=PermissionError(13, 'locked')):
            res = su.run(self.root, base=self.site.base, n=ts.TEST_N_HEX, e=65537, log=lambda m: None, timeout=5)
        self.assertFalse(res.fault)
        self.assertTrue(res.errors)


class R7LockedRevisionMarkerIsPlayerSide(r2.ShimHarness):
    def test_an_unreadable_revision_marker_is_a_player_error_with_a_waiting_update(self):
        (self.root / 'lumiose').mkdir(exist_ok=True)
        (self.root / 'lumiose/update-state.json').write_text('{}', encoding='utf-8')
        (self.root / 'lumiose/launcher-code-revision.txt').mkdir()     # a folder where the marker should be: unreadable
        self.write_pending()
        with patch.object(launcher_app, 'ROOT', self.root), patch.object(launcher_app, 'check_game_version'), \
             patch.object(launcher_app, 'launch') as launch, patch.object(launcher_app.os, 'chdir'):
            with self.assertRaises(boot.PlayerError):
                launcher_app.main()
            launch.assert_not_called()


class R8ChannelDeletionAndNotices(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / 'install'
        (self.root / 'lumiose').mkdir(parents=True)

    def tearDown(self):
        self.temp.cleanup()

    def test_a_deleted_channel_file_goes_back_to_live(self):
        (self.root / 'lumiose/launcher-state.json').write_text(json.dumps({'channel': 'off'}), encoding='utf-8')
        self.assertEqual(su.read_channel(self.root), 'live')

    def test_the_deleted_file_is_announced_on_the_console(self):
        (self.root / 'lumiose/launcher-state.json').write_text(json.dumps({'channel': 'off'}), encoding='utf-8')
        (self.root / 'lumiose/config.json').write_text(json.dumps({'server': '10.0.0.9:9'}), encoding='utf-8')
        (self.root / 'lumiose/update-state.json').write_text('{}', encoding='utf-8')
        (self.root / 'lumiose/launcher-code-revision.txt').write_text(launcher_app.GAME_CODE_REVISION, encoding='utf-8')
        out = io.StringIO()
        with patch.object(launcher_app, 'ROOT', self.root), patch.object(launcher_app, 'check_game_version'), \
             patch.object(launcher_app, 'show_version'), patch.object(launcher_app, 'launch'), \
             patch.object(launcher_app.selfupdate, 'run', return_value=su.Result(channel='live')), \
             patch.object(launcher_app.os, 'chdir'), contextlib.redirect_stdout(out):
            launcher_app.main()
        self.assertIn('channel.txt is missing: updates are back on (channel live)', out.getvalue())

    def test_an_off_install_says_so_on_every_start(self):
        (self.root / 'lumiose/channel.txt').write_text('off', encoding='utf-8')
        (self.root / 'lumiose/update-state.json').write_text('{}', encoding='utf-8')
        (self.root / 'lumiose/config.json').write_text(json.dumps({'server': '10.0.0.9:9'}), encoding='utf-8')
        (self.root / 'lumiose/launcher-code-revision.txt').write_text(launcher_app.GAME_CODE_REVISION, encoding='utf-8')
        out = io.StringIO()
        with patch.object(launcher_app, 'ROOT', self.root), patch.object(launcher_app, 'check_game_version'), \
             patch.object(launcher_app, 'show_version'), patch.object(launcher_app, 'launch'), \
             patch.object(launcher_app.os, 'chdir'), contextlib.redirect_stdout(out):
            launcher_app.main()
        self.assertIn('Updates are off for this install (channel off). Write live in lumiose/channel.txt', out.getvalue())


if __name__ == '__main__':
    unittest.main()

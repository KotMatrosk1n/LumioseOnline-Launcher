import importlib.util
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from selfupdate import WindowsRecompOffer

spec = importlib.util.spec_from_file_location('auto_launch', Path(__file__).with_name('auto_launch.py'))
launcher = importlib.util.module_from_spec(spec)
spec.loader.exec_module(launcher)


class UpdateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.install = self.root / 'install'
        self.mod = self.install / 'lumiose'
        self.mod.mkdir(parents=True)
        for name in ('subsdk9', launcher.MODULE_LIBRARY, launcher.GAME_LIBRARY):
            (self.mod / name).write_bytes(('old ' + name).encode())
        (self.mod / (launcher.GAME_LIBRARY + '.id')).write_text('game-id')
        (self.install / 'extracted').mkdir()
        (self.install / 'extracted' / (launcher.GAME_LIBRARY + '.id')).write_text('game-id')
        self.download = self.install / 'save/sdcard/atmosphere/contents/0100F43008C44000/exefs/subsdk9'
        self.download.parent.mkdir(parents=True)
        self.download.write_bytes(b'old download')
        self.state = self.mod / 'update-state.json'
        self.initial = {'build_id': 'a' * 40, 'version': [1, 3, 9, 1], 'download_hash': launcher.digest(self.download),
                        'compat_revision': launcher.PREPARED_COMPAT_REVISION,
                        'active_hashes': {n: launcher.digest(self.mod / n)
                                          for n in ('subsdk9', launcher.MODULE_LIBRARY, launcher.GAME_LIBRARY)}}
        launcher.write_state(self.state, self.initial)
        self.config = self.root / 'config.json'
        self.config.write_text(json.dumps({'install': str(self.install), 'reference': 'ref', 'vanilla': 'vanilla',
                                           'zig': 'zig', 'cache': 'cache', 'server': 'example:1'}))
        # These tests use dummy module bytes to exercise state and preparation scheduling.
        # The real NSO and compatibility profile validation are tested separately.
        def candidate_info(path):
            sha256 = launcher.digest(path)
            return {'download_sha256': sha256, 'base_sha256': sha256}
        self.enterContext(patch.object(launcher.update_compat, 'read_candidate', side_effect=candidate_info))

    def tearDown(self): self.tmp.cleanup()

    def test_no_update_launches_active_version(self):
        with patch.object(launcher.subprocess, 'Popen') as launch:
            launcher.launch(self.config)
            self.assertEqual(launch.call_count, 1)
            self.assertEqual(json.loads(self.state.read_text()), self.initial)

    def test_download_matching_active_module_is_not_rebuilt(self):
        self.download.write_bytes((self.mod / 'subsdk9').read_bytes())
        with patch.object(launcher.subprocess, 'run') as prepare, patch.object(launcher.subprocess, 'Popen') as launch:
            launcher.launch(self.config)
            prepare.assert_not_called()
            launch.assert_called_once()
            self.assertEqual(json.loads(self.state.read_text())['download_hash'], launcher.digest(self.download))

    def test_retagged_module_is_rebuilt_when_download_matches(self):
        self.download.write_bytes((self.mod / 'subsdk9').read_bytes())
        self.initial['force_rebuild_same_module'] = True
        launcher.write_state(self.state, self.initial)
        with patch.object(launcher.subprocess, 'run') as prepare, patch.object(launcher.subprocess, 'Popen') as launch:
            prepare.return_value.returncode = 1
            with self.assertRaisesRegex(RuntimeError, 'could not be prepared'):
                launcher.launch(self.config)
            prepare.assert_called_once()
            launch.assert_not_called()
            self.assertEqual(json.loads(self.state.read_text()), self.initial)

    def test_failed_preparation_blocks_launch_and_preserves_state(self):
        self.download.write_bytes(b'new download')
        with patch.object(launcher.subprocess, 'run') as run, patch.object(launcher.subprocess, 'Popen') as launch:
            run.return_value.returncode = 1
            with self.assertRaisesRegex(RuntimeError, 'could not be prepared'):
                launcher.launch(self.config)
            launch.assert_not_called()
            self.assertEqual(json.loads(self.state.read_text()), self.initial)

    def test_launcher_upgrade_rebuilds_active_mod_for_new_game_code(self):
        new_id = self.install / 'extracted' / (launcher.GAME_LIBRARY + '.id')
        new_id.write_text('new-game-id')
        def prepare(cmd, **kwargs):
            self.assertEqual(Path(cmd[cmd.index('--candidate') + 1]), self.mod / 'subsdk9')
            work = Path(cmd[cmd.index('--work') + 1]); staged = work / 'input/exefs/subsdk9'
            staged.parent.mkdir(parents=True); staged.write_bytes((self.mod / 'subsdk9').read_bytes())
            (work / launcher.MODULE_LIBRARY).write_bytes(b'new module')
            (work / launcher.GAME_LIBRARY).write_bytes(b'new game code')
            (work / 'prepared.json').write_text(json.dumps({'build_id': 'a' * 40, 'version': [1, 3, 9, 1]}))
            return type('Result', (), {'returncode': 0})()
        with patch.object(launcher.subprocess, 'run', side_effect=prepare) as run, patch.object(launcher.subprocess, 'Popen') as start:
            launcher.launch(self.config)
            self.assertEqual(run.call_count, 1); start.assert_called_once()
            state = json.loads(self.state.read_text())
            self.assertEqual((self.mod / 'versions' / state['version_dir'] / (launcher.GAME_LIBRARY + '.id')).read_text(), 'new-game-id')
            self.assertEqual((self.mod / (launcher.GAME_LIBRARY + '.id')).read_text(), 'new-game-id')
            launcher.launch(self.config, prepare_only=True)
            self.assertEqual(run.call_count, 1)

    def test_launcher_upgrade_failure_leaves_previous_state_and_id(self):
        (self.install / 'extracted' / (launcher.GAME_LIBRARY + '.id')).write_text('new-game-id')
        with patch.object(launcher.subprocess, 'run') as run, patch.object(launcher.subprocess, 'Popen') as start:
            run.return_value.returncode = 1
            with self.assertRaisesRegex(RuntimeError, 'could not be prepared'):
                launcher.launch(self.config)
            start.assert_not_called()
            self.assertEqual(json.loads(self.state.read_text()), self.initial)
            self.assertEqual((self.mod / (launcher.GAME_LIBRARY + '.id')).read_text(), 'game-id')

    def test_success_activates_complete_matching_set(self):
        self.download.write_bytes(b'new download')
        def prepare(cmd, **kwargs):
            work = Path(cmd[cmd.index('--work') + 1])
            staged = work / 'input/exefs/subsdk9'
            staged.parent.mkdir(parents=True)
            staged.write_bytes(self.download.read_bytes())
            (work / launcher.MODULE_LIBRARY).write_bytes(b'new module')
            (work / launcher.GAME_LIBRARY).write_bytes(b'new game code')
            (work / 'prepared.json').write_text(json.dumps({'build_id': 'b' * 40, 'version': [1, 3, 10, 0]}))
            return type('Result', (), {'returncode': 0})()
        with patch.object(launcher.subprocess, 'run', side_effect=prepare), patch.object(launcher.subprocess, 'Popen') as launch:
            launcher.launch(self.config)
            self.assertEqual(launch.call_count, 1)
            state = json.loads(self.state.read_text())
            self.assertEqual(state['download_hash'], launcher.digest(self.download))
            self.assertEqual(state['build_id'], 'b' * 40)
            self.assertTrue((self.mod / 'versions' / state['version_dir'] / launcher.GAME_LIBRARY).is_file())

    @patch.object(launcher, 'WINDOWS', True)
    def test_windows_recomp_activation_leaves_the_card_and_save_alone(self):
        candidate = self.mod / 'windows-recomp.subsdk9'
        candidate.write_bytes(b'Windows Recomp mod')
        offer = WindowsRecompOffer(candidate, 0x01030A00, launcher.digest(candidate))
        save = self.install / 'save/unchanged'
        save.write_bytes(b'existing save')

        def prepare(cmd, **kwargs):
            self.assertEqual(Path(cmd[cmd.index('--candidate') + 1]), candidate)
            self.assertEqual(int(cmd[cmd.index('--recomp-version') + 1]), offer.version_code)
            work = Path(cmd[cmd.index('--work') + 1])
            staged = work / 'input/exefs/subsdk9'
            staged.parent.mkdir(parents=True)
            staged.write_bytes(candidate.read_bytes())
            (work / launcher.MODULE_LIBRARY).write_bytes(b'new module')
            (work / launcher.GAME_LIBRARY).write_bytes(b'new game code')
            (work / 'prepared.json').write_text(json.dumps({'build_id': 'b' * 40, 'version': [1, 3, 10, 0]}))
            return launcher.subprocess.CompletedProcess(cmd, 0)

        with patch.object(launcher.subprocess, 'run', side_effect=prepare) as prepare_run:
            launcher.launch(self.config, prepare_only=True, windows_recomp=offer)
            launcher.launch(self.config, prepare_only=True)
        prepare_run.assert_called_once()
        active = json.loads(self.state.read_text())
        self.assertEqual(active['version'], [1, 3, 10, 0])
        self.assertTrue(active['windows_recomp'])
        self.assertEqual(active['active_hashes']['subsdk9'], offer.sha256)
        self.assertEqual(active['download_hash'], self.initial['download_hash'])
        self.assertEqual(self.download.read_bytes(), b'old download')
        self.assertEqual(save.read_bytes(), b'existing save')

    @patch.object(launcher, 'WINDOWS', True)
    def test_windows_recomp_preparation_failure_keeps_the_current_mod(self):
        candidate = self.mod / 'windows-recomp.subsdk9'
        candidate.write_bytes(b'Windows Recomp mod')
        offer = WindowsRecompOffer(candidate, 0x01030A00, launcher.digest(candidate))
        with patch.object(launcher.subprocess, 'run', return_value=launcher.subprocess.CompletedProcess([], 1)) as prepare:
            launcher.launch(self.config, prepare_only=True, windows_recomp=offer)
        prepare.assert_called_once()
        self.assertEqual(json.loads(self.state.read_text()), self.initial)
        self.assertEqual(self.download.read_bytes(), b'old download')

    @patch.object(launcher, 'WINDOWS', True)
    def test_migrated_install_requires_recomp_for_the_next_relay_download(self):
        self.initial['windows_recomp'] = True
        launcher.write_state(self.state, self.initial)
        self.download.write_bytes(b'wrong platform')
        with patch.object(launcher.subprocess, 'run', return_value=launcher.subprocess.CompletedProcess([], 1)) as prepare:
            launcher.launch(self.config, prepare_only=True)
        self.assertIn('--recomp-only', prepare.call_args.args[0])
        self.assertEqual(json.loads(self.state.read_text()), self.initial)

    def test_installed_1311_is_refreshed_once(self):
        build = 'c754ba10deedfed696a55010c8dd9131c508a647'
        self.initial.update(build_id=build, version=[1, 3, 11, 0], compat_revision=0)
        launcher.write_state(self.state, self.initial)
        def prepare(cmd, **kwargs):
            self.assertEqual(Path(cmd[cmd.index('--candidate') + 1]), self.mod / 'subsdk9')
            work = Path(cmd[cmd.index('--work') + 1]); staged = work / 'input/exefs/subsdk9'
            staged.parent.mkdir(parents=True); staged.write_bytes((self.mod / 'subsdk9').read_bytes())
            (work / launcher.MODULE_LIBRARY).write_bytes(b'corrected module')
            (work / launcher.GAME_LIBRARY).write_bytes(b'matching game code')
            (work / 'prepared.json').write_text(json.dumps({'build_id': build, 'version': [1, 3, 11, 0]}))
            return type('Result', (), {'returncode': 0})()
        with patch.object(launcher.subprocess, 'run', side_effect=prepare) as run, patch.object(launcher.subprocess, 'Popen'):
            launcher.launch(self.config)
            state = json.loads(self.state.read_text())
            self.assertEqual(state['compat_revision'], launcher.PREPARED_COMPAT_REVISION)
            expected_suffix = '-switch1' + launcher.PREPARED_VERSION_SUFFIX if launcher.WINDOWS else '-volatile2'
            self.assertTrue(state['version_dir'].endswith(expected_suffix))
            launcher.launch(self.config)
            self.assertEqual(run.call_count, 1)

    def test_refresh_failure_keeps_old_version(self):
        self.initial.update(build_id='c754ba10deedfed696a55010c8dd9131c508a647', version=[1, 3, 11, 0], compat_revision=0)
        launcher.write_state(self.state, self.initial)
        with patch.object(launcher.subprocess, 'run') as run, patch.object(launcher.subprocess, 'Popen') as launch:
            run.return_value.returncode = 1
            with self.assertRaisesRegex(RuntimeError, 'could not be prepared'): launcher.launch(self.config)
            launch.assert_not_called()
            self.assertEqual(json.loads(self.state.read_text()), self.initial)

    @unittest.skipIf(launcher.WINDOWS, 'Linux compatibility revision')
    def test_linux_existing_build_refreshes_once(self):
        self.initial['compat_revision'] = 1
        launcher.write_state(self.state, self.initial)
        def prepare(cmd, **kwargs):
            work = Path(cmd[cmd.index('--work') + 1])
            staged = work / 'input/exefs/subsdk9'
            staged.parent.mkdir(parents=True)
            staged.write_bytes((self.mod / 'subsdk9').read_bytes())
            (work / launcher.MODULE_LIBRARY).write_bytes(b'module')
            (work / launcher.GAME_LIBRARY).write_bytes(b'game')
            (work / 'prepared.json').write_text(json.dumps({'build_id': 'a' * 40, 'version': [1, 3, 9, 1]}))
            return type('Result', (), {'returncode': 0})()
        with patch.object(launcher.subprocess, 'run', side_effect=prepare) as run:
            launcher.launch(self.config, prepare_only=True)
            state = json.loads(self.state.read_text())
            self.assertEqual(state['compat_revision'], 2)
            self.assertTrue(state['version_dir'].endswith('-volatile2'))
            launcher.launch(self.config, prepare_only=True)
            self.assertEqual(run.call_count, 1)

    def test_older_download_is_not_activated(self):
        self.download.write_bytes(b'older download')
        def prepare(cmd, **kwargs):
            work = Path(cmd[cmd.index('--work') + 1])
            staged = work / 'input/exefs/subsdk9'
            staged.parent.mkdir(parents=True)
            staged.write_bytes(self.download.read_bytes())
            (work / 'prepared.json').write_text(json.dumps({'build_id': 'b' * 40, 'version': [1, 3, 8, 0]}))
            return type('Result', (), {'returncode': 0})()
        # 11-26 C1: a card mod that is not newer is not an error. The active mod keeps running, and only the
        # candidate's hash is recorded so the same bytes are not prepared again on every start.
        with patch.object(launcher.subprocess, 'run', side_effect=prepare), patch.object(launcher.subprocess, 'Popen') as launch:
            launcher.launch(self.config)
            launch.assert_called_once()
            after = json.loads(self.state.read_text())
            self.assertEqual(after['download_hash'], hashlib.sha256(self.download.read_bytes()).hexdigest())
            self.assertEqual({k: v for k, v in after.items() if k != 'download_hash'},
                             {k: v for k, v in self.initial.items() if k != 'download_hash'})

    @unittest.skipUnless(launcher.WINDOWS, 'Windows compatibility revision')
    def test_old_download_still_refreshes_the_windows_library_once(self):
        self.initial['compat_revision'] = 1
        launcher.write_state(self.state, self.initial)
        self.download.write_bytes(b'older download')
        active = self.mod / 'subsdk9'
        candidates = []

        def prepare(cmd, **kwargs):
            candidate = Path(cmd[cmd.index('--candidate') + 1])
            candidates.append(candidate)
            work = Path(cmd[cmd.index('--work') + 1])
            staged = work / 'input/exefs/subsdk9'
            staged.parent.mkdir(parents=True)
            staged.write_bytes(candidate.read_bytes())
            version = [1, 3, 8, 0] if candidate == self.download else self.initial['version']
            (work / 'prepared.json').write_text(json.dumps({'build_id': self.initial['build_id'], 'version': version}))
            (work / launcher.MODULE_LIBRARY).write_bytes(b'translated module')
            (work / launcher.GAME_LIBRARY).write_bytes(b'guarded game library')
            return type('Result', (), {'returncode': 0})()

        with patch.object(launcher.subprocess, 'run', side_effect=prepare):
            launcher.launch(self.config, prepare_only=True)
            updated = json.loads(self.state.read_text())
            launcher.launch(self.config, prepare_only=True)
            self.assertEqual(candidates, [self.download, active])
            self.assertEqual(updated, json.loads(self.state.read_text()))
        self.assertEqual(updated['download_hash'], launcher.digest(self.download))
        self.assertEqual(updated['compat_revision'], launcher.PREPARED_COMPAT_REVISION)
        self.assertTrue(updated['version_dir'].endswith('-win3'))
        self.assertEqual(updated['active_hashes']['subsdk9'], self.initial['active_hashes']['subsdk9'])


if __name__ == '__main__': unittest.main()

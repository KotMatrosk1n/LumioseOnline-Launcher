import importlib.util
import json
import os
import re
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('lumiose_launcher_app', Path(__file__).with_name('launcher_app.py'))
entry = importlib.util.module_from_spec(spec)
spec.loader.exec_module(entry)
from selfupdate import Result, WindowsRecompOffer  # noqa: E402


class EntryTests(unittest.TestCase):
    def test_entry_version_matches_launcher(self):
        source = (Path(__file__).resolve().parents[2] / 'runtime/ui/launcher.mm').read_text(encoding='utf-8')
        version = re.search(r'^#define LARECOMP_VERSION "([^"]+)"', source, re.M)
        self.assertIsNotNone(version)
        self.assertEqual(entry.LAUNCHER_VERSION, version.group(1))

    def test_first_setup_prepares_mod_before_launch(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(entry.selfupdate, 'run', return_value=Result()), \
             patch.object(entry.selfupdate, 'begin_start', return_value=False), patch.object(entry.selfupdate, 'mark_healthy'):
            root = Path(temp)
            (root / 'lumiose').mkdir()
            (root / 'extracted').mkdir()
            calls = []
            def run(command, **kwargs):
                calls.append(command)
                if len(calls) == 1:
                    self.assertEqual(kwargs['env']['LUMIOSE_FIRST_SETUP'], '1')
                    self.assertEqual(kwargs['env']['LARECOMP_NO_UPDATE_CHECK'], '1')
                    (root / 'extracted' / (entry.GAME_LIBRARY + '.id')).write_text('game-id')
                    Path(kwargs['env']['LUMIOSE_SETUP_DONE']).write_text('ready')
                else:
                    (root / 'lumiose/config.json').write_text(json.dumps({'server': '127.0.0.1:1'}))
                    (root / 'lumiose/update-state.json').write_text('{}')
                return type('Result', (), {'returncode': 0})()
            cwd = os.getcwd()
            try:
                with patch.object(entry, 'ROOT', root), patch.object(entry.subprocess, 'run', side_effect=run), \
                     patch.object(entry, 'desktop_notice'), patch.object(entry, 'launch') as launch:
                    entry.main()
                self.assertEqual(len(calls), 2)
                self.assertEqual(Path(calls[1][1]).name, 'setup.py')
                launch.assert_called_once()
            finally:
                os.chdir(cwd)

    def test_existing_install_rechecks_once_and_marks_success(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp); (root / 'lumiose').mkdir(); (root / 'extracted').mkdir()
            (root / 'lumiose/update-state.json').write_text('{}')
            (root / 'lumiose/config.json').write_text(json.dumps({'server': '127.0.0.1:1'}))
            (root / 'extracted' / (entry.GAME_LIBRARY + '.id')).write_text('new-game-id')
            stubs = [patch.object(entry.selfupdate, 'run', return_value=Result()), patch.object(entry.selfupdate, 'begin_start', return_value=False), patch.object(entry.selfupdate, 'mark_healthy')]
            for stub in stubs: stub.start()
            def run(command, **kwargs):
                Path(kwargs['env']['LUMIOSE_SETUP_DONE']).write_text('ready')
                return type('Result', (), {'returncode': 0})()
            cwd = os.getcwd()
            try:
                with patch.object(entry, 'ROOT', root), patch.object(entry.subprocess, 'run', side_effect=run) as preflight, \
                     patch.object(entry, 'launch') as launch:
                    entry.main(); entry.main()
                    preflight.assert_called_once(); self.assertEqual(launch.call_count, 2)
                    self.assertEqual((root / 'lumiose/launcher-code-revision.txt').read_text().strip(), entry.GAME_CODE_REVISION)
            finally:
                os.chdir(cwd)
                for stub in stubs: stub.stop()

    def test_closed_setup_does_not_accept_an_old_id(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp); (root / 'lumiose').mkdir(); (root / 'extracted').mkdir()
            (root / 'lumiose/update-state.json').write_text('{}')
            (root / 'extracted' / (entry.GAME_LIBRARY + '.id')).write_text('old-id')
            cwd = os.getcwd()
            try:
                with patch.object(entry, 'ROOT', root), patch.object(entry.subprocess, 'run') as preflight, \
                     patch.object(entry, 'launch') as launch:
                    preflight.return_value.returncode = 0
                    with self.assertRaisesRegex(RuntimeError, 'not completed'): entry.main()
                    launch.assert_not_called()
                    self.assertFalse((root / 'lumiose/launcher-code-revision.txt').exists())
            finally:
                os.chdir(cwd)

    def test_game_library_refresh_and_reuse_across_mod_versions(self):
        expected = '64323254ecdedc4d-B1F12FD919EAE86A'
        for build in (15, 16, 17):
            with self.subTest(build=build), tempfile.TemporaryDirectory() as temp, patch.dict(os.environ):
                root = Path(temp)
                mod = root / 'lumiose'
                mod.mkdir()
                game = root / 'extracted'
                (game / 'exefs').mkdir(parents=True)
                (game / 'exefs/main').touch()
                (game / entry.GAME_LIBRARY).touch()
                stamp = game / (entry.GAME_LIBRARY + '.id')
                stamp.write_text('ba766390fd58cbba-B1F12FD919EAE86A', encoding='ascii')
                config = mod / 'config.json'
                config.write_text(json.dumps({'server': '127.0.0.1:1'}), encoding='utf-8')
                state = mod / 'update-state.json'
                installed = json.dumps({'version': [1, 5, 9, build]})
                state.write_text(installed, encoding='utf-8')
                (mod / 'launcher-code-revision.txt').write_text(entry.GAME_CODE_REVISION, encoding='utf-8')
                (root / entry.EXECUTABLE).write_bytes(entry.GAME_LIBRARY_QUERY.encode('ascii') + b'\0')
                setups = []

                def run(command, **kwargs):
                    if command[1] == entry.GAME_LIBRARY_QUERY:
                        return entry.subprocess.CompletedProcess(command, 0, stdout=(expected + '\n').encode())
                    self.assertEqual(kwargs['env']['LUMIOSE_FIRST_SETUP'], '1')
                    setups.append(command)
                    stamp.write_text(expected, encoding='ascii')
                    (root / kwargs['env']['LUMIOSE_SETUP_DONE']).touch()
                    return entry.subprocess.CompletedProcess(command, 0)

                cwd = os.getcwd()
                try:
                    with patch.object(entry, 'ROOT', root), patch.object(entry, 'WINDOWS', True), \
                         patch.object(entry.selfupdate, 'run', return_value=Result()), \
                         patch.object(entry.subprocess, 'run', side_effect=run), patch.object(entry, 'launch') as launch:
                        entry.main()
                        entry.main()
                    self.assertEqual(len(setups), 1)
                    self.assertEqual(launch.call_count, 2)
                    self.assertEqual(state.read_text(encoding='utf-8'), installed)
                    self.assertIn(f'Checking active Lumiose 1.5.9 build {build}',
                                  (root / 'logs/lumiose-launch.log').read_text(encoding='utf-8'))
                finally:
                    os.chdir(cwd)

    def test_setup_detects_a_mismatched_library_after_completion(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ):
            root = Path(temp)
            mod = root / 'lumiose'
            mod.mkdir()
            game = root / 'extracted'
            (game / 'exefs').mkdir(parents=True)
            (game / 'exefs/main').touch()
            (game / entry.GAME_LIBRARY).touch()
            (game / (entry.GAME_LIBRARY + '.id')).write_text('old-id', encoding='ascii')
            (mod / 'update-state.json').write_text('{}', encoding='utf-8')
            (mod / 'launcher-code-revision.txt').write_text(entry.GAME_CODE_REVISION, encoding='utf-8')
            (root / entry.EXECUTABLE).write_bytes(entry.GAME_LIBRARY_QUERY.encode('ascii') + b'\0')

            def run(command, **kwargs):
                if command[1] == entry.GAME_LIBRARY_QUERY:
                    return entry.subprocess.CompletedProcess(command, 0, stdout=b'64323254ecdedc4d-B1F12FD919EAE86A\n')
                (root / kwargs['env']['LUMIOSE_SETUP_DONE']).touch()
                return entry.subprocess.CompletedProcess(command, 0)

            cwd = os.getcwd()
            try:
                with patch.object(entry, 'ROOT', root), patch.object(entry, 'WINDOWS', True), \
                     patch.object(entry.selfupdate, 'run', return_value=Result()), \
                     patch.object(entry.subprocess, 'run', side_effect=run), patch.object(entry, 'launch') as launch:
                    with self.assertRaisesRegex(RuntimeError, 'required game library'):
                        entry.main()
                    launch.assert_not_called()
            finally:
                os.chdir(cwd)

    def test_older_native_executable_does_not_receive_a_query(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / entry.EXECUTABLE).write_bytes(b'older Windows Launcher')
            with patch.object(entry, 'ROOT', root), patch.object(entry, 'WINDOWS', True), \
                 patch.object(entry.subprocess, 'run') as run:
                self.assertIsNone(entry.expected_game_library_id())
                run.assert_not_called()

    def test_native_updates_follow_the_release_channel(self):
        cwd = os.getcwd()
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ):
            root = Path(temp)
            mod = root / 'lumiose'
            mod.mkdir()
            config = mod / 'config.json'
            config.write_text(json.dumps({'server': '127.0.0.1:1'}), encoding='utf-8')
            (mod / 'update-state.json').write_text('{}', encoding='utf-8')
            (mod / 'launcher-code-revision.txt').write_text(entry.GAME_CODE_REVISION, encoding='utf-8')
            try:
                with patch.object(entry, 'ROOT', root), patch.object(entry, 'check_game_version'), \
                     patch.object(entry.selfupdate, 'run', return_value=Result()), patch.object(entry, 'launch') as launch:
                    for channel in ('live', 'beta', 'test', 'off'):
                        with self.subTest(channel=channel):
                            launch.reset_mock()
                            (mod / 'channel.txt').write_text(channel, encoding='utf-8')
                            entry.main()
                            launch.assert_called_once_with(config, prepare_only=False, check_updates=channel in ('live', 'beta'))
            finally:
                os.chdir(cwd)

    def test_first_setup_prepares_the_release_mod_when_online(self):
        """One compile: with the release's subsdk9 already on the card, setup gets that file, not the bundled copy."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / 'lumiose').mkdir()
            (root / 'extracted').mkdir()
            calls = []
            def run(command, **kwargs):
                calls.append(command)
                if len(calls) == 1:
                    (root / 'extracted' / (entry.GAME_LIBRARY + '.id')).write_text('game-id')
                    Path(kwargs['env']['LUMIOSE_SETUP_DONE']).write_text('ready')
                else:
                    (root / 'lumiose/config.json').write_text(json.dumps({'server': '127.0.0.1:1'}))
                    (root / 'lumiose/update-state.json').write_text('{}')
                return type('Result', (), {'returncode': 0})()
            cwd = os.getcwd()
            try:
                with patch.object(entry, 'ROOT', root), patch.object(entry.subprocess, 'run', side_effect=run),                      patch.object(entry, 'desktop_notice'), patch.object(entry, 'launch'),                      patch.object(entry.selfupdate, 'begin_start', return_value=False), patch.object(entry.selfupdate, 'mark_healthy'),                      patch.object(entry.selfupdate, 'run', return_value=Result(online=True, mod_ready=True, version='1.6.1', server='127.0.0.1:9')):
                    entry.main()
                setup_cmd = calls[1]
                self.assertIn('--candidate', setup_cmd)
                candidate = setup_cmd[setup_cmd.index('--candidate') + 1]
                self.assertTrue(candidate.endswith(os.path.join('exefs', 'subsdk9')))
                self.assertIn('save', candidate)
                self.assertEqual(setup_cmd[setup_cmd.index('--server') + 1], '127.0.0.1:9')
                self.assertEqual(json.loads((root / 'lumiose/config.json').read_text())['server'], '127.0.0.1:9')
            finally:
                os.chdir(cwd)

    def test_first_setup_prepares_recomp_or_falls_back_to_bundle(self):
        for fail in (False, True):
            with self.subTest(fail=fail), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                (root / 'lumiose').mkdir()
                offer = WindowsRecompOffer(root / 'windows-recomp.subsdk9', 0x01050911, 'b' * 64)
                release = Result(online=True, windows_recomp=offer)
                calls = []

                def run(command, **kwargs):
                    if kwargs.get('env', {}).get('LUMIOSE_FIRST_SETUP'):
                        (root / 'extracted').mkdir()
                        (root / 'extracted' / (entry.GAME_LIBRARY + '.id')).write_text('game-id')
                        Path(kwargs['env']['LUMIOSE_SETUP_DONE']).touch()
                    else:
                        calls.append(command[2:])
                        if fail and '--recomp-release' in command:
                            return entry.subprocess.CompletedProcess(command, 1)
                        (root / 'lumiose/config.json').write_text('{}')
                        (root / 'lumiose/update-state.json').write_text('{}')
                    return entry.subprocess.CompletedProcess(command, 0)

                cwd = os.getcwd()
                try:
                    with (
                        patch.object(entry, 'ROOT', root),
                        patch.object(entry.selfupdate, 'run', return_value=release),
                        patch.object(entry.subprocess, 'run', side_effect=run),
                        patch.object(entry, 'launch') as launch,
                    ):
                        entry.main()
                    expected = ['--candidate', str(offer.path), '--recomp-release', str(offer.version_code), offer.sha256]
                    self.assertEqual(calls[0][-len(expected):], expected)
                    self.assertEqual(len(calls), 2 if fail else 1)
                    if fail:
                        self.assertNotIn('--candidate', calls[1])
                    launch.assert_called_once()
                    self.assertNotIn('windows_recomp', launch.call_args.kwargs)
                finally:
                    os.chdir(cwd)

if __name__ == '__main__':
    unittest.main()

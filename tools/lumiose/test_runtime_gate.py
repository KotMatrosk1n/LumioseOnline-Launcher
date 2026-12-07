"""Runtime gate (H2, N2): an upgrade zip copied over a pre-v0.1.38 install must start nothing and say why.

The signal is the version string the runtime embeds in lasrecomp.exe (LASRecomp/vX.Y.Z). runtime_status returns (refuse,
warning). The upgrade message is shown only for positive proof of an older runtime (a string below 0.1.38) or a missing exe.
An unreadable exe (a sharing lock) is retried, then started with a warning. An exe with no version string is started with a
warning. Never a guess.
"""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import boot

HERE = Path(__file__).resolve().parent
OLD_EXE = b'MZ...padding...LASRecomp/v0.1.35\x00more'
V0138_EXE = b'MZ...padding...LASRecomp/v0.1.38\x00more'
V0139_EXE = b'MZ...LASRecomp/v0.1.39\x00'
V0137_EXE = b'MZ...LASRecomp/v0.1.37\x00'
TWO_PART_NEW = b'MZ...LASRecomp/v0.2\x00'      # two-part versions count as (0, 2, 0): newer than 0.1.38
TWO_PART_OLD = b'MZ...LASRecomp/v0.1\x00'       # (0, 1, 0): older
NO_STRING_EXE = b'MZ...no version here'
TWO_STRINGS_EXE = b'LASRecomp/v0.1.38 ... LASRecomp/v0.1.35'   # one of them is positive proof of an older runtime


def status(exe_bytes):
    with tempfile.TemporaryDirectory() as temp:
        (Path(temp) / boot.RUNTIME_EXE).write_bytes(exe_bytes)
        return boot.runtime_status(temp, pause=lambda seconds: None)


class RuntimeStatus(unittest.TestCase):
    def test_v0138_and_newer_start_silently(self):
        for exe in (V0138_EXE, V0139_EXE, TWO_PART_NEW):
            with self.subTest(exe=exe[-16:]):
                self.assertEqual(status(exe), (None, None))

    def test_positive_proof_of_an_older_runtime_is_refused(self):
        for exe in (OLD_EXE, V0137_EXE, TWO_PART_OLD, TWO_STRINGS_EXE):
            with self.subTest(exe=exe[-16:]):
                refuse, _ = status(exe)
                self.assertEqual(refuse, boot.UPGRADE_MESSAGE)

    def test_no_version_string_starts_with_a_warning(self):
        refuse, warning = status(NO_STRING_EXE)
        self.assertIsNone(refuse)
        self.assertIn('no version string', warning)

    def test_a_missing_exe_is_refused(self):
        with tempfile.TemporaryDirectory() as temp:
            self.assertEqual(boot.runtime_status(temp)[0], boot.UPGRADE_MESSAGE)

    def test_an_unreadable_exe_is_retried_then_started_with_a_warning(self):
        calls, pauses = [], []

        def locked(self, *a, **k):
            calls.append(1)
            raise PermissionError(32, 'The process cannot access the file because it is being used by another process')
        with tempfile.TemporaryDirectory() as temp:
            (Path(temp) / boot.RUNTIME_EXE).write_bytes(V0138_EXE)
            with patch.object(Path, 'read_bytes', locked):
                refuse, warning = boot.runtime_status(temp, pause=pauses.append)
        self.assertIsNone(refuse)
        self.assertIn('could not be read', warning)
        self.assertEqual(len(calls), boot.RUNTIME_READ_TRIES)
        self.assertEqual(len(pauses), boot.RUNTIME_READ_TRIES - 1)

    def test_a_lock_that_clears_on_retry_is_read_normally(self):
        state = {'n': 0}
        real = Path.read_bytes

        def flaky(self, *a, **k):
            state['n'] += 1
            if state['n'] == 1:
                raise PermissionError(32, 'locked')
            return real(self)
        with tempfile.TemporaryDirectory() as temp:
            (Path(temp) / boot.RUNTIME_EXE).write_bytes(OLD_EXE)
            with patch.object(Path, 'read_bytes', flaky):
                refuse, warning = boot.runtime_status(temp, pause=lambda s: None)
        self.assertEqual(refuse, boot.UPGRADE_MESSAGE)  # read on the retry, and it is the old runtime
        self.assertIsNone(warning)

    def test_the_messages_name_the_version_and_the_download_page(self):
        self.assertIn('v0.1.38 or newer', boot.UPGRADE_MESSAGE)
        self.assertIn('lumioseonline.site/get/launcher', boot.UPGRADE_MESSAGE)

    def test_only_windows_is_checked(self):
        with patch.object(boot.os, 'name', 'posix'):
            self.assertEqual(boot.runtime_status(tempfile.gettempdir()), (None, None))


class ShimRefusesOldRuntime(unittest.TestCase):
    """The real entry.py and boot.py run as a process. A refused start runs no launcher code and writes nothing."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / 'install'
        (self.root / 'tools' / 'lumiose').mkdir(parents=True)
        (self.root / 'lumiose').mkdir()
        for name in ('entry.py', 'boot.py'):
            (self.root / 'tools' / 'lumiose' / name).write_bytes((HERE / name).read_bytes())
        self.mark = self.root / 'launcher-ran.txt'
        (self.root / 'tools' / 'lumiose' / 'launcher_app.py').write_text(
            'from pathlib import Path\n'
            'def main():\n'
            '    Path(__file__).resolve().parents[2].joinpath("launcher-ran.txt").write_text("ran")\n'
            '    return None\n', encoding='utf-8')

    def tearDown(self):
        self.temp.cleanup()

    def start(self):
        return subprocess.run([sys.executable, str(self.root / 'tools' / 'lumiose' / 'entry.py')], cwd=str(self.root),
                              capture_output=True, timeout=120)

    def test_old_runtime_is_refused_and_nothing_runs(self):
        (self.root / boot.RUNTIME_EXE).write_bytes(OLD_EXE)
        proc = self.start()
        self.assertEqual(proc.returncode, 1)
        self.assertIn(b'v0.1.38 or newer', proc.stderr)
        self.assertFalse(self.mark.exists())                          # the launcher code never ran
        self.assertFalse((self.root / 'lumiose/launcher-update').exists())  # no update record was written
        self.assertFalse((self.root / 'lumiose/launcher-state.json').exists())

    def test_v0138_starts_the_launcher(self):
        (self.root / boot.RUNTIME_EXE).write_bytes(V0138_EXE)
        proc = self.start()
        self.assertEqual(proc.returncode, 0, proc.stderr.decode('utf-8', 'replace'))
        self.assertTrue(self.mark.exists())

    def test_a_version_free_exe_starts_and_logs_the_warning(self):
        (self.root / boot.RUNTIME_EXE).write_bytes(NO_STRING_EXE)
        proc = self.start()
        self.assertEqual(proc.returncode, 0, proc.stderr.decode('utf-8', 'replace'))
        self.assertTrue(self.mark.exists())
        self.assertIn('no version string', (self.root / 'logs/lumiose-launch.log').read_text(encoding='utf-8'))


if __name__ == '__main__':
    unittest.main()

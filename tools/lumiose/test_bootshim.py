"""Boot shim tests: the real entry.py and boot.py run as separate processes, the updatable launcher is a stub.

A bad launcher update must roll back cleanly: a syntax error, an import error, a crash at startup, and two hard crashes
(the process dies before the game starts). The shim file itself is never accepted from a manifest. An interrupted apply is
undone before anything else runs.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import boot
import selfupdate as su
import test_selfupdate as ts  # Site, release(), TEST_N_HEX

HERE = Path(__file__).resolve().parent
MARK_ENV = 'SHIM_TEST_MARK'


def stub(body: str) -> bytes:
    """A launcher_app.py stand-in: when started it writes its name to the mark file, then runs `body` in main()."""
    return (
        'import os\n'
        'import boot\n'
        'from pathlib import Path\n'
        'def main():\n'
        '    Path(os.environ["%s"]).write_text("%%s", encoding="utf-8")\n' % MARK_ENV
    ).encode('utf-8') + body.encode('utf-8')


GOOD = stub('    return boot.HEALTHY\n').replace(b'%s', b'good')
GOOD2 = stub('    return boot.HEALTHY\n').replace(b'%s', b'good2')
BAD_IMPORT = stub('    return boot.HEALTHY\n').replace(b'import os\n', b'import os\nimport no_such_module_for_this_test\n')
BAD_CRASH = stub('    raise RuntimeError("crash at startup")\n')
HARD_CRASH = stub('    os._exit(3)\n')
BAD_SYNTAX = b'def main(:\n    return None\n'


class ShimTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / 'install'
        (self.root / 'tools' / 'lumiose').mkdir(parents=True)
        (self.root / 'lumiose').mkdir()
        for name in ('entry.py', 'boot.py'):
            (self.root / 'tools' / 'lumiose' / name).write_bytes((HERE / name).read_bytes())
        (self.root / 'lasrecomp.exe').write_bytes(b'MZ.. LASRecomp/v0.1.38 ..')  # the runtime gate: a v0.1.38 install
        self.set_launcher(GOOD)
        self.mark = Path(self.temp.name) / 'mark.txt'
        self.site = ts.Site(Path(self.temp.name) / 'site')
        self.logs = []

    def tearDown(self):
        self.site.close()
        self.temp.cleanup()

    def set_launcher(self, content):
        (self.root / 'tools' / 'lumiose' / 'launcher_app.py').write_bytes(content)

    def launcher(self):
        return (self.root / 'tools' / 'lumiose' / 'launcher_app.py').read_bytes()

    def shim(self, *, restarted=False):
        env = {k: v for k, v in os.environ.items() if k != 'LUMIOSE_LAUNCHER_RESTARTED'}
        env[MARK_ENV] = str(self.mark)
        if restarted:
            env['LUMIOSE_LAUNCHER_RESTARTED'] = '1'
        return subprocess.run([sys.executable, str(self.root / 'tools' / 'lumiose' / 'entry.py')], cwd=str(self.root),
                              env=env, capture_output=True, timeout=120)

    def log_text(self):
        path = self.root / 'logs' / 'lumiose-launch.log'
        return path.read_text(encoding='utf-8') if path.is_file() else ''

    def state(self):
        return json.loads((self.root / 'lumiose' / 'launcher-state.json').read_text(encoding='utf-8'))

    def update(self, seq, content):
        """Install `content` as the launcher through the real update path (signed release, staged, applied, pending)."""
        ts.release(self.site, seq=seq, launcher_files={'tools/lumiose/launcher_app.py': content})
        res = su.run(self.root, base=self.site.base, n=ts.TEST_N_HEX, e=65537, log=self.logs.append, timeout=5)
        self.assertTrue(res.restart, self.logs)
        self.assertTrue((self.root / 'lumiose/launcher-update/pending.json').is_file())

    def assert_rolled_back_and_good(self, proc, bad_seq):
        self.assertEqual(proc.returncode, 0, proc.stderr.decode('utf-8', 'replace'))
        self.assertEqual(self.mark.read_text(encoding='utf-8'), 'good')
        self.assertEqual(self.launcher(), GOOD)
        self.assertEqual([b['seq'] for b in self.state()['bad_seqs']], [bad_seq])
        self.assertFalse((self.root / 'lumiose/launcher-update/pending.json').exists())
        self.assertIn('rolled back', self.log_text())

    # ----- the failure cases: each one must roll back cleanly and start the previous launcher -----

    def test_import_error_rolls_back(self):
        self.update(1, BAD_IMPORT)
        self.assert_rolled_back_and_good(self.shim(), 1)

    def test_crash_at_startup_rolls_back(self):
        self.update(1, BAD_CRASH)
        self.assert_rolled_back_and_good(self.shim(), 1)

    def test_syntax_error_rolls_back(self):
        # run() refuses a release that does not compile, so this installs the file the way a broken apply would.
        work = self.root / 'lumiose/launcher-update'
        (work / 'stage/tools/lumiose').mkdir(parents=True)
        (work / 'stage/tools/lumiose/launcher_app.py').write_bytes(BAD_SYNTAX)
        entries = su._apply_launcher(self.root, 1, {'tools/lumiose/launcher_app.py': work / 'stage/tools/lumiose/launcher_app.py'}, [])
        (work / 'pending.json').write_text(json.dumps({'seq': 1, 'attempts': 0, 'entries': entries, 'previous_seq': 0,
                                                      'previous_state': {}}), encoding='utf-8')
        self.assertEqual(self.launcher(), BAD_SYNTAX)
        self.assert_rolled_back_and_good(self.shim(), 1)

    def test_two_hard_crashes_then_rollback_on_the_third_start(self):
        self.update(1, HARD_CRASH)
        first = self.shim()
        second = self.shim()
        self.assertEqual((first.returncode, second.returncode), (3, 3))  # died before the game, no exception to catch
        self.assertNotEqual(self.mark.read_text(encoding='utf-8') if self.mark.exists() else '', 'good')  # started, not healthy
        self.assertEqual(self.launcher(), HARD_CRASH)  # not yet rolled back
        self.assert_rolled_back_and_good(self.shim(), 1)

    def test_a_crash_without_an_update_is_not_rolled_back(self):
        self.set_launcher(BAD_CRASH)  # nothing is waiting for a start: no rollback point exists
        proc = self.shim()
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(self.launcher(), BAD_CRASH)
        self.assertFalse((self.root / 'lumiose/launcher-state.json').exists())

    def test_a_preparation_failure_rolls_back_after_one_retry(self):
        broken = stub('    boot.set_phase(Path(__file__).resolve().parents[2], "prepare")\n'
                      '    raise boot.PreparationError("could not prepare")\n')
        self.update(1, broken)
        result = self.shim()
        self.assertEqual(result.returncode, 1)
        self.assertIn(b'could not prepare', result.stderr)
        self.assertEqual(self.launcher(), broken)
        self.assert_rolled_back_and_good(self.shim(), 1)

    def test_cancelling_setup_repeatedly_keeps_the_update(self):
        cancelled = stub('    raise boot.PlayerError("setup cancelled")\n')
        self.update(1, cancelled)
        for _ in range(boot.HEALTHY_STARTS_FAILED + 1):
            result = self.shim()
            self.assertEqual(result.returncode, 1)
            self.assertIn(b'setup cancelled', result.stderr)
        self.assertEqual(self.launcher(), cancelled)
        self.assertNotIn('preparation_failures', boot.pending(self.root))

    # ----- the good cases and the stable rules -----

    def test_a_good_update_is_kept_and_its_record_cleared(self):
        self.update(1, GOOD2)
        proc = self.shim()
        self.assertEqual(proc.returncode, 0, proc.stderr.decode('utf-8', 'replace'))
        self.assertEqual(self.mark.read_text(encoding='utf-8'), 'good2')
        self.assertEqual(self.launcher(), GOOD2)
        self.assertFalse((self.root / 'lumiose/launcher-update').exists())

    def test_an_interrupted_apply_is_undone_before_the_launcher_starts(self):
        work = self.root / 'lumiose/launcher-update'
        (work / 'stage/tools/lumiose').mkdir(parents=True)
        (work / 'stage/tools/lumiose/launcher_app.py').write_bytes(GOOD2)
        with self.assertRaisesRegex(su.UpdateError, 'simulated'):
            su._apply_launcher(self.root, 1, {'tools/lumiose/launcher_app.py': work / 'stage/tools/lumiose/launcher_app.py'}, [],
                               fail_after=1)
        self.assertEqual(self.launcher(), GOOD2)  # the power cut left the new file in place
        proc = self.shim()
        self.assertEqual(proc.returncode, 0, proc.stderr.decode('utf-8', 'replace'))
        self.assertEqual(self.mark.read_text(encoding='utf-8'), 'good')
        self.assertEqual(self.launcher(), GOOD)
        self.assertFalse((work / 'journal.json').exists())

    def test_a_manifest_cannot_replace_the_shim_or_the_boot_core(self):
        for name in ('entry.py', 'boot.py'):
            with self.subTest(name=name):
                ts.release(self.site, seq=1, launcher_files={'tools/lumiose/' + name: b'# replaced\n'})
                res = su.run(self.root, base=self.site.base, n=ts.TEST_N_HEX, e=65537, log=self.logs.append, timeout=5)
                self.assertIn('not allowed', res.fault)
                self.assertFalse(res.restart)
                self.assertEqual((self.root / 'tools/lumiose' / name).read_bytes(), (HERE / name).read_bytes())
        self.assertFalse((self.root / 'lumiose/launcher-update').exists())


if __name__ == '__main__':
    unittest.main()

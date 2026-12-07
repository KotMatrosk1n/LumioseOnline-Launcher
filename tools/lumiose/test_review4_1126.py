"""Tests for the fourth review: R10 (a rollback that fails for a passing reason) and the journal/record repair cycle.

R10 uses a real lock: on Windows an open handle without sharing keeps one old/ file unreadable for exactly the starts the test
chooses. The shim runs as a process; the launcher is a stub that faults until the rollback restores the previous one.
"""
import ctypes
import json
import os
from pathlib import Path
import tempfile
import unittest

import boot
import test_review2_1126 as r2

GOOD = r2.stub('    return boot.HEALTHY\n')
FAULTING = r2.stub('    raise RuntimeError("new launcher fault")\n')


class Lock:
    """Holds a file open without sharing, so reading it fails with a sharing violation until release()."""

    def __init__(self, path):
        self.kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        self.kernel.CreateFileW.restype = ctypes.c_void_p
        self.kernel.CreateFileW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
                                            ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p]
        self.handle = self.kernel.CreateFileW(str(path), 0x80000000, 0, None, 3, 0x80, None)
        if self.handle in (None, ctypes.c_void_p(-1).value):
            raise OSError('could not lock %s' % path)

    def release(self):
        if self.handle:
            self.kernel.CloseHandle(ctypes.c_void_p(self.handle))
            self.handle = None


@unittest.skipUnless(os.name == 'nt', 'a locked file needs Windows sharing rules')
class R10FailedRollbackIsRetried(r2.ShimHarness):
    def setUp(self):
        super().setUp()
        self.launcher(FAULTING)
        work = self.root / 'lumiose/launcher-update'
        (work / 'old/tools/lumiose').mkdir(parents=True, exist_ok=True)
        entries = []
        for name in ('launcher_app.py', 'helper_a.py', 'helper_b.py'):
            (work / 'old/tools/lumiose' / name).write_bytes(GOOD if name == 'launcher_app.py' else b'# old\n')
            (self.root / 'tools/lumiose' / name).write_bytes(FAULTING if name == 'launcher_app.py' else b'# new\n')
            entries.append({'path': 'tools/lumiose/' + name, 'existed': True})
        self.write_pending(seq=9, entries=entries)
        self.work = work

    def lock_old_launcher(self):
        return Lock(self.work / 'old/tools/lumiose/launcher_app.py')

    def test_a_locked_old_file_keeps_the_record_and_the_next_start_completes_the_rollback(self):
        lock = self.lock_old_launcher()          # reading the old launcher fails for this start
        try:
            first = self.shim()
        finally:
            lock.release()
        self.assertEqual(first.returncode, 1)                       # the real fault, not a silent success
        self.assertTrue(self.pending_path().is_file())               # the record is kept ...
        self.assertEqual(boot.pending(self.root)['rollback_failures'], 1)
        self.assertEqual((self.root / 'tools/lumiose/launcher_app.py').read_bytes(), FAULTING)  # mixed set, as in the report
        second = self.shim()                                        # ... and the next start finishes the rollback
        self.assertEqual(second.returncode, 0, second.stderr.decode('utf-8', 'replace'))
        self.assertFalse(self.pending_path().exists())
        self.assertEqual((self.root / 'tools/lumiose/launcher_app.py').read_bytes(), GOOD)
        self.assertEqual((self.root / 'tools/lumiose/helper_a.py').read_bytes(), b'# old\n')
        self.assertEqual((self.root / 'tools/lumiose/helper_b.py').read_bytes(), b'# old\n')
        self.assertEqual(self.mark.read_text(encoding='utf-8'), 'good')

    def test_three_failed_rollbacks_drop_the_record_and_blacklist_the_seq(self):
        lock = self.lock_old_launcher()
        try:
            codes = [self.shim().returncode for _ in range(3)]
        finally:
            lock.release()
        self.assertEqual(codes, [1, 1, 1])
        self.assertFalse(self.pending_path().exists())              # after the 3rd failure the record is abandoned
        state = __import__('json').loads((self.root / 'lumiose/launcher-state.json').read_text(encoding='utf-8'))
        self.assertEqual([b['seq'] for b in state['bad_seqs']], [9])
        self.assertIn('rollback failed 3 times', self.log_text())


class RepairCycleEnds(r2.ShimHarness):
    """A damaged journal AND a damaged pending record used to call each other until the recursion limit (661 log lines)."""

    def test_both_damaged_ends_at_once_and_clears_both(self):
        work = self.root / 'lumiose/launcher-update'
        work.mkdir(parents=True, exist_ok=True)
        (work / 'journal.json').write_text('{bad journal', encoding='utf-8')
        (work / 'pending.json').write_text('{bad pending', encoding='utf-8')
        self.assertIsNone(boot.pending(self.root))                   # returns, no RecursionError
        self.assertFalse((work / 'journal.json').exists())
        self.assertFalse((work / 'pending.json').exists())
        self.assertTrue((self.root / 'lumiose/journal-damaged.json').is_file())
        lines = self.log_text().count('\n')
        self.assertLess(lines, 10, self.log_text())                  # a handful of lines, not hundreds

    def test_both_damaged_does_not_stop_the_launcher(self):
        self.launcher(GOOD)
        work = self.root / 'lumiose/launcher-update'
        work.mkdir(parents=True, exist_ok=True)
        (work / 'journal.json').write_text('{bad journal', encoding='utf-8')
        (work / 'pending.json').write_text('{bad pending', encoding='utf-8')
        proc = self.shim()
        self.assertEqual(proc.returncode, 0, proc.stderr.decode('utf-8', 'replace'))
        self.assertTrue(self.mark.exists())
        self.assertLess(self.log_text().count('\n'), 20)


if __name__ == '__main__':
    unittest.main()

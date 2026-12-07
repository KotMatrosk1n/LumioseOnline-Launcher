"""Boot shim: the file the exe starts. STABLE: no update replaces it (see boot.py). Keep it small.

It checks the runtime, undoes an interrupted launcher update, counts starts that die before the game is prepared, imports the
launcher (launcher_app.py, which updates itself), and rolls back only for a launcher fault. Standard library only.
"""
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE))
import boot  # noqa: E402  (stable core; standard library only)


def _record(action, *args):
    """Run a record step; a failure is logged and never changes the outcome of a start the game already began (R2)."""
    try:
        return action(*args)
    except Exception as exc:
        boot.log_event(ROOT, 'launcher record step failed (%s): %s' % (getattr(action, '__name__', 'step'), exc))
        return None


def start():
    """Returns boot.RESTART when the process must start again. Raises boot.PlayerError for a player-side problem."""
    refuse, warning = boot.runtime_status(ROOT)
    if warning:
        boot.log_event(ROOT, warning)
        print(warning, flush=True)
    if refuse:
        boot.log_event(ROOT, 'Not started: ' + refuse)
        raise boot.PlayerError(refuse)
    _record(boot.finish_journal, ROOT)
    if _record(boot.count_start, ROOT):
        return boot.RESTART  # two starts died before the game was prepared: the previous launcher is back
    try:
        import launcher_app  # the updatable launcher; a syntax or import error lands in the handler below
        result = launcher_app.main()
    except boot.PlayerError:
        _record(boot.set_phase, ROOT, 'player')
        raise
    except Exception as exc:
        boot.log_event(ROOT, 'Launcher could not prepare or start: %s: %s' % (type(exc).__name__, exc))
        if isinstance(exc, boot.PreparationError) and not _record(boot.note_preparation_failure, ROOT):
            raise
        try:
            if boot.rollback(ROOT, 'launcher fault: %s' % type(exc).__name__):
                return boot.RESTART
        except boot.BootError as undo:
            # R4: the old set is really gone. Nothing can be rolled back: drop the record, report the fault.
            boot.log_event(ROOT, 'rollback failed (%s); the waiting update is dropped.' % undo)
            _record(boot.abandon, ROOT, 'rollback failed: %s' % undo)
        except Exception as undo:
            # R10: a lock or a full disk. The record stays, so the next start finishes the rollback; after 3 failures it is dropped.
            boot.log_event(ROOT, 'rollback not finished (%s); it is tried again at the next start.' % undo)
            if _record(boot.note_failed_rollback, ROOT):
                _record(boot.abandon, ROOT, 'rollback failed 3 times: %s' % undo)
        raise
    if result == boot.HEALTHY:
        _record(boot.mark_healthy, ROOT)
    elif result == boot.NEUTRAL:
        # R1: the game was started by this process. A rollback here only restores the files: the restored launcher
        # runs at the next start, and this process does not start the game a second time.
        _record(boot.note_neutral, ROOT)
    return result


def restart_depth() -> int:
    try:
        return int(os.environ.get('LUMIOSE_RESTART_DEPTH', '0') or 0)
    except ValueError:
        return boot.MAX_RESTART_DEPTH


if __name__ == '__main__':
    if os.name != 'nt' and not sys.stderr.isatty():
        log_dir = ROOT / 'logs'
        log_dir.mkdir(parents=True, exist_ok=True)
        log = (log_dir / 'lumiose-launch.log').open('a', encoding='utf-8', buffering=1)
        sys.stdout = sys.stderr = log
    code = 0
    try:
        with boot.UpdateLock(ROOT / 'lumiose' / 'update.lock'):
            result = start()
        if result == boot.RESTART:
            # The lock is released. The start runs once more in a child: the updated or restored launcher.
            depth = restart_depth()
            if depth >= boot.MAX_RESTART_DEPTH:
                raise RuntimeError('the launcher restarted itself too often; start Lumiose Online again')
            boot.log_event(ROOT, 'Starting the launcher again (restart %d).' % (depth + 1))
            env = dict(os.environ, LUMIOSE_LAUNCHER_RESTARTED='1', LUMIOSE_RESTART_DEPTH=str(depth + 1))
            code = subprocess.call([sys.executable, str(Path(__file__).resolve())], cwd=str(ROOT), env=env)
    except Exception as e:
        boot.log_event(ROOT, 'Launcher could not start: ' + str(e))
        print('\nLumiose could not start:', e, file=sys.stderr, flush=True)
        try:
            if sys.stdin is not None and sys.stdin.isatty():
                input('Press Enter to close this window. ')
        except Exception:  # no console (EOF, a closed stdin): exit cleanly, the message is printed above
            pass
        code = 1
    sys.exit(code)

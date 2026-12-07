"""Boot core for the launcher. STABLE: never replaced by an update, so it must stay right.

entry.py (the file the exe starts) imports this module. Neither file is on the update whitelist: selfupdate.launcher_path_ok
refuses STABLE_FILES, and the publisher must refuse them too. Standard library only; keep it small.

Update record, all in lumiose/launcher-update/:
  journal.json  present while a launcher apply is in progress; finish_journal() undoes it after a crash
  old/          the previous launcher files (the `.old` set), kept until the update is HEALTHY
  pending.json  the update that is not yet proven: seq, start attempts, phase ('prepare' once the game is being prepared),
                neutral starts and when the first one happened, and the full previous state

Rules:
  - Only launcher faults roll back: an exception that is not PlayerError, raised before the game is prepared.
  - PlayerError (game files, a closed window, a prepare error) never rolls back and never blacklists a seq.
  - Two starts that die before the game is being prepared roll back on the third. Deaths during preparation are not counted.
  - HEALTHY clears the record. NEUTRAL keeps it, but NEUTRAL_LIMIT starts over NEUTRAL_SECONDS roll it back.
  - A damaged pending.json is logged, repaired (removed; a journal is undone first) and treated as no update.
  - runtime_status refuses only on positive proof of an older runtime (or a missing exe).
"""
import json
import os
import re
import shutil
import time
from datetime import datetime
from pathlib import Path

WORK_REL = 'lumiose/launcher-update'
STATE_REL = 'lumiose/launcher-state.json'
LOG_REL = 'logs/lumiose-launch.log'
STABLE_FILES = ('tools/lumiose/entry.py', 'tools/lumiose/boot.py')   # never replaced by an update
HEALTHY_STARTS_FAILED = 2          # consecutive early exits or reported preparation failures before rollback
BAD_SEQ_RETRY_SECONDS = 24 * 3600  # a blacklisted launcher seq is tried again after a day
NEUTRAL_LIMIT = 8                  # NEUTRAL starts ...
NEUTRAL_SECONDS = 3 * 24 * 3600    # ... over this long, with no HEALTHY start, roll the update back
MAX_RESTART_DEPTH = 3              # the shim restarts itself at most this often in one start

RESTART = 'restart'   # start again (the launcher was updated, or rolled back to the old set)
HEALTHY = 'healthy'   # the update path verified and the game was started: the update is kept
NEUTRAL = 'neutral'   # the game was started, but the update was not verified (site down, a download errored)

RUNTIME_EXE = 'lasrecomp.exe'
MIN_RUNTIME = (0, 1, 38)  # the Python layer needs the v0.1.38 runtime; the exe embeds its version string
RUNTIME_VERSION = re.compile(rb'LASRecomp/v([0-9]{1,3})\.([0-9]{1,3})(?:\.([0-9]{1,3}))?')
UPGRADE_MESSAGE = ('This upgrade needs launcher v0.1.38 or newer: download the full launcher from '
                   'lumioseonline.site/get/launcher. Your saves are not changed.')
RUNTIME_READ_TRIES = 3
RUNTIME_READ_PAUSE = 0.5


class PlayerError(RuntimeError):
    """Setup needs user input or the player cancelled. Never a rollback."""


class LauncherFault(RuntimeError):
    """The new launcher could not verify its own update path before the game started. Rolls back."""


class PreparationError(RuntimeError):
    """Preparation or process startup failed. Roll back a waiting update after repeated failures."""


class BootError(RuntimeError):
    pass


def log_event(root, message):
    try:
        path = Path(root) / LOG_REL
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open('a', encoding='utf-8') as f:
            f.write(f'{datetime.now().isoformat(timespec="seconds")} {message}\n')
    except OSError:
        pass  # diagnostics must not stop the launcher


def _work(root) -> Path:
    return Path(root) / WORK_REL


def _read(path, default=None):
    """The JSON in path, or default when the file is missing. Raises ValueError/OSError for a damaged file."""
    try:
        return json.loads(Path(path).read_text(encoding='utf-8'))
    except FileNotFoundError:
        return default


def _write(path, obj) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.tmp')
    with tmp.open('w', encoding='utf-8') as f:
        json.dump(obj, f, indent=1, sort_keys=True)
        f.write('\n')
        f.flush()
        os.fsync(f.fileno())
    _replace(tmp, path)


def _replace(src, dest) -> None:
    try:
        os.replace(src, dest)
    except PermissionError:  # Windows: in use, so rename it aside; the new copy takes its name
        old = Path(dest).with_name(Path(dest).name + '.old')
        old.unlink(missing_ok=True)
        os.replace(dest, old)
        os.replace(src, dest)


def _state(root) -> dict:
    try:
        data = _read(Path(root) / STATE_REL, {})
    except (ValueError, OSError):
        return {}
    return data if isinstance(data, dict) else {}


def _safe_rel(rel) -> str:
    if (not isinstance(rel, str) or not rel or not rel.isascii() or len(rel) > 200 or '\\' in rel
            or rel.startswith('/') or ':' in rel or any(p in ('', '.', '..') for p in rel.split('/'))):
        raise BootError('an update record names an unsafe path')
    return rel


def _restore(root, entries, old) -> None:
    """Put back every entry: files that existed come from the old set, files that did not exist are removed."""
    for entry in reversed(entries):
        rel = _safe_rel(entry['path'])
        dest = Path(root) / rel
        if entry.get('existed'):
            src = old / rel
            if not src.is_file():
                raise BootError('the old launcher files are missing ' + rel)
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_name(dest.name + '.restore')
            shutil.copy2(src, tmp)
            _replace(tmp, dest)
        elif dest.exists():
            dest.unlink()


def _damaged(root, why) -> None:
    """pending.json cannot be used. A journal still on disk is undone first (it holds the entries). Then the record goes."""
    log_event(root, 'pending.json %s: treated as no waiting launcher update; the record is removed.' % why)
    try:
        finish_journal(root)
    except Exception as exc:
        log_event(root, 'could not undo the unfinished launcher update: %s' % exc)
    try:
        (_work(root) / 'pending.json').unlink(missing_ok=True)
    except OSError:
        pass


def _read_pending(root):
    """The record when it is valid, else None. Reads only: no repair and no logging, so the repair path can call it."""
    try:
        data = _read(_work(root) / 'pending.json')
    except (ValueError, OSError):
        return None
    if isinstance(data, dict) and isinstance(data.get('seq'), int) and isinstance(data.get('entries'), list):
        return data
    return None


def pending(root):
    """The waiting update's record, or None. A damaged record is repaired (see _damaged), never raised."""
    path = _work(root) / 'pending.json'
    try:
        data = _read(path)
    except (ValueError, OSError) as exc:
        _damaged(root, 'could not be read (%s)' % exc)
        return None
    if data is None:
        return None
    if not isinstance(data, dict) or not isinstance(data.get('seq'), int) or not isinstance(data.get('entries'), list):
        _damaged(root, 'has an unexpected shape')
        return None
    return data


def has_pending(root) -> bool:
    return pending(root) is not None


def finish_journal(root) -> bool:
    """An apply did not complete (the journal is still there): put the previous files back and forget the update.

    apply writes the pending record after the files are replaced and removes the journal last, so a journal means the update
    is not complete. A journal that cannot be read (R3): its intent is recovered from pending.json when that is valid (it
    holds every entry); otherwise the journal is quarantined, logged, and the files are left as they are."""
    work = _work(root)
    journal = work / 'journal.json'
    if not journal.is_file():
        return False
    try:
        data = _read(journal)
        valid = isinstance(data, dict) and data.get('version') == 1 and isinstance(data.get('entries'), list)
    except (ValueError, OSError):
        valid = False
    if not valid:
        record = _read_pending(root)
        if record is not None:
            _restore(root, record['entries'], work / 'old')
            (work / 'pending.json').unlink(missing_ok=True)
            journal.unlink(missing_ok=True)
            log_event(root, 'launcher-update journal was damaged; its entries were taken from pending.json and restored.')
            return True
        try:
            journal.replace(Path(root) / 'lumiose' / 'journal-damaged.json')  # outside the update folder: kept for diagnosis
        except OSError:
            pass
        log_event(root, 'launcher-update journal was damaged and no pending record exists; it was set aside. '
                        'The launcher files were not changed by this step.')
        return False
    _restore(root, data['entries'], work / 'old')
    (work / 'pending.json').unlink(missing_ok=True)
    journal.unlink()
    shutil.rmtree(work / 'stage', ignore_errors=True)
    log_event(root, 'A launcher update did not finish. The previous launcher files were put back; nothing was activated.')
    return True


NO_FAILED_ROLLBACK_LIMIT = 3   # R10: a rollback that fails for a passing reason is retried at the next start, this many times


def note_failed_rollback(root) -> bool:
    """Count a rollback that failed for a passing reason (a locked file, a full disk). True on the last allowed try."""
    try:
        record = pending(root)
        if record is None:
            return False
        failures = record.get('rollback_failures', 0) + 1
        record['rollback_failures'] = failures
        _write(_work(root) / 'pending.json', record)
        return failures >= NO_FAILED_ROLLBACK_LIMIT
    except OSError as exc:
        log_event(root, 'failed rollback not counted (%s)' % exc)
        return False


def rollback(root, reason: str) -> bool:
    """Restore the old set, put back the state from before the update, and blacklist the seq. False: no update waiting."""
    record = pending(root)
    if record is None:
        return False
    _restore(root, record['entries'], _work(root) / 'old')
    current = _state(root)
    previous = record.get('previous_state')
    state = dict(previous) if isinstance(previous, dict) else {}
    old_bad = current.get('bad_seqs')
    bad = [b for b in old_bad if isinstance(b, dict)] if isinstance(old_bad, list) else []
    bad.append({'seq': record['seq'], 'time': int(time.time()), 'channel': record.get('channel', 'live')})
    state['bad_seqs'] = bad
    _write(Path(root) / STATE_REL, state)
    (_work(root) / 'pending.json').unlink(missing_ok=True)
    shutil.rmtree(_work(root), ignore_errors=True)
    log_event(root, 'Launcher update %s rolled back (%s); the previous launcher was restored.' % (record['seq'], reason))
    return True


def count_start(root) -> bool:
    """Count early exits separately from cancellations and interrupted preparations."""
    record = pending(root)
    if record is None:
        return False
    attempts = 0 if record.get('phase') in ('prepare', 'player') else record.get('attempts', 0)
    if attempts >= HEALTHY_STARTS_FAILED:
        return rollback(root, 'died twice before the game was prepared')
    record.update(phase='startup', attempts=attempts + 1)
    _write(_work(root) / 'pending.json', record)
    return False


def note_preparation_failure(root) -> bool:
    """Return true when a pending update has failed preparation enough times to roll back."""
    record = pending(root)
    if record is None:
        return False
    failures = record.get('preparation_failures', 0) + 1
    record.update(phase='prepare', preparation_failures=failures)
    _write(_work(root) / 'pending.json', record)
    return failures >= HEALTHY_STARTS_FAILED


def set_phase(root, phase: str) -> None:
    """Record that the launcher code has reached this phase. 'prepare': from here a closed window is the player's.
    A record that cannot be written is logged and skipped (R2): the start goes on."""
    try:
        record = pending(root)
        if record is None:
            return
        record['phase'] = phase
        _write(_work(root) / 'pending.json', record)
    except OSError as exc:
        log_event(root, 'launcher-update phase %r not recorded (%s); the start goes on.' % (phase, exc))


def note_neutral(root) -> bool:
    """A start ended NEUTRAL (the game ran, the update was not verified). Bounded: True when the update was rolled back.
    The caller must NOT start the game again on True (R1): the restored launcher runs at the next start. A record that cannot
    be written is logged and counts as no rollback (R2)."""
    try:
        record = pending(root)
        if record is None:
            return False
        now = int(time.time())
        first = record.get('neutral_since')
        if not isinstance(first, int):
            first = now
        count = record.get('neutral', 0) + 1
        record.update(neutral=count, neutral_since=first)
        record.pop('preparation_failures', None)
        _write(_work(root) / 'pending.json', record)
        if count >= NEUTRAL_LIMIT and now - first >= NEUTRAL_SECONDS:
            return rollback(root, 'never verified: %d starts over %d days' % (count, (now - first) // 86400))
        return False
    except OSError as exc:
        log_event(root, 'neutral start not recorded (%s); the update is kept.' % exc)
        return False


def mark_healthy(root) -> None:
    """The update path verified and the game was started: the record and the rollback copies go.
    A failure to remove them is logged and never reported as a failed start (R2)."""
    try:
        (_work(root) / 'pending.json').unlink(missing_ok=True)   # first: a crash here leaves nothing to roll back to
    except OSError as exc:
        log_event(root, 'launcher-update record not cleared (%s); it is cleared on a later start.' % exc)
        return
    shutil.rmtree(_work(root), ignore_errors=True)
    for stale in (Path(root) / 'tools' / 'lumiose').glob('*.py.old'):
        try:
            stale.unlink()
        except OSError:
            pass


def abandon(root, reason: str) -> None:
    """Nothing can be rolled back (R4): the seq is blacklisted and the waiting record removed, so the next start runs
    without it. The caller reports the real fault."""
    record = pending(root)
    try:
        state = _state(root)
        old_bad = state.get('bad_seqs')
        bad = [b for b in old_bad if isinstance(b, dict)] if isinstance(old_bad, list) else []
        if record is not None:
            bad.append({'seq': record['seq'], 'time': int(time.time()), 'channel': record.get('channel', 'live')})
        state['bad_seqs'] = bad
        _write(Path(root) / STATE_REL, state)
    except OSError as exc:
        log_event(root, 'could not blacklist the launcher seq (%s)' % exc)
    try:
        (_work(root) / 'pending.json').unlink(missing_ok=True)
    except OSError:
        pass
    log_event(root, 'Launcher update record removed (%s).' % reason)


def runtime_status(root, pause=time.sleep):
    """(refuse, warning). refuse: the upgrade message, only for a missing exe or positive proof of an older runtime.
    warning: the exe could not be read or has no version string; the start goes on and the warning is logged.

    The exe embeds its version (LASRecomp/vX.Y.Z). Any part-count is read; a missing part counts as 0."""
    if os.name != 'nt':
        return None, None
    exe = Path(root) / RUNTIME_EXE
    data, last = None, None
    for attempt in range(RUNTIME_READ_TRIES):
        try:
            data = exe.read_bytes()
            break
        except FileNotFoundError:
            return UPGRADE_MESSAGE, None
        except OSError as exc:  # often a sharing lock for a moment: try again before deciding anything
            last = exc
            if attempt + 1 < RUNTIME_READ_TRIES:
                pause(RUNTIME_READ_PAUSE)
    if data is None:
        return None, ('lasrecomp.exe could not be read (%s); starting anyway. If the game does not start, close other '
                      'programs or the antivirus scan and start again.' % last)
    versions = {tuple(int(x or 0) for x in m.groups()) for m in RUNTIME_VERSION.finditer(data)}
    if any(v < MIN_RUNTIME for v in versions):
        return UPGRADE_MESSAGE, None
    if not versions:
        return None, 'lasrecomp.exe has no version string; starting anyway.'
    return None, None


class UpdateLock:
    """One launcher at a time: the update and the start hold this lock (a second copy is refused at once)."""

    def __init__(self, path):
        self.path = Path(path)
        self.f = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.f = self.path.open('a+b')
        try:
            if os.name == 'nt':
                import msvcrt
                self.f.seek(0)
                msvcrt.locking(self.f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.f.close()
            self.f = None
            raise RuntimeError('Another Lumiose launcher is already preparing an update')
        return self

    def __exit__(self, *exc):
        try:
            if os.name == 'nt':
                import msvcrt
                self.f.seek(0)
                msvcrt.locking(self.f.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.f, fcntl.LOCK_UN)
        except OSError:
            pass
        self.f.close()
        return False

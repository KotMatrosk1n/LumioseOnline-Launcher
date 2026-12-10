"""The launcher proper (updatable): the update, game setup, first-run setup and Lumiose preparation.

It is started by entry.py, the boot shim, which counts the starts and rolls this file back if it fails before the game starts.
main() returns RESTART when the Python layer must start again (its files were updated).
"""
import json
import mmap
import os
from pathlib import Path
import re
import subprocess
import sys
import shutil
import tempfile
from datetime import datetime

ROOT = Path(__file__).resolve().parents[2]
GAME_CODE_REVISION = 'launcher-title-offset-null-guard-v1'
LAUNCHER_VERSION = 'v0.1.38.5'
# The relay used when no release has been read yet; an address in a verified release replaces it.
DEFAULT_SERVER = '135.148.167.226:27777'
sys.path[:0] = [str(ROOT / 'python-deps'), str(ROOT / 'tools' / 'lumiose')]
from auto_launch import launch
from platform_paths import WINDOWS, EXECUTABLE, GAME_LIBRARY, lock_file
import selfupdate
import boot
RESTART = boot.RESTART
HEALTHY = boot.HEALTHY
NEUTRAL = boot.NEUTRAL
GAME_LIBRARY_QUERY = '--lumiose-game-library-id'


def log_event(message):
    try:
        logs = ROOT / 'logs'
        logs.mkdir(parents=True, exist_ok=True)
        with (logs / 'lumiose-launch.log').open('a', encoding='utf-8') as f:
            f.write(f'{datetime.now().isoformat(timespec="seconds")} {message}\n')
    except OSError:
        pass  # Diagnostics must not stop the launcher.


# Pokemon Legends Z-A exefs/main build IDs (first 8 bytes; runtime/main.c). ZA Recomp runs all three; Lumiose needs 2.0.2.
ZA_202 = 'B1F12FD919EAE86A'
ZA_VERSIONS = {'7222E13ECF6ADB32': '1.0.0 (the base game without its update)', '8A1C86C437394B69': '2.0.0', ZA_202: '2.0.2'}


def check_game_version():
    """Stop with the fix when the set-up game is not 2.0.2: Lumiose cannot be prepared for it, and the player used to see only
    "Isolated startup reported a crash" (capture.log: "FATAL: Lumiose test requires the 2.0.2 game build")."""
    main = ROOT / 'extracted' / 'exefs' / 'main'
    try:
        with main.open('rb') as f:
            head = f.read(0x48)
    except OSError:
        return  # (no game set up: the launcher's own check reports that)
    if len(head) < 0x48 or head[:4] != b'NSO0':
        return
    build = head[0x40:0x48].hex().upper()
    if build == ZA_202:
        return
    version = ZA_VERSIONS.get(build, 'an unknown version (main ' + build + ')')
    log_event('Game files are ' + version + ', not 2.0.2')
    raise boot.PlayerError(
        'Your game files are Pokemon Legends Z-A ' + version + '. Lumiose Online needs the 2.0.2 update.\n'
        '  1. Close this window.\n'
        '  2. Delete (or rename) the "extracted" folder in ' + str(ROOT) + '.\n'
        '  3. Open Lumiose Online.exe again and choose the base game, the 2.0.2 update and the DLC together.\n'
        'Your saves are not changed.')


def desktop_notice(title, message, error=False):
    if os.name == 'nt': return
    command = shutil.which('kdialog') if error else shutil.which('notify-send')
    if command:
        args = [command, '--error', title + '\n\n' + message] if error else [command, title, message]
        try: subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError: pass


def show_version(label):
    """The launcher's own window is C code that is not rebuilt here, so the version is shown on the console and its title."""
    print(label, flush=True)
    if os.name == 'nt':
        try:
            import ctypes
            ctypes.windll.kernel32.SetConsoleTitleW(label)
        except (AttributeError, OSError):
            pass


def _config_server(config) -> str:
    try:
        return json.loads(config.read_text(encoding='utf-8')).get('server') or ''
    except (OSError, ValueError, AttributeError):
        return ''


def expected_game_library_id():
    executable = ROOT / EXECUTABLE
    if not WINDOWS or not executable.is_file():
        return None
    # [Matroskin] An older executable can open its normal window when given an unknown option.
    with executable.open('rb') as program:
        if os.fstat(program.fileno()).st_size == 0:
            return None
        with mmap.mmap(program.fileno(), 0, access=mmap.ACCESS_READ) as image:
            if image.find(GAME_LIBRARY_QUERY.encode('ascii') + b'\0') < 0:
                return None
    if not (ROOT / 'extracted/exefs/main').is_file():
        return ''
    try:
        result = subprocess.run([str(executable), GAME_LIBRARY_QUERY], cwd=ROOT, capture_output=True,
                                check=True, timeout=15, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    except (OSError, subprocess.SubprocessError) as exc:
        raise boot.PlayerError('The Launcher could not check which game library it needs. Restart the Launcher and try again.') from exc
    identifier = result.stdout.strip()
    if not re.fullmatch(rb'(?:[0-9a-f]{16}|dev)(?:-v2)?-[0-9A-F]{16}', identifier):
        raise boot.PlayerError('The Launcher returned an invalid game library ID.')
    return identifier.decode('ascii')


def game_library_matches(expected):
    library = ROOT / 'extracted' / GAME_LIBRARY
    if not expected or not library.is_file():
        return False
    try:
        return library.with_suffix(library.suffix + '.id').read_text(encoding='ascii').strip() == expected
    except (FileNotFoundError, UnicodeError):
        return False


def main():
    """Returns boot.RESTART (start again), boot.HEALTHY (the update was verified and the game was started), or
    boot.NEUTRAL (the game was started, the update was not verified). Raises boot.PlayerError for player-side problems and
    boot.LauncherFault when a waiting launcher update could not verify its path."""
    os.chdir(ROOT)
    # A runtime restarted by the launcher updater must return through this entry point once. Child runtimes inherit
    # this marker so they do not route back here again while the update notification still exists.
    os.environ['LUMIOSE_ENTRY_ACTIVE'] = LAUNCHER_VERSION
    os.environ['PYTHONPATH'] = str(ROOT / 'python-deps') + os.pathsep + os.environ.get('PYTHONPATH', '')
    restarted = os.environ.get('LUMIOSE_LAUNCHER_RESTARTED') == '1'
    mod = ROOT / 'lumiose'
    config = mod / 'config.json'
    state = mod / 'update-state.json'
    revision = mod / 'launcher-code-revision.txt'
    first_setup = not state.exists()
    try:  # a locked or unreadable marker is the player's problem, never a launcher fault (R7)
        current_revision = revision.read_text(encoding='utf-8').strip() if revision.is_file() else ''
    except (OSError, ValueError) as exc:
        raise boot.PlayerError('Lumiose could not read %s (%s). Close other programs and start again.' % (revision.name, exc)) from exc
    log_event(f'Launcher started; initial setup required: {first_setup}; game-code revision check required: {current_revision != GAME_CODE_REVISION}')
    channel = selfupdate.read_channel(ROOT, log_event)
    check_updates = channel not in ('off', 'test')
    if not (mod / 'channel.txt').exists() and selfupdate.saved_channel(ROOT) not in (None, 'live'):
        print('lumiose/channel.txt is missing: updates are back on (channel live). Write off or test in that file to stop them.', flush=True)
    if channel in ('off', 'test'):
        print('Updates are off for this install (channel %s). Write live in lumiose/channel.txt to turn them on.' % channel, flush=True)
    existing_server = _config_server(config)

    # 1. Release and launcher updates, signed and checked. The boot shim has already counted this start.
    try:
        release = selfupdate.run(ROOT, channel=channel, log=log_event, may_restart=not restarted)
    except Exception as exc:  # run() does not raise; this is only a guard
        release = selfupdate.Result(channel=channel, fault='update check failed unexpectedly: %s: %s' % (type(exc).__name__, exc))
    if release.restart:
        return RESTART
    if release.fault:
        log_event(release.fault)
        if boot.has_pending(ROOT):
            raise boot.LauncherFault(release.fault)  # the new launcher could not verify its own update path
    if channel in ('off', 'test') and not existing_server:
        raise boot.PlayerError('This install (channel %s) has no relay address saved in config.json, so it is not joined to the live '
                               'address. Put the address in config.json, or set lumiose/channel.txt to live.' % channel)
    if channel in ('off', 'test'):
        server = existing_server
    else:
        server = release.server or selfupdate.server_from_state(ROOT) or existing_server or DEFAULT_SERVER
    show_version('Lumiose Online ' + release.version if release.version else 'Lumiose Online')

    try:
        revision_changed = current_revision != GAME_CODE_REVISION
        expected = expected_game_library_id()
        game_code_changed = expected is not None and not game_library_matches(expected)
        if revision_changed or game_code_changed:
            (ROOT / 'textures/prompts/.made').unlink(missing_ok=True)
        if first_setup or revision_changed or game_code_changed:
            print('Checking game setup for this launcher. Keep this window open.', flush=True)
            if first_setup:
                print('Choose your own Pokémon Legends Z-A 2.0.2 game files; Lumiose will prepare automatically.', flush=True)
            env = os.environ.copy()
            env['LARECOMP_DATA_ROOT'] = str(ROOT)
            env['LUMIOSE_FIRST_SETUP'] = '1'
            env['LARECOMP_NO_UPDATE_CHECK'] = '1'
            for key in ('LUMIOSE_TEST_MODULE', 'LUMIOSE_TEST_LIBRARY', 'LARECOMP_GAME_LIB',
                        'LARECOMP_NO_LAUNCHER', 'LUMIOSE_TEST_OFFLINE_CAPTURE'):
                env.pop(key, None)
            if os.environ.get('LUMIOSE_RELEASE_TEST_PREPARE_ONLY') != '1':
                env.pop('LARECOMP_HIDDEN', None)
            with tempfile.TemporaryDirectory(prefix='game-check-', dir=mod) as temp:
                done = Path(temp) / 'ready'
                # The launcher changes to ROOT before writing this marker. A relative ASCII path also avoids passing a
                # potentially non-ASCII Windows installation path through the C runtime's narrow fopen().
                env['LUMIOSE_SETUP_DONE'] = os.path.relpath(done, ROOT)
                result = subprocess.run([str(ROOT / EXECUTABLE), str(ROOT / 'extracted')], cwd=ROOT, env=env)
                if result.returncode or not done.is_file() or not (ROOT / 'extracted' / (GAME_LIBRARY + '.id')).is_file():
                    raise boot.PlayerError('Game setup was not completed. Start Lumiose Online again when you are ready.')
            if expected is not None and not game_library_matches(expected_game_library_id()):
                raise boot.PlayerError('Game setup did not build the required game library. Start Lumiose Online again.')
            log_event('Game setup check completed')
        check_game_version()  # 11-22: 2.0.2 only, with the fix, before any preparation
        if first_setup:
            log_event('Preparing Lumiose for first launch')
            setup_cmd = [sys.executable, str(ROOT / 'tools/lumiose/setup.py'), '--install', str(ROOT),
                         '--zig', str(ROOT / 'zig'), '--server', server]
            cmd = setup_cmd.copy()
            recomp = release.windows_recomp
            # One compile: when the release's mod is already on the card, prepare that one instead of the bundled copy.
            if recomp is not None:
                cmd += ['--candidate', str(recomp.path), '--recomp-release', str(recomp.version_code), recomp.sha256]
            elif release.mod_ready:
                cmd += ['--candidate', str(ROOT.joinpath(*selfupdate.CARD_DIR, *selfupdate.MOD_CARD_FILE.split('/')))]
            desktop_notice('Lumiose Online', 'Preparing the online mod. This may take several minutes.')
            boot.set_phase(ROOT, 'prepare')
            result = subprocess.run(cmd, cwd=ROOT)
            if result.returncode and recomp is not None and not state.exists():
                log_event('Windows Recomp preparation did not finish. Trying the bundled mod.')
                print('Windows Recomp preparation did not finish. Trying the bundled mod.', flush=True)
                result = subprocess.run(setup_cmd, cwd=ROOT)
            if result.returncode:
                raise boot.PreparationError('Lumiose preparation did not finish; see the message above.')
            log_event('Lumiose preparation completed')
        if not config.is_file():
            raise boot.PlayerError('Lumiose configuration is missing. Your save files have not been changed.')
        # Rewrite paths when the player moves the installed folder.
        cfg = json.loads(config.read_text(encoding='utf-8'))
        cfg.update(install=str(ROOT), reference=str(ROOT / 'lumiose/subsdk9'),
                   vanilla=str(ROOT / 'extracted' / GAME_LIBRARY), zig=str(ROOT / 'zig'),
                   cache=str(ROOT / 'extracted/.gamebuild'), server=server)
        config.write_text(json.dumps(cfg, indent=2) + '\n', encoding='utf-8')
    except (OSError, ValueError) as exc:
        raise boot.PlayerError('Lumiose could not prepare its local files (%s). Your save files have not been changed.' % exc) from exc
    prepare_only = os.environ.get('LUMIOSE_RELEASE_TEST_PREPARE_ONLY') == '1'
    version = selfupdate.active_mod_version(ROOT)
    if version is not None:
        log_event(f'Checking active Lumiose {version >> 24}.{version >> 16 & 255}.{version >> 8 & 255} build {version & 255}')
    boot.set_phase(ROOT, 'prepare')
    try:
        launch_options = dict(prepare_only=prepare_only, check_updates=check_updates)
        if not first_setup and release.windows_recomp is not None:
            launch_options['windows_recomp'] = release.windows_recomp
        launch(config, **launch_options)
    except boot.PlayerError:
        raise
    except Exception as exc:
        raise boot.PreparationError('Lumiose could not be prepared or started: %s' % exc) from exc
    log_event('Lumiose preparation completed; launcher started')
    if current_revision != GAME_CODE_REVISION:
        try:
            tmp = revision.with_suffix('.tmp')
            tmp.write_text(GAME_CODE_REVISION + '\n', encoding='utf-8')
            os.replace(tmp, revision)
        except OSError as exc:
            log_event('Could not record the game-code revision: %s' % exc)
    if prepare_only:
        return NEUTRAL
    return HEALTHY if release.verified else NEUTRAL

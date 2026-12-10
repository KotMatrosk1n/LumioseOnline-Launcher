"""Build the Windows release folder from an explicit, game-free allowlist."""
import argparse
import hashlib
from pathlib import Path
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[2]
DLLS = ('amd_fidelityfx_loader_vk.dll', 'amd_fidelityfx_upscaler_vk.dll', 'avcodec-63.dll',
        'avformat-63.dll', 'avutil-61.dll', 'libgcc_s_seh-1.dll', 'libiconv-2.dll',
        'libshaderc_shared.dll', 'libstdc++-6.dll', 'libwinpthread-1.dll', 'SDL3.dll', 'swscale-10.dll')


# Exact owned-mod choices only. The reference remains TABLES139-compatible.
APPROVED_BUNDLED_MODS = {
    'lumiose/subsdk9': {
        'e304bf4fa710be688f5a50dc9b6210b8dbdb4671e7b9ea5313c63ed3e17f69e2':
            '96f2b142853fa1515ebce682e770e1241f9081fb000000000000000000000000',
    },
    'tools/lumiose/prepackaged.subsdk9': {
        'e7aaea520e8074763c047e9bab7a0de2ae79ed4953fcc7a91c0f36469411e5f9':
            'ea3373963a6032742895e9d15128388a67df2ac1000000000000000000000000',
        'ccf73f151ec203f39cb0f2e49828d046aa699d83273b3c7edb4e9a5f2a3b5786':
            '0124d3f6a48e67fefaa3ab4145bf24c26c42c3ff000000000000000000000000',
        # 11-26: 1.5.9 build 10 (unified update dry build), Eden subsdk9, sha256 b3ac92e4...; build id a91226fb...
        'b3ac92e42ecba18cff8d7dbc67aa399ee88a375543a8fbb7c449e8d8a9ec0634':
            'a91226fb954291c508876532e810b660dd26dea7000000000000000000000000',
        # 11-26: 1.5.9 build 10 launcher release (release/1.5.9r10l, U3 ReadOnce build), Eden subsdk9, sha256 450305e8...
        '450305e892789cf2294505efefbaeef0ad34cee8fca3c4a51974eb694277e353':
            '0732d8e8cec80a2cbc29acfcbb83d271c8d239dd000000000000000000000000',
        # [Matroskin] Keep the signed build 16 available when first setup cannot reach the live manifest.
        '2686fde88879b240b10abfab48d66b862d1b61eabbed55e65c8c81a273f212e7':
            'b0c19bc79cb6574bb2463d81656b6e266a039fb0000000000000000000000000',
    },
}


def approved_bundled_mod(relative, data):
    expected = APPROVED_BUNDLED_MODS.get(relative, {}).get(hashlib.sha256(data).hexdigest())
    return (expected is not None and len(data) >= 0x100 and data[:4] == b'NSO0'
            and data[0x40:0x60].hex() == expected)


def copy_file(src, dest):
    if not src.is_file(): raise RuntimeError(f'Required support file missing: {src}')
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dest)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--support', type=Path, required=True, help='Clean ZA Recomp release support tools')
    p.add_argument('--python', type=Path, required=True, help='Portable CPython 3.12 folder')
    p.add_argument('--deps', type=Path, required=True, help='Python dependencies (unicorn, capstone, lz4)')
    p.add_argument('--lasgen', type=Path, help='Freshly built generator folder (otherwise use the support folder)')
    p.add_argument('--build-dir', type=Path, default=ROOT / 'build/win-lumiose-release')
    p.add_argument('--zaprompts', type=Path)
    p.add_argument('--out', type=Path, required=True, help='Empty destination folder')
    a = p.parse_args()
    out = a.out.resolve()
    out.mkdir(parents=True, exist_ok=True)
    if any(out.iterdir()): raise RuntimeError('Destination must be empty')
    build = a.build_dir
    prompt_dir = a.zaprompts if a.zaprompts else a.support / 'zaprompts'
    check = subprocess.run([str(prompt_dir / 'zaprompts.exe'), '--prompt-schema'], capture_output=True, text=True, timeout=30)
    if check.returncode or check.stdout.strip() != 'ZAPromptSchema 17':
        raise RuntimeError('Rebuild the current prompt helper and pass --zaprompts')
    # [Matroskin] A helper can report the prompt schema while its portrait decoder is missing.
    decoder = subprocess.run([str(prompt_dir / 'zaprompts.exe'), '--artwork-decoder-check'],
                             capture_output=True, text=True, timeout=30)
    if decoder.returncode or decoder.stdout.strip() != 'BC7 artwork decoder ready':
        raise RuntimeError('Rebuild the Windows artwork helper with tools/lumiose/build_zaprompts.py')
    for n in ('lasrecomp.exe', 'Lumiose Online.exe', 'lasrecomp.dll.a'):
        copy_file(build / n, out / n)
    # [Matroskin] Build the logo worker beside the launcher because the runtime resolves it from the executable directory.
    subprocess.run(
        ['powershell.exe', '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass',
         '-File', str(ROOT / 'tools/lumiose/build_guild_logo_import.ps1'),
         '-Output', str(out / 'guild-logo-import.exe')],
        check=True, timeout=60)
    copy_file(build / 'lasrecomp.dll.a', out / 'build/lasrecomp.dll.a')
    for n in DLLS: copy_file(a.support / n, out / n)
    for n in ('LICENSE', 'Baloo2-SemiBold.ttf', 'Baloo2-OFL.txt', 'AMD-FSR-LICENSE.md'):
        if (a.support / n).is_file(): copy_file(a.support / n, out / n)
    for n in ('README.md', 'ZA-Recomp-README.md'):
        copy_file(ROOT / n, out / n)
    copy_file(ROOT / 'LICENSE', out / 'ZA-Recomp-LICENSE.txt')
    copy_file(ROOT / 'docs/PC-CONTROLS.md', out / 'docs/PC-CONTROLS.md')
    copy_file(ROOT / 'docs/CLAUDE_MOD_UPDATES.md', out / 'docs/CLAUDE_MOD_UPDATES.md')
    for n in ('DejaVuSans.ttf', 'DejaVuSans-Bold.ttf'):
        copy_file(ROOT / 'third_party/fonts/DejaVu' / n, out / n)
    copy_file(ROOT / 'third_party/fonts/DejaVu/LICENSE', out / 'DejaVu-LICENSE.txt')
    copy_file(ROOT / 'third_party/rnnoise/COPYING', out / 'RNNOISE-LICENSE.txt')
    copy_file(ROOT / 'assets/lumiose_icon.png', out / 'icon.png')
    for n in ('zig', 'lasgen', 'zaimport', 'zaprompts', 'dx12', 'D3D12'):
        src = a.lasgen if n == 'lasgen' and a.lasgen else prompt_dir if n == 'zaprompts' else a.support / n
        if not src.is_dir(): raise RuntimeError(f'Required support folder missing: {src}')
        shutil.copytree(src, out / n)
    for n in ('dx12/dzn_icd.x86_64.json', 'dx12/vulkan_dzn.dll', 'dx12/Mesa-LICENSE.rst',
              'dx12/D3D12-Agility-LICENSE.txt', 'D3D12/D3D12Core.dll'):
        if not (out / n).is_file(): raise RuntimeError(f'Required DirectX support file missing: {n}')
    for n in ('cpu.h', 'simd.h', 'simd_fp.h', 'gamelib.h'):
        copy_file(ROOT / 'runtime' / n, out / 'gamelib-src' / n)
    copy_file(ROOT / 'tools/gamelib_entry.c', out / 'gamelib-src/gamelib_entry.c')
    copy_file(ROOT / 'runtime/hle/hle_symbols.txt', out / 'gamelib-src/hle_symbols.txt')
    shutil.copytree(ROOT / 'runtime', out / 'runtime', ignore=shutil.ignore_patterns('__pycache__'))
    for src in (ROOT / 'tools').glob('*.py'): copy_file(src, out / 'tools' / src.name)
    for n in ('gamelib_entry.c', 'lumiose_test_entry.c'):
        copy_file(ROOT / 'tools' / n, out / 'tools' / n)
    copy_file(ROOT / 'tools/rando/patch_variants.json', out / 'tools/rando/patch_variants.json')
    shutil.copytree(ROOT / 'tools/lumiose', out / 'tools/lumiose', ignore=shutil.ignore_patterns('__pycache__', '*.subsdk9', 'prepackaged.subsdk9'))
    # Preserve the exact legacy reference and allow only reviewed initial modules.
    approved_mods = APPROVED_BUNDLED_MODS
    for name in approved_mods:
        src = ROOT / name
        if not approved_bundled_mod(name, src.read_bytes()):
            raise RuntimeError(f'Unexpected bundled mod bytes or build ID: {name}')
        copy_file(src, out / name)
    for n in ('lumiose/model-renderer', 'THIRD-PARTY-NOTICES'):
        src = a.support / n
        if not src.is_dir(): raise RuntimeError(f'Required renderer/notices missing: {src}')
        shutil.copytree(src, out / n)
    for n in ('python.exe', 'python312.dll', 'python3.dll', 'vcruntime140.dll', 'vcruntime140_1.dll', 'LICENSE.txt'):
        copy_file(a.python / n, out / 'python' / n)
    shutil.copytree(a.python / 'DLLs', out / 'python/DLLs')
    shutil.copytree(a.python / 'Lib', out / 'python/Lib', ignore=shutil.ignore_patterns(
        'site-packages', '__pycache__', 'test', 'tests', 'idlelib', 'tkinter', 'turtledemo', 'ensurepip', 'venv'))
    shutil.copytree(a.deps, out / 'python-deps', ignore=shutil.ignore_patterns('__pycache__'))
    copy_file(ROOT / 'READ ME - Lumiose Online.md', out / 'READ ME - Lumiose Online.md')
    forbidden = {'.nsp', '.xci', '.nca', '.nso'}
    for f in out.rglob('*'):
        if not f.is_file(): continue
        if f.suffix.lower() in forbidden or f.name.lower() in {'main', 'main.npdm', 'sdk', 'rtld', 'romfs.bin', 'prod.keys', 'lasgame.dll'}:
            raise RuntimeError(f'Game file unexpectedly present: {f}')
        with f.open('rb') as stream: magic = stream.read(4)
        if magic == b'NSO0' and f.relative_to(out).as_posix() not in approved_mods:
            raise RuntimeError(f'Unexpected NSO module: {f}')
    print(f'Packaged {sum(1 for f in out.rglob("*") if f.is_file())} files; only exact approved reference/initial mod NSOs are included; no game modules.')


if __name__ == '__main__':
    try: main()
    except Exception as e:
        print(f'Packaging failed: {e}', file=sys.stderr)
        sys.exit(1)

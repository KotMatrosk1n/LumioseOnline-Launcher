# \\\\\Matroskin///:
"""Freeze the Windows prompt and artwork helper with its BC7 decoder."""

import argparse
from importlib.metadata import distribution
from pathlib import Path
import shutil
import subprocess
import sys


SOURCE_FILES = ('prompt_textures.py', 'key_glyphs.py', 'keyboard_font.py',
                'xbox_font.py', 'xbox_attack_layout.py')


def copy_dependency_notices(helper):
    for name in ('PyInstaller', 'Pillow', 'numpy', 'fonttools', 'cffsubr', 'texture2ddecoder', 'lz4'):
        package = distribution(name)
        for record in package.files or ():
            if (not record.name.lower().startswith(('license', 'copying', 'notice'))
                    or not any(part.endswith('.dist-info') for part in record.parts)):
                continue
            target = helper / 'notices' / record
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(package.locate_file(record), target)


def build(source, support, work, output):
    stage = work / 'source'
    stage.mkdir(parents=True)
    for name in SOURCE_FILES:
        shutil.copyfile(source / name, stage / name)

    script = stage / 'prompt_textures.py'
    text = script.read_text(encoding='utf-8')
    changes = {
        '    import texture2ddecoder\n':
            '    # [Matroskin] Import the BC7 extension directly in frozen builds.\n'
            '    from texture2ddecoder._texture2ddecoder import decode_bc7\n',
        'texture2ddecoder.decode_bc7(': 'decode_bc7(',
        'args = ap.parse_args()\n':
            "ap.add_argument('--artwork-decoder-check', action='store_true', "
            "help='verify the packaged BC7 decoder')\n"
            'args = ap.parse_args()\n'
            'if args.artwork_decoder_check:\n'
            '    from texture2ddecoder._texture2ddecoder import decode_bc7\n'
            '    if len(decode_bc7(bytes([64]) + bytes(15), 4, 4)) != 64:\n'
            "        sys.exit('BC7 decoder returned an unexpected pixel count')\n"
            "    print('BC7 artwork decoder ready')\n"
            '    sys.exit(0)\n',
    }
    for old, new in changes.items():
        if text.count(old) != 1:
            raise RuntimeError(f'Prompt helper source changed at {old.strip()}')
        text = text.replace(old, new)
    script.write_text(text, encoding='utf-8')

    ooz = support / '_internal/ooz.dll'
    subprocess.run(
        [sys.executable, '-m', 'PyInstaller', '--noconfirm', '--clean', '--onedir', '--noupx',
         '--name', 'zaprompts', '--paths', str(stage), '--collect-data', 'cffsubr',
         '--add-binary', f'{ooz};.', '--distpath', str(output),
         '--workpath', str(work / 'build'), '--specpath', str(work), str(script)],
        check=True,
    )
    helper = output / 'zaprompts'
    for name in ('COPYING-GPLv3.txt', 'README-ooz.md'):
        shutil.copyfile(support / name, helper / name)
    copy_dependency_notices(helper)
    exe = helper / 'zaprompts.exe'
    for flag, expected in (('--prompt-schema', 'ZAPromptSchema 17'),
                           ('--artwork-decoder-check', 'BC7 artwork decoder ready')):
        value = subprocess.check_output([exe, flag], text=True, timeout=30).strip()
        if value != expected:
            raise RuntimeError(f'Unexpected helper output for {flag}: {value}')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('source', 'support', 'work', 'out'):
        parser.add_argument('--' + name, type=Path, required=True)
    args = parser.parse_args()
    build(args.source.resolve(), args.support.resolve(), args.work.resolve(), args.out.resolve())


if __name__ == '__main__':
    main()

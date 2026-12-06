# \\\\\Matroskin///:
"""Keep empty animation references out of the verified Windows game translation."""

import hashlib
import re

from raid_scope import hardlink_or_copy


GAME_MAIN_SHA256 = '2308530d73b7fea60bb845ad57d9b1f10d3ff213f89c01f73627dc8224f43ef9'
ROUTINES = {
    '1885a20': '779345c21eaa76dd9f9b25c8338d5581bca36163153aa65cf3b664e3d9e241cb',
    '1886150': '703ff41e1e673d331fdab1a6549181dd7a0b1d0d53668553bb79824635f9dc6d',
    '1888920': '909c1b02ad0fdf148c39d2d02315f378941040fa224452fe14856cf3794ee4f2',
    '1888ac0': '499a4555e335105ea079487abc510f48f250c91fb36aeecbd928db09bf9a74cd',
}
FUNCTION = re.compile(
    rf'^void f_700({"|".join(ROUTINES)})\(Cpu \*c\) \{{.*?^\}}',
    re.MULTILINE | re.DOTALL,
)


def insert_once(body, before, after):
    if body.count(before) != 1:
        raise RuntimeError('Unexpected animation guard location')
    return body.replace(before, after)


def guard_routine(offset, body):
    if hashlib.sha256(body.encode('utf-8')).hexdigest() != ROUTINES[offset]:
        raise RuntimeError(f'Animation routine main+0x{offset} differs from the checked translation')
    if offset == '1885a20':
        # [Matroskin] This label runs under the existing owner lock for both append paths.
        # Preserve its normal unlock and epilogue on an empty input or tail.
        return insert_once(body, 'L_7001885a80:;',
                           'L_7001885a80:; {\n'
                           '    uint64_t begin = LD64(xr_19 + 0x30ull), end = LD64(xr_19 + 0x38ull);\n'
                           '    if (!xr_20 || !LD64(xr_20) || end <= begin || end - begin < 16 || !LD64(end - 16))\n'
                           '        goto L_7001885b74;\n'
                           '    }')
    if offset == '1886150':
        return insert_once(body, 'L_70018862a0:;',
                           'L_70018862a0:;\n    if (!LD64(xr_20)) goto L_7001886294;')
    if offset == '1888920':
        return insert_once(body, 'L_7001888920:;',
                           'L_7001888920:;\n    if (!c->x[1] || !LD64(c->x[1])) return;')

    # [Matroskin] Keep both scans on the stock miss path and preserve other rows' offsets.
    body = insert_once(body, 'L_7001888af0:;',
                       'L_7001888af0:;\n    if (!LD64(xr_22)) goto animation_next_range;')
    step = '    xr_22 = (uint64_t)(xr_22 + 0x10ull);\n'
    row_test = '    { uint64_t a_ = (uint64_t)(xr_22), b_ = (uint64_t)((uint64_t)(xr_21)),'
    body = insert_once(body, step + row_test, 'animation_next_range:;\n' + step + row_test)
    body = insert_once(body, 'L_7001888bb0:;',
                       'L_7001888bb0:;\n    if (!LD64(xr_22)) goto animation_next_name;')
    missing = '    c->x[0] = (uint32_t)(0xffffull);'
    return insert_once(body, step + missing, 'animation_next_name:;\n' + step + missing)


def prepare(work, generated):
    with (work / 'input/exefs/main').open('rb') as binary:
        if hashlib.file_digest(binary, 'sha256').hexdigest() != GAME_MAIN_SHA256:
            return generated

    base = generated if generated is not None else work / 'generated'
    scoped = work / 'animation-scoped'
    replacements = {}
    seen = set()

    def replace(match):
        offset = match[1]
        if offset in seen:
            raise RuntimeError(f'Duplicate animation routine main+0x{offset}')
        seen.add(offset)
        return guard_routine(offset, match[0])

    for path in (base / 'main').glob('main_[0-9]*.c'):
        source = path.read_text(encoding='utf-8')
        updated, count = FUNCTION.subn(replace, source)
        if count:
            replacements[path] = updated
    if seen != ROUTINES.keys():
        raise RuntimeError(f'Missing checked animation routines: {sorted(ROUTINES.keys() - seen)}')

    # [Matroskin] Leave the retarget cache and any raid-scoped input intact.
    for name in ('main', 'sdk'):
        output = scoped / name
        output.mkdir(parents=True)
        for path in (base / name).glob('*.c'):
            target = output / path.name
            if path in replacements:
                target.write_text(replacements[path], encoding='utf-8', newline='\n')
            else:
                hardlink_or_copy(path, target)
    print('Guarded four animation routines in the checked Windows game translation.', flush=True)
    return scoped

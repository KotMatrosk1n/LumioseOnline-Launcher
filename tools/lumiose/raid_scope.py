# \\\\\Matroskin///:
"""Scope the translated Windows recovery paths for guests that advertise raid support."""

import json
import os
import re
import shutil
from typing import NamedTuple

from nso import Nso

MAIN_BASE = 0x7000000000
GUEST_BASE = 0x7006200000
SITE_SIGNATURES = {
    0xC14F94: (0x360003C0, 0xAA1303E0),
    0xC15174: (0x360003A0, 0xF0018CA0),
    0xC31AE4: (0x360003C0, 0xB0018BF4),
    0x271400C: (0x36000120, 0xFD40A3E8),
}
POISON_SITE = 0x271400C


class RaidScope(NamedTuple):
    active: int
    known: int


def discover(guest):
    names = ('vmp_rooftop_raid_active', 'vmp_rooftop_raid_known')
    matches = {name: [] for name in names}
    for symbol in guest.exports():
        if symbol[0] in matches:
            matches[symbol[0]].append(symbol)
    if not any(matches.values()):
        return None
    if any(len(symbols) != 1 for symbols in matches.values()):
        raise RuntimeError('Incomplete or ambiguous rooftop raid exports')
    (_, active_info, _, active, size), (_, known_info, _, known, known_size) = (
        matches[name][0] for name in names)
    start, length = guest.text
    if (active_info & 15 != 2 or not size or active % 4 or
            not start <= active < active + size <= start + length or
            known_info & 15 != 1 or known_size != 1 or not guest.bss_start <= known < guest.bss_end):
        raise RuntimeError('Invalid rooftop raid exports')
    return RaidScope(GUEST_BASE + active, GUEST_BASE + known)


def branch_routes(work, scope):
    original = Nso(str(work / 'input/exefs/main'))
    patched = Nso(str(work / 'patched/exefs/main'))
    guest = Nso(str(work / 'patched/exefs/subsdk9'))
    if discover(guest) != scope:
        raise RuntimeError('Rooftop raid exports differ in the patched guest')

    start, length = original.text
    sites = SITE_SIGNATURES.keys()
    installed = [site for site in sites if start <= site <= start + length - 8 and
                 original.u32(site) != patched.u32(site)]
    if not installed and any(
        not start <= site <= start + length - 8 or
        tuple(original.u32(site + n) for n in (0, 4)) != signature
        for site, signature in SITE_SIGNATURES.items()
    ):
        return {}
    if len(installed) != len(sites):
        raise RuntimeError('Expected every private raid recovery hook to be installed')

    entries = json.loads((work / 'entries.json').read_text(encoding='utf-8'))
    main_entries = set(entries['main'])
    guest_table = (work / 'generated/lumiose/lumiose_table.c').read_bytes()
    if f'0x{scope.active:x}ull,'.encode() not in guest_table:
        raise RuntimeError('Rooftop raid predicate is missing from the translated guest table')

    gen_table = (work / 'generated/main/main_table.c').read_bytes()
    routes = {}
    for site, (test, following) in SITE_SIGNATURES.items():
        if (original.u32(site), original.u32(site + 4), patched.u32(site + 4)) != (test, following, following):
            raise RuntimeError(f'Unsupported rooftop raid recovery instructions at {site:#x}')
        opcode = patched.u32(site)
        immediate = opcode & 0x3FFFFFF
        trampoline = MAIN_BASE + site + ((immediate ^ 0x2000000) - 0x2000000) * 4
        offset = trampoline - GUEST_BASE
        if (opcode >> 26 != 5 or offset not in entries['lumiose'] or
                not guest.text[0] <= offset < sum(guest.text) or trampoline in routes):
            raise RuntimeError(f'Invalid rooftop raid recovery trampoline at {site:#x}')
        # [Matroskin] The validated stock instruction is TBZ on bit zero of W0.
        fallthrough = site + 4
        taken = site + ((test >> 5) & 0x3FFF) * 4
        if any(target not in main_entries or f'0x{MAIN_BASE + target:x}ull,'.encode() not in gen_table
               for target in (fallthrough, taken)):
            raise RuntimeError(f'Missing stock rooftop raid continuation at {site:#x}')
        routes[trampoline] = (site, MAIN_BASE + fallthrough, MAIN_BASE + taken)
    return routes


def scoped_source(route, known, active, trampoline, spill, indent, newline):
    site, fallthrough, taken = route
    lines = [spill] if spill else []
    gate = f'__atomic_load_n((const uint8_t *)(uintptr_t)0x{known:x}ull, __ATOMIC_ACQUIRE)'
    if site == POISON_SITE:
        lines += [f'if ((c->x[0] & 1u) == 0 && {gate}) {{',
                  f'    c->pc = 0x{trampoline:x}ull;',
                  '    __attribute__((musttail)) return rt_dispatch(c);',
                  '}']
    else:
        lines += [f'if ((c->x[0] & 1u) != 0 && {gate}) {{',
                  '    Cpu raid = *c;',
                  f'    raid.pc = 0x{active:x}ull;',
                  '    rt_dispatch(&raid);',
                  '    if (raid.x[0] & 1u) c->x[0] = 0;',
                  '}']
    lines += [f'c->pc = (c->x[0] & 1u) ? 0x{fallthrough:x}ull : 0x{taken:x}ull;',
              '__attribute__((musttail)) return rt_dispatch(c);']
    return newline.join(indent + line.encode() for line in lines)


def hardlink_or_copy(source, target):
    try:
        os.link(source, target)
    except OSError:
        shutil.copyfile(source, target)


def prepare(work, scope):
    routes = branch_routes(work, scope)
    if not routes:
        return None
    generated = work / 'generated'
    scoped = work / 'raid-scoped'
    alternatives = b'|'.join(f'{target:x}'.encode() for target in routes)
    branch = re.compile(rb'(?m)^([ \t]*)c->pc = 0x(' + alternatives +
                        rb')ull; (.*?)__attribute__\(\(musttail\)\) return rt_dispatch\(c\);(?=\r?$)')
    seen = set()
    replacements = {}
    for path in (generated / 'main').glob('main_[0-9]*.c'):
        source = path.read_bytes()

        def replace(match):
            indent, address, spill = match.groups()
            trampoline = int(address, 16)
            spill = spill.strip()
            if trampoline in seen or spill and not re.fullmatch(rb'(?:c->x\[\d+\] = xr_\d+;\s*)+', spill):
                raise RuntimeError(f'Unexpected translated rooftop raid branch in {path.name}')
            seen.add(trampoline)
            newline = b'\r\n' if source[match.end():match.end() + 2] == b'\r\n' else b'\n'
            return scoped_source(routes[trampoline], scope.known, scope.active, trampoline,
                                 spill.decode(), indent, newline)

        updated = branch.sub(replace, source)
        if source != updated:
            replacements[path] = updated
    if routes.keys() != seen:
        raise RuntimeError('Missing translated rooftop raid recovery branches')

    # [Matroskin] Keep guest addresses out of the reusable game translation cache.
    for name in ('main', 'sdk'):
        output = scoped / name
        output.mkdir(parents=True)
        for source in (generated / name).glob('*.c'):
            target = output / source.name
            if source in replacements:
                target.write_bytes(replacements[source])
            else:
                hardlink_or_copy(source, target)
    print(f'Scoped {len(seen)} rooftop raid recovery and poison branches on Windows.', flush=True)
    return scoped

"""Extract item pictures from the player's game into their local cache only."""
import ctypes
import mmap
import os
from pathlib import Path
import re
import struct
import sys
import zlib
from game_ui_font import FlatBuffer, archive_from_image
from game_ui_models import fnv64, index_from_image, read_members

PACK = b'arc/uitexicon_itemitem_0000item_0000.bntx.trpak'


def unpack_entries(pack, library):
    fb = FlatBuffer(pack)
    root = fb.u64(8)
    root_table = fb.table(root + fb.u32(root))
    count, hashes = fb.vector(root_table[0])
    n, offsets = fb.vector(root_table[1])
    if count != n: raise ValueError('Inconsistent game archive index')
    # Use the game's ONEPACK hash seed, which differs from standard FNV-1a.
    wanted = 0xcbf29ce484222645
    for b in PACK: wanted = ((wanted ^ b) * 0x100000001b3) & 0xffffffffffffffff
    for i in range(n):
        if fb.u64(hashes + 8*i) != wanted: continue
        off = fb.u64(offsets + 8*i)
        table = fb.table(off + fb.u32(off))
        entries_count, entries = fb.vector(table[1])
        for j in range(entries_count):
            p = entries + 4*j
            entry = fb.table(p + fb.u32(p))
            comp = pack[entry[1]] if len(entry) > 1 and entry[1] else 0xff
            size = fb.u64(entry[3]) if len(entry) > 3 and entry[3] else 0
            length, pos = fb.vector(entry[4])
            if not 0 < size <= 1048576 or length > 1048576: continue
            raw = bytes(pack[pos:pos+length])
            if comp == 0xff or size == length: yield raw; continue
            out = ctypes.create_string_buffer(size + 64)
            if library.ooz_decompress(raw, length, out, size) == size: yield out.raw[:size]
        return
    raise ValueError('Game item textures not found')


def textures(d):
    if len(d) < 0x30 or d[:4] != b'BNTX': return
    count = struct.unpack_from('<I', d, 0x24)[0]
    offsets = struct.unpack_from('<Q', d, 0x28)[0]
    if count > 64: raise ValueError('Invalid texture count')
    for i in range(count):
        t = struct.unpack_from('<Q', d, offsets + 8*i)[0]
        fmt = struct.unpack_from('<I', d, t+0x1c)[0]
        w, h = struct.unpack_from('<II', d, t+0x24)
        bh = struct.unpack_from('<I', d, t+0x34)[0]
        size = struct.unpack_from('<I', d, t+0x50)[0]
        no = struct.unpack_from('<Q', d, t+0x60)[0]
        start = struct.unpack_from('<Q', d, struct.unpack_from('<Q', d, t+0x70)[0])[0]
        name = d[no+2:no+2+struct.unpack_from('<H', d, no)[0]].decode('latin1')
        if re.fullmatch(r'item_\d{4}', name) and (fmt >> 8) == 0x20 and 0 < w <= 512 and 0 < h <= 512 and bh <= 5:
            yield name, w, h, bh, d[start:start+size]


def deswizzle(src, wb, hb, bh):
    gob_h, row = 8 << bh, wb * 16
    result = bytearray(row*hb)
    for y in range(hb):
        by, byo = divmod(y, gob_h); gy, gyo = divmod(byo, 8)
        for x in range(row):
            gx, gxo = divmod(x, 64)
            off = (by*((row+63)//64)+gx)*gob_h*64 + gy*512 + (gxo//32)*256 + (gyo//2)*64 + ((gxo%32)//16)*32 + (gyo%2)*16 + gxo%16
            if off < len(src): result[y*row+x] = src[off]
    return bytes(result)


def png_bgra(w, h, raw):
    # texture2ddecoder returns BGRA; PNG requires RGBA.
    scan = bytearray()
    for y in range(h):
        scan.append(0)
        row = raw[y*w*4:(y+1)*w*4]
        for x in range(0, len(row), 4): scan.extend((row[x+2], row[x+1], row[x], row[x+3]))
    def chunk(kind, data): return struct.pack('>I',len(data))+kind+data+struct.pack('>I',zlib.crc32(kind+data)&0xffffffff)
    return b'\x89PNG\r\n\x1a\n'+chunk(b'IHDR',struct.pack('>IIBBBBB',w,h,8,6,0,0,0))+chunk(b'IDAT',zlib.compress(scan,6))+chunk(b'IEND',b'')


def item_art_aliases(index, archive, library, textures):
    item_path = 'world/exl/item_data/item_data/item_data.bin'
    move_path = 'avalon/data/waza_array.bin'
    wanted = {fnv64(path) for path in (item_path, move_path)}
    fb = FlatBuffer(index)
    table = fb.table(fb.u32(0))
    count, hashes = fb.vector(table[0])
    _, names = fb.vector(table[1])
    _, files = fb.vector(table[2])
    assets = {}
    for i in range(count):
        key = fb.u64(hashes + 8*i)
        if key not in wanted:
            continue
        file_row = files + 4*i
        row = fb.table(file_row + fb.u32(file_row))
        pack_number = fb.u64(row[0]) if row[0] else 0
        name = names + 4*pack_number
        name += fb.u32(name)
        pack = index[name + 4:name + 4 + fb.u32(name)].decode('utf-8')
        assets[key] = dict(read_members(archive, pack, library))[key]
        if len(assets) == len(wanted):
            break

    def rows(data):
        table = FlatBuffer(data)
        root = table.table(table.u32(0))
        count, start = table.vector(root[0])
        for i in range(count):
            pos = start + i*4
            yield table.table(pos + table.u32(pos))

    move_data = assets[fnv64(move_path)]
    types = {i: move_data[fields[2]] if len(fields) > 2 and fields[2] else 0
             for i, fields in enumerate(rows(move_data))}
    item_data = assets[fnv64(item_path)]
    items = FlatBuffer(item_data)
    discs = {}
    tm_types = {}
    for fields in rows(item_data):
        item = items.u32(fields[0]) if fields[0] else 0
        if not item or not fields[5] or items.u32(fields[5]) != 6 or not fields[11]:
            continue
        move_type = types.get(items.u32(fields[11]))
        if move_type is None:
            continue
        tm_types[item] = move_type
        if item in textures:
            discs.setdefault(move_type, item)
    neutral_disc = 332 if 332 in textures else None
    aliases = {}
    for item, move_type in tm_types.items():
        art = discs.get(move_type, neutral_disc)
        if item not in textures and art is not None:
            aliases[item] = art
    for item in range(1231, 1251):
        art = 1231 + (item - 1231) // 4 * 4
        if item not in textures and art in textures:
            aliases[item] = art
    # [Matroskin] The second story appearance of the same ring has no separate texture.
    if 2612 not in textures and 2596 in textures:
        aliases[2612] = 2596
    return aliases


def prepare(install, game, dest):
    folder = game/'romfs'/'arc'/'data.trpfs'
    source = folder if folder.is_file() else game/'romfs.bin'
    libdir = install/'zaprompts'/'_internal'
    library = libdir/('ooz.dll' if os.name == 'nt' else 'libooz.so')
    if not source.is_file() or not library.is_file(): return False
    stamp = source.stat()
    marker = dest/'.items-made'
    fingerprint = f'{stamp.st_size}:{stamp.st_mtime_ns}:2'
    alias_file = dest/'.item-aliases'
    if marker.is_file() and marker.read_text() == fingerprint and alias_file.is_file() and (dest/'item_0004.png').is_file():
        return True
    sys.path.insert(0, str(libdir))
    try: from texture2ddecoder import _texture2ddecoder as decoder
    finally: sys.path.pop(0)
    ooz = ctypes.CDLL(str(library))
    ooz.ooz_decompress.argtypes = [ctypes.c_char_p, ctypes.c_size_t, ctypes.c_char_p, ctypes.c_size_t]
    dest.mkdir(parents=True, exist_ok=True)
    made = set()
    with source.open('rb') as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as mapped:
        view = memoryview(mapped)
        pack = view if source == folder else archive_from_image(view)
        try:
            for data in unpack_entries(pack, ooz):
                for name, w, h, bh, tex in textures(data):
                    if w % 4 or h % 4:
                        continue
                    bgra = decoder.decode_bc7(deswizzle(tex, w // 4, h // 4, bh), w, h)
                    (dest/(name+'.png')).write_bytes(png_bgra(w, h, bgra))
                    made.add(int(name[5:]))
            if not made:
                raise ValueError('No game item pictures found')
            aliases = {}
            try:
                index = folder.with_suffix('.trpfd').read_bytes() if source == folder else index_from_image(view)
                aliases = item_art_aliases(index, pack, ooz, made)
            except (OSError, ValueError, IndexError, KeyError, struct.error) as error:
                # [Matroskin] The original item art remains usable if an older game has a different metadata table.
                print(f'Shared game item art unavailable: {error}', flush=True)
        finally:
            if pack is not view:
                pack.release()
            view.release()
    alias_file.write_text(''.join(f'{item} {art}\n' for item, art in sorted(aliases.items())), encoding='ascii')
    marker.write_text(fingerprint)
    return True

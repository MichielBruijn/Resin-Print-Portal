"""Extract the slicer's preview image from .ctb / .goo files as PNG."""
import os
import struct
import threading
import zlib
from array import array

import goo_file

_cache = {}  # path -> (mtime, png bytes or None)


def _png(w, h, rgb):
    raw = b''.join(b'\0' + rgb[y * w * 3:(y + 1) * w * 3] for y in range(h))

    def chunk(t, d):
        return struct.pack('>I', len(d)) + t + d + struct.pack('>I', zlib.crc32(t + d))
    return (b'\x89PNG\r\n\x1a\n'
            + chunk(b'IHDR', struct.pack('>IIBBBBB', w, h, 8, 2, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress(raw, 6)) + chunk(b'IEND', b''))


def _ctb_rle15(data, w, h):
    """ChituBox preview RLE: 16-bit RGB555 dots, bit 0x20 = repeat count follows."""
    px = bytearray()
    i, n = 0, w * h * 3
    while i + 1 < len(data) and len(px) < n:
        dot = struct.unpack_from('<H', data, i)[0]
        i += 2
        rgb = bytes((((dot >> 11) & 0x1F) << 3, ((dot >> 6) & 0x1F) << 3, (dot & 0x1F) << 3))
        rep = 1
        if dot & 0x20 and i + 1 < len(data):
            run = struct.unpack_from('<H', data, i)[0]
            i += 2
            if run & 0x7000 == 0x3000:
                rep += run & 0xFFF
        px += rgb * rep
    return bytes(px[:n]).ljust(n, b'\0')


def _ctb_preview(path):
    # Preview headers (width, height, data offset, data length) are not encrypted,
    # even in encrypted CTB files; find them near the start and take the largest.
    with open(path, 'rb') as f:
        head = f.read(256 * 1024)
        size = os.fstat(f.fileno()).st_size
        best = None
        for off in range(0, len(head) - 16, 4):
            w, h, io, il = struct.unpack_from('<4I', head, off)
            if (50 <= w <= 2000 and 50 <= h <= 2000 and io in (off + 16, off + 32)
                    and 0 < il <= 8 * w * h and io + il <= size):
                if best is None or w * h > best[0] * best[1]:
                    best = (w, h, io, il)
        if best is None:
            return None
        w, h, io, il = best
        f.seek(io)
        return _png(w, h, _ctb_rle15(f.read(il), w, h))


def _goo_preview(path):
    with open(path, 'rb') as f:
        hdr = f.read(256 * 1024)
    names = [n for n, _ in goo_file.HDR]
    fmt = goo_file._fmt(goo_file.HDR[:names.index('big_preview') + 1])
    big = struct.unpack_from(fmt, hdr, 0)[-1]
    if not any(big):
        return None
    rgb = bytearray()
    for (v,) in struct.iter_unpack('>H', big):  # RGB565, big-endian
        rgb += bytes((((v >> 11) & 0x1F) << 3, ((v >> 5) & 0x3F) << 2, (v & 0x1F) << 3))
    return _png(290, 290, bytes(rgb))


def preview_png(path):
    """PNG bytes of the file's preview, or None. Cached per file version."""
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return None
    hit = _cache.get(path)
    if hit and hit[0] == mtime:
        return hit[1]
    try:
        ext = path.lower().rsplit('.', 1)[-1]
        png = _ctb_preview(path) if ext == 'ctb' else _goo_preview(path) if ext == 'goo' else None
    except Exception as e:
        print(f"Preview failed for {path}: {e}", flush=True)
        png = None
    _cache[path] = (mtime, png)
    return png


# ChituBox encrypts the settings block of newer CTB files (key/IV as published by UVtools)
_CTB_KEY = bytes.fromhex('D05B8E3371DE3D1AE54F22DDDF5BFD94AB5D643A9D7EBFAF4203F310D8522AEA')
_CTB_IV = bytes.fromhex('0F010A05050B060708060A0C0C0D090F')
_info_cache = {}  # path -> (mtime, info or None)


def _aes(data):
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    dec = Cipher(algorithms.AES(_CTB_KEY), modes.CBC(_CTB_IV)).decryptor()
    return dec.update(data) + dec.finalize()


def _ctb_info(path):
    with open(path, 'rb') as f:
        head = f.read(4096)
        magic = struct.unpack_from('<I', head, 0)[0]
        if magic == 0x12FD0107:  # encrypted
            size, off = struct.unpack_from('<2I', head, 4)
            f.seek(off)
            s = _aes(f.read(size))
            lh = struct.unpack_from('<f', s, 0x24)[0]
            count = struct.unpack_from('<I', s, 0x40)[0]
        elif magic in (0x12FD0019, 0x12FD0086):
            lh = struct.unpack_from('<f', head, 0x20)[0]
            count = struct.unpack_from('<I', head, 0x44)[0]
        else:
            return None
    return lh, count


def _goo_info(path):
    fmt = goo_file._fmt(goo_file.HDR)
    with open(path, 'rb') as f:
        hdr = dict(zip([n for n, _ in goo_file.HDR],
                       struct.unpack_from(fmt, f.read(struct.calcsize(fmt)))))
    return hdr['layer_height'], hdr['layer_count']


def file_info(path):
    """{'layers', 'layer_height', 'height'} (mm) from the file header, or None."""
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return None
    hit = _info_cache.get(path)
    if hit and hit[0] == mtime:
        return hit[1]
    info = None
    try:
        ext = path.lower().rsplit('.', 1)[-1]
        r = _ctb_info(path) if ext == 'ctb' else _goo_info(path) if ext == 'goo' else None
        if r and 0.001 <= r[0] <= 1 and 0 < r[1] <= 200000:
            lh, count = round(r[0], 4), r[1]
            info = {'layers': count, 'layer_height': lh, 'height': round(lh * count, 2)}
    except Exception as e:
        print(f"File info failed for {path}: {e}", flush=True)
    _info_cache[path] = (mtime, info)
    return info


# --- Top view: per pixel the highest layer that exposes it ----------------------
_map_cache = {}  # path -> (mtime, (w, h, layers, tops) or None)
_map_busy = set()


def _ctb_runs(d):
    """ChituBox layer RLE: 7-bit value, high bit = run length follows (1-4 bytes)."""
    i, n = 0, len(d)
    while i < n:
        c = d[i]
        i += 1
        if not c & 0x80:
            yield c, 1
            continue
        s = d[i]
        i += 1
        if not s & 0x80:
            cnt = s
        elif s & 0xC0 == 0x80:
            cnt, i = (s & 0x3F) << 8 | d[i], i + 1
        elif s & 0xE0 == 0xC0:
            cnt, i = (s & 0x1F) << 16 | d[i] << 8 | d[i + 1], i + 2
        elif s & 0xF0 == 0xE0:
            cnt, i = (s & 0x0F) << 24 | d[i] << 16 | d[i + 1] << 8 | d[i + 2], i + 3
        else:
            raise ValueError('bad CTB RLE')
        yield c & 0x7F, cnt


def _ctb_layers(buf):
    """Encrypted CTB (CHITUBOX 2.x): width, height, run iterators per layer (as UVtools)."""
    if struct.unpack_from('<I', buf, 0)[0] != 0x12FD0107:
        raise ValueError('only encrypted CTB is supported')
    size, off = struct.unpack_from('<2I', buf, 4)
    s = _aes(buf[off:off + size])
    ptrs = struct.unpack_from('<I', s, 8)[0]
    w, h, count = struct.unpack_from('<3I', s, 0x38)
    init = (struct.unpack_from('<I', s, 0x80)[0] * 0x2D83CDAC + 0xD8A83423) & 0xFFFFFFFF

    def layer(i):
        lo, page = struct.unpack_from('<2I', buf, ptrs + 16 * i)
        doff, dpage, dlen, _, eoff, elen = struct.unpack_from('<6I', buf, (page << 32 | lo) + 16)
        start = dpage << 32 | doff
        d = bytearray(buf[start:start + dlen])
        if elen:
            d[eoff:eoff + elen] = _aes(bytes(d[eoff:eoff + elen]))
        if init != 0xD8A83423:  # LayerXorKey set: XOR with a per-layer 32-bit key stream
            key = ((i * 0x1E1530CD + 0xEC3D47CD) * init) & 0xFFFFFFFF
            # shortcut: array('I') is native-endian, fine on x86/ARM hosts
            ks = array('I', ((key + j * init) & 0xFFFFFFFF for j in range((dlen + 3) // 4)))
            d =(int.from_bytes(d, 'little') ^ int.from_bytes(ks.tobytes()[:dlen], 'little')).to_bytes(dlen, 'little')
        return _ctb_runs(d)
    return w, h, (layer(i) for i in range(count))


def _goo_layers(buf):
    hdr, layers = goo_file.parse(buf)
    return hdr['res_x'], hdr['res_y'], (goo_file.runs(l['data']) for l in layers)


def _build_map(path):
    with open(path, 'rb') as f:
        buf = f.read()
    w, h, layers = (_ctb_layers if path.lower().endswith('.ctb') else _goo_layers)(buf)
    sc = -(-w // 600)  # ~600 px wide
    cw, ch = -(-w // sc), -(-h // sc)
    tops = array('I', bytes(4 * cw * ch))
    n = 0
    for n, runs in enumerate(layers, 1):
        pos = 0
        for val, cnt in runs:
            if val:
                p, end = pos, pos + cnt
                while p < end:  # a run can wrap over several rows
                    y, x0 = divmod(p, w)
                    x1 = min(w, x0 + end - p)
                    row, c0, c1 = y // sc * cw, x0 // sc, (x1 - 1) // sc + 1
                    tops[row + c0:row + c1] = array('I', [n]) * (c1 - c0)
                    p += x1 - x0
            pos += cnt
        if pos != w * h:
            raise ValueError(f'layer {n}: {pos} pixels, expected {w * h}')
    # The LCD image is mirrored relative to the slicer view
    flipped = array('I')
    for y in range(ch):
        flipped += tops[y * cw:(y + 1) * cw][::-1]
    return cw, ch, n, flipped


def _build_bg(path, mtime):
    try:
        m = _build_map(path)
    except Exception as e:
        print(f"Top view failed for {path}: {e}", flush=True)
        m = None
    _map_cache[path] = (mtime, m)
    _map_busy.discard(path)


def progress_png(path, layer):
    """Top view PNG: parts finished at `layer` green, the rest grey (lighter = higher).
    None while it is still being built (in the background) or if the file is unsupported."""
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return None
    hit = _map_cache.get(path)
    if not hit or hit[0] != mtime:
        if path not in _map_busy:
            _map_busy.add(path)
            threading.Thread(target=_build_bg, args=(path, mtime), daemon=True).start()
        return None
    if hit[1] is None:
        return None
    w, h, n, tops = hit[1]
    lut = [b'\0\0\0'] + [bytes((40, 100 + 155 * v // n, 60)) if v < layer else bytes([80 + 150 * v // n] * 3)
                         for v in range(1, n + 1)]
    return _png(w, h, b''.join(map(lut.__getitem__, tops)))

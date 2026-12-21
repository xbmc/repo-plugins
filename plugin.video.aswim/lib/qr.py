"""QR codes as PNG files, with no image library: lib/qrcodegen.py (Project
Nayuki, MIT) builds the matrix; the PNG is written by hand (zlib + struct)."""

import struct
import zlib

from lib.qrcodegen import QrCode


def _chunk(kind, data):
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)


def _write(path, side, rows):
    """An 8-bit greyscale PNG; rows are filter byte + pixels."""
    data = (b"\x89PNG\r\n\x1a\n"
            + _chunk(b"IHDR", struct.pack(">IIBBBBB", side, side, 8, 0, 0, 0, 0))
            + _chunk(b"IDAT", zlib.compress(b"".join(rows), 9))
            + _chunk(b"IEND", b""))
    with open(path, "wb") as f:
        f.write(data)
    return path


def solid(path, grey=0, side=8):
    """A small one-colour square (a backdrop the window stretches)."""
    return _write(path, side, [b"\x00" + bytes([grey]) * side] * side)


def png(text, path, scale=10, border=4):
    qr = QrCode.encode_text(text, QrCode.Ecc.LOW)
    n = qr.get_size()
    side = (n + 2 * border) * scale
    rows = []
    for y in range(side):
        my = y // scale - border
        line = bytearray(b"\x00")
        for x in range(side):
            mx = x // scale - border
            line.append(0 if (0 <= mx < n and 0 <= my < n and qr.get_module(mx, my)) else 255)
        rows.append(bytes(line))
    return _write(path, side, rows)

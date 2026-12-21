"""Framebuffer helpers: image sizes and change detection."""

from __future__ import annotations

import struct


def png_size(data: bytes) -> tuple[int, int]:
    if data[:8] != b"\x89PNG\r\n\x1a\n" or data[12:16] != b"IHDR":
        raise ValueError("not a PNG")
    w, h = struct.unpack(">II", data[16:24])
    return w, h


def parse_ppm(data: bytes) -> tuple[int, int, bytes]:
    """Parse a binary P6 PPM as written by QEMU screendump → (width, height, rgb pixels)."""
    tokens: list[bytes] = []
    pos = 0
    while len(tokens) < 4:
        while data[pos:pos + 1].isspace():
            pos += 1
        if data[pos:pos + 1] == b"#":
            pos = data.index(b"\n", pos) + 1
            continue
        end = pos
        while not data[end:end + 1].isspace():
            end += 1
        tokens.append(data[pos:end])
        pos = end
    if tokens[0] != b"P6":
        raise ValueError("not a P6 PPM")
    w, h = int(tokens[1]), int(tokens[2])
    return w, h, data[pos + 1:]


def changed_rows(a: tuple[int, int, bytes], b: tuple[int, int, bytes]) -> float:
    """Fraction of pixel rows that differ between two frames (1.0 if the size changed)."""
    (wa, ha, pa), (wb, hb, pb) = a, b
    if (wa, ha) != (wb, hb) or ha == 0:
        return 1.0
    stride = wa * 3
    diff = sum(1 for r in range(ha) if pa[r * stride:(r + 1) * stride] != pb[r * stride:(r + 1) * stride])
    return diff / ha

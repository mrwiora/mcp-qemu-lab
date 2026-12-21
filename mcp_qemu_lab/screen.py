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


def content_stats(frame: tuple[int, int, bytes], step: int = 4) -> dict:
    """How much is on screen: fraction of sampled pixels that differ from the dominant colour.

    A black screen, a single-colour fill or a text console showing only a cursor give ~0.
    """
    from collections import Counter

    w, h, px = frame
    stride = w * 3
    samples = Counter()
    for y in range(0, h, step):
        row = px[y * stride:(y + 1) * stride]
        samples.update(row[x:x + 3] for x in range(0, len(row) - 2, 3 * step))
    total = sum(samples.values())
    if not total:
        return {"content_ratio": 0.0, "black": True}
    bg, count = samples.most_common(1)[0]
    ratio = 1 - count / total
    return {"content_ratio": round(ratio, 4), "black": ratio < 0.005 and max(bg) < 24}


def changed_ratio(a: tuple[int, int, bytes], b: tuple[int, int, bytes], block: int = 8,
                  ignore: list[tuple[int, int, int, int]] | tuple = ()) -> float:
    """Fraction of block×1-pixel cells that differ between two frames (1.0 if the size changed).

    `ignore` holds (x, y, w, h) rectangles that are not compared (clocks, spinners, cursors).
    """
    (wa, ha, pa), (wb, hb, pb) = a, b
    if (wa, ha) != (wb, hb) or ha == 0:
        return 1.0
    stride, step = wa * 3, block * 3
    cols = (wa + block - 1) // block

    rects = [(range(max(0, ry), min(ha, ry + rh)),
              set(range(max(0, rx // block), min(cols, (rx + rw - 1) // block + 1))))
             for rx, ry, rw, rh in ignore]
    total = changed = 0
    for y in range(ha):
        row_a, row_b = pa[y * stride:(y + 1) * stride], pb[y * stride:(y + 1) * stride]
        skip = set().union(*(c for r, c in rects if y in r)) if rects else None
        cells = [c for c in range(cols) if c not in skip] if skip else None
        total += cols if cells is None else len(cells)
        if row_a == row_b:
            continue
        for c in (range(cols) if cells is None else cells):
            if row_a[c * step:(c + 1) * step] != row_b[c * step:(c + 1) * step]:
                changed += 1
    return changed / total if total else 0.0

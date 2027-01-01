#!/usr/bin/env python3
"""Generate the 1024px app icon with only the Python standard library."""
from __future__ import annotations

import struct
import sys
import zlib
from pathlib import Path

SIZE = 1024


def clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return max(low, min(high, value))


def mix(a: tuple[int, int, int], b: tuple[int, int, int], t: float) -> tuple[int, int, int]:
    t = clamp(t)
    return (
        int(a[0] + (b[0] - a[0]) * t),
        int(a[1] + (b[1] - a[1]) * t),
        int(a[2] + (b[2] - a[2]) * t),
    )


def in_rounded_rect(
    x: float, y: float, x0: float, y0: float, x1: float, y1: float, radius: float
) -> bool:
    if x < x0 or x > x1 or y < y0 or y > y1:
        return False
    cx = min(max(x, x0 + radius), x1 - radius)
    cy = min(max(y, y0 + radius), y1 - radius)
    dx = x - cx
    dy = y - cy
    return dx * dx + dy * dy <= radius * radius


def in_card(x: float, y: float) -> bool:
    x0, y0, x1, y1 = 300.0, 205.0, 724.0, 819.0
    if x < x0 or x > x1 or y < y0 or y > y1:
        return False
    cut = 112.0
    if x > x1 - cut and y < y0 + (x - (x1 - cut)):
        return False
    r = 42.0
    if x < x0 + r and y > y1 - r:
        return (x - (x0 + r)) ** 2 + (y - (y1 - r)) ** 2 <= r * r
    if x > x1 - r and y > y1 - r:
        return (x - (x1 - r)) ** 2 + (y - (y1 - r)) ** 2 <= r * r
    if x < x0 + r and y < y0 + r:
        return (x - (x0 + r)) ** 2 + (y - (y0 + r)) ** 2 <= r * r
    return True


def in_triangle(x: float, y: float, a, b, c) -> bool:
    def sign(p1, p2, p3):
        return (p1[0] - p3[0]) * (p2[1] - p3[1]) - (p2[0] - p3[0]) * (p1[1] - p3[1])

    d1 = sign((x, y), a, b)
    d2 = sign((x, y), b, c)
    d3 = sign((x, y), c, a)
    has_neg = d1 < 0 or d2 < 0 or d3 < 0
    has_pos = d1 > 0 or d2 > 0 or d3 > 0
    return not (has_neg and has_pos)


def blend(base: tuple[int, int, int, int], color: tuple[int, int, int], alpha: float) -> tuple[int, int, int, int]:
    br, bg, bb, ba = base
    cr, cg, cb = color
    return (
        int(br * (1 - alpha) + cr * alpha),
        int(bg * (1 - alpha) + cg * alpha),
        int(bb * (1 - alpha) + cb * alpha),
        max(ba, int(255 * alpha)),
    )


def icon_pixel(x: float, y: float) -> tuple[int, int, int, int]:
    # Background rounded square with a vertical ocean-blue gradient.
    if not in_rounded_rect(x, y, 52, 52, 972, 972, 220):
        return (0, 0, 0, 0)
    top = (10, 30, 52)
    bottom = (12, 111, 126)
    color = mix(top, bottom, (y - 52) / 920)

    # Soft offset shadow behind the SD card.
    if in_card(x - 16, y - 26):
        rgba = (color[0], color[1], color[2], 255)
        rgba = blend(rgba, (0, 0, 0), 0.28)
        color = (rgba[0], rgba[1], rgba[2])

    # SD card body.
    if in_card(x, y):
        color = (245, 249, 252)

    # Gold contact pads near the card's top edge.
    for index in range(4):
        x0 = 337 + index * 37
        if in_rounded_rect(x, y, x0, 242, x0 + 25, 320, 8):
            color = (245, 196, 81)

    # Dark label panel.
    if in_rounded_rect(x, y, 346, 384, 678, 770, 30):
        color = mix((17, 40, 64), (11, 65, 82), (y - 384) / 386)

    # Teal play mark for video.
    if in_triangle(x, y, (466, 500), (466, 654), (606, 577)):
        color = (45, 212, 191)

    return (color[0], color[1], color[2], 255)


def render_samples() -> list[list[tuple[int, int, int, int]]]:
    offsets = (0.25, 0.75)
    rows: list[list[tuple[int, int, int, int]]] = []
    for py in range(SIZE):
        row = []
        for px in range(SIZE):
            r = g = b = a = 0
            for oy in offsets:
                for ox in offsets:
                    sr, sg, sb, sa = icon_pixel(px + ox, py + oy)
                    r += sr * sa
                    g += sg * sa
                    b += sb * sa
                    a += sa
            if a == 0:
                row.append((0, 0, 0, 0))
            else:
                row.append((r // a, g // a, b // a, a // 4))
        rows.append(row)
    return rows


def png_chunk(kind: bytes, payload: bytes) -> bytes:
    return (
        struct.pack(">I", len(payload))
        + kind
        + payload
        + struct.pack(">I", zlib.crc32(kind + payload) & 0xFFFFFFFF)
    )


def write_png(path: Path, pixels: list[list[tuple[int, int, int, int]]]) -> None:
    raw = bytearray()
    for row in pixels:
        raw.append(0)
        for r, g, b, a in row:
            raw.extend((r, g, b, a))
    header = struct.pack(">IIBBBBB", SIZE, SIZE, 8, 6, 0, 0, 0)
    png = b"\x89PNG\r\n\x1a\n"
    png += png_chunk(b"IHDR", header)
    png += png_chunk(b"IDAT", zlib.compress(bytes(raw), 9))
    png += png_chunk(b"IEND", b"")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(png)


def main() -> int:
    output = Path(sys.argv[1] if len(sys.argv) > 1 else "build/AppIcon.png")
    write_png(output, render_samples())
    print(f"Wrote {output} ({output.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

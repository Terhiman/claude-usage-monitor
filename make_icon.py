"""Generates icon.ico (Windows) and icon.png (macOS/Linux), a usage gauge,
with no third-party packages.
Run:  python make_icon.py
"""
import math
import struct
import zlib
from pathlib import Path

BG = (30, 31, 34)
TRACK = (70, 72, 78)
ORANGE = (217, 119, 87)
WHITE = (240, 240, 240)

CX, CY = 0.5, 0.57          # gauge centre (y grows downward)
R_MID, THICK = 0.30, 0.10   # arc radius and thickness
A_START, A_END = 210, -30   # arc sweep, degrees (maths convention)
FILL = 0.68                 # how much of the gauge is "used"
A_NEEDLE = A_START - FILL * (A_START - A_END)


def in_round_rect(x, y, r=0.2, m=0.03):
    lo, hi = m + r, 1 - m - r
    dx = max(lo - x, 0, x - hi)
    dy = max(lo - y, 0, y - hi)
    return (m <= x <= 1 - m and m <= y <= 1 - m) and dx * dx + dy * dy <= r * r


def angle_of(x, y):
    a = math.degrees(math.atan2(CY - y, x - CX))
    return a if a >= -90 else a + 360   # range [-90, 270)


def seg_dist(px, py, ax, ay, bx, by):
    vx, vy = bx - ax, by - ay
    t = max(0, min(1, ((px - ax) * vx + (py - ay) * vy) / (vx * vx + vy * vy)))
    return math.hypot(px - ax - t * vx, py - ay - t * vy)


NX = CX + 0.26 * math.cos(math.radians(A_NEEDLE))
NY = CY - 0.26 * math.sin(math.radians(A_NEEDLE))


def colour_at(x, y):
    if not in_round_rect(x, y):
        return None
    d = math.hypot(x - CX, y - CY)
    if d <= 0.065:
        return WHITE
    if seg_dist(x, y, CX, CY, NX, NY) <= 0.028:
        return WHITE
    if abs(d - R_MID) <= THICK / 2:
        a = angle_of(x, y)
        if A_END <= a <= A_START:
            return ORANGE if a >= A_NEEDLE else TRACK
    return BG


def render(size, ss=4):
    rows = []
    for py in range(size):
        row = bytearray()
        for px in range(size):
            r = g = b = a = 0
            for sy in range(ss):
                for sx in range(ss):
                    c = colour_at((px + (sx + 0.5) / ss) / size, (py + (sy + 0.5) / ss) / size)
                    if c:
                        r += c[0]; g += c[1]; b += c[2]; a += 1
            n = ss * ss
            row += bytes((r // a, g // a, b // a, 255 * a // n) if a else (0, 0, 0, 0))
        rows.append(row)
    return rows


def png(size, rows):
    raw = b"".join(b"\x00" + bytes(r) for r in rows)

    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))

    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


def main():
    sizes = [256, 64, 48, 32, 24, 16]
    images = [png(s, render(s)) for s in sizes]
    header = struct.pack("<HHH", 0, 1, len(sizes))
    offset = 6 + 16 * len(sizes)
    entries = b""
    for s, img in zip(sizes, images):
        entries += struct.pack("<BBBBHHII", s % 256, s % 256, 0, 0, 1, 32, len(img), offset)
        offset += len(img)
    out = Path(__file__).with_name("icon.ico")
    out.write_bytes(header + entries + b"".join(images))
    Path(__file__).with_name("icon.png").write_bytes(images[0])   # macOS / Linux
    print("wrote", out, "and icon.png")


if __name__ == "__main__":
    main()

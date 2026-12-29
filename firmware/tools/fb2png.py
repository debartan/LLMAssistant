"""Convert a 1-bpp frame dump (PBM P4 or raw rows) into a PNG for review.

Usage: python fb2png.py <in.pbm> <out.png> [--scale N]

PNG is written with the standard library only (zlib + struct), white pixels
on black like the device, scaled up with nearest-neighbour so the pixels
are visible.
"""
import struct
import sys
import zlib


def read_pbm(path):
    data = open(path, "rb").read()
    assert data[:2] == b"P4", "expected a binary PBM (P4)"
    pos = 2
    tokens = []
    while len(tokens) < 2:
        while data[pos : pos + 1].isspace():
            pos += 1
        if data[pos : pos + 1] == b"#":
            while data[pos : pos + 1] not in (b"\n", b""):
                pos += 1
            continue
        start = pos
        while not data[pos : pos + 1].isspace():
            pos += 1
        tokens.append(int(data[start:pos]))
    pos += 1
    w, h = tokens
    rowbytes = (w + 7) // 8
    rows = []
    for y in range(h):
        row = data[pos + y * rowbytes : pos + (y + 1) * rowbytes]
        rows.append([(row[x >> 3] >> (7 - (x & 7))) & 1 for x in range(w)])
    return w, h, rows


def write_png(path, w, h, rows, scale):
    raw = bytearray()
    for y in range(h):
        line = bytearray()
        for x in range(w):
            v = 255 if rows[y][x] else 0
            line.extend([v] * scale)
        for _ in range(scale):
            raw.append(0)
            raw.extend(line)

    def chunk(tag, body):
        c = struct.pack(">I", len(body)) + tag + body
        return c + struct.pack(">I", zlib.crc32(tag + body) & 0xFFFFFFFF)

    png = b"\x89PNG\r\n\x1a\n"
    png += chunk(b"IHDR", struct.pack(">IIBBBBB", w * scale, h * scale, 8, 0, 0, 0, 0))
    png += chunk(b"IDAT", zlib.compress(bytes(raw), 9))
    png += chunk(b"IEND", b"")
    open(path, "wb").write(png)


def main():
    args = sys.argv[1:]
    scale = 2
    if "--scale" in args:
        i = args.index("--scale")
        scale = int(args[i + 1])
        del args[i : i + 2]
    w, h, rows = read_pbm(args[0])
    write_png(args[1], w, h, rows, scale)
    print(f"{args[1]}: {w}x{h} at {scale}x")


if __name__ == "__main__":
    main()

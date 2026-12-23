# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Render a traffic light (only one lamp lit) to out/light.png, with the standard library only."""
import os
import struct
import zlib

LAMPS = [(32, 24, (90, 20, 20)), (32, 64, (90, 80, 10)), (32, 104, (30, 220, 60))]  # the bottom one is lit


def pixel(x: int, y: int) -> tuple[int, int, int]:
    for cx, cy, color in LAMPS:
        if (x - cx) ** 2 + (y - cy) ** 2 <= 15 ** 2:
            return color
    return (40, 40, 40) if 8 <= x < 56 else (255, 255, 255)


def png(width: int, height: int) -> bytes:
    rows = b"".join(b"\x00" + b"".join(bytes(pixel(x, y)) for x in range(width)) for y in range(height))

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


if __name__ == "__main__":
    os.makedirs("out", exist_ok=True)
    with open("out/light.png", "wb") as out:
        out.write(png(64, 128))
    print("wrote out/light.png")

#!/usr/bin/env python3
"""Anteprima degli effetti: striscia x tempo in un PNG (strumento di sviluppo).

  python3 tools/render_png.py brano.mp3 Fuoco out.png [--mirror] [--seconds 12] [--scale 6]

Ogni riga = un fotogramma (40 ms), da sinistra a destra i LED.
"""
import argparse
import os
import struct
import subprocess
import sys
import zlib

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from wledbridge.dsp import SR, Analyzer  # noqa: E402
from wledbridge import effects           # noqa: E402

FPS = 25
HOP = SR // FPS


def decode(path, sr=SR):
    cmd = ["ffmpeg", "-nostdin", "-loglevel", "error", "-i", path, "-vn", "-ac", "1",
           "-ar", str(sr), "-f", "s16le", "-"]
    raw = subprocess.run(cmd, stdout=subprocess.PIPE, check=True).stdout
    return [struct.unpack_from("<h", raw, i)[0] for i in range(0, len(raw) - 1, 2)]


def png_write(path, rows, w):
    h = len(rows)
    raw = b"".join(b"\x00" + bytes(v for px in row for v in px) for row in rows)
    def chunk(tag, data):
        c = tag + data
        return struct.pack(">I", len(data)) + c + struct.pack(">I", zlib.crc32(c) & 0xffffffff)
    with open(path, "wb") as f:
        f.write(b"\x89PNG\r\n\x1a\n")
        f.write(chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)))
        f.write(chunk(b"IDAT", zlib.compress(raw, 6)))
        f.write(chunk(b"IEND", b""))


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("file")
    ap.add_argument("effect", choices=effects.EFFECT_NAMES)
    ap.add_argument("out")
    ap.add_argument("--mirror", action="store_true")
    ap.add_argument("--leds", type=int, default=31)
    ap.add_argument("--seconds", type=float, default=12.0)
    ap.add_argument("--skip", type=float, default=0.0, help="secondi da saltare")
    ap.add_argument("--scale", type=int, default=6, help="pixel per LED")
    args = ap.parse_args(argv)
    samples = decode(args.file)
    start = int(args.skip * SR)
    frames = []
    an = Analyzer(hop=HOP, fps=FPS)
    eff = effects.make_effect(args.effect)
    n_axis = (args.leds // 2 + 1) if args.mirror else args.leds
    eff.prepare(n_axis)
    pos = start
    while pos + HOP <= len(samples) and len(frames) < args.seconds * FPS:
        fx = an.process(samples[pos:pos + HOP])
        axis = eff.render(fx, 1.0 / FPS)
        frames.append(effects.to_strip(axis, args.leds, args.mirror))
        pos += HOP
    rows = []
    for fr in frames:
        row = []
        for r, g, b in fr:
            row.extend([(r, g, b)] * args.scale)
        rows.append(row)
    png_write(args.out, rows, args.leds * args.scale)
    print("%s: %d fotogrammi -> %s" % (args.effect, len(frames), args.out))
    return 0


if __name__ == "__main__":
    sys.exit(main())

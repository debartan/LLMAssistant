"""Regenerate firmware/host/tests/vectors/adpcm_vectors.txt from the brain's
reference IMA ADPCM codec, so the firmware codec is tested bit for bit
against what the brain produces and expects.

Run from the repository root with the brain venv active:
    python firmware/tools/gen_adpcm_vectors.py

Each non-comment line is: name pcm_hex encoded_hex decoded_hex. The encoder
state carries across the lines in file order, like a capture stream.
"""
import math
import os
import random
import struct
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "brain"))

from pocket_brain.protocol.audio import AdpcmEncoder, adpcm_decode_block  # noqa: E402

OUT = os.path.join(ROOT, "firmware", "host", "tests", "vectors", "adpcm_vectors.txt")


def pcm(samples):
    return struct.pack(f"<{len(samples)}h", *samples)


def main():
    rng = random.Random(7)
    cases = [
        ("silence", [0] * 320),
        ("sine440", [int(8000 * math.sin(2 * math.pi * 440 * i / 16000)) for i in range(320)]),
        ("ramp", [max(-32768, min(32767, -40000 + i * 250)) for i in range(320)]),
        ("noise", [rng.randint(-20000, 20000) for _ in range(320)]),
        ("odd7", [100, -200, 300, -400, 500, -600, 700]),
    ]
    lines = ["# name pcm_hex encoded_hex decoded_hex (encoder state continues across the cases in this order)"]
    enc = AdpcmEncoder()
    for name, samples in cases:
        raw = pcm(samples)
        out = enc.encode_block(raw)
        dec = adpcm_decode_block(out)
        lines.append(f"{name} {raw.hex()} {out.hex()} {dec.hex()}")
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, "w", newline="\n") as f:
        f.write("\n".join(lines) + "\n")
    print(f"wrote {len(cases)} vectors to {OUT}")


if __name__ == "__main__":
    main()

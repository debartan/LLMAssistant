"""Write pocket_brain/protocol/vectors/ble_framing.json from the framing code.

    python tools/gen_ble_vectors.py

A test fails when the committed file differs from what this produces, so run
it after changing the framing (which also means a protocol change)."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pocket_brain.transport.ble_framing import dump_vectors  # noqa: E402

OUT = Path(__file__).resolve().parents[1] / "pocket_brain" / "protocol" / "vectors" / "ble_framing.json"


def main() -> int:
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(dump_vectors(), encoding="utf-8", newline="\n")
    print(f"wrote {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

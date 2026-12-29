#!/usr/bin/env python3
"""make.fun sandbox entrypoint: copy the bind receipt byte for byte to /output.

Deterministic: no timestamps, no randomness, no network. Python 3.13 stdlib only.
"""

from __future__ import annotations

from pathlib import Path
import sys

SRC = Path("/bot/PREDICTED.json")
DST_DIR = Path("/output")
DST = DST_DIR / "PREDICTED.json"


def main() -> int:
    if not SRC.is_file():
        print(f"missing {SRC}", file=sys.stderr)
        return 1
    DST_DIR.mkdir(parents=True, exist_ok=True)
    DST.write_bytes(SRC.read_bytes())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

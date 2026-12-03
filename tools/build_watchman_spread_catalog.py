"""Reproducible OFFLINE catalogue of every wide-space identity meeting the floor.

Run using requirements-release.txt. No HID imports or commands.
The eight classes depend on the masked first address byte, not on any user's
devices, USB topology or RF environment. Store IDs only, in the planner's
original ranked order; the runtime independently regenerates their channels.
"""
from __future__ import annotations

import argparse
import hashlib
from pathlib import Path

import numpy as np

import watchman_spread_plan as spread


def build(output: Path) -> str:
    entries = {}
    for first in spread.CATALOG_CLASSES:
        print(f"Enumerating address class {first:02X}", flush=True)
        found = spread._ranked(
            spread._enumerate(first, spread.wide_uppers(), spread.FLOOR_MHZ), spread.FLOOR_MHZ)
        entries[f"first_{first:02x}"] = (
            (found["upper"] << np.uint32(10)) | found["index"].astype(np.uint32)).astype("<u4")
        print(f"  {len(found['upper'])} identities", flush=True)
    output.parent.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(output, **entries)
    digest = hashlib.sha256(output.read_bytes()).hexdigest()
    print(f"SHA256 {digest}; {output.stat().st_size} bytes", flush=True)
    return digest


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    build(args.output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

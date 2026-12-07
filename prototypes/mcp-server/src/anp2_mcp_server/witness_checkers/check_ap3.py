#!/usr/bin/env python3
"""Check a JSON object {"colors": [...]} for monochromatic 3-term progressions."""

import argparse
import json
import sys


MAX_N = 8192
MAX_BYTES = 64 * 1024


def check_coloring(colors, r=13):
    if type(r) is not int or not 1 <= r <= 13:
        raise ValueError("Expected 1 to 13 colors.")
    if type(colors) is not list or not 1 <= len(colors) <= MAX_N:
        raise ValueError(f"Expected a colors array of 1 to {MAX_N} entries.")
    masks = [0] * r
    for i, color in enumerate(colors):
        if type(color) is not int or not 0 <= color < r:
            raise ValueError(f"Each color must be an integer from 0 through {r - 1}.")
        masks[color] |= 1 << i
    for mask in masks:
        for step in range(1, (len(colors) + 1) // 2):
            starts = mask & (mask >> step) & (mask >> (2 * step))
            if starts:
                start = (starts & -starts).bit_length()
                raise ValueError(f"Monochromatic progression at {start}, {start + step}, {start + 2 * step}.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--colors", type=int, default=13, help="number of colors for a control instance")
    args = parser.parse_args()
    try:
        raw = sys.stdin.buffer.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise ValueError("Input exceeds 64 KiB.")
        pairs = json.loads(raw.decode("utf-8"), object_pairs_hook=tuple)
        if type(pairs) is not tuple or len(pairs) != 1 or pairs[0][0] != "colors":
            raise ValueError("Expected a JSON object with one colors key.")
        colors = pairs[0][1]
        check_coloring(colors, args.colors)
    except (ValueError, RecursionError) as error:
        print(f"REJECTED: {error}", file=sys.stderr)
        return 1
    print(f"VERIFIED: W({args.colors},3) >= {len(colors) + 1}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

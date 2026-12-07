#!/usr/bin/env python3
"""Check a bounded Sidon partition read from standard input as JSON."""

import argparse
import json
import sys
from itertools import combinations_with_replacement


MAX_BYTES = 16 * 1024


def check_partition(n, k, parts):
    if type(parts) is not list or not 1 <= len(parts) <= k:
        raise ValueError("expected between 1 and k classes")

    covered = set()
    for part in parts:
        if type(part) is not list or not part:
            raise ValueError("each class must be a nonempty list")
        for point in part:
            if type(point) is not int or not 1 <= point <= n:
                raise ValueError("point must be an integer in [1, n]")
            if point in covered:
                raise ValueError(f"point {point} occurs more than once")
            covered.add(point)

        sums = set()
        for left, right in combinations_with_replacement(part, 2):
            total = left + right
            if total in sums:
                raise ValueError(f"repeated pair sum {total}")
            sums.add(total)

    if len(covered) != n:
        raise ValueError("partition does not cover [1, n]")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("n", type=int, choices=range(1, 87), metavar="N")
    parser.add_argument("k", type=int, choices=range(1, 9), metavar="K")
    args = parser.parse_args()

    try:
        raw = sys.stdin.buffer.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise ValueError("input exceeds 16 KiB")
        # Preserve object entries so duplicate JSON keys cannot be hidden.
        document = json.loads(raw.decode("utf-8"), object_pairs_hook=tuple)
        if type(document) is not tuple or len(document) != 1 or document[0][0] != "parts":
            raise ValueError("expected a JSON object with exactly one parts key")
        check_partition(args.n, args.k, document[0][1])
    except (ValueError, RecursionError) as error:
        print(f"REJECTED: {error}", file=sys.stderr)
        return 1

    print(f"VERIFIED: SR({args.k}) >= {args.n + 1}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

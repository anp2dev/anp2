#!/usr/bin/env python3
"""Check a JSON object with either row_bits (base64) or gs (four sign strings)."""

import argparse
import base64
import binascii
import json
import sys
from itertools import combinations


ORDER = 2676
MAX_BYTES = 1280 * 1024


def packed_rows(text, n):
    stride = (n + 7) // 8
    size = n * stride
    if type(text) is not str or len(text) != 4 * ((size + 2) // 3):
        raise ValueError("Incorrect base64 length for the matrix order.")
    try:
        raw = base64.b64decode(text, validate=True)
    except (ValueError, binascii.Error) as error:
        raise ValueError("Expected standard base64 for row_bits.") from error
    if len(raw) != size or base64.b64encode(raw).decode("ascii") != text:
        raise ValueError("Expected canonical base64 for row_bits.")
    rows = [int.from_bytes(raw[i:i + stride], "little") for i in range(0, size, stride)]
    if any(row >> n for row in rows):
        raise ValueError("Unused high bits of each row must be zero.")
    return rows


def gs_sequences(sequences, n):
    m = n // 4
    if n % 4 or type(sequences) is not list or len(sequences) != 4 or any(
            type(s) is not str or len(s) != m or set(s) - {"+", "-"} for s in sequences):
        raise ValueError(f"Expected four strings of {m} signs for an order divisible by four.")
    return sequences


def check_hadamard(witness, n=ORDER):
    if type(n) is not int or not 1 <= n <= ORDER or (n > 2 and n % 4):
        raise ValueError("Expected order 1, 2, or a multiple of four through 2676.")
    if type(witness) is not dict:
        raise ValueError("Expected a JSON object with row_bits or gs.")
    if witness.keys() == {"row_bits"}:
        rows = packed_rows(witness["row_bits"], n)
        if n > 1 and any((left ^ right).bit_count() != n // 2 for left, right in combinations(rows, 2)):
            raise ValueError("Two rows are not orthogonal.")
    elif witness.keys() == {"gs"}:
        sequences = gs_sequences(witness["gs"], n)
        m = n // 4
        bits = [int(s.replace("+", "1").replace("-", "0"), 2) for s in sequences]
        for shift in range(1, m // 2 + 1):
            distance = sum((b ^ ((b >> shift) | ((b & ((1 << shift) - 1)) << (m - shift)))).bit_count()
                           for b in bits)
            if distance != 2 * m:
                raise ValueError(f"The four periodic autocorrelations do not sum to zero at shift {shift}.")
    else:
        raise ValueError("Expected exactly one row_bits or gs key.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--order", type=int, default=ORDER)
    args = parser.parse_args()
    try:
        raw = sys.stdin.buffer.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise ValueError("Input exceeds 1280 KiB.")
        pairs = json.loads(raw.decode("utf-8"), object_pairs_hook=tuple)
        if type(pairs) is not tuple or len(pairs) != 1:
            raise ValueError("Expected a JSON object with one key.")
        check_hadamard(dict(pairs), args.order)
    except (ValueError, RecursionError) as error:
        print(f"REJECTED: {error}", file=sys.stderr)
        return 1
    print(f"VERIFIED: a Hadamard matrix of order {args.order} exists")
    return 0


if __name__ == "__main__":
    sys.exit(main())

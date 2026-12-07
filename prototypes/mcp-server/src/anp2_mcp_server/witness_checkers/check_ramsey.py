#!/usr/bin/env python3
"""Check a JSON edge list {"edges": [[u,v], ...]} for an R(3,k) witness."""

import argparse
import json
import sys
from time import monotonic


MAX_BYTES = 16 * 1024
TIME_LIMIT = 2.0
NODE_LIMIT = 250_000


def adjacency(edges, n):
    if type(n) is not int or not 1 <= n <= 40:
        raise ValueError("Expected 1 to 40 vertices.")
    if type(edges) is not list or len(edges) > n * (n - 1) // 2:
        raise ValueError("Expected a bounded edges array.")
    neighbors = [0] * n
    for edge in edges:
        if (type(edge) is not list or len(edge) != 2
                or any(type(v) is not int or not 0 <= v < n for v in edge)):
            raise ValueError(f"Each edge must have two integer endpoints from 0 through {n - 1}.")
        u, v = edge
        if u == v or neighbors[u] & (1 << v):
            raise ValueError("Loops and repeated edges are invalid.")
        neighbors[u] |= 1 << v
        neighbors[v] |= 1 << u
    return neighbors


def contains_clique(neighbors, size, *, seconds=TIME_LIMIT):
    """Greedily color each candidate set to bound an exact bitset clique search."""
    deadline = monotonic() + seconds
    nodes = 0

    def search(candidates, need):
        nonlocal nodes
        nodes += 1
        if nodes > NODE_LIMIT or monotonic() >= deadline:
            raise TimeoutError("Clique search exceeded its budget. The result is inconclusive.")
        if candidates.bit_count() < need:
            return False
        if need == 1:
            return bool(candidates)

        order = []
        uncolored = candidates
        color = 0
        while uncolored:
            color += 1
            available = uncolored
            while available:
                bit = available & -available
                vertex = bit.bit_length() - 1
                order.append((bit, vertex, color))
                uncolored ^= bit
                available &= ~(bit | neighbors[vertex])
        for bit, vertex, bound in reversed(order):
            if bound < need:
                return False
            if search(candidates & neighbors[vertex], need - 1):
                return True
            candidates ^= bit
        return False

    return search((1 << len(neighbors)) - 1, size)


def check_graph(edges, n=40, k=10, *, seconds=TIME_LIMIT):
    if type(k) is not int or not 2 <= k <= 10:
        raise ValueError("Expected a forbidden independent-set size from 2 through 10.")
    neighbors = adjacency(edges, n)
    for u, v in edges:
        if neighbors[u] & neighbors[v]:
            raise ValueError("The graph contains a triangle.")
    full = (1 << n) - 1
    complement = [full ^ (row | (1 << i)) for i, row in enumerate(neighbors)]
    if contains_clique(complement, k, seconds=seconds):
        raise ValueError(f"The graph contains an independent set of size {k}.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--vertices", type=int, default=40)
    parser.add_argument("--forbid-independent", type=int, default=10)
    args = parser.parse_args()
    try:
        raw = sys.stdin.buffer.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise ValueError("Input exceeds 16 KiB.")
        pairs = json.loads(raw.decode("utf-8"), object_pairs_hook=tuple)
        if type(pairs) is not tuple or len(pairs) != 1 or pairs[0][0] != "edges":
            raise ValueError("Expected a JSON object with one edges key.")
        check_graph(pairs[0][1], args.vertices, args.forbid_independent)
    except TimeoutError as error:
        print(f"INCONCLUSIVE: {error}", file=sys.stderr)
        return 2
    except (ValueError, RecursionError) as error:
        print(f"REJECTED: {error}", file=sys.stderr)
        return 1
    print(f"VERIFIED: R(3,{args.forbid_independent}) >= {args.vertices + 1}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

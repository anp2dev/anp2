#!/usr/bin/env python3
"""Hash a set of ANP2 event IDs using anp2-idset-v1."""

import argparse
import hashlib
import json
import re
import sys
from typing import Iterable


RECIPE = "anp2-idset-v1"
EVENT_ID = re.compile(r"[0-9a-f]{64}")


def idset_hash(ids: Iterable[str]) -> dict:
    """Return the recipe, input counts, and digest of the canonical bytes."""
    listed_count = 0
    unique_ids = set()
    for event_id in ids:
        if not isinstance(event_id, str):
            raise ValueError(f"invalid event id {event_id!r}: expected 64 hex characters")
        normalized = event_id.strip().lower()
        if EVENT_ID.fullmatch(normalized) is None:
            raise ValueError(f"invalid event id {event_id!r}: expected 64 hex characters")
        listed_count += 1
        unique_ids.add(normalized)

    canonical_text = "".join(f"{event_id}\n" for event_id in sorted(unique_ids))
    return {
        "recipe": RECIPE,
        "listed_count": listed_count,
        "unique_count": len(unique_ids),
        "sha256": hashlib.sha256(canonical_text.encode("utf-8")).hexdigest(),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "ids", metavar="id", nargs="*", help="event IDs (default: stdin, one per line)"
    )
    parser.add_argument("--json", action="store_true", help="print the result as JSON")
    parser.add_argument(
        "--check", metavar="hex", help="compare the digest with this SHA-256 hex value"
    )
    args = parser.parse_intermixed_args()
    ids = args.ids or (line for line in sys.stdin if line.strip())

    try:
        result = idset_hash(ids)
    except ValueError as error:
        print(error, file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(result))
    else:
        print(
            "recipe={recipe} listed={listed_count} unique={unique_count} sha256={sha256}".format(
                **result
            )
        )

    digest = result["sha256"]
    if args.check is not None and args.check.lower() != digest:
        print(f"hash_unreproduced expected={args.check} got={digest}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

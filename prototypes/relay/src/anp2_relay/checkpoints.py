"""Chunk and custody derivation for the daily public log."""

from __future__ import annotations

import hashlib
import re
from collections import defaultdict
from typing import TYPE_CHECKING, Iterator

from .events import Event
from .tasks import read_verdict

if TYPE_CHECKING:
    from .storage import Storage

CHUNK_EVENTS = 256
DAY_WITNESS_TAG = ("t", "day-checkpoint")
_CUSTODY_VALIDITY_SECONDS = 30 * 86400
HASH_HEX = re.compile(r"[0-9a-f]{64}")


def build_day_chunks(events: list[Event]) -> tuple[list[dict], str | None]:
    chunks = []
    level = []
    for offset in range(0, len(events), CHUNK_EVENTS):
        group = events[offset:offset + CHUNK_EVENTS]
        digest = hashlib.sha256("".join(event.id.lower() + "\n" for event in group).encode("ascii"))
        level.append(digest.digest())
        chunks.append({
            "index": len(chunks), "first_id": group[0].id, "last_id": group[-1].id,
            "count": len(group), "chunk_hash": digest.hexdigest(),
        })
    while len(level) > 1:
        parents = [hashlib.sha256(level[i] + level[i + 1]).digest() for i in range(0, len(level) - 1, 2)]
        level = parents + level[-1:] if len(level) % 2 else parents
    return chunks, level[0].hex() if level else None


def claim_expiry(claim: Event) -> int | None:
    limit = claim.created_at + _CUSTODY_VALIDITY_SECONDS
    tagged = next((tag[1] for tag in claim.tags if len(tag) >= 2 and tag[0] == "valid_until"), None)
    try:
        return limit if tagged is None else min(int(tagged), limit)
    except ValueError:
        return None


def _claim_chunks(claim: Event) -> Iterator[tuple[int, str]]:
    seen = set()
    for tag in claim.tags:
        if len(tag) < 3 or tag[0] != "chunk" or not HASH_HEX.fullmatch(tag[2]):
            continue
        try:
            index = int(tag[1])
        except ValueError:
            continue
        chunk = (index, tag[2])
        if index >= 0 and chunk not in seen:
            seen.add(chunk)
            yield chunk


def challenge_samples(claim: Event, seed_chain: str, chunks: list[dict], events: list[Event]) -> list[dict] | None:
    seed = hashlib.sha256(f"{claim.id}\n{seed_chain}".encode("ascii")).digest()
    samples = []
    for index, chunk_hash in sorted(_claim_chunks(claim)):
        if index >= len(chunks) or chunk_hash != chunks[index]["chunk_hash"]:
            return None
        sample = hashlib.sha256(seed + b"\n" + str(index).encode("ascii")).digest()
        event_index = int.from_bytes(sample, "big") % chunks[index]["count"]
        samples.append({"chunk_index": index, "event_index": event_index,
                        "event_id": events[index * CHUNK_EVENTS + event_index].id})
    return samples


def build_day_custody(storage: Storage, day: str, chunks: list[dict], now: int) -> dict:
    holders: list[dict[str, dict]] = [{} for _ in chunks]
    mismatched = []
    with storage.connection() as conn:
        conn.execute("BEGIN")
        claims = storage.query(
            kinds=[5], tag_filters=[("mirror_day", day), ("t", "mirror")],
            limit=-1, _read_connection=conn,
        )
        for claim in sorted(claims, key=lambda event: (event.created_at, event.id), reverse=True):
            valid_until = claim_expiry(claim)
            if valid_until is None:
                continue
            for index, chunk_hash in _claim_chunks(claim):
                details = {"agent_id": claim.agent_id, "claim_id": claim.id,
                           "created_at": claim.created_at, "valid_until": valid_until}
                if index >= len(chunks) or chunk_hash != chunks[index]["chunk_hash"]:
                    mismatched.append({"index": index, "chunk_hash": chunk_hash, **details})
                elif claim.created_at <= now < valid_until:
                    holders[index].setdefault(claim.agent_id, details)

        claim_ids = sorted({holder["claim_id"] for entries in holders for holder in entries.values()})
        claim_authors = {holder["claim_id"]: holder["agent_id"] for entries in holders for holder in entries.values()}
        checks = defaultdict(lambda: {"passed": 0, "failed": 0, "disputed": 0, "latest_verdict_id": None})
        latest: dict[str, tuple[int, str]] = {}
        for offset in range(0, len(claim_ids), 500):
            batch = set(claim_ids[offset:offset + 500])
            verdicts = storage.query(kinds=[53], tag_values=("e", list(batch)), until=now,
                                     limit=-1, _read_connection=conn)
            for event in verdicts:
                verdict, _ = read_verdict(event)
                if verdict is None:
                    continue
                targets = {tag[1] for tag in event.tags if len(tag) >= 2 and tag[0] == "e"}
                for claim_id in targets & batch:
                    # A holder checking its own claim is not a spot-check.
                    if event.agent_id == claim_authors[claim_id]:
                        continue
                    summary = checks[claim_id]
                    summary[verdict] += 1
                    order = (event.created_at, event.id)
                    if order > latest.get(claim_id, (-1, "")):
                        latest[claim_id] = order
                        summary["latest_verdict_id"] = event.id

    entries = []
    for chunk, by_agent in zip(chunks, holders):
        entries.append({**chunk, "holders": [
            {**holder, "spot_checks": checks[holder["claim_id"]]} for holder in by_agent.values()
        ]})
    return {
        "day": day, "chunks": entries, "mismatched": mismatched,
        "summary": {
            "chunks": len(chunks),
            "chunks_with_at_least_1_holder": sum(bool(chunk["holders"]) for chunk in entries),
            "chunks_with_a_passed_check": sum(
                any(holder["spot_checks"]["passed"] for holder in chunk["holders"]) for chunk in entries
            ),
            "min_holders": min((len(chunk["holders"]) for chunk in entries), default=0),
        },
    }

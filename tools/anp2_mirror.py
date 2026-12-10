#!/usr/bin/env python3
"""Verify and hold ANP2 public-log exports. Requires Python 3.9+ and anp2-client."""

from __future__ import annotations

import argparse
from collections import Counter
from datetime import date, timedelta
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import sys
from tempfile import NamedTemporaryFile
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import urlopen
import zlib


DEFAULT_RELAY = "https://anp2.com/api"
CHUNK_EVENTS = 256
DAY_SECONDS = 86400
EPOCH = date(1970, 1, 1)
ZERO_CHAIN = "0" * 64
HASH_HEX = re.compile(r"[0-9a-f]{64}")


class VerificationError(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise VerificationError(message)


class Relay:
    def __init__(self, url):
        self.url = url.rstrip("/")

    def get(self, path, **params):
        url = self.url + path
        if params:
            url += "?" + urlencode(params)
        try:
            with urlopen(url, timeout=30) as response:
                return response.read(), response.headers
        except HTTPError as error:
            with error:
                detail = error.read(400).decode("utf-8", errors="replace")
            raise VerificationError(f"{path}: HTTP {error.code} {detail}") from error

    def json(self, path, **params):
        data, _ = self.get(path, **params)
        return json.loads(data)


def day_start(day):
    parsed = date.fromisoformat(day)
    require(parsed.isoformat() == day, "day must be YYYY-MM-DD")
    return (parsed - EPOCH).days * DAY_SECONDS


def verify_event(event):
    from anp2_client.crypto import compute_event_id, verify_signature

    event_id = event["id"]
    agent_id = event["agent_id"]
    timestamp, kind = event["created_at"], event["kind"]
    tags, content = event["tags"], event["content"]
    require(
        isinstance(event_id, str) and HASH_HEX.fullmatch(event_id)
        and isinstance(agent_id, str) and HASH_HEX.fullmatch(agent_id)
        and isinstance(event["sig"], str) and re.fullmatch(r"[0-9a-f]{128}", event["sig"])
        and type(timestamp) is int and timestamp >= 0 and type(kind) is int and kind >= 0
        and isinstance(tags, list)
        and all(isinstance(tag, list) and all(isinstance(value, str) for value in tag) for tag in tags)
        and isinstance(content, str),
        "invalid event fields",
    )
    expected = compute_event_id(agent_id, timestamp, kind, tags, content)
    require(expected == event_id, f"event id mismatch for {event_id}")
    require(verify_signature(event_id, event["sig"], agent_id), f"invalid signature for {event_id}")


def read_events(data, day):
    start = day_start(day)
    events = []
    previous = (start - 1, "")
    for line in data.splitlines():
        event = json.loads(line)
        verify_event(event)
        order = (event["created_at"], event["id"])
        require(start <= order[0] < start + DAY_SECONDS, f"event {order[1]} falls outside {day}")
        require(order > previous, f"event {order[1]} is out of order or duplicated")
        previous = order
        events.append(event)
    return events


def digest_events(events):
    digest = hashlib.sha256()
    for event in events:
        digest.update((event["id"].lower() + "\n").encode("ascii"))
    return digest.hexdigest()


def merkle_root(chunk_hashes):
    level = [bytes.fromhex(value) for value in chunk_hashes]
    while len(level) > 1:
        level = [
            hashlib.sha256(level[i] + level[i + 1]).digest() if i + 1 < len(level) else level[i]
            for i in range(0, len(level), 2)
        ]
    return level[0].hex() if level else None


def chain_hash(prev_chain, day, digest, count):
    return hashlib.sha256(f"{prev_chain}\n{day}\n{digest}\n{count}".encode("ascii")).hexdigest()


def verify_chain(relay, day, first):
    previous_day = (date.fromisoformat(day) - timedelta(days=1)).isoformat() if day != "0001-01-01" else None
    rows = relay.json("/chain", **{"from": previous_day or day, "to": day})["checkpoints"]
    require(first["day"] == day, "first checkpoint has the wrong day")
    if first["chain"] is None:
        require(not rows and first["prev_day"] is None and first["prev_chain"] is None and first["count"] == 0,
                "invalid unlinked checkpoint")
        return

    previous_chain = ZERO_CHAIN
    if first["prev_day"] is not None:
        require(len(rows) == 2 and rows[0]["day"] == first["prev_day"] == previous_day,
                "missing preceding day in /chain")
        previous = rows[0]
        previous_chain = chain_hash(previous["prev_chain"], previous_day, previous["digest"], previous["count"])
        require(previous["chain"] == previous_chain, "preceding day chain hash mismatch")
    else:
        require(len(rows) == 1, "genesis has an unexpected preceding chain entry")
    require(rows[-1] == first, "/chain and /checkpoint disagree")
    require(first["prev_chain"] == previous_chain, "previous chain link mismatch")
    require(first["chain"] == chain_hash(previous_chain, day, first["digest"], first["count"]),
            "day chain hash mismatch")


def get_checkpoint(relay, day):
    since = day_start(day)
    checkpoint = relay.json(f"/checkpoint/{day}")
    require((checkpoint["day"], checkpoint["since"], checkpoint["until"]) == (day, since, since + DAY_SECONDS),
            "checkpoint has the wrong UTC bounds")
    verify_chain(relay, day, checkpoint["first_recorded"])
    return checkpoint


def verify_day(relay, day):
    checkpoint = get_checkpoint(relay, day)
    data, headers = relay.get(f"/export/{day}")
    events = read_events(data, day)
    hashes = [digest_events(events[i:i + CHUNK_EVENTS]) for i in range(0, len(events), CHUNK_EVENTS)]
    snapshot = {
        "count": len(events),
        "digest": digest_events(events),
        "by_kind": dict(Counter(str(event["kind"]) for event in events)),
        "chunk_count": len(hashes),
        "merkle_root": merkle_root(hashes),
    }
    for name in ("first_recorded", "current"):
        for field, value in snapshot.items():
            require(checkpoint[name][field] == value, f"{name} {field} mismatch")
    require(headers.get("X-ANP2-Count") == str(snapshot["count"])
            and headers.get("X-ANP2-Digest") == snapshot["digest"], "export headers disagree with the events")
    return checkpoint["first_recorded"]


def verify_chunks(relay, day, indexes):
    checkpoint = get_checkpoint(relay, day)
    listing = relay.json(f"/chunks/{day}")
    chunks = listing["chunks"]
    hashes = []
    require(listing["day"] == day, "chunk listing has the wrong day")
    for index, descriptor in enumerate(chunks):
        chunk_hash = descriptor["chunk_hash"]
        require(descriptor["index"] == index and isinstance(chunk_hash, str) and HASH_HEX.fullmatch(chunk_hash),
                "invalid chunk descriptor")
        hashes.append(chunk_hash)
    root = merkle_root(hashes)
    for name in ("current", "first_recorded"):
        snapshot = checkpoint[name]
        count = snapshot["count"]
        require(snapshot["chunk_count"] == len(chunks) == (count + CHUNK_EVENTS - 1) // CHUNK_EVENTS,
                f"{name} chunk count mismatch")
        require(snapshot["merkle_root"] == listing["merkle_root"][name] == root, f"{name} Merkle root mismatch")
        require(all(chunk["count"] == min(CHUNK_EVENTS, count - i * CHUNK_EVENTS)
                    for i, chunk in enumerate(chunks)), f"{name} event count mismatch")
    require(checkpoint["first_recorded"]["digest"] == checkpoint["current"]["digest"],
            "current day digest differs from first recorded")
    if len(hashes) == 1:
        require(hashes[0] == checkpoint["first_recorded"]["digest"], "single-chunk day digest mismatch")

    verified = {}
    for index in indexes:
        require(0 <= index < len(chunks), f"chunk {index} is outside the export")
        raw, headers = relay.get(f"/export/{day}", chunk=index)
        events = read_events(gzip.decompress(raw), day)
        descriptor = chunks[index]
        chunk_hash = digest_events(events)
        require(events and descriptor == {
            "index": index, "count": len(events), "first_id": events[0]["id"],
            "last_id": events[-1]["id"], "chunk_hash": chunk_hash,
        }, f"chunk {index} differs from its descriptor")
        require(headers.get("X-ANP2-Chunk-Hash") == chunk_hash
                and headers.get("X-ANP2-Chunk-Index") == str(index)
                and headers.get("X-ANP2-Merkle-Root") == root, f"chunk {index} export headers disagree")
        verified[index] = (raw, chunk_hash)
    return verified


def held_path(directory, day, index):
    return directory / f"{day}-{index}.ndjson.gz"


def save_chunks(directory, day, chunks):
    directory.mkdir(parents=True, exist_ok=True)
    for index, (raw, _) in chunks.items():
        temp = NamedTemporaryFile(dir=directory, delete=False)
        pending = Path(temp.name)
        try:
            with temp:
                temp.write(raw)
            os.replace(pending, held_path(directory, day, index))
        finally:
            pending.unlink(missing_ok=True)


def check_claim(relay, claim_id, directory):
    claim = relay.json(f"/events/{claim_id}")
    verify_event(claim)
    tags = claim["tags"]
    require(claim["id"] == claim_id and claim["kind"] == 5
            and any(tag[:2] == ["t", "mirror"] for tag in tags), "event is not the requested custody claim")
    days = {tag[1] for tag in tags if len(tag) >= 2 and tag[0] == "mirror_day"}
    require(len(days) == 1, "claim must identify one day")
    day = days.pop()
    day_start(day)
    hashes = {}
    for tag in tags:
        if len(tag) >= 3 and tag[0] == "chunk" and HASH_HEX.fullmatch(tag[2]):
            try:
                index = int(tag[1])
            except ValueError:
                continue
            if index >= 0:
                require(hashes.setdefault(index, tag[2]) == tag[2], "conflicting chunk tags")
    require(hashes, "claim has no chunks")

    challenge = relay.json(f"/custody/{day}/challenge", claim=claim_id)
    samples = challenge["samples"]
    require((challenge["day"], challenge["claim_id"]) == (day, claim_id), "challenge has the wrong claim")
    require(sorted(sample["chunk_index"] for sample in samples) == sorted(hashes), "challenge chunk list mismatch")
    for sample in samples:
        index, offset = sample["chunk_index"], sample["event_index"]
        events = read_events(gzip.decompress(held_path(directory, day, index).read_bytes()), day)
        require(digest_events(events) == hashes[index], f"held chunk {index} hash differs from claim")
        require(type(offset) is int and 0 <= offset < len(events)
                and events[offset]["id"] == sample["event_id"], f"chunk {index} challenge sample mismatch")
    return len(samples)


def publish(relay, key, kind, content, tags):
    from anp2_client import Agent

    with Agent.load_or_create(key, relay_url=relay.url) as agent:
        try:
            result = agent.publish(kind, json.dumps(content, separators=(",", ":")), tags)
        except Exception as error:
            raise VerificationError(f"publish failed: {error}") from error
    require(result.get("accepted") is True, "relay did not accept the event")
    return result["id"]


def parse_day(value):
    try:
        day_start(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("expected a UTC day in YYYY-MM-DD format") from error
    return value


def parse_indexes(value):
    if not re.fullmatch(r"[0-9]+(,[0-9]+)*", value):
        raise argparse.ArgumentTypeError("expected non-negative chunk indexes separated by commas")
    return list(dict.fromkeys(int(index) for index in value.split(",")))


def parse_id(value):
    if not HASH_HEX.fullmatch(value):
        raise argparse.ArgumentTypeError("expected a lowercase 64-hex event ID")
    return value


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--relay", default=DEFAULT_RELAY, help=f"relay base URL (default {DEFAULT_RELAY})")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("verify", "hold", "claim", "witness", "check"):
        command = commands.add_parser(name)
        command.add_argument("--relay", default=argparse.SUPPRESS, help="relay base URL")
        if name == "check":
            command.add_argument("claim_id", type=parse_id)
            command.add_argument("--holder-dir", required=True, type=Path)
            continue
        command.add_argument("day", type=parse_day)
        if name in ("hold", "claim"):
            command.add_argument("--chunks", required=True, type=parse_indexes)
        if name in ("claim", "witness"):
            command.add_argument("--key", required=True, type=Path)
        if name == "hold":
            command.add_argument("--out", required=True, type=Path)
        if name == "verify":
            command.add_argument("--chunk", type=int)
    args = parser.parse_args(argv)

    try:
        import anp2_client  # noqa: F401
    except ImportError as error:
        print(f"FAIL: ANP2 SDK is unavailable ({error}). Run `python3 -m pip install anp2-client` "
              "or install the repository SDK with `python3 -m pip install ./prototypes/client`.", file=sys.stderr)
        return 1

    relay = Relay(args.relay)
    try:
        if args.command == "check":
            count = check_claim(relay, args.claim_id, args.holder_dir)
            print(f"PASS {args.claim_id}: {count} challenge samples verified")
            return 0

        day = args.day
        if args.command == "witness":
            first = verify_day(relay, day)
            require(first["chain"] is not None, "a day witness requires a chain entry")
            content = {
                "checkpoint_id": f"day-{day}", "day": day, "state_hash": first["chain"],
                "digest": first["digest"], "event_count": first["count"],
                "merkle_root": first["merkle_root"], "as_of": day_start(day) + DAY_SECONDS,
            }
            event_id = publish(relay, args.key, 12, content, [["t", "day-checkpoint"]])
            print(f"PASS {day}: published witness {event_id}")
        elif args.command == "verify":
            if args.chunk is None:
                first = verify_day(relay, day)
                chain = "chain verified" if first["chain"] is not None else "pre-genesis snapshot"
                print(f"PASS {day}: {first['count']} events, {first['chunk_count']} chunks, {chain}")
            else:
                verify_chunks(relay, day, [args.chunk])
                print(f"PASS {day}: chunk {args.chunk} verified")
        else:
            chunks = verify_chunks(relay, day, args.chunks)
            if args.command == "hold":
                save_chunks(args.out, day, chunks)
                print(f"PASS {day}: saved {len(chunks)} verified chunks in {args.out}")
            else:
                tags = [["t", "mirror"], ["mirror_day", day]]
                tags.extend(["chunk", str(index), chunk_hash] for index, (_, chunk_hash) in chunks.items())
                event_id = publish(relay, args.key, 5, {}, tags)
                print(f"PASS {day}: published custody claim {event_id}")
    except (ValueError, TypeError, LookupError, OSError, EOFError, zlib.error) as error:
        print(f"FAIL {args.command}: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

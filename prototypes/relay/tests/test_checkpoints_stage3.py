import hashlib
import json
from datetime import date, timedelta

from anp2_relay.crypto import generate_keypair

from test_checkpoints import DAY, SINCE, UNTIL, ev, relay
from test_checkpoints_stage2 import LATER, NEXT, digest, signed_event


def publish(client, kind, at, tags, content=None, keypair=None):
    event = signed_event(kind, at, tags, json.dumps(content) if content is not None else "", keypair)
    response = client.post("/events", json=event.model_dump())
    assert response.status_code == 200, response.text
    return event


def test_custody_counts_disputed_verdicts(relay):
    client, storage, clock = relay
    event = ev("a", SINCE)
    storage.insert(event, clock.now)
    claim = publish(client, 5, clock.now - 1,
                    [["t", "mirror"], ["mirror_day", DAY], ["chunk", "0", digest([event])]])
    verdict = publish(client, 53, clock.now, [["e", claim.id], ["e", claim.id]],
                      {"verdict": "disputed", "score": 0.5})

    custody = client.get(f"/custody/{DAY}").json()
    assert custody["chunks"][0]["holders"][0]["spot_checks"] == {
        "passed": 0, "failed": 0, "disputed": 1, "latest_verdict_id": verdict.id,
    }
    assert custody["summary"]["chunks_with_a_passed_check"] == 0


def test_witnesses_match_first_record_and_keep_cosigner_listing(relay):
    client, storage, clock = relay
    original = ev("a", SINCE)
    storage.insert(original, clock.now)
    path = f"/checkpoint/{DAY}"
    first = client.get(path).json()["first_recorded"]
    content = {"checkpoint_id": f"day-{DAY}", "day": DAY, "state_hash": first["chain"],
               "digest": first["digest"], "event_count": first["count"],
               "merkle_root": first["merkle_root"], "as_of": UNTIL}
    tags = [["t", "day-checkpoint"]]
    keypair = generate_keypair()
    match = publish(client, 12, clock.now - 1, tags, content, keypair)
    publish(client, 12, clock.now, tags, content, keypair)

    late = ev("b", SINCE + 1)
    storage.insert(late, clock.now)
    current = client.get(path).json()["current"]
    mismatch = publish(client, 12, clock.now, tags, {
        **content, "digest": current["digest"], "merkle_root": current["merkle_root"],
        "event_count": current["count"],
    })
    response = client.get(path).json()
    assert response["drift"] is True
    assert response["witnesses"] == [match.agent_id]
    assert response["witness_mismatches"] == [{
        "agent_id": mismatch.agent_id, "event_id": mismatch.id,
        "fields": ["digest", "event_count", "merkle_root"],
    }]

    governance = {**content, "checkpoint_id": "cp-example"}
    unsigned_by_peers = signed_event(12, clock.now, [], json.dumps(governance))
    assert client.post("/events", json=unsigned_by_peers.model_dump()).status_code == 400
    peers = [str(i) * 64 for i in range(3)]
    cosigned = publish(client, 12, clock.now, [["cosign", peer, "sig"] for peer in peers], governance)
    listing = {row["event_id"]: row for row in client.get("/checkpoints").json()["checkpoints"]}
    assert listing[cosigned.id]["cosigner_count"] == 3
    assert listing[cosigned.id]["cosigners"] == peers
    assert listing[match.id]["cosigner_count"] == 0


def test_challenge_uses_first_later_record_and_samples_each_chunk(relay):
    client, storage, clock = relay
    clock.now = UNTIL + 600
    events = [ev("a", SINCE)]
    for i in range(1, 259):
        events.append(events[0].model_copy(update={"id": f"{i:064x}", "created_at": SINCE + i}))
    for event in events:
        storage.insert(event, clock.now)
    chunks = client.get(f"/chunks/{DAY}").json()["chunks"]
    tags = [["t", "mirror"], ["mirror_day", DAY]]
    tags += [["chunk", str(chunk["index"]), chunk["chunk_hash"]] for chunk in chunks]
    # A claim received exactly at midnight can use the day that just started.
    clock.now = UNTIL + 86400
    claim = publish(client, 5, clock.now, tags + [tags[-1]])
    path = f"/custody/{DAY}/challenge"
    params = {"claim": claim.id}

    clock.now += 86400 + 600
    response = client.get(path, params=params)
    assert response.status_code == 409
    assert response.json() == {"error": "challenge_not_ready", "ready_after": clock.now}
    assert storage.get_day_checkpoint(LATER) is None

    first_seed = client.get(f"/checkpoint/{LATER}").json()["first_recorded"]
    clock.now += 86400
    following_day = (date.fromisoformat(LATER) + timedelta(days=1)).isoformat()
    assert client.get(f"/checkpoint/{following_day}").status_code == 200
    response = client.get(path, params=params)
    assert response.status_code == 200
    body = response.json()
    assert client.get(path, params=params).json() == body
    assert (body["day"], body["claim_id"], body["seed_day"]) == (DAY, claim.id, LATER)
    assert [sample["chunk_index"] for sample in body["samples"]] == [0, 1]
    seed = hashlib.sha256(f"{claim.id}\n{first_seed['chain']}".encode()).digest()
    for sample, chunk in zip(body["samples"], chunks):
        index = sample["event_index"]
        derived = hashlib.sha256(seed + f"\n{chunk['index']}".encode()).digest()
        assert index == int.from_bytes(derived, "big") % chunk["count"]
        assert events[chunk["index"] * 256 + index].id == sample["event_id"]


def test_backdated_claim_rejects_seed_days_before_receipt(relay):
    client, storage, clock = relay
    clock.now = UNTIL + 86400 + 600
    event = ev("a", SINCE)
    storage.insert(event, clock.now)
    public_seed = client.get(f"/checkpoint/{NEXT}").json()["first_recorded"]

    received_at = UNTIL + 3 * 86400 + 1
    clock.now = received_at
    claim = publish(client, 5, received_at - 3 * 86400,
                    [["t", "mirror"], ["mirror_day", DAY], ["chunk", "0", digest([event])]])
    assert claim.created_at < public_seed["recorded_at"] < received_at
    path = f"/custody/{DAY}/challenge"
    params = {"claim": claim.id}
    expected = {"error": "challenge_not_ready", "ready_after": UNTIL + 5 * 86400 + 600}
    response = client.get(path, params=params)
    assert response.status_code == 409
    assert response.json() == expected

    # A past day still cannot seed the challenge when it is recorded later.
    clock.now += 599
    later_record = client.get(f"/checkpoint/{LATER}").json()["first_recorded"]
    assert later_record["recorded_at"] > received_at
    response = client.get(path, params=params)
    assert response.status_code == 409
    assert response.json() == expected

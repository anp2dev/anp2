import gzip
import hashlib
import json
from datetime import date, timedelta
from threading import Event as ThreadEvent

from fastapi.testclient import TestClient

from anp2_relay import server
from anp2_relay.crypto import compute_event_id, generate_keypair, sign_event_id
from anp2_relay.events import Event
from anp2_relay.storage import Storage

from test_checkpoints import DAY, SINCE, UNTIL, ev, relay

NEXT = (date.fromisoformat(DAY) + timedelta(days=1)).isoformat()
LATER = (date.fromisoformat(DAY) + timedelta(days=2)).isoformat()
ZEROS = "0" * 64


def digest(events):
    return hashlib.sha256("".join(f"{event.id}\n" for event in events).encode()).hexdigest()


def chain(prev_chain, day, digest_hex, count):
    return hashlib.sha256(f"{prev_chain}\n{day}\n{digest_hex}\n{count}".encode()).hexdigest()


def signed_event(kind, at, tags, content="", keypair=None):
    private, public = keypair or generate_keypair()
    event_id = compute_event_id(public, at, kind, tags, content)
    return Event(id=event_id, agent_id=public, created_at=at, kind=kind, tags=tags,
                 content=content, sig=sign_event_id(event_id, private))


def test_chain_uses_first_records_after_hiding(relay):
    client, storage, clock = relay
    earlier, later = ev("a", SINCE), ev("b", UNTIL)
    for event in (earlier, later):
        storage.insert(event, clock.now)
    first = client.get(f"/checkpoint/{DAY}").json()["first_recorded"]
    second = client.get(f"/checkpoint/{NEXT}").json()["first_recorded"]
    first_chain = chain(ZEROS, DAY, digest([earlier]), 1)
    assert (first["prev_day"], first["prev_chain"], first["chain"]) == (None, ZEROS, first_chain)
    assert (second["prev_day"], second["prev_chain"], second["chain"]) == (
        DAY, first_chain, chain(first_chain, NEXT, digest([later]), 1),
    )

    for i in range(3):
        storage.insert(ev(str(i), UNTIL, 7, author=str(i + 2) * 64, tags=(["e", earlier.id],)), clock.now)
    refreshed = client.get(f"/checkpoint/{DAY}").json()
    assert refreshed["drift"] is True
    assert refreshed["current"]["count"] == 0
    assert refreshed["current"]["merkle_root"] is None
    assert refreshed["first_recorded"] == first
    assert client.get(f"/chain?from={DAY}&to={NEXT}").json()["checkpoints"] == [first, second]
    assert client.get(f"/day-checkpoints?days=3").json()["checkpoints"][1:] == [second, first]


def test_recording_later_day_backfills_previous_empty_day(relay):
    client, storage, clock = relay
    storage.insert(ev("a", SINCE), clock.now)
    storage.insert(ev("b", UNTIL + 86400), clock.now)
    assert storage.get_day_checkpoint(NEXT) is None

    response = client.get(f"/checkpoint/{LATER}")
    assert response.status_code == 200
    rows = client.get(f"/chain?from={DAY}&to={LATER}").json()["checkpoints"]
    assert [row["day"] for row in rows] == [DAY, NEXT, LATER]
    assert rows[1]["count"] == 0
    assert rows[1]["chain"] == chain(rows[0]["chain"], NEXT, digest([]), 0)
    assert rows[2]["prev_day"] == NEXT
    assert rows[2]["prev_chain"] == rows[1]["chain"]


def test_chain_range_validation(relay):
    client, _, _ = relay
    start = date.fromisoformat(DAY)
    assert client.get("/chain", params={"from": DAY, "to": start + timedelta(days=365)}).status_code == 200
    for last_day in (start + timedelta(days=366), start - timedelta(days=1), "2026-02-30"):
        assert client.get("/chain", params={"from": DAY, "to": last_day}).status_code == 400


def test_backfill_resumes_without_waiting_for_a_slow_day(relay, monkeypatch):
    client, storage, clock = relay
    storage.insert(ev("a", SINCE), clock.now)
    build = storage.build_day_checkpoint
    started, release = ThreadEvent(), ThreadEvent()
    monkeypatch.setattr(server, "_CHECKPOINT_WAIT_SECONDS", 0.1)
    monkeypatch.setattr(server, "_CHECKPOINT_BACKFILL_DAYS", 1)

    def slow_genesis(since, until):
        if since == SINCE:
            started.set()
            assert release.wait(5)
        return build(since, until)

    monkeypatch.setattr(storage, "build_day_checkpoint", slow_genesis)
    try:
        response = client.get(f"/checkpoint/{NEXT}")
        assert started.is_set()
        assert response.status_code == 503
        assert response.headers["retry-after"] == "1"
        assert storage.get_day_checkpoint(NEXT) is None
    finally:
        release.set()

    monkeypatch.setattr(server, "_CHECKPOINT_WAIT_SECONDS", 1)
    monkeypatch.setattr(server, "_CHECKPOINT_BACKFILL_DAYS", 96)
    for _ in range(3):
        response = client.get(f"/checkpoint/{NEXT}")
        if response.status_code == 200:
            break
    assert response.status_code == 200
    assert response.json()["first_recorded"]["prev_chain"] == storage.get_day_checkpoint(DAY)["chain"]


def test_stage1_storage_migrates_from_recorded_digests(relay):
    _, storage, clock = relay
    first_events = [ev("a", SINCE), ev("b", UNTIL)]
    for event in first_events:
        storage.insert(event, clock.now)
    with storage.connection() as conn:
        conn.executescript(
            "DROP TABLE day_checkpoints;"
            "CREATE TABLE day_checkpoints(day TEXT PRIMARY KEY, count INTEGER NOT NULL, by_kind_json TEXT NOT NULL,"
            "digest TEXT NOT NULL, rule_version TEXT NOT NULL, recorded_at INTEGER NOT NULL);"
        )
        conn.executemany("INSERT INTO day_checkpoints VALUES (?, 1, ?, ?, ?, ?)", [
            (NEXT, '{"1":1}', digest(first_events[1:]), "legacy", clock.now - 100),
            (DAY, '{"1":1}', digest(first_events[:1]), "legacy", clock.now - 200),
        ])
    for i in range(3):
        storage.insert(ev(str(i), UNTIL, 7, author=str(i + 2) * 64, tags=(["e", first_events[0].id],)), clock.now)

    migrated = Storage(storage.db_path)
    client = TestClient(server.create_app(migrated))
    response = client.get(f"/checkpoint/{NEXT}")
    assert response.status_code == 200
    first, second = client.get(f"/chain?from={DAY}&to={NEXT}").json()["checkpoints"]
    original_digest = digest(first_events[:1])
    assert first["digest"] == first["merkle_root"] == original_digest
    assert first["rule_version"] == "legacy"
    assert first["recorded_at"] == clock.now - 200
    assert first["chain"] == chain(ZEROS, DAY, original_digest, 1)
    assert second["chain"] == chain(first["chain"], NEXT, digest(first_events[1:]), 1)
    assert Storage(storage.db_path).get_day_checkpoint(DAY) == first


def test_chunks_and_gzip_export(relay):
    client, storage, clock = relay
    events = [Event(id=f"{i:064x}", agent_id="a" * 64, created_at=SINCE + i // 4,
                    kind=1, content=f"event {i}", sig="f" * 128) for i in range(600)]
    for event in reversed(events):
        storage.insert(event, clock.now)
    groups = (events[:256], events[256:512], events[512:])
    hashes = [digest(group) for group in groups]
    left, right, odd = map(bytes.fromhex, hashes)
    root = hashlib.sha256(hashlib.sha256(left + right).digest() + odd).hexdigest()

    response = client.get(f"/chunks/{DAY}")
    assert response.status_code == 200
    body = response.json()
    assert body["merkle_root"] == {"current": root, "first_recorded": root}
    assert body["chunks"] == [
        {"index": i, "count": len(group), "first_id": group[0].id, "last_id": group[-1].id,
         "chunk_hash": hashes[i]} for i, group in enumerate(groups)
    ]
    checkpoint = client.get(f"/checkpoint/{DAY}").json()
    for snapshot in (checkpoint["current"], checkpoint["first_recorded"]):
        assert (snapshot["chunk_count"], snapshot["merkle_root"]) == (3, root)

    export = client.get(f"/export/{DAY}?chunk=1")
    assert export.status_code == 200
    assert export.headers["content-type"] == "application/gzip"
    assert "content-encoding" not in export.headers
    assert export.headers["x-anp2-chunk-hash"] == hashes[1]
    assert export.headers["x-anp2-chunk-index"] == "1"
    assert export.headers["x-anp2-merkle-root"] == root
    assert [json.loads(line) for line in gzip.decompress(export.content).splitlines()] == [
        event.model_dump() for event in groups[1]
    ]
    for index in (-1, 3):
        assert client.get(f"/export/{DAY}", params={"chunk": index}).status_code == 404


def test_custody_counts_only_active_matching_holders_and_reads_verdicts(relay):
    client, storage, clock = relay
    event = ev("a", SINCE)
    storage.insert(event, clock.now)
    now = clock.now
    mirror_tags = [["t", "mirror"], ["mirror_day", DAY]]
    match = ["chunk", "0", digest([event])]
    keypair = generate_keypair()

    def post(kind, at, tags, content="", keypair=None):
        signed = signed_event(kind, at, tags, content, keypair)
        response = client.post("/events", json=signed.model_dump())
        assert response.status_code == 200, response.text
        return signed

    post(5, now - 11, mirror_tags + [match], keypair=keypair)
    claim = post(5, now - 10, mirror_tags + [match, match, ["valid_until", str(now + 90 * 86400)]],
                 keypair=keypair)
    wrong = post(5, now - 9, mirror_tags + [["chunk", "0", ZEROS]])
    post(5, now - 8, mirror_tags + [match, ["valid_until", str(now)]])
    refs = [["e", claim.id], ["e", claim.id]]
    post(53, now - 7, refs, '{"verdict":"passed","score":0.9}')
    failed = post(53, now - 6, refs, '{"verdict":"failed","score":0.1}')
    post(53, now - 5, [["e", wrong.id]], '{"verdict":"passed","score":1.0}')
    post(53, now - 4, refs, '{"outcome":"passed"}')

    response = client.get(f"/custody/{DAY}")
    assert response.status_code == 200
    body = response.json()
    assert body["summary"] == {"chunks": 1, "chunks_with_at_least_1_holder": 1,
                               "chunks_with_a_passed_check": 1, "chunks_held_through_day": 0,
                               "min_holders": 1}
    assert body["chunks"][0]["holders"] == [{
        "agent_id": claim.agent_id, "claim_id": claim.id, "created_at": claim.created_at,
        "valid_until": claim.created_at + 30 * 86400,
        "spot_checks": {"passed": 1, "failed": 1, "disputed": 0, "latest_verdict_id": failed.id},
        "hold": {"passed_checker_keys": 1, "min_hold_seconds": 0, "held_through_day": False},
    }]
    assert body["mismatched"] == [{
        "index": 0, "chunk_hash": ZEROS, "agent_id": wrong.agent_id, "claim_id": wrong.id,
        "created_at": wrong.created_at, "valid_until": wrong.created_at + 30 * 86400,
    }]


def test_custody_does_not_trigger_checkpoint_recording(relay, monkeypatch):
    client, storage, clock = relay
    storage.insert(ev("a", SINCE), clock.now)
    scheduled = []
    monkeypatch.setattr(storage, "next_checkpoint_day", lambda day: scheduled.append(day))
    assert client.get(f"/custody/{DAY}").status_code == 200
    assert client.get(f"/custody/{DAY}/").status_code == 200
    assert storage.get_day_checkpoint(DAY) is None
    assert scheduled == []


def test_custody_ignores_a_holder_checking_its_own_claim(relay):
    client, storage, clock = relay
    event = ev("a", SINCE)
    storage.insert(event, clock.now)
    now = clock.now
    holder = generate_keypair()
    claim = signed_event(5, now - 3, [["t", "mirror"], ["mirror_day", DAY], ["chunk", "0", digest([event])]],
                         keypair=holder)
    own = signed_event(53, now - 2, [["e", claim.id]], '{"verdict":"passed","score":1.0}', keypair=holder)
    for signed in (claim, own):
        assert client.post("/events", json=signed.model_dump()).status_code == 200

    body = client.get(f"/custody/{DAY}").json()
    assert body["summary"]["chunks_with_a_passed_check"] == 0
    assert body["chunks"][0]["holders"][0]["spot_checks"] == {
        "passed": 0, "failed": 0, "disputed": 0, "latest_verdict_id": None}

    other = signed_event(53, now - 1, [["e", claim.id]], '{"verdict":"passed","score":1.0}')
    assert client.post("/events", json=other.model_dump()).status_code == 200
    body = client.get(f"/custody/{DAY}").json()
    assert body["summary"]["chunks_with_a_passed_check"] == 1
    assert body["chunks"][0]["holders"][0]["spot_checks"]["latest_verdict_id"] == other.id

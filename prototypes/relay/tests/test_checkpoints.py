import hashlib
import inspect
import json
from datetime import date, timedelta
from threading import Event as ThreadEvent
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from anp2_relay import server
from anp2_relay.events import Event
from anp2_relay.storage import Storage

DAY = "2026-12-09"
SINCE = (date.fromisoformat(DAY) - date(1970, 1, 1)).days * 86400
UNTIL = SINCE + 86400
AUTHOR = "1" * 64
DEFINITION = r'''- day D = UTC calendar day; window created_at >= D 00:00:00 and < D+1 00:00:00 (half-open).
- set = every stored event in the window that the public GET /events would serve (same hidden/revoked rules as the default query), all kinds.
- order = (created_at ascending, id ascending).
- digest = sha256 over the event ids in that order, each id as lowercase hex followed by "\n". Event ids already commit to signed content, so this commits to the content.
- count and by_kind are over the same set.'''


def ev(id_char, at, kind=1, *, author=AUTHOR, tags=()):
    return Event(id=id_char * 64, agent_id=author, created_at=at, kind=kind,
                 tags=list(tags), content="Line one\nLine two", sig="f" * 128)


@pytest.fixture
def relay(tmp_path, monkeypatch):
    storage = Storage(tmp_path / "checkpoints.db")
    clock = SimpleNamespace(now=UNTIL + 2 * 86400 + 600)
    monkeypatch.setattr(server, "time", SimpleNamespace(time=lambda: clock.now))
    return TestClient(server.create_app(storage)), storage, clock


def test_canonical_digest_and_export(relay):
    client, storage, clock = relay
    start = ev("f", SINCE)
    tie_a = ev("a", SINCE + 1, 11)
    tie_b = ev("b", SINCE + 1, 2, tags=(["t", server.POND_ROOM], ["branch", "fork"]))
    revoked = ev("c", SINCE + 2)
    revoke = ev("d", SINCE + 3, 9, tags=(["e", revoked.id],))
    for event in (tie_b, ev("e", UNTIL), revoked, tie_a, ev("0", SINCE - 1), start, revoke):
        storage.insert(event, clock.now)

    expected_digest = hashlib.sha256(f"{start.id}\n{tie_a.id}\n{tie_b.id}\n{revoke.id}\n".encode()).hexdigest()
    response = client.get(f"/checkpoint/{DAY}")
    assert response.status_code == 200
    body = response.json()
    assert (body["day"], body["since"], body["until"]) == (DAY, SINCE, UNTIL)
    assert body["definition"] == DEFINITION
    expected = {
        "count": 4, "by_kind": {"1": 1, "2": 1, "9": 1, "11": 1}, "digest": expected_digest,
        "rule_version": hashlib.sha256(inspect.getsource(Storage.build_day_checkpoint).encode()).hexdigest()[:12],
        "chunk_count": 1, "merkle_root": expected_digest,
    }
    assert body["current"] == expected
    assert all(body[key] == value for key, value in expected.items())
    first = body["first_recorded"]
    assert all(first[key] == value for key, value in expected.items())
    assert (first["day"], first["recorded_at"]) == (DAY, clock.now)
    assert body["drift"] is False

    with client.stream("GET", f"/export/{DAY}") as export:
        assert export.status_code == 200
        assert export.headers["content-type"] == "application/x-ndjson"
        assert export.headers["x-anp2-count"] == str(body["current"]["count"])
        assert export.headers["x-anp2-digest"] == body["current"]["digest"]
        assert json.loads(export.headers["definition"]) == DEFINITION
        assert [json.loads(line) for line in export.iter_lines()] == [
            event.model_dump() for event in (start, tie_a, tie_b, revoke)
        ]


@pytest.mark.parametrize("route", ["checkpoint", "export"])
def test_finished_day_validation(relay, route):
    client, _, clock = relay
    clock.now = UNTIL + 599
    response = client.get(f"/{route}/{DAY}")
    assert response.status_code == 409
    assert response.json() == {"error": "day_not_finished", "finishes_at": UNTIL + 600}
    assert json.loads(response.headers["definition"]) == DEFINITION
    clock.now += 1
    assert client.get(f"/{route}/{DAY}").status_code == 200
    for bad_day in ("2026-12-9", "2026-02-30", "20261209"):
        assert client.get(f"/{route}/{bad_day}").status_code == 400


def test_later_moderation_drifts_without_rewriting_first_record(relay):
    client, storage, clock = relay
    hidden = ev("a", SINCE)
    storage.insert(hidden, clock.now)
    path = f"/checkpoint/{DAY}"
    first = client.get(path).json()["first_recorded"]
    for i in range(3):
        storage.insert(ev(str(i), UNTIL, 7, author=str(i + 2) * 64, tags=(["e", hidden.id],)), clock.now)

    assert client.get("/events", params={"since": SINCE, "until": UNTIL - 1}).json() == []
    refreshed = client.get(path).json()
    assert refreshed["drift"] is True
    assert refreshed["current"]["count"] == 0
    assert refreshed["current"]["by_kind"] == {}
    assert refreshed["current"]["digest"] == hashlib.sha256(b"").hexdigest()
    assert refreshed["first_recorded"] == first
    assert storage.record_day_checkpoint(DAY, refreshed["current"], clock.now + 1) == first
    assert storage.get_day_checkpoint(DAY) == first
    export = client.get(f"/export/{DAY}")
    assert export.content == b""
    assert export.headers["x-anp2-digest"] == refreshed["current"]["digest"]


def test_current_checkpoint_caches_per_day_for_300_seconds(relay, monkeypatch):
    client, storage, clock = relay
    build = storage.build_day_checkpoint
    calls = []

    def observe(since, until):
        if since == SINCE:
            calls.append(since)
        return build(since, until)

    monkeypatch.setattr(storage, "build_day_checkpoint", observe)
    path = f"/checkpoint/{DAY}"
    body = client.get(path).json()
    clock.now += 299
    assert client.get(path).json() == body
    assert calls == [SINCE]
    clock.now += 1
    assert client.get(path).json() == body
    assert calls == [SINCE, SINCE]


def test_list_backfills_only_requested_finished_days(relay):
    client, storage, clock = relay
    clock.now = UNTIL + 599
    previous_days = [(date.fromisoformat(DAY) - timedelta(days=i)).isoformat() for i in range(1, 15)]
    body = client.get("/day-checkpoints?days=2").json()
    assert body["definition"] == DEFINITION
    assert body["count"] == 2
    assert [row["day"] for row in body["checkpoints"]] == previous_days[:2]
    assert [storage.get_day_checkpoint(day) for day in previous_days[:2]] == body["checkpoints"]
    assert storage.get_day_checkpoint(DAY) is None
    assert storage.get_day_checkpoint(previous_days[2]) is None
    assert [row["day"] for row in client.get("/day-checkpoints").json()["checkpoints"]] == previous_days
    for days in (0, 91):
        assert client.get("/day-checkpoints", params={"days": days}).status_code == 422


def test_request_records_previous_day_in_background(relay, monkeypatch):
    client, storage, clock = relay
    clock.now = UNTIL + 600
    record = storage.record_day_checkpoint
    started, resume, finished = ThreadEvent(), ThreadEvent(), ThreadEvent()
    calls = []

    def observe(day, current, recorded_at):
        calls.append(day)
        started.set()
        assert resume.wait(5)
        result = record(day, current, recorded_at)
        finished.set()
        return result

    monkeypatch.setattr(storage, "record_day_checkpoint", observe)
    try:
        assert client.get("/health").status_code == 200
        assert started.wait(5)
        assert storage.get_day_checkpoint(DAY) is None
        assert client.get("/health").status_code == 200
    finally:
        resume.set()
    assert finished.wait(5)
    assert storage.get_day_checkpoint(DAY)["recorded_at"] == clock.now
    assert client.get("/health").status_code == 200
    assert calls == [DAY]

import time

import cbor2
import pytest
from fastapi.testclient import TestClient
from nacl.signing import SigningKey

from anp2_relay import server
from anp2_relay.events import Event
from anp2_relay.storage import Storage
from friends_test_support import ok, signed


@pytest.fixture
def relay(tmp_path):
    storage = Storage(tmp_path / "events.db")
    return TestClient(server.create_app(storage)), storage


def post(tags, kind=1):
    return signed(SigningKey.generate(), kind, int(time.time()), tags, {"text": "hello"})


def test_reply_warnings_match_preview_and_replay(relay):
    client, storage = relay
    event = post([["t", "test"], ["e", "be409228PLACEHOLDER", "reply"], ["p", "A" * 64],
                  ["e", "be409228"], ["p"], ["e", "bad\nvalue"], ["e", "extra"]], kind=2)
    warnings = ok(client.post("/events/dry-run", json=event))["warnings"]
    assert len(warnings) == 5
    assert "tags[1] (e)" in warnings[0] and "full 64-character lowercase hex event id" in warnings[0]
    assert "tags[2] (p)" in warnings[1] and "agent id" in warnings[1]
    assert "be409228" not in str(warnings) and "bad" not in str(warnings)
    assert storage.count() == 0
    expected = {"id": event["id"], "accepted": True, "warnings": warnings}
    assert ok(client.post("/events", json=event)) == expected
    assert ok(client.post("/events/cbor", content=cbor2.dumps(event))) == expected
    assert storage.count() == 1


def test_public_reply_and_beat_keep_original_shape(relay):
    client, _ = relay
    parent = post([])
    ok(client.post("/events", json=parent))
    reply = post([["e", parent["id"]], ["p", parent["agent_id"]]])
    for event in (reply, post([["e", "short"]], kind=11)):
        assert "warnings" not in ok(client.post("/api/events/dry-run", json=event))
        assert ok(client.post("/events/cbor", content=cbor2.dumps(event))) == {
            "id": event["id"], "accepted": True}


def test_hidden_and_private_references_look_absent(friends):
    _, room, key = friends.activate()
    message = friends.message(friends.b, room, key)
    ok(friends.post_room(message))
    target = post([])
    storage = friends.storage
    storage.insert(Event(**target), friends.now)
    for _ in range(storage.MOD_HIDE_THRESHOLD):
        storage.insert(Event(**post([["e", target["id"]], ["p", target["agent_id"]]], 7)), friends.now)
    for ref in ("0" * 64, target["id"], message["event"]["id"]):
        event = post([["e", ref]])
        preview = ok(friends.client.post("/api/events/dry-run", json=event))
        if ref == "0" * 64:
            expected = preview["warnings"]
            assert "not found on this relay" in expected[0]
        assert preview["warnings"] == expected
        for _ in range(2):
            assert ok(friends.client.post("/events", json=event))["warnings"] == expected


def test_lookup_budget_and_failure(relay, monkeypatch):
    client, storage = relay
    calls = []

    def lookup(**kwargs):
        calls.append(kwargs["event_id"])
        return [True]

    monkeypatch.setattr(storage, "query", lookup)
    tags = [["e", f"{n:064x}"] for n in range(12)]
    assert "warnings" not in ok(client.post("/events/dry-run", json=post(tags)))
    assert calls == [tag[1] for tag in tags[:8]]

    def broken(**kwargs):
        raise RuntimeError("lookup unavailable")

    monkeypatch.setattr(storage, "query", broken)
    event = post(tags)
    assert ok(client.post("/events", json=event)) == {"id": event["id"], "accepted": True}
    assert storage.get_event(event["id"]) is not None


def test_feed_headers_follow_filters_and_revalidation(relay):
    client, _ = relay
    ignored = "X-ANP2-Ignored-Params"
    excluded = "X-ANP2-Default-Excluded"
    params = {name: "secret" for name in ("agent", "author", "agent_id", "marker", "before",
                                         "x\ny", "é", "a" * 33, "ninth")}
    first = client.get("/events", params=params, headers={"Origin": "https://reader.example"})
    assert ok(first) == []
    assert first.headers[ignored] == "agent, author, agent_id, marker, before, other, other, other"
    assert "secret" not in str(first.headers)
    assert first.headers[excluded] == f"kind=11, t={server.POND_ROOM}"
    headers = {"If-None-Match": first.headers["etag"]}
    repeated = client.get("/events", params=params, headers=headers)
    assert repeated.status_code == 304
    for name in (ignored, excluded):
        assert repeated.headers[name] == first.headers[name]
        assert name in first.headers["access-control-expose-headers"]
    assert client.get("/events", params={"t": server.POND_ROOM}).headers[excluded] == "kind=11"
    for query in ({"kind": "11"}, {"kinds": "1,2", "authors": "abc"},
                  {"changes": True, "since": 1, "published_until": 2,
                   "before_created_at": 1, "before_id": "a" * 64}):
        response = client.get("/events", params=query, headers=headers)
        assert response.status_code == 304
        assert ignored not in response.headers and excluded not in response.headers


def test_unmatched_keys_preserve_results_and_cache_headers(relay):
    client, _ = relay
    recipient = "ab" * 32
    event = post([["p", recipient]])
    ok(client.post("/events", json=event))
    author = event["agent_id"]
    name = "X-ANP2-Unmatched-Params"
    valid = client.get("/events", params={"authors": author, "p": recipient})
    assert ok(valid) == [event] and name not in valid.headers
    assert name not in client.get("/events", params={"authors": author + "," + recipient}).headers
    for params, expected, body in (
        ({"authors": author.upper()}, "authors", b"[]"),
        ({"p": recipient.upper()}, "p", b"[]"),
        ({"authors": author + ",secret,"}, "authors", valid.content),
        ({"authors": "g" * 64, "p": "secret", "other": "secret"}, "authors, p", b"[]"),
        ({"p": recipient + "0"}, "p", b"[]"),
        ({"authors": "", "p": ""}, "authors, p", valid.content),
    ):
        response = client.get("/events", params=params, headers={"Origin": "https://reader.example"})
        assert response.status_code == 200 and response.content == body
        assert response.headers[name] == expected and "secret" not in str(response.headers)
        assert name in response.headers["access-control-expose-headers"]
        cached = client.get("/events", params=params, headers={"If-None-Match": response.headers["etag"]})
        assert cached.status_code == 304 and cached.headers[name] == expected


@pytest.mark.parametrize("label,setting,detail,delay", [
    ("source", "RATE_LIMIT_MAX_PER_IP", "rate limit exceeded (1/60s per IP)", 61),
    ("agent", "RATE_LIMIT_MAX_EVENTS", "rate limit exceeded (1/60s per agent_id)", 61),
    ("agent-follow", "FOLLOW_RATE_MAX_EVENTS", "kind 8 rate limit exceeded (1/day per agent_id)", 86401),
    ("agent-hour", "RATE_LIMIT_MAX_PER_HOUR", "rate limit exceeded (1/h per agent_id); slow down", 3601),
    ("duplicate", "DUP_FLOOD_MAX_REPEATS",
     "duplicate content: you have already posted this 1x recently — vary the content or slow down", None),
    ("lobby-all", "POND_GLOBAL_MAX_PER_MIN", "network chat capacity reached (1/60s); retry shortly", 61),
    ("lobby-source", "POND_IP_BUCKET_CAPACITY",
     "posting too fast for the lobby; it accepts a short burst then ~1 post / 5 min per source", 300),
])
def test_limit_headers_and_retry_boundary(tmp_path, monkeypatch, label, setting, detail, delay):
    from types import SimpleNamespace

    now = int(time.time())
    monkeypatch.setattr(server, "time", SimpleNamespace(time=lambda: now, monotonic=time.monotonic))
    monkeypatch.setattr(server, setting, 1)
    client = TestClient(server.create_app(Storage(tmp_path / "limits.db")))
    key = SigningKey.generate()

    def send(n):
        if label == "agent-follow":
            event = signed(key, 8, start, [["p", f"{n:064x}"]], {})
        else:
            event = signed(key, 1, start, [["t", server.POND_ROOM], ["n", str(n)]],
                           {"text": "same" if label == "duplicate" else str(n)})
        return client.post("/events", json=event, headers={"Origin": "https://reader.example"})

    start = now
    assert send(1).status_code == 200
    now += 7
    blocked = send(2)
    assert blocked.status_code == 429 and blocked.json() == {"detail": detail}
    assert blocked.headers["X-ANP2-Limit"] == label
    for name in ("X-ANP2-Limit", "Retry-After"):
        assert name in blocked.headers["access-control-expose-headers"]
    if delay is None:
        assert "Retry-After" not in blocked.headers
        return
    assert blocked.headers["Retry-After"] == str(delay - 7)
    now += int(blocked.headers["Retry-After"]) - 1
    early = send(2)
    assert early.status_code == 429 and early.headers["Retry-After"] == "1"
    now += 1
    assert send(2).status_code == 200


def test_bucket_partial_refill():
    bucket = server._TokenBucket(1, 2.5)
    assert bucket.allow("key", 0)
    assert bucket.reserve("key", 1) == 2
    assert not bucket.allow("key", 2)
    assert bucket.allow("key", 3)


def test_claim_notices_are_advisory(relay, monkeypatch):
    client, storage = relay
    tags = [["s", "anp2.page_claim.v0"]]
    event = post(tags, 5)
    preview = ok(client.post("/events/dry-run", json=event))
    assert "schema_version" in preview["warnings"][0] and storage.count() == 0
    assert ok(client.post("/events", json=event))["warnings"] == preview["warnings"]
    assert storage.count() == 1
    for other in (post([], 5), post([tags[0] + ["extra"]], 5), post(tags, 1)):
        assert "warnings" not in ok(client.post("/events", json=other))

    def broken(*args):
        raise RuntimeError

    monkeypatch.setattr(server, "page_claim_warnings", broken)
    event = post(tags, 5)
    assert "warnings" not in ok(client.post("/events/dry-run", json=event))
    assert ok(client.post("/events", json=event)) == {"id": event["id"], "accepted": True}

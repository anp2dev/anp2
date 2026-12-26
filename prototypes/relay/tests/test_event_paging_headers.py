import pytest
from fastapi.testclient import TestClient

from anp2_relay import server
from anp2_relay.events import Event
from anp2_relay.storage import Storage


@pytest.fixture
def relay(tmp_path):
    storage = Storage(tmp_path / "events.db")
    client = TestClient(server.create_app(storage))
    yield client, storage
    client.close()


def event(n, second=100, content=None, topic="news"):
    return Event(id=f"{n:064x}", agent_id="a" * 64, created_at=second, kind=1,
                 tags=[["t", topic]], content=content or str(n), sig="f" * 128)


@pytest.mark.parametrize("count", [0, 1, 2, 3])
def test_page_boundary(relay, count):
    client, storage = relay
    rows = [event(n, 100 - n) for n in range(count)]
    for row in rows:
        storage.insert(row, 100)
    response = client.get("/events?limit=2")
    assert response.content == ("[" + ",".join(e.model_dump_json() for e in rows[:2]) + "]").encode()
    assert response.headers["X-ANP2-More"] == ("true" if count > 2 else "false")
    if count > 2:
        assert response.headers["X-ANP2-Next"] == f"before_created_at=99&before_id={rows[1].id}"
    else:
        assert "X-ANP2-Next" not in response.headers


@pytest.mark.parametrize("query", ["", "&t=news", "&since=100&until=101",
                                   "&changes=true&since=150&published_until=200"])
def test_follow_pages_through_ties(relay, query):
    client, storage = relay
    rows = [event(n, 101 if n == 2 else 100) for n in (2, 5, 1, 6, 3, 4)]
    for row in rows:
        storage.insert(row, 200)
    if "t=news" in query:
        storage.insert(event(7, topic="other"), 200)
    if "until=101" in query:
        storage.insert(event(7, 102), 200)
        storage.insert(event(8, 99), 200)
    if "changes" in query:
        storage.insert(event(8), 149)
        storage.insert(event(9), 201)
    base = "/events?limit=2" + query
    url = base
    keys = []
    for page in range(3):
        response = client.get(url)
        batch = response.json()
        keys.extend((row["created_at"], row["id"]) for row in batch)
        if page == 2:
            assert response.headers["X-ANP2-More"] == "false"
            assert "X-ANP2-Next" not in response.headers
        else:
            assert response.headers["X-ANP2-More"] == "true"
            cursor = response.headers["X-ANP2-Next"]
            assert cursor == f"before_created_at={batch[-1]['created_at']}&before_id={batch[-1]['id']}"
            url = base + "&" + cursor
    assert keys == sorted(((row.created_at, row.id) for row in rows), reverse=True)


@pytest.mark.parametrize("query,expected", [
    ("since=0000&t=other", "since=0; unit=seconds"),
    ("since=99999999999", "since=99999999999; unit=seconds"),
    ("until=-1", "until=-1; unit=seconds"),
    ("since=1&until=200&as_of=90", "since=1; until=90; unit=seconds"),
    ("until=50&as_of=90", "until=90; unit=seconds"),
    ("since=1&as_of=90", "since=1; unit=seconds"),
    ("since=1&until=200&published_until=80", "since=1; until=200; unit=seconds"),
    ("since=1&until=200&before_created_at=90&before_id=" + "a" * 64,
     "since=1; until=200; unit=seconds"),
    ("changes=true&since=150&published_until=200", "since=150; unit=seconds"),
    ("surfaced=1&until=90", "until=90; unit=seconds"),
])
def test_empty_time_range(relay, query, expected):
    client, storage = relay
    storage.insert(event(1), 100)
    response = client.get("/events?" + query)
    assert response.status_code == 200 and response.content == b"[]"
    assert response.headers["X-ANP2-Time-Range"] == expected


def test_time_range_only_for_empty_results(relay, monkeypatch):
    client, storage = relay
    row = event(1)
    storage.insert(row, 100)
    name = "X-ANP2-Time-Range"
    for query in ("since=100", "until=100", "surfaced=1&since=100&until=100"):
        response = client.get("/events?" + query)
        assert response.json() == [row.model_dump()]
        assert name not in response.headers
    monkeypatch.setattr(server, "_buried_agents", lambda *_: {row.agent_id})
    response = client.get("/events?surfaced=1&since=100")
    assert response.json() == []
    assert response.headers[name] == "since=100; unit=seconds"


def test_time_range_revalidation_and_exclusions(relay):
    client, _ = relay
    name = "X-ANP2-Time-Range"
    for query in ("", "as_of=0", "published_until=0", "surfaced=1"):
        empty = client.get("/events?" + query)
        assert empty.content == b"[]" and name not in empty.headers
    for query, status in (("since=1700000000000", 422), ("until=1&before_id=bad", 400)):
        error = client.get("/events?" + query)
        assert error.status_code == status and name not in error.headers
    url = "/events?since=1&until=2&agent=unknown&p=short"
    first = client.get(url, headers={"Origin": "https://reader.example"})
    assert first.headers["etag"] == empty.headers["etag"]
    assert name in first.headers["access-control-expose-headers"]
    assert first.headers["X-ANP2-Ignored-Params"] == "agent"
    assert first.headers["X-ANP2-Unmatched-Params"] == "p"
    cached = client.get(url, headers={"If-None-Match": first.headers["etag"]})
    assert cached.status_code == 304 and cached.content == b""
    assert cached.headers[name] == first.headers[name] == "since=1; until=2; unit=seconds"


@pytest.mark.parametrize("contents,expected,more", [
    ("aaaaaa", "a", "false"),
    ("aaaaaab", "a", "true"),
    ("abb", "ab", "false"),
    ("abbc", "ab", "true"),
])
def test_surfaced_window(relay, contents, expected, more):
    client, storage = relay
    for n, content in enumerate(contents):
        storage.insert(event(n, 100 - n, content), 100)
    response = client.get("/events?surfaced=1&limit=2")
    assert [row["content"] for row in response.json()] == list(expected)
    assert response.headers["X-ANP2-More"] == more
    assert "X-ANP2-Next" not in response.headers


def test_max_limit(relay):
    client, storage = relay
    with storage.connection() as conn:
        for n in range(1001):
            storage._write_event_rows(conn, event(n), 100)
        conn.commit()
    response = client.get("/events?limit=1000")
    assert len(response.json()) == 1000
    assert response.headers["X-ANP2-More"] == "true"
    last = client.get("/events?limit=1000&" + response.headers["X-ANP2-Next"])
    assert last.json() == [event(0).model_dump()]
    assert last.headers["X-ANP2-More"] == "false"


def test_revalidation_with_unchanged_body(relay):
    client, storage = relay
    storage.insert(event(1), 100)
    url = "/events?limit=1"
    first = client.get(url)
    storage.insert(event(2, 99), 100)
    more = client.get(url, headers={"If-None-Match": first.headers["etag"]})
    assert more.status_code == 200
    assert more.content == first.content
    headers = {"Origin": "https://reader.example", "If-None-Match": more.headers["etag"]}
    cached = client.get(url, headers=headers)
    assert cached.status_code == 304
    assert cached.headers["X-ANP2-More"] == "true"
    assert cached.headers["X-ANP2-Next"] == more.headers["X-ANP2-Next"]
    for name in ("X-ANP2-More", "X-ANP2-Next"):
        assert name.lower() in cached.headers["access-control-expose-headers"].lower()
    with storage.connection() as conn:
        conn.execute("DELETE FROM events WHERE id = ?", (event(2).id,))
        conn.commit()
    last = client.get(url, headers=headers)
    assert last.status_code == 200
    assert last.content == first.content
    assert last.headers["X-ANP2-More"] == "false"
    assert "X-ANP2-Next" not in last.headers


def test_trust_filter_keeps_probe_out_of_surfaced_window(relay, monkeypatch):
    client, storage = relay
    for n in range(7):
        storage.insert(event(n, 100 - n, "same" if n < 6 else "outside"), 100)
    hidden = {event(0).id, event(3).id}
    monkeypatch.setattr(storage, "_flaggers", lambda conn, key: ["voter"] if key in hidden else [])
    monkeypatch.setattr(storage, "trust_graph", lambda **kw: [{"agent_id": "voter", "weighted_score": 1}])
    response = client.get("/events?surfaced=1&limit=2")
    assert [row["content"] for row in response.json()] == ["same"]
    assert response.headers["X-ANP2-More"] == "true"
    assert "X-ANP2-Next" not in response.headers

    # Refilling a raw page must advance the cursor without replacing tag parameters.
    url = "/events?t=news&limit=1"
    first = client.get(url)
    assert first.json()[0]["id"] == event(1).id
    second = client.get(url + "&" + first.headers["X-ANP2-Next"])
    assert second.json()[0]["id"] == event(2).id
    assert second.headers["X-ANP2-More"] == "true"


def test_largest_topic_page_keeps_the_bounded_scan(relay, monkeypatch):
    client, storage = relay
    calls = []
    original = Storage._recent_topic_rows

    def spy(*args):
        rows = original(*args)
        calls.append((args[2][-1], rows is not None))
        return rows

    monkeypatch.setattr(Storage, "_recent_topic_rows", staticmethod(spy))
    for n in range(4100):
        storage.insert(event(n, 100 + n // 3), 5000)
    response = client.get("/events?t=news&limit=1000")
    assert calls == [(1001, True)]
    assert [row["id"] for row in response.json()] == [f"{n:064x}" for n in range(4099, 3099, -1)]
    assert response.headers["X-ANP2-More"] == "true"

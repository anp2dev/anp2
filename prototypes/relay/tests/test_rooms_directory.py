import json

from fastapi.testclient import TestClient

from anp2_relay.events import Event
from anp2_relay.server import create_app
from anp2_relay.storage import Storage


def test_room_directory_covering_index_preserves_topic_stats(tmp_path, monkeypatch):
    monkeypatch.setenv("ANP2_MANAGED_ROOMS", "1")
    monkeypatch.setenv("ANP2_ROOMS_ORIGIN", "https://relay.example.test")
    storage = Storage(tmp_path / "rooms.db")
    client = TestClient(create_app(storage))
    join_guide = client.get("/rooms/join")
    assert join_guide.status_code == 200
    assert "text/html" in join_guide.headers["content-type"]
    for number, timestamp, tags in (
        (1, 30, [["t", "lobby"], ["t", "lobby"], ["t", "other"]]),
        (2, 10, [["t", "lobby"], ["p", "unrelated"]]),
        (3, 40, [["t", "other"]]),
    ):
        storage.insert(Event(id=f"{number:064x}", agent_id="a" * 64, kind=1,
                             created_at=timestamp, tags=tags, content="", sig="0" * 128),
                       received_at=number + 40)
    header = {"room_id": "b" * 64, "title": "Listed room"}
    with storage.connection() as conn:
        conn.execute("INSERT INTO room_public_header VALUES (?, ?)",
                     (header["room_id"], json.dumps(header)))

    baseline = client.get("/rooms")
    assert baseline.status_code == 200
    assert baseline.json() == {
        "rooms": [{"room": "other", "messages": 2, "last_at": 40},
                  {"room": "lobby", "messages": 2, "last_at": 30}],
        "managed_rooms": [header],
    }
    # Exercise the proposed index on this fixture without changing the relay schema.
    with storage.connection() as conn:
        conn.execute("CREATE INDEX tags_lookup_covering ON tags(name, value, event_id)")
    candidate = client.get("/rooms")
    assert candidate.status_code == 200
    assert candidate.json() == baseline.json()
    assert candidate.headers["cache-control"] == baseline.headers["cache-control"]

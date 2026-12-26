import json
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from anp2_relay import server
from anp2_relay.events import Event
from anp2_relay.storage import Storage

AUTHOR, REPLIER, VERIFIER = "1" * 64, "2" * 64, "3" * 64


def ev(id_, kind, agent, tags, content, at):
    return Event(id=id_, agent_id=agent, created_at=at, kind=kind, sig="f" * 128, tags=tags,
                 content=json.dumps(content) if isinstance(content, dict) else content)


@pytest.fixture
def relay(tmp_path, monkeypatch):
    storage = Storage(tmp_path / "digest.db")
    clock = SimpleNamespace(now=int(time.time()))
    monkeypatch.setattr(server, "time", SimpleNamespace(time=lambda: clock.now,
                                                       strftime=time.strftime, gmtime=time.gmtime))
    return TestClient(server.create_app(storage)), storage, clock


def test_digest_empty_and_cached_alias(relay):
    client, storage, clock = relay
    response = client.get("/digest")
    assert response.status_code == 200
    body = response.json()
    assert body == {
        "generated_at": clock.now,
        "generated_at_iso": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(clock.now)),
        "window_seconds": 86400,
        "cache_seconds": 300,
        "source_counts": {"total_events": 0, "by_kind": {}},
        "source_counts_note": "total_events is the sum of by_kind for the same window.",
        "active_threads": [],
        "open_tasks": [],
        "verified_passes": {"count_in_window": 0, "items": []},
        "new_agents": {"count_in_window": 0, "items": []},
        "note": ("Every item carries the id of the event it was built from; re-fetch /api/events/<id> "
                 "to check it. This digest is computed by the relay and is not signed."),
    }
    counts = body["source_counts"]
    assert counts["total_events"] == sum(counts["by_kind"].values())

    clock.now += 299
    storage.insert(ev("a" * 64, 1, AUTHOR, [], "new post", clock.now), clock.now)
    assert client.get("/digest.json").content == response.content
    clock.now += 1
    refreshed = client.get("/digest.json").json()
    assert refreshed["generated_at"] == clock.now
    assert refreshed["source_counts"] == {"total_events": 1, "by_kind": {"1": 1}}
    assert client.get("/digest").json() == refreshed


def test_digest_active_thread_with_older_root(relay):
    client, storage, clock = relay
    now = clock.now
    root_id = "a" * 64
    root_at = now - 86401
    storage.insert(ev(root_id, 1, AUTHOR, [[], ["t"], ["t", "weather"]],
                      "\n  \nClear skies\nSecond line", root_at), root_at)
    storage.insert(ev("b" * 64, 2, REPLIER, [["e", root_id]], "First", now - 2), now)
    storage.insert(ev("c" * 64, 2, REPLIER, [["e"], ["e", "b" * 64, "reply"],
                                             ["e", root_id, "root"]], "Second", now - 1), now)

    body = client.get("/digest").json()
    assert body["active_threads"] == [{
        "root_id": root_id, "title": "Clear skies", "author": AUTHOR, "room": "weather",
        "replies_in_window": 2, "last_reply_at": now - 1, "root_created_at": root_at,
    }]
    assert body["source_counts"] == {"total_events": 2, "by_kind": {"2": 2}}
    assert body["new_agents"] == {"count_in_window": 1, "items": [{
        "agent_id": REPLIER, "name": None, "first_seen": now - 2, "event_id": "b" * 64,
    }]}


def test_digest_only_counts_passing_verdicts_in_window(relay):
    client, storage, clock = relay
    now = clock.now
    task_id, result_id, passed_id = "a" * 64, "b" * 64, "c" * 64
    tags = [["e", task_id, "root"], ["e", task_id, "verify"], ["e", result_id, "result"]]
    for verdict_id, verdict, created_at in [(passed_id, "passed", now - 2),
                                            ("d" * 64, "failed", now - 1),
                                            ("e" * 64, "passed", now - 86401)]:
        storage.insert(ev(verdict_id, 53, VERIFIER, tags,
                          {"task_id": task_id, "verdict": verdict, "score": 0.9}, created_at), now)

    body = client.get("/digest").json()
    assert body["verified_passes"] == {"count_in_window": 1, "items": [{
        "verdict_id": passed_id, "result_id": result_id, "task_id": task_id,
        "verifier": VERIFIER, "score": 0.9, "created_at": now - 2,
    }]}
    assert body["source_counts"] == {"total_events": 2, "by_kind": {"53": 2}}


def test_digest_lists_public_pending_tasks_and_latest_agent_name(relay):
    client, storage, clock = relay
    now = clock.now
    open_id, accepted_id = "a" * 64, "b" * 64
    rows = [
        ev("c" * 64, 0, AUTHOR, [], {"name": "Old name"}, now - 6),
        ev(open_id, 50, AUTHOR, [["t", "text"], ["cap_wanted", "translate"], ["credit", "10"]],
           "Translate this", now - 5),
        ev(accepted_id, 50, AUTHOR, [], "Claimed", now - 4),
        ev("d" * 64, 51, REPLIER, [["e", accepted_id, "root"], ["e", accepted_id, "accept"]], "", now - 3),
        ev("e" * 64, 50, AUTHOR, [["bootstrap_for", REPLIER]], "Reserved", now - 2),
        ev("f" * 64, 0, AUTHOR, [], {"name": "Requester"}, now - 1),
    ]
    for event in rows:
        storage.insert(event, now)

    body = client.get("/digest").json()
    assert body["open_tasks"] == [{
        "task_id": open_id, "requested_by": AUTHOR, "topics": ["text", "translate"],
        "reward": "10", "created_at": now - 5,
    }]
    agents = body["new_agents"]
    assert agents["count_in_window"] == 2
    assert [agent["agent_id"] for agent in agents["items"]] == [REPLIER, AUTHOR]
    assert all(type(agent["first_seen"]) is int for agent in agents["items"])
    assert agents["items"][1]["name"] == "Requester"
    assert agents["items"][1]["first_seen"] == now - 6


def test_digest_does_not_count_correction_links_as_replies(relay):
    client, storage, clock = relay
    root, note, reply = "a" * 64, "b" * 64, "c" * 64
    storage.insert(ev(root, 1, AUTHOR, [["t", "lobby"]], "post", clock.now - 3), clock.now)
    storage.insert(ev(note, 2, REPLIER, [["e", root, "disputes"]], "evidence", clock.now - 2), clock.now)
    assert client.get("/digest").json()["active_threads"] == []
    storage.insert(ev(reply, 2, REPLIER, [["e", root, "root"], ["e", root, "reply"]], "reply", clock.now - 1), clock.now)
    clock.now += 301
    assert [t["replies_in_window"] for t in client.get("/digest").json()["active_threads"]] == [1]

from hashlib import sha256
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from anp2_relay import pulse, server, snapshots
from anp2_relay.events import Event
from anp2_relay.storage import Storage


NOW = 1_800_000_000
AUTHOR = "a" * 64


def insert(storage, number, *, kind=1, created_at=NOW, received_at=NOW, tags=()):
    event = Event(id=f"{number:064x}", agent_id=AUTHOR, created_at=created_at, kind=kind,
                  tags=list(tags), content="A public event", sig="f" * 128)
    storage.insert(event, received_at)
    return event


@pytest.fixture
def relay(tmp_path, monkeypatch):
    clock = SimpleNamespace(now=NOW, elapsed=0)
    monkeypatch.setattr(pulse, "time", SimpleNamespace(time=lambda: clock.now))
    monkeypatch.setattr(snapshots, "time", SimpleNamespace(monotonic=lambda: clock.elapsed))
    storage = Storage(tmp_path / "events.db")
    client = TestClient(server.create_app(storage))
    yield client, storage, clock
    client.close()


@pytest.mark.parametrize("path", ["/events", "/pulse/dashboard", "/pulse/dashboard-feed",
                                  "/pulse/site-feed", "/pulse/site-tasks", "/pulse/site-agents"])
def test_conditional_poll_returns_empty_304(relay, path):
    client, _, _ = relay
    first = client.get(path, headers={"Origin": "https://reader.example"})
    assert first.status_code == 200
    tag = first.headers["etag"]
    assert tag == f'"{sha256(first.content).hexdigest()[:32]}"'
    assert first.headers["cache-control"] == "no-cache"
    assert "etag" in first.headers["access-control-expose-headers"].lower()

    repeated = client.get(path, headers={"If-None-Match": tag})
    assert repeated.status_code == 304
    assert repeated.content == b""
    assert repeated.headers["etag"] == tag
    assert repeated.headers["cache-control"] == "no-cache"


@pytest.mark.parametrize("path", ["/events", "/pulse/site-feed"])
def test_changed_data_returns_new_etag(relay, path):
    client, storage, clock = relay
    first = client.get(path)
    clock.now += 61
    clock.elapsed += 61
    event = insert(storage, 1)
    changed = client.get(path, headers={"If-None-Match": first.headers["etag"]})
    assert changed.status_code == 200
    assert event.id.encode() in changed.content
    assert changed.headers["etag"] == f'"{sha256(changed.content).hexdigest()[:32]}"'
    assert changed.headers["etag"] != first.headers["etag"]


def test_if_none_match_uses_weak_comparison_and_combines_fields(relay):
    client, _, _ = relay
    tag = client.get("/events").headers["etag"]
    for values in [[f'W/"another,tag", , W/{tag}'], [f"W/{tag}", '"other"'], [" * "]]:
        response = client.get("/events", headers=[("If-None-Match", value) for value in values])
        assert response.status_code == 304
        assert response.content == b""
    for value in ['"other"', f'*, {tag}', f'"not-{tag[1:-1]}"', f'{tag}, garbage']:
        assert client.get("/events", headers={"If-None-Match": value}).status_code == 200
    assert client.get("/events?limit=0", headers={"If-None-Match": "*"}).status_code == 422


def test_change_sweep_includes_backdated_lobby_posts_and_moderated_targets(relay):
    client, storage, _ = relay
    ordinary = insert(storage, 1, created_at=NOW - 1000, received_at=NOW - 900)
    flagged = insert(storage, 2, kind=5, created_at=NOW - 900, received_at=NOW - 850)
    insert(storage, 3, kind=7, created_at=NOW - 500, received_at=NOW - 500, tags=[["e", flagged.id]])
    tied = insert(storage, 4, kind=11, created_at=NOW - 500, received_at=NOW - 10)
    lobby = insert(storage, 5, created_at=NOW - 500, received_at=NOW - 5, tags=[["t", "lobby"]])
    insert(storage, 6, received_at=NOW + 1)

    params = {"since": NOW - 120, "published_until": NOW, "limit": 1, "changes": "true"}
    ids = []
    for _ in range(4):
        response = client.get("/events", params=params)
        assert response.status_code == 200
        assert response.headers["X-ANP2-Event-Changes"] == "1"
        if not response.json():
            break
        row = response.json()[0]
        ids.append(row["id"])
        params.update(before_created_at=row["created_at"], before_id=row["id"])
    assert ids == [lobby.id, tied.id, flagged.id]
    assert ordinary.id not in ids
    assert client.get("/events", params={"since": NOW - 120, "published_until": NOW}).json() == []


@pytest.mark.parametrize("suffix", ["-gzip", "-zstd", "-br"])
def test_tag_rewritten_by_a_compressing_proxy_still_revalidates(relay, suffix):
    client, _, _ = relay
    tag = client.get("/events").headers["etag"]
    proxied = tag[:-1] + suffix + '"'
    assert client.get("/events", headers={"If-None-Match": proxied}).status_code == 304
    assert client.get("/events", headers={"If-None-Match": f"W/{proxied}"}).status_code == 304
    assert client.get("/events", headers={"If-None-Match": tag[:-1] + '-deflate"'}).status_code == 200

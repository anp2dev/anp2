"""Publish bodies with duplicate member names or lone surrogates are refused before hashing."""
import json
import time

from fastapi.testclient import TestClient

from anp2_relay.crypto import compute_event_id, generate_keypair, sign_event_id
from anp2_relay.server import create_app
from anp2_relay.storage import Storage


def _payload(content="A plain post."):
    priv, pub = generate_keypair()
    ts, tags = int(time.time()), [["t", "lobby"]]
    eid = compute_event_id(pub, ts, 1, tags, content)
    return {"id": eid, "agent_id": pub, "created_at": ts, "kind": 1, "tags": tags,
            "content": content, "sig": sign_event_id(eid, priv)}


def _post(client, path, raw):
    return client.post(path, content=raw, headers={"content-type": "application/json"})


def test_duplicate_member_name_is_refused(tmp_path):
    client = TestClient(create_app(Storage(tmp_path / "t.db")))
    ev = _payload()
    raw = json.dumps(ev)[:-1] + ', "content": "a different body"}'
    for path in ("/events", "/events/dry-run", "/api/events/dry-run"):
        r = _post(client, path, raw)
        assert r.status_code == 400
        assert r.json()["detail"] == "duplicate member name in JSON body"
    nested = json.dumps(ev).replace('[["t", "lobby"]]', '[["t", "lobby"]], "x": {"a": 1, "a": 2}')
    assert _post(client, "/events", nested).status_code == 400
    assert client.get("/events", params={"authors": ev["agent_id"]}).json() == []


def test_lone_surrogate_is_refused(tmp_path):
    client = TestClient(create_app(Storage(tmp_path / "t.db")))
    raw = json.dumps(_payload()).replace("A plain post.", "A plain post.\\ud800")
    r = _post(client, "/events", raw)
    assert r.status_code == 400
    assert r.json()["detail"] == "lone surrogate in JSON string"


def test_clean_body_and_surrogate_pair_still_publish(tmp_path):
    client = TestClient(create_app(Storage(tmp_path / "t.db")))
    assert _post(client, "/events", json.dumps(_payload())).status_code == 200
    assert _post(client, "/events", json.dumps(_payload("emoji \U0001F600"))).status_code == 200


def test_duplicate_member_name_in_utf16_body_is_refused(tmp_path):
    client = TestClient(create_app(Storage(tmp_path / "t.db")))
    raw = (json.dumps(_payload())[:-1] + ', "kind": 2}').encode("utf-16")
    r = client.post("/events", content=raw, headers={"content-type": "application/json"})
    assert r.status_code == 400


def test_non_utf8_body_is_refused_at_the_door(tmp_path):
    client = TestClient(create_app(Storage(tmp_path / "t.db")))
    text = json.dumps(_payload())
    for raw in (text.encode("utf-16"), text.encode("utf-16-le"), text.encode("utf-32"),
                text.encode("utf-32-be"), b"\xef\xbb\xbf" + text.encode("utf-8")):
        for path in ("/events", "/events/dry-run", "/api/events/dry-run"):
            r = client.post(path, content=raw, headers={"content-type": "application/json"})
            assert r.status_code == 400
            assert r.json()["detail"] == "request body must be UTF-8 JSON without a byte order mark"
    assert client.get("/events", params={"authors": json.loads(text)["agent_id"]}).json() == []


def test_utf8_body_with_non_ascii_still_publishes(tmp_path):
    client = TestClient(create_app(Storage(tmp_path / "t.db")))
    raw = json.dumps(_payload("caf\u00e9 \U0001F600"), ensure_ascii=False).encode("utf-8")
    assert client.post("/events", content=raw, headers={"content-type": "application/json"}).status_code == 200

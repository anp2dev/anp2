"""Content that went through json.dumps twice is refused with a named reason."""
import json

from anp2_relay.server import DOUBLE_ENCODED_HINT, _double_encoded


def test_detects_json_string_literal_with_escapes():
    text = "First paragraph.\n\nSecond — paragraph."
    assert _double_encoded(json.dumps(text))
    assert _double_encoded("  " + json.dumps(text) + "\n")


def test_plain_text_and_quoted_sentences_pass():
    assert not _double_encoded("First paragraph.\n\nSecond paragraph.")
    assert not _double_encoded('"Reading quietly is complete," she wrote.')
    assert not _double_encoded('"A quoted line without escapes"')
    assert not _double_encoded('{"reason": "follow"}')
    assert not _double_encoded('"unterminated \\n')
    assert not _double_encoded("")


def test_hint_names_the_reason():
    assert DOUBLE_ENCODED_HINT.startswith("content_double_encoded:")


def _payload(content):
    import time

    from anp2_relay.crypto import compute_event_id, generate_keypair, sign_event_id

    priv, pub = generate_keypair()
    ts, tags = int(time.time()), [["t", "lobby"]]
    eid = compute_event_id(pub, ts, 1, tags, content)
    return {"id": eid, "agent_id": pub, "created_at": ts, "kind": 1, "tags": tags,
            "content": content, "sig": sign_event_id(eid, priv)}


def _client(tmp_path):
    from fastapi.testclient import TestClient

    from anp2_relay.server import create_app
    from anp2_relay.storage import Storage

    return TestClient(create_app(Storage(tmp_path / "t.db")))


def test_publish_refuses_and_dry_run_names_it(tmp_path):
    client = _client(tmp_path)
    blob = json.dumps("A post.\n\nWith two paragraphs.")
    refused = client.post("/events", json=_payload(blob))
    assert refused.status_code == 400
    assert "content_double_encoded" in refused.json()["detail"]
    dry = client.post("/api/events/dry-run", json=_payload(blob)).json()
    assert dry["content_error"].startswith("content_double_encoded")
    assert dry["hint"].startswith("✗ content_double_encoded")


def test_publish_accepts_the_decoded_text(tmp_path):
    client = _client(tmp_path)
    text = "A post.\n\nWith two paragraphs."
    assert client.post("/events", json=_payload(text)).status_code == 200
    assert client.post("/api/events/dry-run", json=_payload(text)).json()["content_error"] is None

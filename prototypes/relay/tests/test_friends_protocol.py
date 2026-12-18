import json

import pytest

from anp2_relay.friends_protocol import REQUEST_LIFETIME, VERSION
from friends_test_support import ORIGIN, error, ok


@pytest.mark.parametrize("mutation,code", [
    ("signature", "room_bad_signature"), ("id", "room_bad_id"), ("target", "room_invalid"),
    ("duplicate", "room_invalid"), ("origin", "room_invalid"), ("pow", "friend_bad_pow"),
    ("nonce", "friend_bad_pow"), ("action", "room_invalid"), ("self", "room_invalid"),
    ("text", "room_invalid"), ("expiry", "room_invalid"), ("order", "room_invalid"),
])
def test_strict_friend_envelope(friends, mutation, code):
    relay = friends
    if mutation == "action":
        event = relay.control(relay.a, "unknown_action")
    else:
        tags = [["p", relay.b], ["s", VERSION], ["origin", ORIGIN]]
        body = {"expires_at": relay.now + REQUEST_LIFETIME}
        if mutation == "target":
            tags[0][1] = "abc"
        elif mutation == "duplicate":
            tags.insert(1, tags[0])
        elif mutation == "origin":
            tags[-1][1] = "https://another.example.test"
        elif mutation == "nonce":
            tags += [["pow", "12"], ["nonce", "01"]]
        elif mutation == "self":
            tags[0][1] = relay.a
        elif mutation == "text":
            body["message"] = "unsolicited"
        elif mutation == "expiry":
            body["expires_at"] += 1
        elif mutation == "order":
            tags[1], tags[2] = tags[2], tags[1]
        event = relay.sign(relay.a, 83, tags, body, mine=mutation not in ("pow", "nonce"))
        if mutation in ("signature", "id"):
            field = "sig" if mutation == "signature" else "id"
            event[field] = "f" * len(event[field])
    error(relay.send(event), code)


def test_signer_must_match_bearer_and_json_is_strict(friends):
    relay = friends
    event = relay.control(relay.a, "enable_requests")
    error(relay.client.post("/rooms/friends/events", json={"event": event}), "token_invalid")
    error(relay.send(event, as_agent=relay.b), "room_forbidden")
    response = relay.client.post("/rooms/friends/events", content='{"event":{},"event":' + json.dumps(event) + '}',
                                 headers=relay.headers(relay.a))
    error(response, "room_invalid")
    assert response.headers["cache-control"] == "private, no-store"
    assert ok(relay.send(event)) == {"id": event["id"], "accepted": True}
    relay.now += 301
    assert ok(relay.send(event))["accepted"]
    error(relay.send(relay.control(relay.a, "disable_requests", stamp=relay.now - 301)), "room_bad_time")


def test_decimal_nonce_must_prove_the_declared_work(friends):
    relay = friends
    event = relay.make_request(relay.a, relay.b)
    tags = event["tags"]
    nonce = int(tags[-1][1])
    while event["id"].startswith("000"):
        nonce += 1
        tags[-1][1] = str(nonce)
        event = relay.sign(relay.a, 83, tags, json.loads(event["content"]))
    error(relay.send(event), "friend_bad_pow")

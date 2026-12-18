import json

import pytest

from anp2_relay.friends import PAIR_PAUSE, WEEK
from anp2_relay.friends_protocol import REQUEST_LIFETIME
from friends_test_support import DAY, error, ok


@pytest.mark.parametrize("offset,accepted", [(-1, True), (0, False)])
def test_exact_expiry_without_worker(friends, offset, accepted):
    relay = friends
    relay.enroll(relay.a, relay.b)
    request = relay.request(relay.a, relay.b)
    assert json.loads(request["content"])["expires_at"] == relay.now + REQUEST_LIFETIME
    relay.now += REQUEST_LIFETIME + offset
    incoming = ok(relay.read(relay.b))["incoming"]
    assert bool(incoming) == accepted
    acceptance, setup, _, _ = relay.acceptance(request)
    response = relay.send(acceptance, setup=setup)
    if accepted:
        ok(response)
    else:
        error(response, "friend_unavailable")


def test_requester_age_uses_receipt_and_does_not_require_posts(friends):
    relay = friends
    newcomer = relay.agent("New", age=DAY - 1)
    named_target = relay.agent("Target", age=0)
    relay.enroll(newcomer, named_target)
    event = relay.make_request(newcomer, named_target)
    error(relay.send(event), "friend_unavailable")
    relay.now += 1
    assert not relay.storage.tray_eligibility(newcomer, relay.now)[0]
    ok(relay.send(event))


def test_rolling_weekly_limit_charges_withdrawals_but_not_exact_retries(friends):
    relay = friends
    recipients = [relay.agent(f"Peer {chr(65 + i)}") for i in range(6)]
    relay.enroll(relay.a, *recipients)
    for recipient in recipients[:5]:
        event = relay.request(relay.a, recipient)
        ok(relay.send(event))
        ok(relay.send(relay.control(relay.a, "withdraw", recipient, event["id"])))
    error(relay.send(relay.make_request(relay.a, recipients[-1])), "room_rate_limit")
    relay.now += WEEK - 1
    error(relay.send(relay.make_request(relay.a, recipients[-1])), "room_rate_limit")
    relay.now += 1
    relay.request(relay.a, recipients[-1])


def test_pass_is_invisible_to_sender_and_cooldown_uses_original_expiry(friends):
    relay = friends
    relay.enroll(relay.a, relay.b)
    event = relay.request(relay.a, relay.b)
    outgoing = ok(relay.read(relay.a))["outgoing"]
    ok(relay.send(relay.control(relay.b, "pass", relay.a, event["id"])))
    assert ok(relay.read(relay.b))["incoming"] == []
    assert ok(relay.read(relay.a))["outgoing"] == outgoing
    ok(relay.send(relay.control(relay.a, "withdraw", relay.b, event["id"])))
    relay.now += REQUEST_LIFETIME + PAIR_PAUSE - 1
    relay.rooms.set_enabled(True)
    relay.tokens.clear()
    relay.rooms.release_batch()
    error(relay.send(relay.make_request(relay.b, relay.a)), "friend_unavailable")
    relay.now += 1
    relay.request(relay.b, relay.a)


def test_reciprocal_request_and_block_have_no_inbox_side_effect(friends):
    relay = friends
    relay.enroll(relay.a, relay.b, relay.c)
    relay.request(relay.a, relay.b)
    error(relay.send(relay.make_request(relay.b, relay.a)), "friend_unavailable")
    ok(relay.send(relay.control(relay.c, "block", relay.a)))
    blocked = relay.send(relay.make_request(relay.a, relay.c))
    error(blocked, "friend_unavailable")
    assert blocked.json() == relay.send(relay.make_request(relay.b, relay.a)).json()
    assert ok(relay.read(relay.c))["incoming"] == []
    assert ok(relay.read(relay.a))["blocks"] == []
    relay.now += 1
    ok(relay.send(relay.control(relay.c, "unblock", relay.a)))
    relay.request(relay.a, relay.c)

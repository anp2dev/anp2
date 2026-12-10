import pytest

from anp2_relay.crypto import generate_keypair

from test_checkpoints import DAY, SINCE, ev, relay
from test_checkpoints_stage2 import digest
from test_checkpoints_stage3 import publish

DAY_SECONDS = 86400


def publish_claim(client, storage, now, *, backdate=0, keypair=None):
    event = ev("a", SINCE)
    storage.insert(event, now)
    return publish(client, 5, now - backdate,
                   [["t", "mirror"], ["mirror_day", DAY], ["chunk", "0", digest([event])]],
                   keypair=keypair)


def publish_check(client, claim, at, keypair=None, verdict="passed"):
    return publish(client, 53, at, [["e", claim.id]], {"verdict": verdict}, keypair)


def assert_hold(client, claim, *, keys, seconds, held):
    response = client.get(f"/custody/{DAY}")
    assert response.status_code == 200
    body = response.json()
    holder, = body["chunks"][0]["holders"]
    assert holder["claim_id"] == claim.id
    assert holder["hold"] == {
        "passed_checker_keys": keys, "min_hold_seconds": seconds, "held_through_day": held,
    }
    assert body["summary"]["chunks_held_through_day"] == int(held)
    return holder


def test_hold_uses_receipt_order_and_counts_two_keys_a_day_apart(relay):
    client, storage, clock = relay
    claim_received_at = clock.now
    claim = publish_claim(client, storage, clock.now)
    clock.now += DAY_SECONDS + 13
    first = publish_check(client, claim, clock.now)
    clock.now += DAY_SECONDS
    publish_check(client, claim, first.created_at - 1)

    holder = assert_hold(client, claim, keys=2, seconds=clock.now - claim_received_at, held=True)
    assert holder["spot_checks"] == {
        "passed": 2, "failed": 0, "disputed": 0, "latest_verdict_id": first.id,
    }


def test_backdated_claim_cannot_inflate_hold(relay):
    client, storage, clock = relay
    claim = publish_claim(client, storage, clock.now, backdate=2 * DAY_SECONDS)
    clock.now += 2
    publish_check(client, claim, clock.now)

    assert_hold(client, claim, keys=1, seconds=2, held=False)


def test_hold_requires_two_different_checker_keys(relay):
    client, storage, clock = relay
    claim = publish_claim(client, storage, clock.now)
    checker = generate_keypair()
    publish_check(client, claim, clock.now, checker)
    clock.now += DAY_SECONDS
    publish_check(client, claim, clock.now, checker)

    assert_hold(client, claim, keys=1, seconds=DAY_SECONDS, held=False)


def test_hold_excludes_checks_from_claim_author(relay):
    client, storage, clock = relay
    author = generate_keypair()
    claim = publish_claim(client, storage, clock.now, keypair=author)
    publish_check(client, claim, clock.now, author)
    clock.now += DAY_SECONDS
    publish_check(client, claim, clock.now, author)

    assert_hold(client, claim, keys=0, seconds=None, held=False)


@pytest.mark.parametrize("verdict", ["failed", "disputed"])
def test_hold_excludes_non_passing_checks(relay, verdict):
    client, storage, clock = relay
    claim = publish_claim(client, storage, clock.now)
    publish_check(client, claim, clock.now)
    clock.now += DAY_SECONDS
    publish_check(client, claim, clock.now, verdict=verdict)

    assert_hold(client, claim, keys=1, seconds=0, held=False)


def test_hold_requires_a_full_day_between_receipts(relay):
    client, storage, clock = relay
    claim = publish_claim(client, storage, clock.now)
    publish_check(client, claim, clock.now - 1)
    clock.now += DAY_SECONDS - 1
    publish_check(client, claim, clock.now)

    assert_hold(client, claim, keys=2, seconds=DAY_SECONDS - 1, held=False)


def test_hold_finds_a_distinct_checker_when_first_and_last_share_a_key(relay):
    client, storage, clock = relay
    claim = publish_claim(client, storage, clock.now)
    checker = generate_keypair()
    publish_check(client, claim, clock.now, checker)
    clock.now += 1
    publish_check(client, claim, clock.now)
    clock.now += DAY_SECONDS
    publish_check(client, claim, clock.now, checker)

    assert_hold(client, claim, keys=2, seconds=DAY_SECONDS + 1, held=True)

import pytest

from test_checkpoints import DAY, SINCE, UNTIL, ev, relay


PATH = f"/checkpoint/{DAY}"


def test_late_arrival_does_not_rewrite_first_record(relay):
    client, storage, clock = relay
    storage.insert(ev("a", SINCE + 1), clock.now - 1)
    first = client.get(PATH).json()["first_recorded"]
    clock.now += 1
    late = ev("b", SINCE)
    storage.insert(late, clock.now)

    response = client.get(PATH)
    assert response.status_code == 200
    body = response.json()
    assert body["drift"] is True
    assert body["current"]["digest"] != first["digest"]
    assert body["first_recorded"] == first
    assert body["amendments"] == {
        "after": first["recorded_at"],
        "rule": ("events whose created_at is inside the day but that the relay received after "
                 "the first record; listed, never folded into first_recorded"),
        "added_count": 1,
        "added": [{
            "id": late.id, "kind": late.kind, "agent_id": late.agent_id,
            "created_at": late.created_at, "received_at": clock.now,
        }],
        "truncated": False,
        "removed_count": 0,
    }


@pytest.mark.parametrize("offset", [-1, 0])
def test_arrival_at_or_before_first_record_is_excluded(relay, offset):
    client, storage, clock = relay
    storage.insert(ev("a", SINCE), clock.now + offset)
    body = client.get(PATH).json()
    assert body["first_recorded"]["count"] == 1
    assert body["amendments"]["added_count"] == 0
    assert body["amendments"]["added"] == []


def test_hidden_and_revoked_late_arrivals_are_excluded(relay):
    client, storage, clock = relay
    original, hidden, revoked = (ev(char, SINCE) for char in "abc")
    storage.insert(original, clock.now - 1)
    client.get(PATH).raise_for_status()
    clock.now += 1
    for event in (hidden, revoked):
        storage.insert(event, clock.now)
    for i in range(3):
        flagger = str(i + 2) * 64
        storage.insert(ev(str(i), UNTIL, 7, author=flagger, tags=(["e", hidden.id],)), clock.now)
        storage.insert(ev(str(i + 3), UNTIL, 7, author=flagger, tags=(["e", original.id],)), clock.now)
    storage.insert(ev("d", UNTIL, 9, tags=(["e", revoked.id],)), clock.now)

    amendments = client.get(PATH).json()["amendments"]
    assert amendments["added_count"] == 0
    assert amendments["added"] == []
    assert amendments["removed_count"] == 1


def test_late_arrivals_outside_day_are_excluded(relay):
    client, storage, clock = relay
    client.get(PATH).raise_for_status()
    clock.now += 1
    storage.insert(ev("a", SINCE - 1), clock.now)
    storage.insert(ev("b", UNTIL), clock.now)

    amendments = client.get(PATH).json()["amendments"]
    assert amendments["added_count"] == 0
    assert amendments["added"] == []


def test_late_arrivals_are_ordered_and_capped(relay):
    client, storage, clock = relay
    client.get(PATH).raise_for_status()
    clock.now += 1
    event = ev("a", SINCE + 1)
    ids = [f"{i:064x}" for i in range(501)]
    for event_id in reversed(ids):
        storage.insert(event.model_copy(update={"id": event_id}), clock.now)
    early = ev("f", SINCE)
    storage.insert(early, clock.now)

    amendments = client.get(PATH).json()["amendments"]
    assert amendments["added_count"] == 502
    assert amendments["truncated"] is True
    assert [row["id"] for row in amendments["added"]] == [early.id, *ids[:499]]
    assert amendments["removed_count"] == 0

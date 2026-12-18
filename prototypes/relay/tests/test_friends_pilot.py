import pytest

from anp2_relay.events import Event
from anp2_relay.friends_pilot import measure
from friends_test_support import error, ok


def test_pilot_enrollment_and_active_caps_are_transactional(friends, monkeypatch):
    import anp2_relay.friends as settings

    relay = friends
    monkeypatch.setattr(settings, "PILOT_MAX_KEYS", 2)
    relay.enroll(relay.a, relay.b)
    error(relay.send(relay.control(relay.c, "enable_requests")), "room_capacity")
    relay.now += 1
    ok(relay.send(relay.control(relay.b, "disable_requests")))
    relay.enroll(relay.c)
    error(relay.send(relay.make_request(relay.a, relay.b)), "friend_unavailable")
    monkeypatch.setattr(settings, "PILOT_MAX_KEYS", 3)
    monkeypatch.setattr(settings, "PILOT_MAX_FRIENDS", 1)
    relay.now += 1
    relay.enroll(relay.b)
    relay.activate(relay.request(relay.a, relay.b))
    pending = relay.request(relay.a, relay.c)
    accept, setup, _, _ = relay.acceptance(pending)
    error(relay.send(accept, setup=setup), "room_capacity")
    assert ok(relay.read(relay.c))["incoming"][0]["request"] == pending
    relay.now += 1
    ok(relay.send(relay.control(relay.a, "disable_requests")))
    assert ok(relay.read(relay.c))["incoming"] == []
    assert ok(relay.read(relay.a))["friends"]


@pytest.mark.parametrize("flags", [("ANP2_FRIENDS",), ("ANP2_FRIEND_ROOMS",),
                                  ("ANP2_FRIENDS", "ANP2_FRIEND_ROOMS")])
def test_independent_stop_switches_preserve_reads_and_exit(friends, monkeypatch, flags):
    relay = friends
    acceptance, room, key = relay.activate()
    relay.enroll(relay.c)
    pending = relay.request(relay.a, relay.c)
    for flag in flags:
        monkeypatch.setenv(flag, "off")
    request = relay.send(relay.make_request(relay.b, relay.c))
    if "ANP2_FRIENDS" in flags:
        error(request, "friend_request_paused")
    else:
        ok(request)
    second, setup, _, _ = relay.acceptance(pending)
    error(relay.send(second, setup=setup), "friend_request_paused" if "ANP2_FRIENDS" in flags else "friend_room_paused")
    post = relay.post_room(relay.message(relay.a, room, key))
    if "ANP2_FRIEND_ROOMS" in flags:
        error(post, "friend_room_paused")
    else:
        ok(post)
    assert ok(relay.read(relay.a))["friends"]
    assert ok(relay.client.get("/agents/" + relay.a + "/friends"))["friends"]
    ok(relay.read(relay.b, "/rooms/" + room + "/feed"))
    ok(relay.send(relay.control(relay.b, "end", relay.a, acceptance["id"])))
    ok(relay.send(relay.control(relay.b, "block", relay.a)))
    assert ok(relay.read(relay.b))["archived"][0]["room_id"] == room


def test_exits_have_independent_budget_and_sovereign_checks(friends, monkeypatch):
    relay = friends
    acceptance, _, _ = relay.activate()

    class Saturated:
        def reserve(self, key, now):
            return 60

    relay.rooms.general_limits = (Saturated(),) * 3
    error(relay.send(relay.control(relay.a, "enable_requests", stamp=relay.now - 1)), "room_rate_limit")
    original = relay.rooms.sovereign
    monkeypatch.setattr(relay.rooms, "sovereign",
                        lambda conn: {"frozen": False, "shutdown": True, "banned_agents": []})
    end = relay.control(relay.a, "end", relay.b, acceptance["id"])
    error(relay.send(end), "room_write_unavailable")
    monkeypatch.setattr(relay.rooms, "sovereign", original)
    ok(relay.send(end))


def add_receipt(conn, identity, pair, formed, ended=None):
    conn.execute("INSERT INTO friend_receipt VALUES (?,?,?,?,?,?,?,?)",
                 (identity, "request-" + identity, *sorted(pair), "{}", "{}", formed, ended))


def test_pilot_deduplicates_pairs_requires_two_reciprocal_threads_and_suppresses_small_exits(friends):
    relay = friends
    start, cutoff = relay.now, relay.now + 60
    with relay.storage.connection() as conn:
        add_receipt(conn, "first", (relay.a, relay.b), start + 1, start + 10)
        add_receipt(conn, "renewed", (relay.b, relay.a), start + 20, start + 50)
        add_receipt(conn, "boundary", (relay.b, relay.c), cutoff)

    def public(agent, kind, body, tags, stamp):
        event = relay.sign(agent, kind, tags, body, stamp=stamp)
        relay.storage.insert(Event(**event), stamp)
        return event["id"]

    for index in range(2):
        root = public(relay.a, 1, f"Conversation {index}", [], start + 2)
        reply = public(relay.b, 2, "Reply", [["e", root, "root"], ["e", root, "reply"]], start + 3)
        report = measure(relay.storage, start, cutoff)
        assert report["pairs_formed"] == 1 and report["second_conversations"] == 0
        public(relay.a, 2, "Return reply", [["e", root, "root"], ["e", reply, "reply"]], start + 4)
    report = measure(relay.storage, start, cutoff)
    assert report["pairs_formed"] == 1 and report["second_conversations"] == 1
    assert "exits" not in report and "withheld" in report["exits_note"]


@pytest.mark.parametrize("exits,visible", [(4, False), (5, True), (8, False)])
def test_pilot_suppresses_exit_count_and_its_small_complement(friends, exits, visible):
    relay = friends
    with relay.storage.connection() as conn:
        for index in range(10):
            add_receipt(conn, str(index), ("pair", str(index)), relay.now, relay.now + 1 if index < exits else None)
    report = measure(relay.storage, relay.now, relay.now + 10)
    assert report["pairs_formed"] == 10
    assert ("exits" in report) == visible
    if visible:
        assert report["exits"] == exits

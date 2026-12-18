from concurrent.futures import ThreadPoolExecutor

from anp2_relay.friends import PAIR_PAUSE
from friends_test_support import error, ok


def test_wrong_recipient_and_exact_acceptance_retry(friends):
    relay = friends
    relay.enroll(relay.a, relay.b, relay.c)
    request = relay.request(relay.a, relay.b)
    forged = relay.make_request(relay.a, relay.c)
    forged["id"] = request["id"]
    acceptance, setup, _, _ = relay.acceptance(forged)
    error(relay.send(acceptance, setup=setup), "friend_unavailable")

    acceptance, setup, room, _ = relay.acceptance(request)
    first = ok(relay.send(acceptance, setup=setup))
    relay.now += 301
    assert ok(relay.send(acceptance, setup=setup)) == first
    assert len(ok(relay.read(relay.b, "/rooms/" + room + "/members"))["members"]) == 2
    assert len(ok(relay.client.get("/agents/" + relay.a + "/friends"))["friends"]) == 1


def test_withdraw_accept_race_commits_one_transition(friends):
    relay = friends
    relay.enroll(relay.a, relay.b)
    request = relay.request(relay.a, relay.b)
    acceptance, setup, room, _ = relay.acceptance(request)
    withdrawal = relay.control(relay.a, "withdraw", relay.b, request["id"])
    relay.headers(relay.a)
    relay.headers(relay.b)
    with ThreadPoolExecutor(max_workers=2) as executor:
        accept = executor.submit(relay.send, acceptance, setup=setup)
        withdraw = executor.submit(relay.send, withdrawal)
    assert sorted((accept.result().status_code, withdraw.result().status_code)) == [200, 409]
    with relay.storage.connection() as conn:
        assert bool(conn.execute("SELECT 1 FROM room_state WHERE id=?", (room,)).fetchone()) == (accept.result().status_code == 200)


def test_end_and_post_serialize_and_old_end_cannot_close_renewal(friends):
    relay = friends
    acceptance, room, key = relay.activate()
    end = relay.control(relay.a, "end", relay.b, acceptance["id"])
    post = relay.message(relay.b, room, key)
    with ThreadPoolExecutor(max_workers=2) as executor:
        closed = executor.submit(relay.send, end)
        message = executor.submit(relay.post_room, post)
    ok(closed.result())
    error(relay.post_room(relay.message(relay.b, room, key)), "friend_room_closed")
    feed = ok(relay.read(relay.b, "/rooms/" + room + "/feed"))
    assert len(feed["items"]) == (message.result().status_code == 200)
    public = ok(relay.client.get("/agents/" + relay.a + "/friends"))
    assert public["friends"] == []
    notice = ok(relay.read(relay.b))["notices"]
    assert notice == [{"room_id": room, "message": "This link has ended. Earlier messages remain readable."}]
    assert ok(relay.read(relay.a))["notices"] == []

    relay.now += PAIR_PAUSE
    renewed, same_room, fresh_key = relay.activate(relay.request(relay.b, relay.a), previous_room=room)
    assert same_room == room and fresh_key != key
    stale = relay.control(relay.a, "end", relay.b, acceptance["id"])
    error(relay.send(stale), "friend_unavailable")
    assert ok(relay.client.get("/agents/" + relay.a + "/friends"))["friends"][0]["acceptance_id"] == renewed["id"]


def test_end_and_block_are_atomic(friends):
    relay = friends
    acceptance, _, _ = relay.activate()
    block = relay.control(relay.a, "block", relay.b)
    ok(relay.send(block))
    end = relay.control(relay.a, "end", relay.b, acceptance["id"])
    error(relay.send(end, block=block), "room_conflict")
    assert ok(relay.read(relay.a))["friends"]
    relay.now += 1
    fresh = relay.control(relay.a, "block", relay.b)
    ok(relay.send(end, block=fresh))
    ok(relay.send(end, block=fresh))
    assert ok(relay.read(relay.a))["friends"] == []
    assert ok(relay.read(relay.a))["blocks"] == [relay.b]

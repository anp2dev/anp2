import json

from anp2_relay.friends import PAIR_PAUSE
from anp2_relay.sealed_crypto import anchor, open_key, open_message, seal_key
from friends_test_support import error, ok


def test_encrypted_initial_generation_is_usable_by_both(friends):
    relay = friends
    _, room, key = relay.activate()
    for sender, recipient in ((relay.a, relay.b), (relay.b, relay.a)):
        header = ok(relay.read(recipient, "/rooms/" + room))["encryption"]
        assert header["generation"] == header["first_generation"] == 1
        assert header["key_state"] == "delivered"
        envelopes = ok(relay.read(recipient, "/rooms/" + room + "/keys"))["items"]
        assert len(envelopes) == 1
        delivery = envelopes[0]["event"]
        delivered = open_key(json.loads(delivery["content"]), room, delivery["agent_id"],
                             delivery["created_at"], bytes(relay.keys[recipient]), anchor(key))
        assert delivered == key
        ok(relay.post_room(relay.message(sender, room, key)))
        posted = ok(relay.read(recipient, "/rooms/" + room + "/feed"))["items"][0]["event"]
        assert open_message(json.loads(posted["content"]), delivered)[0]["text"] == "Private conversation"


def test_bad_anchor_or_delivery_rolls_back_all_writes(friends):
    relay = friends
    relay.enroll(relay.a, relay.b)
    request = relay.request(relay.a, relay.b)
    _, setup, _, _ = relay.acceptance(request)
    original = relay.bind(request, setup, setup[0]["id"])
    error(relay.send(original, setup=[setup[0], setup[2], setup[1]]), "room_invalid")
    bad_creation = json.loads(setup[0]["content"])
    bad_creation["generation_key"] = "00" * 32
    bad_first = relay.sign(relay.b, 70, [], bad_creation, mine=True)
    bad_room = bad_first["id"]
    bad_setup = [bad_first] + [
        relay.sign(relay.b, 80, [["r", bad_room]], json.loads(delivery["content"])) for delivery in setup[1:]
    ]
    error(relay.send(relay.bind(request, bad_setup, bad_room), setup=bad_setup), "room_invalid")

    acceptance, bad_setup, room, _ = relay.acceptance(request, deliveries=(relay.a, relay.c))
    error(relay.send(acceptance, setup=bad_setup), "room_invalid")

    _, bad_setup, room, _ = relay.acceptance(request)
    bad = json.loads(bad_setup[2]["content"])
    bad["proof"] = "00" * 64
    bad_setup[2] = relay.sign(relay.b, 80, [["r", room]], bad)
    error(relay.send(relay.bind(request, bad_setup, room), setup=bad_setup), "room_bad_key_proof")
    with relay.storage.connection() as conn:
        for table in ("room_state", "room_occupancy", "room_delivery", "room_event", "friend_receipt", "friend_room"):
            assert conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
    assert ok(relay.read(relay.b))["incoming"][0]["request"] == request
    relay.activate(request)


def test_renewal_preserves_admissions_and_rejects_old_generation(friends):
    relay = friends
    acceptance, room, old_key = relay.activate()
    prefix = "/rooms/" + room
    ok(relay.post_room(relay.message(relay.b, room, old_key)))
    ok(relay.send(relay.control(relay.a, "end", relay.b, acceptance["id"])))
    old_admission = ok(relay.read(relay.a, prefix))["encryption"]["admission_id"]
    relay.now += PAIR_PAUSE
    pending = relay.request(relay.b, relay.a)
    _, renewed_room, new_key = relay.activate(pending, previous_room=room)
    assert room == renewed_room
    header = ok(relay.read(relay.a, prefix))["encryption"]
    assert header["generation"] == 2 and header["admission_id"] == old_admission
    error(relay.post_room(relay.message(relay.b, room, old_key)), "room_generation_invalid")
    ok(relay.post_room(relay.message(relay.a, room, new_key, generation=2)))
    assert len(ok(relay.read(relay.b, prefix + "/feed"))["items"]) == 2
    for member in (relay.a, relay.b):
        assert [item["generation"] for item in ok(relay.read(member, prefix + "/keys"))["items"]] == [2, 1]

    unauthorized = seal_key(new_key, room, 2, relay.a, relay.c, "00" * 32, relay.now)
    event = relay.sign(relay.a, 80, [["r", room]], unauthorized)
    error(relay.post_room({"event": event}), "room_conflict")

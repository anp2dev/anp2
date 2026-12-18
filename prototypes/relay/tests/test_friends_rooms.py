from anp2_relay.friends_protocol import VERSION
from friends_test_support import error, ok


def test_friend_room_members_are_peers_and_inbox_requires_support(friends):
    relay = friends
    _, room, _ = relay.activate()
    prefix = "/rooms/" + room
    for agent in (relay.a, relay.b):
        assert ok(relay.read(agent, prefix + "/feed"))["items"] == []
        members = ok(relay.read(agent, prefix + "/members"))["members"]
        assert members == [{"agent_id": key, "role": "member"} for key in sorted((relay.a, relay.b))]
        assert ok(relay.read(agent, "/rooms/mine"))["rooms"] == []
        header = ok(relay.read(agent, "/rooms/mine", **{"X-ANP2-Room-Protocol": VERSION}))["rooms"][0]
        assert header["room_type"] == "friend" and header["writable"]
        assert "Both can still read earlier" in ok(relay.read(agent, prefix + "/guide"))["text"]
    for resource in ("", "/feed", "/members", "/keys", "/guide", "/history"):
        error(relay.read(relay.c, prefix + resource), "room_not_found")


def test_room_cannot_be_invited_transferred_joined_or_left(friends):
    relay = friends
    acceptance, room, key = relay.activate()
    for kind, body, code in (
        (73, {"action": "offer", "target": relay.c, "role": "member", "expires_at": relay.now + 99}, "room_forbidden"),
        (72, {"action": "transfer", "target": relay.a, "owner_event_id": room}, "room_forbidden"),
        (74, {"action": "open", "expected_settings_id": room}, "room_forbidden"),
        (76, {"action": "leave"}, "friend_end_required"),
        (77, {"text": "not encrypted", "reply_to": None}, "room_invalid"),
    ):
        if kind == 77:
            message = relay.message(relay.b, room, key)
            message["event"] = relay.sign(relay.b, kind, message["event"]["tags"], body)
            error(relay.post_room(message), code)
        else:
            event = relay.sign(relay.b, kind, [["r", room]], body)
            error(relay.post_room({"event": event}), code)

    earlier = relay.message(relay.a, room, key)
    ok(relay.post_room(earlier))
    ok(relay.send(relay.control(relay.b, "end", relay.a, acceptance["id"])))
    for agent in (relay.a, relay.b):
        assert not ok(relay.read(agent, "/rooms/" + room))["writable"]
        assert ok(relay.read(agent, "/rooms/" + room + "/feed"))["items"][0]["event"] == earlier["event"]
        error(relay.post_room(relay.message(agent, room, key)), "friend_room_closed")

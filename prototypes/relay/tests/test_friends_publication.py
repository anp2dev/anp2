import sqlite3

import pytest

from anp2_relay.events import Event
from anp2_relay.rooms_operator import execute
from anp2_relay.rooms_protocol import RoomError
from friends_test_support import error, ok


def test_disclosure_release_and_public_projection_are_blocked(friends):
    relay = friends
    _, room, key = relay.activate()
    post = relay.message(relay.a, room, key)
    message_id = ok(relay.post_room(post))["id"]
    reveal = relay.sign(relay.a, 78, [["r", room]], {"message_id": message_id})
    disclose = relay.sign(relay.a, 82, [["e", message_id]], {"cek": "11" * 32})
    for event in (reveal, disclose):
        error(relay.post_room({"event": event}), "room_forbidden")
    error(relay.client.get("/rooms/reveals/" + message_id), "room_message_not_found")
    error(relay.client.get("/rooms/" + room + "/public-feed"), "room_not_found")

    with relay.rooms.transaction() as conn:
        message = relay.rooms.message(conn, room, message_id)
        with pytest.raises(RoomError, match="room_forbidden"):
            relay.rooms.release(conn, message, relay.now, [])
        with pytest.raises(RoomError, match="room_forbidden"):
            relay.rooms.publication_gate(conn, [Event(**post["event"])])
        state = conn.execute("SELECT * FROM room_state WHERE id=?", (room,)).fetchone()
        relay.rooms.projection(conn, state, {"listed": True}, 2)
        relay.rooms.project_message(conn, message)
        assert not conn.execute("SELECT 1 FROM room_public_header").fetchone()
        assert not conn.execute("SELECT 1 FROM room_public_item").fetchone()
        for sql, args in (
            ("INSERT INTO room_disclosure VALUES (?,?)", (message_id, disclose["id"])),
            ("INSERT INTO room_publication VALUES (?,?)", (message_id, relay.now)),
            ("INSERT INTO room_public_header VALUES (?,?)", (room, "{}")),
            ("UPDATE room_message SET reveal_at=? WHERE id=?", (relay.now, message_id)),
            ("INSERT INTO room_public_item VALUES (?,?,?,NULL)", (room, 1, message_id)),
            ("INSERT INTO room_occupancy VALUES (?,?,'member')", (room, relay.c)),
            ("UPDATE room_occupancy SET role='owner' WHERE room_id=?", (room,)),
            ("DELETE FROM room_admission WHERE room_id=?", (room,)),
        ):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(sql, args)
        with pytest.raises(sqlite3.IntegrityError):
            relay.storage._write_event_rows(conn, Event(**post["event"]), relay.now)
    assert relay.rooms.release_batch() == 0
    assert relay.storage.get_event(message_id) is None


def test_publication_worker_skips_a_corrupted_due_row(friends):
    relay = friends
    _, room, key = relay.activate()
    message_id = ok(relay.post_room(relay.message(relay.a, room, key)))["id"]
    with relay.rooms.transaction() as conn:
        conn.execute("DROP TRIGGER friend_room_message_update")
        conn.execute("UPDATE room_message SET generation=NULL,reveal_at=? WHERE id=?", (relay.now, message_id))
    assert relay.rooms.release_batch() == 0
    assert relay.storage.get_event(message_id) is None


def test_archived_reports_accept_metadata_only(friends):
    relay = friends
    acceptance, room, key = relay.activate()
    message_id = ok(relay.post_room(relay.message(relay.a, room, key)))["id"]
    ok(relay.send(relay.control(relay.a, "end", relay.b, acceptance["id"])))
    tags = [["r", room]]
    body = {"action": "report", "message_id": message_id, "reason": "pressure"}
    error(relay.post_room({"event": relay.sign(relay.b, 79, tags, {**body, "cek": "11" * 32})}), "room_forbidden")
    error(relay.post_room({"event": relay.sign(relay.b, 79, tags, {**body, "reason": "a quotation"})}), "room_forbidden")
    report = relay.sign(relay.b, 79, tags, body)
    ok(relay.post_room({"event": report}))
    review = execute(relay.rooms, {"action": "review", "case_id": report["id"], "actor": "operator", "reason": "review"})
    assert set(review) == {"case"} and review["case"]["evidence"] == "pressure"
    with pytest.raises(RoomError, match="room_forbidden"):
        relay.rooms.intake_case(room, message_id, relay.a, "pressure", "operator", "intake", cek="11" * 32)

from pathlib import Path
import sqlite3

import pytest

from anp2_relay import rooms_sealed
from anp2_relay.friends_protocol import FRIEND_SETTINGS
from anp2_relay.rooms import Rooms
from anp2_relay.rooms_protocol import RoomError
from anp2_relay.server import create_app
from anp2_relay.storage import Storage
from friends_test_support import ORIGIN, ok

SQL = Path(rooms_sealed.__file__).parent


def versions(storage):
    with storage.connection() as conn:
        return [row[0] for row in conn.execute("SELECT version FROM room_schema ORDER BY version")]


def legacy(storage, version):
    with storage.connection() as conn:
        conn.executescript((SQL / "rooms_schema.sql").read_text())
        if version >= 2:
            conn.executescript((SQL / "rooms_sealed.sql").read_text())
        if version >= 3:
            conn.executescript("""
                CREATE UNIQUE INDEX room_message_cek_global
                    ON room_message(cek_commitment) WHERE generation IS NOT NULL;
                CREATE UNIQUE INDEX room_generation_anchor_global ON room_generation(anchor);
                INSERT INTO room_schema VALUES (3);
            """)
        conn.execute("""INSERT INTO room_state(id,settings,settings_id,owner,owner_event_id,head_second,head_id)
                        VALUES ('existing','{}','settings','owner','owner-event',0,'head')""")
        if version >= 2:
            conn.execute("UPDATE room_state SET encrypted=1,generation=1,required_generation=1 WHERE id='existing'")
            conn.execute("INSERT INTO room_generation VALUES ('existing',1,'gen-event','anchor')")


@pytest.mark.parametrize("version", [1, 2, 3])
def test_transactional_repeatable_upgrade_from_existing_rooms(tmp_path, version):
    storage = Storage(tmp_path / "legacy.db")
    legacy(storage, version)
    rooms = Rooms(storage, lambda: set(), (), (), ORIGIN)
    rooms.set_enabled(True)
    rooms.set_enabled(True)
    assert versions(storage) == [1, 2, 3, 4]
    with storage.connection() as conn:
        assert conn.execute("SELECT id,settings FROM room_state WHERE id='existing'").fetchone()[1] == "{}"
        if version >= 2:
            assert conn.execute("SELECT anchor FROM room_generation WHERE room_id='existing'").fetchone()[0] == "anchor"


def test_public_kind_collision_fails_closed_and_leaves_legacy_intact(tmp_path):
    storage = Storage(tmp_path / "collision.db")
    legacy(storage, 1)
    with storage.connection() as conn:
        conn.execute("INSERT INTO events VALUES ('prior','agent',0,83,'[]','','sig',0)")
    with pytest.raises(RoomError, match="friends_schema_unavailable"):
        create_app(storage)
    assert versions(storage) == [1]
    with storage.connection() as conn:
        assert conn.execute("SELECT kind FROM events WHERE id='prior'").fetchone()[0] == 83


def test_conflicting_schema_rolls_back_all_version_steps(tmp_path):
    storage = Storage(tmp_path / "conflict.db")
    legacy(storage, 1)
    with storage.connection() as conn:
        conn.execute("CREATE TABLE friend_receipt (other TEXT)")
    rooms = Rooms(storage, lambda: set(), (), (), ORIGIN)
    with pytest.raises(RoomError, match="friends_schema_unavailable"):
        rooms.set_enabled(True)
    assert versions(storage) == [1]
    with storage.connection() as conn:
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name IN ('friendship','room_generation')").fetchone()


def test_persistence_and_preflight_reject_missing_guard(friends):
    relay = friends
    acceptance, room, _ = relay.activate()
    ok(relay.send(relay.control(relay.a, "end", relay.b, acceptance["id"])))
    relay.rooms.set_enabled(True)
    assert versions(relay.storage) == [1, 2, 3, 4]
    with relay.storage.connection() as conn:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO events VALUES ('reserved','agent',0,86,'[]','','sig',0)")
        conn.execute("DROP TRIGGER friend_room_disclosure_insert")
    with pytest.raises(RoomError, match="friends_schema_unavailable"):
        relay.rooms.set_enabled(False)
    assert versions(relay.storage) == [1, 2, 3, 4]


def test_friend_only_room_creation_requires_an_acceptance_bundle(friends):
    relay = friends
    request = relay.make_request(relay.a, relay.b)
    _, setup, _, _ = relay.acceptance(request)
    assert relay.post_room({"event": setup[0]}).status_code == 400
    normal = relay.sign(relay.b, 70, [], {"settings": FRIEND_SETTINGS, "generation_key": "00" * 32}, mine=True)
    assert relay.post_room({"event": normal}).status_code == 400

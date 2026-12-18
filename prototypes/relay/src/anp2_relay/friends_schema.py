"""Transactional migration and startup checks for the Friends room schema."""

from pathlib import Path
import sqlite3

from .friends_protocol import FRIEND_SETTINGS
from .rooms_protocol import RoomError, check, dump


def schema_statements():
    statement = ""
    for line in Path(__file__).with_name("friends.sql").read_text().splitlines(keepends=True):
        statement += line
        if sqlite3.complete_statement(statement):
            yield statement.strip().rstrip(";")
            statement = ""


def check_reservation(conn):
    check(not conn.execute("SELECT 1 FROM events WHERE kind BETWEEN 83 AND 86 LIMIT 1").fetchone(),
          "friends_schema_unavailable")


def migrate(conn, installed):
    check_reservation(conn)
    if not installed:
        try:
            for statement in schema_statements():
                conn.execute(statement)
        except sqlite3.Error:
            raise RoomError("friends_schema_unavailable") from None


def preflight(conn):
    for statement in schema_statements():
        _, kind, name, _ = statement.split(None, 3)
        row = conn.execute("SELECT sql FROM sqlite_master WHERE name=? AND type=?", (name, kind.lower())).fetchone()
        check(row and row[0] == statement, "friends_schema_unavailable")

    checks = (
        """SELECT 1 FROM friend_room f LEFT JOIN room_state s ON s.id=f.room_id
          LEFT JOIN friendship p USING(key_lo,key_hi)
          LEFT JOIN friend_receipt c ON c.id=f.accept_id
          WHERE s.encrypted IS NOT 1 OR s.settings IS NOT ?
          OR p.key_lo IS NULL OR c.id IS NULL
          OR c.key_lo<>f.key_lo OR c.key_hi<>f.key_hi
          OR (f.closed_id IS NULL AND (p.accept_id IS NOT f.accept_id OR c.ended_at IS NOT NULL))
          OR (f.closed_id IS NOT NULL AND (p.accept_id IS NOT NULL OR c.ended_at IS NULL))
          OR (f.closed_id IS NULL AND (s.required_generation<>s.generation OR s.exhausted<>0))
          OR (f.closed_id IS NOT NULL AND s.exhausted=0 AND NOT EXISTS (
             SELECT 1 FROM room_rotation q WHERE q.room_id=f.room_id
                AND q.generation=s.generation+1 AND q.departure_id=f.closed_id))
          OR NOT EXISTS (SELECT 1 FROM room_event e WHERE e.id=f.room_id AND e.room_id=f.room_id AND e.kind=70)
          OR s.owner NOT IN (f.key_lo,f.key_hi)
          OR (SELECT count(*) FROM room_occupancy o WHERE o.room_id=f.room_id)<>2
          OR (SELECT count(*) FROM room_admission a JOIN room_occupancy o USING(room_id,agent_id)
              WHERE a.room_id=f.room_id AND a.agent_id IN (f.key_lo,f.key_hi) AND o.role='member'
                AND a.first_generation=1 AND a.admission_id=CASE WHEN a.agent_id=s.owner
                      THEN f.room_id ELSE f.request_id END)<>2
          OR (SELECT count(*) FROM room_admission a WHERE a.room_id=f.room_id)<>2
          OR EXISTS (SELECT 1 FROM room_invite i WHERE i.room_id=f.room_id)
          OR EXISTS (SELECT 1 FROM room_application a WHERE a.room_id=f.room_id)
          OR EXISTS (SELECT 1 FROM room_public_header h WHERE h.room_id=f.room_id)
          OR EXISTS (SELECT 1 FROM room_public_item i WHERE i.room_id=f.room_id)
          OR EXISTS (SELECT 1 FROM room_event e WHERE e.room_id=f.room_id AND e.kind NOT IN (70,77,79,80,81))
          OR EXISTS (SELECT 1 FROM room_report r WHERE r.room_id=f.room_id AND r.key_verified=1)
          OR EXISTS (SELECT 1 FROM room_message m WHERE m.room_id=f.room_id AND
             (m.generation IS NULL OR m.initial_reveal_at IS NOT NULL OR m.reveal_at IS NOT NULL
                OR m.published_at IS NOT NULL OR m.show_author<>0))
          OR EXISTS (SELECT 1 FROM room_generation g WHERE g.room_id=f.room_id AND
             (SELECT count(*) FROM room_delivery d JOIN room_admission a USING(room_id,agent_id,admission_id)
              JOIN room_event e ON e.id=d.envelope_id AND e.room_id=d.room_id AND e.kind=80
              WHERE d.room_id=g.room_id AND d.generation=g.generation)<>2)""",
        """SELECT 1 FROM friend_private_event f WHERE EXISTS (SELECT 1 FROM events WHERE id=f.id)
          OR EXISTS (SELECT 1 FROM room_publication WHERE id=f.id)
          OR EXISTS (SELECT 1 FROM room_disclosure WHERE message_id=f.id OR reveal_id=f.id)
          OR EXISTS (SELECT 1 FROM room_public_item WHERE id=f.id)""",
        """SELECT 1 FROM friendship p LEFT JOIN friend_room f USING(key_lo,key_hi)
          WHERE p.accept_id IS NOT NULL AND (f.room_id IS NULL OR f.accept_id<>p.accept_id)""",
    )
    for sql, params in zip(checks, ((dump(FRIEND_SETTINGS),), (), ())):
        check(not conn.execute(sql + " LIMIT 1", params).fetchone(), "friends_schema_unavailable")

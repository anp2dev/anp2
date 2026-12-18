"""Sealed room mutations. Called inside the managed-room write transaction."""

import json
from pathlib import Path
import sqlite3

from nacl.bindings import crypto_core_ed25519_is_valid_point
from nacl.exceptions import CryptoError

from .crypto import verify_signature
from .events import Event
from . import friends_schema
from .rooms_protocol import RoomError, check
from .sealed_crypto import MAX_GENERATION, open_body, proof_digest, shared, valid_recipient


def migrate(conn):
    versions = [row[0] for row in conn.execute("SELECT version FROM room_schema ORDER BY version")]
    check(versions in ([1], [1, 2], [1, 2, 3], [1, 2, 3, 4]), "rooms_unavailable")
    if versions == [1]:
        statement = ""
        for line in Path(__file__).with_suffix(".sql").read_text().splitlines(keepends=True):
            statement += line
            if sqlite3.complete_statement(statement):
                conn.execute(statement)
                statement = ""
    if 3 not in versions:
        # Commitments identify random keys. Enforce freshness across rooms so
        # an accepted CEK or generation key cannot also open a different room.
        conn.execute("""CREATE UNIQUE INDEX room_message_cek_global
                        ON room_message(cek_commitment) WHERE generation IS NOT NULL""")
        conn.execute("CREATE UNIQUE INDEX room_generation_anchor_global ON room_generation(anchor)")
        conn.execute("INSERT INTO room_schema VALUES (3)")
    friends_schema.migrate(conn, 4 in versions)
    preflight(conn)
    if 4 not in versions:
        conn.execute("INSERT INTO room_schema VALUES (4)")


def preflight(conn):
    # This also guards public reads while either feature switch is off.
    checks = (
        """SELECT 1 FROM events e WHERE e.kind BETWEEN 70 AND 82 AND NOT (
           EXISTS (SELECT 1 FROM room_publication p WHERE p.id=e.id AND p.published_at=e.received_at)
           AND (e.kind=77 OR (e.kind=82 AND EXISTS
             (SELECT 1 FROM room_disclosure d WHERE d.reveal_id=e.id))))""",
        """SELECT 1 FROM room_disclosure d LEFT JOIN events m ON m.id=d.message_id
           LEFT JOIN events r ON r.id=d.reveal_id LEFT JOIN room_message x ON x.id=d.message_id
           WHERE m.kind IS NOT 77 OR r.kind IS NOT 82 OR x.generation IS NULL
           OR m.received_at<>r.received_at OR x.published_at IS NOT m.received_at
           OR m.agent_id<>r.agent_id""",
        """SELECT 1 FROM room_state s WHERE encrypted=1 AND (
           generation IS NULL OR required_generation IS NULL OR generation<1
           OR required_generation<generation OR required_generation>9007199254740991
           OR (SELECT count(*) FROM room_generation g WHERE g.room_id=s.id
             AND g.generation BETWEEN 1 AND s.generation)<>s.generation
           OR (SELECT count(*) FROM room_rotation q WHERE q.room_id=s.id
             AND q.generation>s.generation AND q.generation<=s.required_generation)
             <>s.required_generation-s.generation
           OR EXISTS (SELECT 1 FROM room_rotation q LEFT JOIN room_event e ON e.id=q.departure_id
             LEFT JOIN friend_room f ON f.room_id=q.room_id AND f.closed_id=q.departure_id
             WHERE q.room_id=s.id AND (q.generation<=s.generation OR q.generation>s.required_generation
             OR (f.room_id IS NULL AND (e.room_id IS NOT s.id OR e.kind NOT IN (72,76))))))""",
    )
    for sql in checks:
        check(not conn.execute(sql + " LIMIT 1").fetchone(), "rooms_unavailable")
    friends_schema.preflight(conn)


def verify_evidence(event, cek):
    try:
        return open_body(json.loads(event["content"]), bytes.fromhex(cek))
    except (ValueError, CryptoError, KeyError, TypeError):
        raise RoomError("room_bad_message_key") from None


def queue_rotation(conn, state, departure_id):
    if state["exhausted"]:
        return
    room, required = state["id"], state["required_generation"]
    if required == MAX_GENERATION:
        conn.execute("UPDATE room_state SET exhausted=1 WHERE id=?", (room,))
    else:
        conn.execute("INSERT INTO room_rotation VALUES (?,?,?)", (room, required + 1, departure_id))
        conn.execute("UPDATE room_state SET required_generation=? WHERE id=?", (required + 1, room))


class SealedWrites:
    def occupancy(self, agent):
        return self.one("SELECT * FROM room_admission WHERE room_id=? AND agent_id=?", self.room, agent)

    def key_anchor(self, generation, admission_id):
        key = self.body["generation_key"]
        check(crypto_core_ed25519_is_valid_point(bytes.fromhex(key)))
        check(not self.one("SELECT 1 FROM room_generation WHERE anchor=?", key),
              "room_conflict")
        self.execute("INSERT INTO room_generation VALUES (?,?,?,?)", self.room, generation, self.id, key)
        self.execute("INSERT INTO room_delivery VALUES (?,?,?,?,NULL)",
                     self.room, admission_id, self.agent, generation)

    def queue_rotation(self):
        queue_rotation(self.conn, self.state, self.id)

    def key_barrier(self):
        check(not self.state["exhausted"], "room_rotation_exhausted")
        check(self.state["generation"] == self.state["required_generation"], "room_rotation_pending")

    def rotate(self):
        check(not self.state["exhausted"], "room_rotation_exhausted")
        active = self.state["generation"]
        generation = self.body["generation"]
        pending = self.one("SELECT departure_id FROM room_rotation WHERE room_id=? AND generation=?",
                           self.room, active + 1)
        check(pending and self.body["departure_id"] == pending[0]
              and self.body["previous_generation"] == active and generation == active + 1,
              "room_generation_invalid")
        self.ordered()
        self.key_anchor(generation, self.occupancy(self.agent)["admission_id"])
        self.execute("DELETE FROM room_rotation WHERE room_id=? AND generation=?", self.room, generation)
        self.execute("UPDATE room_state SET generation=? WHERE id=?", generation, self.room)

    def deliver(self, *, friend=False):
        body = self.body
        leader = friend or self.role in ("owner", "admin")
        check(leader or self.settings["members_can_invite"], "room_forbidden")
        self.key_barrier()
        generation = body["generation"]
        anchor = self.one("SELECT anchor FROM room_generation WHERE room_id=? AND generation=?", self.room, generation)
        check(anchor, "room_generation_invalid")
        recipient = body["recipient"]
        target = self.occupancy(recipient)
        check(target and target["admission_id"] == body["admission_id"], "room_conflict")
        check(self.service.eligible(self.conn, recipient) and valid_recipient(recipient)
              and generation >= max(self.occupancy(self.agent)["first_generation"], target["first_generation"]),
              "room_forbidden")
        slot = self.one("SELECT envelope_id FROM room_delivery WHERE room_id=? AND admission_id=? AND generation=?",
                        self.room, target["admission_id"], generation)
        previous = slot[0] if slot else None
        check(body["previous_envelope_id"] == previous, "room_conflict")
        check(previous is None or leader, "room_forbidden")
        ephemeral = body["ephemeral"]
        check(not self.one("SELECT 1 FROM room_ephemeral WHERE room_id=? AND sender=? AND ephemeral=?",
                           self.room, self.agent, ephemeral), "room_replay_mismatch")
        try:
            shared(bytes(32), bytes.fromhex(ephemeral))
        except (ValueError, CryptoError):
            raise RoomError("room_invalid") from None
        proof = proof_digest(self.room, self.agent, body, self.stamp[0])
        check(verify_signature(proof.hex(), body["proof"], anchor[0]), "room_bad_key_proof")
        self.quota("envelope-signer", self.agent, 3600, 240)
        self.quota("envelope-room", self.room, 3600, 600)
        if previous is not None:
            self.quota("envelope-repair", f'{target["admission_id"]}:{generation}', 86400, 3)
        self.execute("INSERT INTO room_ephemeral VALUES (?,?,?)", self.room, self.agent, ephemeral)
        self.execute("INSERT OR REPLACE INTO room_delivery VALUES (?,?,?,?,?)",
                     self.room, target["admission_id"], recipient, generation, self.id)

    def validate_opaque_post(self):
        self.key_barrier()
        generation = self.body["generation"]
        check(generation == self.state["generation"], "room_generation_invalid")
        occupant = self.occupancy(self.agent)
        check(generation >= occupant["first_generation"] and self.one("""
            SELECT 1 FROM room_delivery WHERE room_id=? AND admission_id=? AND generation=?
        """, self.room, occupant["admission_id"], generation), "room_key_pending")
        check(not self.one("""
            SELECT 1 FROM room_message WHERE generation IS NOT NULL AND cek_commitment=?
            UNION ALL
            SELECT 1 FROM room_message WHERE room_id=? AND generation=? AND wrap_nonce=?
        """, self.body["cek_commitment"], self.room, generation, self.body["wrap_nonce"]),
              "room_replay_mismatch")
        self.quota("sealed-post", self.agent + self.room, 60, 30)

    def disclose(self):
        check(not self.friend, "room_forbidden")
        msg = self.target_message
        check(msg["published_at"] is None, "room_conflict")
        check(not msg["held"], "room_release_held")
        original = self.service.envelope(self.conn, msg)
        verify_evidence(original, self.body["cek"])
        self.execute("INSERT INTO room_disclosure VALUES (?,?)", msg["id"], self.id)
        for event in (Event.model_validate(original), self.event):
            self.execute("INSERT INTO room_publication VALUES (?,?)", event.id, self.now)
            self.service.storage._write_event_rows(self.conn, event, self.now)
            self.emitted.append(event)
        self.execute("UPDATE room_message SET published_at=? WHERE id=?", self.now, msg["id"])
        self.execute("DELETE FROM room_payload WHERE id=?", msg["id"])
        self.service.project_message(self.conn, self.service.message(self.conn, self.room, msg["id"]))

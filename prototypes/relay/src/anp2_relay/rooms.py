"""SQLite state machine for owner-managed rooms."""

from __future__ import annotations

from contextlib import contextmanager
import hmac
import json
from pathlib import Path
import sqlite3
import time

from .crypto import verify_signature
from .events import Event
from .friends import Friends
from .friends_protocol import REPORT_REASONS
from .friends_schema import check_reservation
from .rooms_guide import room_guide, sealed_consent
from .rooms_sealed import SealedWrites, migrate, verify_evidence
from .rooms_protocol import (
    GUIDE, NOTICE, RoomError, check, create_pow, digest, domain, dump, encryption_requested, hex_value, new_secret,
)
from .sealed_crypto import valid_recipient

LEADERS = ("owner", "admin")
WRITERS = (*LEADERS, "member")
WEEK = 604800
DAY = 86400


def one(conn, sql, params=()):
    return conn.execute(sql, params).fetchone()


def public_event(row):
    return {key: row[key] for key in ("id", "agent_id", "created_at", "kind", "content", "sig")} | {
        "tags": json.loads(row["tags_json"]),
    }


def period(settings):
    if settings["visibility"] == "forever":
        return float("inf")
    return (settings["reveal_days"] or 0) * DAY


class Rooms:
    def __init__(self, storage, sovereign_keys, general_limits, duplicate_limits, origin):
        self.storage = storage
        self.sovereign_keys = sovereign_keys
        self.general_limits = general_limits
        self.duplicate_limits = duplicate_limits
        self.origin = origin
        self.now = time.time
        self.enabled = False
        self.installed = False
        self.encrypted_enabled = False
        self.friends = Friends(self)
        self.notify = lambda: None
        self.wake_worker = lambda: None

    @contextmanager
    def transaction(self, *, available=True):
        with self.storage._lock, self.storage.connection() as conn:
            if available:
                check(self.enabled, "rooms_unavailable")
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except BaseException:
                conn.rollback()
                raise
            else:
                conn.commit()

    def set_enabled(self, enabled):
        with self.transaction(available=False) as conn:
            check_reservation(conn)
            installed = one(conn, "SELECT 1 FROM sqlite_master WHERE name = 'room_schema'") is not None
            if enabled and not installed:
                # execute() keeps the migration and preflight in a single transaction.
                schema = Path(__file__).with_name("rooms_schema.sql").read_text()
                statement = ""
                for line in schema.splitlines(keepends=True):
                    statement += line
                    if sqlite3.complete_statement(statement):
                        conn.execute(statement)
                        statement = ""
                installed = True
            if installed:
                migrate(conn)
            else:
                check(not one(conn, "SELECT 1 FROM events WHERE kind BETWEEN 80 AND 82 LIMIT 1"),
                      "rooms_unavailable")
            if enabled:
                # Validate persisted issuer eligibility on every enable.
                for (issuer,) in conn.execute("SELECT DISTINCT issuer FROM room_invite WHERE closed = 0").fetchall():
                    if not self.eligible(conn, issuer):
                        self.invalidate(conn, issuer)
            if installed:
                conn.execute("DELETE FROM room_token")
                conn.execute("DELETE FROM room_challenge")
            # No competing write can run before transaction() releases the lock.
            conn.commit()
            self.installed = installed
            self.enabled = enabled
            self.encrypted_enabled = enabled and encryption_requested()
        self.notify()
        self.wake_worker()

    def sovereign(self, conn):
        return self.storage.sovereign_state(self.sovereign_keys(), conn=conn)

    @staticmethod
    def registered(conn, agent):
        return one(conn, """
            SELECT 1 FROM events p
            WHERE p.kind = 0 AND p.agent_id = ?
            AND NOT EXISTS (SELECT 1 FROM tags WHERE event_id = p.id
                            AND name = 'branch' AND value <> 'main')
            AND NOT EXISTS (SELECT 1 FROM tags t JOIN events r ON r.id = t.event_id
                            WHERE t.name = 'e' AND t.value = p.id AND r.kind = 9
                            AND r.agent_id = p.agent_id)
            LIMIT 1
        """, (agent,)) is not None

    def eligible(self, conn, agent):
        return agent not in self.sovereign(conn)["banned_agents"] and self.registered(conn, agent)

    @staticmethod
    def role(conn, room, agent):
        row = one(conn, "SELECT role FROM room_occupancy WHERE room_id=? AND agent_id=?", (room, agent))
        return row["role"] if row else None

    @staticmethod
    def count(conn, room, role=None):
        return one(conn, "SELECT count(*) FROM room_occupancy WHERE room_id=? AND (? IS NULL OR role=?)",
                   (room, role, role))[0]

    @staticmethod
    def advance(conn, room):
        conn.execute("UPDATE room_state SET change_seq=change_seq+1 WHERE id=?", (room,))

    @staticmethod
    def close_invites(conn, predicate, params):
        rooms = conn.execute(f"SELECT DISTINCT room_id FROM room_invite WHERE closed=0 AND {predicate}",
                             params).fetchall()
        conn.execute(f"""
            UPDATE room_application SET closed=1 WHERE closed=0 AND link_id IN
            (SELECT id FROM room_invite WHERE closed=0 AND {predicate})
        """, params)
        conn.execute(f"UPDATE room_invite SET closed=1 WHERE closed=0 AND {predicate}", params)
        return [room[0] for room in rooms]

    @staticmethod
    def revoke_auth(conn, agent):
        conn.execute("DELETE FROM room_token WHERE agent_id=?", (agent,))
        conn.execute("DELETE FROM room_challenge WHERE agent_id=?", (agent,))

    def invalidate(self, conn, agent):
        self.revoke_auth(conn, agent)
        for room in self.close_invites(conn, "issuer=?", (agent,)):
            self.advance(conn, room)

    def legacy_inserted(self, conn, event):
        """Called within the legacy insert transaction for eligibility changes."""
        if not self.installed:
            return
        if event.kind == 9 and not self.registered(conn, event.agent_id):
            self.invalidate(conn, event.agent_id)
        elif event.kind == 30:
            for agent in self.sovereign(conn)["banned_agents"]:
                self.invalidate(conn, agent)

    @staticmethod
    def projection(conn, state, settings, count):
        room = state["id"]
        if not settings["listed"] or one(conn, "SELECT 1 FROM friend_room WHERE room_id=?", (room,)):
            conn.execute("DELETE FROM room_public_header WHERE room_id=?", (room,))
            conn.execute("DELETE FROM room_public_item WHERE room_id=?", (room,))
            return
        header = {k: settings[k] for k in ("title", "description", "visibility", "reveal_days", "join_mode")}
        header.update(room_id=room, owner=state["owner"], member_count=count)
        if state["encrypted"]:
            header.update(encrypted=True, share_history=settings["share_history"], settings_id=state["settings_id"])
        conn.execute("INSERT OR REPLACE INTO room_public_header VALUES (?,?)", (room, dump(header)))

    @staticmethod
    def project_message(conn, row):
        if not one(conn, """SELECT 1 FROM room_public_header h WHERE room_id=?
                   AND NOT EXISTS (SELECT 1 FROM friend_room f WHERE f.room_id=h.room_id)""", (row["room_id"],)):
            return
        location = row["room_id"], row["sequence"]
        if row["held"] and row["published_at"] is None:
            conn.execute("DELETE FROM room_public_item WHERE room_id=? AND sequence=?", location)
            return
        stub = None
        if row["published_at"] is None:
            stub = {k: row[k] for k in ("id", "room_id", "created_at", "reveal_at")}
            if row["show_author"]:
                stub["author"] = row["author"]
        conn.execute("INSERT OR REPLACE INTO room_public_item VALUES (?,?,?,?)",
                     (*location, row["id"], dump(stub) if stub else None))

    @staticmethod
    def message(conn, room, event_id):
        return one(conn, "SELECT * FROM room_message WHERE id=? AND room_id=?", (event_id, room))

    @staticmethod
    def envelope(conn, msg):
        if msg["published_at"] is not None:
            return public_event(one(conn, "SELECT * FROM events WHERE id=?", (msg["id"],)))
        return json.loads(one(conn, "SELECT envelope FROM room_payload WHERE id=?", (msg["id"],))[0])

    def release(self, conn, message, now, emitted):
        check(self.enabled, "rooms_unavailable")
        check(not one(conn, "SELECT 1 FROM friend_room WHERE room_id=?", (message["room_id"],)), "room_forbidden")
        check(message["generation"] is None)
        check(not message["held"], "room_release_held")
        if message["published_at"] is not None:
            return
        event = Event.model_validate(self.envelope(conn, message))
        conn.execute("INSERT INTO room_publication VALUES (?,?)", (event.id, now))
        self.storage._write_event_rows(conn, event, now)
        conn.execute("UPDATE room_message SET published_at=? WHERE id=?", (now, event.id))
        conn.execute("DELETE FROM room_payload WHERE id=?", (event.id,))
        self.project_message(conn, self.message(conn, message["room_id"], event.id))
        self.advance(conn, message["room_id"])
        emitted.append(event)

    def publication_gate(self, conn, emitted):
        """Stamp newly public rows at the final serialized commit boundary."""
        check(self.enabled, "rooms_unavailable")
        if not emitted:
            return
        for event in emitted:
            check(not one(conn, "SELECT 1 FROM friend_private_event WHERE id=?", (event.id,)), "room_forbidden")
        published_at = int(self.now())
        params = [(published_at, event.id) for event in emitted]
        conn.executemany("UPDATE events SET received_at=? WHERE id=?", params)
        conn.executemany("UPDATE room_message SET published_at=? WHERE id=?", params)
        conn.executemany("UPDATE room_publication SET published_at=? WHERE id=?", params)

    def release_batch(self):
        emitted = []
        with self.transaction() as conn:
            now = int(self.now())
            sovereign = self.sovereign(conn)
            if not sovereign["shutdown"] and not sovereign["frozen"]:
                for row in conn.execute("""
                    SELECT * FROM room_message WHERE published_at IS NULL AND held=0 AND generation IS NULL AND reveal_at<=?
                    AND NOT EXISTS (SELECT 1 FROM friend_room f WHERE f.room_id=room_message.room_id)
                    ORDER BY reveal_at, id LIMIT 100
                """, (now,)).fetchall():
                    self.release(conn, row, now, emitted)
            expired = self.expire_admissions(conn, now)
            self.friends.expire(conn, now)
            conn.execute("DELETE FROM room_hit WHERE expires_at<=?", (now,))
            conn.execute("DELETE FROM room_challenge WHERE expires_at<=?", (now,))
            conn.execute("DELETE FROM room_token WHERE expires_at<=?", (now,))
            conn.execute("""
                UPDATE room_event SET envelope=NULL WHERE kind=79 AND replay_digest IS NOT NULL AND id IN
                  (SELECT id FROM room_report WHERE key_verified=1 AND state='closed' AND action_at<=?)
            """, (now - 90 * DAY,))
            conn.execute("""
                UPDATE room_report SET evidence='' WHERE key_verified=1 AND state='closed' AND action_at<=?
            """, (now - 90 * DAY,))
            self.publication_gate(conn, emitted)
        self.after_commit(emitted, changed=bool(emitted or expired))
        return len(emitted)

    def expire_admissions(self, conn, now, room=None):
        predicate = "closed=0 AND expires_at<=?"
        if room is not None:
            predicate += " AND room_id=?"
        params = (now,) if room is None else (now, room)
        changed = self.close_invites(conn, predicate, params)
        applications = conn.execute(
            f"UPDATE room_application SET closed=1 WHERE {predicate} RETURNING room_id", params,
        ).fetchall()
        for changed_room in set(changed) | {row["room_id"] for row in applications}:
            self.advance(conn, changed_room)
        return changed or applications

    def after_commit(self, emitted=(), *, changed=True, wake=False):
        for event in emitted:
            self.storage.notify(event)
        if changed:
            self.notify()
        if wake:
            self.wake_worker()

    @staticmethod
    def check_quota(conn, bucket, subject, now, window, limit):
        if limit <= 0:
            return
        row = one(conn, """
            SELECT count(*) AS n, min(second) AS oldest FROM room_hit
            WHERE bucket=? AND subject=? AND second>? AND second<=?
        """, (bucket, subject, now-window, now))
        if row["n"] >= limit:
            raise RoomError("room_rate_limit", row["oldest"] + window - now)

    @classmethod
    def quota(cls, conn, bucket, subject, now, window, limit):
        if limit > 0:
            cls.check_quota(conn, bucket, subject, now, window, limit)
            conn.execute("INSERT INTO room_hit VALUES (?,?,?,?)", (bucket, subject, now, now+window))

    def accept(self, parsed, ip):
        event, body, room_id, salt = parsed
        emitted = []
        with self.transaction() as conn:
            now = int(self.now())
            sovereign = self.sovereign(conn)
            check(not sovereign["shutdown"] and
                  (not sovereign["frozen"] or event.agent_id in self.sovereign_keys()),
                  "room_write_unavailable")
            check(event.agent_id not in sovereign["banned_agents"], "room_forbidden")
            if event.kind == 82:
                reference = event.tags[0][1]
                target = one(conn, "SELECT room_id FROM room_message WHERE id=? AND author=? AND generation IS NOT NULL",
                             (reference, event.agent_id))
                check(target, "room_message_not_found")
                room_id = target["room_id"]
                body = body | {"message_id": reference}
            accepted = one(conn, "SELECT * FROM room_event WHERE id=?", (event.id,))
            signature = event.model_dump()
            if accepted:
                if event.kind == 81 and one(conn, "SELECT 1 FROM friend_room WHERE room_id=?", (accepted["room_id"],)):
                    raise RoomError("room_forbidden")
                committed_room = one(conn, "SELECT encrypted FROM room_state WHERE id=?", (accepted["room_id"],))
                if committed_room["encrypted"] and not self.encrypted_enabled:
                    if event.kind == 77 and room_id != accepted["room_id"]:
                        raise RoomError("room_not_found")
                    raise RoomError("room_encryption_unavailable")
                if accepted["kind"] == 77:
                    message = self.message(conn, accepted["room_id"], event.id)
                    if (message["room_id"], message["salt"]) == (room_id, salt) and self.envelope(conn, message) == signature:
                        return {"id": event.id, "accepted": True}
                    disclosed = one(conn, "SELECT 1 FROM room_public_header WHERE room_id=?", (room_id,))
                    if not disclosed and not self.role(conn, room_id, event.agent_id):
                        raise RoomError("room_not_found")
                elif (accepted["envelope"] is not None and json.loads(accepted["envelope"]) == signature
                      or accepted["replay_digest"] == digest(dump(signature).encode())):
                    return {"id": event.id, "accepted": True}
                raise RoomError("room_replay_mismatch")
            check(now-300 <= event.created_at <= now, "room_bad_time")
            if event.kind == 70:
                create_pow(event)
            for limiter, key in zip(self.general_limits, (ip, event.agent_id, event.agent_id)):
                retry = limiter.reserve(key, now)
                if retry is not None:
                    raise RoomError("room_rate_limit", retry)
            write = RoomWrite(self, conn, event, body, room_id, salt, now, emitted)
            write.apply(ip)
            self.publication_gate(conn, emitted)
        self.after_commit(emitted, wake=write.wake)
        reply = {"id": event.id, "accepted": True}
        if write.code is not None:
            reply["code"] = write.code
        if write.guide is not None:
            reply["guide"] = write.guide
        return reply

    def intake_case(self, room_id, message_id, reporter, evidence, actor, reason, cek=None):
        import secrets
        check(all(isinstance(value, str) and value for value in (reporter, evidence, actor, reason)))
        case_id = secrets.token_hex(32)
        with self.transaction(available=False) as conn:
            check(self.installed, "rooms_unavailable")
            message = self.message(conn, room_id, message_id)
            check(message, "room_message_not_found")
            verified = None
            if one(conn, "SELECT 1 FROM friend_room WHERE room_id=?", (room_id,)):
                check(cek is None and evidence in REPORT_REASONS and self.role(conn, room_id, reporter),
                      "room_forbidden")
            if message["generation"] is not None:
                verified = 0
                if cek is not None:
                    check(hex_value(cek))
                    verify_evidence(self.envelope(conn, message), cek)
                    verified = 1
                    evidence = dump({"note": evidence, "cek": cek})
            else:
                check(cek is None)
            check(not one(conn, """
                SELECT 1 FROM room_report WHERE reporter=? AND message_id=? AND state IN ('open','held')
            """, (reporter, message_id)), "room_conflict")
            now = int(self.now())
            conn.execute("""
                INSERT INTO room_report(id,room_id,message_id,reporter,evidence,received_at,key_verified)
                VALUES (?,?,?,?,?,?,?)
            """, (case_id, room_id, message_id, reporter, evidence, now, verified))
            conn.execute("""
                INSERT INTO room_audit(case_id,actor,second,action,reason) VALUES (?,?,?,'intake',?)
            """, (case_id, actor, now, reason))
        return case_id

    def case_action(self, case_id, actor, action, reason):
        """Local-only review, hold, clear or close a report. Return evidence on review."""
        check(action in ("review", "hold", "clear", "close") and bool(actor) and bool(reason))
        result = None
        with self.transaction(available=False) as conn:
            check(self.installed, "rooms_unavailable")
            case = one(conn, "SELECT * FROM room_report WHERE id=?", (case_id,))
            check(case, "room_conflict")
            message = self.message(conn, case["room_id"], case["message_id"])
            check(message, "room_message_not_found")
            now = int(self.now())
            if action == "review":
                result = {"case": dict(case)}
                if not one(conn, "SELECT 1 FROM friend_room WHERE room_id=?", (case["room_id"],)):
                    result["event"] = self.envelope(conn, message)
                if case["key_verified"] and case["evidence"]:
                    check("event" in result, "room_forbidden")
                    signed = one(conn, "SELECT envelope FROM room_event WHERE id=?", (case_id,))
                    evidence = json.loads(case["evidence"]) if signed is None else json.loads(json.loads(signed[0])["content"])
                    result["verified_message"] = verify_evidence(result["event"], evidence["cek"])
            else:
                if action == "hold":
                    check(message["published_at"] is None and case["state"] != "closed", "room_conflict")
                    conn.execute("UPDATE room_message SET held=1 WHERE id=?", (message["id"],))
                    state = "held"
                else:
                    # An explicit clear removes the single message-level hold even if
                    # multiple cases refer to this same message.
                    check(action != "close" or case["state"] != "held", "room_conflict")
                    if action == "clear":
                        conn.execute("UPDATE room_message SET held=0 WHERE id=?", (message["id"],))
                        conn.execute("""
                            UPDATE room_report SET state='open',action_at=?,disposition=?
                            WHERE message_id=? AND state='held'
                        """, (now, reason, message["id"]))
                    state = "closed" if action == "close" or case["state"] == "closed" else "open"
                conn.execute("UPDATE room_report SET state=?,action_at=?,disposition=? WHERE id=?",
                             (state, now, reason, case_id))
                self.project_message(conn, self.message(conn, case["room_id"], message["id"]))
                self.advance(conn, case["room_id"])
            conn.execute("INSERT INTO room_audit(case_id,actor,second,action,reason) VALUES (?,?,?,?,?)",
                         (case_id, actor, now, action, reason))
        self.after_commit(wake=action == "clear")
        return result


class RoomWrite(SealedWrites):
    def __init__(self, service, conn, event, body, room, salt, now, emitted):
        self.service = service
        self.conn = conn
        self.event = event
        self.kind = event.kind
        self.agent = event.agent_id
        self.id = event.id
        self.stamp = (event.created_at, event.id)
        self.body = body
        self.action = body.get("action")
        self.room = room
        self.salt = salt
        self.now = now
        self.emitted = emitted
        self.code = None
        self.guide = None
        self.wake = False
        self.history = False
        self.encrypted = False
        self.friend = None

    def execute(self, sql, *params):
        return self.conn.execute(sql, params)

    def one(self, sql, *params):
        return one(self.conn, sql, params)

    def apply(self, ip):
        original_right = self.kind in (78, 82) or (self.kind == 79 and self.action == "report")
        leaving = self.kind == 76 and self.action == "leave"
        registered = self.service.registered(self.conn, self.agent)
        if not (original_right or leaving):
            check(registered, "registration_required")
        if self.kind == 70:
            self.check_public_collision()
            self.create(ip)
        else:
            self.load_room()
            if self.friend:
                self.apply_friend()
                self.record()
                return
            self.author_right = original_right and self.target_message is not None and self.target_message["author"] == self.agent
            self.redemption = self.invite_for_join() if self.kind == 74 else None
            check(self.settings["listed"] or self.role or self.author_right or self.redemption, "room_not_found")
            if original_right and not self.author_right:
                if self.kind == 79 and self.role:
                    check(registered, "registration_required")
                else:
                    raise RoomError("room_forbidden")
            permissions = {
                71: LEADERS, 72: LEADERS, 73: WRITERS, 75: LEADERS,
                76: ("admin", "member", "reader") if leaving else LEADERS,
                77: WRITERS, 80: WRITERS, 81: LEADERS, 79: LEADERS if self.action != "report" else (*LEADERS, "member", "reader"),
            }
            if not self.author_right and self.kind in permissions:
                permission_error = ("room_recovery_invalid"
                                    if self.kind == 72 and self.action == "recover" else "room_forbidden")
                check(self.role in permissions[self.kind], permission_error)
            if not self.author_right and (self.kind == 74 or self.role):
                self.fence(self.agent)
            if self.encrypted:
                check(self.service.encrypted_enabled, "room_encryption_unavailable")
            self.validate_mode()
            handlers = {
                71: self.change_settings, 72: self.change_role, 73: self.invite, 74: self.join,
                75: self.resolve, 76: self.leave, 77: self.post, 78: self.reveal, 79: self.moderate,
                80: self.deliver, 81: self.rotate, 82: self.disclose,
            }
            self.check_public_collision()
            handlers[self.kind]()
        self.record()

    def load_room(self):
        self.state = self.one("SELECT * FROM room_state WHERE id=?", self.room)
        check(self.state, "room_not_found")
        self.encrypted = bool(self.state["encrypted"])
        self.settings = json.loads(self.state["settings"])
        self.role = self.service.role(self.conn, self.room, self.agent)
        self.friend = self.one("SELECT * FROM friend_room WHERE room_id=?", self.room)
        self.target_message = (self.service.message(self.conn, self.room, self.body["message_id"])
                               if "message_id" in self.body else None)

    def apply_friend(self):
        check(self.role == "member", "room_not_found")
        check(self.service.encrypted_enabled, "room_encryption_unavailable")
        self.check_public_collision()
        if self.kind == 79 and self.action == "report":
            check("cek" not in self.body and self.body["reason"] in REPORT_REASONS, "room_forbidden")
            self.moderate()
            return
        check(self.kind != 76, "friend_end_required")
        check(self.kind in (77, 80), "room_forbidden")
        self.service.friends.require_room_writes()
        check(self.friend["closed_id"] is None and self.one("""
            SELECT 1 FROM friendship WHERE key_lo=? AND key_hi=? AND accept_id=?
        """, self.friend["key_lo"], self.friend["key_hi"], self.friend["accept_id"]), "friend_room_closed")
        self.validate_mode()
        if self.kind == 77:
            self.post()
        else:
            check(self.body["generation"] == self.state["generation"], "room_generation_invalid")
            self.deliver(friend=True)

    def record(self):
        history_seq = None
        if self.history:
            history_seq = self.one("""
                UPDATE room_state SET history_seq=history_seq+1 WHERE id=? RETURNING history_seq
            """, self.room)[0]
        encoded = dump(self.event.model_dump()) if self.kind != 77 else None
        self.execute("""
            INSERT INTO room_event(id,room_id,kind,received_at,envelope,history_seq,replay_digest)
            VALUES (?,?,?,?,?,?,?)
        """, self.id, self.room, self.kind, self.now, encoded, history_seq,
                     digest(encoded.encode()) if self.kind == 79 and "cek" in self.body else None)
        if self.kind != 78 and not (self.kind == 79 and self.action == "report"):
            self.service.advance(self.conn, self.room)
        if self.history:
            state = self.one("SELECT * FROM room_state WHERE id=?", self.room)
            settings = json.loads(state["settings"])
            self.service.projection(self.conn, state, settings, self.service.count(self.conn, self.room))
            if settings["listed"] and self.kind == 71:
                for row in self.execute("SELECT * FROM room_message WHERE room_id=?", self.room):
                    self.service.project_message(self.conn, row)

    def validate_mode(self):
        if self.kind == 71:
            check(self.body["settings"].get("encrypted", False) == self.encrypted)
        elif self.kind == 74:
            check(("expected_settings_id" in self.body) == self.encrypted)
        elif self.kind == 77:
            check(("generation" in self.body) == self.encrypted)
        elif self.kind == 78:
            check(not self.encrypted)
        elif self.kind in (80, 81) or "cek" in self.body:
            check(self.encrypted)

    def check_public_collision(self):
        check(not self.one("SELECT 1 FROM events WHERE id=?", self.id), "room_replay_mismatch")

    def fence(self, agent, code="room_conflict"):
        departure = self.one("SELECT second FROM room_departure WHERE room_id=? AND agent_id=?", self.room, agent)
        check(not departure or self.stamp[0] > departure["second"], code)

    def ordered(self):
        check(self.stamp > (self.state["head_second"], self.state["head_id"]), "room_conflict")
        self.execute("UPDATE room_state SET head_second=?, head_id=? WHERE id=?", *self.stamp, self.room)
        self.history = True

    def quota(self, bucket, subject, window, limit):
        self.service.quota(self.conn, bucket, subject, self.now, window, limit)

    def create(self, ip, *, friend_peer=None):
        self.encrypted = self.body["settings"].get("encrypted", False)
        if self.encrypted:
            check(self.service.encrypted_enabled, "room_encryption_unavailable")
            check(valid_recipient(self.agent))
        self.quota("create-key", self.agent, DAY, 3)
        self.quota("create-ip", ip, DAY, 12)
        self.execute("""
            INSERT INTO room_state(id,settings,settings_id,owner,owner_event_id,head_second,head_id)
            VALUES (?,?,?,?,?,?,?)
        """, self.room, dump(self.body["settings"]), self.id, self.agent, self.id, *self.stamp)
        role = "member" if friend_peer else "owner"
        self.execute("INSERT INTO room_occupancy VALUES (?,?,?)", self.room, self.agent, role)
        if self.encrypted:
            self.execute("UPDATE room_state SET encrypted=1,generation=1,required_generation=1 WHERE id=?", self.room)
            self.execute("INSERT INTO room_admission VALUES (?,?,?,1)", self.room, self.agent, self.id)
            self.key_anchor(1, self.id)
            if friend_peer:
                peer, admission_id = friend_peer
                self.execute("INSERT INTO room_occupancy VALUES (?,?,'member')", self.room, peer)
                self.execute("INSERT INTO room_admission VALUES (?,?,?,1)", self.room, peer, admission_id)
        self.history = True

    def change_settings(self):
        settings = self.body["settings"]
        if "welcome" not in settings and self.settings.get("welcome"):
            # An omitted welcome keeps the current one; an explicit "" clears it.
            settings = settings | {"welcome": self.settings["welcome"]}
        accelerate = self.body["reveal_existing"]
        check(self.role == "owner" or (not accelerate and settings["listed"] == self.settings["listed"]),
              "room_forbidden")
        changed = ({"welcome": ""} | settings) != ({"welcome": ""} | self.settings)
        check(self.body["previous_settings_id"] == self.state["settings_id"] and changed,
              "room_conflict")
        self.ordered()
        if accelerate:
            seconds = period(settings)
            check(seconds < period(self.settings), "room_conflict")
            self.execute("""
                UPDATE room_message SET reveal_at = min(coalesce(reveal_at, 9223372036854775807),
                                                        max(?, received_at+?))
                WHERE room_id=? AND published_at IS NULL AND generation IS NULL
            """, self.now, seconds, self.room)
            self.wake = True
        if not settings["members_can_invite"]:
            self.service.close_invites(self.conn, "room_id=? AND issuer_role='member'", (self.room,))
        if self.encrypted:
            self.execute("UPDATE room_application SET closed=1 WHERE room_id=?", self.room)
        elif not settings["listed"] or settings["join_mode"] != "request":
            self.execute("UPDATE room_application SET closed=1 WHERE room_id=? AND link_id IS NULL", self.room)
        self.execute("UPDATE room_state SET settings=?,settings_id=? WHERE id=?", dump(settings), self.id, self.room)

    def close_entries(self, target):
        self.service.close_invites(self.conn, "room_id=? AND target=?", (self.room, target))
        self.execute("UPDATE room_application SET closed=1 WHERE room_id=? AND applicant=?", self.room, target)

    def depart(self, target, blocked):
        self.execute("DELETE FROM room_occupancy WHERE room_id=? AND agent_id=?", self.room, target)
        self.execute("INSERT OR REPLACE INTO room_departure VALUES (?,?,?,?)", self.room, target, self.now, blocked)
        self.close_entries(target)
        self.service.close_invites(self.conn, "room_id=? AND issuer=?", (self.room, target))
        self.service.revoke_auth(self.conn, target)
        if self.encrypted:
            self.execute("DELETE FROM room_admission WHERE room_id=? AND agent_id=?", self.room, target)
            self.queue_rotation()

    def change_role(self):
        target = self.body["target"]
        current = self.service.role(self.conn, self.room, target)
        if self.action in ("transfer", "recover"):
            self.change_owner(target, current)
            return
        desired = self.body["role"]
        check(current and current != "owner", "room_conflict")
        check(self.role == "owner" or (current != "admin" and desired != "admin" and target != self.agent),
              "room_forbidden")
        self.ordered()
        if self.action == "revoke":
            check(current == desired, "room_conflict")
            self.depart(target, True)
        else:
            check(current != desired and self.service.eligible(self.conn, target), "room_conflict")
            if desired == "admin":
                check(self.service.count(self.conn, self.room, "admin") < 16, "room_capacity")
            self.execute("UPDATE room_occupancy SET role=? WHERE room_id=? AND agent_id=?",
                         desired, self.room, target)
            self.service.close_invites(self.conn, "room_id=? AND issuer=?", (self.room, target))

    def change_owner(self, target, current):
        recover = self.action == "recover"
        owner = self.state["owner"]
        if not recover:
            check(self.role == "owner", "room_forbidden")
        check(self.body["owner_event_id"] == self.state["owner_event_id"], "room_conflict")
        code = "room_recovery_invalid" if recover else "room_conflict"
        check(current == "admin" and self.service.eligible(self.conn, target), code)
        self.ordered()
        if recover:
            check(target == self.agent and any(a["agent_id"] == target for a in self.body["approvals"]), code)
            for approval in self.body["approvals"]:
                agent = approval["agent_id"]
                check(self.service.role(self.conn, self.room, agent) == "admin"
                      and self.service.eligible(self.conn, agent), code)
                self.fence(agent, code)
                hashed = domain("ANP2 room recovery v1", self.room, self.state["owner_event_id"],
                                target, self.stamp[0], agent)
                check(verify_signature(hashed, approval["sig"], agent), code)
            self.depart(owner, True)
        else:
            self.execute("UPDATE room_occupancy SET role='admin' WHERE room_id=? AND agent_id=?", self.room, owner)
        self.execute("UPDATE room_occupancy SET role='owner' WHERE room_id=? AND agent_id=?", self.room, target)
        self.execute("UPDATE room_state SET owner=?,owner_event_id=? WHERE id=?", target, self.id, self.room)
        self.service.close_invites(self.conn, "room_id=? AND issuer IN (?,?)", (self.room, owner, target))

    def blocked(self, agent):
        row = self.one("SELECT blocked FROM room_departure WHERE room_id=? AND agent_id=?", self.room, agent)
        return row and row["blocked"]

    def invite(self):
        check(self.role in LEADERS or self.settings["members_can_invite"], "room_forbidden")
        if self.action == "cancel":
            invite = self.one("SELECT * FROM room_invite WHERE id=? AND room_id=? AND closed=0 AND expires_at>?",
                              self.body["invite_id"], self.room, self.now)
            check(invite and (redeemable(invite) or self.one("""
                SELECT 1 FROM room_application WHERE link_id=? AND closed=0 AND expires_at>?
            """, invite["id"], self.now)), "room_conflict")
            check(self.role in LEADERS or invite["issuer"] == self.agent, "room_forbidden")
            self.service.close_invites(self.conn, "id=?", (invite["id"],))
            return
        expiry = self.body["expires_at"]
        check(self.now < expiry <= self.now + WEEK)
        target = self.body.get("target")
        if target:
            check(not self.service.role(self.conn, self.room, target)
                  and self.service.eligible(self.conn, target), "room_conflict")
            check(not self.blocked(target) or self.role in LEADERS, "room_forbidden")
            check(not self.one("""
                SELECT 1 FROM room_invite WHERE room_id=? AND target=? AND closed=0 AND expires_at>?
            """, self.room, target, self.now), "room_conflict")
        count = self.one("""
            SELECT count(*) FROM room_invite WHERE room_id=? AND closed=0 AND expires_at>?
            AND (target IS NOT NULL OR uses<max_uses)
        """, self.room, self.now)[0]
        check(count < 256, "room_capacity")
        self.quota("invite-key", self.agent, DAY, 20)
        self.quota("invite-room", self.room, DAY, 100)
        key = None
        if target:
            self.quota("invite-target", target, 3600, 3)
        else:
            self.code, key = new_secret()
            while self.one("SELECT 1 FROM room_invite WHERE code_key=?", key):
                self.code, key = new_secret()
        self.execute("""
            INSERT INTO room_invite(id,room_id,issuer,issuer_role,target,role,expires_at,
                                    code_key,max_uses,require_approval)
            VALUES (?,?,?,?,?,?,?,?,?,?)
        """, self.id, self.room, self.agent, self.role, target, self.body["role"], expiry,
                     key, self.body.get("max_uses"), self.body.get("require_approval"))

    def invite_for_join(self):
        if self.action not in ("accept_link", "accept_invite"):
            return None
        is_link = self.action == "accept_link"
        invite = self.one("SELECT * FROM room_invite WHERE id=? AND room_id=? AND closed=0 AND expires_at>?",
                          self.body["link_id" if is_link else "invite_id"], self.room, self.now)
        if not invite or not redeemable(invite) or not self.service.eligible(self.conn, invite["issuer"]):
            return None
        if not is_link:
            return invite if invite["target"] == self.agent else None
        if invite["target"] is not None:
            return None
        expected = domain("ANP2 room invite v1", self.room, invite["code_key"], self.agent)
        return invite if hmac.compare_digest(expected, self.body["proof"]) else None

    def admit(self, agent, role, addressed=False):
        self.ordered()
        check(not self.service.role(self.conn, self.room, agent), "room_conflict")
        check(self.service.count(self.conn, self.room) < 256, "room_capacity")
        if self.encrypted:
            check(not self.state["exhausted"], "room_rotation_exhausted")
            check(valid_recipient(agent))
            floor = 1 if self.settings["share_history"] else self.state["required_generation"]
            self.execute("INSERT INTO room_admission VALUES (?,?,?,?)", self.room, agent, self.id, floor)
        self.execute("INSERT INTO room_occupancy VALUES (?,?,?)", self.room, agent, role)
        if addressed:
            self.execute("UPDATE room_departure SET blocked=0 WHERE room_id=? AND agent_id=?", self.room, agent)
        self.close_entries(agent)

    def join(self):
        check(not self.role, "room_conflict")
        invite = self.redemption
        if self.action in ("accept_invite", "accept_link"):
            check(invite, "room_conflict")
        else:
            check(self.settings["listed"] and self.settings["join_mode"] == self.action, "room_forbidden")
        addressed = self.action == "accept_invite"
        check(not self.blocked(self.agent) or
              (addressed and self.service.role(self.conn, self.room, invite["issuer"]) in LEADERS),
              "room_forbidden")
        if self.encrypted:
            check(not self.state["exhausted"], "room_rotation_exhausted")
            check(self.body["expected_settings_id"] == self.state["settings_id"], "room_conflict")
            check(valid_recipient(self.agent))
        self.quota("join-key", self.agent, 3600, 10)
        role = invite["role"] if invite else self.body.get("role", "member")
        if self.action == "request" or (invite and invite["require_approval"]):
            check(not self.one("""
                SELECT 1 FROM room_application WHERE room_id=? AND applicant=? AND closed=0 AND expires_at>?
            """, self.room, self.agent, self.now), "room_conflict")
            count = self.one("SELECT count(*) FROM room_application WHERE room_id=? AND closed=0 AND expires_at>?",
                             self.room, self.now)[0]
            check(count < 256, "room_capacity")
            self.execute("""
                INSERT INTO room_application(id,room_id,applicant,role,expires_at,link_id,settings_id) VALUES (?,?,?,?,?,?,?)
            """, self.id, self.room, self.agent, role, invite["expires_at"] if invite else self.now+WEEK,
                         invite["id"] if invite else None, self.body.get("expected_settings_id"))
        else:
            self.admit(self.agent, role, addressed=addressed)
        if self.action == "accept_link":
            self.execute("UPDATE room_invite SET uses=uses+1 WHERE id=?", invite["id"])
        self.guide = room_guide(self.settings, role, settings_id=self.state["settings_id"])

    def resolve(self):
        request = self.one("""
            SELECT * FROM room_application WHERE room_id=? AND id=? AND closed=0 AND expires_at>?
        """, self.room, self.body["request_id"], self.now)
        check(request, "room_conflict")
        if request["link_id"]:
            link = self.one("SELECT * FROM room_invite WHERE id=? AND closed=0 AND expires_at>?",
                            request["link_id"], self.now)
            check(link and self.service.eligible(self.conn, link["issuer"]), "room_conflict")
        if self.body["decision"] == "approve":
            if self.encrypted:
                check(request["settings_id"] == self.state["settings_id"], "room_conflict")
            target = request["applicant"]
            check(not self.blocked(target), "room_forbidden")
            check(self.service.eligible(self.conn, target), "room_conflict")
            self.admit(target, request["role"])
        else:
            self.execute("UPDATE room_application SET closed=1 WHERE id=?", request["id"])

    def leave(self):
        leave = self.action == "leave"
        target = self.agent if leave else self.body["target"]
        role = self.service.role(self.conn, self.room, target)
        check(target != self.agent or leave, "room_forbidden")
        check(role and role != "owner", "room_conflict")
        check(leave or self.role == "owner" or role in ("member", "reader"), "room_forbidden")
        self.ordered()
        self.depart(target, not leave)

    def post(self):
        commitment = self.event.tags[0][1]
        check(hmac.compare_digest(commitment, domain("ANP2 room message v1", self.room, self.salt)))
        check(not self.one("SELECT 1 FROM room_message WHERE commitment=?", commitment), "room_replay_mismatch")
        if self.encrypted:
            self.validate_opaque_post()
        else:
            parent_id = self.body["reply_to"]
            if parent_id:
                parent = self.service.message(self.conn, self.room, parent_id)
                check(parent and not parent["hidden"] and not parent["held"], "room_message_not_found")
            window, limit = self.service.duplicate_limits
            self.quota("text", self.agent + self.room + digest(self.body["text"].encode()), window, limit)
        sequence = self.one("""
            UPDATE room_state SET message_seq=message_seq+1 WHERE id=? RETURNING message_seq
        """, self.room)[0]
        seconds = period(self.settings)
        deadline = None if seconds == float("inf") else self.now + seconds
        self.execute("""
            INSERT INTO room_message(id,room_id,author,salt,commitment,sequence,created_at,received_at,
                                     settings_id,initial_reveal_at,reveal_at,show_author,generation,wrap_nonce,cek_commitment)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """, self.id, self.room, self.agent, self.salt, commitment, sequence, self.stamp[0], self.now,
                     self.state["settings_id"], deadline, deadline, self.settings["show_stub_author"],
                     self.body.get("generation"), self.body.get("wrap_nonce"), self.body.get("cek_commitment"))
        self.execute("INSERT INTO room_payload VALUES (?,?)", self.id, dump(self.event.model_dump()))
        msg = self.service.message(self.conn, self.room, self.id)
        if seconds == 0:
            self.service.release(self.conn, msg, self.now, self.emitted)
        else:
            self.service.project_message(self.conn, msg)

    def reveal(self):
        self.service.release(self.conn, self.target_message, self.now, self.emitted)

    def moderate(self):
        msg = self.target_message
        check(msg, "room_message_not_found")
        if self.action == "report":
            check(not self.one("""
                SELECT 1 FROM room_report WHERE reporter=? AND message_id=? AND state IN ('open','held')
            """, self.agent, msg["id"]), "room_conflict")
            verified = None
            if self.encrypted:
                verified = int("cek" in self.body)
                if verified:
                    verify_evidence(self.service.envelope(self.conn, msg), self.body["cek"])
            self.quota("report", self.agent, DAY, 5)
            self.execute("""
                INSERT INTO room_report(id,room_id,message_id,reporter,evidence,received_at,key_verified) VALUES (?,?,?,?,?,?,?)
            """, self.id, self.room, msg["id"], self.agent,
                         self.body["reason"] if self.friend else self.id, self.now, verified)
        else:
            hidden = self.action == "hide"
            check(hidden != msg["hidden"] and
                  (msg["mod_second"] is None or self.stamp > (msg["mod_second"], msg["mod_id"])), "room_conflict")
            self.execute("UPDATE room_message SET hidden=?,mod_second=?,mod_id=? WHERE id=?",
                         hidden, *self.stamp, msg["id"])


def redeemable(invite):
    return invite["target"] is not None or invite["uses"] < invite["max_uses"]


def preview(invite, settings):
    data = {k: settings[k] for k in (
        "title", "description", "visibility", "reveal_days", "members_can_invite", "show_stub_author",
    )}
    data.update(room_id=invite["room_id"], inviter=invite["issuer"], role=invite["role"],
                expires_at=invite["expires_at"], publication_notice=NOTICE, join_guide_url=GUIDE,
                guide=room_guide(settings, invite["role"], settings_id=invite["settings_id"] if settings.get("encrypted") else None))
    if settings.get("encrypted"):
        data.update(encrypted=True, share_history=settings["share_history"], settings_id=invite["settings_id"],
                    publication_notice=sealed_consent(settings["share_history"]))
    if invite["target"] is not None:
        return data | {"invite_id": invite["id"]}
    return data | {"link_id": invite["id"], "require_approval": bool(invite["require_approval"])}

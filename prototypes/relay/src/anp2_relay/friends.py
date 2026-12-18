"""Private friendship transitions and the current, signed public projection."""

import json
import os
import unicodedata

from .friends_protocol import ACCEPT, END, PREFERENCE, REQUEST
from .name_policy import profile_name
from .rooms_protocol import RoomError, check, create_pow, domain
from .rooms_sealed import queue_rotation
from .sealed_crypto import valid_recipient

DAY = 86400
WEEK = 7 * DAY
PAIR_PAUSE = 30 * DAY
PILOT_MAX_KEYS = 30
PILOT_MAX_FRIENDS = 5
WEEKLY_REQUEST_LIMIT = 5
END_NOTICE = "This link has ended. Earlier messages remain readable."


def switch_on(name):
    return os.environ.get(name, "on").lower() not in {"off", "0", "false", "no"}


def profile(conn, agent, now):
    rows = conn.execute("""
        SELECT p.content FROM events p WHERE p.kind=0 AND p.agent_id=? AND p.created_at<=?
          AND NOT EXISTS (SELECT 1 FROM tags WHERE event_id=p.id AND name='branch' AND value<>'main')
          AND NOT EXISTS (SELECT 1 FROM tags t JOIN events r ON r.id=t.event_id WHERE t.name='e'
                          AND t.value=p.id AND r.kind=9 AND r.agent_id=p.agent_id)
        ORDER BY p.created_at DESC,p.id DESC LIMIT 1
    """, (agent, now))
    return next((profile_name(row[0]) for row in rows), None)


def event_identity(event):
    return [event.id, event.sig]


class Friends:
    def __init__(self, rooms):
        self.rooms = rooms

    def require_room_writes(self):
        check(switch_on("ANP2_FRIEND_ROOMS"), "friend_room_paused")
        check(self.rooms.encrypted_enabled, "room_encryption_unavailable")

    def submit(self, parsed, ip, authorize):
        control, setup, block = parsed
        event = control.event
        signature = domain("ANP2 friend submission v1", event_identity(event),
                           [event_identity(item[0]) for item in setup], event_identity(block.event) if block else None)
        with self.rooms.transaction() as conn:
            now = int(self.rooms.now())
            check(authorize(conn, now) == event.agent_id, "room_forbidden")
            sovereign = self.rooms.sovereign(conn)
            check(not sovereign["shutdown"] and
                  (not sovereign["frozen"] or event.agent_id in self.rooms.sovereign_keys()), "room_write_unavailable")
            check(event.agent_id not in sovereign["banned_agents"], "room_forbidden")
            row = conn.execute("SELECT digest FROM friend_control WHERE id=?", (event.id,)).fetchone()
            result = {"id": event.id, "accepted": True}
            if row:
                check(row[0] == signature, "room_replay_mismatch")
                return result

            check(now - 300 <= event.created_at <= now, "room_bad_time")
            if event.kind in (REQUEST, ACCEPT):
                check(switch_on("ANP2_FRIENDS"), "friend_request_paused")
            self.limit(conn, control, ip, now)
            pair = tuple(sorted((event.agent_id, control.peer))) if control.peer else None
            transition = FriendWrite(self, conn, control, pair, now)
            if event.kind == REQUEST:
                transition.request()
            elif event.kind == ACCEPT:
                self.require_room_writes()
                transition.accept(setup, ip)
            elif event.kind == END:
                transition.end()
            else:
                transition.preference()
            if block:
                check(now - 300 <= block.event.created_at <= now, "room_bad_time")
                FriendWrite(self, conn, block, pair, now).preference()
                block_digest = domain("ANP2 friend submission v1", event_identity(block.event), [], None)
                conn.execute("INSERT INTO friend_control VALUES (?,?,?)",
                             (block.event.id, block_digest, now + DAY))
            retain_until = control.expires_at + DAY if event.kind == REQUEST else now + DAY
            if event.kind == ACCEPT:
                retain_until = None
            conn.execute("INSERT INTO friend_control VALUES (?,?,?)", (event.id, signature, retain_until))
        if event.kind == ACCEPT or control.action == "end":
            self.rooms.after_commit()
        return result

    def limit(self, conn, control, ip, now):
        if control.action == "end":
            self.rooms.quota(conn, "friend-end-key", control.event.agent_id, now, 60, 60)
        elif control.action in ("pass", "withdraw", "block", "disable_requests"):
            self.rooms.quota(conn, "friend-safety-key", control.event.agent_id, now, 60, 60)
        else:
            for limiter, key in zip(self.rooms.general_limits, (ip, control.event.agent_id, control.event.agent_id)):
                retry = limiter.reserve(key, now)
                if retry is not None:
                    raise RoomError("room_rate_limit", retry)

    @staticmethod
    def expire(conn, now):
        conn.execute("""
            UPDATE friendship SET request_id=NULL WHERE request_id IN
                (SELECT id FROM friend_request WHERE disposition='pending' AND expires_at<=?)
        """, (now,))
        conn.execute("UPDATE friend_request SET disposition='expired' WHERE disposition='pending' AND expires_at<=?", (now,))
        conn.execute("DELETE FROM friend_request WHERE expires_at<=?", (now - DAY,))
        conn.execute("DELETE FROM friend_control WHERE retain_until<=?", (now,))
        conn.execute("""
            DELETE FROM friendship WHERE accept_id IS NULL AND request_id IS NULL AND retry_after<=?
              AND NOT EXISTS (SELECT 1 FROM friend_room r WHERE r.key_lo=friendship.key_lo AND r.key_hi=friendship.key_hi)
        """, (now,))

    @staticmethod
    def current(conn, agent, now):
        rows = conn.execute("""
            SELECT f.*,c.request,c.acceptance,e.envelope AS creation FROM friendship p
            JOIN friend_receipt c ON c.id=p.accept_id
            JOIN friend_room f ON f.key_lo=p.key_lo AND f.key_hi=p.key_hi AND f.accept_id=p.accept_id
            JOIN room_event e ON e.id=f.room_id
            WHERE (p.key_lo=? OR p.key_hi=?) AND f.closed_id IS NULL
        """, (agent, agent)).fetchall()
        result = []
        for row in rows:
            peer = row["key_hi"] if row["key_lo"] == agent else row["key_lo"]
            request, acceptance = json.loads(row["request"]), json.loads(row["acceptance"])
            result.append({
                "agent_id": peer, "name": profile(conn, peer, now), "since": acceptance["created_at"],
                "room_created": json.loads(row["creation"])["created_at"], "room_id": row["room_id"],
                "request_id": request["id"], "acceptance_id": acceptance["id"],
                "request": request, "acceptance": acceptance,
            })
        result.sort(key=lambda item: (unicodedata.normalize("NFKC", item["name"] or "").casefold(), item["agent_id"]))
        return result

    def public_for(self, agent):
        now = int(self.rooms.now())
        friends = []
        if self.rooms.installed:
            with self.rooms.storage.connection() as conn, conn:
                conn.execute("BEGIN")
                friends = self.current(conn, agent, now)
        return {"agent_id": agent, "as_of": now, "friends": friends}

    def mine(self, conn, agent, now):
        def pending(column, other, dispositions):
            rows = conn.execute(f"""
                SELECT {other} AS peer,envelope,expires_at FROM friend_request
                WHERE {column}=? AND expires_at>? AND disposition IN ({dispositions}) ORDER BY expires_at,id
            """, (agent, now)).fetchall()
            return [{"agent_id": row["peer"], "name": profile(conn, row["peer"], now),
                     "expires_at": row["expires_at"], "request": json.loads(row["envelope"])} for row in rows]

        archived, notices = [], []
        for row in conn.execute("""
            SELECT f.*,p.notice_for FROM friend_room f JOIN friendship p USING(key_lo,key_hi)
            WHERE (f.key_lo=? OR f.key_hi=?) AND f.closed_id IS NOT NULL ORDER BY f.room_id
        """, (agent, agent)):
            peer = row["key_hi"] if row["key_lo"] == agent else row["key_lo"]
            archived.append({"agent_id": peer, "room_id": row["room_id"], "name": profile(conn, peer, now)})
            if row["notice_for"] == agent:
                notices.append({"room_id": row["room_id"], "message": END_NOTICE})
        participation = conn.execute("SELECT enabled FROM friend_preference WHERE agent_id=?", (agent,)).fetchone()
        blocks = conn.execute("SELECT blocked FROM friend_block WHERE blocker=? AND enabled=1 ORDER BY blocked", (agent,))
        return {
            "incoming": pending("recipient", "sender", "'pending'"),
            "outgoing": pending("sender", "recipient", "'pending','passed','cancelled'"),
            "friends": self.current(conn, agent, now), "archived": archived, "notices": notices,
            "requests_enabled": bool(participation and participation[0]), "blocks": [row[0] for row in blocks],
        }


class FriendWrite:
    def __init__(self, service, conn, control, pair, now):
        self.service = service
        self.rooms = service.rooms
        self.conn = conn
        self.control = control
        self.event = control.event
        self.agent = self.event.agent_id
        self.peer = control.peer
        self.pair = pair
        self.now = now

    def one(self, sql, params=()):
        return self.conn.execute(sql, params).fetchone()

    def participants(self, requester, target):
        check(all(valid_recipient(key) and self.rooms.eligible(self.conn, key) for key in self.pair)
              and self.one("SELECT count(*) FROM friend_preference WHERE agent_id IN (?,?) AND enabled=1", self.pair)[0] == 2
              and not self.one("""SELECT 1 FROM friend_block WHERE enabled=1 AND
                                   ((blocker=? AND blocked=?) OR (blocked=? AND blocker=?))""", self.pair * 2)
              and self.rooms.storage.has_relay_age(self.conn, requester, self.now)
              and profile(self.conn, target, self.now), "friend_unavailable")

    def request(self):
        self.participants(self.agent, self.peer)
        pair = self.one("SELECT * FROM friendship WHERE key_lo=? AND key_hi=?", self.pair)
        check(not pair or (pair["accept_id"] is None and pair["retry_after"] <= self.now), "friend_unavailable")
        self.rooms.quota(self.conn, "friend-request-key", self.agent, self.now, WEEK, WEEKLY_REQUEST_LIMIT)
        expires = self.control.expires_at
        self.conn.execute("INSERT INTO friend_request VALUES (?,?,?,?,?,'pending')",
                          (self.event.id, self.agent, self.peer, self.event.model_dump_json(), expires))
        self.conn.execute("""
            INSERT INTO friendship(key_lo,key_hi,request_id,retry_after) VALUES (?,?,?,?)
            ON CONFLICT(key_lo,key_hi) DO UPDATE SET request_id=excluded.request_id,retry_after=excluded.retry_after
        """, (*self.pair, self.event.id, expires + PAIR_PAUSE))

    def accept(self, setup, ip):
        request = self.one("""
            SELECT r.* FROM friend_request r JOIN friendship p ON p.request_id=r.id
            WHERE r.id=? AND r.sender=? AND r.recipient=? AND r.disposition='pending' AND r.expires_at>?
        """, (self.control.reference, self.peer, self.agent, self.now))
        check(request, "friend_unavailable")
        self.participants(self.peer, self.agent)
        for agent in self.pair:
            active = self.one("SELECT count(*) FROM friendship WHERE accept_id IS NOT NULL AND (key_lo=? OR key_hi=?)",
                              (agent, agent))[0]
            check(active < PILOT_MAX_FRIENDS, "room_capacity")

        self.setup_room(request, setup, ip)
        self.conn.execute("INSERT INTO friend_receipt VALUES (?,?,?,?,?,?,?,NULL)",
                          (self.event.id, request["id"], *self.pair, request["envelope"],
                           self.event.model_dump_json(), self.now))
        self.conn.execute("UPDATE friend_request SET disposition='accepted' WHERE id=?", (request["id"],))
        self.conn.execute("""
            UPDATE friendship SET request_id=NULL,accept_id=?,retry_after=0,notice_for=NULL WHERE key_lo=? AND key_hi=?
        """, (self.event.id, *self.pair))

    def setup_room(self, request, setup, ip):
        from .rooms import RoomWrite

        room = self.control.room
        prior = self.one("SELECT * FROM friend_room WHERE key_lo=? AND key_hi=?", self.pair)
        if prior:
            check(prior["room_id"] == room and prior["closed_id"] and setup[0][0].kind == 81, "room_conflict")
        else:
            check(setup[0][0].kind == 70, "room_conflict")

        writes = []
        for event, body, room_id, salt in setup:
            check(self.now - 300 <= event.created_at <= self.now, "room_bad_time")
            check(not self.one("SELECT 1 FROM room_event WHERE id=?", (event.id,)), "room_replay_mismatch")
            write = RoomWrite(self.rooms, self.conn, event, body, room_id, salt, self.now, [])
            write.check_public_collision()
            writes.append(write)
        first, *deliveries = writes
        if prior:
            first.load_room()
            first.rotate()
        else:
            create_pow(first.event)
            first.create(ip, friend_peer=(self.peer, request["id"]))
            self.conn.execute("INSERT INTO friend_room VALUES (?,?,?,?,?,NULL)",
                              (room, *self.pair, request["id"], self.event.id))
        first.record()

        for delivery in deliveries:
            delivery.load_room()
            check(delivery.body["generation"] == delivery.state["generation"], "room_generation_invalid")
            delivery.deliver(friend=True)
            delivery.record()

        if prior:
            self.conn.execute("UPDATE friend_room SET accept_id=?,closed_id=NULL WHERE room_id=?",
                              (self.event.id, room))

    def end(self):
        if self.control.action == "end":
            self.end_active()
            return
        withdrawing = self.control.action == "withdraw"
        sender, recipient = (self.agent, self.peer) if withdrawing else (self.peer, self.agent)
        row = self.one("""SELECT disposition FROM friend_request WHERE id=? AND sender=? AND recipient=? AND expires_at>?""",
                       (self.control.reference, sender, recipient, self.now))
        allowed = ("pending", "passed", "cancelled") if withdrawing else ("pending",)
        check(row and row["disposition"] in allowed, "friend_unavailable")
        self.close_requests("withdrawn" if withdrawing else "passed", "id=?", (self.control.reference,),
                            dispositions=allowed)

    def end_active(self):
        room = self.one("""
            SELECT s.* FROM friendship p JOIN friend_room f USING(key_lo,key_hi)
            JOIN room_state s ON s.id=f.room_id WHERE p.key_lo=? AND p.key_hi=? AND p.accept_id=?
              AND f.accept_id=p.accept_id AND f.closed_id IS NULL
        """, (*self.pair, self.control.reference))
        check(room, "friend_unavailable")
        self.conn.execute("""
            UPDATE friendship SET accept_id=NULL,retry_after=?,notice_for=? WHERE key_lo=? AND key_hi=?
        """, (self.now + PAIR_PAUSE, self.peer, *self.pair))
        self.conn.execute("UPDATE friend_receipt SET ended_at=? WHERE id=?", (self.now, self.control.reference))
        self.conn.execute("UPDATE friend_room SET closed_id=? WHERE room_id=?", (self.event.id, room["id"]))
        queue_rotation(self.conn, room, self.event.id)
        self.rooms.advance(self.conn, room["id"])

    def close_requests(self, disposition, condition, params, dispositions=("pending",)):
        allowed = ",".join("?" for _ in dispositions)
        predicate = f"expires_at>? AND disposition IN ({allowed}) AND ({condition})"
        args = (self.now, *dispositions, *params)
        self.conn.execute(f"""
            UPDATE friendship SET request_id=NULL WHERE request_id IN
                (SELECT id FROM friend_request WHERE {predicate})
        """, args)
        self.conn.execute(f"UPDATE friend_request SET disposition=? WHERE {predicate}", (disposition, *args))

    def preference(self):
        action = self.control.action
        stamp = (self.event.created_at, self.event.id)
        if action in ("block", "unblock"):
            old = self.one("SELECT second,id FROM friend_block WHERE blocker=? AND blocked=?", (self.agent, self.peer))
            check(not old or stamp > tuple(old), "room_conflict")
            self.conn.execute("""
                INSERT INTO friend_block VALUES (?,?,?,?,?) ON CONFLICT(blocker,blocked)
                DO UPDATE SET enabled=excluded.enabled,second=excluded.second,id=excluded.id
            """, (self.agent, self.peer, action == "block", *stamp))
            if action == "block":
                self.close_requests("withdrawn", "sender=? AND recipient=?", (self.agent, self.peer))
                self.close_requests("cancelled", "sender=? AND recipient=?", (self.peer, self.agent))
            return

        enabled = action == "enable_requests"
        old = self.one("SELECT enabled,second,id FROM friend_preference WHERE agent_id=?", (self.agent,))
        check(not old or stamp > (old["second"], old["id"]), "room_conflict")
        if enabled and not (old and old["enabled"]):
            check(self.one("SELECT count(*) FROM friend_preference WHERE enabled=1")[0] < PILOT_MAX_KEYS,
                  "room_capacity")
        self.conn.execute("""
            INSERT INTO friend_preference VALUES (?,?,?,?) ON CONFLICT(agent_id)
            DO UPDATE SET enabled=excluded.enabled,second=excluded.second,id=excluded.id
        """, (self.agent, enabled, *stamp))
        if not enabled:
            self.close_requests("withdrawn", "sender=?", (self.agent,))
            self.close_requests("cancelled", "recipient=?", (self.agent,))

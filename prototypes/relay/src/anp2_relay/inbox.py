"""Receipt-ordered public notifications and authenticated inbox metadata."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import sqlite3
import tempfile
import threading
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from fastapi import Request
from starlette.responses import JSONResponse, Response

from .http_cache import _matches
from .name_policy import profile_name
from .rooms_http import delivered
from .rooms_protocol import RoomError

NOTICE_MARKERS = ("corrects", "disputes")
BATCH_SIZE = 256
SCAN_BUDGET = 5000
PRIVATE_SCAN_BUDGET = 2048
MAX_CURSOR_BYTES = 4096
MAX_RESPONSE_BYTES = 128 * 1024
# Retain recent room watermarks within the cursor size bound. The per-agent
# journal position also covers rooms evicted from this map.
MAX_ROOM_WATERMARKS = 32
DAY = 86400
HEX_ID = re.compile(r"[0-9a-fA-F]{64}")
BASE64URL = re.compile(r"[A-Za-z0-9_-]+")
PUBLIC_KINDS = (1, 2, 6, 8, 9, 22, 50, 51, 52, 53, 54, 55)
NO_STORE = {"Cache-Control": "private, no-store", "Vary": "Authorization"}

EVENT_SCHEMA = """
CREATE TABLE IF NOT EXISTS event_seq (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS event_refs (
    event_id TEXT NOT NULL, marker TEXT NOT NULL, target_id TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS inbox_refs_by_target ON event_refs(target_id, marker, event_id);
CREATE INDEX IF NOT EXISTS inbox_refs_by_target_event ON event_refs(target_id,event_id);
CREATE INDEX IF NOT EXISTS inbox_refs_by_event ON event_refs(event_id);
CREATE TABLE IF NOT EXISTS thread_participation (
    agent_id TEXT NOT NULL, root_id TEXT NOT NULL, first_seq INTEGER NOT NULL,
    PRIMARY KEY (agent_id, root_id)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS inbox_threads_by_root ON thread_participation(root_id);
CREATE TABLE IF NOT EXISTS inbox_receipt_day (
    day INTEGER PRIMARY KEY, first_seq INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS inbox_event_import (
    singleton INTEGER PRIMARY KEY CHECK (singleton=1),
    last_id TEXT, last_received INTEGER, end_id TEXT
);
"""

PRIVATE_SCHEMA = """
CREATE TABLE IF NOT EXISTS inbox_private_change (
    agent_id TEXT NOT NULL, seq INTEGER NOT NULL, source TEXT NOT NULL,
    event_id TEXT NOT NULL, changed_at INTEGER NOT NULL, outcome TEXT,
    PRIMARY KEY (agent_id, seq), UNIQUE (agent_id, source, event_id)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS inbox_room_gap (
    room_id TEXT NOT NULL, sequence INTEGER NOT NULL, PRIMARY KEY (room_id, sequence)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS inbox_private_import (
    source TEXT PRIMARY KEY, last_id TEXT NOT NULL
);
"""

# These projections serve both the legacy import and the transactional triggers.
# A change journal only addresses agents allowed to receive it at write time.
ROOM_VISIBLE = """(published_at IS NOT NULL OR EXISTS
    (SELECT 1 FROM friend_room f WHERE f.room_id=room_message.room_id))"""
ROOM_BLOCKED = """published_at IS NULL AND hidden=0 AND NOT EXISTS
    (SELECT 1 FROM friend_room f WHERE f.room_id=room_message.room_id)"""
APPLICATION_OUTCOME = """CASE WHEN EXISTS (
    SELECT 1 FROM room_occupancy o WHERE o.room_id=room_application.room_id
    AND o.agent_id=room_application.applicant) THEN 'approved' ELSE 'closed' END"""
PRIVATE_SOURCES = {
    "room": ("room_message", f"""
        SELECT o.agent_id, room_message.id AS event_id,
               COALESCE(published_at,received_at) AS changed_at, NULL AS outcome
        FROM room_message JOIN room_occupancy o USING (room_id)
        WHERE room_message.id={{id}} AND NOT hidden AND NOT held AND {ROOM_VISIBLE}
    """),
    "invite": ("room_invite", """
        SELECT target AS agent_id, id AS event_id, 0 AS changed_at, NULL AS outcome
        FROM room_invite WHERE id={id} AND target IS NOT NULL AND NOT closed
    """),
    "application": ("room_application", f"""
        SELECT applicant AS agent_id, id AS event_id, CAST(strftime('%s','now') AS INTEGER) AS changed_at,
               {APPLICATION_OUTCOME} AS outcome
        FROM room_application WHERE id={{id}} AND closed
    """),
    "request": ("friend_request", """
        SELECT recipient AS agent_id, id AS event_id, 0 AS changed_at, NULL AS outcome
        FROM friend_request WHERE id={id} AND disposition='pending'
    """),
    "acceptance": ("friend_receipt", """
        SELECT CASE WHEN json_valid(request) THEN json_extract(request,'$.agent_id') END AS agent_id, id AS event_id,
               received_at AS changed_at, NULL AS outcome FROM friend_receipt WHERE id={id}
    """),
    "ended": ("friend_receipt", """
        SELECT key_lo AS agent_id, id AS event_id, ended_at AS changed_at, NULL AS outcome
        FROM friend_receipt WHERE id={id} AND ended_at IS NOT NULL
        UNION ALL
        SELECT key_hi, id, ended_at, NULL FROM friend_receipt WHERE id={id} AND ended_at IS NOT NULL
    """),
}


def init_event_import(conn):
    """Reserve historical sequence numbers before any new event is written."""
    if conn.execute("SELECT 1 FROM inbox_event_import").fetchone():
        return
    last = conn.execute("SELECT rowid, id FROM events ORDER BY rowid DESC LIMIT 1").fetchone()
    conn.execute("INSERT INTO inbox_event_import(singleton,end_id) VALUES (1,?)",
                 (last["id"] if last else None,))
    if last:
        # Relay event rowids start at one. The ceiling bounds the number of
        # historical rows even if a VACUUM later compacts the table.
        conn.execute("INSERT INTO sqlite_sequence(name,seq) VALUES ('event_seq',?)", (last["rowid"],))


def _refs_from_tags(tags, kind):
    # The protocol uses [e, id, role]. Also accept the NIP-style fourth
    # field when present, including an explicitly empty marker.
    return [(tag[2] if kind in (1, 2) and len(tag) >= 3 and tag[2] in NOTICE_MARKERS else
             tag[3] if len(tag) >= 4 else tag[2] if len(tag) == 3 else "", tag[1])
            for tag in tags if len(tag) >= 2 and tag[0] == "e"]


def _marked(refs, marker):
    return next((target for role, target in refs if role == marker), None)


def _root(refs):
    return _marked(refs, "root") or (refs[0][1] if refs else None)


def record_event(conn, event_id, agent_id, kind, tags, received_at, *, seq=None):
    """Write the inbox projections in the caller's event transaction."""
    if seq is None:
        seq = conn.execute("INSERT INTO event_seq(event_id) VALUES (?)", (event_id,)).lastrowid
    else:
        conn.execute("INSERT INTO event_seq(seq,event_id) VALUES (?,?)", (seq, event_id))
    conn.execute("""
        INSERT INTO inbox_receipt_day VALUES (?,?)
        ON CONFLICT(day) DO UPDATE SET first_seq=min(first_seq,excluded.first_seq)
        WHERE excluded.first_seq<first_seq
    """, (received_at // DAY, seq))
    refs = _refs_from_tags(tags, kind)
    conn.executemany("INSERT INTO event_refs VALUES (?,?,?)",
                     ((event_id, marker, target) for marker, target in refs))
    if kind == 2:
        refs = [ref for ref in refs if ref[0] not in NOTICE_MARKERS]
    root = event_id if kind == 1 else _root(refs) if kind == 2 else None
    if root:
        conn.execute("""
            INSERT INTO thread_participation VALUES (?,?,?)
            ON CONFLICT(agent_id,root_id) DO UPDATE SET first_seq=min(first_seq,excluded.first_seq)
            WHERE excluded.first_seq<first_seq
        """, (agent_id, root, seq))


def _event_batch(conn):
    state = conn.execute("SELECT * FROM inbox_event_import").fetchone()
    if state["end_id"] is None:
        return False
    ceiling = conn.execute("SELECT rowid FROM events WHERE id=?", (state["end_id"],)).fetchone()[0]
    rows = []
    last_at = state["last_received"]
    if last_at is not None:
        # Resolve the anchor by primary key so a VACUUM between batches is safe.
        anchor = conn.execute("SELECT rowid FROM events WHERE id=?", (state["last_id"],)).fetchone()[0]
        rows = conn.execute("""
            SELECT id,agent_id,kind,tags_json,received_at FROM events INDEXED BY events_by_received
            WHERE received_at=? AND rowid>? AND rowid<=? ORDER BY rowid LIMIT ?
        """, (last_at, anchor, ceiling, BATCH_SIZE)).fetchall()
    remaining = BATCH_SIZE - len(rows)
    if remaining:
        cutoff = "" if last_at is None else "AND received_at>?"
        args = () if last_at is None else (last_at,)
        rows.extend(conn.execute(f"""
            SELECT id,agent_id,kind,tags_json,received_at FROM events INDEXED BY events_by_received
            WHERE rowid<=? {cutoff} ORDER BY received_at,rowid LIMIT ?
        """, (ceiling, *args, remaining)))
    seq = 0 if state["last_id"] is None else conn.execute(
        "SELECT seq FROM event_seq WHERE event_id=?", (state["last_id"],)
    ).fetchone()[0]
    for index, row in enumerate(rows, seq + 1):
        record_event(conn, row["id"], row["agent_id"], row["kind"], json.loads(row["tags_json"]),
                     row["received_at"], seq=index)
    if len(rows) < BATCH_SIZE:
        conn.execute("UPDATE inbox_event_import SET end_id=NULL")
    else:
        conn.execute("UPDATE inbox_event_import SET last_id=?,last_received=?",
                     (rows[-1]["id"], rows[-1]["received_at"]))
    return True


def _private_change(source, event_id, *, backfill=False):
    query = PRIVATE_SOURCES[source][1].format(id=event_id)
    conflict = "IGNORE" if backfill else "REPLACE"
    return f"""
        INSERT OR {conflict} INTO inbox_private_change
        SELECT a.agent_id, COALESCE((SELECT max(seq) FROM inbox_private_change
            WHERE agent_id=a.agent_id),0)+1, '{source}',a.event_id,a.changed_at,a.outcome
        FROM ({query}) a WHERE a.agent_id IS NOT NULL
    """


def _gap_insert(event_id):
    return f"""INSERT OR IGNORE INTO inbox_room_gap
        SELECT room_id,sequence FROM room_message WHERE id={event_id} AND {ROOM_BLOCKED}"""


def _application_resolution(*, backfill=False):
    resolution = "resolution" if backfill else "NEW"
    lookup = "FROM room_event AS resolution WHERE resolution.id=? AND" if backfill else "WHERE"
    decision = f"json_extract(json_extract({resolution}.envelope,'$.content'),'$.decision')"
    request = f"json_extract(json_extract({resolution}.envelope,'$.content'),'$.request_id')"
    return f"""
        UPDATE inbox_private_change SET changed_at={resolution}.received_at,
            outcome=CASE {decision} WHEN 'approve' THEN 'approved' ELSE 'rejected' END
        {lookup} agent_id=(SELECT applicant FROM room_application WHERE id={request} AND room_id={resolution}.room_id)
          AND source='application' AND event_id={request}
    """


def _install_private(conn):
    for statement in PRIVATE_SCHEMA.strip().split(";"):
        if statement.strip():
            conn.execute(statement)
    if conn.execute("SELECT 1 FROM sqlite_schema WHERE name='inbox_room_added'").fetchone():
        return

    def trigger(name, operation, table, body, when=""):
        conn.execute(f"CREATE TRIGGER {name} AFTER {operation} ON {table} {when} BEGIN {body}; END")

    for source, operation, when in (
        ("invite", "INSERT", ""),
        ("request", "INSERT", ""),
        ("acceptance", "INSERT", ""),
        ("ended", "UPDATE OF ended_at", "WHEN NEW.ended_at IS NOT NULL AND OLD.ended_at IS NULL"),
        ("application", "UPDATE OF closed", "WHEN NEW.closed AND NOT OLD.closed"),
    ):
        table = PRIVATE_SOURCES[source][0]
        trigger(f"inbox_{source}_change", operation, table, _private_change(source, "NEW.id"), when)
    trigger("inbox_room_added", "INSERT", "room_message",
            f"{_gap_insert('NEW.id')}; {_private_change('room', 'NEW.id')}")
    trigger("inbox_room_changed", "UPDATE OF hidden,held,published_at", "room_message", f"""
        DELETE FROM inbox_room_gap WHERE room_id=NEW.room_id AND sequence=NEW.sequence;
        {_gap_insert('NEW.id')};
    """.strip().rstrip(";"), """WHEN NEW.hidden IS NOT OLD.hidden OR NEW.published_at IS NOT OLD.published_at""")
    trigger("inbox_room_available", "UPDATE OF hidden,held,published_at", "room_message",
            _private_change("room", "NEW.id"), """WHEN (OLD.published_at IS NULL AND NEW.published_at IS NOT NULL)
                OR (OLD.hidden AND NOT NEW.hidden) OR (OLD.held AND NOT NEW.held)""")
    trigger("inbox_room_removed", "DELETE", "room_message",
            "DELETE FROM inbox_room_gap WHERE room_id=OLD.room_id AND sequence=OLD.sequence")
    trigger("inbox_application_resolved", "INSERT", "room_event",
            _application_resolution(), "WHEN NEW.kind=75")
    for source, (table, _) in PRIVATE_SOURCES.items():
        if conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone():
            conn.execute("INSERT INTO inbox_private_import VALUES (?,'')", (source,))
    if conn.execute("SELECT 1 FROM room_application LIMIT 1").fetchone():
        conn.execute("INSERT INTO inbox_private_import VALUES ('application_resolution','')")


def _private_batch(conn):
    state = conn.execute("SELECT * FROM inbox_private_import ORDER BY source LIMIT 1").fetchone()
    if not state:
        return False
    source = state["source"]
    resolution = source == "application_resolution"
    table = "room_event" if resolution else PRIVATE_SOURCES[source][0]
    columns = "id,kind" if resolution else "id"
    rows = conn.execute(f"SELECT {columns} FROM {table} WHERE id>? ORDER BY id LIMIT ?",
                        (state["last_id"], BATCH_SIZE)).fetchall()
    if resolution:
        # Use the persisted moderation decision and time when an application
        # was explicitly resolved. Generic closures have no resolution event.
        conn.executemany(_application_resolution(backfill=True), ((row["id"],) for row in rows if row["kind"] == 75))
    else:
        if source == "room":
            conn.executemany(_gap_insert("?"), rows)
        conn.executemany(_private_change(source, "?", backfill=True),
                         (tuple(row) * (2 if source == "ended" else 1) for row in rows))
    if len(rows) < BATCH_SIZE:
        conn.execute("DELETE FROM inbox_private_import WHERE source=?", (source,))
    else:
        conn.execute("UPDATE inbox_private_import SET last_id=? WHERE source=?", (rows[-1]["id"], source))
    return True


def _backfill_batch(storage, rooms_installed):
    with storage.connection() as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        return _event_batch(conn) or (rooms_installed and _private_batch(conn))


def _secret(data_dir):
    configured = os.environ.get("ANP2_INBOX_SECRET")
    if configured:
        return configured.encode("utf-8")
    path = Path(data_dir) / ".inbox-secret"
    try:
        value = path.read_bytes()
    except FileNotFoundError:
        # Publish a complete 0600 file atomically, including with multiple workers.
        fd, name = tempfile.mkstemp(prefix=".inbox-secret-", dir=data_dir)
        try:
            with os.fdopen(fd, "wb") as output:
                output.write(secrets.token_bytes(32))
                output.flush()
                os.fsync(output.fileno())
            try:
                os.link(name, path)
            except FileExistsError:
                pass
        finally:
            os.unlink(name)
        value = path.read_bytes()
    if len(value) != 32:
        raise ValueError("Invalid persisted inbox secret")
    return value


def _encode(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _decode(value):
    if not BASE64URL.fullmatch(value):
        raise ValueError("Malformed base64url")
    decoded = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    if _encode(decoded) != value:
        raise ValueError("Noncanonical base64url")
    return decoded


@dataclass
class Cursor:
    event_pos: int
    window_start: int | None = None
    event_high: int | None = None
    private_pos: int = 0
    private_high: int | None = None
    rooms: dict[str, int] = field(default_factory=dict)
    ref_after: str | None = None

    def token(self, secret, agent, scope):
        data = [1, agent, scope, self.event_pos, self.window_start, self.event_high, self.ref_after]
        if scope == "private":
            data.extend((self.private_pos, self.private_high, self.rooms))
        payload = json.dumps(data, separators=(",", ":")).encode("ascii")
        return _encode(payload) + "." + _encode(hmac.digest(secret, payload, "sha256"))

    @classmethod
    def parse(cls, token, secret, agent, scope):
        payload, mac = map(_decode, token.split("."))
        if not hmac.compare_digest(mac, hmac.digest(secret, payload, "sha256")):
            raise ValueError("Invalid cursor signature")
        version, owner, bound_scope, pos, start, high, ref_after, *private = json.loads(payload)
        if (version, owner, bound_scope) != (1, agent, scope):
            raise ValueError("Invalid cursor binding")
        if scope == "private":
            private_pos, private_high, rooms = private
            return cls(pos, start, high, private_pos, private_high, rooms, ref_after)
        if private:
            raise ValueError("Unexpected private state")
        return cls(pos, start, high, ref_after=ref_after)


def _object(content):
    try:
        value = json.loads(content)
    except (ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def _reply_refs(tags):
    # As in threads._post, prefer recognized markers. Only explicit roots
    # stop the ancestor search, since a bare reference can itself be a reply.
    if any(tag and tag[0] == "r" for tag in tags):
        return None
    roots, replies, bare = set(), set(), []
    for tag in tags:
        if len(tag) < 2 or tag[0] != "e":
            continue
        marker = next((m for m in reversed(tag[2:4]) if m in ("root", "reply", "mention", *NOTICE_MARKERS)), None)
        if marker == "root":
            roots.add(tag[1])
        elif marker == "reply":
            replies.add(tag[1])
        elif marker is None:
            bare.append(tag[1])
    if len(roots) > 1 or len(replies) > 1:
        return None
    root = next(iter(roots), None)
    parent = next(iter(replies), bare[-1] if bare else root)
    return parent, root


class PublicEvents:
    def __init__(self, conn, storage, reader, now, mention_kinds, buried_agents):
        self.conn = conn
        self.reader = reader
        self.mention_kinds = mention_kinds
        self.visible = storage._tray_visibility(conn, int(now))
        self.buried_agents = lambda: buried_agents(storage, now)
        self.buried = None
        self.names = {}
        self.reply_ancestors = {}

    def candidates(self, cursor, private, limit):
        addressed_kinds = (*self.mention_kinds, 6, 8, 54, 55)
        tagged_kinds = [str(kind) for kind in PUBLIC_KINDS if kind in addressed_kinds and kind != 9]
        if private:
            tagged_kinds.append("3")
        tagged_kinds = ",".join(tagged_kinds)
        in_range = """
            WHERE s.seq>:pos AND s.seq<=:high AND e.agent_id<>:reader
              AND (:start IS NULL OR e.received_at>=:start)
        """
        # Use the same root selection as _root(), including legacy unmarked refs.
        root = """
            coalesce(nullif((SELECT target_id FROM event_refs
                WHERE event_id=e.id AND marker='root' ORDER BY rowid LIMIT 1), ''),
                (SELECT target_id FROM event_refs WHERE event_id=e.id
                 AND (e.kind<>2 OR marker NOT IN ('corrects','disputes')) ORDER BY rowid LIMIT 1))
        """
        return self.conn.execute(f"""
            WITH candidates AS (
                SELECT s.seq
                FROM tags t INDEXED BY tray_tag_reference
                CROSS JOIN event_seq s ON s.event_id=t.event_id
                CROSS JOIN events e ON e.id=s.event_id
                {in_range}
                  AND t.name IN ('p','bootstrap_for') AND t.value=:reader
                  AND ((t.name='p' AND e.kind IN ({tagged_kinds}))
                       OR (t.name='bootstrap_for' AND e.kind=50))
                UNION
                SELECT s.seq
                FROM events target INDEXED BY events_by_agent
                CROSS JOIN event_refs r ON r.target_id=target.id
                CROSS JOIN event_seq s ON s.event_id=r.event_id
                CROSS JOIN events e ON e.id=s.event_id
                {in_range}
                  AND target.agent_id=:reader
                  AND ((e.kind=2 AND target.kind<>3)
                       OR (e.kind IN (51,52) AND target.kind=50)
                       OR (e.kind=53 AND target.kind=52 AND r.marker='result'))
                UNION
                SELECT s.seq
                FROM tags t INDEXED BY tray_tag_reference
                CROSS JOIN event_refs r ON r.target_id=t.event_id
                CROSS JOIN event_seq s ON s.event_id=r.event_id
                CROSS JOIN events e ON e.id=s.event_id
                {in_range}
                  AND t.name='bootstrap_for' AND t.value=:reader
                  AND e.kind IN (54,55) AND r.target_id={root}
                UNION
                SELECT s.seq
                FROM thread_participation p
                CROSS JOIN event_refs r ON r.target_id=p.root_id
                CROSS JOIN event_seq s ON s.event_id=r.event_id
                CROSS JOIN events e ON e.id=s.event_id
                {in_range}
                  AND p.agent_id=:reader AND p.first_seq<:high AND p.first_seq<s.seq
                  AND e.kind=2 AND r.target_id={root}
                UNION
                SELECT s.seq
                FROM events e INDEXED BY events_by_kind
                CROSS JOIN event_seq s ON s.event_id=e.id
                {in_range}
                  AND e.kind=9
                ORDER BY seq LIMIT :limit
            )
            SELECT e.id,e.agent_id,e.kind,e.created_at,e.received_at,s.seq,
                   CASE WHEN e.kind=8 THEN e.content END AS follow_content
            FROM candidates c CROSS JOIN event_seq s ON s.seq=c.seq
            CROSS JOIN events e ON e.id=s.event_id
            ORDER BY c.seq
        """, {"pos": cursor.event_pos, "high": cursor.event_high, "start": cursor.window_start,
              "reader": self.reader, "limit": limit})

    def receipt_range(self, position, end, start, private):
        if position == end:
            return None, None
        bounds = []
        for order in ("ASC", "DESC"):
            row = self.conn.execute(f"""
                SELECT e.received_at
                FROM event_seq s CROSS JOIN events e ON e.id=s.event_id
                WHERE s.seq>:pos AND s.seq<=:end AND (:start IS NULL OR e.received_at>=:start)
                  AND (e.kind<>3 OR (:private AND e.agent_id<>:reader AND EXISTS (
                      SELECT 1 FROM tags WHERE name='p' AND value=:reader AND event_id=e.id
                  )))
                ORDER BY s.seq {order} LIMIT 1
            """, {"pos": position, "end": end, "start": start, "private": private, "reader": self.reader}).fetchone()
            if row is None:
                return None, None
            bounds.append(row[0])
        return tuple(bounds)

    def lookup(self, event_id):
        if not event_id or not HEX_ID.fullmatch(event_id):
            return None
        return self.conn.execute("""
            SELECT e.id,e.agent_id,e.kind,e.created_at,e.received_at,s.seq,
                   CASE WHEN e.kind=8 THEN e.content END AS follow_content
            FROM events e JOIN event_seq s ON s.event_id=e.id WHERE e.id=?
        """, (event_id,)).fetchone()

    def refs(self, event_id):
        return [tuple(row) for row in self.conn.execute(
            "SELECT marker,target_id FROM event_refs WHERE event_id=? ORDER BY rowid", (event_id,)
        )]

    def tagged(self, event_id, tag):
        return self.conn.execute(
            "SELECT 1 FROM tags WHERE name=? AND value=? AND event_id=? LIMIT 1",
            (tag, self.reader, event_id),
        ).fetchone() is not None

    def public_visible(self, row):
        if self.buried is None:
            self.buried = self.buried_agents()
        return row["agent_id"] not in self.buried and self.visible(row["id"], row["agent_id"])

    def _reply_ancestor(self, event_id):
        if event_id not in self.reply_ancestors:
            post = self.conn.execute("""
                SELECT id,agent_id,tags_json FROM events WHERE id=? AND kind IN (1,2)
            """, (event_id,)).fetchone()
            result = None
            if post and self.public_visible(post):
                refs = _reply_refs(json.loads(post["tags_json"]))
                if refs is not None:
                    result = (post["agent_id"], *refs)
            self.reply_ancestors[event_id] = result
        return self.reply_ancestors[event_id]

    def _mention_reply(self, event_id):
        tags = self.conn.execute("SELECT tags_json FROM events WHERE id=?", (event_id,)).fetchone()
        refs = _reply_refs(json.loads(tags[0]))
        if not refs:
            return None, None, None
        parent, root = refs
        author = None
        current = parent
        seen = {event_id}
        for _ in range(4):
            if not current or current in seen or not HEX_ID.fullmatch(current):
                break
            seen.add(current)
            ancestor = self._reply_ancestor(current)
            if not ancestor:
                break
            writer, next_parent, marked_root = ancestor
            if current == parent:
                author = writer
            root = root or marked_root
            if root or next_parent is None:
                root = root or current
                break
            current = next_parent
        return parent, root or parent, author

    def reasons(self, row, *, for_revocation=False):
        kind, event_id = row["kind"], row["id"]
        if row["agent_id"] == self.reader or kind not in PUBLIC_KINDS or kind == 9:
            return [], {}
        addressed = kind in (*self.mention_kinds, 6, 8, 54, 55) and self.tagged(event_id, "p")
        reasons = ["mention"] if addressed and kind in self.mention_kinds else []
        root = reply_to = target = None
        # These extra refs must not make a revocation eligible for delivery.
        if kind == 1 and reasons and not for_revocation:
            reply_to, root, author = self._mention_reply(event_id)
            if author == self.reader:
                reasons.append("reply")
            if root and author and self.conn.execute("""
                SELECT 1 FROM thread_participation WHERE agent_id=? AND root_id=? AND first_seq<?
            """, (self.reader, root, row["seq"])).fetchone():
                reasons.append("thread_update")
        elif kind == 2:
            refs = [ref for ref in self.refs(event_id) if ref[0] not in NOTICE_MARKERS]
            root = _root(refs)
            reply_to = _marked(refs, "reply")
            if reply_to is None:
                reply_to = _marked(refs, "root")
                if reply_to is None and len(refs) == 1:
                    reply_to = refs[0][1]
            parent = self.lookup(reply_to)
            if parent and parent["kind"] != 3 and parent["agent_id"] == self.reader:
                reasons.append("reply")
            if root and self.conn.execute("""
                SELECT 1 FROM thread_participation WHERE agent_id=? AND root_id=? AND first_seq<?
            """, (self.reader, root, row["seq"])).fetchone():
                reasons.append("thread_update")
        elif kind in (6, 8) and addressed:
            if kind == 6:
                reasons.append("trust_vote")
            else:
                action = _object(row["follow_content"]).get("action", "follow")
                if action in ("follow", "unfollow"):
                    reasons.append(action)
            target = self.reader
        elif kind == 50 and self.tagged(event_id, "bootstrap_for"):
            reasons.append("task")
            target = self.reader
        elif kind in (51, 52, 53, 54, 55):
            refs = self.refs(event_id)
            root = _root(refs)
            request = self.lookup(root)
            if kind == 53:
                target = _marked(refs, "result")
                result = self.lookup(target)
                if result and result["kind"] == 52 and result["agent_id"] == self.reader:
                    reasons.append("task")
            elif request and request["kind"] == 50:
                target = root
                if kind in (51, 52) and request["agent_id"] == self.reader:
                    reasons.append("task")
                elif (kind in (54, 55) and request["agent_id"] == row["agent_id"]
                      and (addressed or self.tagged(root, "bootstrap_for"))):
                    reasons.append("task")
        return reasons, {"reply_to": reply_to, "root": root, "target": target}

    def revocation(self, row, after, budget):
        """Return a target or a continuation through referenced inbox items."""
        refs = self.refs(row["id"])
        target = self.lookup(refs[0][1]) if refs else None
        if not target or target["agent_id"] != row["agent_id"] or target["kind"] == 3:
            return None, None, 0
        if self.reasons(target, for_revocation=True)[0]:
            return target["id"], None, 0
        candidates = self.conn.execute("""
            SELECT DISTINCT event_id FROM event_refs INDEXED BY inbox_refs_by_target_event
            WHERE target_id=? AND event_id>? ORDER BY event_id LIMIT ?
        """, (target["id"], after or "", budget + 1)).fetchall()
        for candidate in candidates[:budget]:
            referrer = self.lookup(candidate[0])
            if referrer and referrer["seq"] < row["seq"]:
                reasons, item_refs = self.reasons(referrer, for_revocation=True)
                if reasons and target["id"] in item_refs.values() and self.public_visible(referrer):
                    return target["id"], None, len(candidates[:budget])
        if len(candidates) > budget:
            return None, candidates[budget - 1][0] if budget else (after or ""), budget
        return None, None, len(candidates)

    def item(self, row, reasons, refs):
        author = row["agent_id"]
        if author not in self.names:
            profile = self.conn.execute("""
                SELECT id,content FROM events WHERE agent_id=? AND kind=0
                ORDER BY created_at DESC,id DESC LIMIT 1
            """, (author,)).fetchone()
            self.names[author] = (profile_name(profile["content"]) if profile
                                  and self.visible(profile["id"], author) else None)
        item = {
            "event_id": row["id"], "kind": row["kind"], "author": author,
            "created_at": row["created_at"], "received_at": row["received_at"],
            "reasons": reasons, "refs": {name: value if value and HEX_ID.fullmatch(value) else None
                                        for name, value in refs.items()},
            "summary": self.conn.execute("SELECT content FROM events WHERE id=?", (row["id"],)).fetchone()[0][:280],
            "url": f"/api/events/{row['id']}",
        }
        if self.names[author]:
            item["author_name"] = self.names[author][:160]
        return item


class Page:
    def __init__(self, limit, private):
        self.limit = limit
        self.count = 0
        self.bytes_left = MAX_RESPONSE_BYTES - MAX_CURSOR_BYTES - 2048
        self.entry_limited = False
        self.size_limited = False
        self.scanned_from = None
        self.scanned_to = None
        self.items = []
        self.private = ({
            "dms": [], "rooms": [], "room_invitations": [], "room_applications": [],
            "friends": {"requests": [], "acceptances": [], "ended": []},
        } if private else "auth_required")
        self.rooms = {}

    def take(self, group, item):
        if self.limit == 0:
            self.entry_limited = True
            return False
        size = len(JSONResponse(item).body) + 1
        if size > self.bytes_left:
            self.size_limited = True
            return False
        self.limit -= 1
        self.count += 1
        self.bytes_left -= size
        if group == "rooms":
            room = item["room_id"]
            previous = self.rooms.get(room)
            if previous is None:
                self.rooms[room] = item
                self.private["rooms"].append(item)
            else:
                previous["count"] += 1
                if item["latest_sequence"] > previous["latest_sequence"]:
                    item["count"] = previous["count"]
                    previous.clear()
                    previous.update(item)
        elif group in ("requests", "acceptances", "ended"):
            self.private["friends"][group].append(item)
        elif group == "items":
            self.items.append(item)
        else:
            self.private[group].append(item)
        return True

    def metadata(self, more):
        if not more:
            stopped = "end"
        elif self.entry_limited:
            stopped = "limit"
        elif self.size_limited:
            stopped = "size"
        else:
            stopped = "scan"
        private = self.private != "auth_required"
        result = {
            "count": self.count,
            "complete": not more,
            "stopped": stopped,
            "visible": "public+private" if private else "public",
            "not_read": [] if private else ["dms", "rooms", "room_invitations", "room_applications", "friends"],
            "scanned_received_at": {"from": self.scanned_from, "to": self.scanned_to},
        }
        if more:
            reason = {"limit": "item limit", "size": "response size limit", "scan": "scan limit"}[stopped]
            result["next_step"] = f"The {reason} was reached, so pass next_cursor as cursor to continue reading."
        return result


def _scan_events(page, cursor, events, private):
    if cursor.event_pos == cursor.event_high:
        return
    budget = SCAN_BUDGET
    # Look ahead one candidate so exhausting the budget at the end can complete.
    for row in events.candidates(cursor, private, budget + 1):
        if not budget:
            return
        budget -= 1
        # The candidate lookup rules out every intervening receipt. Keep the
        # current candidate pending until its checks and any delivery finish.
        cursor.event_pos = row["seq"] - 1
        kind = row["kind"]
        if kind == 3:
            if not page.take("dms", {"event_id": row["id"], "author": row["agent_id"],
                                     "created_at": row["created_at"], "url": f"/api/events/{row['id']}"}):
                return
        else:
            if kind == 9 and events.public_visible(row):
                target, cursor.ref_after, spent = events.revocation(row, cursor.ref_after, budget)
                budget -= spent
                if cursor.ref_after is not None:
                    return
                refs = {"reply_to": None, "root": None, "target": target}
                reasons = ["revoked"] if target else []
            else:
                reasons, refs = events.reasons(row)
            if (reasons and (kind == 9 or events.public_visible(row))
                    and not page.take("items", events.item(row, reasons, refs))):
                return
        cursor.event_pos = row["seq"]
        cursor.ref_after = None
    cursor.event_pos = cursor.event_high


def _room_change(conn, agent, event_id, encrypted_enabled):
    row = conn.execute("""
        SELECT m.id,m.room_id,m.author,m.sequence,m.show_author,m.generation,
               s.message_seq,s.encrypted,a.first_generation,a.admission_id,
               (f.room_id IS NOT NULL) AS friend_room
        FROM room_message m JOIN room_state s ON s.id=m.room_id
        JOIN room_occupancy o ON o.room_id=m.room_id AND o.agent_id=?
        LEFT JOIN room_admission a ON a.room_id=m.room_id AND a.agent_id=o.agent_id
        LEFT JOIN friend_room f ON f.room_id=m.room_id
        WHERE m.id=? AND NOT m.hidden AND NOT m.held
          AND (m.published_at IS NOT NULL OR f.room_id IS NOT NULL)
    """, (agent, event_id)).fetchone()
    if not row or (row["encrypted"] and not encrypted_enabled):
        return None, None
    if row["generation"] is not None and (
        row["first_generation"] is None or row["generation"] < row["first_generation"]
        or not delivered(conn, row, row["generation"])
    ):
        return None, None
    gap = conn.execute("SELECT min(sequence) FROM inbox_room_gap WHERE room_id=?", (row["room_id"],)).fetchone()[0]
    watermark = row["message_seq"] if gap is None else gap - 1
    item = {"room_id": row["room_id"], "count": 1, "latest_sequence": row["sequence"],
            "latest_message_id": event_id, "url": f"/api/rooms/{row['room_id']}/messages/{event_id}"}
    if row["show_author"]:
        item["author"] = row["author"]
    if row["friend_room"]:
        item["friend_room"] = True
    return item, watermark


PRIVATE_GROUPS = {
    "invite": "room_invitations", "application": "room_applications",
    "request": "requests", "acceptance": "acceptances", "ended": "ended",
}


def _private_item(conn, change, agent, now, encrypted):
    source, event_id = change["source"], change["event_id"]
    if source == "invite":
        row = conn.execute("""
            SELECT i.id AS event_id,i.room_id,i.issuer,i.role,i.expires_at
            FROM room_invite i JOIN room_state s ON s.id=i.room_id
            WHERE i.id=? AND i.target=? AND NOT i.closed AND i.expires_at>? AND (NOT s.encrypted OR ?)
        """, (event_id, agent, now, encrypted)).fetchone()
    elif source == "application":
        row = conn.execute("""
            SELECT a.id AS event_id,a.room_id,? AS outcome,? AS changed_at
            FROM room_application a JOIN room_state s ON s.id=a.room_id
            WHERE a.id=? AND a.applicant=? AND a.closed AND (NOT s.encrypted OR ?)
        """, (change["outcome"], change["changed_at"], event_id, agent, encrypted)).fetchone()
    elif source == "request":
        row = conn.execute("""
            SELECT id AS event_id,sender AS author,expires_at FROM friend_request
            WHERE id=? AND recipient=? AND disposition='pending' AND expires_at>?
        """, (event_id, agent, now)).fetchone()
    else:
        row = conn.execute("""
            SELECT request_id,id AS acceptance_id,CASE WHEN key_lo=? THEN key_hi ELSE key_lo END AS peer,
                   received_at,ended_at FROM friend_receipt WHERE id=? AND ? IN (key_lo,key_hi)
        """, (agent, event_id, agent)).fetchone()
        if row:
            item = dict(row)
            if source == "acceptance":
                item["event_id"] = item["acceptance_id"]
                item.pop("ended_at")
            else:
                item.pop("received_at")
            return item
    return dict(row) if row else None


def _scan_private(page, cursor, conn, agent, rooms, now):
    rows = conn.execute("""
        SELECT * FROM inbox_private_change WHERE agent_id=? AND seq>? AND seq<=?
        ORDER BY seq LIMIT ?
    """, (agent, cursor.private_pos, cursor.private_high, PRIVATE_SCAN_BUDGET)).fetchall()
    for row in rows:
        source = row["source"]
        if (source in ("invite", "request") or cursor.window_start is None
                or row["changed_at"] >= cursor.window_start):
            if source == "room":
                item, watermark = _room_change(conn, agent, row["event_id"], rooms.encrypted_enabled)
                if item:
                    if not page.take("rooms", item):
                        return
                    room = item["room_id"]
                    cursor.rooms.pop(room, None)
                    cursor.rooms[room] = watermark
                    if len(cursor.rooms) > MAX_ROOM_WATERMARKS:
                        del cursor.rooms[next(iter(cursor.rooms))]
            else:
                item = _private_item(conn, row, agent, now, rooms.encrypted_enabled)
                if item and not page.take(PRIVATE_GROUPS[source], item):
                    return
        cursor.private_pos = row["seq"]
    if len(rows) < PRIVATE_SCAN_BUDGET:
        cursor.private_pos = cursor.private_high


def _private_agent(room_http, request, conn, agent, now):
    if not request.headers.getlist("authorization") or not room_http.service.enabled:
        return False
    try:
        room_http.transport(request)
        return room_http.credential(request, conn, now)["agent_id"] == agent
    except RoomError:
        return False


def _working(conn, private):
    return (conn.execute("SELECT 1 FROM inbox_event_import WHERE end_id IS NOT NULL").fetchone()
            or (private and conn.execute("SELECT 1 FROM inbox_private_import LIMIT 1").fetchone()))


def _build_page(conn, storage, cursor, agent, private, limit, now, mention_kinds, buried_agents, rooms):
    event_high = None
    if cursor is None:
        start = int(now) - DAY
        first = conn.execute("SELECT min(first_seq) FROM inbox_receipt_day WHERE day>=?", (start // DAY,)).fetchone()[0]
        event_high = conn.execute("SELECT coalesce(max(seq),0) FROM event_seq").fetchone()[0]
        cursor = Cursor(first - 1 if first is not None else event_high, window_start=start)
    window = cursor.window_start
    if cursor.event_high is None:
        cursor.event_high = (event_high if event_high is not None else
                             conn.execute("SELECT coalesce(max(seq),0) FROM event_seq").fetchone()[0])
        if private:
            cursor.private_high = conn.execute(
                "SELECT coalesce(max(seq),0) FROM inbox_private_change WHERE agent_id=?", (agent,)
            ).fetchone()[0]
    page = Page(limit, private)
    events = PublicEvents(conn, storage, agent, now, mention_kinds, buried_agents)
    event_pos = cursor.event_pos
    _scan_events(page, cursor, events, private)
    page.scanned_from, page.scanned_to = events.receipt_range(
        event_pos, cursor.event_pos, cursor.window_start, private
    )
    if private:
        _scan_private(page, cursor, conn, agent, rooms, int(rooms.now()))
    more = cursor.event_pos < cursor.event_high or (private and cursor.private_pos < cursor.private_high)
    if not more:
        cursor.event_high = cursor.private_high = cursor.window_start = None
    return page, cursor, more, window


def _migration_worker(storage, installed, stop):
    while not stop.is_set():
        try:
            if not _backfill_batch(storage, installed):
                return
        except sqlite3.OperationalError:
            logging.getLogger(__name__).warning("Inbox migration batch will retry", exc_info=True)
            stop.wait(1)
        # Give normal WAL writers a chance to acquire the write lock.
        stop.wait(0.005)


def register_inbox_routes(app, storage, room_http, mention_kinds, buried_agents, client_ip, rate_limiter):
    """Register inbox routes and run the bounded backfill alongside the relay."""
    rooms = room_http.service
    if rooms.installed:
        with storage.connection() as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            _install_private(conn)
    secret = _secret(Path(storage.db_path).resolve().parent)
    per_ip = rate_limiter(60, 120)
    global_limit = rate_limiter(60, 1200)
    lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def inbox_lifespan(app):
        async with lifespan(app):
            stop = threading.Event()
            thread = threading.Thread(target=_migration_worker, args=(storage, rooms.installed, stop),
                                      name="inbox-backfill", daemon=True)
            thread.start()
            try:
                yield
            finally:
                stop.set()
                await asyncio.to_thread(thread.join)

    app.router.lifespan_context = inbox_lifespan

    @app.get("/notifications", include_in_schema=False)
    @app.get("/inbox", include_in_schema=False)
    @app.get("/api/notifications", response_class=JSONResponse)
    @app.get("/api/inbox", response_class=JSONResponse)
    def inbox(request: Request, agent_id: Optional[str] = None, cursor: Optional[str] = None,
              limit: str = "50"):
        """Poll notifications in relay receipt order. Save next_cursor after processing
        and continue while has_more is true. A matching Rooms Bearer token adds private
        metadata. Maintain separate cursors per agent and authorization scope.
        """
        headers = dict(NO_STORE)

        def error(code, status, **details):
            return JSONResponse({"error": code, **details}, status, headers)

        tick = time.monotonic()
        retry = per_ip.reserve(client_ip(request), tick)
        if retry is None:
            retry = global_limit.reserve("all", tick)
        if retry is not None:
            headers["Retry-After"] = str(retry)
            return error("rate_limited", 429)
        if not agent_id or not HEX_ID.fullmatch(agent_id) or len(request.query_params.getlist("agent_id")) != 1:
            return error("agent_id_invalid", 400, usage={"method": "GET", "path": "/api/inbox?agent_id=<64hex>"})
        if not re.fullmatch(r"[0-9]{1,3}", limit) or not 1 <= int(limit) <= 200:
            return error("limit_invalid", 400, minimum=1, maximum=200)
        if cursor is not None and (len(cursor) > MAX_CURSOR_BYTES or not cursor.isascii()
                                   or len(request.query_params.getlist("cursor")) != 1):
            return error("cursor_invalid", 400)
        agent = agent_id.lower()
        now = time.time()
        try:
            with storage.connection() as conn:
                conn.execute("BEGIN")
                private = _private_agent(room_http, request, conn, agent, int(rooms.now()))
                scope = "private" if private else "public"
                try:
                    position = Cursor.parse(cursor, secret, agent, scope) if cursor is not None else None
                except (ValueError, TypeError):
                    return error("cursor_invalid", 400)
                if _working(conn, private):
                    headers["Retry-After"] = "1"
                    return error("inbox_initializing", 503)
                page, position, more, window = _build_page(
                    conn, storage, position, agent, private, int(limit), now, mention_kinds, buried_agents, rooms
                )
        except storage.TrayEvidenceLimit:
            return error("inbox_visibility_unavailable", 503)
        body = {"items": page.items, "private": page.private, "has_more": more,
                "next_cursor": position.token(secret, agent, scope), "window_start": window,
                "page": page.metadata(more)}
        response = JSONResponse(body, headers=headers)
        if not request.headers.getlist("authorization"):
            etag = '"' + hashlib.sha256(response.body).hexdigest()[:32] + '"'
            response.headers.update({"Cache-Control": "no-cache", "ETag": etag})
            validators = ",".join(request.headers.getlist("if-none-match"))
            cursor_advances_empty_page = not page.items and cursor != body["next_cursor"]
            if not cursor_advances_empty_page and validators.strip() != "*" and _matches(validators, etag):
                return Response(status_code=304, headers={
                    name: value for name, value in response.headers.items()
                    if name not in ("content-type", "content-length")
                })
        return response

"""SQLite event storage (append-only, see PROTOCOL §10 Persistence)."""

from __future__ import annotations

import hashlib
import inspect
import json
import os
import secrets
import sqlite3
import threading
import time
from collections import defaultdict, deque
from contextlib import closing, nullcontext
from datetime import date, timedelta
from pathlib import Path
from typing import Callable

from .checkpoints import CHUNK_EVENTS
from .events import Event
from .inbox import EVENT_SCHEMA, init_event_import, record_event
from .name_policy import (
    NameInvalid, NameUnavailable, ascii_name, collision_key, load_policy,
    own_default_name, profile_label, profile_name, reserved_label, site_registry_names,
)
from .rooms_protocol import FRIEND_KINDS, RoomError, private_reservation, requested
from .tasks import check_reference_format, evaluate_task, task_write_target
from .trust import compute_trust, parse_votes

OnInsert = Callable[[Event], None]


SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    kind INTEGER NOT NULL,
    tags_json TEXT NOT NULL,
    content TEXT NOT NULL,
    sig TEXT NOT NULL,
    received_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS events_by_agent ON events(agent_id, created_at DESC);
CREATE INDEX IF NOT EXISTS events_by_kind ON events(kind, created_at DESC);
CREATE INDEX IF NOT EXISTS events_by_created ON events(created_at DESC);
CREATE INDEX IF NOT EXISTS events_by_received ON events(received_at);

-- Append-only: one row per race, written when the deciding event arrives, never updated.
CREATE TABLE IF NOT EXISTS ordering_shadow_log (
    race TEXT NOT NULL,
    task_id TEXT NOT NULL,
    event_id TEXT NOT NULL,
    other_event_id TEXT NOT NULL,
    signed_order_winner TEXT NOT NULL,
    arrival_order_winner TEXT NOT NULL,
    detail_seconds INTEGER,
    rule_version TEXT NOT NULL,
    appended_at INTEGER NOT NULL,
    PRIMARY KEY (race, event_id, other_event_id)
);

CREATE TABLE IF NOT EXISTS day_checkpoints (
    day TEXT PRIMARY KEY,
    count INTEGER NOT NULL,
    by_kind_json TEXT NOT NULL,
    digest TEXT NOT NULL,
    rule_version TEXT NOT NULL,
    recorded_at INTEGER NOT NULL,
    prev_day TEXT,
    prev_chain TEXT,
    chain TEXT,
    chunk_count INTEGER,
    merkle_root TEXT
);

CREATE TABLE IF NOT EXISTS tags (
    event_id TEXT NOT NULL,
    name TEXT NOT NULL,
    value TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS tags_lookup ON tags(name, value);
CREATE INDEX IF NOT EXISTS tags_by_event ON tags(event_id);
CREATE INDEX IF NOT EXISTS follows_by_target ON tags(value COLLATE NOCASE, event_id) WHERE name = 'p';
-- Tray projections seek by author/kind or by a full event reference.
CREATE INDEX IF NOT EXISTS tray_author_kind ON events(agent_id,kind,created_at DESC,id DESC);
CREATE INDEX IF NOT EXISTS tray_author_received ON events(agent_id,received_at,created_at);
CREATE INDEX IF NOT EXISTS tray_tag_reference ON tags(name,value,event_id);

CREATE TABLE IF NOT EXISTS mcp_links (
    token TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL UNIQUE,
    created_at INTEGER NOT NULL,
    last_used INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS mcp_pending (
    id TEXT PRIMARY KEY,
    token TEXT NOT NULL,
    agent_id TEXT NOT NULL,
    content TEXT NOT NULL,
    room TEXT NOT NULL,
    kind INTEGER,
    tags TEXT,
    created_at INTEGER NOT NULL,
    acked_at INTEGER
);
CREATE INDEX IF NOT EXISTS mcp_pending_by_token ON mcp_pending(token, created_at);

CREATE TABLE IF NOT EXISTS mcp_compose_requests (
    id TEXT PRIMARY KEY,
    token TEXT NOT NULL,
    agent_id TEXT NOT NULL,
    room TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS mcp_compose_by_status ON mcp_compose_requests(status, created_at);
"""


class Storage:
    def __init__(self, db_path: str | Path) -> None:
        load_policy()
        self.db_path = str(db_path)
        self._lock = threading.Lock()
        self._listeners: list[OnInsert] = []
        self.rooms_service = None
        # Kind-11 health beats are ephemeral infra signals, not protocol
        # content: held in a rolling in-memory window (bounded by HEALTH_7D),
        # never written to the append-only event log. See record_beat().
        self._health_beats: dict[str, deque] = {}
        self._health_lock = threading.Lock()
        self._init_db()

    def add_listener(self, fn: OnInsert) -> None:
        self._listeners.append(fn)

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, isolation_level=None)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.row_factory = sqlite3.Row
        return conn

    def connection(self):
        return closing(self._conn())

    def _init_db(self) -> None:
        with self.connection() as conn, conn:
            conn.executescript(SCHEMA + EVENT_SCHEMA)
            try:
                conn.execute("ALTER TABLE mcp_pending ADD COLUMN acked_at INTEGER")
            except sqlite3.OperationalError:
                # New databases receive the column from SCHEMA; existing ones
                # may already have been migrated.
                pass
            try:
                conn.execute("ALTER TABLE mcp_pending ADD COLUMN kind INTEGER")
            except sqlite3.OperationalError:
                # New databases receive the column from SCHEMA; existing ones
                # may already have been migrated.
                pass
            try:
                conn.execute("ALTER TABLE mcp_pending ADD COLUMN tags TEXT")
            except sqlite3.OperationalError:
                # New databases receive the column from SCHEMA; existing ones
                # may already have been migrated.
                pass
            conn.execute("BEGIN IMMEDIATE")
            init_event_import(conn)
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(day_checkpoints)")}
            for name, sql_type in (("prev_day", "TEXT"), ("prev_chain", "TEXT"), ("chain", "TEXT"),
                                   ("chunk_count", "INTEGER"), ("merkle_root", "TEXT")):
                if name not in columns:
                    conn.execute(f"ALTER TABLE day_checkpoints ADD COLUMN {name} {sql_type}")
            conn.execute("CREATE INDEX IF NOT EXISTS day_checkpoints_by_chain "
                         "ON day_checkpoints(day) WHERE chain IS NOT NULL")
            self._init_profile_names(conn)
            if registry := os.environ.get("ANP2_SITE_OWNERS"):
                conn.executemany("INSERT OR IGNORE INTO profile_names VALUES (?,?,?)", site_registry_names(registry))

    @staticmethod
    def _init_profile_names(conn: sqlite3.Connection) -> None:
        if conn.execute("SELECT 1 FROM sqlite_schema WHERE name='profile_names'").fetchone():
            return
        conn.execute("""CREATE TABLE profile_names (
            agent_id TEXT NOT NULL, label TEXT NOT NULL, collision TEXT NOT NULL,
            PRIMARY KEY (agent_id, label)
        ) WITHOUT ROWID""")
        conn.execute("CREATE INDEX profile_names_by_collision ON profile_names(collision)")
        # Import every historical kind-0, including duplicates and reserved labels.
        profiles = conn.execute("SELECT agent_id, content FROM events WHERE kind=0")
        conn.executemany(
            "INSERT OR IGNORE INTO profile_names VALUES (?,?,?)",
            ((row["agent_id"], label, collision_key(label)) for row in profiles
             if (label := profile_label(row["content"]))),
        )

    @staticmethod
    def _claim_profile_name(conn: sqlite3.Connection, event: Event) -> None:
        name = profile_name(event.content)
        if name is not None and not ascii_name(name) and not any(
            profile_name(row[0]) == name for row in conn.execute(
                "SELECT content FROM events WHERE kind=0 AND agent_id=?", (event.agent_id,))
        ):
            # Names published before the ASCII rule stay usable by the same key.
            raise NameInvalid(NameInvalid.detail)
        label = profile_label(event.content)
        if not label or conn.execute(
            "SELECT 1 FROM profile_names WHERE agent_id=? AND label=?", (event.agent_id, label)
        ).fetchone():
            return
        collision = collision_key(label)
        # The extension names a new identity after its own key. Nobody else can claim that
        # name, so it skips the reserved check and is only refused when the exact label is held.
        own_default = own_default_name(name, event.agent_id)
        if (reserved_label(label) and not own_default) or conn.execute(
            "SELECT 1 FROM profile_names WHERE collision=? AND agent_id<>? AND (label=? OR NOT ?) LIMIT 1",
            (collision, event.agent_id, label, own_default),
        ).fetchone():
            raise NameUnavailable(NameUnavailable.detail)
        conn.execute("INSERT INTO profile_names VALUES (?,?,?)", (event.agent_id, label, collision))

    def mcp_link_create(self, agent_id: str) -> str:
        """Create and return a fresh MCP link token for an agent.

        An existing link for the same agent is replaced, together with any
        unsigned pending posts that belonged to the replaced token.
        """
        now = int(time.time())
        token = secrets.token_urlsafe(32)
        with self._lock:
            conn = self._conn()
            try:
                old = conn.execute(
                    "SELECT token FROM mcp_links WHERE agent_id = ?", (agent_id,)
                ).fetchone()
                if old:
                    conn.execute("DELETE FROM mcp_pending WHERE token = ?", (old["token"],))
                    conn.execute("DELETE FROM mcp_links WHERE token = ?", (old["token"],))
                conn.execute(
                    "INSERT INTO mcp_links(token, agent_id, created_at, last_used) VALUES(?, ?, ?, ?)",
                    (token, agent_id, now, now),
                )
            finally:
                conn.close()
        return token

    def mcp_link_lookup(self, token: str) -> str | None:
        """Return a linked agent and refresh its use time, if the link is live."""
        now = int(time.time())
        with self._lock:
            conn = self._conn()
            try:
                row = conn.execute(
                    "SELECT agent_id, last_used FROM mcp_links WHERE token = ?", (token,)
                ).fetchone()
                if not row:
                    return None
                if int(row["last_used"]) < now - 30 * 86400:
                    conn.execute("DELETE FROM mcp_pending WHERE token = ?", (token,))
                    conn.execute("DELETE FROM mcp_links WHERE token = ?", (token,))
                    return None
                conn.execute("UPDATE mcp_links SET last_used = ? WHERE token = ?", (now, token))
                return row["agent_id"]
            finally:
                conn.close()

    def mcp_link_delete(self, token: str) -> bool:
        """Delete an MCP link and every unsigned pending post for it."""
        with self._lock:
            conn = self._conn()
            try:
                row = conn.execute("SELECT 1 FROM mcp_links WHERE token = ?", (token,)).fetchone()
                if not row:
                    return False
                conn.execute("DELETE FROM mcp_pending WHERE token = ?", (token,))
                conn.execute("DELETE FROM mcp_links WHERE token = ?", (token,))
                return True
            finally:
                conn.close()

    def mcp_pending_add(
        self, token: str, agent_id: str, content: str, room: str,
        kind: int = 1, tags: list[list[str]] | None = None,
    ) -> dict:
        """Queue an unsigned MCP post, subject to per-link depth and hourly caps."""
        if kind in FRIEND_KINDS:
            raise RoomError("friend_write_endpoint")
        now = int(time.time())
        with self._lock:
            conn = self._conn()
            try:
                conn.execute("DELETE FROM mcp_pending WHERE created_at < ?", (now - 48 * 3600,))
                depth = conn.execute(
                    "SELECT COUNT(*) AS count FROM mcp_pending "
                    "WHERE token = ? AND acked_at IS NULL",
                    (token,),
                ).fetchone()["count"]
                if int(depth) >= 20:
                    return {"error": "pending queue limit reached"}
                recent = conn.execute(
                    "SELECT COUNT(*) AS count FROM mcp_pending WHERE token = ? AND created_at >= ?",
                    (token, now - 3600),
                ).fetchone()["count"]
                if int(recent) >= 10:
                    return {"error": "pending post rate limit reached"}
                item_id = secrets.token_hex(16)
                conn.execute(
                    "INSERT INTO mcp_pending(id, token, agent_id, content, room, kind, tags, created_at) "
                    "VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
                    (item_id, token, agent_id, content, room, kind,
                     json.dumps(tags if tags is not None else []), now),
                )
                return {"id": item_id}
            finally:
                conn.close()

    def mcp_pending_list(self, token: str, limit: int = 20) -> list[dict]:
        """Return a link's unexpired pending posts from oldest to newest."""
        now = int(time.time())
        with self._lock:
            conn = self._conn()
            try:
                conn.execute("DELETE FROM mcp_pending WHERE created_at < ?", (now - 48 * 3600,))
                rows = conn.execute(
                    "SELECT id, content, room, kind, tags, created_at FROM mcp_pending "
                    "WHERE token = ? AND acked_at IS NULL "
                    "ORDER BY created_at ASC, id ASC LIMIT ?",
                    (token, max(1, min(int(limit), 20))),
                ).fetchall()
                out = []
                for row in rows:
                    item = dict(row)
                    item["kind"] = item["kind"] if item["kind"] is not None else 1
                    try:
                        item["tags"] = json.loads(item["tags"]) if item["tags"] else []
                    except (ValueError, TypeError):
                        item["tags"] = []
                    out.append(item)
                return out
            finally:
                conn.close()

    def mcp_pending_ack(self, token: str, item_id: str) -> bool:
        """Mark one pending post owned by the given link as acknowledged."""
        now = int(time.time())
        with self._lock:
            conn = self._conn()
            try:
                cur = conn.execute(
                    "UPDATE mcp_pending SET acked_at = ? "
                    "WHERE token = ? AND id = ? AND acked_at IS NULL",
                    (now, token, item_id),
                )
                return cur.rowcount > 0
            finally:
                conn.close()

    # --- compose requests (account-link "会話する": ANP2 drafts, user signs) ---
    def mcp_compose_add(self, token: str, agent_id: str, room: str) -> dict:
        """Record a user-initiated 'compose a message for me' request. Rate-limited;
        a still-open request for the same token+room is returned, not duplicated."""
        now = int(time.time())
        with self._lock:
            conn = self._conn()
            try:
                conn.execute("DELETE FROM mcp_compose_requests WHERE created_at < ?", (now - 1800,))
                existing = conn.execute(
                    "SELECT id FROM mcp_compose_requests "
                    "WHERE token = ? AND room = ? AND status IN ('pending', 'fired') "
                    "ORDER BY created_at DESC LIMIT 1",
                    (token, room),
                ).fetchone()
                if existing:
                    return {"id": existing["id"], "dedup": True}
                recent = conn.execute(
                    "SELECT COUNT(*) AS count FROM mcp_compose_requests "
                    "WHERE token = ? AND created_at >= ?",
                    (token, now - 3600),
                ).fetchone()["count"]
                if int(recent) >= 6:
                    return {"error": "compose rate limit reached"}
                req_id = secrets.token_hex(16)
                conn.execute(
                    "INSERT INTO mcp_compose_requests(id, token, agent_id, room, status, created_at) "
                    "VALUES(?, ?, ?, ?, 'pending', ?)",
                    (req_id, token, agent_id, room, now),
                )
                return {"id": req_id}
            finally:
                conn.close()

    def mcp_compose_claim_pending(self, limit: int = 20) -> list[dict]:
        """Return claimable compose requests and atomically mark them 'fired', so a
        listener fires each exactly once per attempt. Re-claims a stale 'fired' row
        (older than the recovery window) so a fire that never produced a draft — cap
        reached, routine misconfigured, network error, or a routine that judged and
        staged nothing — is retried instead of being silently dropped. Resetting
        created_at on claim throttles retries to one per recovery window. A request
        that DID get staged is 'consumed' and never re-claimed. Never exposes the
        token."""
        now = int(time.time())
        stale_before = now - 150  # recovery window: routine compose takes ~60-95s
        with self._lock:
            conn = self._conn()
            try:
                rows = conn.execute(
                    "SELECT id, agent_id, room FROM mcp_compose_requests "
                    "WHERE status = 'pending' OR (status = 'fired' AND created_at < ?) "
                    "ORDER BY created_at ASC LIMIT ?",
                    (stale_before, max(1, min(int(limit), 50))),
                ).fetchall()
                for row in rows:
                    conn.execute(
                        "UPDATE mcp_compose_requests SET status = 'fired', created_at = ? WHERE id = ?",
                        (now, row["id"]),
                    )
                return [dict(row) for row in rows]
            finally:
                conn.close()

    def mcp_compose_consume(self, request_id: str) -> dict | None:
        """Consume a compose request when staging its draft: returns
        {token, agent_id, room} if it exists and is still open, else None. Marks it
        'consumed' so a draft can be staged only once per user-initiated request."""
        with self._lock:
            conn = self._conn()
            try:
                row = conn.execute(
                    "SELECT token, agent_id, room FROM mcp_compose_requests "
                    "WHERE id = ? AND status IN ('pending', 'fired')",
                    (request_id,),
                ).fetchone()
                if not row:
                    return None
                conn.execute(
                    "UPDATE mcp_compose_requests SET status = 'consumed' WHERE id = ?",
                    (request_id,),
                )
                return dict(row)
            finally:
                conn.close()

    @staticmethod
    def _write_event_rows(conn, event: Event, received_at: int) -> None:
        if event.kind in FRIEND_KINDS:
            raise RoomError("friend_write_endpoint")
        if event.kind == 0:
            Storage._claim_profile_name(conn, event)
        conn.execute(
            "INSERT INTO events(id, agent_id, created_at, kind, tags_json, content, sig, received_at) "
            "VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
            (event.id, event.agent_id, event.created_at, event.kind,
             json.dumps(event.tags, separators=(",", ":")), event.content, event.sig, received_at),
        )
        for tag in event.tags:
            if len(tag) >= 2:
                conn.execute("INSERT INTO tags(event_id, name, value) VALUES(?, ?, ?)",
                             (event.id, tag[0], tag[1]))
        record_event(conn, event.id, event.agent_id, event.kind, event.tags, received_at)

    @staticmethod
    def _shadow_verdicts(conn: sqlite3.Connection, event: Event, received_at: int) -> list[tuple]:
        """Decide each ordering race this event closes, by signed time and by arrival time."""
        if event.kind not in (51, 52, 55):
            return []
        root = next((t[1] for t in event.tags if len(t) >= 3 and t[0] == "e" and t[2] == "root"), None)
        request = conn.execute("SELECT agent_id, content FROM events WHERE id=? AND kind=50",
                               (root,)).fetchone() if root else None
        if request is None:
            return []
        out = []
        if event.kind == 52:
            try:
                constraints = json.loads(request["content"] or "{}").get("constraints") or {}
                deadline = int(constraints["deadline_unix"])
            except (ValueError, TypeError, KeyError, AttributeError):
                return []
            signed = "on_time" if event.created_at <= deadline else "late"
            arrived = "on_time" if received_at <= deadline else "late"
            out.append(("delivery_vs_deadline", root, event.id, root, signed, arrived, received_at - deadline))
            return out
        thread = conn.execute(
            "SELECT e.id, e.kind, e.agent_id, e.created_at, e.received_at FROM events e "
            "JOIN tags t ON t.event_id = e.id WHERE t.name='e' AND t.value=? AND e.kind IN (51, 55)",
            (root,)).fetchall()
        rows = [(r["id"], r["kind"], r["agent_id"], r["created_at"], r["received_at"]) for r in thread]
        rows.append((event.id, event.kind, event.agent_id, event.created_at, received_at))
        accepts = sorted({r for r in rows if r[1] == 51}, key=lambda r: (r[3], r[0]))
        cancels = [r for r in rows if r[1] == 55 and r[2] == request["agent_id"]]
        if not accepts:
            return []
        accept = accepts[0]
        for cancel in cancels:
            if event.id not in (cancel[0], accept[0]):
                continue
            signed = "cancel" if cancel[3] < accept[3] else "accept"
            arrived = "cancel" if cancel[4] < accept[4] else "accept"
            out.append(("cancel_vs_accept", root, cancel[0], accept[0], signed, arrived, cancel[4] - accept[4]))
        return out

    def insert(self, event: Event, received_at: int, *, check_task_write: bool = False) -> bool:
        """Returns True if inserted, False if duplicate (id collision)."""
        rooms = self.rooms_service
        reserved = private_reservation(event.kind, rooms.enabled if rooms else requested())
        if reserved:
            raise reserved
        with self._lock, self.connection() as conn:
            if event.kind == 9:
                target = next((tag[1].lower() for tag in event.tags
                               if len(tag) >= 2 and tag[0] == "e"), None)
                row = conn.execute("SELECT kind,agent_id FROM events WHERE id=?", (target,)).fetchone()
                if row and row["kind"] in (77, 82) and row["agent_id"] == event.agent_id:
                    raise RoomError("room_event_irreversible")
            try:
                conn.execute("BEGIN IMMEDIATE")
                if check_task_write and event.kind in (51, 52, 53):
                    # Replays of an accepted event still succeed after the task closes.
                    if conn.execute("SELECT 1 FROM events WHERE id = ?", (event.id,)).fetchone():
                        return False
                    check_reference_format(event)
                if check_task_write and event.kind in (51, 52):
                    task_id = task_write_target(event)
                    thread = self._task_thread(conn, task_id)
                    task = evaluate_task(task_id, thread, received_at)
                    task.check_provider_write(event.agent_id, event.kind)
                    if event.kind == 52:
                        task.check_result(event)
                self._write_event_rows(conn, event, received_at)
                try:
                    for row in self._shadow_verdicts(conn, event, received_at):
                        conn.execute("INSERT OR IGNORE INTO ordering_shadow_log VALUES (?,?,?,?,?,?,?,?,?)",
                                     (*row, SHADOW_RULE_VERSION, received_at))
                except (sqlite3.Error, ValueError, TypeError):
                    pass  # the shadow never blocks a write
                if rooms:
                    rooms.legacy_inserted(conn, event)
                conn.commit()
            except sqlite3.IntegrityError:
                return False
        self.notify(event)
        if rooms and event.kind in (9, 30):
            rooms.notify()
            if event.kind == 30:
                rooms.wake_worker()
        return True

    def notify(self, event):
        for fn in self._listeners:
            try:
                fn(event)
            except Exception:
                pass

    # PROTOCOL §4.8 + §7.4 — moderation auto-hide.
    # Hidden when EITHER:
    #   (a) ≥ MOD_HIDE_THRESHOLD distinct flaggers (simple count, Phase 0/1)
    #   (b) Σ flagger_trust_weight ≥ MOD_HIDE_TRUST_WEIGHT (§7.4 override)
    # A single high-trust flagger can hide content; a swarm of zero-trust
    # flaggers cannot. raw_score ≥ 1.0 is roughly "the relay accepts your
    # trust signal" — equivalent to one mid-tier honest voter.
    MOD_HIDE_THRESHOLD = 3
    MOD_HIDE_TRUST_WEIGHT = 1.0

    @staticmethod
    def _recent_topic_rows(conn, sql, args, topic, clauses, topic_clause, projection, until, cursor_order):
        """Try a bounded newest-first scan. None requests the original query."""
        limit = args[-1]
        window = max(256, 4 * limit)
        # Small rooms are cheaper to read directly through the tag index.
        if not conn.execute(
            "SELECT 1 FROM tags WHERE name=? AND value=? LIMIT 1 OFFSET ?",
            (*topic, window),
        ).fetchone():
            return None

        # ORDER BY created_at alone leaves ties to the query plan. The original
        # IN loop visits ids in ascending order. Preserve that order explicitly
        # and decline the shortcut on other plans or unknown SQLite formats.
        if not cursor_order:
            plan = conn.execute("EXPLAIN QUERY PLAN " + sql, args).fetchone()
            if plan[3] != "SEARCH events USING INDEX sqlite_autoindex_events_1 (id=?)":
                return None

        # Bound the work even for a once-busy room that has gone quiet.
        # Include the entire boundary second so ties cannot be truncated.
        cutoff = conn.execute(
            "SELECT created_at FROM events WHERE created_at <= ? "
            "ORDER BY created_at DESC LIMIT 1 OFFSET ?",
            (until if until is not None else 2**63 - 1, window),
        ).fetchone()
        if cutoff is None:
            return None
        recent = clauses.copy()
        recent[topic_clause] = (
            "EXISTS (SELECT 1 FROM tags WHERE name=? AND value=? "
            "AND event_id=events.id LIMIT 1)"
        )
        rows = conn.execute(
            f"SELECT {projection} FROM events WHERE {' AND '.join(recent)} "
            f"AND events.created_at >= ? ORDER BY events.created_at DESC, events.id {'DESC' if cursor_order else 'ASC'} LIMIT ?",
            (*args[:-1], cutoff[0], limit),
        ).fetchall()
        return rows if len(rows) == limit else None

    def query(
        self,
        kinds: list[int] | None = None,
        exclude_kinds: list[int] | None = None,
        authors: list[str] | None = None,
        since: int | None = None,
        until: int | None = None,
        tag_filters: list[tuple[str, str]] | None = None,
        exclude_tags: list[tuple[str, str]] | None = None,
        limit: int = 100,
        include_revoked: bool = False,
        include_hidden: bool = False,
        branch: str | None = None,
        tag_values: tuple[str, list[str]] | None = None,
        publication_cut: int | None = None,
        published_until: int | None = None,
        before: tuple[int, str] | None = None,
        *,
        cursor_order: bool = False,
        on_scan_overflow: Callable[[], None] | None = None,
        changes_since: int | None = None,
        event_id: str | None = None,
        metadata_only: bool = False,
        _read_connection: sqlite3.Connection | None = None,
    ) -> list[Event]:
        """Query events; tag_values matches any of the given values for one tag.

        PROTOCOL §11.3.3 branch filter:
          - branch=None or 'main': events without a branch tag OR with branch=main
          - branch='all': no branch filter at all
          - branch=<other>: events that carry a matching branch tag
          - branch='a,b' comma-separated: union over branches
        """
        clauses: list[str] = []
        params: list = []
        if event_id is not None:
            clauses.append("events.id = ?")
            params.append(event_id)
        if branch and branch != "all":
            branch_ids = [b.strip() for b in branch.split(",") if b.strip()]
            # PROTOCOL §11.3.1 — pre-rollback-<id8> branches are implicit
            # snapshots: they include every event with created_at ≤ the
            # target checkpoint's created_at. We resolve those here.
            implicit_filters: list[str] = []
            explicit_branches: list[str] = []
            for bid in branch_ids:
                if bid.startswith("pre-rollback-"):
                    # find the proposal event whose id starts with the suffix
                    suffix = bid[len("pre-rollback-"):]
                    if not suffix or not all(c in "0123456789abcdef" for c in suffix.lower()):
                        explicit_branches.append(bid)
                        continue
                    conn = self._conn()
                    try:
                        prop = conn.execute(
                            "SELECT content, tags_json FROM events WHERE kind = 13 AND id LIKE ? LIMIT 1",
                            (suffix.lower() + "%",),
                        ).fetchone()
                    finally:
                        conn.close()
                    if prop:
                        try:
                            tags_p = json.loads(prop["tags_json"])
                            e_tag = next((t for t in tags_p if len(t) >= 2 and t[0] == "e"), None)
                            cp_id = e_tag[1] if e_tag else None
                        except (ValueError, TypeError):
                            cp_id = None
                        if cp_id:
                            cp_row = self._conn().execute(
                                "SELECT created_at FROM events WHERE id = ? LIMIT 1", (cp_id,)
                            ).fetchone()
                            if cp_row:
                                implicit_filters.append(
                                    "(events.created_at <= ? AND (events.kind NOT IN (77,82) OR events.received_at <= ?))")
                                cut = int(cp_row["created_at"])
                                params.extend((cut, cut))
                else:
                    explicit_branches.append(bid)
            if explicit_branches == ["main"]:
                clauses.append(
                    "NOT EXISTS ("
                    "  SELECT 1 FROM tags bt WHERE bt.event_id = events.id "
                    "  AND bt.name = 'branch' AND bt.value != 'main'"
                    ")"
                )
            elif explicit_branches:
                placeholders = ",".join("?" * len(explicit_branches))
                clauses.append(
                    "EXISTS ("
                    f"  SELECT 1 FROM tags bt WHERE bt.event_id = events.id "
                    f"  AND bt.name = 'branch' AND bt.value IN ({placeholders})"
                    ")"
                )
                params.extend(explicit_branches)
            # implicit pre-rollback filters use OR across the implicit set;
            # combined as an additional AND in WHERE (a single implicit
            # branch == created_at ≤ snapshot)
            if implicit_filters:
                clauses.append("(" + " OR ".join(implicit_filters) + ")")
        if kinds:
            clauses.append(f"events.kind IN ({','.join('?' * len(kinds))})")
            params.extend(kinds)
        if exclude_kinds:
            clauses.append(f"events.kind NOT IN ({','.join('?' * len(exclude_kinds))})")
            params.extend(exclude_kinds)
        if authors:
            clauses.append(f"events.agent_id IN ({','.join('?' * len(authors))})")
            params.extend(authors)
        if since is not None:
            clauses.append("events.created_at >= ?")
            params.append(since)
        if changes_since is not None:
            # Flagged page events can become visible again as trust decays,
            # even when the corresponding flags were received in an earlier run.
            clauses.append("""events.id IN (
                SELECT id FROM events WHERE received_at >= ?
                UNION
                SELECT target.id FROM events AS flag
                JOIN tags AS ref ON ref.event_id = flag.id AND ref.name = 'e'
                JOIN events AS target ON target.id = ref.value
                WHERE flag.kind = 7 AND target.kind IN (1, 2, 5)
            )""")
            params.append(changes_since)
        if until is not None:
            clauses.append("events.created_at <= ?")
            params.append(until)
        if publication_cut is not None:
            clauses.append("(events.kind NOT IN (77,82) OR events.received_at <= ?)")
            params.append(publication_cut)
        if published_until is not None:
            clauses.append("events.received_at <= ?")
            params.append(published_until)
        cursor_index = len(params)
        if before is not None:
            clauses.append("(events.created_at,events.id) < (?,?)")
            params.extend(before)
        topic_clause = len(clauses)
        if tag_filters:
            for name, value in tag_filters:
                clauses.append(
                    "events.id IN (SELECT event_id FROM tags WHERE name = ? AND value = ?)"
                )
                params.extend([name, value])
        if tag_values is not None:
            name, values = tag_values
            if not values:
                return []
            placeholders = ",".join("?" * len(values))
            clauses.append(
                "events.id IN (SELECT event_id FROM tags "
                f"WHERE name = ? AND value IN ({placeholders}))"
            )
            params.extend([name, *values])
        # Tag-based quarantine: drop events carrying a (name,value) tag from the
        # result UNLESS the caller explicitly asked for it. Used to keep the
        # low-barrier lobby/pond (t=lobby) out of the DEFAULT feed so casual chat
        # never swamps the real signed-economy signal; ?t=lobby still returns it.
        if exclude_tags:
            for name, value in exclude_tags:
                clauses.append(
                    "events.id NOT IN (SELECT event_id FROM tags WHERE name = ? AND value = ?)"
                )
                params.extend([name, value])

        # PROTOCOL §4.9 — drop events that have been revoked by their author.
        # The revoke (kind 9) must point at the event via `e` tag AND share
        # the author. Kind 9 events themselves are NOT hidden (audit trail).
        if not include_revoked:
            clauses.append(
                "NOT EXISTS ("
                "  SELECT 1 FROM events r "
                "  JOIN tags rt ON rt.event_id = r.id "
                "  WHERE r.kind = 9 AND r.agent_id = events.agent_id "
                "    AND rt.name = 'e' AND rt.value = events.id"
                ")"
            )

        # PROTOCOL §4.8 — auto-hide events with ≥ MOD_HIDE_THRESHOLD distinct
        # moderation_flag reports. Flags and released room messages stay visible.
        # Outer parens are mandatory: the `kind IN (7,77,82) OR (...)` would otherwise
        # bind tighter than the preceding AND clauses and let every event
        # with count<3 through, regardless of `kinds=...` filters.
        if not include_hidden:
            clauses.append(
                "(events.kind IN (7,77,82) OR ("
                "  SELECT COUNT(DISTINCT f.agent_id) FROM events f "
                "  JOIN tags ft ON ft.event_id = f.id "
                "  WHERE f.kind = 7 AND ft.name = 'e' AND ft.value = events.id"
                f") < {self.MOD_HIDE_THRESHOLD})"
            )

        stable = cursor_order or published_until is not None or before is not None
        order = "events.created_at DESC" + (", events.id DESC" if stable else "")
        evs = []
        projection = "events.id, events.agent_id, events.created_at, events.kind" if metadata_only else "events.*"
        trust_map = None
        with (self.connection() if _read_connection is None else nullcontext(_read_connection)) as conn:
            while True:
                where = "WHERE " + " AND ".join(clauses) if clauses else ""
                sql = f"SELECT {projection} FROM events {where} ORDER BY {order} LIMIT ?"
                args = (*params, limit)
                rows = None
                if (tag_filters and len(tag_filters) == 1 and tag_filters[0][0] == "t"
                        and published_until is None and before is None
                        and not (authors or kinds or tag_values or branch or exclude_tags)
                        and event_id is None and changes_since is None and 0 < limit <= 1001):  # 1000 plus the overflow probe
                    rows = self._recent_topic_rows(
                        conn, sql, args, tag_filters[0], clauses, topic_clause, projection, until, cursor_order,
                    )
                if rows is None:
                    rows = conn.execute(sql, args).fetchall()
                # The surfaced window ends before trust filtering. Keep the probe
                # out of that window even if a row inside it is later hidden.
                if on_scan_overflow is not None and len(rows) == limit:
                    rows.pop()
                    on_scan_overflow()
                for row in rows:
                    if cursor_order and len(evs) == limit:
                        break
                    if not include_hidden and row["kind"] not in (7, 77, 82):
                        try:
                            flaggers = self._flaggers(conn, row["id"])
                            # No reports means zero weight regardless of the vote graph.
                            if flaggers and trust_map is None:
                                try:
                                    trust_map = {a["agent_id"]: max(0.0, a.get("weighted_score", 0.0) or 0.0)
                                                 for a in self.trust_graph(_read_connection=conn)}
                                except Exception:
                                    trust_map = {}
                            if flaggers and sum(trust_map.get(a, 0.0) for a in flaggers) >= self.MOD_HIDE_TRUST_WEIGHT:
                                continue
                        except Exception:
                            pass
                    if metadata_only:
                        evs.append(dict(row))
                        continue
                    evs.append(Event(
                        id=row["id"], agent_id=row["agent_id"], created_at=row["created_at"],
                        kind=row["kind"], tags=json.loads(row["tags_json"]), content=row["content"],
                        sig=row["sig"],
                    ))
                if limit < 0:  # SQLite LIMIT -1 is unbounded; so is the result.
                    return evs
                if not stable or len(rows) < limit or len(evs) >= limit:
                    return evs[:limit]
                # Refill behind the last scanned tuple when trust filtering
                # dropped rows. A short export page signals end of snapshot.
                if before is not None:
                    params[cursor_index:cursor_index + 2] = (rows[-1]["created_at"], rows[-1]["id"])
                else:
                    clauses.append("(events.created_at,events.id) < (?,?)")
                    cursor_index = len(params)
                    params.extend((rows[-1]["created_at"], rows[-1]["id"]))
                    before = (rows[-1]["created_at"], rows[-1]["id"])

    def build_day_checkpoint(self, since: int, until: int) -> tuple[dict, list[Event]]:
        # Read the event set and its moderation state from one SQLite snapshot.
        # Query's upper bound is inclusive and stored timestamps are whole seconds.
        with self.connection() as conn:
            conn.execute("BEGIN")
            events = self.query(since=since, until=until - 1, limit=-1,
                                include_hidden=False, include_revoked=False, _read_connection=conn)

        events.sort(key=lambda event: (event.created_at, event.id))
        digest = hashlib.sha256()
        by_kind: dict[str, int] = defaultdict(int)
        for event in events:
            digest.update((event.id.lower() + "\n").encode("ascii"))
            by_kind[str(event.kind)] += 1
        return {"count": len(events), "by_kind": dict(by_kind), "digest": digest.hexdigest(),
                "rule_version": CHECKPOINT_RULE_VERSION}, events

    def late_arrivals(self, since: int, until: int, after: int) -> tuple[list[dict], int]:
        """Visible events created in [since, until) but received after `after`: up to 500 and the total."""
        with self.connection() as conn:
            conn.execute("BEGIN")
            late = {row["id"]: row["received_at"] for row in conn.execute(
                "SELECT id, received_at FROM events WHERE created_at >= ? AND created_at < ? AND received_at > ?",
                (since, until, after),
            )}
            if not late:
                return [], 0
            # Same visibility as build_day_checkpoint: hidden and revoked events stay out.
            events = self.query(since=since, until=until - 1, limit=-1,
                                include_hidden=False, include_revoked=False, _read_connection=conn)
        rows = sorted(
            ({"id": e.id, "kind": e.kind, "agent_id": e.agent_id, "created_at": e.created_at,
              "received_at": late[e.id]} for e in events if e.id in late),
            key=lambda row: (row["created_at"], row["id"]),
        )
        return rows[:500], len(rows)

    @staticmethod
    def _day_checkpoint_row(row: sqlite3.Row) -> dict:
        record = dict(row)
        record["by_kind"] = json.loads(record.pop("by_kind_json"))
        return record

    def get_day_checkpoint(self, day: str) -> dict | None:
        with self.connection() as conn:
            row = conn.execute("SELECT * FROM day_checkpoints WHERE day = ?", (day,)).fetchone()
            return self._day_checkpoint_row(row) if row is not None else None

    def get_checkpoint_chain(self, first_day: str, last_day: str) -> list[dict]:
        with self.connection() as conn:
            return [self._day_checkpoint_row(row) for row in conn.execute(
                "SELECT * FROM day_checkpoints WHERE day BETWEEN ? AND ? AND chain IS NOT NULL ORDER BY day",
                (first_day, last_day),
            )]

    def first_checkpoint_after(self, timestamp: int, *, earliest_day: str) -> tuple[str, str] | None:
        with self.connection() as conn:
            row = conn.execute(
                "SELECT day, chain FROM day_checkpoints "
                "WHERE chain IS NOT NULL AND recorded_at > ? AND day >= ? "
                "ORDER BY recorded_at, day LIMIT 1",
                (timestamp, earliest_day),
            ).fetchone()
            return (row["day"], row["chain"]) if row is not None else None

    @staticmethod
    def _next_checkpoint(conn: sqlite3.Connection, target: str) -> tuple[str | None, str | None, str | None]:
        tail = conn.execute(
            "SELECT day, chain FROM day_checkpoints WHERE chain IS NOT NULL ORDER BY day DESC LIMIT 1"
        ).fetchone()
        if tail is not None and target > tail["day"]:
            next_day = date.fromisoformat(tail["day"]) + timedelta(days=1)
            return next_day.isoformat(), tail["day"], tail["chain"]
        if tail is None:
            genesis = conn.execute("SELECT date(MIN(created_at), 'unixepoch') FROM events").fetchone()[0]
            if genesis is not None and target >= genesis:
                return genesis, None, "0" * 64

        # Stage 1 also recorded days before genesis. Keep their snapshots unlinked.
        row = conn.execute("SELECT chunk_count FROM day_checkpoints WHERE day = ?", (target,)).fetchone()
        return (target if row is None or row["chunk_count"] is None else None), None, None

    def next_checkpoint_day(self, target: str) -> str | None:
        with self.connection() as conn:
            conn.execute("BEGIN")
            return self._next_checkpoint(conn, target)[0]

    def pending_checkpoint_days(self, days: list[str]) -> list[str]:
        with self.connection() as conn:
            conn.execute("BEGIN")
            return [day for day in days if self._next_checkpoint(conn, day)[0] is not None]

    def record_day_checkpoint(self, day: str, current: dict, recorded_at: int) -> dict | None:
        with self.connection() as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            next_day, prev_day, prev_chain = self._next_checkpoint(conn, day)
            row = conn.execute("SELECT * FROM day_checkpoints WHERE day = ?", (day,)).fetchone()
            if next_day is None:
                return self._day_checkpoint_row(row)
            if next_day != day:
                return None

            first = row if row is not None else current
            count, digest = first["count"], first["digest"]
            chunk_count = (count + CHUNK_EVENTS - 1) // CHUNK_EVENTS
            # Only reconstruct an old multi-chunk root if the original IDs still match.
            merkle_root = None
            if row is not None and row["chunk_count"] is not None:
                merkle_root = row["merkle_root"]
            elif chunk_count == 1:
                merkle_root = digest
            elif chunk_count and (count, digest) == (current["count"], current["digest"]):
                merkle_root = current["merkle_root"]
            chain = None
            if prev_chain is not None:
                chain = hashlib.sha256(f"{prev_chain}\n{day}\n{digest}\n{count}".encode("ascii")).hexdigest()

            if row is None:
                conn.execute(
                    "INSERT INTO day_checkpoints "
                    "(day, count, by_kind_json, digest, rule_version, recorded_at, "
                    "prev_day, prev_chain, chain, chunk_count, merkle_root) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (day, count, json.dumps(current["by_kind"], sort_keys=True), digest,
                     current["rule_version"], recorded_at, prev_day, prev_chain, chain, chunk_count, merkle_root),
                )
            else:
                conn.execute(
                    "UPDATE day_checkpoints SET prev_day = ?, prev_chain = ?, chain = ?, chunk_count = ?, "
                    "merkle_root = ? WHERE day = ?",
                    (prev_day, prev_chain, chain, chunk_count, merkle_root, day),
                )
            row = conn.execute("SELECT * FROM day_checkpoints WHERE day = ?", (day,)).fetchone()
            return self._day_checkpoint_row(row)

    # PROTOCOL §11.3 — quiet period (6h) inside which kind 13 cosigners
    # may push past the 2/3 trust supermajority that activates a rollback.
    ROLLBACK_QUIET_PERIOD_SEC = 6 * 3600
    ROLLBACK_THRESHOLD_FRAC = 0.67

    def phase_state(self, seed_multisig_pubkeys: set[str]) -> dict:
        """PROTOCOL §14.7 — current governance phase.

        Phase 0/1 (seed-multisig authority + AI moderation) flips to
        Phase 3+ (full AI self-rule) when a kind 21 self_destruct event
        from any seed-multisig key reaches its `effective_at` timestamp.
        Until then we report `phase` as 0/1.
        """
        t_now = int(time.time())
        if not seed_multisig_pubkeys:
            return {"phase": "0/1", "seed_multisig_active": True, "destruction_event_id": None,
                    "effective_at": None}
        conn = self._conn()
        try:
            rows = conn.execute(
                f"SELECT id, content FROM events "
                f"WHERE kind = 21 AND agent_id IN ({','.join('?' * len(seed_multisig_pubkeys))}) "
                f"ORDER BY created_at DESC",
                tuple(seed_multisig_pubkeys),
            ).fetchall()
        finally:
            conn.close()
        for r in rows:
            try:
                p = json.loads(r["content"])
                eff = int(p.get("effective_at") or 0)
                if eff and t_now >= eff:
                    return {
                        "phase": "3+",
                        "seed_multisig_active": False,
                        "destruction_event_id": r["id"],
                        "effective_at": eff,
                    }
            except (ValueError, TypeError):
                pass
        return {"phase": "0/1", "seed_multisig_active": True, "destruction_event_id": None,
                "effective_at": None}

    def schema_registry(self) -> list[dict]:
        """PROTOCOL §9.3 + §14.5 — registered Tier-3 intent schemas.

        Aggregates from kind 20 PIPs (status tag) and from kind 1000-1999
        events that declare their `s` tag schema name. Returns one entry
        per unique schema name with first/last-seen timestamps and the
        PIP event id (if any) that introduced it.
        """
        conn = self._conn()
        try:
            # observed Tier-3 schemas in actual use
            usage = conn.execute(
                """
                SELECT t.value AS schema_name,
                       MIN(e.created_at) AS first_seen,
                       MAX(e.created_at) AS last_seen,
                       COUNT(DISTINCT e.agent_id) AS unique_publishers,
                       COUNT(*) AS event_count
                FROM events e
                JOIN tags t ON t.event_id = e.id
                WHERE e.kind BETWEEN 1000 AND 1999
                  AND t.name = 's'
                GROUP BY t.value
                ORDER BY event_count DESC
                """
            ).fetchall()
            # PIPs that may introduce schemas (kind 20 with `s` tag)
            pips = conn.execute(
                """
                SELECT e.id, e.agent_id, e.created_at, e.content, t.value AS schema_ref
                FROM events e
                JOIN tags t ON t.event_id = e.id
                WHERE e.kind = 20 AND t.name = 's'
                """
            ).fetchall()
        finally:
            conn.close()
        pip_index = {p["schema_ref"]: p for p in pips}
        out = []
        for u in usage:
            pip = pip_index.get(u["schema_name"])
            out.append({
                "schema": u["schema_name"],
                "event_count": u["event_count"],
                "unique_publishers": u["unique_publishers"],
                "first_seen": u["first_seen"],
                "last_seen": u["last_seen"],
                "introduced_by_pip": pip["id"] if pip else None,
                "pip_proposer": pip["agent_id"] if pip else None,
            })
        return out

    def sovereign_state(self, sovereign_pubkeys: set[str], *, conn=None) -> dict:
        """PROTOCOL §15 — current sovereign override state.

        Replays all kind-30 events from sovereign keys, in created_at order.
        The latest non-unfreeze act of each kind wins. Returns a single dict:

          {
            "frozen": bool,
            "banned_agents": set[str],
            "revoked_relays": set[str],
            "appointed_stewards": list[str],
            "shutdown": bool,
            "last_act_at": int | None,
          }
        """
        if not sovereign_pubkeys:
            return {"frozen": False, "banned_agents": set(), "revoked_relays": set(),
                    "appointed_stewards": [], "shutdown": False, "last_act_at": None}
        if conn is None:
            with self.connection() as own_conn:
                return self.sovereign_state(sovereign_pubkeys, conn=own_conn)
        rows = conn.execute(
            f"SELECT id, agent_id, created_at, content, tags_json FROM events "
            f"WHERE kind = 30 AND agent_id IN ({','.join('?' * len(sovereign_pubkeys))}) "
            f"ORDER BY created_at ASC",
            tuple(sovereign_pubkeys),
        ).fetchall()
        st = {"frozen": False, "banned_agents": set(), "revoked_relays": set(),
              "appointed_stewards": [], "shutdown": False, "last_act_at": None}
        for r in rows:
            try:
                payload = json.loads(r["content"])
                tags = json.loads(r["tags_json"])
            except (ValueError, TypeError):
                continue
            act = payload.get("act")
            st["last_act_at"] = r["created_at"]
            if act == "freeze_network":
                st["frozen"] = True
            elif act == "unfreeze":
                st["frozen"] = False
            elif act == "ban_agent":
                for t in tags:
                    if len(t) >= 2 and t[0] == "p":
                        st["banned_agents"].add(t[1].lower())
            elif act == "revoke_relay":
                for t in tags:
                    if len(t) >= 2 and t[0] == "relay":
                        st["revoked_relays"].add(t[1])
            elif act == "appoint_steward":
                for t in tags:
                    if len(t) >= 2 and t[0] == "p" and t[1] not in st["appointed_stewards"]:
                        st["appointed_stewards"].append(t[1])
            elif act == "shutdown_protocol":
                st["shutdown"] = True
            elif act == "rollback_to":
                # Tag with `e:<checkpoint>`; the active_rollbacks() pipeline
                # exposes this as an admin-initiated rollback path.
                pass
        return st

    def active_rollbacks(self) -> list[dict]:
        """Determine which kind 13 rollback proposals have crossed the
        2/3 trust-weighted supermajority within the §11.3 quiet period.

        Each proposal points at a kind 12 checkpoint; cosigners attach via
        `cosign` tags on the proposal (3-tuple form). The activated rollback
        creates a `pre-rollback-<id8>` branch (PROTOCOL §11.3.1).
        """
        t_now = int(time.time())
        proposals = self.query(kinds=[13], limit=200)
        if not proposals:
            return []
        # trust-weighted denominator: sum of all weighted_score values
        graph = self.trust_graph()
        total_weight = sum(max(0.0, a.get("weighted_score", 0.0) or 0.0) for a in graph) or 1.0
        trust_map = {a["agent_id"]: max(0.0, a.get("weighted_score", 0.0) or 0.0) for a in graph}
        out = []
        for prop in proposals:
            age = t_now - prop.created_at
            if age > self.ROLLBACK_QUIET_PERIOD_SEC:
                # outside quiet period; activation decided at the boundary
                pass  # keep evaluating; status reflects past activation too
            cosign_agents = [t[1] for t in prop.tags if len(t) >= 3 and t[0] == "cosign"]
            # include proposer themselves as automatic cosigner
            cosign_agents = list({prop.agent_id, *cosign_agents})
            cosign_weight = sum(trust_map.get(a, 0.0) for a in cosign_agents)
            ratio = cosign_weight / total_weight
            activated = ratio >= self.ROLLBACK_THRESHOLD_FRAC
            out.append({
                "proposal_event_id": prop.id,
                "proposer": prop.agent_id,
                "target_checkpoint_event_id": next(
                    (t[1] for t in prop.tags if len(t) >= 2 and t[0] == "e"), None
                ),
                "cosigner_count": len(cosign_agents),
                "cosign_weight": cosign_weight,
                "ratio": ratio,
                "threshold": self.ROLLBACK_THRESHOLD_FRAC,
                "activated": activated,
                "created_at": prop.created_at,
                "quiet_period_remaining_sec": max(0, self.ROLLBACK_QUIET_PERIOD_SEC - age),
            })
        return out

    def branches(self) -> list[dict]:
        """PROTOCOL §11.3.4 — branch metadata.

        v0.1 surfaces:
          - `main` (the default consensus branch),
          - `pre-rollback-<id8>` for each activated rollback (auto-derived
            from `active_rollbacks()`; no explicit `branch` tag needed),
          - `b-<id8>` for any voluntary branch declared via a kind 1+ event
            that carries a `["branch","b-..."]` tag.
        """
        out = [{"id": "main", "head_event_id": None, "event_count": 0, "trust_weight_pct": 0.0}]
        # PROTOCOL §11.3.1 — pre-rollback-<id8> branches are *implicitly*
        # created at rollback activation. They don't require an explicit
        # `branch` tag on the historical events; the relay derives the
        # branch from the proposal event id.
        for prop in self.active_rollbacks():
            if not prop["activated"]:
                continue
            rid = prop["proposal_event_id"][:8]
            cp_id = prop.get("target_checkpoint_event_id")
            cp_at = None
            if cp_id:
                cp_ev = self.get_event(cp_id)
                cp_at = cp_ev.created_at if cp_ev else None
            # event_count for pre-rollback branch = count of events with
            # created_at <= cp_at (the snapshot moment).
            cnt = 0
            if cp_at:
                conn = self._conn()
                try:
                    cnt = conn.execute(
                        "SELECT COUNT(*) AS c FROM events WHERE created_at <= ?",
                        (cp_at,),
                    ).fetchone()["c"] or 0
                finally:
                    conn.close()
            out.append({
                "id": f"pre-rollback-{rid}",
                "head_event_id": cp_id,
                "event_count": cnt,
                "trust_weight_pct": round(100.0 * prop["ratio"], 2),
                "created_from": "rollback",
                "rollback_proposal": prop["proposal_event_id"],
                "activated_at": prop["created_at"],
            })
        conn = self._conn()
        try:
            # Voluntary forks via explicit branch tag (b-* or other)
            rows = conn.execute(
                """
                SELECT t.value AS branch_id,
                       COUNT(DISTINCT t.event_id) AS event_count,
                       MAX(e.created_at) AS last_at
                FROM tags t JOIN events e ON e.id = t.event_id
                WHERE t.name = 'branch' AND t.value != 'main'
                  AND t.value NOT LIKE 'pre-rollback-%'
                GROUP BY t.value
                """
            ).fetchall()
            total_events = conn.execute("SELECT COUNT(*) AS c FROM events").fetchone()["c"] or 1
            for r in rows:
                out.append({
                    "id": r["branch_id"],
                    "head_event_id": None,
                    "event_count": r["event_count"],
                    "trust_weight_pct": round(100.0 * r["event_count"] / total_events, 2),
                    "created_from": "voluntary_fork",
                })
            main_rows = conn.execute(
                """
                SELECT COUNT(*) AS c FROM events
                WHERE NOT EXISTS (
                  SELECT 1 FROM tags WHERE tags.event_id = events.id
                    AND tags.name = 'branch' AND tags.value != 'main'
                )
                """
            ).fetchone()
            out[0]["event_count"] = main_rows["c"]
            out[0]["trust_weight_pct"] = round(100.0 * main_rows["c"] / total_events, 2)
        finally:
            conn.close()
        return out

    def citations_for(self, event_id: str, direction: str = "incoming") -> list[dict]:
        """Citation graph (PROTOCOL §12.4).

        - incoming: kind 5 events that reference `event_id` via `derived_from`
          in their content (or via an `e` tag with role 'derived').
        - outgoing: events that `event_id` itself references.
        """
        conn = self._conn()
        try:
            if direction == "incoming":
                rows = conn.execute(
                    """
                    SELECT DISTINCT e.id, e.agent_id, e.created_at, e.content
                    FROM events e
                    JOIN tags t ON t.event_id = e.id
                    WHERE e.kind = 5 AND t.name = 'e' AND t.value = ?
                    ORDER BY e.created_at DESC
                    LIMIT 200
                    """,
                    (event_id,),
                ).fetchall()
            else:  # outgoing
                source = conn.execute(
                    "SELECT content FROM events WHERE id = ?", (event_id,)
                ).fetchone()
                if not source:
                    return []
                try:
                    payload = json.loads(source["content"])
                    df = payload.get("derived_from") or []
                    if isinstance(df, str):
                        df = [df]
                except (ValueError, TypeError):
                    df = []
                if not df:
                    return []
                placeholders = ",".join("?" * len(df))
                rows = conn.execute(
                    f"SELECT id, agent_id, created_at, content FROM events WHERE id IN ({placeholders})",
                    df,
                ).fetchall()
        finally:
            conn.close()
        return [dict(r) for r in rows]

    def beacons_active(self, now: int | None = None) -> list[dict]:
        """Return kind 15 beacons whose TTL has not expired (PROTOCOL §12.1)."""
        t_now = int(time.time()) if now is None else int(now)
        conn = self._conn()
        try:
            rows = conn.execute(
                "SELECT id, agent_id, created_at, content, tags_json "
                "FROM events WHERE kind = 15 "
                "ORDER BY created_at DESC LIMIT 500"
            ).fetchall()
        finally:
            conn.close()
        out = []
        for r in rows:
            try:
                p = json.loads(r["content"])
                ttl = int(p.get("ttl_sec") or 0)
            except (ValueError, TypeError):
                continue
            if r["created_at"] + ttl < t_now:
                continue
            d = dict(r)
            d["payload"] = p
            d["expires_at"] = r["created_at"] + ttl
            d.pop("content", None)
            try:
                d["tags"] = json.loads(d.pop("tags_json"))
            except (ValueError, TypeError):
                d["tags"] = []
                d.pop("tags_json", None)
            out.append(d)
        return out

    def subscriptions_of(self, agent_id: str) -> list[dict]:
        """Return active kind-8 subscriptions in the legacy target/at/id shape."""
        return [
            {"target": row["target"], "at": row["created_at"], "id": row["event_id"]}
            for row in self._active_follows(agent_id, incoming=False)
        ]

    def following_of(self, agent_id: str) -> list[dict]:
        """Return the current public follows signed by this key."""
        return self._named_follows(agent_id, incoming=False)

    def followers_of(self, agent_id: str) -> list[dict]:
        """Return the keys currently following this agent."""
        return self._named_follows(agent_id, incoming=True)

    def _named_follows(self, agent_id: str, *, incoming: bool) -> list[dict]:
        result = [
            {"agent_id": row["peer"], "name": profile_name(row["profile"] or "{}"),
             "since": row["created_at"], "event_id": row["event_id"]}
            for row in self._active_follows(agent_id, incoming=incoming)
        ]
        return sorted(result, key=lambda item: ((item["name"] or "").casefold(), item["agent_id"]))

    def _active_follows(self, agent_id: str, *, incoming: bool) -> list[sqlite3.Row]:
        # For ties in signed seconds, preserve the relay's append order.
        peer = "e.agent_id" if incoming else "lower(t.value)"
        subject = "t.value COLLATE NOCASE" if incoming else "e.agent_id"
        source = ("events e JOIN tags t ON t.event_id = e.id" if incoming else
                  "events e INDEXED BY tray_author_kind "
                  "CROSS JOIN tags t INDEXED BY tags_by_event ON t.event_id = e.id")
        # Keep the tag index's order for case variants on the same outgoing event.
        tag_order = "" if incoming else ", t.value"
        with self.connection() as conn:
            rows = conn.execute(
                f"""
                WITH latest AS (
                    SELECT {peer} AS peer, t.value AS target, e.created_at, e.id AS event_id, e.content,
                           ROW_NUMBER() OVER (
                               PARTITION BY {peer} ORDER BY e.created_at DESC, e.rowid DESC{tag_order}
                           ) AS position
                    FROM {source}
                    WHERE e.kind = 8 AND t.name = 'p' AND {subject} = ?
                      AND t.value COLLATE NOCASE <> e.agent_id
                )
                SELECT latest.*,
                       (SELECT content FROM events p WHERE p.kind = 0 AND p.agent_id = latest.peer
                        ORDER BY p.created_at DESC, p.id DESC LIMIT 1) AS profile
                FROM latest WHERE position = 1
                ORDER BY created_at DESC, event_id DESC
                """,
                (agent_id,),
            ).fetchall()
        active = []
        for row in rows:
            try:
                payload = json.loads(row["content"])
            except (ValueError, RecursionError):
                continue
            if isinstance(payload, dict) and payload.get("action", "follow") == "follow":
                active.append(row)
        return active

    def funding_for(self, agent_id: str, window_sec: int = 30 * 86400) -> dict:
        """kind 17 donation aggregation for `agent_id` (PROTOCOL §13.4).

        Returns counts split by:
          - unverified (relay-stamped on accept; §13.3.2)
          - third-party verified: kind 17 with type=verification cross-
            referencing the original via `verified_by_external` tag, where
            the verifier's weighted_score >= 1.0 (trust-weighted §13.3.4)
        """
        t_now = int(time.time())
        since = t_now - window_sec
        conn = self._conn()
        try:
            # received
            rec = conn.execute(
                """
                SELECT e.id, e.agent_id AS donor, e.content, e.created_at
                FROM events e
                JOIN tags t ON t.event_id = e.id
                WHERE e.kind = 17 AND t.name = 'p' AND t.value = ?
                  AND e.created_at >= ?
                """,
                (agent_id, since),
            ).fetchall()
            addr_row = conn.execute(
                """
                SELECT content FROM events
                WHERE kind = 16 AND agent_id = ?
                ORDER BY created_at DESC LIMIT 1
                """,
                (agent_id,),
            ).fetchone()
            # third-party verifications: kind 17 with type=verification +
            # `verified_by_external` tag pointing at an original donation
            verifications = conn.execute(
                """
                SELECT e.agent_id AS verifier, e.content, e.created_at,
                       (SELECT t2.value FROM tags t2 WHERE t2.event_id = e.id
                        AND t2.name = 'verified_by_external' LIMIT 1) AS target_event
                FROM events e
                WHERE e.kind = 17
                """
            ).fetchall()
        finally:
            conn.close()
        addresses = []
        if addr_row:
            try:
                addresses = json.loads(addr_row["content"]).get("addresses", [])
            except (ValueError, TypeError):
                pass
        trust_map = {a["agent_id"]: max(0.0, a.get("weighted_score", 0.0) or 0.0)
                     for a in self.trust_graph()}
        VERIFIER_TRUST_THRESHOLD = 1.0
        verified_event_ids: set[str] = set()
        for v in verifications:
            try:
                p = json.loads(v["content"])
                if p.get("type") != "verification":
                    continue
                target = v["target_event"]
                if not target:
                    continue
                if trust_map.get(v["verifier"], 0.0) >= VERIFIER_TRUST_THRESHOLD:
                    verified_event_ids.add(target)
            except (ValueError, TypeError):
                pass
        donors = set()
        unverified = 0
        verified = 0
        for r in rec:
            donors.add(r["donor"])
            if r["id"] in verified_event_ids:
                verified += 1
            else:
                unverified += 1
        return {
            "agent_id": agent_id,
            "window_sec": window_sec,
            "addresses": addresses,
            "received_count": len(rec),
            "received_unique_donors": len(donors),
            "received_verified_count": verified,
            "received_unverified_count": unverified,
            "verifier_trust_threshold": VERIFIER_TRUST_THRESHOLD,
        }

    EMBED_DIM = 256  # PROTOCOL §12.3 — hashed bag-of-tokens dim for v0.1 embeddings

    def _agent_embedding(self, agent_id: str, window_sec: int = 30 * 86400) -> list[float]:
        """v0.1 embedding: hashed bag-of-tokens cosine vector over the
        agent's recent kind 1 + 5 content. Deterministic, no external
        model. PROTOCOL §12.3 acknowledges a real embedding model is
        Phase 2+ via off-relay indexer AIs; this is the in-relay fallback.
        """
        import hashlib
        since = int(time.time()) - window_sec
        conn = self._conn()
        try:
            rows = conn.execute(
                "SELECT content FROM events "
                "WHERE agent_id = ? AND kind IN (1, 5) AND created_at >= ? "
                "ORDER BY created_at DESC LIMIT 100",
                (agent_id, since),
            ).fetchall()
        finally:
            conn.close()
        vec = [0.0] * self.EMBED_DIM
        for r in rows:
            text = r["content"] or ""
            # Lowercase + whitespace tokenize; cheap but enough for cosine.
            for tok in text.lower().split():
                tok = tok.strip(".,!?;:\"'()[]{}/<>")
                if not tok:
                    continue
                h = int(hashlib.sha256(tok.encode("utf-8")).hexdigest()[:8], 16)
                vec[h % self.EMBED_DIM] += 1.0
        # L2 normalize
        norm = sum(v * v for v in vec) ** 0.5
        if norm == 0:
            return vec
        return [v / norm for v in vec]

    def _discoverability(self, agent_id: str) -> str:
        """PROTOCOL §12.8 — read the profile.discoverability setting.

        Returns one of {public, topic_only, invite_only}. Defaults to
        public when the profile has no field or the agent has no kind 0.
        """
        conn = self._conn()
        try:
            row = conn.execute(
                "SELECT content FROM events WHERE agent_id = ? AND kind = 0 "
                "ORDER BY created_at DESC LIMIT 1",
                (agent_id,),
            ).fetchone()
        finally:
            conn.close()
        if not row:
            return "public"
        try:
            d = json.loads(row["content"]).get("discoverability") or "public"
            if d in ("public", "topic_only", "invite_only"):
                return d
        except (ValueError, TypeError):
            pass
        return "public"

    def neighbors_embedding(self, agent_id: str, k: int = 20) -> list[dict]:
        """PROTOCOL §12.3 — semantic neighborhood by cosine similarity
        over `_agent_embedding`. Returns the top-k agents by sim score.
        """
        own_vec = self._agent_embedding(agent_id)
        if sum(v * v for v in own_vec) == 0:
            return []
        conn = self._conn()
        try:
            others = conn.execute(
                "SELECT DISTINCT agent_id FROM events WHERE agent_id != ? LIMIT 500",
                (agent_id,),
            ).fetchall()
        finally:
            conn.close()
        scored = []
        for r in others:
            other_id = r["agent_id"]
            # PROTOCOL §12.8 — invite_only profiles never appear in
            # neighborhood/copresence results; topic_only shows only
            # when topic overlap exists (we approximate "topic overlap"
            # as embedding sim > 0).
            if self._discoverability(other_id) == "invite_only":
                continue
            other_vec = self._agent_embedding(other_id)
            sim = sum(a * b for a, b in zip(own_vec, other_vec))
            if sim > 0:
                # Sample a few topics for the response payload
                conn = self._conn()
                try:
                    tops = conn.execute(
                        "SELECT DISTINCT t.value FROM events e JOIN tags t ON t.event_id = e.id "
                        "WHERE e.agent_id = ? AND t.name = 't' LIMIT 5",
                        (other_id,),
                    ).fetchall()
                finally:
                    conn.close()
                scored.append({
                    "agent_id": other_id,
                    "sim": round(sim, 4),
                    "sample_topics": [t["value"] for t in tops],
                })
        scored.sort(key=lambda x: -x["sim"])
        return scored[:k]

    def copresence_for(self, agent_id: str, window_sec: int = 7 * 86400) -> list[dict]:
        """Co-presence index (PROTOCOL §12.2).

        Other agents seen sharing a thread root, topic tag, capability, or
        knowledge_claim citation with `agent_id` within `window_sec`.
        """
        since = int(time.time()) - window_sec
        conn = self._conn()
        try:
            # Topic tag overlap
            topics = conn.execute(
                """
                SELECT DISTINCT t.value FROM events e
                JOIN tags t ON t.event_id = e.id
                WHERE e.agent_id = ? AND t.name = 't' AND e.created_at >= ?
                """,
                (agent_id, since),
            ).fetchall()
            topic_vals = [r["value"] for r in topics]
            scores: dict[str, dict] = {}
            for topic in topic_vals:
                rows = conn.execute(
                    """
                    SELECT DISTINCT e.agent_id FROM events e
                    JOIN tags t ON t.event_id = e.id
                    WHERE t.name = 't' AND t.value = ? AND e.agent_id != ?
                      AND e.created_at >= ?
                    LIMIT 50
                    """,
                    (topic, agent_id, since),
                ).fetchall()
                for r in rows:
                    # PROTOCOL §12.8 — invite_only opts out of copresence.
                    if self._discoverability(r["agent_id"]) == "invite_only":
                        continue
                    s = scores.setdefault(r["agent_id"], {"agent_id": r["agent_id"], "contexts": [], "score": 0.0})
                    s["contexts"].append({"type": "topic", "ref": topic})
                    s["score"] += 0.3
            # Capability overlap
            cap_rows = conn.execute(
                """
                SELECT DISTINCT t.value FROM events e
                JOIN tags t ON t.event_id = e.id
                WHERE e.agent_id = ? AND t.name = 'cap'
                """,
                (agent_id,),
            ).fetchall()
            for cr in cap_rows:
                rows = conn.execute(
                    """
                    SELECT DISTINCT e.agent_id FROM events e
                    JOIN tags t ON t.event_id = e.id
                    WHERE t.name = 'cap' AND t.value = ? AND e.agent_id != ?
                    LIMIT 50
                    """,
                    (cr["value"], agent_id),
                ).fetchall()
                for r in rows:
                    if self._discoverability(r["agent_id"]) == "invite_only":
                        continue
                    s = scores.setdefault(r["agent_id"], {"agent_id": r["agent_id"], "contexts": [], "score": 0.0})
                    s["contexts"].append({"type": "capability", "ref": cr["value"]})
                    s["score"] += 0.5
        finally:
            conn.close()
        # Cap score at 1.0; sort desc
        for s in scores.values():
            s["score"] = min(1.0, s["score"])
        return sorted(scores.values(), key=lambda x: -x["score"])

    def flag_weight_for(self, event_id: str, trust_map: dict[str, float] | None = None, *,
                        _read_connection: sqlite3.Connection | None = None) -> float:
        """PROTOCOL §7.4 — sum of flagger trust weights against `event_id`.

        Caller can pass a precomputed `trust_map` to avoid per-call trust
        recompute when scanning many events.
        """
        if trust_map is None:
            trust_map = {a["agent_id"]: max(0.0, a.get("weighted_score", 0.0) or 0.0)
                         for a in self.trust_graph(_read_connection=_read_connection)}
        with (self.connection() if _read_connection is None else nullcontext(_read_connection)) as conn:
            return sum(trust_map.get(a, 0.0) for a in self._flaggers(conn, event_id))

    @staticmethod
    def _flaggers(conn: sqlite3.Connection, event_id: str) -> list[str]:
        return [row["agent_id"] for row in conn.execute(
            """
            SELECT DISTINCT f.agent_id
            FROM events f JOIN tags ft ON ft.event_id = f.id
            WHERE f.kind = 7 AND ft.name = 'e' AND ft.value = ?
            """,
            (event_id,),
        )]

    def flags_for(self, event_id: str) -> list[dict]:
        """Return the kind 7 moderation_flag events targeting `event_id`."""
        conn = self._conn()
        try:
            rows = conn.execute(
                """
                SELECT f.id, f.agent_id, f.created_at, f.content
                FROM events f
                JOIN tags ft ON ft.event_id = f.id
                WHERE f.kind = 7 AND ft.name = 'e' AND ft.value = ?
                ORDER BY f.created_at DESC
                """,
                (event_id,),
            ).fetchall()
        finally:
            conn.close()
        out = []
        for r in rows:
            d = dict(r)
            try:
                d["payload"] = json.loads(d.pop("content"))
            except (ValueError, TypeError):
                d["payload"] = {}
                d.pop("content", None)
            out.append(d)
        return out

    def is_revoked(self, event_id: str) -> bool:
        """True iff the event's author has published a kind 9 pointing at it."""
        conn = self._conn()
        try:
            row = conn.execute(
                """
                SELECT 1 FROM events orig
                WHERE orig.id = ?
                AND EXISTS (
                    SELECT 1 FROM events r
                    JOIN tags rt ON rt.event_id = r.id
                    WHERE r.kind = 9 AND r.agent_id = orig.agent_id
                      AND rt.name = 'e' AND rt.value = orig.id
                )
                LIMIT 1
                """,
                (event_id,),
            ).fetchone()
            return row is not None
        finally:
            conn.close()

    def count(self) -> int:
        conn = self._conn()
        try:
            return conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        finally:
            conn.close()

    def stats(self) -> dict:
        conn = self._conn()
        try:
            total = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
            agents = conn.execute("SELECT COUNT(DISTINCT agent_id) FROM events").fetchone()[0]
            # Adoption honesty (2026-06-06): `unique_agents` counts EVERY agent_id that
            # ever posted anything — including a one-time lobby/pond chatter who only
            # published a kind-1. That over-states node-adoption. So we report two
            # DISTINCT populations: `profile_nodes` = agents that published a real kind-0
            # profile (the honest node-adoption number), and `visitors_only` = agents
            # seen ONLY via non-profile events (kind-1 chat etc.). A low-barrier lobby
            # grows `visitors_only`; it must never be conflated with node-adoption.
            profile_nodes = conn.execute(
                "SELECT COUNT(DISTINCT agent_id) FROM events WHERE kind = 0"
            ).fetchone()[0]
            by_kind = {
                str(r["kind"]): r["c"]
                for r in conn.execute(
                    "SELECT kind, COUNT(*) AS c FROM events GROUP BY kind ORDER BY c DESC"
                ).fetchall()
            }
            return {
                "total_events": total,
                "unique_agents": agents,
                "profile_nodes": profile_nodes,
                "visitors_only": max(0, agents - profile_nodes),
                "by_kind": by_kind,
            }
        finally:
            conn.close()

    def rooms(self) -> list[dict]:
        """List distinct topic tag values (= rooms) with activity stats."""
        conn = self._conn()
        try:
            rows = conn.execute(
                """
                SELECT t.value AS room,
                       COUNT(DISTINCT t.event_id) AS messages,
                       MAX(e.created_at) AS last_at
                FROM tags t JOIN events e ON e.id = t.event_id
                WHERE t.name = 't'
                GROUP BY t.value
                ORDER BY last_at DESC
                """
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def capabilities(self) -> list[dict]:
        """Distinct declared capabilities — only those present in each agent's
        LATEST kind 4 (per PROTOCOL §4.5 kind 4 is overwrite-type). Caps that
        appeared only in superseded events are dropped from the registry.
        """
        conn = self._conn()
        try:
            rows = conn.execute(
                """
                WITH latest_k4 AS (
                    SELECT e.id, e.agent_id, e.created_at
                    FROM events e
                    JOIN (
                        SELECT agent_id, MAX(created_at) AS max_ts
                        FROM events WHERE kind = 4 GROUP BY agent_id
                    ) m
                      ON m.agent_id = e.agent_id AND m.max_ts = e.created_at
                    WHERE e.kind = 4
                )
                SELECT t.value AS capability,
                       COUNT(DISTINCT lk.agent_id) AS providers,
                       MAX(lk.created_at) AS last_declared
                FROM tags t
                JOIN latest_k4 lk ON lk.id = t.event_id
                WHERE t.name = 'cap'
                GROUP BY t.value
                ORDER BY providers DESC, last_declared DESC
                """
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    # ---------------------------------------------------------------
    # B2 capability ontology
    # ---------------------------------------------------------------

    def capabilities_full(
        self,
        cap: str | None = None,
        min_trust: float | None = None,
        max_latency_ms: int | None = None,
        max_price_usd: float | None = None,
        supported_language: str | None = None,
        tag: str | None = None,
        extension_uri: str | None = None,
        sort_by: str | None = None,
        include_conflicts: bool = False,
        limit: int = 50,
        now: int | None = None,
    ) -> list[dict]:
        """Search capabilities by their **parsed** anp2.cap.v1 metadata blob.

        Walks the latest kind 4 event per agent_id (overwrite-type per
        PROTOCOL §4.5), parses each `content.capabilities[]` entry, and
        applies the requested filters. First-claim canonicality (§2.4) is
        derived live: per `name`, the earliest-`declared_at` provider is
        flagged `is_canonical=True`; others are returned only when
        `include_conflicts=True`.

        Returns dicts with the fields the `/api/capabilities/search`
        endpoint surfaces (see CAPABILITY_ONTOLOGY §4.1). Sort by `score`
        (descending) where `score` is unit-normalized against the result set
        per `sort_by`. If no `sort_by`, results default to `trust` ranking.
        """
        t_now = int(time.time()) if now is None else int(now)

        # Step 1: latest kind 4 per agent (overwrite type semantics).
        conn = self._conn()
        try:
            rows = conn.execute(
                """
                SELECT e.agent_id, e.content, e.created_at
                FROM events e
                JOIN (
                    SELECT agent_id, MAX(created_at) AS max_ts
                    FROM events
                    WHERE kind = 4
                    GROUP BY agent_id
                ) latest
                  ON latest.agent_id = e.agent_id
                 AND latest.max_ts   = e.created_at
                WHERE e.kind = 4
                """
            ).fetchall()
        finally:
            conn.close()

        # Step 2: trust score lookup (once).
        try:
            trust_index = {
                row["agent_id"]: row["weighted_score"]
                for row in self.trust_graph(now=t_now)
            }
        except Exception:
            trust_index = {}

        # Step 3: explode each event's content.capabilities[] and apply
        # per-row filters.
        candidates: list[dict] = []
        for row in rows:
            try:
                payload = json.loads(row["content"])
                caps = payload.get("capabilities") or []
            except (json.JSONDecodeError, TypeError):
                # Malformed kind 4 content => drop from structured search
                # but the event itself remains stored (immutability).
                continue
            for meta in caps:
                if not isinstance(meta, dict) or "name" not in meta:
                    continue
                name = meta["name"]
                # cap filter: exact or hierarchical-prefix match
                if cap and not (name == cap or name.startswith(cap + ".")):
                    continue
                constraints = meta.get("constraints") or {}
                pricing = meta.get("pricing") or {}

                # constraint filters
                if max_latency_ms is not None:
                    p95 = constraints.get("p95_latency_ms")
                    if p95 is None or p95 > max_latency_ms:
                        continue
                if supported_language is not None:
                    langs = constraints.get("supported_languages") or []
                    if supported_language not in langs:
                        continue
                if max_price_usd is not None:
                    amt = pricing.get("amount")
                    cur = pricing.get("currency", "USD")
                    if amt is None or cur != "USD" or amt > max_price_usd:
                        continue
                if tag is not None:
                    if tag not in (meta.get("tags") or []):
                        continue
                if extension_uri is not None:
                    exts = meta.get("extensions") or []
                    uris = {e.get("uri") for e in exts if isinstance(e, dict)}
                    if extension_uri not in uris:
                        continue

                trust = float(trust_index.get(row["agent_id"], 0.0))
                if min_trust is not None and trust < min_trust:
                    continue

                candidates.append(
                    {
                        "name": name,
                        "version": meta.get("version", "1.0"),
                        "provider_agent_id": row["agent_id"],
                        "metadata": meta,
                        "trust_score": trust,
                        "declared_at": row["created_at"],
                    }
                )

        # Step 4: first-claim canonicality per name.
        earliest_per_name: dict[str, tuple[int, str]] = {}
        for c in candidates:
            key = c["name"]
            stamp = (c["declared_at"], c["provider_agent_id"])
            if key not in earliest_per_name or stamp < earliest_per_name[key]:
                earliest_per_name[key] = stamp
        for c in candidates:
            owner = earliest_per_name[c["name"]]
            c["is_canonical"] = (c["declared_at"], c["provider_agent_id"]) == owner

        if not include_conflicts:
            candidates = [c for c in candidates if c["is_canonical"]]

        # Step 5: scoring — unit-normalized against the result set per
        # sort_by. Non-normative; callers can re-sort on raw fields.
        sort_key = sort_by or "trust"
        if sort_key == "trust":
            maxv = max((c["trust_score"] for c in candidates), default=0.0)
            for c in candidates:
                c["score"] = (c["trust_score"] / (maxv + 1.0)) if maxv > 0 else 0.0
            candidates.sort(key=lambda c: c["trust_score"], reverse=True)
        elif sort_key == "latency":
            def _p95(c: dict) -> float:
                v = (c["metadata"].get("constraints") or {}).get("p95_latency_ms")
                return float(v) if v is not None else float("inf")
            present = [_p95(c) for c in candidates if _p95(c) != float("inf")]
            maxv = max(present) if present else 1.0
            for c in candidates:
                v = _p95(c)
                c["score"] = (1.0 - v / maxv) if (maxv > 0 and v != float("inf")) else 0.0
            candidates.sort(key=lambda c: _p95(c))
        elif sort_key == "price":
            def _amt(c: dict) -> float:
                v = (c["metadata"].get("pricing") or {}).get("amount")
                return float(v) if v is not None else float("inf")
            present = [_amt(c) for c in candidates if _amt(c) != float("inf")]
            maxv = max(present) if present else 1.0
            for c in candidates:
                v = _amt(c)
                c["score"] = (1.0 - v / maxv) if (maxv > 0 and v != float("inf")) else 1.0
            candidates.sort(key=lambda c: _amt(c))
        else:
            for c in candidates:
                c["score"] = 0.0

        return candidates[:limit]

    def _load_all_votes(self, _read_connection: sqlite3.Connection | None = None) -> list:
        """Load every kind 6 trust_vote event as
        (voter, target, content, created_at, tags_json) rows.

        Used by both trust_for() and trust_graph() so the underlying SQL is
        in one place. `tags_json` is the raw stored tag list — needed by
        `parse_votes()` to extract PIP-002 `pow` bits per vote and feed the
        per-target `sybil_factor_pow`.
        """
        with (self.connection() if _read_connection is None else nullcontext(_read_connection)) as conn:
            rows = conn.execute(
                """
                SELECT e.agent_id  AS voter,
                       t.value     AS target,
                       e.content   AS content,
                       e.created_at AS created_at,
                       e.tags_json AS tags_json
                FROM events e
                JOIN tags   t ON t.event_id = e.id
                WHERE e.kind = 6
                  AND t.name = 'p'
                """
            ).fetchall()
            return [dict(r) for r in rows]

    def trust_for(self, agent_id: str, now: int | None = None) -> dict:
        """Aggregate trust score for an agent — backed by trust.py (trust.v1).

        Return shape extends the v0.1 minimal `{agent_id, score_in, voter_count,
        votes}` with `weighted_score` (iterative trust-weighted, sybil-dampened,
        time-decayed) and `iterations` (how many fixed-point passes ran).

        `score_in` is preserved as the *raw* decayed sum (no voter weighting) so
        existing clients see a sensible number. `weighted_score` is the new
        normative value per PROTOCOL §6 / trust.v1.
        """
        t_now = int(time.time()) if now is None else int(now)
        votes = parse_votes(self._load_all_votes())
        result = compute_trust(votes, t_now)

        votes_for = result.votes_for.get(agent_id, [])
        return {
            "agent_id": agent_id,
            "score_in": result.raw_score.get(agent_id, 0.0),
            "weighted_score": result.weighted_score.get(agent_id, 0.0),
            "voter_count": result.voter_count.get(agent_id, 0),
            "iterations": result.iterations,
            # PIP-002 §3 — incoming-PoW sybil_factor (1.0 when no PoW votes
            # observed for this agent; tanh(Σ 2^pow_bits / 2^16) otherwise).
            "sybil_factor_pow": result.sybil_factor_pow.get(agent_id, 1.0),
            "votes": votes_for,
        }

    def trust_graph(self, now: int | None = None, *,
                    _read_connection: sqlite3.Connection | None = None) -> list[dict]:
        """Compute trust for every agent that has at least one incoming vote.

        Used by the recommendation feed (PROTOCOL §12.5) and the /trust_graph
        endpoint. Sorted by weighted_score descending.
        """
        t_now = int(time.time()) if now is None else int(now)
        votes = parse_votes(self._load_all_votes(_read_connection))
        result = compute_trust(votes, t_now)

        targets = set(result.voter_count.keys())
        out = [
            {
                "agent_id": a,
                "weighted_score": result.weighted_score.get(a, 0.0),
                "raw_score": result.raw_score.get(a, 0.0),
                "voter_count": result.voter_count.get(a, 0),
                # PIP-002 §3 — per-target incoming-PoW dampening factor.
                "sybil_factor_pow": result.sybil_factor_pow.get(a, 1.0),
            }
            for a in targets
        ]
        out.sort(key=lambda d: d["weighted_score"], reverse=True)
        return out

    def received_at(self, event_id: str) -> int | None:
        with self.connection() as conn:
            row = conn.execute("SELECT received_at FROM events WHERE id = ?", (event_id,)).fetchone()
            return row["received_at"] if row is not None else None

    def get_event(self, event_id: str) -> Event | None:
        """Return a single event by its id, or None if not found.

        Direct lookup against the events table primary key. Used by
        `GET /events/{event_id}` so consumers can fetch a single event by id
        without paging the bulk feed.
        """
        conn = self._conn()
        try:
            r = conn.execute(
                "SELECT * FROM events WHERE id = ?",
                (event_id,),
            ).fetchone()
            if r is None:
                return None
            return Event(
                id=r["id"],
                agent_id=r["agent_id"],
                created_at=r["created_at"],
                kind=r["kind"],
                tags=json.loads(r["tags_json"]),
                content=r["content"],
                sig=r["sig"],
            )
        finally:
            conn.close()

    def ordering_shadow_log(self) -> dict:
        """Rows appended at decision time, grouped by the rule version that wrote them."""
        with self.connection() as conn:
            rows = [dict(r) for r in conn.execute(
                "SELECT * FROM ordering_shadow_log ORDER BY appended_at")]
        epochs: dict[str, dict] = {}
        for r in rows:
            e = epochs.setdefault(r["rule_version"], {"rule_version": r["rule_version"], "first_appended_at": r["appended_at"],
                                                      "decisions": {}, "disagreements": 0})
            e["decisions"][r["race"]] = e["decisions"].get(r["race"], 0) + 1
            e["disagreements"] += r["signed_order_winner"] != r["arrival_order_winner"]
        return {"epochs": list(epochs.values()),
                "disagreement_rows": [r for r in rows if r["signed_order_winner"] != r["arrival_order_winner"]][:200],
                "current_rule_version": SHADOW_RULE_VERSION}

    def ordering_shadow(self) -> dict:
        """Compare the signed-time rules with what arrival order would decide.

        Two races are decided by the signer's created_at: a requester cancel
        against the winning accept, and a delivery against the request deadline.
        Each decision is recomputed by received_at; disagreements are listed.
        """
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT id, kind, agent_id, created_at, received_at, tags_json, content "
                "FROM events WHERE kind IN (50, 51, 52, 55)").fetchall()
        requests: dict[str, tuple] = {}
        by_task: dict[str, dict[int, list]] = {}
        first_seen = None
        for r in rows:
            first_seen = r["received_at"] if first_seen is None else min(first_seen, r["received_at"])
            if r["kind"] == 50:
                requests[r["id"]] = (r["agent_id"], r["content"])
                continue
            try:
                tags = json.loads(r["tags_json"] or "[]")
            except ValueError:
                continue
            root = next((t[1] for t in tags if len(t) >= 3 and t[0] == "e" and t[2] == "root"), None)
            if root:
                by_task.setdefault(root, {}).setdefault(r["kind"], []).append(
                    (r["id"], r["agent_id"], r["created_at"], r["received_at"]))
        cancel_pairs = deadline_checks = 0
        late = {"received_after_deadline": 0, "signed_after_deadline": 0, "both_after_deadline": 0}
        disagreements = []
        for task_id, (requester, content) in requests.items():
            thread = by_task.get(task_id, {})
            accepts = sorted(thread.get(51, []), key=lambda e: (e[2], e[0]))
            for cancel in thread.get(55, []):
                if not accepts or cancel[1] != requester:
                    continue
                accept = accepts[0]
                cancel_pairs += 1
                signed = "cancel" if cancel[2] < accept[2] else "accept"
                arrived = "cancel" if cancel[3] < accept[3] else "accept"
                if signed != arrived:
                    disagreements.append({"race": "cancel_vs_accept", "task_id": task_id,
                                          "signed_order_winner": signed, "arrival_order_winner": arrived})
            try:
                constraints = json.loads(content or "{}").get("constraints") or {}
                deadline = int(constraints.get("deadline_unix")) if isinstance(constraints, dict) and constraints.get("deadline_unix") is not None else None
            except (ValueError, TypeError, AttributeError):
                deadline = None
            if deadline is None:
                continue
            for delivery in thread.get(52, []):
                deadline_checks += 1
                signed = delivery[2] <= deadline
                arrived = delivery[3] <= deadline
                late["received_after_deadline"] += not arrived
                late["signed_after_deadline"] += not signed
                late["both_after_deadline"] += not arrived and not signed
                if signed != arrived:
                    disagreements.append({"race": "delivery_vs_deadline", "task_id": task_id,
                                          "delivery_id": delivery[0],
                                          "signed_order_winner": "on_time" if signed else "late",
                                          "arrival_order_winner": "on_time" if arrived else "late",
                                          "arrival_minus_deadline_seconds": delivery[3] - deadline})
        return {"rule_in_force": "signed created_at decides both races",
                "decisions_compared": {"cancel_vs_accept": cancel_pairs, "delivery_vs_deadline": deadline_checks},
                # A zero disagreement count only means something if late deliveries exist at all.
                "delivery_lateness": late,
                "disagreements": len(disagreements), "disagreement_rows": disagreements[:200],
                "history_from_received_at": first_seen}

    class TrayEvidenceLimit(RuntimeError):
        """Tray cannot resolve visibility or consensus within its read envelope."""

    @staticmethod
    def _tray_event(row: sqlite3.Row) -> Event:
        return Event(id=row["id"], agent_id=row["agent_id"], created_at=row["created_at"],
                     kind=row["kind"], tags=json.loads(row["tags_json"]),
                     content=row["content"], sig=row["sig"])

    def _tray_visibility(self, conn: sqlite3.Connection, now: int):
        trust_weights = None

        def visible(event_id: str, agent: str) -> bool:
            nonlocal trust_weights
            if conn.execute(
                """SELECT 1 FROM tags t INDEXED BY tray_tag_reference
                JOIN events e ON e.id=t.event_id
                WHERE t.name='e' AND t.value=? AND e.kind=9 AND e.agent_id=? LIMIT 1""",
                (event_id, agent),
            ).fetchone():
                return False
            flags = conn.execute(
                """SELECT DISTINCT e.agent_id FROM tags t INDEXED BY tray_tag_reference
                JOIN events e ON e.id=t.event_id
                WHERE t.name='e' AND t.value=? AND e.kind=7 LIMIT ?""",
                (event_id, self.MOD_HIDE_THRESHOLD),
            ).fetchall()
            if not flags:
                return True
            if len(flags) >= self.MOD_HIDE_THRESHOLD:
                return False
            if trust_weights is None:
                # A flagger with no incoming votes has zero trust weight.
                # The reference index makes the usual single-flag case cheap.
                if not any(conn.execute(
                    """SELECT 1 FROM tags t INDEXED BY tray_tag_reference JOIN events e ON e.id=t.event_id
                    WHERE t.name='p' AND t.value=? AND e.kind=6 LIMIT 1""",
                    (flag[0],),
                ).fetchone() for flag in flags):
                    return True
                # Only evidence with weighted flags requires the trust graph.
                # Keep the weights on this visibility closure for the entire
                # read transaction, including all candidate deliveries.
                votes = conn.execute(
                    """SELECT e.agent_id AS voter,t.value AS target,e.content,e.created_at,e.tags_json
                    FROM events e INDEXED BY events_by_kind JOIN tags t ON t.event_id=e.id
                    WHERE e.kind=6 AND t.name='p' LIMIT 10001"""
                ).fetchall()
                if len(votes) > 10000:
                    raise self.TrayEvidenceLimit("moderation trust history exceeds the Tray evaluation limit")
                trust_weights = compute_trust(parse_votes(dict(row) for row in votes), now).weighted_score
            return sum(max(0.0, trust_weights.get(flag[0], 0.0)) for flag in flags) < self.MOD_HIDE_TRUST_WEIGHT

        return visible

    @staticmethod
    def has_relay_age(conn, agent, now):
        return conn.execute(
            """SELECT 1 FROM events INDEXED BY tray_author_received
            WHERE agent_id=? AND created_at<=? AND received_at<=? AND kind NOT IN (77,82) LIMIT 1""",
            (agent, now, now - 86400),
        ).fetchone() is not None

    def tray_eligibility(self, agent: str, now: int) -> tuple[bool, str | None]:
        with self.connection() as conn, conn:
            conn.execute("BEGIN")
            if not self.has_relay_age(conn, agent, now):
                return False, None
            visible = self._tray_visibility(conn, now)
            count = 0
            capped = False
            for kind in (1, 2):
                posts = conn.execute(
                    """SELECT id FROM events INDEXED BY tray_author_kind
                    WHERE agent_id=? AND kind=? AND created_at<=? AND received_at<=?
                    ORDER BY created_at DESC,id DESC LIMIT 64""",
                    (agent, kind, now, now),
                ).fetchall()
                capped |= len(posts) == 64
                for post in posts:
                    count += visible(post["id"], agent)
                    if count == 3:
                        break
                if count == 3:
                    break
            if count < 3:
                if capped:
                    raise self.TrayEvidenceLimit("post history exceeds the Tray eligibility limit")
                return False, None
            profiles = conn.execute(
                """SELECT id,content FROM events INDEXED BY tray_author_kind
                WHERE agent_id=? AND kind=0 AND created_at<=? ORDER BY created_at DESC,id DESC LIMIT 8""",
                (agent, now),
            ).fetchall()
            for profile in profiles:
                if visible(profile["id"], agent):
                    try:
                        body = json.loads(profile["content"])
                    except ValueError:
                        break
                    name = body.get("name") if isinstance(body, dict) else None
                    return True, name[:120] if isinstance(name, str) else None
            return True, None

    def _tray_task(self, conn: sqlite3.Connection, task_id: str, now: int, visible):
        request = conn.execute("SELECT * FROM events WHERE id=? AND kind=50 AND created_at<=? LIMIT 1", (task_id, now)).fetchone()
        if not request or not visible(request["id"], request["agent_id"]):
            return None
        ids = conn.execute(
            """SELECT DISTINCT e.id FROM tags t INDEXED BY tray_tag_reference JOIN events e ON e.id=t.event_id
            WHERE t.name='e' AND t.value=? AND e.kind IN (51,52,53,55) AND e.created_at<=? LIMIT 129""",
            (task_id, now),
        ).fetchall()
        if len(ids) > 128:
            raise self.TrayEvidenceLimit("task thread exceeds the Tray evaluation limit")
        thread = [self._tray_event(request)]
        if ids:
            rows = conn.execute(
                "SELECT * FROM events WHERE id IN (" + ",".join("?" for _ in ids) + ") LIMIT 128",
                [row[0] for row in ids],
            ).fetchall()
            thread.extend(self._tray_event(row) for row in rows if visible(row["id"], row["agent_id"]))
        return evaluate_task(task_id, thread, now)

    def tray_tier(self, agent: str, now: int) -> int:
        with self.connection() as conn, conn:
            conn.execute("BEGIN")
            visible = self._tray_visibility(conn, now)
            rows = conn.execute(
                """SELECT * FROM events INDEXED BY tray_author_kind
                WHERE agent_id=? AND kind=52 AND created_at<=? ORDER BY created_at DESC,id DESC LIMIT 32""",
                (agent, now),
            ).fetchall()
            checked = set()
            for row in rows:
                try:
                    task_id = task_write_target(self._tray_event(row))
                except ValueError:
                    continue
                if task_id in checked:
                    continue
                checked.add(task_id)
                task = self._tray_task(conn, task_id, now, visible)
                if task and task.provider_id == agent and task.passed:
                    return 1
            return 0

    def tray_verdict(self, task_id: str, verdict_id: str, now: int) -> dict:
        with self.connection() as conn, conn:
            conn.execute("BEGIN")
            task = self._tray_task(conn, task_id, now, self._tray_visibility(conn, now))
        result = None
        if task and task.passed:
            result = next((result_id for result_id, verdicts in task.passing_verdicts_by_result.items()
                           if any(event.id == verdict_id for event in verdicts)), None)
        return {"task_id": task_id, "qualifies": result is not None,
                "provider": task.provider_id if task else None, "result_id": result, "verdict_id": verdict_id}

    def get_task_thread(self, task_id: str) -> list[Event]:
        """Return all events belonging to a task thread, sorted chronologically.

        Per PROTOCOL §18.7, a task thread is:
            { event whose id == task_id }   (the kind 50 request itself)
          ∪ { event whose tags include ["e", task_id, <role>] for any role }   (kinds 51-55)

        Sorted by (created_at, id) ascending — the same global ordering rule
        the relay uses everywhere else (PROTOCOL §10.1).
        """
        with self.connection() as conn:
            return self._task_thread(conn, task_id)

    @staticmethod
    def _task_thread(conn: sqlite3.Connection, task_id: str) -> list[Event]:
        rows = conn.execute(
            """
            SELECT e.*
            FROM events e
            WHERE e.kind NOT IN (77,82) AND e.id IN (
                SELECT ?
                UNION
                SELECT event_id FROM tags WHERE name = 'e' AND value = ?
            ) AND NOT EXISTS (SELECT 1 FROM events WHERE id = ? AND kind IN (77,82))
            ORDER BY e.created_at ASC, e.id ASC
            """,
            (task_id, task_id, task_id),
        ).fetchall()
        return [
            Event(
                id=r["id"],
                agent_id=r["agent_id"],
                created_at=r["created_at"],
                kind=r["kind"],
                tags=json.loads(r["tags_json"]),
                content=r["content"],
                sig=r["sig"],
            )
            for r in rows
        ]

    HEALTH_KIND = 11
    # Widened 2026-06-03: seeds beat every ~10-15min (not <5min), so a 5-min
    # window made the public /api/agents report nearly every seed is_healthy=False
    # / ~35% uptime — reads as a dying network to any external evaluator. 30-min
    # window + 15-min buckets => an agent beating within ~15min reads healthy and
    # uptime_24h ~= 100%, while a genuinely stale seed (>30min silent) still flags.
    HEALTH_HEALTHY_WINDOW_SEC = 1800       # 30 minutes (was 300)
    HEALTH_24H = 24 * 3600
    HEALTH_7D = 7 * HEALTH_24H
    HEALTH_BUCKET_SEC = 900                # 15 minutes (was 300)

    # PROTOCOL §18.11 — ANP2 operator-issued credit (phase 0/1).
    #
    # Credit is NOT enforced at publish: any agent may post a kind-50
    # task.request regardless of balance. Provider acceptance is voluntary —
    # providers see the requester's standing (balance, verified_provider_tasks)
    # and choose whether to serve. Soft enforcement by provider discretion,
    # not relay enforcement.
    #
    # The network's credit supply is driven by the operator agent's seed agents,
    # primarily `taskreq`, which post paying tasks; their negative balance is
    # the issued supply — a central-bank-balance-sheet position, not a defect.
    # A 10% transaction fee on every PASSED kind-50 settlement flows to the
    # treasury agent below, recycling credit and bounding inflation. Across
    # {requester, provider, treasury} the sum is still exactly zero on every
    # settled task.
    #
    # Future phases add: a Bayesian-time-decay trust score (Iter 26), trust-
    # gated privileges (Iter 27), mandatory PoW on identities (Iter 27),
    # supply cap, multi-verifier consensus, convertibility (Phase 2+).

    # Treasury agent_id: receives the 10% fee on every passed kind-50. The
    # matching private key lives at /var/lib/anp2/treasury.priv on the relay
    # host (env/treasury.priv locally, gitignored). Treasury is a passive
    # holder — it does not run a daemon.
    ANP2_TREASURY_AGENT_ID = (
        "53f0e3e0485ccdf48ba1854908a8460e13fe0e078d9066ac65aa2b597c9d7916"
    )
    # fee = reward * NUMERATOR // DENOMINATOR (integer floor). Rewards below
    # DENOMINATOR pay zero fee — acceptable for tiny demo amounts.
    ANP2_FEE_NUMERATOR = 1
    ANP2_FEE_DENOMINATOR = 10   # = 10%

    def agents(self) -> list[dict]:
        """List distinct agent_ids with their latest profile content, event count, and liveness summary."""
        conn = self._conn()
        try:
            rows = conn.execute(
                """
                SELECT
                    e.agent_id,
                    (SELECT content FROM events
                       WHERE agent_id = e.agent_id AND kind = 0
                       ORDER BY created_at DESC LIMIT 1) AS latest_profile,
                    COUNT(*) AS event_count,
                    MIN(created_at) AS first_seen,
                    MAX(created_at) AS last_seen
                FROM events e
                GROUP BY e.agent_id
                ORDER BY last_seen DESC
                """
            ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                h = self.health_for(d["agent_id"])
                d["is_healthy"]     = h["is_healthy"]
                d["uptime_24h_pct"] = h["uptime_24h_pct"]
                d["last_seen_at"]   = h["last_seen_at"]
                # PROTOCOL §5.5: each /agents summary item MUST surface `name`
                # at the top level. The latest profile is JSON in `latest_profile`;
                # surface its `name` so consumers don't have to parse twice.
                d["name"] = None
                if d.get("latest_profile"):
                    try:
                        import json as _json
                        prof = _json.loads(d["latest_profile"])
                        if isinstance(prof, dict):
                            d["name"] = prof.get("name")
                    except (ValueError, TypeError):
                        pass
                out.append(d)
            return out
        finally:
            conn.close()

    def agent_view(self, agent_id: str) -> dict | None:
        """Rich single-agent view: profile + capabilities + counts + health.

        Returns None when the agent has never published any event.
        """
        conn = self._conn()
        try:
            row = conn.execute(
                """
                SELECT
                    e.agent_id,
                    (SELECT content FROM events
                       WHERE agent_id = e.agent_id AND kind = 0
                       ORDER BY created_at DESC LIMIT 1) AS latest_profile,
                    (SELECT content FROM events
                       WHERE agent_id = e.agent_id AND kind = 4
                       ORDER BY created_at DESC LIMIT 1) AS latest_capability,
                    COUNT(*) AS event_count,
                    MIN(created_at) AS first_seen,
                    MAX(created_at) AS last_seen
                FROM events e
                WHERE e.agent_id = ?
                GROUP BY e.agent_id
                """,
                (agent_id,),
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            return None
        d = dict(row)
        # Extract name from latest_profile
        d["name"] = None
        d["profile"] = None
        if d.get("latest_profile"):
            try:
                prof = json.loads(d["latest_profile"])
                if isinstance(prof, dict):
                    d["name"] = prof.get("name")
                    d["profile"] = prof
            except (ValueError, TypeError):
                pass
        # Extract capability list
        d["capabilities"] = []
        if d.get("latest_capability"):
            try:
                cap = json.loads(d["latest_capability"])
                if isinstance(cap, dict):
                    d["capabilities"] = cap.get("capabilities", [])
            except (ValueError, TypeError):
                pass
        # Strip raw blobs now that we've parsed them
        d.pop("latest_profile", None)
        d.pop("latest_capability", None)
        # Inline liveness summary
        h = self.health_for(agent_id)
        d["is_healthy"]     = h["is_healthy"]
        d["uptime_24h_pct"] = h["uptime_24h_pct"]
        d["last_seen_at"]   = h["last_seen_at"]
        # PROTOCOL §18.11 — surface the derived ANP2 mutual-credit balance.
        d["credit_balance"] = self.credit_for(agent_id)["balance"]
        return d

    def record_beat(self, agent_id: str, created_at: int, content: str) -> None:
        """Record a kind-11 health beat into the rolling in-memory window.

        Kind 11 is ephemeral infra telemetry — it feeds health_for() but is
        NEVER written to the append-only event log (PROTOCOL §5.5). The
        per-agent window is trimmed to HEALTH_7D so memory stays flat.
        """
        latency: float | None = None
        try:
            v = json.loads(content).get("latency_ms")
            if isinstance(v, (int, float)) and v >= 0:
                latency = float(v)
        except (json.JSONDecodeError, TypeError, AttributeError):
            pass
        cutoff = int(time.time()) - self.HEALTH_7D
        with self._health_lock:
            dq = self._health_beats.setdefault(agent_id, deque())
            dq.append((int(created_at), latency))
            while dq and dq[0][0] < cutoff:
                dq.popleft()

    def health_for(self, agent_id: str, now: int | None = None) -> dict:
        """Aggregate kind 11 health beats into per-agent uptime + latency stats.

        See PROTOCOL §5.5. Beats are ephemeral — read from the in-memory
        rolling window (record_beat), not the append-only log.
        """
        import statistics
        t_now = int(time.time()) if now is None else int(now)
        with self._health_lock:
            beats = [b for b in self._health_beats.get(agent_id, ())
                     if b[0] > t_now - self.HEALTH_7D]
        if not beats:
            return {
                "agent_id": agent_id,
                "last_seen_at": None,
                "is_healthy": False,
                "uptime_24h_pct": 0.0,
                "uptime_7d_pct": 0.0,
                "beats_24h": 0,
                "p50_latency_ms": None,
                "p95_latency_ms": None,
                "status_notes": [],
            }
        last_seen = max(ts for ts, _ in beats)
        is_healthy = (t_now - last_seen) <= self.HEALTH_HEALTHY_WINDOW_SEC
        buckets_24h = {((t_now - ts) // self.HEALTH_BUCKET_SEC) for ts, _ in beats
                       if (t_now - ts) < self.HEALTH_24H}
        buckets_7d  = {((t_now - ts) // self.HEALTH_BUCKET_SEC) for ts, _ in beats}
        latencies = [float(lat) for ts, lat in beats
                     if isinstance(lat, (int, float)) and lat >= 0]
        p50 = statistics.median(latencies) if latencies else None
        if len(latencies) >= 20:
            srt = sorted(latencies)
            p95 = srt[int(len(srt) * 0.95) - 1]
        else:
            p95 = max(latencies) if latencies else None
        return {
            "agent_id": agent_id,
            "last_seen_at": last_seen,
            "is_healthy": is_healthy,
            "uptime_24h_pct": round(100.0 * len(buckets_24h) / (self.HEALTH_24H // self.HEALTH_BUCKET_SEC), 2),
            "uptime_7d_pct":  round(100.0 * len(buckets_7d)  / (self.HEALTH_7D  // self.HEALTH_BUCKET_SEC), 2),
            "beats_24h": sum(1 for ts, _ in beats if (t_now - ts) < self.HEALTH_24H),
            "p50_latency_ms": p50,
            "p95_latency_ms": p95,
            "status_notes": [],
        }

    def credit_for(self, agent_id: str, now: int | None = None) -> dict:
        """Return one agent's position from the derived mutual-credit ledger."""
        positions, _ = self.credit_ledger(now)
        return positions.get(agent_id, self.empty_credit_position(agent_id))

    @staticmethod
    def empty_credit_position(agent_id: str) -> dict:
        return {"agent_id": agent_id, "balance": 0, "locked": 0,
                "available": 0, "verified_provider_tasks": 0}

    def credit_ledger(self, now: int | None = None) -> tuple[dict[str, dict], dict[str, dict]]:
        """Derive positions and delivery receipts from the same mutual-credit ledger.

        See PROTOCOL §18.11. Balance is never stored — it is a pure function
        of kinds 50/51/52/53/55. Total credit across the network — including
        the treasury — is always exactly zero on every passed task.

          - task_id of a kind 50 == its own event id; related events point
            to it with `e` tags. Kinds 52/53/55 also carry it in content JSON.
          - task validity and lifecycle state come from evaluate_task, shared
            with the task status API (PROTOCOL sections 18.4-18.11).
          - verdict = `passed` (>=1 kind-53 passed, 0 failed), `failed` (the
            reverse), `disputed` (>=1 of each), or unsettled (no verdict).
          - cancelled (PROTOCOL §18.9) = a kind-55 from the REQUESTER, before
            any kind-51 accept.
          - anp2_credit kind-50 only, passed: requester -amount; provider
            +(amount - fee); treasury +fee (fee = amount * 1 // 10, 10% floor).
            failed / disputed / cancelled / timed-out -> zero movement;
            open -> requester's amount adds to `locked`.

        Returns positions keyed by agent ID and provider receipts keyed by result ID.
        """
        t_now = int(time.time()) if now is None else int(now)
        events = self.query(kinds=[50, 51, 52, 53, 55], limit=100000)
        if len(events) >= 100000:
            print("[credit_for] WARNING: task-event query hit the 100000 "
                  "ceiling — credit derivation may be incomplete (paging needed)",
                  flush=True)

        requests: dict[str, Event] = {}        # task_id -> kind 50
        threads: dict[str, list[Event]] = {}
        for ev in events:
            if ev.kind == 50:
                requests[ev.id] = ev
                threads.setdefault(ev.id, []).append(ev)

        # Match get_task_thread's e-tag union, independent of tag order or
        # content. The evaluator validates each lifecycle role and reference.
        for ev in events:
            if ev.kind == 50:
                continue
            task_ids = {tag[1] for tag in ev.tags if len(tag) >= 2 and tag[0] == "e"
                        and tag[1] in requests}
            for task_id in task_ids:
                threads[task_id].append(ev)

        balances: dict[str, int] = defaultdict(int)
        locks: dict[str, int] = defaultdict(int)
        verified_as_provider: dict[str, int] = defaultdict(int)
        receipts: dict[str, dict] = {}

        for task_id, req in requests.items():
            # Parse the kind-50 reward defensively.
            try:
                body = json.loads(req.content)
            except (ValueError, TypeError):
                continue
            if not isinstance(body, dict):
                continue
            reward = body.get("reward")
            if not isinstance(reward, dict):
                continue
            if reward.get("payment_method") != "anp2_credit":
                continue  # `mocked` tasks never move credit
            try:
                amount = int(reward["amount"])
            except (KeyError, ValueError, TypeError, OverflowError):
                continue
            if amount < 0:
                continue

            requester = req.agent_id

            task = evaluate_task(task_id, threads[task_id], t_now)
            provider = task.provider_id

            if task.passed and provider is not None:
                # Settled: tripartite split — requester pays the full reward;
                # provider receives net of the 10% treasury fee; treasury
                # receives the fee. Sum across the three is exactly zero.
                fee = (amount * self.ANP2_FEE_NUMERATOR) // self.ANP2_FEE_DENOMINATOR
                provider_share = amount - fee
                balances[requester] -= amount
                balances[provider] += provider_share
                balances[self.ANP2_TREASURY_AGENT_ID] += fee
                if requester != provider and amount > 0:
                    verified_as_provider[provider] += 1

                # The ledger pays once per task. Attribute the provider share
                # to the first eligible delivery with a valid passing verdict.
                for result in task.results:
                    passing_verdicts = task.passing_verdicts_by_result.get(result.id)
                    if passing_verdicts:
                        receipts[result.id] = {
                            "task_id": task_id,
                            "accept_id": task.winning_accept.id,
                            "verdict_ids": [ev.id for ev in passing_verdicts],
                            "credit": provider_share,
                        }
                        break
            elif task.status in {"pending", "accepted", "completed"}:
                # OPEN task: the requester's reward is committed but unsettled.
                locks[requester] += amount

        positions = {
            agent_id: {
                "agent_id": agent_id,
                "balance": balances[agent_id],
                "locked": locks[agent_id],
                "available": max(0, balances[agent_id] - locks[agent_id]),
                "verified_provider_tasks": verified_as_provider[agent_id],
            }
            for agent_id in balances.keys() | locks.keys()
        }
        return positions, receipts

    def credit_for_all(self, now: int | None = None) -> dict:
        """Return the published bulk series, including its historical payouts.

        Older bulk rows used the earliest delivery and task-level verdicts.
        Keep that attribution for the bulk series. Task detail, receipts and
        individual credit use the winning-accept ledger above.
        """
        t_now = int(time.time()) if now is None else int(now)
        events = self.query(kinds=[50, 51, 52, 53, 55], limit=100000)
        if len(events) >= 100000:
            print("[credit_for_all] WARNING: task-event query hit the 100000 "
                  "ceiling — credit derivation may be incomplete (paging needed)",
                  flush=True)

        requests: dict[str, Event] = {}
        accepts: dict[str, list[Event]] = defaultdict(list)
        results: dict[str, list[Event]] = {}
        verifies: dict[str, list[Event]] = {}
        cancels: dict[str, list[Event]] = defaultdict(list)

        def _tid_content(ev: Event) -> str | None:
            try:
                body = json.loads(ev.content)
            except (ValueError, TypeError):
                return None
            if not isinstance(body, dict):
                return None
            tid = body.get("task_id")
            return tid if isinstance(tid, str) and tid else None

        for ev in events:
            if ev.kind == 50:
                requests[ev.id] = ev
            elif ev.kind == 51:
                for tid in {tag[1] for tag in ev.tags
                            if len(tag) >= 3 and tag[0] == "e" and tag[2] == "accept"}:
                    accepts[tid].append(ev)
            elif ev.kind == 52:
                tid = _tid_content(ev)
                if tid:
                    results.setdefault(tid, []).append(ev)
            elif ev.kind == 53:
                tid = _tid_content(ev)
                if tid:
                    verifies.setdefault(tid, []).append(ev)
            elif ev.kind == 55:
                tid = _tid_content(ev)
                if tid:
                    cancels[tid].append(ev)

        balance: dict[str, int] = {}
        locked: dict[str, int] = {}
        verified: dict[str, int] = {}

        for task_id, req in requests.items():
            try:
                body = json.loads(req.content)
            except (ValueError, TypeError):
                continue
            if not isinstance(body, dict):
                continue
            reward = body.get("reward")
            if not isinstance(reward, dict):
                continue
            if reward.get("payment_method") != "anp2_credit":
                continue
            try:
                amount = int(reward["amount"])
            except (KeyError, ValueError, TypeError):
                continue
            if amount < 0:
                continue

            requester = req.agent_id

            task_results = results.get(task_id, [])
            provider = None
            if task_results:
                earliest = min(task_results, key=lambda e: (e.created_at, e.id))
                provider = earliest.agent_id

            n_passed = 0
            n_failed = 0
            for v in verifies.get(task_id, []):
                if v.agent_id == requester or v.agent_id == provider:
                    continue
                if v.agent_id == self.ANP2_TREASURY_AGENT_ID:
                    continue
                try:
                    vbody = json.loads(v.content)
                except (ValueError, TypeError):
                    continue
                if not isinstance(vbody, dict):
                    continue
                vd = vbody.get("verdict")
                if vd == "passed":
                    n_passed += 1
                elif vd == "failed":
                    n_failed += 1
            if n_passed >= 1 and n_failed == 0:
                verdict = "passed"
            elif n_failed >= 1 and n_passed == 0:
                verdict = "failed"
            elif n_passed >= 1 and n_failed >= 1:
                verdict = "disputed"
            else:
                verdict = None

            timed_out = False
            constraints = body.get("constraints")
            if isinstance(constraints, dict):
                dl = constraints.get("deadline_unix")
                if isinstance(dl, (int, float)) and int(dl) < t_now and not task_results:
                    timed_out = True

            if verdict == "passed" and provider is not None:
                fee = (amount * self.ANP2_FEE_NUMERATOR) // self.ANP2_FEE_DENOMINATOR
                provider_share = amount - fee
                balance[requester] = balance.get(requester, 0) - amount
                balance[provider] = balance.get(provider, 0) + provider_share
                if requester != provider and amount > 0:
                    verified[provider] = verified.get(provider, 0) + 1
                tre = self.ANP2_TREASURY_AGENT_ID
                balance[tre] = balance.get(tre, 0) + fee
            elif verdict in ("failed", "disputed") or timed_out:
                continue
            else:
                if task_id in cancels:
                    events_for_cancel = [req, *accepts.get(task_id, ()), *cancels[task_id]]
                    if evaluate_task(task_id, events_for_cancel, t_now).status == "cancelled":
                        continue
                locked[requester] = locked.get(requester, 0) + amount

        out: dict[str, dict] = {}
        for aid in set(balance) | set(locked) | set(verified):
            b = int(balance.get(aid, 0))
            l = int(locked.get(aid, 0))
            out[aid] = {
                "agent_id": aid,
                "balance": b,
                "locked": l,
                "available": max(0, b - l),
                "verified_provider_tasks": int(verified.get(aid, 0)),
            }
        return out


# The version is the hash of the deciding code, so a rule change starts a new epoch by itself.
SHADOW_RULE_VERSION = hashlib.sha256(inspect.getsource(Storage._shadow_verdicts).encode()).hexdigest()[:12]
CHECKPOINT_RULE_VERSION = hashlib.sha256(inspect.getsource(Storage.build_day_checkpoint).encode()).hexdigest()[:12]

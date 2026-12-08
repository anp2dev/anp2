CREATE TABLE IF NOT EXISTS room_schema (version INTEGER PRIMARY KEY);
INSERT OR IGNORE INTO room_schema VALUES (1);

CREATE TABLE IF NOT EXISTS room_state (
    id TEXT PRIMARY KEY, settings TEXT NOT NULL, settings_id TEXT NOT NULL,
    owner TEXT NOT NULL, owner_event_id TEXT NOT NULL,
    head_second INTEGER NOT NULL, head_id TEXT NOT NULL,
    change_seq INTEGER NOT NULL DEFAULT 0, message_seq INTEGER NOT NULL DEFAULT 0,
    history_seq INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS room_occupancy (
    room_id TEXT NOT NULL, agent_id TEXT NOT NULL, role TEXT NOT NULL,
    PRIMARY KEY (room_id, agent_id)
);
CREATE INDEX IF NOT EXISTS room_occupancy_by_agent ON room_occupancy(agent_id, room_id);
CREATE TABLE IF NOT EXISTS room_departure (
    room_id TEXT NOT NULL, agent_id TEXT NOT NULL, second INTEGER NOT NULL,
    blocked INTEGER NOT NULL, PRIMARY KEY (room_id, agent_id)
);
CREATE TABLE IF NOT EXISTS room_event (
    id TEXT PRIMARY KEY, room_id TEXT NOT NULL, kind INTEGER NOT NULL,
    received_at INTEGER NOT NULL, envelope TEXT, history_seq INTEGER
);
CREATE UNIQUE INDEX IF NOT EXISTS room_history ON room_event(room_id, history_seq);
CREATE TRIGGER IF NOT EXISTS room_event_id_reserved
BEFORE INSERT ON events
WHEN (NEW.kind BETWEEN 70 AND 79 OR EXISTS (SELECT 1 FROM room_event WHERE id = NEW.id))
     AND NOT (NEW.kind = 77 AND EXISTS (SELECT 1 FROM room_publication WHERE id = NEW.id))
BEGIN SELECT RAISE(ABORT, 'reserved event ID'); END;
CREATE TABLE IF NOT EXISTS room_invite (
    id TEXT PRIMARY KEY, room_id TEXT NOT NULL, issuer TEXT NOT NULL,
    issuer_role TEXT NOT NULL, target TEXT, role TEXT NOT NULL,
    expires_at INTEGER NOT NULL, closed INTEGER NOT NULL DEFAULT 0,
    code_key TEXT UNIQUE, max_uses INTEGER, uses INTEGER NOT NULL DEFAULT 0,
    require_approval INTEGER
);
CREATE INDEX IF NOT EXISTS room_invite_by_room ON room_invite(room_id, closed, expires_at);
CREATE INDEX IF NOT EXISTS room_invite_by_issuer ON room_invite(issuer, closed);
CREATE INDEX IF NOT EXISTS room_invite_by_target ON room_invite(target, closed);
CREATE TABLE IF NOT EXISTS room_application (
    id TEXT PRIMARY KEY, room_id TEXT NOT NULL, applicant TEXT NOT NULL,
    role TEXT NOT NULL, expires_at INTEGER NOT NULL, link_id TEXT,
    closed INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS room_application_by_room ON room_application(room_id, closed, expires_at);
CREATE INDEX IF NOT EXISTS room_application_by_agent ON room_application(applicant, closed, expires_at);
CREATE INDEX IF NOT EXISTS room_application_by_link ON room_application(link_id, closed);
CREATE TABLE IF NOT EXISTS room_message (
    id TEXT PRIMARY KEY, room_id TEXT NOT NULL, author TEXT NOT NULL,
    salt TEXT NOT NULL, commitment TEXT NOT NULL UNIQUE, sequence INTEGER NOT NULL,
    created_at INTEGER NOT NULL, received_at INTEGER NOT NULL, settings_id TEXT NOT NULL,
    initial_reveal_at INTEGER, reveal_at INTEGER, show_author INTEGER NOT NULL,
    hidden INTEGER NOT NULL DEFAULT 0, held INTEGER NOT NULL DEFAULT 0,
    mod_second INTEGER, mod_id TEXT, published_at INTEGER,
    UNIQUE (room_id, sequence)
);
CREATE INDEX IF NOT EXISTS room_due ON room_message(reveal_at, id)
    WHERE published_at IS NULL AND held = 0;
CREATE TABLE IF NOT EXISTS room_payload (id TEXT PRIMARY KEY, envelope TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS room_publication (id TEXT PRIMARY KEY, published_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS room_public_header (room_id TEXT PRIMARY KEY, header TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS room_public_item (
    room_id TEXT NOT NULL, sequence INTEGER NOT NULL, id TEXT NOT NULL, stub TEXT,
    PRIMARY KEY (room_id, sequence)
);
CREATE TABLE IF NOT EXISTS room_report (
    id TEXT PRIMARY KEY, room_id TEXT NOT NULL, message_id TEXT NOT NULL,
    reporter TEXT NOT NULL, evidence TEXT NOT NULL, received_at INTEGER NOT NULL,
    state TEXT NOT NULL DEFAULT 'open', action_at INTEGER, disposition TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS room_active_report ON room_report(reporter, message_id)
    WHERE state IN ('open', 'held');
CREATE TABLE IF NOT EXISTS room_audit (
    sequence INTEGER PRIMARY KEY, case_id TEXT NOT NULL, actor TEXT NOT NULL,
    second INTEGER NOT NULL, action TEXT NOT NULL, reason TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS room_hit (
    bucket TEXT NOT NULL, subject TEXT NOT NULL, second INTEGER NOT NULL,
    expires_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS room_hit_lookup ON room_hit(bucket, subject, second);
CREATE INDEX IF NOT EXISTS room_hit_expiry ON room_hit(expires_at);
CREATE TABLE IF NOT EXISTS room_challenge (
    digest TEXT PRIMARY KEY, agent_id TEXT NOT NULL, issued_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL, origin TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS room_challenge_by_agent ON room_challenge(agent_id, issued_at, digest);
CREATE TABLE IF NOT EXISTS room_token (
    digest TEXT PRIMARY KEY, agent_id TEXT NOT NULL, issued_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS room_token_by_agent ON room_token(agent_id, issued_at, digest);

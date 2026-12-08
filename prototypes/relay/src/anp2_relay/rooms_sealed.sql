ALTER TABLE room_state ADD COLUMN encrypted INTEGER NOT NULL DEFAULT 0;
ALTER TABLE room_state ADD COLUMN generation INTEGER;
ALTER TABLE room_state ADD COLUMN required_generation INTEGER;
ALTER TABLE room_state ADD COLUMN exhausted INTEGER NOT NULL DEFAULT 0;
ALTER TABLE room_application ADD COLUMN settings_id TEXT;
ALTER TABLE room_message ADD COLUMN generation INTEGER;
ALTER TABLE room_message ADD COLUMN wrap_nonce TEXT;
ALTER TABLE room_message ADD COLUMN cek_commitment TEXT;
ALTER TABLE room_report ADD COLUMN key_verified INTEGER;
ALTER TABLE room_event ADD COLUMN replay_digest TEXT;

CREATE UNIQUE INDEX room_message_wrap ON room_message(room_id,generation,wrap_nonce) WHERE generation IS NOT NULL;
CREATE UNIQUE INDEX room_message_cek ON room_message(room_id,cek_commitment) WHERE generation IS NOT NULL;

CREATE TABLE room_admission (
    room_id TEXT NOT NULL, agent_id TEXT NOT NULL, admission_id TEXT NOT NULL UNIQUE,
    first_generation INTEGER NOT NULL, PRIMARY KEY (room_id,agent_id)
);
CREATE TABLE room_generation (
    room_id TEXT NOT NULL, generation INTEGER NOT NULL, event_id TEXT NOT NULL UNIQUE, anchor TEXT NOT NULL,
    PRIMARY KEY (room_id,generation), UNIQUE (room_id,anchor)
);
CREATE TABLE room_rotation (
    room_id TEXT NOT NULL, generation INTEGER NOT NULL, departure_id TEXT NOT NULL UNIQUE,
    PRIMARY KEY (room_id,generation)
);
CREATE TABLE room_delivery (
    room_id TEXT NOT NULL, admission_id TEXT NOT NULL, agent_id TEXT NOT NULL,
    generation INTEGER NOT NULL, envelope_id TEXT,
    PRIMARY KEY (room_id,admission_id,generation)
);
CREATE TABLE room_ephemeral (
    room_id TEXT NOT NULL, sender TEXT NOT NULL, ephemeral TEXT NOT NULL,
    PRIMARY KEY (room_id,sender,ephemeral)
);
CREATE TABLE room_disclosure (
    message_id TEXT PRIMARY KEY, reveal_id TEXT NOT NULL UNIQUE
);
DROP TRIGGER room_event_id_reserved;
CREATE TRIGGER room_event_id_reserved
BEFORE INSERT ON events
WHEN (NEW.kind BETWEEN 70 AND 82 OR EXISTS (SELECT 1 FROM room_event WHERE id=NEW.id))
     AND NOT (
       EXISTS (SELECT 1 FROM room_publication WHERE id=NEW.id AND published_at=NEW.received_at)
       AND (NEW.kind=77 OR (NEW.kind=82 AND EXISTS (SELECT 1 FROM room_disclosure WHERE reveal_id=NEW.id)))
     )
BEGIN SELECT RAISE(ABORT, 'reserved event ID'); END;
INSERT INTO room_schema VALUES (2);

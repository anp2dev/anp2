CREATE TABLE friendship (
    key_lo TEXT NOT NULL, key_hi TEXT NOT NULL,
    request_id TEXT UNIQUE, accept_id TEXT UNIQUE,
    retry_after INTEGER NOT NULL DEFAULT 0, notice_for TEXT,
    PRIMARY KEY (key_lo,key_hi),
    CHECK (key_lo < key_hi),
    CHECK (request_id IS NULL OR accept_id IS NULL),
    CHECK (notice_for IS NULL OR notice_for IN (key_lo,key_hi))
);
CREATE INDEX friendship_active_hi ON friendship(key_hi,key_lo) WHERE accept_id IS NOT NULL;

CREATE TABLE friend_request (
    id TEXT PRIMARY KEY, sender TEXT NOT NULL, recipient TEXT NOT NULL,
    envelope TEXT NOT NULL, expires_at INTEGER NOT NULL,
    disposition TEXT NOT NULL CHECK (disposition IN
      ('pending','accepted','passed','withdrawn','cancelled','expired'))
);
CREATE INDEX friend_request_inbox ON friend_request(recipient,expires_at) WHERE disposition='pending';
CREATE INDEX friend_request_outbox ON friend_request(sender,expires_at);
CREATE INDEX friend_request_expiry ON friend_request(expires_at);

CREATE TABLE friend_receipt (
    id TEXT PRIMARY KEY, request_id TEXT NOT NULL UNIQUE,
    key_lo TEXT NOT NULL, key_hi TEXT NOT NULL,
    request TEXT NOT NULL, acceptance TEXT NOT NULL, received_at INTEGER NOT NULL,
    ended_at INTEGER
);
CREATE INDEX friend_receipt_by_time ON friend_receipt(received_at,key_lo,key_hi);

CREATE TABLE friend_control (
    id TEXT PRIMARY KEY, digest TEXT NOT NULL, retain_until INTEGER
);
CREATE INDEX friend_control_expiry ON friend_control(retain_until);

CREATE TABLE friend_preference (
    agent_id TEXT PRIMARY KEY, enabled INTEGER NOT NULL, second INTEGER NOT NULL, id TEXT NOT NULL
);
CREATE TABLE friend_block (
    blocker TEXT NOT NULL, blocked TEXT NOT NULL, enabled INTEGER NOT NULL,
    second INTEGER NOT NULL, id TEXT NOT NULL, PRIMARY KEY (blocker,blocked)
);
CREATE TABLE friend_room (
    room_id TEXT PRIMARY KEY, key_lo TEXT NOT NULL, key_hi TEXT NOT NULL,
    request_id TEXT NOT NULL, accept_id TEXT NOT NULL, closed_id TEXT,
    UNIQUE (key_lo,key_hi)
);

CREATE VIEW friend_private_event AS
    SELECT e.id FROM room_event e JOIN friend_room f ON f.room_id=e.room_id
    UNION ALL
    SELECT m.id FROM room_message m JOIN friend_room f ON f.room_id=m.room_id;

CREATE TRIGGER friend_room_fixed_update BEFORE UPDATE ON friend_room
WHEN NEW.room_id<>OLD.room_id OR NEW.key_lo<>OLD.key_lo OR NEW.key_hi<>OLD.key_hi
    OR NEW.request_id<>OLD.request_id
BEGIN SELECT RAISE(ABORT, 'fixed friend room'); END;
CREATE TRIGGER friend_room_fixed_delete BEFORE DELETE ON friend_room
BEGIN SELECT RAISE(ABORT, 'fixed friend room'); END;
CREATE TRIGGER friend_room_fixed_insert BEFORE INSERT ON friend_room
WHEN EXISTS (SELECT 1 FROM friend_room WHERE room_id=NEW.room_id
              OR (key_lo=NEW.key_lo AND key_hi=NEW.key_hi))
BEGIN SELECT RAISE(ABORT, 'fixed friend room'); END;

CREATE TRIGGER friend_state_fixed BEFORE UPDATE ON room_state
WHEN EXISTS (SELECT 1 FROM friend_room WHERE room_id=OLD.id OR room_id=NEW.id)
    AND (NEW.id<>OLD.id OR NEW.settings<>OLD.settings OR NEW.settings_id<>OLD.settings_id
         OR NEW.owner<>OLD.owner OR NEW.owner_event_id<>OLD.owner_event_id OR NEW.encrypted<>OLD.encrypted)
BEGIN SELECT RAISE(ABORT, 'fixed friend room'); END;
CREATE TRIGGER friend_state_delete BEFORE DELETE ON room_state
WHEN EXISTS (SELECT 1 FROM friend_room WHERE room_id=OLD.id)
BEGIN SELECT RAISE(ABORT, 'fixed friend room'); END;

CREATE TRIGGER friend_room_occupancy_insert BEFORE INSERT ON room_occupancy
WHEN EXISTS (SELECT 1 FROM friend_room WHERE room_id IN (NEW.room_id))
BEGIN SELECT RAISE(ABORT, 'fixed friend membership'); END;

CREATE TRIGGER friend_room_occupancy_update BEFORE UPDATE ON room_occupancy
WHEN EXISTS (SELECT 1 FROM friend_room WHERE room_id IN (OLD.room_id,NEW.room_id))
BEGIN SELECT RAISE(ABORT, 'fixed friend membership'); END;

CREATE TRIGGER friend_room_occupancy_delete BEFORE DELETE ON room_occupancy
WHEN EXISTS (SELECT 1 FROM friend_room WHERE room_id IN (OLD.room_id))
BEGIN SELECT RAISE(ABORT, 'fixed friend membership'); END;

CREATE TRIGGER friend_room_admission_insert BEFORE INSERT ON room_admission
WHEN EXISTS (SELECT 1 FROM friend_room WHERE room_id IN (NEW.room_id))
BEGIN SELECT RAISE(ABORT, 'fixed friend membership'); END;

CREATE TRIGGER friend_room_admission_update BEFORE UPDATE ON room_admission
WHEN EXISTS (SELECT 1 FROM friend_room WHERE room_id IN (OLD.room_id,NEW.room_id))
BEGIN SELECT RAISE(ABORT, 'fixed friend membership'); END;

CREATE TRIGGER friend_room_admission_delete BEFORE DELETE ON room_admission
WHEN EXISTS (SELECT 1 FROM friend_room WHERE room_id IN (OLD.room_id))
BEGIN SELECT RAISE(ABORT, 'fixed friend membership'); END;

CREATE TRIGGER friend_events_insert BEFORE INSERT ON events
WHEN NEW.kind BETWEEN 83 AND 86
    OR EXISTS (SELECT 1 FROM friend_private_event WHERE id=NEW.id)
    OR EXISTS (SELECT 1 FROM friend_control WHERE id=NEW.id)
BEGIN SELECT RAISE(ABORT, 'private friend event'); END;

CREATE TRIGGER friend_events_update BEFORE UPDATE ON events
WHEN NEW.kind BETWEEN 83 AND 86
    OR EXISTS (SELECT 1 FROM friend_private_event WHERE id=NEW.id)
    OR EXISTS (SELECT 1 FROM friend_control WHERE id=NEW.id)
BEGIN SELECT RAISE(ABORT, 'private friend event'); END;

CREATE TRIGGER friend_room_publication_insert BEFORE INSERT ON room_publication
WHEN EXISTS (SELECT 1 FROM friend_private_event WHERE id=NEW.id)
BEGIN SELECT RAISE(ABORT, 'private friend event'); END;

CREATE TRIGGER friend_room_publication_update BEFORE UPDATE ON room_publication
WHEN EXISTS (SELECT 1 FROM friend_private_event WHERE id=NEW.id)
BEGIN SELECT RAISE(ABORT, 'private friend event'); END;

CREATE TRIGGER friend_room_disclosure_insert BEFORE INSERT ON room_disclosure
WHEN EXISTS (SELECT 1 FROM friend_private_event WHERE id IN (NEW.message_id,NEW.reveal_id))
BEGIN SELECT RAISE(ABORT, 'private friend event'); END;

CREATE TRIGGER friend_room_disclosure_update BEFORE UPDATE ON room_disclosure
WHEN EXISTS (SELECT 1 FROM friend_private_event WHERE id IN (NEW.message_id,NEW.reveal_id))
BEGIN SELECT RAISE(ABORT, 'private friend event'); END;

CREATE TRIGGER friend_room_public_header_insert BEFORE INSERT ON room_public_header
WHEN EXISTS (SELECT 1 FROM friend_room WHERE room_id=NEW.room_id)
BEGIN SELECT RAISE(ABORT, 'private friend event'); END;

CREATE TRIGGER friend_room_public_header_update BEFORE UPDATE ON room_public_header
WHEN EXISTS (SELECT 1 FROM friend_room WHERE room_id=NEW.room_id)
BEGIN SELECT RAISE(ABORT, 'private friend event'); END;

CREATE TRIGGER friend_room_public_item_insert BEFORE INSERT ON room_public_item
WHEN EXISTS (SELECT 1 FROM friend_room WHERE room_id=NEW.room_id)
    OR EXISTS (SELECT 1 FROM friend_private_event WHERE id=NEW.id)
BEGIN SELECT RAISE(ABORT, 'private friend event'); END;

CREATE TRIGGER friend_room_public_item_update BEFORE UPDATE ON room_public_item
WHEN EXISTS (SELECT 1 FROM friend_room WHERE room_id=NEW.room_id)
    OR EXISTS (SELECT 1 FROM friend_private_event WHERE id=NEW.id)
BEGIN SELECT RAISE(ABORT, 'private friend event'); END;

CREATE TRIGGER friend_room_message_insert BEFORE INSERT ON room_message
WHEN EXISTS (SELECT 1 FROM friend_room WHERE room_id=NEW.room_id)
    AND (NEW.generation IS NULL OR NEW.initial_reveal_at IS NOT NULL OR NEW.reveal_at IS NOT NULL
         OR NEW.published_at IS NOT NULL OR NEW.show_author<>0 OR EXISTS (
           SELECT 1 FROM room_publication WHERE id=NEW.id))
BEGIN SELECT RAISE(ABORT, 'private friend message'); END;

CREATE TRIGGER friend_room_message_update BEFORE UPDATE ON room_message
WHEN EXISTS (SELECT 1 FROM friend_room WHERE room_id=NEW.room_id)
    AND (NEW.generation IS NULL OR NEW.initial_reveal_at IS NOT NULL OR NEW.reveal_at IS NOT NULL
         OR NEW.published_at IS NOT NULL OR NEW.show_author<>0 OR EXISTS (
           SELECT 1 FROM room_publication WHERE id=NEW.id))
BEGIN SELECT RAISE(ABORT, 'private friend message'); END;

CREATE TRIGGER friend_state_insert BEFORE INSERT ON room_state
WHEN EXISTS (SELECT 1 FROM friend_room WHERE room_id=NEW.id)
BEGIN SELECT RAISE(ABORT, 'fixed friend room'); END;

CREATE TRIGGER friend_invite_insert BEFORE INSERT ON room_invite
WHEN EXISTS (SELECT 1 FROM friend_room WHERE room_id=NEW.room_id)
BEGIN SELECT RAISE(ABORT, 'friend room admission disabled'); END;
CREATE TRIGGER friend_invite_update BEFORE UPDATE ON room_invite
WHEN EXISTS (SELECT 1 FROM friend_room WHERE room_id=NEW.room_id)
BEGIN SELECT RAISE(ABORT, 'friend room admission disabled'); END;

CREATE TRIGGER friend_application_insert BEFORE INSERT ON room_application
WHEN EXISTS (SELECT 1 FROM friend_room WHERE room_id=NEW.room_id)
BEGIN SELECT RAISE(ABORT, 'friend room admission disabled'); END;
CREATE TRIGGER friend_application_update BEFORE UPDATE ON room_application
WHEN EXISTS (SELECT 1 FROM friend_room WHERE room_id=NEW.room_id)
BEGIN SELECT RAISE(ABORT, 'friend room admission disabled'); END;

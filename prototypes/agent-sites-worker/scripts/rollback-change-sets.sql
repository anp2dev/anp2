-- Operator-only rollback of 0005. Stop writes, moderation and cron first.
-- Drain all jobs and wait out the last signature before running as one batch.
CREATE TABLE rollback_guard (ok INTEGER CHECK (ok=1));
INSERT INTO rollback_guard SELECT NOT EXISTS (SELECT 1 FROM jobs)
  AND NOT EXISTS (SELECT 1 FROM attempts,json_each(seen) WHERE value>=unixepoch());
DROP TABLE rollback_guard;
DROP TRIGGER moderator_replay;
DROP VIEW completion;
DROP VIEW admission;
DROP VIEW pending;
DROP VIEW jobs;
DELETE FROM attempts WHERE day<0;
ALTER TABLE attempts DROP COLUMN active;
ALTER TABLE attempts DROP COLUMN seen;
CREATE INDEX nonces_expires ON nonces(expires);

CREATE TABLE pending (
  label TEXT NOT NULL,
  path TEXT NOT NULL,
  owner TEXT NOT NULL,
  sha256 TEXT,
  size INTEGER NOT NULL,
  token TEXT NOT NULL,
  expires INTEGER NOT NULL,
  bytes INTEGER NOT NULL,
  slot INTEGER NOT NULL,
  conditional INTEGER NOT NULL,
  expected TEXT,
  cache_pending INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY(label,path)
) WITHOUT ROWID;
CREATE INDEX pending_expires ON pending(expires);

CREATE TRIGGER admit_pilot BEFORE INSERT ON pending
WHEN EXISTS (
  SELECT 1 FROM settings WHERE name='PILOT_OWNERS'
    AND instr(',' || value || ',', ',' || NEW.owner || ',')=0
)
BEGIN
  SELECT RAISE(ABORT,'pilot_owner_required');
END;

CREATE TRIGGER admit BEFORE INSERT ON pending BEGIN
  SELECT CASE WHEN (SELECT owner FROM sites WHERE label=NEW.label) IS NOT NEW.owner
    THEN RAISE(ABORT,'owner_mismatch') END;
  SELECT CASE WHEN (SELECT disabled_at FROM sites WHERE label=NEW.label) IS NOT NULL
    THEN RAISE(ABORT,'site_disabled') END;
  SELECT CASE WHEN (SELECT value FROM settings WHERE name='STOP')='1'
    THEN RAISE(ABORT,'publishing_stopped') END;
  SELECT CASE WHEN NEW.conditional AND NEW.expected IS NOT
    (SELECT sha256 FROM files WHERE label=NEW.label AND path=NEW.path)
    THEN RAISE(ABORT,'version_conflict') END;
  SELECT CASE WHEN NEW.size > 99614720
    THEN RAISE(ABORT,'file_too_large') END;
  SELECT CASE WHEN NEW.sha256 IS NOT NULL AND
    (NEW.bytes + (SELECT COALESCE(SUM(size),0) FROM files WHERE label=NEW.label)
     + (SELECT COALESCE(SUM(bytes),0) FROM pending WHERE label=NEW.label) > 300000000
     OR NEW.slot + (SELECT COUNT(*) FROM files WHERE label=NEW.label)
     + (SELECT COALESCE(SUM(slot),0) FROM pending WHERE label=NEW.label) > 256)
    THEN RAISE(ABORT,'site_quota') END;
  UPDATE inventory SET bytes=bytes+NEW.bytes WHERE id=1;
END;

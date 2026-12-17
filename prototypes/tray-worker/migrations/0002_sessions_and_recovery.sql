ALTER TABLE trays ADD COLUMN upload_until INTEGER;
UPDATE trays SET upload_until=unixepoch()+86400 WHERE upload_hash IS NOT NULL;
ALTER TABLE trays ADD COLUMN peppered INTEGER NOT NULL DEFAULT 0;
ALTER TABLE trays ADD COLUMN revision INTEGER NOT NULL DEFAULT 0;
ALTER TABLE trays ADD COLUMN tombstone_revision INTEGER;
UPDATE trays SET tombstone_revision=0 WHERE tombstone_id IS NOT NULL;

ALTER TABLE chunks ADD COLUMN generation TEXT;
-- Existing ready chunks keep their original R2 paths.
CREATE TABLE write_reservations (
  token TEXT PRIMARY KEY,
  tray TEXT NOT NULL,
  file_idx INTEGER NOT NULL,
  idx INTEGER NOT NULL,
  owner TEXT NOT NULL,
  reserved_day INTEGER,
  reserved_bytes INTEGER NOT NULL,
  deadline INTEGER NOT NULL,
  state TEXT NOT NULL CHECK (state IN ('pending','garbage')),
  extra INTEGER NOT NULL DEFAULT 0,
  started INTEGER NOT NULL DEFAULT 0,
  settled INTEGER NOT NULL DEFAULT 0,
  attempts INTEGER NOT NULL DEFAULT 0,
  next_attempt INTEGER NOT NULL,
  legacy INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX writes_day ON write_reservations(reserved_day) WHERE state='pending';
CREATE INDEX writes_expire ON write_reservations(deadline) WHERE state='pending';
CREATE INDEX writes_cleanup ON write_reservations(next_attempt) WHERE state='garbage';
CREATE INDEX writes_chunk ON write_reservations(tray,file_idx,idx,extra);
-- The previous schema never stored the charged UTC day, so an in-flight
-- legacy claim cannot be refunded safely. Its fixed key still gets swept.
INSERT INTO write_reservations
  (token,tray,file_idx,idx,owner,reserved_bytes,deadline,state,next_attempt,legacy,started)
SELECT c.token,c.tray,c.file_idx,c.idx,f.owner,min(f.chunk_size,f.size-c.idx*f.chunk_size),
       c.deadline,'garbage',c.deadline,1,1
FROM chunks c JOIN files f ON f.tray=c.tray AND f.idx=c.file_idx WHERE c.ready=0;
DELETE FROM chunks WHERE ready=0;

CREATE TABLE live_allocations (
  subject TEXT PRIMARY KEY,
  bytes INTEGER NOT NULL,
  files INTEGER NOT NULL
);
INSERT INTO live_allocations SELECT '*',coalesce(sum(size),0),count(*) FROM files WHERE released=0;
INSERT INTO live_allocations SELECT owner,sum(size),count(*) FROM files WHERE released=0 GROUP BY owner;
CREATE TRIGGER allocate_file AFTER INSERT ON files WHEN new.released=0 BEGIN
  UPDATE live_allocations SET bytes=bytes+new.size,files=files+1 WHERE subject='*';
  INSERT INTO live_allocations VALUES(new.owner,new.size,1)
    ON CONFLICT(subject) DO UPDATE SET bytes=bytes+excluded.bytes,files=files+1;
END;
CREATE TRIGGER release_file AFTER UPDATE OF released,size ON files
WHEN old.released=0 AND (new.released=1 OR new.size<>old.size) BEGIN
  UPDATE live_allocations SET bytes=bytes-old.size+CASE WHEN new.released=0 THEN new.size ELSE 0 END,
    files=files-new.released WHERE subject IN ('*',old.owner);
  DELETE FROM live_allocations WHERE subject=old.owner AND files=0 AND bytes=0;
END;
CREATE TRIGGER allocate_overlapping_write AFTER UPDATE OF extra ON write_reservations
WHEN old.extra=0 AND new.extra=1 BEGIN
  UPDATE live_allocations SET bytes=bytes+new.reserved_bytes WHERE subject IN ('*',new.owner);
END;
CREATE TRIGGER release_overlapping_write AFTER DELETE ON write_reservations WHEN old.extra=1 BEGIN
  UPDATE live_allocations SET bytes=bytes-old.reserved_bytes WHERE subject IN ('*',old.owner);
END;
CREATE TRIGGER refund_write AFTER UPDATE OF state ON write_reservations
WHEN old.state='pending' AND new.state='garbage' BEGIN
  UPDATE daily_upload SET bytes=bytes-old.reserved_bytes WHERE day=old.reserved_day;
END;

CREATE TABLE d1_budget (day INTEGER PRIMARY KEY, writes INTEGER NOT NULL);
CREATE TABLE auth_nonces (
  agent TEXT NOT NULL,
  nonce TEXT NOT NULL,
  expires INTEGER NOT NULL,
  PRIMARY KEY(agent,nonce)
);
CREATE INDEX auth_nonce_expiry ON auth_nonces(expires);
CREATE TABLE action_results (
  id TEXT PRIMARY KEY,
  at INTEGER NOT NULL,
  proof_id TEXT NOT NULL
);
CREATE INDEX action_results_age ON action_results(at);
CREATE TABLE download_sessions (
  id TEXT PRIMARY KEY,
  tray TEXT NOT NULL,
  file_idx INTEGER NOT NULL,
  access_tray TEXT NOT NULL,
  agent TEXT,
  deadline INTEGER NOT NULL,
  counted INTEGER NOT NULL,
  committed INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX download_sessions_file ON download_sessions(tray,file_idx,deadline);
CREATE INDEX download_sessions_expiry ON download_sessions(deadline);
CREATE TABLE downloaded (
  tray TEXT NOT NULL,
  file_idx INTEGER NOT NULL,
  agent TEXT NOT NULL,
  PRIMARY KEY(tray,file_idx,agent)
);

ALTER TABLE files ADD COLUMN tier INTEGER NOT NULL DEFAULT 0;
ALTER TABLE files ADD COLUMN cleanup_attempts INTEGER NOT NULL DEFAULT 0;
ALTER TABLE files ADD COLUMN cleanup_next INTEGER NOT NULL DEFAULT 0;
DROP INDEX files_reserved;
DROP INDEX files_unreleased;
CREATE INDEX files_terminal ON files(terminal) WHERE released=0 AND terminal IS NOT NULL;
CREATE INDEX files_cleanup ON files(cleanup_next,terminal) WHERE released=0 AND terminal IS NOT NULL;
CREATE INDEX pickups_page ON pickups(tray,at,id);
CREATE INDEX attempts_page ON attempts(tray,at,id);

CREATE TABLE tombstone_jobs (
  tray TEXT PRIMARY KEY,
  queued_at INTEGER NOT NULL DEFAULT (unixepoch()),
  attempts INTEGER NOT NULL DEFAULT 0,
  next_attempt INTEGER NOT NULL DEFAULT 0,
  revision INTEGER,
  envelope TEXT
);
CREATE INDEX tombstone_due ON tombstone_jobs(next_attempt,tray);
CREATE INDEX tombstone_age ON tombstone_jobs(queued_at);
INSERT INTO tombstone_jobs(tray,queued_at)
  SELECT id,closed FROM trays WHERE closed IS NOT NULL AND submission=0 AND tombstone_id IS NULL;
CREATE TRIGGER enqueue_closed_tray AFTER UPDATE OF closed,outcome,reason ON trays
WHEN new.closed IS NOT NULL AND new.submission=0 AND
  (old.closed IS NULL OR new.outcome IS NOT old.outcome OR new.reason IS NOT old.reason)
BEGIN
  UPDATE trays SET revision=revision+1 WHERE id=new.id;
  INSERT INTO tombstone_jobs(tray) VALUES(new.id) ON CONFLICT(tray) DO NOTHING;
END;
CREATE TRIGGER enqueue_corrected_file AFTER UPDATE OF state,reason ON files
WHEN old.terminal IS NOT NULL AND (new.state<>old.state OR new.reason IS NOT old.reason)
 AND EXISTS (SELECT 1 FROM trays WHERE id=new.tray AND closed IS NOT NULL AND submission=0)
BEGIN
  UPDATE trays SET revision=revision+1 WHERE id=new.tray;
  INSERT INTO tombstone_jobs(tray) VALUES(new.tray) ON CONFLICT(tray) DO NOTHING;
END;

-- Preserve quarantine and removal when a lower-precedence action targets other
-- files in the same tray. A request's public outcome tracks explicit actions
-- on the request, without inspecting or disclosing its private submissions.
CREATE TRIGGER compute_file_tray_outcome
AFTER UPDATE OF state ON files WHEN NEW.terminal IS NOT NULL
 AND NOT EXISTS (SELECT 1 FROM files WHERE tray=NEW.tray AND terminal IS NULL)
BEGIN
  UPDATE trays SET outcome=(
    SELECT state FROM files WHERE tray=NEW.tray ORDER BY CASE state
      WHEN 'removed' THEN 5 WHEN 'quarantined' THEN 4 WHEN 'revoked' THEN 3
      WHEN 'expired' THEN 2 ELSE 1 END DESC LIMIT 1
  ) WHERE id=NEW.tray;
END;

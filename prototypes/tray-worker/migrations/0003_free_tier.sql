-- Keep ready pre-rebuild generations and their original R2 paths.
UPDATE download_sessions SET deadline=(
  SELECT expiry FROM files WHERE tray=download_sessions.tray AND idx=download_sessions.file_idx
) WHERE committed=1 AND EXISTS (
  SELECT 1 FROM files WHERE tray=download_sessions.tray AND idx=download_sessions.file_idx
);

UPDATE files SET cleanup_next=expiry WHERE state IN ('picked_up','quarantined') AND released=0;

CREATE TABLE reserved_d1 (
  day INTEGER NOT NULL,
  lane TEXT NOT NULL,
  writes INTEGER NOT NULL CONSTRAINT d1_lane_budget CHECK (
    writes <= CASE lane WHEN 'continuation' THEN 12000 WHEN 'terminal' THEN 6000 WHEN 'cleanup' THEN 18000 ELSE 0 END
  ),
  PRIMARY KEY(day,lane)
);
CREATE TRIGGER d1_admission_cap_insert BEFORE INSERT ON d1_budget
WHEN NEW.writes>60000 BEGIN SELECT RAISE(ABORT,'tray_d1_budget'); END;
CREATE TRIGGER d1_admission_cap_update BEFORE UPDATE ON d1_budget
WHEN NEW.writes>60000 BEGIN SELECT RAISE(ABORT,'tray_d1_budget'); END;

CREATE TABLE r2_budget (
  day INTEGER NOT NULL,
  lane TEXT NOT NULL,
  operations INTEGER NOT NULL CONSTRAINT r2_lane_budget CHECK (
    operations <= CASE lane
      WHEN 'put' THEN 20000
      WHEN 'download' THEN 40000
      WHEN 'continuation' THEN 158000
      WHEN 'cleanup' THEN 2000
      ELSE 0 END
  ),
  PRIMARY KEY(day,lane)
);
CREATE TABLE deletion_claims (
  tray TEXT NOT NULL,
  idx INTEGER NOT NULL,
  claimed_at INTEGER NOT NULL,
  PRIMARY KEY(tray,idx),
  FOREIGN KEY(tray,idx) REFERENCES files(tray,idx)
);
CREATE TABLE prune_cursor (
  slot INTEGER PRIMARY KEY CHECK(slot=1),
  tray TEXT NOT NULL,
  phase INTEGER NOT NULL,
  after_row INTEGER NOT NULL
);
CREATE INDEX files_request_release ON files(request_id,released) WHERE request_id IS NOT NULL;
CREATE INDEX sessions_pending ON download_sessions(tray,file_idx,deadline) WHERE committed=0 AND counted=1;
CREATE INDEX sessions_agent ON download_sessions(tray,agent,deadline);
CREATE INDEX members_prune ON members(tray);
CREATE INDEX opened_prune ON opened(tray);
CREATE INDEX downloaded_prune ON downloaded(tray);
CREATE INDEX declines_prune ON declines(tray);
CREATE INDEX pickups_prune ON pickups(tray);
CREATE INDEX attempts_prune ON attempts(tray);
CREATE INDEX attempts_age ON attempts(at);

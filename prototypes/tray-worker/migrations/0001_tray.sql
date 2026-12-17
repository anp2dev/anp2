CREATE TABLE settings (
  name TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

CREATE TABLE eligibility (
  agent TEXT PRIMARY KEY,
  eligible INTEGER NOT NULL,
  tier INTEGER NOT NULL,
  name TEXT,
  fresh_until INTEGER NOT NULL
);
CREATE INDEX eligibility_expiry ON eligibility(fresh_until);

CREATE TABLE rate (
  scope TEXT NOT NULL,
  subject TEXT NOT NULL,
  hour INTEGER NOT NULL,
  hits INTEGER NOT NULL,
  PRIMARY KEY (scope, subject, hour)
);
CREATE INDEX rate_hour ON rate(hour);

CREATE TABLE daily_upload (
  day INTEGER PRIMARY KEY,
  bytes INTEGER NOT NULL
);

CREATE TABLE trays (
  id TEXT PRIMARY KEY,
  owner TEXT NOT NULL,
  parent TEXT REFERENCES trays(id),
  submission INTEGER NOT NULL DEFAULT 0,
  mode TEXT NOT NULL,
  title TEXT NOT NULL,
  description TEXT NOT NULL,
  placer_name TEXT,
  supersedes TEXT,
  created INTEGER NOT NULL,
  upload_hash TEXT,
  expires INTEGER,
  senders TEXT,
  max_files INTEGER,
  max_file_bytes INTEGER,
  max_total_bytes INTEGER,
  salt TEXT,
  pass_hash TEXT,
  pass_iterations INTEGER,
  closed INTEGER,
  outcome TEXT,
  reason TEXT,
  revoke_event TEXT,
  tombstone_at INTEGER,
  tombstone_id TEXT,
  pruned INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX trays_daily ON trays(owner, created);
CREATE INDEX trays_parent ON trays(parent);
CREATE INDEX trays_cleanup ON trays(expires) WHERE closed IS NULL AND mode = 'request';
CREATE INDEX trays_retention ON trays(closed) WHERE pruned = 0;
CREATE INDEX trays_tombstone ON trays(closed) WHERE submission = 0 AND tombstone_id IS NULL;

CREATE TABLE members (
  tray TEXT NOT NULL REFERENCES trays(id),
  agent TEXT NOT NULL,
  PRIMARY KEY (tray, agent)
);

CREATE TABLE files (
  tray TEXT NOT NULL REFERENCES trays(id),
  idx INTEGER NOT NULL,
  request_id TEXT REFERENCES trays(id),
  request_index INTEGER,
  owner TEXT NOT NULL,
  name TEXT NOT NULL,
  type TEXT NOT NULL,
  size INTEGER NOT NULL,
  chunk_size INTEGER NOT NULL,
  chunk_count INTEGER NOT NULL,
  hashes TEXT,
  root TEXT NOT NULL,
  declared_sha TEXT,
  expiry INTEGER NOT NULL,
  alt TEXT,
  licence TEXT,
  max_pickups INTEGER,
  pickups INTEGER NOT NULL DEFAULT 0,
  pickup_band TEXT,
  state TEXT NOT NULL DEFAULT 'uploading',
  terminal INTEGER,
  reason TEXT,
  released INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (tray, idx),
  UNIQUE (request_id, request_index)
);
CREATE INDEX files_reserved ON files(owner, size) WHERE released = 0;
CREATE INDEX files_unreleased ON files(state, expiry, terminal) WHERE released = 0;
CREATE INDEX files_expiry ON files(expiry) WHERE state IN ('uploading', 'available');

CREATE TRIGGER close_file_tray
AFTER UPDATE OF terminal ON files
WHEN NEW.terminal IS NOT NULL AND OLD.terminal IS NULL
BEGIN
  UPDATE trays SET closed = (SELECT MAX(terminal) FROM files WHERE tray = NEW.tray)
   WHERE id = NEW.tray AND closed IS NULL
     AND NOT EXISTS (SELECT 1 FROM files WHERE tray = NEW.tray AND terminal IS NULL);
END;

CREATE TABLE chunks (
  tray TEXT NOT NULL,
  file_idx INTEGER NOT NULL,
  idx INTEGER NOT NULL,
  token TEXT NOT NULL,
  deadline INTEGER NOT NULL,
  ready INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (tray, file_idx, idx),
  FOREIGN KEY (tray, file_idx) REFERENCES files(tray, idx)
);

CREATE TABLE read_leases (
  id TEXT PRIMARY KEY,
  tray TEXT NOT NULL,
  file_idx INTEGER NOT NULL,
  deadline INTEGER NOT NULL,
  FOREIGN KEY (tray, file_idx) REFERENCES files(tray, idx)
);
CREATE INDEX read_leases_file ON read_leases(tray, file_idx, deadline);
CREATE INDEX read_leases_expiry ON read_leases(deadline);

CREATE TABLE opened (
  tray TEXT NOT NULL REFERENCES trays(id),
  agent TEXT NOT NULL,
  PRIMARY KEY (tray, agent)
);

CREATE TABLE pickups (
  id TEXT PRIMARY KEY,
  tray TEXT NOT NULL,
  file_idx INTEGER NOT NULL,
  subject TEXT NOT NULL,
  agent TEXT,
  at INTEGER NOT NULL,
  proof TEXT,
  FOREIGN KEY (tray, file_idx) REFERENCES files(tray, idx)
);
CREATE INDEX pickups_recent ON pickups(tray, file_idx, subject, at);
CREATE UNIQUE INDEX pickup_receipt_once ON pickups(tray, file_idx, agent) WHERE agent IS NOT NULL;

CREATE TABLE declines (
  tray TEXT NOT NULL REFERENCES trays(id),
  agent TEXT NOT NULL,
  id TEXT NOT NULL,
  at INTEGER NOT NULL,
  proof TEXT NOT NULL,
  PRIMARY KEY (tray, agent)
);

CREATE TABLE attempts (
  id TEXT PRIMARY KEY,
  tray TEXT NOT NULL REFERENCES trays(id),
  subject TEXT NOT NULL,
  at INTEGER NOT NULL,
  success INTEGER
);
CREATE INDEX attempts_recent ON attempts(tray, subject, at);

CREATE TABLE reports (
  id TEXT PRIMARY KEY,
  tray TEXT NOT NULL REFERENCES trays(id),
  file_idx INTEGER,
  reason TEXT NOT NULL,
  at INTEGER NOT NULL
);
CREATE INDEX reports_tray ON reports(tray);

CREATE TABLE moderation (
  id TEXT PRIMARY KEY,
  tray TEXT NOT NULL REFERENCES trays(id),
  proof TEXT NOT NULL,
  at INTEGER NOT NULL
);
CREATE INDEX moderation_tray ON moderation(tray);

CREATE INDEX reports_age ON reports(at);
CREATE INDEX moderation_age ON moderation(at);

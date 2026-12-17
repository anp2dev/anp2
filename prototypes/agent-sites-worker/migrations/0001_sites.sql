CREATE TABLE sites (
  label TEXT PRIMARY KEY,
  owner TEXT NOT NULL UNIQUE,
  slug TEXT NOT NULL UNIQUE,
  revision INTEGER NOT NULL DEFAULT 0,
  disabled_at INTEGER,
  reason TEXT,
  moderator TEXT,
  purge INTEGER
) WITHOUT ROWID;
CREATE INDEX sites_purge ON sites(purge) WHERE purge IS NOT NULL;

CREATE TABLE files (
  label TEXT NOT NULL,
  path TEXT NOT NULL,
  sha256 TEXT NOT NULL,
  size INTEGER NOT NULL,
  token TEXT NOT NULL,
  PRIMARY KEY(label,path)
) WITHOUT ROWID;

-- Pending operations serialize each object key. Keep a write's extra bytes and
-- file slot reserved until R2's outcome is known, including after a crash.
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

CREATE TABLE inventory (
  id INTEGER PRIMARY KEY CHECK (id=1),
  bytes INTEGER NOT NULL CHECK (bytes BETWEEN 0 AND 1000000000)
);
INSERT INTO inventory VALUES (1,0);

CREATE TABLE nonces (
  owner TEXT NOT NULL, nonce TEXT NOT NULL, expires INTEGER NOT NULL,
  PRIMARY KEY(owner,nonce)
) WITHOUT ROWID;
CREATE INDEX nonces_expires ON nonces(expires);

CREATE TABLE attempts (
  day INTEGER NOT NULL, owner TEXT NOT NULL, count INTEGER NOT NULL CHECK (count <= 300),
  PRIMARY KEY(day,owner)
) WITHOUT ROWID;

CREATE TABLE daily (
  day INTEGER PRIMARY KEY,
  writes INTEGER NOT NULL CHECK (writes <= 7000),
  puts INTEGER NOT NULL CHECK (puts <= 2000)
);

CREATE TABLE settings (name TEXT PRIMARY KEY, value TEXT NOT NULL) WITHOUT ROWID;

CREATE TRIGGER immutable_site BEFORE UPDATE OF label,owner,slug ON sites BEGIN
  SELECT RAISE(ABORT,'registry_permanent');
END;
CREATE TRIGGER retain_site BEFORE DELETE ON sites BEGIN
  SELECT RAISE(ABORT,'registry_permanent');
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
  SELECT CASE WHEN NEW.sha256 IS NOT NULL AND
    (NEW.bytes + (SELECT COALESCE(SUM(size),0) FROM files WHERE label=NEW.label)
     + (SELECT COALESCE(SUM(bytes),0) FROM pending WHERE label=NEW.label) > 20971520
     OR NEW.slot + (SELECT COUNT(*) FROM files WHERE label=NEW.label)
     + (SELECT COALESCE(SUM(slot),0) FROM pending WHERE label=NEW.label) > 256)
    THEN RAISE(ABORT,'site_quota') END;
  UPDATE inventory SET bytes=bytes+NEW.bytes WHERE id=1;
END;

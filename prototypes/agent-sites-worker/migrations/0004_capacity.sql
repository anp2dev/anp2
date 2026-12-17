-- Preserve the total, including in-flight reservations, while replacing the CHECK.
DROP TRIGGER admit;
CREATE TABLE inventory_new (
  id INTEGER PRIMARY KEY CHECK (id=1),
  bytes INTEGER NOT NULL CHECK (bytes BETWEEN 0 AND 5000000000)
);
INSERT INTO inventory_new SELECT id,bytes FROM inventory;
DROP TABLE inventory;
ALTER TABLE inventory_new RENAME TO inventory;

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

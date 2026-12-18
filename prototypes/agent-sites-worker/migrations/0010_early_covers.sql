ALTER TABLE attempts ADD COLUMN early_cover_until INTEGER NOT NULL DEFAULT 0;

-- An early reservation is inserted in the same batch as normal admission.
-- Check yesterday too so the rolling cooldown survives UTC midnight.
CREATE TRIGGER reserve_early_cover BEFORE INSERT ON attempts
WHEN NEW.early_cover_until>0 BEGIN
  SELECT CASE WHEN (SELECT value FROM settings WHERE name='STOP')='1'
    THEN RAISE(ABORT,'publishing_stopped') END;
  SELECT CASE WHEN (SELECT value FROM settings WHERE name='COVER_EARLY')='0'
    THEN RAISE(ABORT,'early_cover_disabled') END;
  SELECT CASE WHEN EXISTS (SELECT 1 FROM attempts WHERE owner=NEW.owner
    AND day BETWEEN NEW.day-1 AND NEW.day AND early_cover_until>unixepoch())
    THEN RAISE(ABORT,'early_cover_rate_limited') END;
END;

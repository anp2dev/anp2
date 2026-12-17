-- Run as a single batch after draining storage and cache jobs.
CREATE TABLE owner_attempts_guard(ok INTEGER CHECK(ok=1));
INSERT INTO owner_attempts_guard SELECT NOT EXISTS(SELECT 1 FROM jobs)
  AND NOT EXISTS(SELECT 1 FROM sites WHERE purge IS NOT NULL);
DROP TABLE owner_attempts_guard;
DROP TRIGGER admit;
DROP TRIGGER moderator_replay;
DROP VIEW completion;
DROP VIEW pending;
DROP VIEW jobs;

CREATE TABLE attempts_new (
  day INTEGER NOT NULL, owner TEXT NOT NULL, count INTEGER NOT NULL CHECK (count <= 300),
  seen TEXT NOT NULL DEFAULT '{}', active TEXT NOT NULL DEFAULT '{}',
  PRIMARY KEY(day,owner)
) WITHOUT ROWID;
INSERT INTO attempts_new SELECT day,owner,count,seen,active FROM attempts;
DROP TABLE attempts;
ALTER TABLE attempts_new RENAME TO attempts;

CREATE VIEW jobs AS
SELECT a.day,a.owner,j.key token,j.value->>'label' label,j.value->>'expires' expires,
  j.value->>'cache' cache_pending,j.value->'items' items
FROM attempts a, json_each(a.active) j WHERE a.active<>'{}';

CREATE VIEW pending AS
SELECT j.label,i.value->>'path' path,j.owner,i.value->>'sha256' sha256,
  i.value->>'size' size,i.value->>'token' token,j.expires,
  CASE WHEN j.cache_pending THEN 0 ELSE i.value->>'bytes' END bytes,
  CASE WHEN j.cache_pending THEN 0 ELSE i.value->>'slot' END slot,
  i.value->>'conditional' conditional,i.value->>'expected' expected,j.cache_pending
FROM jobs j, json_each(j.items) i;

-- The same nonce namespace covers legacy requests, moderators and publishes.
CREATE TRIGGER moderator_replay BEFORE INSERT ON nonces BEGIN
  SELECT CASE WHEN NEW.expires NOT BETWEEN unixepoch() AND unixepoch()+150
    THEN RAISE(ABORT,'stale_signature') END;
  SELECT CASE WHEN EXISTS (SELECT 1 FROM attempts WHERE day BETWEEN unixepoch()/86400-1 AND unixepoch()/86400
  AND owner=NEW.owner AND json_extract(seen,'$.'||NEW.nonce) >= unixepoch())
    THEN RAISE(ABORT,'authorization_replayed') END;
END;

CREATE VIEW completion AS SELECT day,owner,token,label,items,NULL applied,NULL assets
  FROM jobs WHERE cache_pending=0;

CREATE TRIGGER admit INSTEAD OF INSERT ON admission BEGIN
  SELECT CASE WHEN NEW.created NOT BETWEEN unixepoch()-120 AND unixepoch()+30
    THEN RAISE(ABORT,'stale_signature') END;
  SELECT CASE WHEN EXISTS (SELECT 1 FROM nonces WHERE owner=NEW.owner AND nonce=NEW.nonce)
    OR EXISTS (SELECT 1 FROM attempts WHERE day BETWEEN unixepoch()/86400-1 AND unixepoch()/86400
      AND owner=NEW.owner AND json_extract(seen,'$.'||NEW.nonce)>=unixepoch())
    THEN RAISE(ABORT,'authorization_replayed') END;
  SELECT CASE WHEN NOT NEW.allowed OR EXISTS (
    SELECT 1 FROM sites WHERE label=NEW.label AND (owner<>NEW.owner OR slug<>NEW.slug))
    THEN RAISE(ABORT,'owner_mismatch') END;
  SELECT CASE WHEN EXISTS (SELECT 1 FROM sites WHERE label=NEW.label AND disabled_at IS NOT NULL)
    THEN RAISE(ABORT,'site_disabled') END;
  SELECT CASE WHEN EXISTS (SELECT 1 FROM settings WHERE name='PILOT_OWNERS'
    AND instr(','||value||',',','||NEW.owner||',')=0) THEN RAISE(ABORT,'pilot_owner_required') END;
  SELECT CASE WHEN (SELECT value FROM settings WHERE name='STOP')='1'
    THEN RAISE(ABORT,'publishing_stopped') END;
  SELECT CASE WHEN EXISTS (SELECT 1 FROM pending WHERE owner=NEW.owner
    AND path IN (SELECT value->>'path' FROM json_each(NEW.items))) THEN RAISE(ABORT,'file_busy') END;
  SELECT CASE WHEN EXISTS (SELECT 1 FROM json_each(NEW.items) i WHERE i.value->>'conditional'
    AND i.value->>'expected' IS NOT (SELECT sha256 FROM files WHERE label=NEW.label AND path=i.value->>'path'))
    THEN RAISE(ABORT,'version_conflict') END;
  SELECT CASE WHEN EXISTS (SELECT 1 FROM json_each(NEW.items) WHERE value->>'size'>99614720)
    THEN RAISE(ABORT,'file_too_large') END;
  SELECT CASE WHEN
    (SELECT total(value->>'bytes') FROM json_each(NEW.items)) +
    (SELECT total(size) FROM files WHERE label=NEW.label) +
    (SELECT total(bytes) FROM pending WHERE owner=NEW.owner)>300000000 OR
    (SELECT total(value->>'slot') FROM json_each(NEW.items)) +
    (SELECT count(*) FROM files WHERE label=NEW.label) +
    (SELECT total(slot) FROM pending WHERE owner=NEW.owner)>256
    THEN RAISE(ABORT,'site_quota') END;
  SELECT CASE WHEN (SELECT bytes FROM inventory WHERE id=1) +
    (SELECT total(value->>'bytes') FROM json_each(NEW.items))>5000000000
    THEN RAISE(ABORT,'storage_full') END;
  SELECT CASE WHEN (SELECT count FROM attempts WHERE day=unixepoch()/86400 AND owner=NEW.owner)
    + json_array_length(NEW.items)>300 THEN RAISE(ABORT,'key_quota') END;

  -- Two admission rows, two completion rows, one listing row per path.
  -- A failed growing PUT may require a refund but saves its listing write.
  INSERT INTO daily(day,writes,puts)
  SELECT unixepoch()/86400, 4+sum(value->>'listed')+NEW.assets+max((value->>'bytes')>0)
    +max((value->>'delta')<0)+5*(NOT EXISTS(SELECT 1 FROM sites WHERE label=NEW.label)),
    count(value->>'sha256') FROM json_each(NEW.items) WHERE 1
  ON CONFLICT(day) DO UPDATE SET
    writes=CASE WHEN writes+excluded.writes>71000 THEN 77601 ELSE writes+excluded.writes END,
    puts=puts+excluded.puts;
  INSERT INTO sites(label,owner,slug) VALUES(NEW.label,NEW.owner,NEW.slug) ON CONFLICT(label) DO NOTHING;
  INSERT INTO attempts(day,owner,count,seen,active)
    VALUES(unixepoch()/86400,NEW.owner,json_array_length(NEW.items),json_object(NEW.nonce,NEW.created+120),
      json_object(NEW.token,json_object('label',NEW.label,'expires',unixepoch()+600,'cache',0,'items',json(NEW.items))))
    ON CONFLICT(day,owner) DO UPDATE SET count=count+excluded.count,
      seen=json_patch(seen,excluded.seen),active=json_patch(active,excluded.active);
  UPDATE inventory SET bytes=bytes+(SELECT sum(value->>'bytes') FROM json_each(NEW.items))
    WHERE id=1 AND EXISTS (SELECT 1 FROM json_each(NEW.items) WHERE value->>'bytes'>0);
END;

CREATE TRIGGER complete INSTEAD OF INSERT ON completion BEGIN
  -- Work carried into another UTC day has no credit on that day.
  INSERT INTO daily(day,writes,puts)
    SELECT unixepoch()/86400,3+json_array_length(NEW.applied)+(json_array_length(NEW.applied)>0),0
    WHERE NEW.day<>unixepoch()/86400
    ON CONFLICT(day) DO UPDATE SET writes=writes+excluded.writes;

  UPDATE inventory SET bytes=bytes-(
    SELECT sum(CASE WHEN i.value->>'path' IN (SELECT value FROM json_each(NEW.applied))
      THEN max(0,coalesce(f.size,0)-(i.value->>'size')) ELSE i.value->>'bytes' END)
    FROM json_each(NEW.items) i LEFT JOIN files f ON f.label=NEW.label AND f.path=i.value->>'path')
    WHERE id=1 AND EXISTS (
      SELECT 1 FROM json_each(NEW.items) i LEFT JOIN files f ON f.label=NEW.label AND f.path=i.value->>'path'
      WHERE CASE WHEN i.value->>'path' IN (SELECT value FROM json_each(NEW.applied))
        THEN f.size>(i.value->>'size') ELSE i.value->>'bytes'>0 END);

  DELETE FROM files WHERE label=NEW.label AND path IN (
    SELECT value->>'path' FROM json_each(NEW.items) WHERE value->>'sha256' IS NULL
    AND value->>'path' IN (SELECT value FROM json_each(NEW.applied)));
  INSERT INTO files(label,path,sha256,size,token)
    SELECT NEW.label,value->>'path',value->>'sha256',value->>'size',value->>'token'
    FROM json_each(NEW.items) WHERE value->>'sha256' IS NOT NULL
      AND value->>'path' IN (SELECT value FROM json_each(NEW.applied))
    ON CONFLICT(label,path) DO UPDATE SET sha256=excluded.sha256,size=excluded.size,token=excluded.token;
  UPDATE sites SET revision=revision+1 WHERE label=NEW.label AND json_array_length(NEW.applied)>0;
  UPDATE attempts SET active=CASE WHEN json_array_length(NEW.assets)=0
    THEN json_remove(active,'$.'||NEW.token)
    ELSE json_set(active,'$.'||NEW.token,json_object('label',NEW.label,'expires',unixepoch(),'cache',1,
      'items',json((SELECT json_group_array(json(value)) FROM json_each(NEW.items)
        WHERE value->>'path' IN (SELECT value FROM json_each(NEW.assets)))))) END
    WHERE day=NEW.day AND owner=NEW.owner;
END;

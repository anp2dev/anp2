CREATE TABLE site_moves (
  old_label TEXT PRIMARY KEY,
  old_slug TEXT NOT NULL UNIQUE,
  new_label TEXT NOT NULL UNIQUE,
  owner TEXT NOT NULL UNIQUE
) WITHOUT ROWID;

DROP TRIGGER immutable_site;
CREATE TRIGGER immutable_site BEFORE UPDATE OF label,owner,slug ON sites
WHEN NEW.owner<>OLD.owner OR NOT EXISTS (
  SELECT 1 FROM site_moves WHERE owner=OLD.owner AND old_label=OLD.label AND old_slug=OLD.slug
    AND new_label=NEW.label AND new_label=NEW.slug
) BEGIN
  SELECT RAISE(ABORT,'registry_permanent');
END;

CREATE TRIGGER retain_moved_address BEFORE INSERT ON sites
WHEN EXISTS (SELECT 1 FROM site_moves WHERE old_label=NEW.label OR old_slug=NEW.slug) BEGIN
  SELECT RAISE(ABORT,'registry_permanent');
END;

CREATE TRIGGER move_site AFTER INSERT ON site_moves BEGIN
  SELECT CASE WHEN NOT EXISTS (SELECT 1 FROM settings WHERE name='STOP' AND value='1')
    THEN RAISE(ABORT,'publishing_stopped_required') END;
  SELECT CASE WHEN length(NEW.owner)<>64 OR NEW.owner GLOB '*[^0-9a-f]*'
    OR length(NEW.new_label) NOT BETWEEN 1 AND 63 OR NEW.new_label GLOB '*[^a-z0-9-]*'
    OR NEW.new_label GLOB '-*' OR NEW.new_label GLOB '*-' OR NEW.new_label='index'
    OR (NEW.new_label GLOB 'k-*' AND length(NEW.new_label)>=22 AND substr(NEW.new_label,3) NOT GLOB '*[^0-9a-f]*')
    THEN RAISE(ABORT,'move_invalid_address') END;
  SELECT CASE WHEN NOT EXISTS (
    SELECT 1 FROM sites WHERE owner=NEW.owner AND label=NEW.old_label AND slug=NEW.old_slug AND purge IS NULL
      AND substr(label,1,2)='k-' AND length(label) BETWEEN 22 AND 63
      AND (substr(label,3)=substr(owner,1,length(label)-2) OR length(label)=63 AND instr(owner,substr(label,3))>0)
      AND substr(slug,1,4)='key-' AND (length(slug) BETWEEN 16 AND 63 OR length(slug)=68)
      AND substr(slug,5)=substr(owner,1,length(slug)-4))
    THEN RAISE(ABORT,'move_source_mismatch') END;
  SELECT CASE WHEN EXISTS (
    SELECT 1 FROM sites WHERE owner<>NEW.owner AND (
      rtrim(replace(label,'-',''),'0123456789')=rtrim(replace(NEW.new_label,'-',''),'0123456789') OR
      rtrim(replace(slug,'-',''),'0123456789')=rtrim(replace(NEW.new_label,'-',''),'0123456789')))
    OR EXISTS (SELECT 1 FROM site_moves WHERE
      rtrim(replace(old_label,'-',''),'0123456789')=rtrim(replace(NEW.new_label,'-',''),'0123456789') OR
      rtrim(replace(old_slug,'-',''),'0123456789')=rtrim(replace(NEW.new_label,'-',''),'0123456789'))
    OR EXISTS (SELECT 1 FROM files WHERE label=NEW.new_label)
    OR EXISTS (SELECT 1 FROM jobs WHERE label=NEW.new_label)
    THEN RAISE(ABORT,'move_destination_taken') END;
  SELECT CASE WHEN EXISTS (SELECT 1 FROM jobs WHERE owner=NEW.owner AND label=NEW.old_label
    AND cache_pending=0 AND expires>unixepoch()) THEN RAISE(ABORT,'move_active_upload') END;

  UPDATE sites SET label=NEW.new_label,slug=NEW.new_label WHERE owner=NEW.owner;
  UPDATE files SET label=NEW.new_label WHERE label=NEW.old_label;
  UPDATE attempts SET active=(
    SELECT json_group_object(j.key,json(CASE WHEN j.value->>'label'=NEW.old_label
      THEN json_set(j.value,'$.label',NEW.new_label) ELSE j.value END))
    FROM json_each(attempts.active) j)
    WHERE owner=NEW.owner AND EXISTS (
      SELECT 1 FROM json_each(attempts.active) j WHERE j.value->>'label'=NEW.old_label);
END;

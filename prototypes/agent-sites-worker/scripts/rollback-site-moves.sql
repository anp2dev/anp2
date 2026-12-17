-- Run as one batch with deletion of the matching d1_migrations row.
CREATE TABLE site_moves_guard(ok INTEGER CHECK(ok=1));
INSERT INTO site_moves_guard SELECT NOT EXISTS(SELECT 1 FROM site_moves);
DROP TABLE site_moves_guard;

DROP TRIGGER move_site;
DROP TRIGGER retain_moved_address;
DROP TRIGGER immutable_site;
DROP TABLE site_moves;
CREATE TRIGGER immutable_site BEFORE UPDATE OF label,owner,slug ON sites BEGIN
  SELECT RAISE(ABORT,'registry_permanent');
END;

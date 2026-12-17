ALTER TABLE download_sessions ADD COLUMN request_id TEXT;
CREATE INDEX sessions_request ON download_sessions(access_tray,request_id,tray,file_idx) WHERE request_id IS NOT NULL;

-- An unsettled generation keeps its upload charge until reconciliation has
-- confirmed its absence. A successful finalize still keeps its daily charge.
DROP TRIGGER refund_write;
CREATE TRIGGER refund_write AFTER UPDATE OF state ON write_reservations
WHEN new.state='garbage' AND (new.started=0 OR new.settled=1)
  AND (old.state='pending' OR (old.started=1 AND old.settled=0)) BEGIN
  UPDATE daily_upload SET bytes=bytes-old.reserved_bytes WHERE day=old.reserved_day;
END;
CREATE TRIGGER refund_uncertain_write AFTER DELETE ON write_reservations
WHEN old.state='garbage' AND old.started=1 AND old.settled=0 BEGIN
  UPDATE daily_upload SET bytes=bytes-old.reserved_bytes WHERE day=old.reserved_day;
END;
-- Rebuild-era garbage rows already refunded their original daily upload.
UPDATE write_reservations SET reserved_day=NULL WHERE state='garbage';
DROP INDEX writes_day;
CREATE INDEX writes_day ON write_reservations(reserved_day) WHERE reserved_day IS NOT NULL;

-- Unfinished pages can restart safely from the rows that remain to scrub.
DROP TABLE prune_cursor;
CREATE TABLE prune_cursor (tray TEXT PRIMARY KEY REFERENCES trays(id));

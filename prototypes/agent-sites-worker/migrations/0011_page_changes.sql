-- One notice per committed change set, including reconciled writes. Keep
-- publication available if the notice cannot fit in the publishing budget.
CREATE TABLE page_changes (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  agent_id TEXT NOT NULL
);

CREATE TRIGGER page_change AFTER UPDATE OF revision,disabled_at ON sites
WHEN ((NEW.revision <> OLD.revision AND NEW.disabled_at IS NULL)
      OR NEW.disabled_at IS NOT OLD.disabled_at)
  AND (SELECT value FROM settings WHERE name='PAGE_CHANGES')='1'
  AND (SELECT writes FROM daily WHERE day=unixepoch()/86400) <= 70996
BEGIN
  INSERT INTO page_changes(agent_id) VALUES(NEW.owner);
  UPDATE daily SET writes=writes+4 WHERE day=unixepoch()/86400;
END;

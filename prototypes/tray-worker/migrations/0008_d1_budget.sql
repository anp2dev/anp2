-- Scale the 90,000-unit allowance to 19,400, keeping the lane proportions.
DROP TRIGGER d1_admission_cap_insert;
DROP TRIGGER d1_admission_cap_update;
CREATE TRIGGER d1_admission_cap_insert BEFORE INSERT ON d1_budget
WHEN NEW.writes>11640 BEGIN SELECT RAISE(ABORT,'tray_d1_budget'); END;
CREATE TRIGGER d1_admission_cap_update BEFORE UPDATE ON d1_budget
WHEN NEW.writes>11640 BEGIN SELECT RAISE(ABORT,'tray_d1_budget'); END;

CREATE TABLE reserved_d1_new (
  day INTEGER NOT NULL,
  lane TEXT NOT NULL,
  writes INTEGER NOT NULL CONSTRAINT d1_lane_budget CHECK (
    writes <= CASE lane WHEN 'continuation' THEN 2587 WHEN 'terminal' THEN 1293
      WHEN 'cleanup' THEN 3363 WHEN 'tombstone' THEN 517 ELSE 0 END
  ),
  PRIMARY KEY(day,lane)
);
-- A lane already over its new cap stays exhausted for that UTC day.
INSERT INTO reserved_d1_new(day,lane,writes)
SELECT day,lane,min(writes,CASE lane WHEN 'continuation' THEN 2587 WHEN 'terminal' THEN 1293
  WHEN 'cleanup' THEN 3363 WHEN 'tombstone' THEN 517 ELSE 0 END)
FROM reserved_d1;
DROP TABLE reserved_d1;
ALTER TABLE reserved_d1_new RENAME TO reserved_d1;

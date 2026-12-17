-- Reserve at most 25 units for each of the day's 96 publication slots.
-- Keep the combined scheduled allowance at 18,000 units per UTC day.
CREATE TABLE reserved_d1_v5 (
  day INTEGER NOT NULL,
  lane TEXT NOT NULL,
  writes INTEGER NOT NULL CONSTRAINT d1_lane_budget CHECK (
    writes <= CASE lane WHEN 'continuation' THEN 12000 WHEN 'terminal' THEN 6000
      WHEN 'cleanup' THEN 15600 WHEN 'tombstone' THEN 2400 ELSE 0 END
  ),
  PRIMARY KEY(day,lane)
);
-- Carry forward today's usage, assigning excess above the new cleanup cap
-- to publication so the migration cannot replenish the day's allowance.
INSERT INTO reserved_d1_v5 SELECT day,lane,CASE WHEN lane='cleanup' THEN min(writes,15600) ELSE writes END FROM reserved_d1;
INSERT INTO reserved_d1_v5 SELECT day,'tombstone',writes-15600 FROM reserved_d1 WHERE lane='cleanup' AND writes>15600;
DROP TABLE reserved_d1;
ALTER TABLE reserved_d1_v5 RENAME TO reserved_d1;

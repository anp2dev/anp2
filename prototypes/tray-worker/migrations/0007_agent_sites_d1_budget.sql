-- The four existing reserved lanes total 36,000 estimated writes/day.
DROP TRIGGER d1_admission_cap_insert;
DROP TRIGGER d1_admission_cap_update;
CREATE TRIGGER d1_admission_cap_insert BEFORE INSERT ON d1_budget
WHEN NEW.writes>54000 BEGIN SELECT RAISE(ABORT,'tray_d1_budget'); END;
CREATE TRIGGER d1_admission_cap_update BEFORE UPDATE ON d1_budget
WHEN NEW.writes>54000 BEGIN SELECT RAISE(ABORT,'tray_d1_budget'); END;

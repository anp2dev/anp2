CREATE TRIGGER admit_pilot BEFORE INSERT ON pending
WHEN EXISTS (
  SELECT 1 FROM settings WHERE name='PILOT_OWNERS'
    AND instr(',' || value || ',', ',' || NEW.owner || ',')=0
)
BEGIN
  SELECT RAISE(ABORT,'pilot_owner_required');
END;

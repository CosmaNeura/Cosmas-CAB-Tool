-- Restoring 018 would let one shared number place a reply on several chases.
-- Roll back application code only; correct a defect here with a forward rung.
BEGIN;
DO $$ BEGIN RAISE EXCEPTION 'retain single-route SMS attribution; roll back application code without restoring 018 review rules'; END $$;
COMMIT;

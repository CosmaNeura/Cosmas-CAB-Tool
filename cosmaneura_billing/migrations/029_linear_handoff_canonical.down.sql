-- Output is identical to 019; restoring the quadratic body would only reopen
-- lock-held stalls. Keep the linear function and all digests unchanged.
BEGIN;
SELECT 1;
COMMIT;

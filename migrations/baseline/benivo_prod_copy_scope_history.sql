-- Copy benivo.scope_history -> benivo_prod.scope_history (one-time, at cutover).
--
-- NOT YET EXECUTED. Run only with explicit approval, AFTER
-- benivo_prod_baseline.sql and BEFORE the first Production sync.
--
-- Why: scope_history records when each application_eid FIRST entered the
-- Mobility posting scope -- a Jobvite fact, not a UAT/Benivo one. Without
-- it, every candidate currently in scope looks newly eligible relative to
-- BENIVO_GO_LIVE_AT and the whole backlog would be auto-posted to
-- Production. Only scope_history is copied: candidates/post_log stay empty
-- (no UAT statuses, case IDs or post history reach Production).
--
-- Copies the rows exactly (first_seen_in_scope_at preserved). Aborts and
-- rolls back if benivo_prod is not freshly provisioned or counts differ.

\set ON_ERROR_STOP on

BEGIN;

LOCK TABLE benivo.scope_history IN SHARE MODE;  -- consistent snapshot; blocks concurrent UAT sync inserts briefly

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM benivo_prod.scope_history) THEN
        RAISE EXCEPTION 'benivo_prod.scope_history is not empty -- refusing to copy.';
    END IF;
    IF EXISTS (SELECT 1 FROM benivo_prod.candidates) OR EXISTS (SELECT 1 FROM benivo_prod.post_log) THEN
        RAISE EXCEPTION 'benivo_prod.candidates/post_log are not empty -- copy must precede the first Production run.';
    END IF;
END $$;

INSERT INTO benivo_prod.scope_history (application_eid, candidate_eid, first_seen_in_scope_at)
SELECT application_eid, candidate_eid, first_seen_in_scope_at
FROM benivo.scope_history;

DO $$
DECLARE
    uat_rows bigint := (SELECT count(*) FROM benivo.scope_history);
    prod_rows bigint := (SELECT count(*) FROM benivo_prod.scope_history);
BEGIN
    IF uat_rows <> prod_rows THEN
        RAISE EXCEPTION 'scope_history copy mismatch: benivo=% benivo_prod=%', uat_rows, prod_rows;
    END IF;
    RAISE NOTICE 'scope_history copied: % rows', prod_rows;
END $$;

COMMIT;

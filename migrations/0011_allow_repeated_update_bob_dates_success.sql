-- Allow repeated successful UPDATE_BOB_DATES audit rows per application,
-- while keeping every other action one-shot exactly as before.
--
-- Why: HiBob-driven Case date PATCHes (action='UPDATE_BOB_DATES', see
-- app/services/bob_reconciliation_service.py) can legitimately succeed
-- many times for the same application -- e.g. Start updated in 2026-10,
-- Start changed again after a relocation in 2027-01, Last Working Day
-- added in 2027-09 -- and each one must be its own SUCCESS audit row
-- (the last-known-sent-state replay depends on that history). Under the
-- current index (migrations/0006) a second UPDATE_BOB_DATES/SUCCESS for
-- the same application_eid would violate uniqueness.
--
-- Current definition, confirmed live (pg_indexes, 2026-10-23, read-only):
--   CREATE UNIQUE INDEX ux_benivo_post_terminal_application_action
--     ON benivo.post_log (application_eid, action)
--     WHERE status IN ('SUCCESS', 'ALREADY_EXISTS')
--
-- One-shot actions that depend on it today (and keep the exact same
-- protection after this migration):
--   CREATE_USER -- at most one SUCCESS/ALREADY_EXISTS per application:
--                  the posting idempotency guarantee
--                  (get_terminal_post_log_application_eids(),
--                  get_ready_candidates(), and the reconciliation cohort's
--                  "no fan-out" assumption).
--   UPDATE_CASE -- the single follow-up Case PATCH written in the same
--                  transaction as a successful CREATE_USER.
--
-- Deliberately an EXCLUSION of UPDATE_BOB_DATES rather than a whitelist of
-- CREATE_USER/UPDATE_CASE: any action added in future stays one-shot
-- (protected) by default unless it is consciously excluded here too.
--
-- Pre-flight (read-only, 2026-10-23): 0 duplicate (application_eid, action)
-- pairs among SUCCESS/ALREADY_EXISTS rows; no UPDATE_BOB_DATES rows exist.
-- The new predicate is strictly narrower than the old one, so every row
-- that satisfied the old index satisfies the new one: CREATE INDEX cannot
-- fail on existing data. scripts/migrate.py runs this file in ONE
-- transaction, so the old index is never missing to other sessions.
--
-- Deployment order: apply this migration BEFORE enabling
-- HIBOB_RECONCILIATION_WRITE_ENABLED. (The code itself is safe to deploy
-- first -- writes default to off -- but without this migration the SECOND
-- successful UPDATE_BOB_DATES for an application would fail its audit
-- insert after Benivo was already patched.)
--
-- Rollback (manual; this repo's migrations are forward-only). Only valid
-- while no application has more than one UPDATE_BOB_DATES/SUCCESS row:
--   SELECT application_eid, COUNT(*) FROM benivo.post_log
--   WHERE action = 'UPDATE_BOB_DATES' AND status = 'SUCCESS'
--   GROUP BY application_eid HAVING COUNT(*) > 1;   -- must return 0 rows
--   DROP INDEX IF EXISTS benivo.ux_benivo_post_terminal_application_action;
--   CREATE UNIQUE INDEX ux_benivo_post_terminal_application_action
--       ON benivo.post_log (application_eid, action)
--       WHERE status IN ('SUCCESS', 'ALREADY_EXISTS');

DROP INDEX IF EXISTS benivo.ux_benivo_post_terminal_application_action;

CREATE UNIQUE INDEX IF NOT EXISTS ux_benivo_post_terminal_application_action
    ON benivo.post_log (application_eid, action)
    WHERE status IN ('SUCCESS', 'ALREADY_EXISTS')
      AND action <> 'UPDATE_BOB_DATES';

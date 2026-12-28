# Pre-Go-Live Backlog Reconciliation

Status: **PROPOSAL -- the apply step requires explicit approval.** The lookup
step is read-only and may be run at any time.

## Why

Candidates already in scope before the Production go-live
(`BENIVO_GO_LIVE_AT`, 2026-12-18T16:16:27Z) are never posted by the
schedule. As of the 2026-12-28 report, 50 such candidates are still
`READY_TO_POST`. Some may already have a Benivo profile created manually by
Mobility; others may still need one. They are no longer listed on Ready To
Post / Payload Preview (only on Go-Live Status), but they need a decision.

## Step 1 -- read-only lookup (no approval needed)

On the Production VM, inside the Production checkout with its `.env`:

```bash
python scripts/reconcile_historical_candidates.py --confirm-read-only-lookups --limit 3   # canary
python scripts/reconcile_historical_candidates.py --confirm-read-only-lookups              # full backlog
```

- Selects the backlog with `candidate_repository.get_pre_go_live_backlog_for_lookup()`:
  `READY_TO_POST`, relocation Yes, live Jobvite workflow still "Mobility in
  process", no `SUCCESS`/`ALREADY_EXISTS` Create User row, and first seen in
  scope before go-live **or** with no `scope_history` row.
- Calls only the Benivo user lookup (`find_user_by_email`, the same
  fail-closed duplicate check posting uses). No Create User, no Case PATCH,
  no database write.
- Classification: `FOUND` (exact email match; Benivo user id and first
  assignment id recorded), `NOT_FOUND` (unambiguous "no user"),
  `LOOKUP_FAILED` (anything else -- never treated as not found; re-run later).
- Exit code 1 if any lookup failed.

Outputs (in `REPORT_FOLDER`, or `--output-dir`):

| File | Content |
|---|---|
| `historical_reconciliation_<ts>.csv` | one row per candidate, email masked |
| `historical_reconciliation_<ts>_summary.json` | counts, schema, go-live |
| `historical_reconciliation_<ts>_proposed_apply.sql` | proposed SQL for FOUND rows, ends in `ROLLBACK` |

## Step 2 -- business review

Share the CSV with Mobility. For each row:

- **FOUND**: confirm the matched Benivo user is the same person (the match
  is by exact email only).
- **NOT_FOUND**: decide whether the candidate should be created. If yes, use
  the existing explicit, reviewed mechanism (`BENIVO_APPROVED_BATCH_FILE`,
  see `approved_batch_service.py`) -- never by moving the go-live cutoff.
  If no, leave them as backlog.
- **LOOKUP_FAILED**: re-run Step 1.

## Step 3 -- proposed apply for FOUND rows (requires approval)

The generated SQL, per approved FOUND candidate, in one transaction:

1. Inserts one `post_log` row: `action = CREATE_USER`,
   `status = ALREADY_EXISTS`, the matched Benivo user/assignment ids, run id
   `historical-reconciliation-<ts>`, `response_payload` = reconciliation
   evidence, `error_message` = an explanatory note. **Never `SUCCESS`**:
   `SUCCESS` means this automation created the profile. `ALREADY_EXISTS` is
   exactly what posting records itself when its duplicate check finds a
   profile, and it is terminal (the candidate can never be Create-User'd
   again).
2. Updates the candidate to `POSTED` with those ids -- the existing
   `ALREADY_EXISTS -> POSTED` mapping (`POST_LOG_STATUS_TO_CANDIDATE_STATUS`).

Each statement is a no-op unless the candidate is still `READY_TO_POST` with
no terminal Create User row; emails are copied from `candidates` inside the
database, never embedded in the file. No candidate or audit row is deleted.

To apply after approval (Production DB, as the application user):

```bash
# 1. remove the lines of any FOUND candidate Mobility did not confirm
# 2. dry rehearsal -- the file ends in ROLLBACK, nothing is kept:
psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f historical_reconciliation_<ts>_proposed_apply.sql
# 3. only then change the final ROLLBACK to COMMIT and run it again
```

Verify afterwards:

```sql
SET search_path = benivo_prod;
SELECT status, COUNT(*) FROM post_log
WHERE run_id = 'historical-reconciliation-<ts>' GROUP BY status;       -- only ALREADY_EXISTS
SELECT benivo_status, COUNT(*) FROM candidates
WHERE application_eid IN (<approved eids>) GROUP BY benivo_status;     -- POSTED
```

Rollback (if needed, approval required): the rows are identifiable by
`run_id`; reverting means deleting those `post_log` rows and restoring
`READY_TO_POST` -- a destructive audit change, so it must be approved
separately.

## Consequences to confirm with Mobility before applying

- HiBob date / Employee ID reconciliation and Recruiter/Agency enrichment
  only cover cases with a `CREATE_USER/SUCCESS` row (cases this automation
  created). Manually created profiles recorded as `ALREADY_EXISTS` are
  **not** enrolled in those automatic updates -- unchanged from how posting
  already treats `ALREADY_EXISTS`.
- The match is by email only; a manually created profile under a different
  email is reported as `NOT_FOUND`.

# Benivo Automation - Phase 1 Architecture

## Objective

Automate the creation of relocation candidates in Benivo using candidate data stored in PostgreSQL.

Phase 1 does NOT include the Serbia Excel file.

---

## High-Level Flow

Jobvite
    ↓
Jobvite ETL
    ↓
PostgreSQL
    ↓
benivo.candidates
    ↓
Benivo Automation
    ↓
Benivo API
    ↓
benivo.post_log
    ↓
Execution Report (Excel)

---

## PostgreSQL Tables

### benivo.candidates

Stores all relocation candidates eligible for Benivo.

Main fields:

- application_eid
- candidate_eid
- first_name
- last_name
- email
- phone_number
- workplace
- population
- host_country
- host_city
- start_date
- host_legal_entity
- host_business_unit
- is_relocation_required
- benivo_status

### benivo.post_log

Stores every execution against Benivo.

Includes:

- run_id
- application_eid
- status
- benivo_user_id
- response_code
- error_message
- processed_at

---

## Candidate Selection Rules

A candidate is eligible only if:

- benivo_status = READY_TO_POST
- is_relocation_required = Yes
- No previous SUCCESS exists in benivo.post_log

---

## Benivo Mapping

Jobvite → Benivo

- first_name → firstName
- last_name → lastName
- email → email
- start_date → startDateOfAssignment
- VIP custom field → policy
- workplace / host_country / host_city → officeId
- home_country → homeCountry (create-user, confirmed 2026-08-10)
- job_title → hostJobRole (Case PATCH only, confirmed 2026-08-10; omitted when blank, never null — Mobility 2026-12)
- home_country → homeLocation.country (Case PATCH only, confirmed 2026-08-10)

Policy rules:

- VIP → "VIP"
- Null / empty / No → "Basic"

OfficeId will be resolved using Benivo refdata.

---

## Synchronization

Candidate data must remain current.

The synchronization process updates benivo.candidates every 3 hours.

Preferred implementation:

cron
    ↓
Jobvite Sync
    ↓
PostgreSQL

---

## Reports

Each execution generates:

- Summary
- Success
- Failed
- Skipped

---

## Host Country (office-derived) & Case API status

Confirmed 2026-08-06 by official email from Benivo (full office catalogue:
display name + PublicId):

- `hostCountry` is derived **exclusively** from the resolved Benivo office
  (`office_resolution_service.OFFICE_NAME_TO_HOST_COUNTRY`, keyed on the
  confirmed officeName catalogue) -- never inferred from the candidate's own
  address/location fields.
- `officeId` (as already sent in the `create-user` payload) is the confirmed
  Benivo **PublicId**, not a guessed or internal-only identifier.

Confirmed 2026-08-10 by official email from Gina (Benivo) -- Case API
integration is **implemented**:

- `assignmentId` returned by `create-user` **is** the `caseId` required by
  `PATCH https://externalapi.uat.benivo.com/clients/v1/Case`.
- Job Title (`candidates.job_title`, synced from Jobvite) maps to
  `hostJobRole` on the Case PATCH payload. Mobility (2026-12): Benivo may
  create new Job Title options from it; a missing/blank title (and an
  unresolved home country) is omitted, never sent as null, because Case
  updates are partial and null clears the Benivo value.
- `create-user` now populates `homeCountry` from `candidates.home_country`
  (already synced from Jobvite's `candidate_home_country` custom field).
- The Case PATCH populates `homeLocation.country`, also from
  `candidates.home_country`.
- Only these confirmed fields are sent on the Case PATCH (`caseId`,
  `hostJobRole`, `homeLocation.country`) -- no other Case field has been
  confirmed, so none is guessed.
- Confirmed 2026-08-19 by Gina after a real UAT PATCH returned error 999:
  the endpoint requires a `findBy`/`data` envelope, not a flat body --
  `{"findBy": {"caseId": ...}, "data": {"hostJobRole": ..., "homeLocation":
  {"country": ...}}}`. A flat `{"caseId": ..., "hostJobRole": ..., ...}`
  body is what caused the 999.
- Confirmed 2026-08-21 by a real Benivo UAT PATCH: `homeLocation.country`
  must be a 2-character ISO 3166-1 alpha-2 code (e.g. `"RS"`), not the full
  country name -- a full name causes error 4422. See
  `app/services/country_code_service.py` (`resolve_iso2()`), used ONLY for
  this field. `create-user`'s `homeCountry` has no evidence of the same
  requirement and is deliberately left sending the full name as-is.
- The Case PATCH is called immediately after a **successful** create-user
  (see `posting_service.post_single_candidate()`), never for
  `already_exists` or `failed` outcomes.
- The Case PATCH is best-effort and independently audited: a failure is
  recorded as its own `benivo.post_log` row (`action = 'UPDATE_CASE'`,
  see `migrations/0006`) and never changes the candidate's `POSTED` status
  set by a successful create-user.

---

## Benivo API endpoint configuration (UAT vs Production)

Confirmed 2026-08-21: every Benivo HTTP endpoint is environment-driven --
`app/clients/benivo_client.py` never hardcodes a URL, it reads
`config.BENIVO_TOKEN_URL` / `BENIVO_REFDATA_URL` / `BENIVO_CREATE_USER_URL` /
`BENIVO_USER_LOOKUP_URL` / `BENIVO_CASE_URL` exclusively. These five are
`REQUIRED_SETTINGS` in `app/config.py`, so `config.validate()` fails fast
and clearly at startup (used by `app/main.py` and every `scripts/*.py`
entrypoint) if any is missing -- see `.env.example` for the current
confirmed UAT values.

**Switching the whole app from UAT to Production is meant to be ONLY a
`.env` change** (these five URLs plus `BENIVO_CLIENT_ID`/`BENIVO_CLIENT_SECRET`)
-- no Python source code should need to change.

Production endpoint values are **not yet confirmed** as of 2026-08-21. Do
not guess them -- get them confirmed by Benivo (their GitBook, once
available, or a direct confirmation email the same way the UAT endpoints
were confirmed) before ever setting them in a production `.env`.

---

## Go-Live design: excluding the pre-existing backlog from automatic posting

Business requirement (2026-08-21): when Production goes live, the existing
`READY_TO_POST` backlog must **not** be automatically posted. Only
candidates the automation detects entering the Benivo posting scope
**after** go-live should be auto-posted. "New" is defined strictly as
"first time this automation ever saw the application inside scope"
(`workflow_state = 'Mobility in process'` + a recognized
`is_relocation_required` value) -- explicitly **not** the Jobvite
application/candidate creation date, since candidates can apply months
before entering Mobility. The design must also survive a candidate leaving
Mobility and re-entering later.

**Why not a column on `benivo.candidates`:** originally, `synchronization_
service._DELETE_OUT_OF_SCOPE_SQL` permanently deleted a candidate's row the
moment they left scope. A `first_seen_at` column on that row would have
been lost the instant the candidate left and re-entered, incorrectly making
a pre-existing candidate look brand new. **Corrected 2026-09-08:**
out-of-scope candidates are no longer deleted at all -- `synchronization_
service._MARK_OUT_OF_SCOPE_SQL` now transitions the row to
`NO_LONGER_ELIGIBLE` in place instead (see that module and
`app/models/domain.py`). `benivo.scope_history` remains necessary anyway:
it is the only reliable `first_seen_in_scope_at` record for any candidate
whose row WAS deleted-and-reinserted under the old (pre-2026-09-08)
behavior, and it stays immune to any future regression of this kind by
design (see migrations/0008's trigger).

**Design: a separate, append-only `benivo.scope_history` table**
(`migrations/0008_add_scope_history_table.sql`, not yet applied):

```sql
CREATE TABLE benivo.scope_history (
    application_eid TEXT PRIMARY KEY,
    candidate_eid TEXT,
    first_seen_in_scope_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
```

- `synchronization_service.sync_candidates()` inserts into this table with
  `ON CONFLICT (application_eid) DO NOTHING`, using the exact same scope
  predicate as its own upsert/delete SQL, in the same transaction, before
  the out-of-scope delete runs. An application_eid gets exactly one
  `first_seen_in_scope_at`, ever -- durable across any number of scope
  exits/re-entries.
- `candidate_repository.get_ready_candidates()` gates automatic selection:
  when `config.go_live_at()` is set, a candidate is only auto-selected if
  `scope_history.first_seen_in_scope_at >= go_live_at`. A candidate with no
  `scope_history` row at all is conservatively excluded (never auto-posted
  on unproven "new" status). **`benivo_status` is completely untouched by
  this** -- a backlog candidate stays visibly `READY_TO_POST` everywhere
  (DB, reports, UAT override), just excluded from automatic selection.
  While `BENIVO_GO_LIVE_AT` is unset, this adds no filtering at all
  (today's exact behavior).

**Baseline procedure required before enabling production go-live** (see
`scripts/backfill_scope_history.py`), in order:

1. Apply `migrations/0008_add_scope_history_table.sql`.
2. Run `python scripts/backfill_scope_history.py --check`, review the
   counts, then `--apply`. This inserts one row per application_eid known
   from `benivo.candidates` (current backlog) **UNION** `benivo.post_log`
   (every application_eid ever attempted, including ones whose
   `candidates` row has since been deleted after leaving scope), with
   `first_seen_in_scope_at = NOW()` -- guaranteed before go-live since the
   cutover isn't enabled yet. Safe to re-run (`ON CONFLICT DO NOTHING`).
   **Known limitation:** a candidate who fully entered and left scope
   before ever being posted and before this backfill ran has no trace in
   either source table and cannot be backfilled; run this as close to the
   actual cutover as practical to minimize that window.
3. Only then deploy the code that reads/writes `scope_history`
   (`synchronization_service.py`, `candidate_repository.py`,
   `reporting_service.py`) -- deploying it before step 1 makes
   `sync_candidates()` fail on every run (INSERT into a table that doesn't
   exist yet).
4. Only then set `BENIVO_GO_LIVE_AT` (ISO 8601, e.g.
   `2026-09-01T00:00:00Z`) to actually activate the gate.

**Reporting:** the "Go-Live Status" sheet and the Executive Summary's
"Go-Live Readiness" section (see `app/services/reporting_service.py`)
classify every in-scope candidate into one of four mutually exclusive,
report-only categories (never written back to `benivo_status`):
`Pre-Go-Live Backlog`, `Newly Eligible`, `Automatically Eligible` (exactly
who `get_ready_candidates()` will pick up next run), `Already Posted`.

---

## HiBob Date Reconciliation (gated, audited writes -- 2026-10-23)

Requirement (Mihai): HR creates the HiBob profile a few hours after the
Benivo case. The Bob dates should flow into the existing Benivo assignment,
and later Bob changes should follow. Benivo creation must never depend on
HiBob. Confirmed rules (2026-10-20, Start Date semantics Stefania 2026-10-23):

- **Bob is the desired source** of the Benivo Case dates.
- **Start Date** = the LATEST valid HiBob `work.startDate`
  (`raw_work_startdate`) among the identified person's rows, sent as
  `startDateOfAssignment`. `work.startDate` moves on a relocation/transfer;
  `work.originalStartDate` is never used. An old Start Date for a new
  Mobility case is valid (pt6vwzwE: Bob 2025-02-03, case 2026-10) -- no
  comparison with the case creation date.
- **End Date** = HiBob "Last Working Day" (`raw_employee_lastdayofwork`) of
  that SAME selected row, sent as `endDateOfAssignment` only when present.
  A null Bob End **never clears** Benivo: the field is omitted.
- No historical backfill. The feature is prospective for Production.

**Benivo case:** the one this automation created. `PATCH /clients/v1/Case`
`findBy.caseId` = the `benivo_assignment_id` stored on the CREATE_USER/SUCCESS
`post_log` row (Benivo: assignmentId == caseId). It is never rediscovered
via a lookup. Contract confirmed by Benivo Integration: `YYYY-MM-DD`,
partial update (omitted = unchanged), `endDateOfAssignment: null` clears,
`startDateOfAssignment: null` -> HTTP 400, success -> HTTP 204, fields must
be enabled in the Benivo case form. Sent through the existing
`benivo_client.update_case()` (any 2xx without `hasError` = success).

**Live Benivo is NOT read.** `/v3/api/user/userassignment` returns
`user: null` for cases this automation created (UAT 605485/605486), in every
body shape. The comparison target is therefore the **last-known-sent state**
-- see below. **Accepted limitation:** a manual edit made directly in Benivo
is not observable; it is overwritten only when Bob itself changes again
(Bob is the source of truth).

**Activation boundary:** `HIBOB_RECONCILIATION_GO_LIVE_AT` (ISO 8601 with
timezone, unset by default = step not run at all). The cohort is
`benivo.post_log` `CREATE_USER`/`SUCCESS` rows with `posted_at >=` that
timestamp, joined to their `POSTED` candidate (`ALREADY_EXISTS` is
excluded). Historical cases are never selected. caseId and match email come
from that CREATE_USER row. `POSTED` is never changed by sync
(`_MARK_OUT_OF_SCOPE_SQL`), so a Jobvite workflow move never drops a case.
There is no stop rule yet: cases stay in scope until a confirmed Benivo
"closed assignment" status exists.

**HiBob source** -- `hibob_etl.employees` (same Postgres, refreshed by the
separate HiBob ETL 3x/day). No HiBob API call is made. Columns, confirmed
against the HiBob field catalogue (`heinons+master hibob/output/
hibob_fields_live_20260722.json`) and real data:

| Purpose | Column | HiBob field | Format |
|---|---|---|---|
| match key 1 | `raw_root_email` | `root.email` | exact, trimmed, case-insensitive -- never names |
| match key 2 (fallback) | `raw_home_privateemail` | `home.privateEmail` ("Personal email") | exact, trimmed, case-insensitive; NOT unique (2026-10-23: 18 values shared by 2 profiles each) |
| stable id | `hibob_root_id` | `root.id` | unique |
| Start Date | `raw_work_startdate` | `work.startDate` ("Start date", type date) | `YYYY-MM-DD`. Moves on a relocation/transfer (confirmed by Stefania); `work.originalStartDate` keeps the first company start and is never used |
| End Date | `raw_employee_lastdayofwork` | `employee.lastDayOfWork` ("Last day of work", type date) | `YYYY-MM-DD` (100% ISO; `hr_*` twin is the same date as `DD/MM/YYYY`; distinct from `internal.terminationDate`) |

Employee/lifecycle status is not read and never gates anything.

**Freshness:** the ETL upserts every profile HiBob returns but never
deletes profiles HiBob stops returning (2026-10-20: 23,821 current rows +
932 stale). Only rows with `updated_at >=` the latest SUCCESSFUL
`hibob_etl.etl_run_history` run for `hibob_etl.employees` take part in
selection. Stale rows are counted in diagnostics. If no successful run is
recorded, the step fails closed (`BOB_SOURCE_UNAVAILABLE`).

**Bob identity** (`resolve_bob_identity()`). People created in Jobvite/Benivo
with a personal email often have a corporate HiBob root email, so private
email is a fallback. Decisions use CURRENT rows only and DISTINCT
`hibob_root_id`:
1. root email -> exactly one profile: `bob_match_key = ROOT_EMAIL`, unless
   the same email is the private email of a DIFFERENT current profile ->
   `MATCH_AMBIGUOUS` (`error_reason = CROSS_KEY_CONFLICT`). More than one
   root profile -> `MATCH_AMBIGUOUS` (`MULTIPLE_ROOT_PROFILES`).
2. only when root has zero matches: private email -> exactly one profile:
   `PRIVATE_EMAIL`; more than one -> `MATCH_AMBIGUOUS`
   (`MULTIPLE_PRIVATE_PROFILES`).
3. neither -> `BOB_PROFILE_NOT_FOUND`.

Several rows of the SAME profile are not identity ambiguity -- the
selection below handles them. No names, no fuzzy matching, no generated
corporate addresses. A Start Date older than the Benivo case is valid (an
existing employee can enter Mobility later -- Mihai, e.g. pt6vwzwE). Cohort
impact 2026-10-23 (39 cases from 2026-09-09): root only 28 matched -> root +
private 33, 0 ambiguous, 6 not found.

**Bob record selection** (`select_bob_record()`, over the identified key's
rows), deterministic:
1. blank email -> `MATCH_KEY_MISSING`; no current rows -> `BOB_PROFILE_NOT_FOUND`.
2. rows with a valid Start Date compete. Blank/malformed ones are counted
   but never selected. None valid -> `BOB_START_DATE_INVALID` (any
   malformed) else `BOB_START_DATE_MISSING`.
3. the latest valid Start Date wins. Rows tied on it must agree on Last
   Working Day (same date, both null, or the identical raw value),
   otherwise `MATCH_AMBIGUOUS`.
4. equivalent tied rows give the same outcome whichever is chosen. The
   smallest `hibob_root_id` is reported, so the choice never depends on
   database row order.

**Last-known-sent state** (`reconstruct_last_sent_state()`), rebuilt each
run from our own audit trail (`reconciliation_repository.
get_successful_date_history()`): the case's `post_log` rows with
`status = 'SUCCESS'` and action `CREATE_USER` or `UPDATE_BOB_DATES`,
replayed in `posted_at` order (`id` breaks ties; `created_at` is not used).
- Base: the CREATE_USER `request_payload.startDateOfAssignment` (top level,
  `YYYY-MM-DD` in all 128 real rows; a legacy midnight timestamp is read as
  its literal calendar date). CREATE_USER never sends an End Date, so the
  initial End is "none sent".
- Each UPDATE_BOB_DATES `request_payload.data` replaces only the fields it
  carried; omitted fields keep their previous value.
- FAILED (or any non-SUCCESS) rows and UPDATE_CASE rows never change it.
- No successful CREATE_USER row, or an unparseable sent date ->
  `LAST_SENT_STATE_INVALID` (fail closed, nothing sent).

**Comparison** (Bob vs last sent, literal calendar dates):
- Start: `SAME` / `DIFFERENT`.
- End: Bob present -> `SAME` / `DIFFERENT` (none sent yet = `DIFFERENT`).
  Bob null -> `SAME` if no End was ever sent, else `NO_BOB_END_DATE` (no
  update, never a clear). A malformed Bob Last Working Day ->
  `BOB_END_DATE_INVALID` (whole case blocked).
- Result: `BOTH_UPDATE_REQUIRED` / `START_UPDATE_REQUIRED` /
  `END_UPDATE_REQUIRED` / `NO_CHANGE`, or a fail-closed code.
- The PATCH carries ONLY the `DIFFERENT` fields
  (`build_bob_dates_patch_payload()`), e.g.
  `{"findBy": {"caseId": 123}, "data": {"startDateOfAssignment": "2026-11-01"}}`.

**Write gates.** A real PATCH needs ALL FIVE:
1. `HIBOB_RECONCILIATION_GO_LIVE_AT` set;
2. the case in the prospective cohort (authoritative -- nothing widens it);
3. `HIBOB_RECONCILIATION_WRITE_ENABLED=true` (default false; only
   `true`/`1`/`yes`);
4. `BENIVO_DRY_RUN=false` -- not enough alone, because candidate posting
   already runs with it false;
5. the `application_eid` authorized by
   `HIBOB_RECONCILIATION_WRITE_APPLICATION_EIDS`: comma-separated exact ids
   (trimmed, case-sensitive). **Unset, empty or whitespace = NO case
   authorized** (never "all"). The exact token `ALL` (alone or among ids)
   authorizes every otherwise-eligible case -- the explicit full-rollout
   switch. An allowlisted id outside the cohort is never written; it is
   logged and shown in the summary ("Allowlisted But Not In Cohort").

With any gate closed the WHOLE cohort is still evaluated and reported with
what WOULD be sent (`patch_fields`, `write_attempted = false`):
`write_status` `DISABLED` (gate 3), `DRY_RUN` (gate 4) or `NOT_ALLOWLISTED`
(gates 3+4 open, gate 5 not). The allowlist is reconciliation-only:
`BENIVO_MAX_CANDIDATES`, `BENIVO_UAT_APPLICATION_EID` and the approved
batch file stay posting-only and are not read here.

**Comparison vs execution** are separate fields: `result` (above) and
`write_status`: `NOT_REQUIRED` (no change), `BLOCKED` (fail-closed result),
`DISABLED`, `DRY_RUN`, `NOT_ALLOWLISTED`, `SUCCESS`, `FAILED`,
`AUDIT_FAILED`; `write_attempted` is true only once a PATCH request was
issued. So the report reads e.g. "START_UPDATE_REQUIRED, write enabled,
NOT_ALLOWLISTED" or "BOTH_UPDATE_REQUIRED, PATCH SUCCESS".

**`python -m app.main reconcile`** runs ONLY this step, through the same
service and the same five gates: no sync, classify or candidate posting,
and no Power Automate delivery. It logs a summary (`Reconcile summary:` --
cohort evaluated, result counts, writes disabled / dry run / not
allowlisted / attempted / succeeded / failed) and writes a local
`benivo_reconciliation_report_<UTC>.xlsx` (Executive Summary + "Bob Date
Reconciliation"). Exit code 1 if the step did not complete. `app.main run`
still includes the reconciliation exactly as before.

**First UAT canary (operational guidance, not code):** apply
`migrations/0011`; observe with `HIBOB_RECONCILIATION_WRITE_ENABLED=false`
and the allowlist empty; re-check the candidate's proposed PATCH right
before; then set the allowlist to ONE simple Start-only case (planned:
`pfKv6zwE`, last sent 2026-11-02 -> Bob 2026-11-23; alternative `pGvMnzwo`)
and `HIBOB_RECONCILIATION_WRITE_ENABLED=true`, and run `reconcile` between
two timer runs (the timer's `run` applies the same gates). Validate in the
Benivo UI plus the `UPDATE_BOB_DATES`/`SUCCESS`/204 audit row, and a second
`reconcile` showing `NO_CHANGE`; then switch writes off again. **Do not use
p2vYmzwV, p8rYmzwX, pWDYmzwX or pPfYmzws for the first canary:** they would
currently receive End Date 2026-10-22 (in the past), pending business
confirmation. That is a business review, not a code rule.

**Audit: `UPDATE_BOB_DATES`.** Each real PATCH attempt appends ONE
`benivo.post_log` row (append-only, like CREATE_USER/UPDATE_CASE; no PENDING
row): `run_id`, `application_eid`, `candidate_eid`, `email`,
`benivo_user_id`, `benivo_assignment_id` (= caseId), the exact
`request_payload`, Benivo's `response_payload`, `error_message`,
`http_status_code`, `posted_at`. `status` = `SUCCESS` only for a Benivo 2xx;
`FAILED` for an error, a non-2xx, or a transport exception (outcome
unknown). Only SUCCESS advances the last-known-sent state. If Benivo accepted
the PATCH but the SUCCESS row cannot be written, the case is `AUDIT_FAILED`
and a CRITICAL log is emitted. The state does not advance, so the next run
re-sends the same idempotent PATCH -- a duplicate PATCH is acceptable; a
falsely advanced state is not. Many successful UPDATE_BOB_DATES rows per
application are expected (e.g. Start in 2026-10, a relocation in 2027-01, a
Last Working Day in 2027-09). `migrations/0011` therefore excludes this
action from `ux_benivo_post_terminal_application_action`. CREATE_USER,
UPDATE_CASE and any future action keep the one-shot protection (an
exclusion, not a whitelist). **Apply 0011 before enabling writes.**

**Failure isolation:** each case is evaluated in its own `try`, and each
PATCH + audit in its own `try`. A 400/403/500, a transport error or an audit
failure on one case never stops the next. One Benivo token per run, fetched
only when a write is due; if it fails, every due write is `FAILED` and
nothing is sent. HiBob unavailable -> `BOB_SOURCE_UNAVAILABLE` step;
config/cohort/history failure -> `FAILED` step
(`app.main._run_bob_reconciliation()` never raises). Sync/classify/post
results are untouched, and the report is still generated and delivered.

**Reporting:** the Executive Summary section "HiBob Date Reconciliation"
(status, go-live, write mode, comparison counts, PATCH succeeded/failed/not
sent). The "Bob Date Reconciliation" sheet appears only when the step ran:
masked email, no names, `bob_match_key`, the selected Bob dates,
`last_sent_start_date` / `last_sent_end_date` / `last_sent_source_action` /
`last_sent_at` (our audit history, not Benivo), `result`, `error_reason`,
`write_enabled`, `write_status`, `patch_fields`, `http_status_code` and
`write_error`. "Posting Results" shows only candidate-posting actions
(`CREATE_USER`, `UPDATE_CASE`): UPDATE_BOB_DATES rows are filtered out both
in `get_post_log_rows_for_run()` and in the report builder.

---

## Phase 2

Phase 2 adds:

- Serbia Excel integration
- Candidate enrichment
- Additional validations before posting
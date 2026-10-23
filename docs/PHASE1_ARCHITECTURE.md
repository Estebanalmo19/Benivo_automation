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
- job_title → hostJobRole (Case PATCH only, confirmed 2026-08-10)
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
  `hostJobRole` on the Case PATCH payload.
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

## HiBob Date Reconciliation (read-only observation, 2026-10-20)

Requirement (Mihai): HR creates the HiBob profile a few hours after the
Benivo case. The Bob dates should flow into the existing Benivo assignment,
and later Bob changes should follow. Benivo creation must never depend on
HiBob. Confirmed rules (2026-10-20):

- **Start Date** = the LATEST valid HiBob Start Date among the person's
  profiles (no new-hire / internal-mover distinction: "latest start dates
  will be great, keep it simple").
- **End Date** = HiBob "Last Working Day" (`employee.lastDayOfWork`) of that
  SAME selected profile. Never mixed across profiles.
- No historical backfill. The feature is prospective for Production.

**Status: READ-ONLY.** `app/services/bob_reconciliation_service.py` reads
and compares. It never calls a Benivo write endpoint, never writes HiBob,
and never writes `benivo.post_log`/`benivo.candidates`. **Remaining
blocker (Benivo):** whether `PATCH /clients/v1/Case` can update
`startDateOfAssignment`/`endDateOfAssignment` on an existing case -- exact
property names, date format, partial-update and `null` behavior. Only
`hostJobRole` and `homeLocation.country` are confirmed today. **Also open
(found 2026-10-20):** the email user-lookup (`/v3/api/user/userassignment`)
returned `user: null` for 40 of 41 UAT cases this automation created --
including one it had found on 2026-09-08 -- so a confirmed way to read an
existing case's current dates (ideally by caseId) is needed as well.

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

**Comparison target = live Benivo:** one token per run;
`benivo_client.get_user_assignments()` reads the full assignments list
(`find_user_by_email()` is untouched). The assignment is selected strictly
by `assignmentId == caseId`. Benivo dates are calendar-date values:
date-only, or that date at exactly `T00:00:00` with optional zero fraction
and optional `Z`/`±HH:MM`. The literal date component is compared, never
timezone-converted. Anything else is `BENIVO_DATE_UNEXPECTED_FORMAT`.

- Start: `SAME` / `DIFFERENT`.
- End: Bob present -> `SAME` / `DIFFERENT` (Benivo null = `DIFFERENT`). Bob
  null -> `SAME` if Benivo is also null, else `NO_BOB_END_DATE`. This is
  **never** a request to clear Benivo, since `null` behavior is unconfirmed.
  A malformed Bob Last Working Day -> `BOB_END_DATE_INVALID`.
- Benivo returned no user for the case email -> `BENIVO_USER_NOT_FOUND`
  (observed in UAT 2026-10-20 for most posted cases -- see the remaining
  blocker: a confirmed read model for an existing case is needed).
- Result: `BOTH_UPDATE_REQUIRED` / `START_UPDATE_REQUIRED` /
  `END_UPDATE_REQUIRED` / `NO_CHANGE` -- report values only, not write
  authorizations. Bob is the source of truth for these fields, so manual
  Benivo edits would converge back to Bob once a write path exists.

**Dry run:** `BENIVO_DRY_RUN` governs writes, and this step has none, so it
does not apply. The step is opted into only by
`HIBOB_RECONCILIATION_GO_LIVE_AT`. Its only Benivo calls are a token
request and read-only user lookups (POST-shaped but non-mutating). This
gives a true observation mode: Bob read + Benivo read + comparison/report,
zero writes. When a write path is added, `BENIVO_DRY_RUN` will gate the
PATCH.

**Failure isolation:** each case is evaluated in its own `try`; one
failure never stops the next case. HiBob unavailable ->
`BOB_SOURCE_UNAVAILABLE` step; config/cohort failure -> `FAILED` step
(`app.main._run_bob_reconciliation()` never raises). Sync/classify/post
results are untouched, and the report is still generated and delivered.

**Reporting:** Executive Summary section "HiBob Date Reconciliation
(read-only)" (status + counts), and a "Bob Date Reconciliation" sheet
only when the step ran (masked email, no names, `write_authorization` =
`NOT AUTHORIZED (read-only foundation)` on every row). Nothing is
persisted, so the report is the only record of each run's comparison.

**For the future write path (not implemented):** one `post_log` row per
real PATCH, `action='UPDATE_BOB_DATES'`, `status` `SUCCESS`/`FAILED`.
That requires narrowing `ux_benivo_post_terminal_application_action` to
the one-time actions (`CREATE_USER`, `UPDATE_CASE`) in a new migration,
so repeated legitimate successes don't collide with the uniqueness rule.
"Posting Results" must also be filtered to the posting actions at the
same time.

---

## Phase 2

Phase 2 adds:

- Serbia Excel integration
- Candidate enrichment
- Additional validations before posting
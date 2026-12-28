"""Read/write access to candidates. No business rules here -- see app/services."""

from datetime import datetime
from typing import Any, Dict, List, Optional, Set

from app import config
from app.clients.database_client import db_cursor
from app.models.domain import ACTION_CREATE_USER, MOBILITY_WORKFLOW_STATE, TERMINAL_POST_LOG_STATUSES

# Jobvite raw_payload is the authoritative source for both subqueries below
# (confirmed with Mobility 2026-09-04) -- both join
# jv_arrise_data_schema.jobvite_applications by application_eid, an EXACT
# key match already relied upon everywhere else in this codebase. No email
# join and no hibob_etl.employees dependency (retired -- see
# population_service.py's module docstring for why hr_work_title/HiBob is
# no longer used).
#
# dealer__shuffler (double underscore -- confirmed 2026-09-04 by querying
# real data; NOT "dealer_shuffler" as originally described) lives at JOB
# level (application.job.customField), the exact same path `workplace` is
# synced from (fieldCode='site') below -- NOT application level, where a
# same-named fieldCode also technically exists but has only 3 rows total,
# none in the Mobility workflow (confirmed noise, not the real field).
# Real values found job-wide: "Presenter", "Dealer", "Shuffler", "Gameshow
# host", "n/a", "Prive Specialist Dealer" -- see population_service.py for
# which of these the confirmed rule actually matches.
DEALER_SHUFFLER_SUBQUERY = """(
        SELECT job_cf->>'value'
        FROM jv_arrise_data_schema.jobvite_applications j
        CROSS JOIN LATERAL jsonb_array_elements(j.raw_payload->'application'->'job'->'customField') job_cf
        WHERE j.application_eid = c.application_eid AND job_cf->>'fieldCode' = 'dealer__shuffler'
        LIMIT 1
    ) AS dealer_shuffler"""

# mobility_support is application-level (application.customField), the same
# path is_relocation_required/mobility_vip are read from. See
# mobility_scope_service.py for how the multi-select value is parsed.
MOBILITY_SUPPORT_SUBQUERY = """(
        SELECT cf->>'value'
        FROM jv_arrise_data_schema.jobvite_applications j
        CROSS JOIN LATERAL jsonb_array_elements(j.raw_payload->'application'->'customField') cf
        WHERE j.application_eid = c.application_eid AND cf->>'fieldCode' = 'mobility_support'
        LIMIT 1
    ) AS mobility_support"""

# Recruiter enrichment source, read from candidates.source_payload --
# the full raw Jobvite payload the sync already refreshes every run -- so no
# new column/migration is needed: the candidate's ASSIGNED recruiter email
# (application.customField fieldCode='recruiter') and the requisition's
# recruiter list (application.job.recruiters) it is resolved against. NOT
# job.primaryRecruiter (the requisition's recruiter, may be someone else).
# Selected ONLY by the posting/enrichment queries; reporting queries are
# deliberately unchanged. See case_enrichment_service.py.
RECRUITER_SOURCE_FIELDS = """(
        SELECT cf->>'value'
        FROM jsonb_array_elements(
            CASE WHEN jsonb_typeof(c.source_payload->'application'->'customField') = 'array'
                 THEN c.source_payload->'application'->'customField' ELSE '[]'::jsonb END
        ) cf
        WHERE cf->>'fieldCode' = 'recruiter'
        LIMIT 1
    ) AS assigned_recruiter_email,
    c.source_payload->'application'->'job'->'recruiters' AS job_recruiters"""

# Workplace + Population source (Mobility 2026-12), read from the raw Jobvite
# payload the sync already refreshes into candidates.source_payload
# every run -- no new column/migration. Company separates ARRISE from ARRISE
# Live workplaces; categoryName is the Presenter/Shuffler requisition
# template equivalent (see population_service.classify_position()). Host
# Country/City come from c.location (= application.job.location). See
# office_resolution_service.WORKPLACE_RULES.
WORKPLACE_SOURCE_FIELDS = """c.source_payload->'application'->'job'->>'company' AS job_company,
    c.source_payload->'application'->'job'->>'categoryName' AS job_category"""

READY_CANDIDATE_FIELDS = f"""
    c.id, c.application_eid, c.candidate_eid, c.email, c.first_name, c.last_name,
    c.job_title, c.requisition_id, c.workplace, c.host_country, c.host_city,
    c.start_date, c.benivo_status, c.created_at, c.updated_at,
    c.phone_number, c.location, c.population, c.vip, c.is_vip, c.gender,
    c.home_country, c.home_state_province, c.home_city, c.country_of_birth,
    c.citizenship, c.employee_id, c.billing_entity, c.host_legal_entity,
    c.host_business_unit, c.current_country, c.agency_name,
    {DEALER_SHUFFLER_SUBQUERY},
    {RECRUITER_SOURCE_FIELDS},
    {WORKPLACE_SOURCE_FIELDS}
"""

REPORTING_FIELDS = f"""
    c.id, c.application_eid, c.candidate_eid, c.email, c.first_name, c.last_name,
    c.job_title, c.requisition_id, c.workplace, c.host_country, c.host_city,
    c.start_date, c.benivo_status, c.created_at, c.updated_at,
    c.is_vip, c.home_country, c.current_country, c.agency_name, c.location,
    {DEALER_SHUFFLER_SUBQUERY},
    {MOBILITY_SUPPORT_SUBQUERY},
    {WORKPLACE_SOURCE_FIELDS}
"""

FULL_REPORT_FIELDS = f"""
    c.id, c.application_eid, c.candidate_eid, c.email, c.first_name, c.last_name,
    c.workflow_state, c.is_relocation_required, c.start_date, c.workplace,
    c.job_title, c.requisition_id, c.department, c.location, c.benivo_status,
    c.is_vip, c.home_country, c.home_city, c.phone_number, c.gender, c.benivo_assignment_id,
    c.current_country, c.agency_name, c.created_at, c.updated_at,
    {DEALER_SHUFFLER_SUBQUERY},
    {MOBILITY_SUPPORT_SUBQUERY},
    {WORKPLACE_SOURCE_FIELDS}
"""


# The scheduled posting eligibility predicate -- the ONE definition shared by
# get_ready_candidates() (actual selection) and
# get_scheduled_eligible_application_eids() (reporting), so the report's
# "Ready To Post" can never disagree with what the timer will post. See
# get_ready_candidates()'s docstring for why each clause exists.
SCHEDULED_ELIGIBILITY_WHERE = """
          c.benivo_status = 'READY_TO_POST'
          AND c.is_relocation_required = 'Yes'
          AND c.application_eid IS NOT NULL
          AND BTRIM(c.application_eid) <> ''
          AND EXISTS (
              SELECT 1
              FROM jv_arrise_data_schema.jobvite_applications j
              WHERE j.application_eid = c.application_eid
                AND j.workflow_state = %(mobility_workflow_state)s
          )
          AND NOT EXISTS (
              SELECT 1
              FROM post_log pl
              WHERE pl.application_eid = c.application_eid
                AND pl.action = %(create_user_action)s
                AND pl.status = ANY(%(terminal_statuses)s)
          )
          AND (
              %(go_live_at)s IS NULL
              OR EXISTS (
                  SELECT 1
                  FROM scope_history sh
                  WHERE sh.application_eid = c.application_eid
                    AND sh.first_seen_in_scope_at >= %(go_live_at)s
              )
          )
"""


def _scheduled_eligibility_params() -> Dict[str, Any]:
    return {
        "mobility_workflow_state": MOBILITY_WORKFLOW_STATE,
        "create_user_action": ACTION_CREATE_USER,
        "terminal_statuses": list(TERMINAL_POST_LOG_STATUSES),
        "go_live_at": config.go_live_at(),
    }


def get_max_candidates(default: Optional[int] = None) -> int:
    return default if default is not None else config.legacy_max_candidates()


def get_ready_candidates(limit: Optional[int] = None) -> List[Dict[str, Any]]:
    """
    Deterministic, oldest-first, SQL-limited selection of postable
    candidates.

    FINAL POSTING SAFETY GATE (confirmed 2026-09-08, defense in depth):
    this deliberately does NOT trust candidates.benivo_status/
    workflow_state alone. Investigation of application_eid=pP98MxwU (Babak
    Guliyev) found 438 of 520 candidates rows cached as
    READY_TO_POST whose AUTHORITATIVE jv_arrise_data_schema.
    jobvite_applications.workflow_state had already moved on (Offer
    rescinded/rejected, Hired, ...) -- stale because
    synchronization_service.py's UPSERT structurally cannot refresh a row
    once it leaves MOBILITY_WORKFLOW_STATE (see that module), and
    synchronization/classification may not have run recently enough to
    have caught the transition yet (see
    synchronization_service._MARK_OUT_OF_SCOPE_SQL /
    classification_service.classify(), the other two layers of this same
    defense). The EXISTS clause below re-verifies the LIVE source at the
    exact moment of selection -- the last possible point before a real
    Benivo Create User call -- so even a fully stale cache, with sync/
    classify never having run, still cannot select an ineligible candidate.

    Go-live gating (see docs/PHASE1_ARCHITECTURE.md's Go-Live section):
    when config.go_live_at() is set, a candidate is only auto-selected if
    scope_history records it as first seen in the Benivo posting
    scope ON OR AFTER that cutover -- see migrations/0008 and
    synchronization_service.py, which is the only writer of that table.
    A candidate with no scope_history row at all is conservatively excluded
    (never auto-posted on unproven "new" status) rather than assumed new.
    This is purely a selection-time filter: benivo_status is completely
    untouched by it, so an excluded backlog candidate still shows
    READY_TO_POST everywhere else (report, DB, UAT override) exactly as
    before go-live was configured. While go_live_at is unset, this adds no
    filtering at all -- today's exact pre-go-live behavior.
    """
    max_candidates = limit if limit is not None else get_max_candidates()

    query = f"""
        SELECT {READY_CANDIDATE_FIELDS}
        FROM candidates c
        WHERE {SCHEDULED_ELIGIBILITY_WHERE}
        ORDER BY c.created_at, c.id
        LIMIT %(limit)s
    """

    with db_cursor() as cur:
        cur.execute(query, {**_scheduled_eligibility_params(), "limit": max_candidates})
        return [dict(row) for row in cur.fetchall()]


def get_scheduled_eligible_application_eids() -> Set[str]:
    """
    Every application_eid the scheduled posting run would select right now
    (get_ready_candidates()'s exact WHERE, shared via
    SCHEDULED_ELIGIBILITY_WHERE, without the LIMIT). Used by the report so
    "Ready To Post" means "will be posted automatically" -- the pre-go-live
    backlog and terminal CREATE_USER results are excluded exactly as posting
    excludes them. Read-only.
    """
    query = f"""
        SELECT c.application_eid
        FROM candidates c
        WHERE {SCHEDULED_ELIGIBILITY_WHERE}
    """

    with db_cursor() as cur:
        cur.execute(query, _scheduled_eligibility_params())
        return {row["application_eid"] for row in cur.fetchall()}


def get_scope_history_map() -> Dict[str, datetime]:
    """
    application_eid -> first_seen_in_scope_at, from the durable
    scope_history audit table (see migrations/0008). Report-only
    read used by reporting_service.py to compute the go-live category
    without touching benivo_status -- see get_ready_candidates() for the
    actual posting-selection use of the same table.
    """
    with db_cursor() as cur:
        cur.execute("SELECT application_eid, first_seen_in_scope_at FROM scope_history")
        return {row["application_eid"]: row["first_seen_in_scope_at"] for row in cur.fetchall()}


def get_candidates_missing_start_date() -> List[Dict[str, Any]]:
    query = f"""
        SELECT {REPORTING_FIELDS}
        FROM candidates c
        WHERE c.benivo_status = 'PENDING_MISSING_START_DATE'
          AND c.is_relocation_required = 'Yes'
        ORDER BY c.created_at, c.id
    """

    with db_cursor() as cur:
        cur.execute(query)
        return [dict(row) for row in cur.fetchall()]


def get_candidates_needing_review() -> List[Dict[str, Any]]:
    query = f"""
        SELECT {REPORTING_FIELDS}
        FROM candidates c
        WHERE c.benivo_status = 'NEEDS_RECRUITER_REVIEW'
        ORDER BY c.created_at, c.id
    """

    with db_cursor() as cur:
        cur.execute(query)
        return [dict(row) for row in cur.fetchall()]


def get_all_candidates_for_report() -> List[Dict[str, Any]]:
    """Every currently synced candidate with the full field set the operational report needs."""
    query = f"""
        SELECT {FULL_REPORT_FIELDS}
        FROM candidates c
        ORDER BY c.created_at, c.id
    """

    with db_cursor() as cur:
        cur.execute(query)
        return [dict(row) for row in cur.fetchall()]


def get_historical_batch_candidates(t0: datetime) -> List[Dict[str, Any]]:
    """
    READ-ONLY listing of the pre-cutover historical backlog for a given T0
    -- confirmed 2026-09-08, Phase 2 of the approved-batch UAT cutover
    preparation. Deliberately the mirror image of get_ready_candidates()'s
    go-live clause: that function selects
    `first_seen_in_scope_at >= go_live_at` (who's newly, automatically
    eligible); this one selects `first_seen_in_scope_at < t0` (who's
    historical). The two are mutually exclusive and, once
    BENIVO_GO_LIVE_AT is actually set to this same T0, collectively cover
    every scope-entry time with no gap.

    Every OTHER safety condition below is identical to, and must be kept in
    sync with, get_ready_candidates()'s own WHERE clause (benivo_status,
    is_relocation_required, a valid application_eid, the live Jobvite
    workflow re-check, the terminal post_log exclusion) -- this function
    grants no exception to any of those, it only changes which scope-entry
    time window is being asked about. Requires an actual scope_history
    row (INNER JOIN, not LEFT JOIN) -- exactly like get_ready_candidates()'s
    own EXISTS check, a candidate with no recorded first_seen_in_scope_at is
    conservatively excluded rather than assumed historical.

    Returns only application_eid, workplace, and first_seen_in_scope_at --
    deliberately not the full candidate row -- so this listing never
    fetches (and therefore can never leak) name/email/phone/any other PII,
    consistent with this being a read-only pre-cutover population check,
    never a posting or report path. ORDER BY first_seen_in_scope_at,
    application_eid for deterministic, reproducible output.
    """
    query = """
        SELECT
            c.application_eid,
            c.workplace,
            sh.first_seen_in_scope_at
        FROM candidates c
        JOIN scope_history sh ON sh.application_eid = c.application_eid
        WHERE c.benivo_status = 'READY_TO_POST'
          AND c.is_relocation_required = 'Yes'
          AND c.application_eid IS NOT NULL
          AND BTRIM(c.application_eid) <> ''
          AND sh.first_seen_in_scope_at < %(t0)s
          AND EXISTS (
              SELECT 1
              FROM jv_arrise_data_schema.jobvite_applications j
              WHERE j.application_eid = c.application_eid
                AND j.workflow_state = %(mobility_workflow_state)s
          )
          AND NOT EXISTS (
              SELECT 1
              FROM post_log pl
              WHERE pl.application_eid = c.application_eid
                AND pl.action = %(create_user_action)s
                AND pl.status = ANY(%(terminal_statuses)s)
          )
        ORDER BY sh.first_seen_in_scope_at, c.application_eid
    """

    with db_cursor() as cur:
        cur.execute(
            query,
            {
                "t0": t0,
                "mobility_workflow_state": MOBILITY_WORKFLOW_STATE,
                "create_user_action": ACTION_CREATE_USER,
                "terminal_statuses": list(TERMINAL_POST_LOG_STATUSES),
            },
        )
        return [dict(row) for row in cur.fetchall()]


def get_pre_go_live_backlog_for_lookup(go_live_at: datetime) -> List[Dict[str, Any]]:
    """
    READ-ONLY: the READY_TO_POST candidates the schedule will never post
    because they were not first seen in scope at/after go-live -- either
    first seen before it or with no scope_history row at all (the same
    "no proof it's new -> backlog" rule get_ready_candidates() applies).
    Every other condition matches get_historical_batch_candidates(): valid
    application_eid, relocation Yes, live Jobvite workflow re-check, no
    terminal CREATE_USER result. Selects email ONLY because the historical
    reconciliation must look the person up in Benivo
    (scripts/reconcile_historical_candidates.py); the caller masks it in
    every output.
    """
    query = """
        SELECT
            c.application_eid,
            c.candidate_eid,
            c.email,
            c.benivo_status,
            sh.first_seen_in_scope_at
        FROM candidates c
        LEFT JOIN scope_history sh ON sh.application_eid = c.application_eid
        WHERE c.benivo_status = 'READY_TO_POST'
          AND c.is_relocation_required = 'Yes'
          AND c.application_eid IS NOT NULL
          AND BTRIM(c.application_eid) <> ''
          AND (sh.first_seen_in_scope_at IS NULL OR sh.first_seen_in_scope_at < %(go_live_at)s)
          AND EXISTS (
              SELECT 1
              FROM jv_arrise_data_schema.jobvite_applications j
              WHERE j.application_eid = c.application_eid
                AND j.workflow_state = %(mobility_workflow_state)s
          )
          AND NOT EXISTS (
              SELECT 1
              FROM post_log pl
              WHERE pl.application_eid = c.application_eid
                AND pl.action = %(create_user_action)s
                AND pl.status = ANY(%(terminal_statuses)s)
          )
        ORDER BY sh.first_seen_in_scope_at NULLS FIRST, c.application_eid
    """

    with db_cursor() as cur:
        cur.execute(
            query,
            {
                "go_live_at": go_live_at,
                "mobility_workflow_state": MOBILITY_WORKFLOW_STATE,
                "create_user_action": ACTION_CREATE_USER,
                "terminal_statuses": list(TERMINAL_POST_LOG_STATUSES),
            },
        )
        return [dict(row) for row in cur.fetchall()]


def get_workplace_and_first_seen(application_eids: List[str]) -> List[Dict[str, Any]]:
    """
    READ-ONLY lookup of workplace + first_seen_in_scope_at for an explicit,
    already-known set of application_eids -- Change 3 of the UAT cutover
    safeguards (confirmed 2026-09-08), used by
    scripts/create_cutover_canary.py to group an existing approved-batch
    file's members by workplace without ever selecting a candidate outside
    that already-approved set.

    Deliberately NOT a fresh eligibility query -- no benivo_status/
    is_relocation_required/live-Jobvite/post_log filtering here. The
    candidates this looks up were already selected (and will be
    re-validated again, live, at actual selection time by
    approved_batch_service.evaluate_approved_batch()) -- this is purely a
    grouping-metadata lookup for a set the caller already trusts. Returns
    only application_eid, workplace, and first_seen_in_scope_at -- no PII
    column is ever selected. Rows are returned only for application_eids
    that still have both a candidates row and a scope_history
    row (INNER JOIN) -- an eid missing either is simply absent from the
    result rather than erroring, so callers must handle a partial result.
    """
    if not application_eids:
        return []

    query = """
        SELECT
            c.application_eid,
            c.workplace,
            sh.first_seen_in_scope_at
        FROM candidates c
        JOIN scope_history sh ON sh.application_eid = c.application_eid
        WHERE c.application_eid = ANY(%(application_eids)s)
        ORDER BY sh.first_seen_in_scope_at, c.application_eid
    """

    with db_cursor() as cur:
        cur.execute(query, {"application_eids": application_eids})
        return [dict(row) for row in cur.fetchall()]


def get_candidate_by_application_eid(application_eid: str) -> Optional[Dict[str, Any]]:
    """Fetch one candidate by application_eid regardless of eligibility -- used for explicit UAT candidate validation."""
    query = f"""
        SELECT {FULL_REPORT_FIELDS}, {RECRUITER_SOURCE_FIELDS}
        FROM candidates c
        WHERE c.application_eid = %(application_eid)s
    """

    with db_cursor() as cur:
        cur.execute(query, {"application_eid": application_eid})
        row = cur.fetchone()
        return dict(row) if row else None


def get_source_workflow_state(application_eid: str) -> Optional[str]:
    """
    Live read of the AUTHORITATIVE Jobvite workflow_state for one
    application_eid, straight from jv_arrise_data_schema.jobvite_applications
    -- deliberately NEVER candidates.workflow_state, which is a
    synced snapshot only refreshed while the candidate stays in scope (see
    synchronization_service.py). Confirmed 2026-09-08: used as the final
    posting safety gate for the single-candidate UAT override path (see
    posting_service.validate_uat_candidate()), which bypasses
    get_ready_candidates()'s bulk EXISTS check entirely and therefore needs
    the exact same live re-verification on its own. None if the
    application_eid has no row in the source table at all.
    """
    query = """
        SELECT workflow_state
        FROM jv_arrise_data_schema.jobvite_applications
        WHERE application_eid = %(application_eid)s
    """

    with db_cursor() as cur:
        cur.execute(query, {"application_eid": application_eid})
        row = cur.fetchone()
        return row["workflow_state"] if row else None


def update_candidate_after_posting(
    cur,
    application_eid: str,
    benivo_status: str,
    benivo_user_id: Optional[int],
    benivo_assignment_id: Optional[int],
    benivo_profile_url: Optional[str],
) -> None:
    """Runs on a cursor already inside a transaction -- caller owns the commit/rollback boundary."""
    cur.execute(
        """
        UPDATE candidates
        SET benivo_status = %s,
            benivo_user_id = %s,
            benivo_assignment_id = %s,
            benivo_profile_url = %s,
            updated_at = NOW()
        WHERE application_eid = %s
        """,
        (benivo_status, benivo_user_id, benivo_assignment_id, benivo_profile_url, application_eid),
    )

"""Read/write access to post_log -- the permanent, append-only audit trail."""

from datetime import datetime
from typing import Any, Dict, List, Optional, Set

import psycopg2.extras

from app.clients.database_client import db_cursor, transaction
from app.models.domain import ACTION_CREATE_USER, POSTING_RESULT_ACTIONS, TERMINAL_POST_LOG_STATUSES
from app.repositories.candidate_repository import RECRUITER_SOURCE_FIELDS


def get_terminal_post_log_application_eids() -> Set[str]:
    """
    application_eids with a SUCCESS or ALREADY_EXISTS CREATE_USER row --
    never posted again. Scoped to action=CREATE_USER (not just status) so
    a Case-update audit row (action=UPDATE_CASE, see migrations/0006) is
    never mistaken for "already posted" -- postability is decided by the
    create-user outcome only.
    """
    query = """
        SELECT DISTINCT application_eid
        FROM post_log
        WHERE action = %(action)s
          AND status = ANY(%(terminal_statuses)s)
    """

    with db_cursor() as cur:
        cur.execute(query, {"action": ACTION_CREATE_USER, "terminal_statuses": list(TERMINAL_POST_LOG_STATUSES)})
        return {row["application_eid"] for row in cur.fetchall() if row["application_eid"]}


def get_post_log_rows_for_run(run_id: str) -> List[Dict[str, Any]]:
    """
    Every candidate-POSTING post_log row (CREATE_USER and UPDATE_CASE --
    POSTING_RESULT_ACTIONS) written during one specific run -- the direct,
    durable source for the reporting "Posting Results" sheet. Built straight
    from the audit trail, not from any in-memory run-result list, so it can
    never diverge from what was actually persisted. A dry run never writes
    rows under any run_id, so this naturally returns [] for a dry-run report.

    HiBob date-reconciliation audit rows (UPDATE_BOB_DATES) share the same
    run_id but are NOT candidate postings, so they are filtered out here
    and reported only on the Bob Date Reconciliation sheet.
    """
    query = """
        SELECT application_eid, candidate_eid, email, action, status,
               benivo_user_id, benivo_assignment_id, error_message, http_status_code, posted_at
        FROM post_log
        WHERE run_id = %(run_id)s
          AND action = ANY(%(actions)s)
        ORDER BY application_eid, posted_at, id
    """

    with db_cursor() as cur:
        cur.execute(query, {"run_id": run_id, "actions": list(POSTING_RESULT_ACTIONS)})
        return [dict(row) for row in cur.fetchall()]


def get_latest_create_user_attempt_rows(application_eids: List[str]) -> Dict[str, List[Dict[str, Any]]]:
    """
    application_eid -> every CREATE_USER row of the most recent run that
    attempted it (a run can hold more than one: the phone-free retry, see
    posting_service.post_single_candidate()). Input to
    posting_failure_service.should_suppress_attempt(). request_payload is
    the payload actually sent. Read-only. Candidates never attempted are absent.
    """
    if not application_eids:
        return {}

    query = """
        WITH latest AS (
            SELECT DISTINCT ON (application_eid) application_eid, run_id
            FROM post_log
            WHERE action = %(action)s
              AND application_eid = ANY(%(application_eids)s)
            ORDER BY application_eid, posted_at DESC, id DESC
        )
        SELECT pl.application_eid, pl.status, pl.http_status_code, pl.error_message,
               pl.request_payload, pl.posted_at
        FROM post_log pl
        JOIN latest l
          ON l.application_eid = pl.application_eid
         AND l.run_id IS NOT DISTINCT FROM pl.run_id
        WHERE pl.action = %(action)s
        ORDER BY pl.application_eid, pl.posted_at, pl.id
    """

    with db_cursor() as cur:
        cur.execute(query, {"action": ACTION_CREATE_USER, "application_eids": list(application_eids)})
        rows: Dict[str, List[Dict[str, Any]]] = {}
        for row in cur.fetchall():
            rows.setdefault(row["application_eid"], []).append(dict(row))
        return rows


def get_outstanding_failures() -> List[Dict[str, Any]]:
    """
    One row per (application_eid, action) whose LATEST post_log row is
    FAILED -- i.e. not resolved by a later SUCCESS/ALREADY_EXISTS. Carries
    the latest failure's http_status_code/error_message and the consecutive
    failure streak since the last success (attempt_count, first/last
    failure timestamps). No email or payload columns. Read-only.
    """
    query = """
        WITH ranked AS (
            SELECT application_eid, action, status, http_status_code, error_message, posted_at,
                   ROW_NUMBER() OVER (PARTITION BY application_eid, action ORDER BY posted_at DESC, id DESC) AS rn,
                   MAX(posted_at) FILTER (WHERE status = ANY(%(terminal_statuses)s))
                       OVER (PARTITION BY application_eid, action) AS last_success_at
            FROM post_log
            WHERE application_eid IS NOT NULL
        )
        SELECT r.application_eid, r.action, r.http_status_code, r.error_message,
               streak.attempt_count, streak.first_failure_at, streak.last_failure_at
        FROM ranked r
        CROSS JOIN LATERAL (
            SELECT COUNT(*) AS attempt_count,
                   MIN(f.posted_at) AS first_failure_at,
                   MAX(f.posted_at) AS last_failure_at
            FROM post_log f
            WHERE f.application_eid = r.application_eid
              AND f.action = r.action
              AND f.status = 'FAILED'
              AND (r.last_success_at IS NULL OR f.posted_at > r.last_success_at)
        ) streak
        WHERE r.rn = 1
          AND r.status = 'FAILED'
        ORDER BY streak.last_failure_at DESC, r.application_eid, r.action
    """

    with db_cursor() as cur:
        cur.execute(query, {"terminal_statuses": list(TERMINAL_POST_LOG_STATUSES)})
        return [dict(row) for row in cur.fetchall()]


def get_cumulative_posting_metrics(since: datetime) -> Dict[str, Any]:
    """
    CREATE_USER totals for every row posted at/after `since` (the Production
    go-live): attempts (rows) vs unique candidates, per status. Read-only.
    """
    query = """
        WITH scoped AS (
            SELECT application_eid, status, posted_at
            FROM post_log
            WHERE action = %(action)s
              AND posted_at >= %(since)s
        ),
        resolved AS (
            SELECT DISTINCT application_eid
            FROM post_log
            WHERE action = %(action)s
              AND status = ANY(%(terminal_statuses)s)
        )
        SELECT
            COUNT(*) AS attempts,
            COUNT(DISTINCT s.application_eid) AS unique_candidates,
            COUNT(*) FILTER (WHERE s.status = 'SUCCESS') AS success,
            COUNT(*) FILTER (WHERE s.status = 'ALREADY_EXISTS') AS already_exists,
            COUNT(*) FILTER (WHERE s.status = 'FAILED') AS failed_attempts,
            COUNT(DISTINCT s.application_eid) FILTER (WHERE s.status = 'FAILED') AS candidates_with_failures,
            COUNT(DISTINCT s.application_eid) FILTER (
                WHERE s.status = 'FAILED' AND r.application_eid IS NULL
            ) AS candidates_still_failing,
            MIN(s.posted_at) AS first_attempt_at,
            MAX(s.posted_at) AS last_attempt_at
        FROM scoped s
        LEFT JOIN resolved r ON r.application_eid = s.application_eid
    """

    with db_cursor() as cur:
        cur.execute(
            query,
            {"action": ACTION_CREATE_USER, "since": since, "terminal_statuses": list(TERMINAL_POST_LOG_STATUSES)},
        )
        row = cur.fetchone()
        return dict(row) if row else {}


def get_enrichment_retry_cohort(action: str, since: datetime, run_id: str, max_attempts: int) -> List[Dict[str, Any]]:
    """
    Cases owed one post-create enrichment `action` (UPDATE_CASE_RECRUITER /
    UPDATE_CASE_AGENCY), oldest first. A case qualifies only if ALL:
      - it has a CREATE_USER/SUCCESS row (a case THIS automation created --
        ALREADY_EXISTS is deliberately excluded, see enrichment_retry_service)
        with a stored benivo_assignment_id (= Benivo caseId/memberId),
        posted at or after `since`;
      - no SUCCESS row exists for (application_eid, action) -- a successful
        enrichment is never repeated;
      - no row for that action was already written in THIS run (the inline
        attempt right after create-user is not immediately re-sent);
      - fewer than `max_attempts` FAILED rows exist for that action.
    The terminal-status unique index guarantees at most one CREATE_USER/
    SUCCESS per application_eid, so the join cannot fan out. Returns the
    source fields the enrichment needs (agency_name, assigned_recruiter_email, job_recruiters) plus
    the identity columns its audit row carries. Read-only.
    """
    query = f"""
        SELECT cu.application_eid, cu.benivo_assignment_id AS case_id,
               c.candidate_eid, c.email, c.is_vip, c.agency_name,
               {RECRUITER_SOURCE_FIELDS},
               (
                   SELECT COUNT(*) FROM post_log f
                   WHERE f.application_eid = cu.application_eid
                     AND f.action = %(action)s AND f.status = 'FAILED'
               ) AS failed_attempts
        FROM post_log cu
        JOIN candidates c ON c.application_eid = cu.application_eid
        WHERE cu.action = %(create_action)s
          AND cu.status = 'SUCCESS'
          AND cu.benivo_assignment_id IS NOT NULL
          AND cu.posted_at >= %(since)s
          AND NOT EXISTS (
              SELECT 1 FROM post_log s
              WHERE s.application_eid = cu.application_eid
                AND s.action = %(action)s AND s.status = 'SUCCESS'
          )
          AND NOT EXISTS (
              SELECT 1 FROM post_log r
              WHERE r.application_eid = cu.application_eid
                AND r.action = %(action)s AND r.run_id = %(run_id)s
          )
          AND (
              SELECT COUNT(*) FROM post_log f
              WHERE f.application_eid = cu.application_eid
                AND f.action = %(action)s AND f.status = 'FAILED'
          ) < %(max_attempts)s
        ORDER BY cu.posted_at, cu.application_eid
    """

    with db_cursor() as cur:
        cur.execute(
            query,
            {
                "action": action,
                "create_action": ACTION_CREATE_USER,
                "since": since,
                "run_id": run_id,
                "max_attempts": max_attempts,
            },
        )
        return [dict(row) for row in cur.fetchall()]


def record_post_log_row(row: Dict[str, Any]) -> None:
    """
    One post_log row in its own transaction -- for audit rows that have no
    accompanying candidate-status change (the HiBob date reconciliation's
    UPDATE_BOB_DATES). Raises on any database error; the caller decides how
    to surface it.
    """
    with transaction() as cur:
        insert_post_log_row(cur, row)


def insert_post_log_row(cur, row: Dict[str, Any]) -> None:
    """
    Runs on a cursor already inside a transaction -- caller owns the
    commit/rollback boundary (see posting_service.record_post_result, which
    calls this and candidate_repository.update_candidate_after_posting
    together in one transaction, per the confirmed rule that a post_log
    write and its candidate status update must never partially succeed).

    REQUIRES migrations/0009_add_http_status_code_to_post_log.sql to be
    applied first -- this INSERT references post_log.http_status_code,
    which does not exist until that migration runs. Do not deploy this
    version of the function before that migration is applied, or every
    post_log write (CREATE_USER and UPDATE_CASE alike) will fail.
    """
    cur.execute(
        """
        INSERT INTO post_log (
            run_id, application_eid, candidate_eid, email, action, status,
            is_vip, policy_name, policy_api_value,
            benivo_user_id, benivo_assignment_id, benivo_profile_url,
            request_payload, response_payload, error_message,
            execution_date, effective_start_date, start_date_source,
            http_status_code,
            posted_at
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())
        """,
        (
            row["run_id"],
            row["application_eid"],
            row["candidate_eid"],
            row["email"],
            row["action"],
            row["status"],
            row["is_vip"],
            row["policy_name"],
            row["policy_api_value"],
            row["benivo_user_id"],
            row["benivo_assignment_id"],
            row["benivo_profile_url"],
            psycopg2.extras.Json(row["request_payload"]) if row["request_payload"] is not None else None,
            psycopg2.extras.Json(row["response_payload"]) if row["response_payload"] is not None else None,
            row["error_message"],
            row.get("execution_date"),
            row.get("effective_start_date"),
            row.get("start_date_source"),
            row.get("http_status_code"),
        ),
    )

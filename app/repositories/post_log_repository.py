"""Read/write access to benivo.post_log -- the permanent, append-only audit trail."""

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
        FROM benivo.post_log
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
               benivo_user_id, benivo_assignment_id, error_message, posted_at
        FROM benivo.post_log
        WHERE run_id = %(run_id)s
          AND action = ANY(%(actions)s)
        ORDER BY application_eid, posted_at
    """

    with db_cursor() as cur:
        cur.execute(query, {"run_id": run_id, "actions": list(POSTING_RESULT_ACTIONS)})
        return [dict(row) for row in cur.fetchall()]


def get_enrichment_retry_cohort(action: str, since: datetime, run_id: str, max_attempts: int) -> List[Dict[str, Any]]:
    """
    Cases owed one post-create enrichment `action` (UPDATE_CASE_RECRUITER /
    UPDATE_CLIENT_FORM_AGENCY), oldest first. A case qualifies only if ALL:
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
                   SELECT COUNT(*) FROM benivo.post_log f
                   WHERE f.application_eid = cu.application_eid
                     AND f.action = %(action)s AND f.status = 'FAILED'
               ) AS failed_attempts
        FROM benivo.post_log cu
        JOIN benivo.candidates c ON c.application_eid = cu.application_eid
        WHERE cu.action = %(create_action)s
          AND cu.status = 'SUCCESS'
          AND cu.benivo_assignment_id IS NOT NULL
          AND cu.posted_at >= %(since)s
          AND NOT EXISTS (
              SELECT 1 FROM benivo.post_log s
              WHERE s.application_eid = cu.application_eid
                AND s.action = %(action)s AND s.status = 'SUCCESS'
          )
          AND NOT EXISTS (
              SELECT 1 FROM benivo.post_log r
              WHERE r.application_eid = cu.application_eid
                AND r.action = %(action)s AND r.run_id = %(run_id)s
          )
          AND (
              SELECT COUNT(*) FROM benivo.post_log f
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
    applied first -- this INSERT references benivo.post_log.http_status_code,
    which does not exist until that migration runs. Do not deploy this
    version of the function before that migration is applied, or every
    post_log write (CREATE_USER and UPDATE_CASE alike) will fail.
    """
    cur.execute(
        """
        INSERT INTO benivo.post_log (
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

"""Pre-go-live backlog reconciliation: read-only Benivo lookup + a PROPOSED (never executed) apply script.

The pre-go-live READY_TO_POST backlog is never posted by the schedule, but
some of those people may already have a Benivo profile created manually by
Mobility. reconcile_candidates() looks each one up with the SAME Production
duplicate check posting uses (benivo_client.find_user_by_email(), fail
closed) and classifies:

  FOUND          lookup_ok and a user with that exact email exists
  NOT_FOUND      lookup_ok and no such user (an unambiguous answer)
  LOOKUP_FAILED  anything else (transport error, non-200, ambiguous body,
                 missing email, exception) -- NEVER treated as NOT_FOUND

Nothing here creates or PATCHes Benivo users or writes to the database.
build_proposed_apply_sql() only renders SQL text for review; it ends in
ROLLBACK and is never run by this code. FOUND is proposed as CREATE_USER /
ALREADY_EXISTS -- exactly what posting itself records when its duplicate
check finds an existing profile -- and never as SUCCESS, which means "this
automation created the profile". See docs/HISTORICAL_RECONCILIATION.md.
"""

import json
import logging
import re
import time
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

from app.models.domain import ACTION_CREATE_USER, ALREADY_EXISTS, POSTED, READY_TO_POST, TERMINAL_POST_LOG_STATUSES
from app.utils.helpers import mask_email

logger = logging.getLogger(__name__)

FOUND = "FOUND"
NOT_FOUND = "NOT_FOUND"
LOOKUP_FAILED = "LOOKUP_FAILED"

RECONCILIATION_COLUMNS = [
    "application_eid",
    "candidate_eid",
    "email_masked",
    "first_seen_in_scope_at",
    "classification",
    "benivo_user_id",
    "benivo_assignment_id",
    "lookup_http_status",
    "lookup_error",
    "checked_at",
]

_SAFE_IDENTIFIER = re.compile(r"^[A-Za-z0-9_-]{1,120}$")
_SAFE_SCHEMA = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")
APPLY_NOTE = (
    "Historical reconciliation: a Benivo profile with this email already existed (found by read-only lookup); "
    "not created by this automation."
)


def classify_lookup(lookup: Dict[str, Any]) -> str:
    if not lookup.get("lookup_ok"):
        return LOOKUP_FAILED
    return FOUND if lookup.get("found") else NOT_FOUND


def reconcile_candidates(
    candidates: List[Dict[str, Any]],
    lookup: Callable[[str], Dict[str, Any]],
    delay_seconds: float = 0.0,
    now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
) -> List[Dict[str, Any]]:
    """One read-only lookup per candidate, sequential. Never raises for a single candidate."""
    rows = []

    for index, candidate in enumerate(candidates):
        email = candidate.get("email")

        if not email:
            result: Dict[str, Any] = {"lookup_ok": False, "error": "No candidate email to look up in Benivo."}
        else:
            try:
                result = lookup(email)
            except Exception as exc:  # never treat a crash as "not found"
                result = {"lookup_ok": False, "error": f"User lookup raised {type(exc).__name__}."}

        classification = classify_lookup(result)
        rows.append(
            {
                "application_eid": candidate.get("application_eid"),
                "candidate_eid": candidate.get("candidate_eid"),
                "email_masked": mask_email(email),
                "first_seen_in_scope_at": candidate.get("first_seen_in_scope_at"),
                "classification": classification,
                "benivo_user_id": result.get("benivo_user_id") if classification == FOUND else None,
                "benivo_assignment_id": result.get("benivo_assignment_id") if classification == FOUND else None,
                "lookup_http_status": result.get("status_code"),
                "lookup_error": result.get("error") if classification == LOOKUP_FAILED else None,
                "checked_at": now(),
            }
        )

        if delay_seconds and index < len(candidates) - 1:
            time.sleep(delay_seconds)

    return rows


def summarize(rows: List[Dict[str, Any]]) -> Dict[str, int]:
    counts = {FOUND: 0, NOT_FOUND: 0, LOOKUP_FAILED: 0}
    for row in rows:
        counts[row["classification"]] += 1
    return {"total": len(rows), **counts}


def _sql_text(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _sql_int_or_null(value: Any) -> str:
    if value is None:
        return "NULL"
    return str(int(value))


def build_proposed_apply_sql(rows: List[Dict[str, Any]], schema: str, run_label: str) -> str:
    """
    Review-only SQL for the FOUND rows. Each statement is guarded so it is a
    no-op unless the candidate is still READY_TO_POST with no terminal
    CREATE_USER row. Emails are never embedded: post_log.email is copied
    from candidates inside the database. Ends with ROLLBACK.
    """
    if not _SAFE_SCHEMA.match(schema or ""):
        raise ValueError(f"Unsafe schema name: {schema!r}")
    if not _SAFE_IDENTIFIER.match(run_label or ""):
        raise ValueError(f"Unsafe run label: {run_label!r}")

    found = [row for row in rows if row["classification"] == FOUND]
    terminal = ", ".join(_sql_text(status) for status in TERMINAL_POST_LOG_STATUSES)
    lines = [
        "-- PROPOSED -- NOT EXECUTED. Generated by scripts/reconcile_historical_candidates.py.",
        "-- Review every row, obtain approval, then change the final ROLLBACK to COMMIT.",
        f"-- FOUND candidates: {len(found)}. NOT_FOUND / LOOKUP_FAILED candidates are not touched.",
        f"-- Records CREATE_USER/{ALREADY_EXISTS} (never SUCCESS): the profile pre-existed in Benivo.",
        "BEGIN;",
        f"SET LOCAL search_path = {schema};",
        "",
    ]

    for row in found:
        eid = row.get("application_eid") or ""

        if not _SAFE_IDENTIFIER.match(eid):
            lines.append(f"-- SKIPPED (unsafe application_eid): {eid!r}")
            continue

        user_id = row.get("benivo_user_id")
        user_id_sql = _sql_text(str(user_id)) if user_id is not None else "NULL"
        assignment_sql = _sql_int_or_null(row.get("benivo_assignment_id"))
        evidence = json.dumps(
            {"source": "historical_reconciliation", "lookup_classification": FOUND,
             "benivo_user_id": user_id, "benivo_assignment_id": row.get("benivo_assignment_id"),
             "checked_at": str(row.get("checked_at"))},
            sort_keys=True,
        )
        guard = (
            f"c.application_eid = {_sql_text(eid)} AND c.benivo_status = {_sql_text(READY_TO_POST)} "
            f"AND NOT EXISTS (SELECT 1 FROM post_log pl WHERE pl.application_eid = c.application_eid "
            f"AND pl.action = {_sql_text(ACTION_CREATE_USER)} AND pl.status IN ({terminal}))"
        )
        lines.extend([
            f"-- {eid}",
            "INSERT INTO post_log (run_id, application_eid, candidate_eid, email, action, status, "
            "benivo_user_id, benivo_assignment_id, response_payload, error_message, posted_at)",
            f"SELECT {_sql_text(run_label)}, c.application_eid, c.candidate_eid, c.email, {_sql_text(ACTION_CREATE_USER)}, "
            f"{_sql_text(ALREADY_EXISTS)}, {user_id_sql}, {assignment_sql}, {_sql_text(evidence)}::jsonb, "
            f"{_sql_text(APPLY_NOTE)}, NOW()",
            f"FROM candidates c WHERE {guard};",
            f"UPDATE candidates c SET benivo_status = {_sql_text(POSTED)}, benivo_user_id = {user_id_sql}, "
            f"benivo_assignment_id = {assignment_sql}, updated_at = NOW()",
            f"WHERE c.application_eid = {_sql_text(eid)} AND c.benivo_status = {_sql_text(READY_TO_POST)} "
            f"AND EXISTS (SELECT 1 FROM post_log pl WHERE pl.application_eid = c.application_eid "
            f"AND pl.action = {_sql_text(ACTION_CREATE_USER)} AND pl.status = {_sql_text(ALREADY_EXISTS)} "
            f"AND pl.run_id = {_sql_text(run_label)});",
            "",
        ])

    lines.append("ROLLBACK;  -- change to COMMIT only after approval")
    return "\n".join(lines) + "\n"


def format_value(value: Any) -> Optional[str]:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)

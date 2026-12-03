"""Read-only selection of the HiBob date-reconciliation cohort and its sent-date history. No business rules here -- see app/services/bob_reconciliation_service.py."""

from datetime import datetime
from typing import Any, Dict, Iterable, List

from app.clients.database_client import db_cursor
from app.models.domain import ACTION_CREATE_USER, ACTION_UPDATE_BOB_DATES, ACTION_UPDATE_BOB_EMPLOYEE_ID, POSTED, SUCCESS

# Prospective cohort only: a case participates iff OUR automation created it
# (CREATE_USER/SUCCESS -- never ALREADY_EXISTS, a case we didn't create) at
# or after HIBOB_RECONCILIATION_GO_LIVE_AT. Historical cases are excluded by
# this predicate alone -- no hard-coded application_eids.
#
# The caseId (benivo_assignment_id) and match email come from that
# CREATE_USER row -- exactly what Benivo holds -- never from a later-synced
# candidates value. ux_benivo_post_terminal_application_action guarantees at
# most one CREATE_USER/SUCCESS row per application_eid, so no fan-out.
#
# benivo_status = POSTED is stable for the whole relocation lifecycle:
# synchronization_service._MARK_OUT_OF_SCOPE_SQL never touches a POSTED row,
# so a Jobvite workflow move never drops a case from this cohort.
COHORT_SQL = """
    SELECT pl.application_eid,
           pl.candidate_eid,
           pl.email,
           pl.benivo_user_id,
           pl.benivo_assignment_id,
           pl.posted_at AS case_created_at
    FROM benivo.post_log pl
    JOIN benivo.candidates c ON c.application_eid = pl.application_eid
    WHERE pl.action = %(action)s
      AND pl.status = %(status)s
      AND pl.posted_at >= %(go_live_at)s
      AND pl.benivo_assignment_id IS NOT NULL
      AND c.benivo_status = %(posted_status)s
    ORDER BY pl.posted_at, pl.application_eid
"""


def get_reconciliation_cohort(go_live_at: datetime) -> List[Dict[str, Any]]:
    with db_cursor() as cur:
        cur.execute(
            COHORT_SQL,
            {"action": ACTION_CREATE_USER, "status": SUCCESS, "go_live_at": go_live_at, "posted_status": POSTED},
        )
        return [dict(row) for row in cur.fetchall()]


# Last-known-sent date state: every SUCCESSFUL date-carrying request this
# automation sent for a case -- the CREATE_USER request (initial
# startDateOfAssignment) and each UPDATE_BOB_DATES PATCH -- replayed by the
# service in this exact order. posted_at is when the row was audited (NOW()
# at insert); id breaks a theoretical tie deterministically. Only SUCCESS
# rows: FAILED attempts never reached Benivo as far as we know and must
# never advance the state. UPDATE_CASE is excluded: it never carries dates.
# UPDATE_BOB_EMPLOYEE_ID rows ride along (one batched query) so the service
# knows which Employee ID was already sent; the date replay ignores them.
DATE_HISTORY_SQL = """
    SELECT application_eid,
           action,
           status,
           request_payload,
           posted_at,
           id
    FROM benivo.post_log
    WHERE application_eid = ANY(%(application_eids)s)
      AND action = ANY(%(actions)s)
      AND status = %(status)s
    ORDER BY application_eid, posted_at, id
"""


def get_successful_date_history(application_eids: Iterable[str]) -> Dict[str, List[Dict[str, Any]]]:
    """application_eid -> its successful CREATE_USER / UPDATE_BOB_DATES / UPDATE_BOB_EMPLOYEE_ID rows, oldest first. One batched query."""
    eids = sorted({eid for eid in application_eids if eid})

    if not eids:
        return {}

    with db_cursor() as cur:
        cur.execute(
            DATE_HISTORY_SQL,
            {"application_eids": eids, "actions": [ACTION_CREATE_USER, ACTION_UPDATE_BOB_DATES, ACTION_UPDATE_BOB_EMPLOYEE_ID], "status": SUCCESS},
        )
        rows = [dict(row) for row in cur.fetchall()]

    history: Dict[str, List[Dict[str, Any]]] = {}

    for row in rows:
        history.setdefault(row["application_eid"], []).append(row)

    return history

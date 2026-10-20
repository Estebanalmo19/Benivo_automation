"""Read-only selection of the HiBob date-reconciliation cohort. No business rules here -- see app/services/bob_reconciliation_service.py."""

from datetime import datetime
from typing import Any, Dict, List

from app.clients.database_client import db_cursor
from app.models.domain import ACTION_CREATE_USER, POSTED, SUCCESS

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

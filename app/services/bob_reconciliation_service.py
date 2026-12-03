"""HiBob -> Benivo Start/End Date and Employee ID reconciliation, with gated and audited Case writes.

Bob is the desired source of the Benivo Case dates:
  raw_work_startdate          -> startDateOfAssignment
  raw_employee_lastdayofwork  -> endDateOfAssignment (only when present)
The Benivo case is the one this automation created: PATCH findBy.caseId is
the benivo_assignment_id stored on the CREATE_USER/SUCCESS post_log row
(Benivo: assignmentId == caseId). It is never rediscovered.

Comparison target = LAST KNOWN SENT STATE, not a live Benivo read. The
Benivo userassignment read endpoint is unreliable (UAT: user=null for cases
we created), so each case's dates are compared with what THIS automation
last successfully sent, rebuilt from benivo.post_log
(reconstruct_last_sent_state()). Accepted limitation: a manual edit made
directly in Benivo is invisible here -- it is only overwritten when Bob
itself changes again.

Confirmed business rules (Mihai, 2026-10-20; Stefania, 2026-10-23):
  - Start Date = the LATEST valid work.startDate among the CURRENT HiBob
    rows of the identified person. work.startDate moves on a
    relocation/transfer; work.originalStartDate is never used. A Start
    Date older than the Benivo case is valid (an existing employee can
    enter Mobility later).
  - End Date   = employee.lastDayOfWork of that SAME selected profile.
  - A null Bob End Date is never a request to clear Benivo's End Date: the
    field is omitted from the PATCH (Benivo: null clears it).

Bob identity (resolve_bob_identity()), exact normalized email only, over
CURRENT-extract rows, decided on DISTINCT hibob_root_id:
  1. root email matches exactly one profile        -> ROOT_EMAIL, unless the
     same email is the private email of a DIFFERENT current profile
                                                   -> MATCH_AMBIGUOUS (CROSS_KEY_CONFLICT)
     root email matches more than one profile      -> MATCH_AMBIGUOUS (MULTIPLE_ROOT_PROFILES)
  2. only when root has zero matches: private email matches exactly one
     profile -> PRIVATE_EMAIL; more than one       -> MATCH_AMBIGUOUS (MULTIPLE_PRIVATE_PROFILES)
  3. neither                                       -> BOB_PROFILE_NOT_FOUND
Private email is NOT unique in HiBob, so these checks never assume it is.

Bob record selection (select_bob_record()) over the identified key's rows,
fully deterministic:
  1. blank email                                   -> MATCH_KEY_MISSING
  2. only current-extract rows participate (rows HiBob no longer returns
     are counted as stale and ignored); none left  -> BOB_PROFILE_NOT_FOUND
  3. rows with a valid start compete; rows with a blank/malformed start
     are counted in diagnostics but never selected. None valid ->
     BOB_START_DATE_INVALID if any start is malformed, else BOB_START_DATE_MISSING
  4. latest valid start wins. Rows tied on that start must agree on Last
     Working Day (same date, both null, or the identical raw value);
     otherwise                                     -> MATCH_AMBIGUOUS
  5. equivalent tied rows give the same reconciliation outcome whichever
     is chosen; the one with the smallest hibob_root_id is reported, so
     the choice never depends on database row order.

Comparison (evaluate_against_last_sent()), calendar dates compared literally:
  Start: SAME / DIFFERENT
  End:   Bob present  -> SAME / DIFFERENT (nothing sent yet counts as DIFFERENT)
         Bob null     -> SAME if no End was ever sent, else NO_BOB_END_DATE
                         (no update, never "clear")
         Bob malformed -> BOB_END_DATE_INVALID (fail closed, nothing sent)
  Result: BOTH_UPDATE_REQUIRED / START_UPDATE_REQUIRED /
          END_UPDATE_REQUIRED / NO_CHANGE, or a fail-closed code.
The PATCH carries ONLY the DIFFERENT fields, as YYYY-MM-DD.

Write gates -- a real PATCH needs ALL of:
  1. HIBOB_RECONCILIATION_GO_LIVE_AT set (otherwise the step does no I/O)
  2. the case inside the prospective cohort (reconciliation_repository)
  3. HIBOB_RECONCILIATION_WRITE_ENABLED = true
  4. BENIVO_DRY_RUN = false
  5. the application_eid authorized by HIBOB_RECONCILIATION_WRITE_APPLICATION_EIDS
     (unset/blank = none; exact token ALL = every eligible case). The
     allowlist only narrows: it never adds a case to the cohort.
Otherwise write_status is DISABLED / DRY_RUN / NOT_ALLOWLISTED and the
report shows exactly what WOULD be sent; the whole cohort is always
evaluated and reported. Every real attempt is audited as one append-only
benivo.post_log row, action UPDATE_BOB_DATES, status SUCCESS (Benivo 2xx)
or FAILED. Only SUCCESS rows advance the last-known-sent state. If Benivo
accepted the PATCH but the SUCCESS audit row cannot be written, the case is
AUDIT_FAILED and logged loudly: the state does not advance, so the next run
re-sends the same idempotent PATCH -- never a falsely advanced state.

Employee ID (evaluate_employee_id() / _sync_employee_id()), independent of
the dates -- an unchanged Start/End Date never prevents it, and it never
changes the date comparison, PATCH or replay:
  raw_work_employeeidincompany -> Case data.employeeId (Clients API Swagger;
  GET returns it, and it reads back equal to the employee-level
  externalEmployeeId on every UAT case checked 2026-12-03). The HiBob
  internal profile id (hibob_root_id) is never sent. Text, outer whitespace
  trimmed, otherwise exact (leading zeros kept).
  Evaluated only once a single HiBob record is selected (same identity and
  ambiguity protections as the dates). Then:
    HiBob value missing                        -> MISSING_IN_BOB (nothing sent; never null)
    UPDATE_BOB_EMPLOYEE_ID/SUCCESS, same value -> ALREADY_SENT (no Benivo call)
    ... with a different value                 -> CONFLICT (reported, not overwritten)
    otherwise                                  -> UPDATE_REQUIRED
  With every write gate open (the same 5 gates and allowlist), an
  UPDATE_REQUIRED case is read with GET /clients/v1/Case/{id} first:
    Benivo already holds the value             -> ALREADY_IN_BENIVO (no PATCH)
    Benivo holds a different non-empty value   -> CONFLICT (no PATCH, warning)
    Benivo empty                               -> PATCH {employeeId} only, then a
       GET read-back; SUCCESS only when the read-back equals the value sent.
  Each real PATCH is audited as one post_log row, action
  UPDATE_BOB_EMPLOYEE_ID (SUCCESS / FAILED). A read failure before the PATCH
  writes no audit row (nothing was sent) and is reported as FAILED.

Every case is isolated: an exception while evaluating or writing one case
becomes that case's UNEXPECTED_ERROR / FAILED and the loop continues.
Step-level failures (config, cohort or history query, HiBob source) raise
or return a non-COMPLETED run; app.main reports them without affecting
sync/classify/post/report. No fuzzy or name-based matching exists anywhere
in this module.
"""

import logging
import re
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any, Dict, FrozenSet, List, Optional, Tuple

from app import config
from app.clients import benivo_client
from app.models import bob_reconciliation as rc
from app.models.domain import ACTION_CREATE_USER, ACTION_UPDATE_BOB_DATES, ACTION_UPDATE_BOB_EMPLOYEE_ID, FAILED, SUCCESS
from app.repositories import hibob_repository, post_log_repository, reconciliation_repository
from app.repositories.hibob_repository import normalize_email
from app.utils.helpers import mask_email

logger = logging.getLogger(__name__)

# Internal parse outcomes, mapped to field-specific result codes by callers.
_MISSING = "MISSING"
_INVALID = "INVALID"

_BOB_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# Benivo startDateOfAssignment/endDateOfAssignment values as WE sent them
# (CREATE_USER / UPDATE_BOB_DATES request payloads) are calendar-date
# business values. Accepted: date-only, or that date at exactly midnight
# with an optional zero fraction and an optional Z / +HH:MM / -HH:MM
# offset. The calendar date is the literal YYYY-MM-DD component -- the
# timestamp is NEVER timezone-converted (converting
# "2026-11-23T00:00:00+01:00" to UTC would shift it to 2026-11-22).
# Anything else (non-midnight time, missing seconds, other shapes) fails
# closed.
_BENIVO_DATE_RE = re.compile(
    r"^(?P<date>\d{4}-\d{2}-\d{2})"
    r"(?:T00:00:00(?:\.0+)?(?P<offset>Z|[+-](?P<oh>\d{2}):(?P<om>\d{2}))?)?$"
)


# --- Pure parsing ---------------------------------------------------------------------

def parse_bob_date(value: Any) -> Tuple[Optional[date], Optional[str]]:
    """HiBob date field ('YYYY-MM-DD', a real calendar date) -> (date, None), or (None, MISSING | INVALID). Copied as-is, never inferred."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None, _MISSING

    if not isinstance(value, str) or not _BOB_DATE_RE.match(value.strip()):
        return None, _INVALID

    try:
        return date.fromisoformat(value.strip()), None
    except ValueError:
        return None, _INVALID


def normalize_benivo_date(value: Any) -> Tuple[Optional[date], Optional[str]]:
    """A Benivo assignment date as sent -> (calendar date, None), or (None, MISSING | INVALID). See _BENIVO_DATE_RE."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None, _MISSING

    if not isinstance(value, str):
        return None, _INVALID

    match = _BENIVO_DATE_RE.match(value.strip())

    if not match:
        return None, _INVALID

    if match.group("oh") is not None and (int(match.group("oh")) > 14 or int(match.group("om")) > 59):
        return None, _INVALID

    try:
        return date.fromisoformat(match.group("date")), None
    except ValueError:
        return None, _INVALID


# --- Bob record selection ---------------------------------------------------------------

@dataclass
class BobSelection:
    status: str
    records_found: int = 0
    records_without_valid_start: int = 0
    stale_records_ignored: int = 0
    row: Optional[Dict[str, Any]] = None
    start_date: Optional[date] = None
    end_date: Optional[date] = None
    end_date_invalid: bool = False


def _end_key(row: Dict[str, Any]) -> Any:
    """Equivalence key for Last Working Day among start-tied rows: the date, None, or the exact raw malformed value."""
    parsed, error = parse_bob_date(row.get("raw_employee_lastdayofwork"))

    if error == _INVALID:
        return (_INVALID, str(row.get("raw_employee_lastdayofwork")).strip())

    return parsed


def select_bob_record(rows: List[Dict[str, Any]]) -> BobSelection:
    """Deterministic latest-valid-Start-Date selection over one email's HiBob rows. See the module docstring, steps 2-5."""
    current = [row for row in rows if row.get("in_latest_extract") is True]
    stale = len(rows) - len(current)

    if not current:
        return BobSelection(status=rc.BOB_PROFILE_NOT_FOUND, stale_records_ignored=stale)

    parsed = [(row, *parse_bob_date(row.get("raw_work_startdate"))) for row in current]
    valid = [(row, start) for row, start, _error in parsed if start is not None]
    selection = BobSelection(
        status=rc.MATCH_SELECTED,
        records_found=len(current),
        records_without_valid_start=len(current) - len(valid),
        stale_records_ignored=stale,
    )

    if not valid:
        any_invalid = any(error == _INVALID for _row, _start, error in parsed)
        selection.status = rc.BOB_START_DATE_INVALID if any_invalid else rc.BOB_START_DATE_MISSING
        return selection

    latest = max(start for _row, start in valid)
    tied = [row for row, start in valid if start == latest]

    if len({_end_key(row) for row in tied}) > 1:
        selection.status = rc.MATCH_AMBIGUOUS
        selection.start_date = latest
        return selection

    chosen = min(tied, key=lambda row: str(row.get("hibob_root_id") or ""))
    end_date, end_error = parse_bob_date(chosen.get("raw_employee_lastdayofwork"))

    selection.row = chosen
    selection.start_date = latest
    selection.end_date = end_date
    selection.end_date_invalid = end_error == _INVALID
    return selection


# --- Bob identity resolution --------------------------------------------------------------

@dataclass
class BobIdentity:
    match_key: Optional[str] = None  # set iff exactly one HiBob person was identified
    rows: Optional[List[Dict[str, Any]]] = None  # that key's rows (current + stale) for select_bob_record()
    status: Optional[str] = None  # MATCH_AMBIGUOUS / BOB_PROFILE_NOT_FOUND when unresolved
    ambiguity_reason: Optional[str] = None
    profiles_found: int = 0  # distinct current profiles behind an ambiguity
    stale_records_ignored: int = 0


def _current_profile_ids(rows: List[Dict[str, Any]]) -> set:
    return {row.get("hibob_root_id") for row in rows if row.get("in_latest_extract") is True}


def resolve_bob_identity(rows: List[Dict[str, Any]]) -> BobIdentity:
    """Root email first, private email only when root has zero current matches; fail closed on any doubt. See the module docstring."""
    root_rows = [row for row in rows if row.get("match_key") == rc.BOB_MATCH_KEY_ROOT_EMAIL]
    private_rows = [row for row in rows if row.get("match_key") == rc.BOB_MATCH_KEY_PRIVATE_EMAIL]
    root_ids = _current_profile_ids(root_rows)
    private_ids = _current_profile_ids(private_rows)

    if len(root_ids) > 1:
        return BobIdentity(status=rc.MATCH_AMBIGUOUS, ambiguity_reason=rc.AMBIGUITY_MULTIPLE_ROOT_PROFILES, profiles_found=len(root_ids))

    if root_ids:
        if private_ids - root_ids:
            return BobIdentity(
                status=rc.MATCH_AMBIGUOUS, ambiguity_reason=rc.AMBIGUITY_CROSS_KEY_CONFLICT, profiles_found=len(root_ids | private_ids)
            )
        return BobIdentity(match_key=rc.BOB_MATCH_KEY_ROOT_EMAIL, rows=root_rows)

    if len(private_ids) > 1:
        return BobIdentity(status=rc.MATCH_AMBIGUOUS, ambiguity_reason=rc.AMBIGUITY_MULTIPLE_PRIVATE_PROFILES, profiles_found=len(private_ids))

    if private_ids:
        return BobIdentity(match_key=rc.BOB_MATCH_KEY_PRIVATE_EMAIL, rows=private_rows)

    # A profile can appear under both keys; count each stale profile once.
    stale = {row.get("hibob_root_id") for row in rows if row.get("in_latest_extract") is not True}
    return BobIdentity(status=rc.BOB_PROFILE_NOT_FOUND, stale_records_ignored=len(stale))


# --- Last-known-sent state ---------------------------------------------------------------

_START_FIELD = "startDateOfAssignment"
_END_FIELD = "endDateOfAssignment"


@dataclass
class LastKnownSentState:
    """The Case dates THIS automation last successfully sent to Benivo -- rebuilt from our own audit history, never read from Benivo."""
    start_date: Optional[date] = None
    end_date: Optional[date] = None  # None = no End Date ever sent
    source_action: Optional[str] = None  # the audit row that last changed the state
    source_posted_at: Optional[datetime] = None
    error: Optional[str] = None  # set -> not trustworthy; the case fails closed


def _sent_date_fields(row: Dict[str, Any]) -> Dict[str, Any]:
    """
    Where each audited request carries its dates:
      CREATE_USER      -> request_payload.startDateOfAssignment (top level;
                          posting_service.build_benivo_payload()). It never
                          sends an End Date (none in any real row, 2026-10-23).
      UPDATE_BOB_DATES -> request_payload.data.{startDateOfAssignment,endDateOfAssignment}
                          (build_bob_dates_patch_payload()).
    """
    payload = row.get("request_payload") or {}

    if row.get("action") == ACTION_UPDATE_BOB_DATES:
        payload = payload.get("data") or {}

    return {key: payload[key] for key in (_START_FIELD, _END_FIELD) if key in payload}


def _replay_sort_key(row: Dict[str, Any]) -> Tuple[datetime, int]:
    return (row["posted_at"], row.get("id") or 0)


def reconstruct_last_sent_state(history: List[Dict[str, Any]]) -> LastKnownSentState:
    """
    Replays one case's successful CREATE_USER + UPDATE_BOB_DATES audit rows
    in posted_at order (id breaks ties). The CREATE_USER request is the base
    state; each later PATCH replaces only the fields it actually carried --
    an omitted field keeps its previous value. Rows that are not SUCCESS,
    or are any other action, never touch the state (the repository already
    filters them; this re-checks so the rule holds for any input).
    """
    rows = sorted(
        (
            row for row in history
            if row.get("status") == SUCCESS and row.get("action") in (ACTION_CREATE_USER, ACTION_UPDATE_BOB_DATES)
        ),
        key=_replay_sort_key,
    )
    state = LastKnownSentState()

    if not any(row["action"] == ACTION_CREATE_USER for row in rows):
        state.error = "No successful CREATE_USER audit row for this case."
        return state

    for row in rows:
        fields = _sent_date_fields(row)

        if _START_FIELD in fields:
            state.start_date, start_error = normalize_benivo_date(fields[_START_FIELD])

            if start_error:
                state.error = f"Unusable {_START_FIELD} in {row['action']} audit row ({start_error})."
                return state

        if _END_FIELD in fields:
            if fields[_END_FIELD] is None:
                state.end_date = None  # an explicit null we sent cleared it (never sent by this module)
            else:
                state.end_date, end_error = normalize_benivo_date(fields[_END_FIELD])

                if end_error:
                    state.error = f"Unusable {_END_FIELD} in {row['action']} audit row ({end_error})."
                    return state

        if fields:
            state.source_action = row["action"]
            state.source_posted_at = row["posted_at"]

    if state.start_date is None:
        state.error = "No Start Date in the successful audit history."

    return state


# --- Comparison and minimal PATCH -------------------------------------------------------------

def compare_end_dates(bob_end: Optional[date], last_sent_end: Optional[date]) -> str:
    """
    Bob End null is never a request to clear Benivo: it is SAME only when
    we never sent an End Date, otherwise NO_BOB_END_DATE (the End field is
    then simply left out of any PATCH).
    """
    if bob_end is None:
        return rc.COMPARISON_NO_BOB_END_DATE if last_sent_end is not None else rc.COMPARISON_SAME

    return rc.COMPARISON_SAME if bob_end == last_sent_end else rc.COMPARISON_DIFFERENT


def combine_comparisons(start_comparison: str, end_comparison: str) -> str:
    start_differs = start_comparison == rc.COMPARISON_DIFFERENT
    end_differs = end_comparison == rc.COMPARISON_DIFFERENT

    if start_differs and end_differs:
        return rc.BOTH_UPDATE_REQUIRED

    if start_differs:
        return rc.START_UPDATE_REQUIRED

    if end_differs:
        return rc.END_UPDATE_REQUIRED

    return rc.NO_CHANGE


def _as_int(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None

    if isinstance(value, int):
        return value

    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())

    return None


def build_bob_dates_patch_payload(case_id: Any, start_date: Optional[date], end_date: Optional[date]) -> Dict[str, Any]:
    """
    PATCH /clients/v1/Case body (contract confirmed by Benivo Integration):
    findBy.caseId = the stored assignmentId; data carries ONLY the fields
    being changed, as YYYY-MM-DD (omitted = unchanged in Benivo). A None
    date is OMITTED, never sent as null: null End clears Benivo's End Date
    and null Start is rejected with HTTP 400.
    """
    target = _as_int(case_id)

    if target is None:
        raise ValueError(f"Invalid Benivo caseId: {case_id!r}")

    data: Dict[str, Any] = {}

    if start_date is not None:
        data[_START_FIELD] = start_date.isoformat()

    if end_date is not None:
        data[_END_FIELD] = end_date.isoformat()

    if not data:
        raise ValueError("A Bob dates PATCH needs at least one changed date.")

    return {"findBy": {"caseId": target}, "data": data}


# --- Employee ID (independent of the dates) ----------------------------------------------------

_EMPLOYEE_ID_FIELD = "employeeId"


def normalize_employee_id(value: Any) -> Optional[str]:
    """Employee ID as text: outer whitespace trimmed, otherwise exact (leading zeros kept). None when absent, blank or not text."""
    if not isinstance(value, str):
        return None

    return value.strip() or None


def last_sent_employee_id(history: List[Dict[str, Any]]) -> Optional[str]:
    """The Employee ID carried by this case's latest UPDATE_BOB_EMPLOYEE_ID/SUCCESS row, else None."""
    rows = sorted(
        (row for row in history if row.get("status") == SUCCESS and row.get("action") == ACTION_UPDATE_BOB_EMPLOYEE_ID),
        key=_replay_sort_key,
    )
    sent = None

    for row in rows:
        data = (row.get("request_payload") or {}).get("data") or {}
        sent = normalize_employee_id(data.get(_EMPLOYEE_ID_FIELD)) or sent

    return sent


def evaluate_employee_id(result: rc.BobReconciliationResult, selection: BobSelection, history: List[Dict[str, Any]]) -> None:
    """
    Pure: sets bob_employee_id / employee_id_result (and the provisional
    employee_id_write_status for outcomes that never write) from the SELECTED
    HiBob record and our own audit history. UPDATE_REQUIRED leaves the write
    status to the caller's gates. See the module docstring.
    """
    bob_value = normalize_employee_id(selection.row.get("raw_work_employeeidincompany"))
    result.bob_employee_id = bob_value

    if bob_value is None:
        result.employee_id_result = rc.EMPLOYEE_ID_MISSING_IN_BOB
        result.employee_id_write_status = rc.WRITE_NOT_REQUIRED
        return

    sent = last_sent_employee_id(history)

    if sent == bob_value:
        result.employee_id_result = rc.EMPLOYEE_ID_ALREADY_SENT
        result.employee_id_write_status = rc.WRITE_NOT_REQUIRED
        result.benivo_employee_id = sent
    elif sent is not None:
        result.employee_id_result = rc.EMPLOYEE_ID_CONFLICT
        result.employee_id_write_status = rc.WRITE_BLOCKED
        result.benivo_employee_id = sent
        result.employee_id_error = "HiBob Employee ID differs from the one already sent to Benivo; not overwritten."
    else:
        result.employee_id_result = rc.EMPLOYEE_ID_UPDATE_REQUIRED


def build_employee_id_patch_payload(case_id: Any, employee_id: Any) -> Dict[str, Any]:
    """PATCH /clients/v1/Case body carrying ONLY data.employeeId. Never null/empty: raises instead."""
    target = _as_int(case_id)

    if target is None:
        raise ValueError(f"Invalid Benivo caseId: {case_id!r}")

    value = normalize_employee_id(employee_id)

    if value is None:
        raise ValueError("An Employee ID PATCH needs a non-empty Employee ID.")

    return {"findBy": {"caseId": target}, "data": {_EMPLOYEE_ID_FIELD: value}}


# --- Per-case evaluation ---------------------------------------------------------------------

def _new_result(case: Dict[str, Any], checked_at: datetime) -> rc.BobReconciliationResult:
    return rc.BobReconciliationResult(
        application_eid=case.get("application_eid"),
        benivo_assignment_id=case.get("benivo_assignment_id"),
        benivo_user_id=case.get("benivo_user_id"),
        email_masked=mask_email(case.get("email")),
        case_created_at=case.get("case_created_at"),
        checked_at=checked_at,
    )


def evaluate_bob_side(
    case: Dict[str, Any], profiles_by_email: Dict[str, List[Dict[str, Any]]], checked_at: datetime
) -> Tuple[rc.BobReconciliationResult, Optional[BobSelection]]:
    """
    Returns (result, selection). A non-None result.result means evaluation
    is finished (fail closed, nothing compared or sent). Otherwise a Bob
    record was selected and the case proceeds to the last-sent comparison.
    """
    result = _new_result(case, checked_at)
    key = normalize_email(case.get("email"))

    if not key:
        result.match_status = result.result = rc.MATCH_KEY_MISSING
        return result, None

    identity = resolve_bob_identity(profiles_by_email.get(key) or [])

    if identity.match_key is None:
        result.match_status = result.result = identity.status
        result.error_reason = identity.ambiguity_reason
        result.bob_records_found = identity.profiles_found
        result.bob_stale_records_ignored = identity.stale_records_ignored
        return result, None

    result.bob_match_key = identity.match_key
    selection = select_bob_record(identity.rows)
    result.match_status = selection.status
    result.bob_records_found = selection.records_found
    result.bob_records_without_valid_start = selection.records_without_valid_start
    result.bob_stale_records_ignored = selection.stale_records_ignored
    result.selected_bob_start_date = selection.start_date.isoformat() if selection.start_date else None

    if selection.status != rc.MATCH_SELECTED:
        result.result = selection.status
        return result, None

    result.selected_hibob_id = selection.row.get("hibob_root_id")
    raw_end = selection.row.get("raw_employee_lastdayofwork")
    result.selected_bob_last_working_day = selection.end_date.isoformat() if selection.end_date else (raw_end if selection.end_date_invalid else None)
    return result, selection


def evaluate_against_last_sent(
    result: rc.BobReconciliationResult, selection: BobSelection, state: LastKnownSentState
) -> Optional[Dict[str, Any]]:
    """
    Compares the selected Bob record with the last-known-sent state and
    returns the minimal PATCH payload when an update is required (None
    otherwise). Pure: sets comparison/result fields and the provisional
    write_status (NOT_REQUIRED / BLOCKED); the caller applies the gates.
    """
    result.last_sent_start_date = state.start_date.isoformat() if state.start_date else None
    result.last_sent_end_date = state.end_date.isoformat() if state.end_date else None
    result.last_sent_source_action = state.source_action
    result.last_sent_at = state.source_posted_at

    if state.error:
        result.result = rc.LAST_SENT_STATE_INVALID
        result.error_reason = state.error
        result.write_status = rc.WRITE_BLOCKED
        return None

    result.start_comparison = rc.COMPARISON_SAME if selection.start_date == state.start_date else rc.COMPARISON_DIFFERENT

    if selection.end_date_invalid:
        result.result = rc.BOB_END_DATE_INVALID
        result.error_reason = "Selected HiBob record has a malformed Last Working Day; nothing is sent."
        result.write_status = rc.WRITE_BLOCKED
        return None

    result.end_comparison = compare_end_dates(selection.end_date, state.end_date)
    result.result = combine_comparisons(result.start_comparison, result.end_comparison)

    if result.result == rc.NO_CHANGE:
        result.write_status = rc.WRITE_NOT_REQUIRED
        return None

    payload = build_bob_dates_patch_payload(
        result.benivo_assignment_id,
        selection.start_date if result.start_comparison == rc.COMPARISON_DIFFERENT else None,
        selection.end_date if result.end_comparison == rc.COMPARISON_DIFFERENT else None,
    )
    result.patch_fields = ",".join(payload["data"])
    return payload


def evaluate_case(
    case: Dict[str, Any],
    profiles_by_email: Dict[str, List[Dict[str, Any]]],
    history_by_eid: Dict[str, List[Dict[str, Any]]],
    checked_at: datetime,
) -> Tuple[rc.BobReconciliationResult, Optional[Dict[str, Any]]]:
    """(result, date PATCH payload or None). No I/O. The Employee ID outcome is set on result (evaluate_employee_id())."""
    result, selection = evaluate_bob_side(case, profiles_by_email, checked_at)

    if selection is None:
        result.write_status = rc.WRITE_BLOCKED
        result.employee_id_write_status = rc.WRITE_BLOCKED
        return result, None

    history = history_by_eid.get(case.get("application_eid")) or []
    evaluate_employee_id(result, selection, history)
    state = reconstruct_last_sent_state(history)
    return result, evaluate_against_last_sent(result, selection, state)


def _short_error(exc: Exception) -> str:
    return f"{type(exc).__name__}: {str(exc)[:150]}"


# --- Write gates and audited PATCH -------------------------------------------------------------

def resolve_write_mode() -> str:
    """Gates 3 and 4 (gates 1 and 2 are the step's go-live and the cohort itself). Read once per run."""
    if not config.hibob_reconciliation_write_enabled():
        return rc.WRITE_MODE_DISABLED

    if config.is_dry_run():
        return rc.WRITE_MODE_DRY_RUN

    return rc.WRITE_MODE_ENABLED


_WRITE_STATUS_FOR_CLOSED_MODE = {rc.WRITE_MODE_DISABLED: rc.WRITE_DISABLED, rc.WRITE_MODE_DRY_RUN: rc.WRITE_DRY_RUN}


def is_write_authorized(application_eid: Any, allowlist: FrozenSet[str]) -> bool:
    """Gate 5. Empty allowlist -> nobody; the exact ALL token -> everybody; otherwise an exact application_eid match."""
    if config.RECONCILIATION_WRITE_ALL in allowlist:
        return True

    return isinstance(application_eid, str) and application_eid in allowlist


def _describe_allowlist(allowlist: FrozenSet[str]) -> str:
    return ",".join(sorted(allowlist))


def build_bob_dates_post_log_insert(
    run_id: str, case: Dict[str, Any], payload: Dict[str, Any], response: Dict[str, Any], action: str = ACTION_UPDATE_BOB_DATES
) -> Dict[str, Any]:
    """
    Pure: one append-only benivo.post_log row (action UPDATE_BOB_DATES, or
    UPDATE_BOB_EMPLOYEE_ID for the Employee ID PATCH) for one real PATCH attempt, in the same column shape as posting_service's
    CREATE_USER/UPDATE_CASE rows. request_payload is the exact body sent --
    the last-known-sent replay reads it back. status is SUCCESS only for a
    Benivo 2xx without hasError (benivo_client.update_case()).
    """
    return {
        "run_id": run_id,
        "application_eid": case["application_eid"],
        "candidate_eid": case.get("candidate_eid"),
        "email": case.get("email"),
        "action": action,
        "status": SUCCESS if response.get("success") else FAILED,
        "is_vip": None,
        "policy_name": None,
        "policy_api_value": None,
        "benivo_user_id": case.get("benivo_user_id"),
        "benivo_assignment_id": case.get("benivo_assignment_id"),
        "benivo_profile_url": None,
        "request_payload": payload,
        "response_payload": response.get("raw_response"),
        "error_message": response.get("error"),
        "execution_date": None,
        "effective_start_date": None,
        "start_date_source": None,
        "http_status_code": response.get("status_code"),
    }


def _patch_and_audit(access_token: str, run_id: str, result: rc.BobReconciliationResult, case: Dict[str, Any], payload: Dict[str, Any]) -> None:
    """One case: PATCH, then one audit row recording the real outcome. Never raises for Benivo/audit failures."""
    result.write_attempted = True

    try:
        response = benivo_client.update_case(access_token, payload)
    except Exception as exc:  # transport error, non-JSON body, ...: the outcome is unknown -> FAILED, never SUCCESS
        response = {"success": False, "status_code": None, "raw_response": None, "error": _short_error(exc)}

    succeeded = bool(response.get("success"))
    result.http_status_code = response.get("status_code")

    try:
        post_log_repository.record_post_log_row(build_bob_dates_post_log_insert(run_id, case, payload, response))
    except Exception as exc:
        if succeeded:
            logger.critical(
                "HiBob date reconciliation: Benivo ACCEPTED the Case PATCH for application_eid=%s (caseId=%s, fields=%s) "
                "but the UPDATE_BOB_DATES/SUCCESS audit row could NOT be written (%s). Last-known-sent state not "
                "advanced; the next run will re-send the same PATCH.",
                result.application_eid, result.benivo_assignment_id, result.patch_fields, type(exc).__name__,
            )
            result.write_status = rc.WRITE_AUDIT_FAILED
            result.write_error = f"PATCH succeeded; audit insert failed ({_short_error(exc)})."
        else:
            logger.error(
                "HiBob date reconciliation: Case PATCH failed for application_eid=%s and its FAILED audit row could not be written (%s).",
                result.application_eid, type(exc).__name__,
            )
            result.write_status = rc.WRITE_FAILED
            result.write_error = f"{response.get('error')}; audit insert failed ({_short_error(exc)})."
        return

    if succeeded:
        result.write_status = rc.WRITE_SUCCESS
        logger.info(
            "HiBob date reconciliation: Case PATCH SUCCESS for application_eid=%s (caseId=%s, fields=%s, http_status_code=%s).",
            result.application_eid, result.benivo_assignment_id, result.patch_fields, result.http_status_code,
        )
    else:
        result.write_status = rc.WRITE_FAILED
        result.write_error = response.get("error") or "Benivo Case PATCH failed."
        logger.error(
            "HiBob date reconciliation: Case PATCH FAILED for application_eid=%s (caseId=%s, http_status_code=%s).",
            result.application_eid, result.benivo_assignment_id, result.http_status_code,
        )


def _employee_id_failure(result: rc.BobReconciliationResult, error: str) -> None:
    result.employee_id_write_status = rc.WRITE_FAILED
    result.employee_id_error = error
    logger.error(
        "HiBob Employee ID reconciliation FAILED for application_eid=%s (caseId=%s): %s",
        result.application_eid, result.benivo_assignment_id, error,
    )


def _sync_employee_id(access_token: str, run_id: str, result: rc.BobReconciliationResult, case: Dict[str, Any]) -> None:
    """
    One UPDATE_REQUIRED case with every gate open: GET, then (only when
    Benivo's employeeId is empty) PATCH + GET read-back + one audit row.
    Never raises for Benivo/audit failures. See the module docstring.
    """
    read = benivo_client.get_case(access_token, result.benivo_assignment_id)

    if not read["success"]:
        _employee_id_failure(result, f"Benivo case read failed before the Employee ID write; nothing sent: {read['error']}")
        return

    current = normalize_employee_id((read["case"] or {}).get(_EMPLOYEE_ID_FIELD))
    result.benivo_employee_id = current

    if current == result.bob_employee_id:
        result.employee_id_result = rc.EMPLOYEE_ID_ALREADY_IN_BENIVO
        result.employee_id_write_status = rc.WRITE_NOT_REQUIRED
        return

    if current is not None:
        result.employee_id_result = rc.EMPLOYEE_ID_CONFLICT
        result.employee_id_write_status = rc.WRITE_BLOCKED
        result.employee_id_error = "Benivo already holds a different Employee ID; not overwritten."
        logger.warning(
            "HiBob Employee ID CONFLICT for application_eid=%s (caseId=%s): Benivo holds a different non-empty "
            "Employee ID; not overwritten.",
            result.application_eid, result.benivo_assignment_id,
        )
        return

    payload = build_employee_id_patch_payload(result.benivo_assignment_id, result.bob_employee_id)
    result.employee_id_write_attempted = True

    try:
        response = benivo_client.update_case(access_token, payload)
    except Exception as exc:  # outcome unknown -> FAILED, never SUCCESS
        response = {"success": False, "status_code": None, "raw_response": None, "error": _short_error(exc)}

    if response.get("success"):
        # A 204 is not proof: Benivo ignores unknown properties with a 204.
        verify = benivo_client.get_case(access_token, result.benivo_assignment_id)
        error = None

        if not verify["success"]:
            error = f"Employee ID PATCH returned HTTP {response.get('status_code')} but read-back failed: {verify['error']}"
        elif normalize_employee_id((verify["case"] or {}).get(_EMPLOYEE_ID_FIELD)) != result.bob_employee_id:
            error = "Employee ID verification mismatch: read-back value differs from the value sent."

        response = {
            "success": error is None,
            "status_code": response.get("status_code"),
            "raw_response": {
                "patch_response": response.get("raw_response"),
                "verification": {"read_back_http_status": verify["status_code"], "verified": error is None},
            },
            "error": error,
        }

    succeeded = bool(response.get("success"))
    result.employee_id_http_status_code = response.get("status_code")

    try:
        post_log_repository.record_post_log_row(
            build_bob_dates_post_log_insert(run_id, case, payload, response, action=ACTION_UPDATE_BOB_EMPLOYEE_ID)
        )
    except Exception as exc:
        if succeeded:
            logger.critical(
                "HiBob Employee ID: Benivo holds the verified Employee ID for application_eid=%s (caseId=%s) but the "
                "UPDATE_BOB_EMPLOYEE_ID/SUCCESS audit row could NOT be written (%s). The next run reads it back as "
                "ALREADY_IN_BENIVO.",
                result.application_eid, result.benivo_assignment_id, type(exc).__name__,
            )
            result.employee_id_write_status = rc.WRITE_AUDIT_FAILED
            result.employee_id_error = f"PATCH verified; audit insert failed ({_short_error(exc)})."
        else:
            _employee_id_failure(result, f"{response.get('error')}; audit insert failed ({_short_error(exc)}).")
        return

    if succeeded:
        result.employee_id_write_status = rc.WRITE_SUCCESS
        result.benivo_employee_id = result.bob_employee_id
        logger.info(
            "HiBob Employee ID: Case PATCH SUCCESS (verified) for application_eid=%s (caseId=%s, http_status_code=%s).",
            result.application_eid, result.benivo_assignment_id, result.employee_id_http_status_code,
        )
    else:
        _employee_id_failure(result, response.get("error") or "Benivo Case PATCH failed.")


def _execute_writes(
    pending: List[Tuple[rc.BobReconciliationResult, Dict[str, Any], Dict[str, Any]]],
    run_id: str,
    pending_employee_ids: Optional[List[Tuple[rc.BobReconciliationResult, Dict[str, Any]]]] = None,
) -> None:
    """One token for the whole step, fetched only when a write is actually due. Each case (and each write kind) is isolated."""
    pending_employee_ids = pending_employee_ids or []

    try:
        access_token = benivo_client.get_access_token()
    except Exception as exc:
        logger.error("HiBob date reconciliation: Benivo token request failed (%s); no PATCH sent.", type(exc).__name__)
        for result, _case, _payload in pending:
            result.write_status = rc.WRITE_FAILED
            result.write_error = f"Benivo token request failed ({type(exc).__name__}); no PATCH sent."
        for result, _case in pending_employee_ids:
            result.employee_id_write_status = rc.WRITE_FAILED
            result.employee_id_error = f"Benivo token request failed ({type(exc).__name__}); no PATCH sent."
        return

    for result, case, payload in pending:
        try:
            _patch_and_audit(access_token, run_id, result, case, payload)
        except Exception as exc:  # defensive: one case can never stop the next
            logger.exception("HiBob date reconciliation: unexpected write error for application_eid=%s.", result.application_eid)
            result.write_status = rc.WRITE_FAILED
            result.write_error = _short_error(exc)

    for result, case in pending_employee_ids:
        try:
            _sync_employee_id(access_token, run_id, result, case)
        except Exception as exc:  # defensive: one case can never stop the next
            logger.exception("HiBob Employee ID: unexpected write error for application_eid=%s.", result.application_eid)
            result.employee_id_write_status = rc.WRITE_FAILED
            result.employee_id_error = _short_error(exc)


# --- Step orchestration ------------------------------------------------------------------------

def reconcile_bob_dates(run_id: str) -> rc.BobReconciliationRun:
    """
    The reconciliation step called by "app.main run" after posting. Unset
    HIBOB_RECONCILIATION_GO_LIVE_AT -> DISABLED with no I/O at all. A
    malformed setting or a cohort/history query failure raises (app.main
    turns it into a FAILED step); a HiBob source failure returns
    BOB_SOURCE_UNAVAILABLE. Per-case problems never abort the loop.
    run_id tags the UPDATE_BOB_DATES audit rows of this execution.
    """
    go_live_at = config.hibob_reconciliation_go_live_at()

    if go_live_at is None:
        logger.info("HiBob date reconciliation DISABLED (HIBOB_RECONCILIATION_GO_LIVE_AT not set).")
        return rc.BobReconciliationRun(status=rc.STEP_DISABLED)

    write_mode = resolve_write_mode()
    allowlist = config.hibob_reconciliation_write_application_eids()
    checked_at = datetime.now(timezone.utc)
    cohort = reconciliation_repository.get_reconciliation_cohort(go_live_at)
    cohort_eids = {case.get("application_eid") for case in cohort}
    outside = sorted(allowlist - cohort_eids - {config.RECONCILIATION_WRITE_ALL})
    logger.info(
        "HiBob date reconciliation: %d case(s) created at/after %s; write mode %s; write allowlist %s.",
        len(cohort), go_live_at.isoformat(), write_mode, _describe_allowlist(allowlist) or "(none)",
    )

    if outside:
        logger.warning(
            "HiBob date reconciliation: allowlisted application_eid(s) not in the reconciliation cohort, never written: %s",
            ", ".join(outside),
        )

    run_info = {
        "go_live_at": go_live_at,
        "write_mode": write_mode,
        "write_allowlist": _describe_allowlist(allowlist),
        "allowlisted_outside_cohort": outside,
    }

    if not cohort:
        return rc.BobReconciliationRun(status=rc.STEP_COMPLETED, **run_info)

    try:
        profiles_by_email = hibob_repository.get_profiles_by_emails(case.get("email") for case in cohort)
    except Exception as exc:
        logger.error("HiBob date reconciliation: HiBob source unavailable (%s). No case evaluated.", type(exc).__name__)
        return rc.BobReconciliationRun(status=rc.STEP_BOB_SOURCE_UNAVAILABLE, error=_short_error(exc), **run_info)

    history_by_eid = reconciliation_repository.get_successful_date_history(case.get("application_eid") for case in cohort)

    results: List[rc.BobReconciliationResult] = []
    pending: List[Tuple[rc.BobReconciliationResult, Dict[str, Any], Dict[str, Any]]] = []
    pending_employee_ids: List[Tuple[rc.BobReconciliationResult, Dict[str, Any]]] = []

    for case in cohort:
        try:
            result, payload = evaluate_case(case, profiles_by_email, history_by_eid, checked_at)
        except Exception as exc:
            logger.exception("HiBob date reconciliation: unexpected error for application_eid=%s.", case.get("application_eid"))
            result = _new_result(case, checked_at)
            result.result = rc.UNEXPECTED_ERROR
            result.error_reason = _short_error(exc)
            result.write_status = rc.WRITE_BLOCKED
            result.employee_id_write_status = rc.WRITE_BLOCKED
            payload = None

        results.append(result)

        # Employee ID: same gates, decided independently of the date outcome.
        if result.employee_id_result == rc.EMPLOYEE_ID_UPDATE_REQUIRED:
            if write_mode != rc.WRITE_MODE_ENABLED:
                result.employee_id_write_status = _WRITE_STATUS_FOR_CLOSED_MODE[write_mode]
            elif not is_write_authorized(result.application_eid, allowlist):
                result.employee_id_write_status = rc.WRITE_NOT_ALLOWLISTED
            else:
                pending_employee_ids.append((result, case))

        if payload is None:
            continue

        if write_mode != rc.WRITE_MODE_ENABLED:
            result.write_status = _WRITE_STATUS_FOR_CLOSED_MODE[write_mode]
        elif not is_write_authorized(result.application_eid, allowlist):
            result.write_status = rc.WRITE_NOT_ALLOWLISTED
        else:
            pending.append((result, case, payload))

    if pending or pending_employee_ids:
        _execute_writes(pending, run_id, pending_employee_ids)

    logger.info(
        "HiBob date reconciliation results: %s; write status: %s",
        dict(sorted(Counter(r.result for r in results).items())),
        dict(sorted(Counter(r.write_status for r in results).items())),
    )
    logger.info(
        "HiBob Employee ID results: %s; write status: %s",
        dict(sorted(Counter(r.employee_id_result for r in results).items())),
        dict(sorted(Counter(str(r.employee_id_write_status) for r in results).items())),
    )
    return rc.BobReconciliationRun(status=rc.STEP_COMPLETED, results=results, **run_info)


def summarize_run(run: rc.BobReconciliationRun) -> Dict[str, Any]:
    """Operator-facing counts for one run (logged by "app.main reconcile"). Pure."""
    results = Counter(r.result for r in run.results)
    writes = Counter(r.write_status for r in run.results)
    employee_ids = Counter(r.employee_id_result for r in run.results)
    employee_id_writes = Counter(r.employee_id_write_status for r in run.results)
    return {
        "status": run.status,
        "write_mode": run.write_mode,
        "write_allowlist": run.write_allowlist if run.write_allowlist else "(none)",
        "allowlisted_outside_cohort": list(run.allowlisted_outside_cohort),
        "cohort_evaluated": len(run.results),
        "no_change": results[rc.NO_CHANGE],
        "start_update_required": results[rc.START_UPDATE_REQUIRED],
        "end_update_required": results[rc.END_UPDATE_REQUIRED],
        "both_update_required": results[rc.BOTH_UPDATE_REQUIRED],
        "bob_profile_not_found": results[rc.BOB_PROFILE_NOT_FOUND],
        "match_ambiguous": results[rc.MATCH_AMBIGUOUS],
        "other_blocked": writes[rc.WRITE_BLOCKED] - results[rc.BOB_PROFILE_NOT_FOUND] - results[rc.MATCH_AMBIGUOUS],
        "writes_disabled": writes[rc.WRITE_DISABLED],
        "writes_dry_run": writes[rc.WRITE_DRY_RUN],
        "not_allowlisted": writes[rc.WRITE_NOT_ALLOWLISTED],
        "writes_attempted": sum(1 for r in run.results if r.write_attempted),
        "writes_succeeded": writes[rc.WRITE_SUCCESS],
        "writes_failed": writes[rc.WRITE_FAILED],
        "writes_audit_failed": writes[rc.WRITE_AUDIT_FAILED],
        "employee_id_update_required": employee_ids[rc.EMPLOYEE_ID_UPDATE_REQUIRED],
        "employee_id_already_synchronized": employee_ids[rc.EMPLOYEE_ID_ALREADY_SENT] + employee_ids[rc.EMPLOYEE_ID_ALREADY_IN_BENIVO],
        "employee_id_missing_in_bob": employee_ids[rc.EMPLOYEE_ID_MISSING_IN_BOB],
        "employee_id_conflict": employee_ids[rc.EMPLOYEE_ID_CONFLICT],
        "employee_id_writes_attempted": sum(1 for r in run.results if r.employee_id_write_attempted),
        "employee_id_writes_succeeded": employee_id_writes[rc.WRITE_SUCCESS],
        "employee_id_writes_failed": employee_id_writes[rc.WRITE_FAILED],
    }

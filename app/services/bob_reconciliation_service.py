"""HiBob -> Benivo Start/End Date reconciliation -- READ-ONLY OBSERVATION MODE.

This module only READS -- the reconciliation cohort (benivo.post_log +
benivo.candidates), hibob_etl.employees, and the live Benivo assignment via
the user-lookup endpoint -- then compares and reports. It never calls a
Benivo write endpoint, never writes HiBob, and never writes
benivo.post_log or benivo.candidates. *_UPDATE_REQUIRED is a report value,
not a write authorization: the Benivo Case PATCH contract for assignment
dates is unconfirmed.

Confirmed business rules (Mihai, 2026-10-20):
  - Start Date = the LATEST valid work.startDate among the CURRENT HiBob
    rows of the identified person. work.startDate moves on a
    relocation/transfer; work.originalStartDate is never used. A Start
    Date older than the Benivo case is valid (an existing employee can
    enter Mobility later).
  - End Date   = employee.lastDayOfWork of that SAME selected profile.
  - A null Bob End Date is never a request to clear Benivo's End Date.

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

Comparison (evaluate_benivo_side()) against the live Benivo assignment
selected strictly by assignmentId == caseId, calendar dates compared
literally (never timezone-converted):
  Start: SAME / DIFFERENT
  End:   Bob present  -> SAME / DIFFERENT (Benivo null counts as DIFFERENT)
         Bob null     -> SAME if Benivo is also null, else NO_BOB_END_DATE
                         (no update, never "clear")
  Result: BOTH_UPDATE_REQUIRED / START_UPDATE_REQUIRED /
          END_UPDATE_REQUIRED / NO_CHANGE, or a fail-closed code.

BENIVO_DRY_RUN does not apply here: it governs writes, and this step has
none. The step is opted into explicitly by HIBOB_RECONCILIATION_GO_LIVE_AT;
its only Benivo calls are a token request and read-only user lookups.

Every case is isolated: an exception while evaluating one case becomes that
case's UNEXPECTED_ERROR and the loop continues. Step-level failures
(config, cohort query, HiBob source) raise or return a non-COMPLETED run;
app.main reports them without affecting sync/classify/post/report. No fuzzy
or name-based matching exists anywhere in this module.
"""

import logging
import re
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from app import config
from app.clients import benivo_client
from app.models import bob_reconciliation as rc
from app.repositories import hibob_repository, reconciliation_repository
from app.repositories.hibob_repository import normalize_email
from app.utils.helpers import mask_email

logger = logging.getLogger(__name__)

# Internal parse outcomes, mapped to field-specific result codes by callers.
_MISSING = "MISSING"
_INVALID = "INVALID"

_BOB_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# Benivo startDateOfAssignment/endDateOfAssignment are calendar-date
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
    """Benivo assignment date -> (calendar date, None), or (None, MISSING | INVALID). See _BENIVO_DATE_RE."""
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


# --- Benivo assignment selection -----------------------------------------------------------

def _as_int(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None

    if isinstance(value, int):
        return value

    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())

    return None


def select_assignment(assignments: List[Dict[str, Any]], case_id: Any) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """The assignment whose assignmentId == caseId, strictly -- never assignments[0]. (assignment, None) or (None, BENIVO_ASSIGNMENT_NOT_FOUND | BENIVO_ASSIGNMENT_AMBIGUOUS)."""
    target = _as_int(case_id)

    if target is None:
        return None, rc.BENIVO_ASSIGNMENT_NOT_FOUND

    matches = [
        a for a in assignments
        if _as_int(a.get("assignmentId") if "assignmentId" in a else a.get("assignmentID")) == target
    ]

    if not matches:
        return None, rc.BENIVO_ASSIGNMENT_NOT_FOUND

    if len(matches) > 1:
        return None, rc.BENIVO_ASSIGNMENT_AMBIGUOUS

    return matches[0], None


# --- Comparison --------------------------------------------------------------------------------

def compare_end_dates(bob_end: Optional[date], benivo_end: Optional[date], benivo_end_present: bool) -> str:
    """
    Bob End null is never a request to clear Benivo (null behavior
    unconfirmed): it is SAME only when Benivo also has no End Date at all,
    otherwise NO_BOB_END_DATE. benivo_end_present is separate from
    benivo_end so a non-blank but unparseable Benivo value still counts as
    "Benivo has an End Date".
    """
    if bob_end is None:
        return rc.COMPARISON_NO_BOB_END_DATE if benivo_end_present else rc.COMPARISON_SAME

    return rc.COMPARISON_SAME if bob_end == benivo_end else rc.COMPARISON_DIFFERENT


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


def _display_benivo_date(value: Any) -> Optional[str]:
    parsed, _error = normalize_benivo_date(value)

    if parsed is not None:
        return parsed.isoformat()

    return None if value is None else str(value)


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
    is finished (fail closed, no Benivo lookup). Otherwise a Bob record was
    selected and the case proceeds to the Benivo comparison.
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


def evaluate_benivo_side(
    result: rc.BobReconciliationResult, selection: BobSelection, lookup: Dict[str, Any], expected_email: Any
) -> rc.BobReconciliationResult:
    """Given a completed get_user_assignments() lookup. Read-only comparison; never writes."""
    if not lookup.get("success"):
        result.result = rc.BENIVO_LOOKUP_FAILED
        result.error_reason = lookup.get("error") or "Benivo lookup failed."
        return result

    if not normalize_email(lookup.get("user_email")):
        result.result = rc.BENIVO_USER_NOT_FOUND
        result.error_reason = "Benivo lookup returned no user for the email this case was created with."
        return result

    if normalize_email(lookup.get("user_email")) != normalize_email(expected_email):
        result.result = rc.BENIVO_LOOKUP_FAILED
        result.error_reason = "Benivo lookup returned a different user for this email."
        return result

    assignment, assignment_error = select_assignment(lookup.get("assignments") or [], result.benivo_assignment_id)

    if assignment_error:
        result.result = assignment_error
        return result

    raw_start = assignment.get("startDateOfAssignment")
    raw_end = assignment.get("endDateOfAssignment")
    result.benivo_start_date = _display_benivo_date(raw_start)
    result.benivo_end_date = _display_benivo_date(raw_end)

    benivo_start, start_error = normalize_benivo_date(raw_start)

    if start_error == _MISSING:
        result.result = rc.BENIVO_START_DATE_MISSING
        return result

    if start_error == _INVALID:
        result.result = rc.BENIVO_DATE_UNEXPECTED_FORMAT
        result.error_reason = "Unexpected startDateOfAssignment format."
        return result

    result.start_comparison = rc.COMPARISON_SAME if selection.start_date == benivo_start else rc.COMPARISON_DIFFERENT

    if selection.end_date_invalid:
        result.result = rc.BOB_END_DATE_INVALID
        result.error_reason = "Selected HiBob record has a malformed Last Working Day; End Date not evaluated."
        return result

    benivo_end, end_error = normalize_benivo_date(raw_end)

    if selection.end_date is not None and end_error == _INVALID:
        result.result = rc.BENIVO_DATE_UNEXPECTED_FORMAT
        result.error_reason = "Unexpected endDateOfAssignment format."
        return result

    result.end_comparison = compare_end_dates(selection.end_date, benivo_end, benivo_end_present=end_error != _MISSING)
    result.result = combine_comparisons(result.start_comparison, result.end_comparison)
    return result


def _short_error(exc: Exception) -> str:
    return f"{type(exc).__name__}: {str(exc)[:150]}"


# --- Step orchestration ------------------------------------------------------------------------

def reconcile_bob_dates() -> rc.BobReconciliationRun:
    """
    The reconciliation step called by "app.main run" after posting. Unset
    HIBOB_RECONCILIATION_GO_LIVE_AT -> DISABLED with no I/O at all. A
    malformed setting or a cohort-query failure raises (app.main turns it
    into a FAILED step); a HiBob source failure returns
    BOB_SOURCE_UNAVAILABLE. Per-case problems never abort the loop.
    """
    go_live_at = config.hibob_reconciliation_go_live_at()

    if go_live_at is None:
        logger.info("HiBob date reconciliation DISABLED (HIBOB_RECONCILIATION_GO_LIVE_AT not set).")
        return rc.BobReconciliationRun(status=rc.STEP_DISABLED)

    checked_at = datetime.now(timezone.utc)
    cohort = reconciliation_repository.get_reconciliation_cohort(go_live_at)
    logger.info("HiBob date reconciliation: %d case(s) created at/after %s.", len(cohort), go_live_at.isoformat())

    if not cohort:
        return rc.BobReconciliationRun(status=rc.STEP_COMPLETED, go_live_at=go_live_at)

    try:
        profiles_by_email = hibob_repository.get_profiles_by_emails(case.get("email") for case in cohort)
    except Exception as exc:
        logger.error("HiBob date reconciliation: HiBob source unavailable (%s). No case evaluated.", type(exc).__name__)
        return rc.BobReconciliationRun(
            status=rc.STEP_BOB_SOURCE_UNAVAILABLE, go_live_at=go_live_at, error=_short_error(exc)
        )

    results: List[rc.BobReconciliationResult] = []
    pending: List[Tuple[rc.BobReconciliationResult, BobSelection, Dict[str, Any]]] = []

    for case in cohort:
        try:
            result, selection = evaluate_bob_side(case, profiles_by_email, checked_at)
        except Exception as exc:
            logger.exception("HiBob date reconciliation: unexpected error for application_eid=%s.", case.get("application_eid"))
            result = _new_result(case, checked_at)
            result.result = rc.UNEXPECTED_ERROR
            result.error_reason = _short_error(exc)
            selection = None

        results.append(result)

        if result.result is None:
            pending.append((result, selection, case))

    if pending:
        _compare_with_live_benivo(pending)

    counts = Counter(r.result for r in results)
    logger.info("HiBob date reconciliation results (read-only, nothing written): %s", dict(sorted(counts.items())))
    return rc.BobReconciliationRun(status=rc.STEP_COMPLETED, go_live_at=go_live_at, results=results)


def _compare_with_live_benivo(pending: List[Tuple[rc.BobReconciliationResult, BobSelection, Dict[str, Any]]]) -> None:
    """One token for the whole step, fetched only when at least one lookup is needed. Each lookup is isolated."""
    try:
        access_token = benivo_client.get_access_token()
    except Exception as exc:
        logger.error("HiBob date reconciliation: Benivo token request failed (%s).", type(exc).__name__)
        for result, _selection, _case in pending:
            result.result = rc.BENIVO_LOOKUP_FAILED
            result.error_reason = f"Benivo token request failed ({type(exc).__name__})."
        return

    for result, selection, case in pending:
        try:
            lookup = benivo_client.get_user_assignments(access_token, (case.get("email") or "").strip())
            evaluate_benivo_side(result, selection, lookup, case.get("email"))
        except Exception as exc:
            logger.error(
                "HiBob date reconciliation: Benivo lookup error for application_eid=%s (%s).",
                result.application_eid,
                type(exc).__name__,
            )
            result.result = rc.BENIVO_LOOKUP_FAILED
            result.error_reason = _short_error(exc)

"""HiBob -> Benivo date reconciliation: result codes and result containers.

Bob is the desired source for the Benivo Case Start/End Date. Each case is
compared with the LAST dates this automation successfully SENT to Benivo
(rebuilt from benivo.post_log) -- the Benivo read endpoint is unreliable and
is not used, so manual edits made directly in Benivo are not observed.

Comparison and write execution are separate concepts: `result` says how Bob
differs from what we last sent (NO_CHANGE / *_UPDATE_REQUIRED / a fail-closed
code); `write_status` says what happened about it (NOT_REQUIRED, BLOCKED,
DISABLED, DRY_RUN, NOT_ALLOWLISTED, SUCCESS, FAILED, AUDIT_FAILED). A PATCH is only ever sent
when every write gate is open -- see bob_reconciliation_service.py and
docs/PHASE1_ARCHITECTURE.md's HiBob Date Reconciliation section.

Confirmed business rules (Mihai, 2026-10-20; Stefania 2026-10-23):
  - Identity: exact root email, else (only when no root match) exact
    private email; more than one distinct current profile, or a root match
    contradicted by another profile's private email -> MATCH_AMBIGUOUS.
  - Start Date = the LATEST valid HiBob work.startDate among the rows of
    the identified person (no new-hire / internal-mover distinction; an
    old start predating the Benivo case is valid). work.startDate moves on
    a relocation/transfer; work.originalStartDate is never used.
  - End Date   = HiBob employee.lastDayOfWork ("Last day of work") of that
    SAME selected profile -- never mixed across profiles. A null Bob End
    Date is omitted from the PATCH, never sent as null (null clears Benivo).
"""

from dataclasses import dataclass, field
from datetime import datetime
from typing import List, Optional

# --- Bob match status (exact normalized email lookup + latest-start selection) -----
MATCH_SELECTED = "MATCH_SELECTED"
MATCH_KEY_MISSING = "MATCH_KEY_MISSING"
BOB_PROFILE_NOT_FOUND = "BOB_PROFILE_NOT_FOUND"
MATCH_AMBIGUOUS = "MATCH_AMBIGUOUS"
BOB_START_DATE_MISSING = "BOB_START_DATE_MISSING"
BOB_START_DATE_INVALID = "BOB_START_DATE_INVALID"

# --- Bob identity key (which exact email column identified the HiBob person) --------
BOB_MATCH_KEY_ROOT_EMAIL = "ROOT_EMAIL"  # raw_root_email (root.email)
BOB_MATCH_KEY_PRIVATE_EMAIL = "PRIVATE_EMAIL"  # raw_home_privateemail (home.privateEmail)

# error_reason values for an identity-level MATCH_AMBIGUOUS (more than one
# distinct current HiBob profile could be this person -- never guessed).
AMBIGUITY_MULTIPLE_ROOT_PROFILES = "MULTIPLE_ROOT_PROFILES"
AMBIGUITY_MULTIPLE_PRIVATE_PROFILES = "MULTIPLE_PRIVATE_PROFILES"
AMBIGUITY_CROSS_KEY_CONFLICT = "CROSS_KEY_CONFLICT"

# --- Per-field comparison (Start / End columns), Bob vs last sent ----------------------
COMPARISON_SAME = "SAME"
COMPARISON_DIFFERENT = "DIFFERENT"
# Bob has no Last Working Day but we previously sent an End Date: never
# treated as "clear Benivo" -- the End field is simply omitted.
COMPARISON_NO_BOB_END_DATE = "NO_BOB_END_DATE"
COMPARISON_NOT_EVALUATED = "NOT_EVALUATED"

# --- Per-case comparison result (exactly one per case) -------------------------------
NO_CHANGE = "NO_CHANGE"
START_UPDATE_REQUIRED = "START_UPDATE_REQUIRED"
END_UPDATE_REQUIRED = "END_UPDATE_REQUIRED"
BOTH_UPDATE_REQUIRED = "BOTH_UPDATE_REQUIRED"
BOB_END_DATE_INVALID = "BOB_END_DATE_INVALID"
# Our own audit history cannot give a trustworthy last-sent Start Date
# (no successful CREATE_USER row, or a date we cannot parse) -- fail closed.
LAST_SENT_STATE_INVALID = "LAST_SENT_STATE_INVALID"
UNEXPECTED_ERROR = "UNEXPECTED_ERROR"
# The match statuses MATCH_KEY_MISSING, BOB_PROFILE_NOT_FOUND,
# MATCH_AMBIGUOUS, BOB_START_DATE_MISSING and BOB_START_DATE_INVALID end
# evaluation before any comparison and are used as the result itself.

UPDATE_REQUIRED_RESULTS = (START_UPDATE_REQUIRED, END_UPDATE_REQUIRED, BOTH_UPDATE_REQUIRED)

# --- Per-case write execution status (separate from the comparison result) -----------
WRITE_NOT_REQUIRED = "NOT_REQUIRED"  # NO_CHANGE: nothing to send
WRITE_BLOCKED = "BLOCKED"  # fail-closed comparison result: never written
WRITE_DISABLED = "DISABLED"  # HIBOB_RECONCILIATION_WRITE_ENABLED is not true
WRITE_DRY_RUN = "DRY_RUN"  # write flag on, but BENIVO_DRY_RUN is not false
WRITE_NOT_ALLOWLISTED = "NOT_ALLOWLISTED"  # general gates open, application_eid not in the write allowlist
WRITE_SUCCESS = "SUCCESS"  # Benivo 2xx and UPDATE_BOB_DATES/SUCCESS audited
WRITE_FAILED = "FAILED"  # Benivo error / transport failure (audited as FAILED when possible)
# Benivo 2xx, but the SUCCESS audit row could not be written: last-known-sent
# state does NOT advance, so the next run re-sends the same (idempotent) PATCH.
WRITE_AUDIT_FAILED = "AUDIT_FAILED"

# --- Employee ID (HiBob work.employeeIdInCompany -> Benivo Case employeeId) ----------
# Evaluated independently of the dates, for every case whose HiBob record was
# selected (MATCH_SELECTED). It reuses the same write gates and write_status
# values (employee_id_write_status), but its own audit action.
EMPLOYEE_ID_NOT_EVALUATED = "NOT_EVALUATED"  # no HiBob record selected (identity/selection failed closed)
EMPLOYEE_ID_MISSING_IN_BOB = "MISSING_IN_BOB"  # HiBob has no Employee ID: nothing sent, Benivo never cleared
EMPLOYEE_ID_ALREADY_SENT = "ALREADY_SENT"  # an UPDATE_BOB_EMPLOYEE_ID/SUCCESS row already carries this value
EMPLOYEE_ID_ALREADY_IN_BENIVO = "ALREADY_IN_BENIVO"  # Benivo read-back already holds this exact value
EMPLOYEE_ID_UPDATE_REQUIRED = "UPDATE_REQUIRED"  # not yet sent; Benivo checked (and written if empty) when gates are open
EMPLOYEE_ID_CONFLICT = "CONFLICT"  # Benivo (or what we sent) holds a DIFFERENT non-empty value: reported, never overwritten

# --- Step-level write mode ------------------------------------------------------------
WRITE_MODE_ENABLED = "ENABLED"
WRITE_MODE_DISABLED = "DISABLED"
WRITE_MODE_DRY_RUN = "DRY_RUN"

# --- Step-level status ----------------------------------------------------------------
STEP_DISABLED = "DISABLED"
STEP_COMPLETED = "COMPLETED"
STEP_FAILED = "FAILED"
STEP_BOB_SOURCE_UNAVAILABLE = "BOB_SOURCE_UNAVAILABLE"


@dataclass
class BobReconciliationResult:
    application_eid: str
    benivo_assignment_id: Optional[int]  # = Benivo caseId (PATCH findBy.caseId)
    benivo_user_id: Optional[str] = None
    email_masked: Optional[str] = None
    case_created_at: Optional[datetime] = None
    match_status: Optional[str] = None
    bob_match_key: Optional[str] = None  # ROOT_EMAIL / PRIVATE_EMAIL once one HiBob person is identified
    bob_records_found: int = 0  # current-extract rows for this email (distinct profiles when identity is ambiguous)
    bob_records_without_valid_start: int = 0  # diagnostics: blank/malformed start among them
    bob_stale_records_ignored: int = 0  # diagnostics: rows HiBob no longer returns
    selected_hibob_id: Optional[str] = None
    selected_bob_start_date: Optional[str] = None
    selected_bob_last_working_day: Optional[str] = None
    # Last-known-sent state, rebuilt from our successful audit history (NOT read from Benivo).
    last_sent_start_date: Optional[str] = None
    last_sent_end_date: Optional[str] = None
    last_sent_source_action: Optional[str] = None  # CREATE_USER / UPDATE_BOB_DATES
    last_sent_at: Optional[datetime] = None  # posted_at of that audit row
    start_comparison: str = COMPARISON_NOT_EVALUATED
    end_comparison: str = COMPARISON_NOT_EVALUATED
    result: Optional[str] = None
    error_reason: Optional[str] = None
    # Write execution.
    write_status: Optional[str] = None
    write_attempted: bool = False  # True only once a Benivo PATCH request was actually issued
    patch_fields: Optional[str] = None  # e.g. "startDateOfAssignment,endDateOfAssignment"
    http_status_code: Optional[int] = None
    write_error: Optional[str] = None
    checked_at: Optional[datetime] = None
    # Employee ID -- independent of the date comparison/write above.
    bob_employee_id: Optional[str] = None  # selected profile's raw_work_employeeidincompany (never hibob_root_id)
    benivo_employee_id: Optional[str] = None  # Case employeeId as read back (or as last sent) when known
    employee_id_result: str = EMPLOYEE_ID_NOT_EVALUATED
    employee_id_write_status: Optional[str] = None
    employee_id_write_attempted: bool = False
    employee_id_http_status_code: Optional[int] = None
    employee_id_error: Optional[str] = None


@dataclass
class BobReconciliationRun:
    status: str
    go_live_at: Optional[datetime] = None
    write_mode: Optional[str] = None
    write_allowlist: Optional[str] = None  # "ALL", "eid1,eid2", or "" (none authorized) -- as configured
    allowlisted_outside_cohort: List[str] = field(default_factory=list)  # never written; reported for visibility
    results: List[BobReconciliationResult] = field(default_factory=list)
    error: Optional[str] = None

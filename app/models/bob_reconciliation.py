"""HiBob -> Benivo date reconciliation: result codes and result containers.

READ-ONLY FOUNDATION. No code path in this feature writes to Benivo or
HiBob, and none writes benivo.post_log. The *_UPDATE_REQUIRED results mean
only "the selected Bob date differs from the live Benivo value" -- they are
NOT an authorization to write: the Benivo Case PATCH contract for
assignment dates is still unconfirmed. See docs/PHASE1_ARCHITECTURE.md's
HiBob Date Reconciliation section.

Confirmed business rules (Mihai, 2026-10-20):
  - Identity: exact root email, else (only when no root match) exact
    private email; more than one distinct current profile, or a root match
    contradicted by another profile's private email -> MATCH_AMBIGUOUS.
  - Start Date = the LATEST valid HiBob work.startDate among the rows of
    the identified person (no new-hire / internal-mover distinction; an
    old start predating the Benivo case is valid).
  - End Date   = HiBob employee.lastDayOfWork ("Last day of work") of that
    SAME selected profile -- never mixed across profiles.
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

# --- Per-field comparison (Start / End columns) -------------------------------------
COMPARISON_SAME = "SAME"
COMPARISON_DIFFERENT = "DIFFERENT"
# Bob has no Last Working Day but Benivo has an End Date: never treated as
# "clear Benivo" -- Benivo null behavior is unconfirmed.
COMPARISON_NO_BOB_END_DATE = "NO_BOB_END_DATE"
COMPARISON_NOT_EVALUATED = "NOT_EVALUATED"

# --- Per-case reconciliation result (exactly one per case) ---------------------------
NO_CHANGE = "NO_CHANGE"
START_UPDATE_REQUIRED = "START_UPDATE_REQUIRED"
END_UPDATE_REQUIRED = "END_UPDATE_REQUIRED"
BOTH_UPDATE_REQUIRED = "BOTH_UPDATE_REQUIRED"
BOB_END_DATE_INVALID = "BOB_END_DATE_INVALID"
BENIVO_LOOKUP_FAILED = "BENIVO_LOOKUP_FAILED"
# Lookup succeeded (HTTP 200, no error) but Benivo returned no user for the
# email this automation created the case with -- observed in UAT
# 2026-10-20 for most posted cases; distinct from a transport failure.
BENIVO_USER_NOT_FOUND = "BENIVO_USER_NOT_FOUND"
BENIVO_ASSIGNMENT_NOT_FOUND = "BENIVO_ASSIGNMENT_NOT_FOUND"
BENIVO_ASSIGNMENT_AMBIGUOUS = "BENIVO_ASSIGNMENT_AMBIGUOUS"
BENIVO_START_DATE_MISSING = "BENIVO_START_DATE_MISSING"
BENIVO_DATE_UNEXPECTED_FORMAT = "BENIVO_DATE_UNEXPECTED_FORMAT"
UNEXPECTED_ERROR = "UNEXPECTED_ERROR"
# The match statuses MATCH_KEY_MISSING, BOB_PROFILE_NOT_FOUND,
# MATCH_AMBIGUOUS, BOB_START_DATE_MISSING and BOB_START_DATE_INVALID end
# evaluation before any Benivo lookup and are used as the result itself.

# Shown on every report row: nothing in this feature may write.
WRITE_NOT_AUTHORIZED = "NOT AUTHORIZED (read-only foundation)"

# --- Step-level status ----------------------------------------------------------------
STEP_DISABLED = "DISABLED"
STEP_COMPLETED = "COMPLETED"
STEP_FAILED = "FAILED"
STEP_BOB_SOURCE_UNAVAILABLE = "BOB_SOURCE_UNAVAILABLE"


@dataclass
class BobReconciliationResult:
    application_eid: str
    benivo_assignment_id: Optional[int]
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
    benivo_start_date: Optional[str] = None
    benivo_end_date: Optional[str] = None
    start_comparison: str = COMPARISON_NOT_EVALUATED
    end_comparison: str = COMPARISON_NOT_EVALUATED
    result: Optional[str] = None
    error_reason: Optional[str] = None
    checked_at: Optional[datetime] = None


@dataclass
class BobReconciliationRun:
    status: str
    go_live_at: Optional[datetime] = None
    results: List[BobReconciliationResult] = field(default_factory=list)
    error: Optional[str] = None

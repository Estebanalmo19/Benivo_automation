"""CREATE_USER failure classification, phone-only rejection detection, repeated-failure suppression. Pure -- no I/O.

Production incident 2026-12 (application_eid=pKahHzwW): an invalid 16-digit
phone number made Benivo reject Create User with HTTP 400 "Invalid phone
number" on every scheduled run -- 22 identical attempts. Two controls live
here, both derived from what post_log ALREADY stores (status,
http_status_code, error_message, request_payload), so they apply to
historical rows too and need no migration:

1. classify_failure(): which STAGE failed and whether the failure is a
   PERMANENT validation rejection by Benivo or something that must keep
   being retried (transient, infrastructure, or an ambiguous create outcome).

2. should_suppress_attempt(): skip a new Create User call ONLY when the
   candidate's most recent attempted run failed exclusively with PERMANENT
   Benivo rejections AND one of them carried exactly the payload we would
   send now. Any change to the payload (i.e. the source data was corrected)
   re-enables the attempt; any RETRYABLE/AMBIGUOUS failure in that run means
   no suppression at all -- a transient failure is never suppressed.

is_phone_only_rejection() decides when posting_service may make its one
controlled retry without the optional phoneNumber. It accepts ONLY the
response shape confirmed in Production (2026-12): HTTP 400 with a
one-element array -- the per-user result for the single user we sent --
that reports success=false, carries no benivoId/assignmentId, and whose
"errors" entries all say "Invalid phone number":

    [{"benivoId": null, "assignmentId": null, "email": "...", "success": false,
      "errors": [{"type": "Invalid phone number", "message": " Invalid phone number"}],
      "warnings": []}]

Known metadata (email, benivoId, assignmentId, success) is never read as
error text. Anything else -- another error or warning text, a created id,
success not false, more than one element, a dict body, any other status --
means "not exclusively phone" -> no retry (fail closed).
"""

import json
import re
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional

from app.models.domain import (
    ACTION_CREATE_USER,
    ACTION_UPDATE_BOB_DATES,
    ACTION_UPDATE_BOB_EMPLOYEE_ID,
    ACTION_UPDATE_CASE,
    ACTION_UPDATE_CASE_AGENCY,
    ACTION_UPDATE_CASE_RECRUITER,
    FAILED,
)

# --- Failure stage (where the attempt stopped) -------------------------------
STAGE_PRE_VALIDATION = "PRE_VALIDATION"  # blocked locally before any Benivo call (office / payload)
STAGE_DUPLICATE_CHECK = "DUPLICATE_CHECK"  # Benivo user lookup failed; create-user not attempted
STAGE_CREATE_USER = "CREATE_USER"  # Benivo Create User returned an error / unexpected response
STAGE_UNEXPECTED_ERROR = "UNEXPECTED_ERROR"  # exception while posting -- create outcome unknown
STAGE_ENRICHMENT = "ENRICHMENT"  # any non-CREATE_USER action (Case PATCH, Recruiter, Agency, HiBob)

# --- Failure class (what the automation does about it) ------------------------
CLASS_PERMANENT_VALIDATION = "PERMANENT_VALIDATION"  # Benivo rejected the data (HTTP 400/422); retry per action, see retry_policy_for()
CLASS_PRE_VALIDATION = "PRE_VALIDATION"  # local data gap; re-evaluated every run, no Benivo call made
CLASS_RETRYABLE = "RETRYABLE"  # transient / infrastructure; retried next run
CLASS_AMBIGUOUS = "AMBIGUOUS"  # create outcome unknown; retried next run only after a fresh duplicate check

# CREATE_USER retry policy by class (posting_service + should_suppress_attempt()).
RETRY_POLICY_TEXT = {
    CLASS_PERMANENT_VALIDATION: "Not resent until the payload changes (source data corrected)",
    CLASS_PRE_VALIDATION: "Re-evaluated every run (no Benivo call until the data gap is fixed)",
    CLASS_RETRYABLE: "Retried automatically on the next run",
    CLASS_AMBIGUOUS: "Retried on the next run, only after a fresh duplicate check",
}

# Non-CREATE_USER actions follow their OWN retry mechanism, whatever the HTTP
# status -- Create User suppression never applies to them.
ENRICHMENT_RETRY_POLICY_TEXT = {
    ACTION_UPDATE_CASE: "Not retried automatically (one-time Case PATCH after Create User) -- manual follow-up",
    ACTION_UPDATE_CASE_RECRUITER: (
        "Retried by the enrichment retry step while the Recruiter flag and BENIVO_ENRICHMENT_RETRY_SINCE are set, "
        "until BENIVO_ENRICHMENT_MAX_ATTEMPTS failures -- then manual follow-up"
    ),
    ACTION_UPDATE_CASE_AGENCY: (
        "Retried by the enrichment retry step while the Agency flag and BENIVO_ENRICHMENT_RETRY_SINCE are set, "
        "until BENIVO_ENRICHMENT_MAX_ATTEMPTS failures -- then manual follow-up"
    ),
    ACTION_UPDATE_BOB_DATES: "Re-evaluated on every HiBob reconciliation run while its write gates are open",
    ACTION_UPDATE_BOB_EMPLOYEE_ID: "Re-evaluated on every HiBob reconciliation run while its write gates are open",
}
UNKNOWN_ACTION_RETRY_POLICY = "No automatic retry known for this action -- manual follow-up"

# Message prefixes written by posting_service.post_single_candidate(). They
# are the existing texts (historical rows classify correctly) -- change them
# only together with this module.
OFFICE_UNRESOLVED_PREFIX = "Could not resolve Benivo officeId"
PAYLOAD_INVALID_PREFIX = "Payload invalid before sending to Benivo"
DUPLICATE_CHECK_FAILED_PREFIX = "Duplicate check failed, create-user not attempted"
POSTING_RAISED_PREFIX = "Posting raised"

# 4xx statuses that mean "Benivo validated the data and rejected it".
# Everything else (401/403/404/408/409/429, 5xx, no status) is never treated
# as permanent -- conservatively retryable.
PERMANENT_VALIDATION_STATUSES = frozenset({400, 422})

PHONE_NUMBER_FIELD = "phoneNumber"
_PHONE_REJECTION_MESSAGE = re.compile(r"^\s*invalid phone number\.?\s*$", re.IGNORECASE)
# Values under these keys are metadata, not error text (e.g. "field":
# "phoneNumber", "code": "E400"), so they never count as "another message".
_NON_MESSAGE_KEYS = frozenset({"email", "benivoId", "assignmentId", "success"})

_EMAIL_PATTERN = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
# "+" followed by a phone-shaped run, or any bare run of 9+ digits.
_PHONE_LIKE_PATTERN = re.compile(r"\+[0-9][0-9 ()-]{5,}[0-9]|(?<![0-9])[0-9]{9,}(?![0-9])")
SANITIZED_MAX_LENGTH = 300


@dataclass(frozen=True)
class FailureClassification:
    stage: str
    failure_class: str
    retry_policy: str


def retry_policy_for(action: Optional[str], failure_class: str) -> str:
    """What actually happens next for a failure of `action` (CREATE_USER policy by class; others by action)."""
    if action is None or action == ACTION_CREATE_USER:
        return RETRY_POLICY_TEXT[failure_class]
    return ENRICHMENT_RETRY_POLICY_TEXT.get(action, UNKNOWN_ACTION_RETRY_POLICY)


def _create_user(stage: str, failure_class: str) -> FailureClassification:
    return FailureClassification(stage, failure_class, RETRY_POLICY_TEXT[failure_class])


def _message_strings(node: Any, key: Optional[str] = None) -> Iterable[str]:
    if key in _NON_MESSAGE_KEYS:
        return
    if isinstance(node, str):
        if node.strip():
            yield node
    elif isinstance(node, dict):
        for child_key, child in node.items():
            yield from _message_strings(child, child_key)
    elif isinstance(node, list):
        for child in node:
            yield from _message_strings(child, key)


def is_phone_only_rejection(status_code: Any, body: Any) -> bool:
    """True only for the confirmed Production shape (module docstring) with every error saying "Invalid phone number"."""
    if status_code != 400 or not isinstance(body, list) or len(body) != 1 or not isinstance(body[0], dict):
        return False

    result = body[0]

    # Anything suggesting the user may have been created is ambiguous -> never retry.
    if result.get("success") is not False or result.get("benivoId") is not None or result.get("assignmentId") is not None:
        return False

    errors = result.get("errors")

    if not isinstance(errors, list) or not errors or not all(isinstance(error, dict) for error in errors):
        return False

    # Every remaining string anywhere in the result (errors' type/message,
    # any warning, any unknown field) must be the phone message.
    messages = list(_message_strings(result))
    return bool(messages) and all(_PHONE_REJECTION_MESSAGE.match(message) for message in messages)


def classify_failure(action: Optional[str], error_message: Optional[str], http_status_code: Optional[int]) -> FailureClassification:
    """Stage + class for one FAILED post_log row (or an in-memory failed result of the same shape)."""
    if action is not None and action != ACTION_CREATE_USER:
        # Enrichment PATCHes have their own retry rules (enrichment_retry_service,
        # bob_reconciliation_service) -- reported, never suppressed here. The
        # class describes the HTTP outcome; retry_policy says what really happens.
        failure_class = CLASS_PERMANENT_VALIDATION if http_status_code in PERMANENT_VALIDATION_STATUSES else CLASS_RETRYABLE
        return FailureClassification(STAGE_ENRICHMENT, failure_class, retry_policy_for(action, failure_class))

    message = error_message or ""

    if message.startswith(OFFICE_UNRESOLVED_PREFIX) or message.startswith(PAYLOAD_INVALID_PREFIX):
        return _create_user(STAGE_PRE_VALIDATION, CLASS_PRE_VALIDATION)

    if message.startswith(DUPLICATE_CHECK_FAILED_PREFIX):
        return _create_user(STAGE_DUPLICATE_CHECK, CLASS_RETRYABLE)

    if message.startswith(POSTING_RAISED_PREFIX):
        return _create_user(STAGE_UNEXPECTED_ERROR, CLASS_AMBIGUOUS)

    if http_status_code in PERMANENT_VALIDATION_STATUSES:
        return _create_user(STAGE_CREATE_USER, CLASS_PERMANENT_VALIDATION)

    if http_status_code is None or 200 <= http_status_code < 300:
        # No status, or a 2xx whose body did not confirm the creation: the
        # user may or may not exist in Benivo.
        return _create_user(STAGE_CREATE_USER, CLASS_AMBIGUOUS)

    return _create_user(STAGE_CREATE_USER, CLASS_RETRYABLE)


# --- CREATE_USER audit-row evidence (cumulative report metrics) ---------------
# A CREATE_USER post_log row is an AUDIT row, not necessarily an API call:
# ALREADY_EXISTS and PRE_VALIDATION / DUPLICATE_CHECK failures never reached
# Create User. Only rows carrying a recorded Benivo Create User response are
# CONFIRMED calls; an exception may or may not have reached Benivo, so it is
# counted as unknown -- never as a call.
EVIDENCE_CONFIRMED_SUCCESS = "CONFIRMED_SUCCESS"  # SUCCESS: Create User answered and created the user
EVIDENCE_CONFIRMED_ERROR = "CONFIRMED_ERROR"  # FAILED with a recorded Create User HTTP status
EVIDENCE_LOOKUP_ONLY = "LOOKUP_ONLY"  # ALREADY_EXISTS: duplicate lookup found the user, no Create User call
EVIDENCE_NOT_SENT = "NOT_SENT"  # PRE_VALIDATION / DUPLICATE_CHECK: blocked before Create User
EVIDENCE_UNKNOWN = "UNKNOWN"  # exception / no HTTP status: a call may or may not have happened


def create_user_row_evidence(status: Optional[str], error_message: Optional[str], http_status_code: Optional[int]) -> str:
    if status == "SUCCESS":
        return EVIDENCE_CONFIRMED_SUCCESS
    if status == "ALREADY_EXISTS":
        return EVIDENCE_LOOKUP_ONLY
    if status != FAILED:
        return EVIDENCE_UNKNOWN

    stage = classify_failure(ACTION_CREATE_USER, error_message, http_status_code).stage

    if stage in (STAGE_PRE_VALIDATION, STAGE_DUPLICATE_CHECK):
        return EVIDENCE_NOT_SENT
    if stage == STAGE_CREATE_USER and http_status_code is not None:
        return EVIDENCE_CONFIRMED_ERROR
    return EVIDENCE_UNKNOWN


def sanitize_error_message(error_message: Optional[str]) -> Optional[str]:
    """Report-safe text: emails and phone-shaped numbers redacted, whitespace collapsed, truncated."""
    if not error_message:
        return None

    text = _EMAIL_PATTERN.sub("<email>", str(error_message))
    text = _PHONE_LIKE_PATTERN.sub("<number>", text)
    text = " ".join(text.split())

    if len(text) > SANITIZED_MAX_LENGTH:
        text = text[: SANITIZED_MAX_LENGTH - 3] + "..."

    return text


def canonical_payload(payload: Any) -> Any:
    """JSON round-trip so an in-memory payload compares equal to the jsonb copy stored in post_log."""
    return json.loads(json.dumps(payload, default=str, sort_keys=True))


def should_suppress_attempt(payload: Dict[str, Any], latest_run_rows: Optional[List[Dict[str, Any]]]) -> bool:
    """
    latest_run_rows: every CREATE_USER post_log row of the most recent run
    that attempted this candidate. Suppress only when ALL of them are FAILED
    with a PERMANENT_VALIDATION class, and one carried exactly `payload`.
    """
    if not latest_run_rows:
        return False

    current = canonical_payload(payload)
    identical_permanent = False

    for row in latest_run_rows:
        if row.get("status") != FAILED:
            return False

        classification = classify_failure(ACTION_CREATE_USER, row.get("error_message"), row.get("http_status_code"))

        if classification.failure_class != CLASS_PERMANENT_VALIDATION:
            return False

        stored = row.get("request_payload")
        if stored is not None and canonical_payload(stored) == current:
            identical_permanent = True

    return identical_permanent

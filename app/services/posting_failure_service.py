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
controlled retry without the optional phoneNumber. It is deliberately
strict: HTTP 400 exactly, and every message string in the body must be the
phone message. Any other text (an echoed field value, a second error, an
unknown shape) means "not exclusively phone" -> no retry.
"""

import json
import re
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional

from app.models.domain import ACTION_CREATE_USER, FAILED

# --- Failure stage (where the attempt stopped) -------------------------------
STAGE_PRE_VALIDATION = "PRE_VALIDATION"  # blocked locally before any Benivo call (office / payload)
STAGE_DUPLICATE_CHECK = "DUPLICATE_CHECK"  # Benivo user lookup failed; create-user not attempted
STAGE_CREATE_USER = "CREATE_USER"  # Benivo Create User returned an error / unexpected response
STAGE_UNEXPECTED_ERROR = "UNEXPECTED_ERROR"  # exception while posting -- create outcome unknown
STAGE_ENRICHMENT = "ENRICHMENT"  # any non-CREATE_USER action (Case PATCH, Recruiter, Agency, HiBob)

# --- Failure class (what the automation does about it) ------------------------
CLASS_PERMANENT_VALIDATION = "PERMANENT_VALIDATION"  # Benivo rejected the data; identical payload never resent
CLASS_PRE_VALIDATION = "PRE_VALIDATION"  # local data gap; re-evaluated every run, no Benivo call made
CLASS_RETRYABLE = "RETRYABLE"  # transient / infrastructure; retried next run
CLASS_AMBIGUOUS = "AMBIGUOUS"  # create outcome unknown; retried next run only after a fresh duplicate check

RETRY_POLICY_TEXT = {
    CLASS_PERMANENT_VALIDATION: "Not resent until the payload changes (source data corrected)",
    CLASS_PRE_VALIDATION: "Re-evaluated every run (no Benivo call until the data gap is fixed)",
    CLASS_RETRYABLE: "Retried automatically on the next run",
    CLASS_AMBIGUOUS: "Retried on the next run, only after a fresh duplicate check",
}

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
_NON_MESSAGE_KEYS = frozenset(
    {"hasError", "code", "errorCode", "status", "statusCode", "field", "fieldName", "property",
     "propertyName", "key", "path", "traceId", "requestId", "timestamp"}
)

_EMAIL_PATTERN = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
# "+" followed by a phone-shaped run, or any bare run of 9+ digits.
_PHONE_LIKE_PATTERN = re.compile(r"\+[0-9][0-9 ()-]{5,}[0-9]|(?<![0-9])[0-9]{9,}(?![0-9])")
SANITIZED_MAX_LENGTH = 300


@dataclass(frozen=True)
class FailureClassification:
    stage: str
    failure_class: str

    @property
    def retry_policy(self) -> str:
        return RETRY_POLICY_TEXT[self.failure_class]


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
    """True only for HTTP 400 whose body's message strings are ALL "Invalid phone number" (at least one)."""
    if status_code != 400 or not isinstance(body, (dict, list)):
        return False

    messages = list(_message_strings(body))
    return bool(messages) and all(_PHONE_REJECTION_MESSAGE.match(message) for message in messages)


def classify_failure(action: Optional[str], error_message: Optional[str], http_status_code: Optional[int]) -> FailureClassification:
    """Stage + class for one FAILED post_log row (or an in-memory failed result of the same shape)."""
    if action is not None and action != ACTION_CREATE_USER:
        # Enrichment PATCHes have their own retry rules (enrichment_retry_service,
        # bob_reconciliation_service) -- reported, never suppressed here.
        if http_status_code in PERMANENT_VALIDATION_STATUSES:
            return FailureClassification(STAGE_ENRICHMENT, CLASS_PERMANENT_VALIDATION)
        return FailureClassification(STAGE_ENRICHMENT, CLASS_RETRYABLE)

    message = error_message or ""

    if message.startswith(OFFICE_UNRESOLVED_PREFIX) or message.startswith(PAYLOAD_INVALID_PREFIX):
        return FailureClassification(STAGE_PRE_VALIDATION, CLASS_PRE_VALIDATION)

    if message.startswith(DUPLICATE_CHECK_FAILED_PREFIX):
        return FailureClassification(STAGE_DUPLICATE_CHECK, CLASS_RETRYABLE)

    if message.startswith(POSTING_RAISED_PREFIX):
        return FailureClassification(STAGE_UNEXPECTED_ERROR, CLASS_AMBIGUOUS)

    if http_status_code in PERMANENT_VALIDATION_STATUSES:
        return FailureClassification(STAGE_CREATE_USER, CLASS_PERMANENT_VALIDATION)

    if http_status_code is None or 200 <= http_status_code < 300:
        # No status, or a 2xx whose body did not confirm the creation: the
        # user may or may not exist in Benivo.
        return FailureClassification(STAGE_CREATE_USER, CLASS_AMBIGUOUS)

    return FailureClassification(STAGE_CREATE_USER, CLASS_RETRYABLE)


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

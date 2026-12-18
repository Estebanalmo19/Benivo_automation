"""Raw Benivo API calls: authentication, reference data, user/assignment lookup, user creation, Case PATCH.

No business logic here (no office/policy resolution, no candidate selection)
-- see app/services for that. Generalized from the original
create_user_benivo.py, which remains untouched in legacy/ as a standalone
single-candidate test script.
"""

import json
import re
from typing import Any, Dict, Optional

import requests

from app import config

# No Benivo URL is ever hardcoded here -- every endpoint is environment-driven
# (see app.config, which fails fast at startup via config.validate() if any
# is missing) so switching the whole app from UAT to Production is only a
# .env change, never a code change.
TOKEN_URL = config.BENIVO_TOKEN_URL
REFDATA_URL = config.BENIVO_REFDATA_URL
CREATE_USER_URL = config.BENIVO_CREATE_USER_URL
USER_ASSIGNMENT_URL = config.BENIVO_USER_LOOKUP_URL
CASE_URL = config.BENIVO_CASE_URL

REQUEST_TIMEOUT_SECONDS = 30


def _get_headers(access_token: str) -> Dict[str, str]:
    return {
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": "PostmanRuntime/7.43.0",
    }


def assert_environment_isolation() -> str:
    """The URLs this module actually calls must match DB_SCHEMA's environment
    (config.validate_environment_isolation) -- see get_access_token()."""
    return config.validate_environment_isolation(
        {
            "BENIVO_TOKEN_URL": TOKEN_URL,
            "BENIVO_REFDATA_URL": REFDATA_URL,
            "BENIVO_CREATE_USER_URL": CREATE_USER_URL,
            "BENIVO_USER_LOOKUP_URL": USER_ASSIGNMENT_URL,
            "BENIVO_CASE_URL": CASE_URL,
        }
    )


def get_access_token() -> str:
    # Every Benivo call (read or write) needs this token, so checking here
    # guarantees no API call runs with endpoints from one environment and
    # automation tables from another -- even from a script that skipped
    # config.validate(). Raises before any network I/O.
    assert_environment_isolation()

    headers = {
        "Accept": "application/json",
        "Content-Type": "application/x-www-form-urlencoded",
        "User-Agent": "PostmanRuntime/7.43.0",
    }
    data = {
        "grant_type": config.BENIVO_GRANT_TYPE,
        "client_id": config.BENIVO_CLIENT_ID,
        "client_secret": config.BENIVO_CLIENT_SECRET,
    }

    response = requests.post(TOKEN_URL, headers=headers, data=data, timeout=REQUEST_TIMEOUT_SECONDS)

    if response.status_code != 200:
        raise RuntimeError(f"Failed to obtain Benivo token: {response.status_code} - {response.text[:500]}")

    access_token = response.json().get("access_token")

    if not access_token:
        raise RuntimeError("Benivo token response did not include access_token.")

    return access_token


def get_refdata(access_token: str) -> Dict[str, Any]:
    response = requests.get(REFDATA_URL, headers=_get_headers(access_token), timeout=REQUEST_TIMEOUT_SECONDS)

    if response.status_code != 200:
        raise RuntimeError(f"Failed to fetch Benivo refdata: {response.status_code} - {response.text[:500]}")

    payload = response.json()

    if payload.get("hasError") is True:
        raise RuntimeError(f"Benivo refdata returned an error: {payload}")

    return payload.get("data", {})


def _redact(text: str, email: str) -> str:
    """Strip the looked-up email from a Benivo-provided message before it is logged/persisted."""
    if email:
        text = re.sub(re.escape(email), "<email>", text, flags=re.IGNORECASE)
    return text[:200]


def find_user_by_email(access_token: str, email: str) -> Dict[str, Any]:
    """
    Duplicate check before create-user. Fails closed: lookup_ok is True only
    for an unambiguous answer, and found=False is meaningful ONLY when
    lookup_ok is True -- the caller must never treat a failed lookup as
    "user does not exist" (posting_service.post_single_candidate()).

    Confirmed in Production (2026-12): a nonexistent user returns HTTP 200,
    hasError false, data {user: null, assignments: []}. Exactly that shape
    (user null/absent, assignments null/absent/empty) is "not found".

    lookup_ok=False (error set) for: transport errors/timeouts, non-200,
    empty or non-JSON body, non-object body, hasError=true, missing/non-
    object data, a user object whose email does not match, or no user but
    assignments present. Never raises for these. error carries the HTTP
    status and Benivo's description (email redacted) only -- never the
    token or raw body.
    """
    result: Dict[str, Any] = {
        "lookup_ok": False,
        "found": False,
        "status_code": None,
        "benivo_user_id": None,
        "benivo_assignment_id": None,
        "raw_response": None,
        "error": None,
    }

    try:
        response = requests.post(
            USER_ASSIGNMENT_URL,
            headers=_get_headers(access_token),
            json={"email": email},
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
    except requests.RequestException as exc:
        result["error"] = f"User lookup request failed ({type(exc).__name__})."
        return result

    status_code = response.status_code
    result["status_code"] = status_code

    if not response.content:
        result["error"] = f"HTTP {status_code}: user lookup returned an empty body."
        return result

    try:
        body = response.json()
    except ValueError:
        result["error"] = f"HTTP {status_code}: user lookup response body is not valid JSON."
        return result

    if not isinstance(body, dict):
        result["error"] = f"HTTP {status_code}: unexpected user lookup response shape."
        return result

    if status_code != 200 or body.get("hasError") is True:
        message = body.get("message")
        description = message.get("description") if isinstance(message, dict) else message
        detail = _redact(str(description), email) if description else "user lookup failed"
        result["error"] = f"HTTP {status_code}: {detail}"
        return result

    data = body.get("data")

    if not isinstance(data, dict):
        result["error"] = f"HTTP {status_code}: user lookup response has no data object."
        return result

    user = data.get("user")
    assignments = data.get("assignments")

    if assignments is not None and not isinstance(assignments, list):
        result["error"] = f"HTTP {status_code}: user lookup assignments is not a list."
        return result

    if user is None:
        if assignments:
            result["error"] = f"HTTP {status_code}: ambiguous user lookup (no user but assignments present)."
            return result

        result["lookup_ok"] = True
        result["raw_response"] = body
        return result

    if not isinstance(user, dict):
        result["error"] = f"HTTP {status_code}: user lookup user is not an object."
        return result

    user_email = user.get("email")

    if not isinstance(user_email, str) or user_email.strip().lower() != (email or "").strip().lower():
        result["error"] = f"HTTP {status_code}: ambiguous user lookup (returned user email does not match)."
        return result

    result["lookup_ok"] = True
    result["found"] = True
    result["raw_response"] = body
    result["benivo_user_id"] = user.get("benivoId") or user.get("benivoID") or user.get("BenivoID")

    if assignments and isinstance(assignments[0], dict):
        result["benivo_assignment_id"] = assignments[0].get("assignmentId") or assignments[0].get("assignmentID")

    return result


def get_user_assignments(access_token: str, email: str) -> Dict[str, Any]:
    """
    Read-only: the same user-lookup endpoint find_user_by_email() uses
    (POST-shaped, but a lookup -- it creates/changes nothing), returning the
    FULL assignments list instead of only assignments[0]. Used by
    bob_reconciliation_service to read the live startDateOfAssignment/
    endDateOfAssignment of a specific case. Kept separate from
    find_user_by_email() so reconciliation reads cannot change posting
    behavior.

    error never contains the access token. It carries the HTTP status and
    Benivo's own error description only -- not the raw body, which may
    contain personal data.
    """
    response = requests.post(
        USER_ASSIGNMENT_URL,
        headers=_get_headers(access_token),
        json={"email": email},
        timeout=REQUEST_TIMEOUT_SECONDS,
    )

    result: Dict[str, Any] = {
        "success": False,
        "status_code": response.status_code,
        "user_email": None,
        "assignments": [],
        "error": None,
    }

    try:
        body = response.json() if response.content else {}
    except ValueError:
        result["error"] = f"HTTP {response.status_code}: response body is not valid JSON."
        return result

    if not isinstance(body, dict):
        result["error"] = f"HTTP {response.status_code}: unexpected response shape."
        return result

    if response.status_code != 200 or body.get("hasError") is True:
        message = body.get("message")
        description = message.get("description") if isinstance(message, dict) else message
        result["error"] = f"HTTP {response.status_code}: {str(description)[:200] if description else 'lookup failed'}"
        return result

    data = body.get("data") if isinstance(body.get("data"), dict) else {}
    user = data.get("user") if isinstance(data.get("user"), dict) else {}
    assignments = data.get("assignments")

    result["user_email"] = user.get("email")
    result["assignments"] = [a for a in assignments if isinstance(a, dict)] if isinstance(assignments, list) else []
    result["success"] = True
    return result


def create_user(access_token: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    response = requests.post(
        CREATE_USER_URL,
        headers=_get_headers(access_token),
        json=[payload],
        timeout=REQUEST_TIMEOUT_SECONDS,
    )

    body = response.json() if response.content else {}

    result = {"success": False, "status_code": response.status_code, "created": None, "raw_response": body, "error": None}

    if response.status_code != 200 or body.get("hasError") is True:
        result["error"] = json.dumps(body, ensure_ascii=False)
        return result

    created_rows = body.get("data")

    if not isinstance(created_rows, list) or not created_rows:
        result["error"] = "Create response did not include data."
        return result

    created = created_rows[0]
    missing = [field for field in ("benivoId", "assignmentId", "email") if field not in created]

    if missing:
        result["error"] = f"Create response missing fields: {missing}"
        return result

    result["success"] = True
    result["created"] = created
    return result


def update_case(access_token: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    """
    PATCH /clients/v1/Case. Confirmed 2026-08-10 by Gina (Benivo): the
    assignmentId from create-user IS the caseId this endpoint requires.
    Confirmed 2026-08-19 by Gina: the body must be a findBy/data envelope
    ({"findBy": {"caseId": ...}, "data": {"hostJobRole": ..., "homeLocation":
    {"country": ...}}}), not a flat body -- see
    posting_service.build_case_update_payload(), which builds the exact
    shape. This function sends payload as-is with no reshaping.

    Fixed 2026-08-21 after a real UAT PATCH was misreported as FAILED with
    an empty response body: this previously required response.status_code
    to be exactly 200, rejecting every other 2xx (201/202/204/...) as a
    failure even when transport succeeded and Benivo returned no error --
    e.g. 204 No Content, a normal, bodyless PATCH-success convention, was
    treated identically to a real server error. Any 2xx is now transport
    success unless the response body explicitly says hasError=true.
    status_code is always the real HTTP status Benivo returned, so a
    genuine failure (4xx/5xx) is never confused with the 204-no-body case
    -- both share raw_response={} but are distinguished by status_code and
    success.
    """
    response = requests.patch(
        CASE_URL,
        headers=_get_headers(access_token),
        json=payload,
        timeout=REQUEST_TIMEOUT_SECONDS,
    )

    status_code = response.status_code
    body = response.json() if response.content else {}

    result = {"success": False, "status_code": status_code, "raw_response": body, "error": None}

    if not (200 <= status_code < 300) or body.get("hasError") is True:
        result["error"] = json.dumps(body, ensure_ascii=False)
        return result

    result["success"] = True
    return result


def get_case(access_token: str, case_id: Any) -> Dict[str, Any]:
    """
    Read-only GET {BENIVO_CASE_URL}/{caseId} (confirmed in UAT 2026-11-24:
    returns the case object, including contactRoles[{type, name, email}]).
    Used to verify an enrichment PATCH (Recruiter, Recruitment Agency) or a
    HiBob Employee ID PATCH actually took effect -- UAT showed a 204 PATCH
    that left the Recruiter unchanged. Accepts the case either
    wrapped in "data" or bare. Never raises for HTTP/JSON problems; error
    carries the status and Benivo's description only, never the token.
    """
    if not CASE_URL:
        return {"success": False, "status_code": None, "case": None, "error": "BENIVO_CASE_URL is not configured."}

    response = requests.get(
        f"{CASE_URL.rstrip('/')}/{case_id}",
        headers=_get_headers(access_token),
        timeout=REQUEST_TIMEOUT_SECONDS,
    )

    result: Dict[str, Any] = {"success": False, "status_code": response.status_code, "case": None, "error": None}

    try:
        body = response.json() if response.content else {}
    except ValueError:
        result["error"] = f"HTTP {response.status_code}: response body is not valid JSON."
        return result

    if not isinstance(body, dict):
        result["error"] = f"HTTP {response.status_code}: unexpected response shape."
        return result

    if response.status_code != 200 or body.get("hasError") is True:
        message = body.get("message")
        description = message.get("description") if isinstance(message, dict) else message
        result["error"] = f"HTTP {response.status_code}: {str(description)[:200] if description else 'case read failed'}"
        return result

    case = body["data"] if isinstance(body.get("data"), dict) else body
    result["case"] = case
    result["success"] = True
    return result

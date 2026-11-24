"""Raw Benivo API calls: authentication, reference data, user/assignment lookup, user creation, Case PATCH.

No business logic here (no office/policy resolution, no candidate selection)
-- see app/services for that. Generalized from the original
create_user_benivo.py, which remains untouched in legacy/ as a standalone
single-candidate test script.
"""

import json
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
# Optional (only needed when BENIVO_AGENCY_SYNC_ENABLED=true).
CLIENT_FORM_URL = config.BENIVO_CLIENT_FORM_URL

REQUEST_TIMEOUT_SECONDS = 30


def _get_headers(access_token: str) -> Dict[str, str]:
    return {
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": "PostmanRuntime/7.43.0",
    }


def get_access_token() -> str:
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


def find_user_by_email(access_token: str, email: str) -> Dict[str, Any]:
    response = requests.post(
        USER_ASSIGNMENT_URL,
        headers=_get_headers(access_token),
        json={"email": email},
        timeout=REQUEST_TIMEOUT_SECONDS,
    )

    body = response.json() if response.content else {}
    found = False
    benivo_user_id = None
    benivo_assignment_id = None

    if response.status_code == 200 and body.get("hasError") is not True:
        data = body.get("data") or {}
        user = data.get("user") if isinstance(data, dict) else None

        if isinstance(user, dict) and (user.get("email") or "").lower() == email.lower():
            found = True
            benivo_user_id = user.get("benivoId") or user.get("benivoID") or user.get("BenivoID")

        assignments = data.get("assignments") if isinstance(data, dict) else None

        if isinstance(assignments, list) and assignments:
            first_assignment = assignments[0]

            if isinstance(first_assignment, dict):
                benivo_assignment_id = first_assignment.get("assignmentId") or first_assignment.get("assignmentID")

    return {
        "found": found,
        "status_code": response.status_code,
        "benivo_user_id": benivo_user_id,
        "benivo_assignment_id": benivo_assignment_id,
        "raw_response": body,
    }


def get_user_assignments(access_token: str, email: str) -> Dict[str, Any]:
    """
    Read-only: the same user-lookup endpoint find_user_by_email() uses
    (POST-shaped, but a lookup -- it creates/changes nothing), returning the
    FULL assignments list instead of only assignments[0]. Used by
    bob_reconciliation_service to read the live startDateOfAssignment/
    endDateOfAssignment of a specific case. find_user_by_email() is
    deliberately left untouched so posting behavior cannot change.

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


def update_client_form(access_token: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    """
    POST /v3/api/ClientForm (BENIVO_CLIENT_FORM_URL). Sends payload as-is --
    see case_enrichment_service.build_agency_client_form_payload() for the
    exact shape and why it carries no benivoFields. Same success rule as
    update_case(): any 2xx without hasError=true.

    The contract was observed from the Benivo UI's own request (2026-11
    UAT), not from API documentation: whether it accepts this integration's
    client-credentials token, and whether omitted clientOptions/benivoFields
    are preserved, must be verified in UAT before enabling
    BENIVO_AGENCY_SYNC_ENABLED. A non-JSON or non-object body is reported,
    never raised.
    """
    if not CLIENT_FORM_URL:
        return {"success": False, "status_code": None, "raw_response": None, "error": "BENIVO_CLIENT_FORM_URL is not configured."}

    response = requests.post(
        CLIENT_FORM_URL,
        headers=_get_headers(access_token),
        json=payload,
        timeout=REQUEST_TIMEOUT_SECONDS,
    )

    status_code = response.status_code
    result: Dict[str, Any] = {"success": False, "status_code": status_code, "raw_response": None, "error": None}

    try:
        body = response.json() if response.content else {}
    except ValueError:
        result["error"] = f"HTTP {status_code}: response body is not valid JSON."
        return result

    result["raw_response"] = body
    has_error = isinstance(body, dict) and body.get("hasError") is True

    if not (200 <= status_code < 300) or has_error:
        result["error"] = json.dumps(body, ensure_ascii=False)[:2000]
        return result

    result["success"] = True
    return result


def get_case(access_token: str, case_id: Any) -> Dict[str, Any]:
    """
    Read-only GET {BENIVO_CASE_URL}/{caseId} (confirmed in UAT 2026-11-24:
    returns the case object, including contactRoles[{type, name, email}]).
    Used to verify a Recruiter PATCH actually took effect -- UAT showed a
    204 PATCH that left the Recruiter unchanged. Accepts the case either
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

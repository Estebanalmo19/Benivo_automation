"""Post-create Case enrichment: Recruiter contact role and Recruitment Agency.

Pure resolution + payload builders only -- no I/O. posting_service.
post_single_candidate() calls these after a successful create-user (the
caseId/memberId only exists then) and benivo_client sends them.

Recruiter -- PATCH /clients/v1/Case, data.contactRolesByType.Recruiter.
  Confirmed 2026-11 UAT: a manually assigned Recruiter reads back from
  GET /clients/v1/Case/{id} as contactRoles[{type: "Recruiter", name,
  email}]. The Clients API Swagger directs new integrations to WRITE
  contactRolesByType, which merges only the supplied role type.
  contactRoles is a replace-set (would clear every other role on the
  case) and must never be sent from here.

  Source: Jobvite application.job.primaryRecruiter (firstName, lastName,
  email). Confirmed against real data 2026-11-24 (read-only): Jobvite has
  NO "email" key on primaryRecruiter at all (0 of 393,942 applications) --
  the keys are firstName/lastName/userId/userName, and userName holds the
  recruiter's login email (100% email-shaped in the Mobility scope). So
  "email" is read first if Jobvite ever adds it, otherwise userName, and
  only an email-shaped value is ever sent. Phone and job title are never
  sent.

Recruitment Agency -- POST /v3/api/ClientForm, clientOptions fieldId
  (BENIVO_AGENCY_CLIENT_FORM_FIELD_ID, 251 in UAT), free text. Source:
  candidates.agency_name, already derived by synchronization_service.py
  (application.source only when sourceType='Agency', else NULL) -- reused
  here, never re-parsed.
"""

import re
from typing import Any, Dict, Optional, Tuple

RECRUITER_ROLE_TYPE = "Recruiter"

# Deliberately simple: one "@", a dot in the domain, no whitespace. Enough
# to reject userIds/blank/garbage without rejecting real addresses.
_EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _clean_text(value: Any) -> Optional[str]:
    """Trim and collapse internal whitespace; None for non-strings/blank."""
    if not isinstance(value, str):
        return None

    cleaned = " ".join(value.split())
    return cleaned or None


def resolve_primary_recruiter(primary_recruiter: Any) -> Tuple[Optional[Dict[str, str]], Optional[str]]:
    """
    Jobvite primaryRecruiter object -> ({"name", "email"}, None) when every
    required component is present, else (None, skip_reason). Never invents
    a missing component.
    """
    if not isinstance(primary_recruiter, dict):
        return None, "Jobvite primaryRecruiter is missing."

    first_name = _clean_text(primary_recruiter.get("firstName"))
    last_name = _clean_text(primary_recruiter.get("lastName"))
    raw_email = _clean_text(primary_recruiter.get("email")) or _clean_text(primary_recruiter.get("userName"))
    email = raw_email.lower() if raw_email and _EMAIL_PATTERN.match(raw_email) else None

    missing = [
        name
        for name, value in (("firstName", first_name), ("lastName", last_name), ("email", email))
        if value is None
    ]

    if missing:
        return None, f"Jobvite primaryRecruiter missing/invalid: {', '.join(missing)}."

    return {"name": f"{first_name} {last_name}", "email": email}, None


def build_recruiter_case_payload(case_id: Any, recruiter: Dict[str, str]) -> Dict[str, Any]:
    """
    PATCH /clients/v1/Case body (same findBy/data envelope as
    posting_service.build_case_update_payload()). Only contactRolesByType
    with only the Recruiter key -- no other Case field, never contactRoles.
    """
    return {
        "findBy": {"caseId": case_id},
        "data": {
            "contactRolesByType": {
                RECRUITER_ROLE_TYPE: {"name": recruiter["name"], "email": recruiter["email"]},
            },
        },
    }


def verify_recruiter_read_back(case: Any, recruiter: Dict[str, str]) -> Optional[str]:
    """
    None when the case read back from Benivo holds exactly the Recruiter we
    sent, else a verification-mismatch error. Both sides are compared after
    the same normalization resolve_primary_recruiter() applies (whitespace
    collapsed; email lowercased); otherwise exact, case-sensitive. A 204
    alone is never proof: UAT 2026-11-24 returned 204 for a name change
    Benivo did not apply.
    """
    roles = case.get("contactRoles") if isinstance(case, dict) else None
    recruiters = [r for r in roles if isinstance(r, dict) and r.get("type") == RECRUITER_ROLE_TYPE] if isinstance(roles, list) else []

    if len(recruiters) != 1:
        return f"Recruiter verification mismatch: expected 1 Recruiter contact role on read-back, found {len(recruiters)}."

    actual_name = _clean_text(recruiters[0].get("name"))
    actual_email = _clean_text(recruiters[0].get("email"))
    actual_email = actual_email.lower() if actual_email else None
    mismatched = [
        field
        for field, actual, expected in (("name", actual_name, recruiter["name"]), ("email", actual_email, recruiter["email"]))
        if actual != expected
    ]

    if mismatched:
        return f"Recruiter verification mismatch on read-back: {', '.join(mismatched)} differ from the values sent."

    return None


def resolve_agency_name(agency_name: Any) -> Optional[str]:
    """candidates.agency_name sent exactly as stored; None when absent/blank."""
    if not isinstance(agency_name, str) or not agency_name.strip():
        return None

    return agency_name


def build_agency_client_form_payload(member_id: Any, field_id: Optional[int], agency_name: str) -> Dict[str, Any]:
    """
    POST /v3/api/ClientForm body: memberId (= caseId/assignmentId, confirmed
    in UAT for case 1013752) and exactly ONE clientOptions entry.

    Deliberately NO "benivoFields": the UI request carried employee_id/
    job_level/host_job_title with the values the form currently held (empty
    for that test case); replaying empty/default values would risk clearing
    real data on other cases. No other clientOptions entry is sent for the
    same reason. No ClientForm read endpoint is confirmed, so values cannot
    be read-and-replayed either -- whether the endpoint preserves omitted
    fields must be verified in UAT before BENIVO_AGENCY_SYNC_ENABLED is
    turned on.
    """
    return {
        "memberId": member_id,
        "clientOptions": [
            {
                "fieldId": field_id,
                "optionId": None,
                "userInput": agency_name,
                "isClientForm": True,
            }
        ],
    }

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

  Source: the recruiter ASSIGNED TO THE CANDIDATE, not the requisition's
  primary recruiter (UAT 2026-11-25, application pZeYGzwV: primaryRecruiter
  was Rodel Tahir, the assigned recruiter Rashma Rani). Jobvite
  application.customField[] entry with fieldCode "recruiter" holds the
  assigned recruiter's login email; it is matched (trimmed, case-
  insensitive) against userName in application.job.recruiters[], whose
  firstName + lastName give the name. If the assigned recruiter is missing
  or not found in job.recruiters, nothing is sent -- there is deliberately
  NO fallback to job.primaryRecruiter (could be the wrong person) and the
  Sourcer field is never used. Only an email-shaped value is ever sent.
  Phone and job title are never sent.

Recruitment Agency -- PATCH /clients/v1/Case, data.recruitmentAgency (free
  text). Enabled in UAT by Benivo 2026-11-30 (Andrew named the field key
  "recruitment_agency"; the Clients API Swagger documents it as camelCase
  recruitmentAgency directly under data, and GET /clients/v1/Case/{id}
  returns it). Benivo ignores unknown property names with a 204, so the
  value is always verified by read-back before SUCCESS is recorded.
  data.recruiterName (the agency CONTACT) is a different field and is never
  sent -- the internal Jobvite Recruiter goes through contactRolesByType.
  Replaces the earlier POST /v3/api/ClientForm (fieldId 251) attempt, which
  Benivo rejected with 403 for this integration's credentials. Source:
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


def _normalize_email(value: Any) -> Optional[str]:
    """Trimmed, lowercased email; None when absent or not email-shaped."""
    cleaned = _clean_text(value)
    return cleaned.lower() if cleaned and _EMAIL_PATTERN.match(cleaned) else None


def resolve_assigned_recruiter(
    assigned_recruiter_email: Any, job_recruiters: Any
) -> Tuple[Optional[Dict[str, str]], Optional[str]]:
    """
    Assigned recruiter email (application.customField fieldCode=recruiter)
    + application.job.recruiters[] -> ({"name", "email"}, None) when the
    email matches exactly one recruiter whose first and last name are both
    present, else (None, skip_reason). Never invents a missing component and
    never falls back to job.primaryRecruiter.
    """
    email = _normalize_email(assigned_recruiter_email)

    if email is None:
        return None, "Jobvite assigned recruiter (customField 'recruiter') is missing or not an email."

    entries = job_recruiters if isinstance(job_recruiters, list) else []
    matches = [r for r in entries if isinstance(r, dict) and _normalize_email(r.get("userName")) == email]

    if not matches:
        return None, "Jobvite assigned recruiter not found in application.job.recruiters."

    names = {(_clean_text(r.get("firstName")), _clean_text(r.get("lastName"))) for r in matches}

    if len(names) != 1:
        return None, "Jobvite assigned recruiter matches multiple application.job.recruiters entries with different names."

    first_name, last_name = names.pop()
    missing = [name for name, value in (("firstName", first_name), ("lastName", last_name)) if value is None]

    if missing:
        return None, f"Jobvite assigned recruiter missing: {', '.join(missing)}."

    return {"name": f"{first_name} {last_name}", "email": email}, None


def resolve_candidate_recruiter(candidate: Dict[str, Any]) -> Tuple[Optional[Dict[str, str]], Optional[str]]:
    """resolve_assigned_recruiter() over the fields candidate_repository.RECRUITER_SOURCE_FIELDS selects."""
    return resolve_assigned_recruiter(candidate.get("assigned_recruiter_email"), candidate.get("job_recruiters"))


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
    the same normalization resolve_assigned_recruiter() applies (whitespace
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


def build_agency_case_payload(case_id: Any, agency_name: str) -> Dict[str, Any]:
    """
    PATCH /clients/v1/Case body: the same findBy/data envelope as the
    Recruiter PATCH, carrying ONLY recruitmentAgency (a partial update --
    every omitted Case field is left untouched by Benivo).
    """
    return {"findBy": {"caseId": case_id}, "data": {"recruitmentAgency": agency_name}}


def verify_agency_read_back(case: Any, agency_name: str) -> Optional[str]:
    """
    None when the case read back from Benivo holds the Recruitment Agency we
    sent (both sides whitespace-collapsed, otherwise exact and
    case-sensitive), else a verification-mismatch error. A 204 alone is
    never proof: Benivo answers 204 for a property name it ignores.
    """
    actual = _clean_text(case.get("recruitmentAgency")) if isinstance(case, dict) else None

    if actual is None:
        return "Recruitment Agency verification mismatch: recruitmentAgency is empty on read-back."

    if actual != _clean_text(agency_name):
        return "Recruitment Agency verification mismatch: read-back value differs from the value sent."

    return None

"""Jobvite workplace -> Benivo office resolution: explicit mapping + live refdata lookup only. No fuzzy matching."""

import logging
from typing import Any, Dict, FrozenSet, NamedTuple, Optional, Set, Tuple

logger = logging.getLogger(__name__)

# Explicit, centrally maintained Jobvite -> Benivo Workplace (officeName)
# rules. Mobility 2026-12 supersedes the earlier site-only mapping
# (WORKPLACE_TO_OFFICE_NAME, e.g. "serbia live casino" -> "Serbia (Live
# Casino)"): Serbia, Romania and UAE RAK now have separate ARRISE and ARRISE
# Live workplaces, so the site alone no longer identifies one.
#
# A candidate resolves to a rule only when ALL of these match exactly
# (after normalize_for_lookup -- casing/whitespace only, never substring):
#   - company   <- application.job.company ("ARRISE" / "ARRISE Live";
#                  "ARRISE" never matches "ARRISE Live" or vice versa)
#   - country   <- application.job.location "Country, City" (candidates
#                  .location; never the legacy host_country column)
#   - city      <- same location string, only where the rule names a city
#                  (UAE Dubai vs Ras Al-Khaimah, India Noida vs Pune)
#   - site      <- application.job.customField['site'] (candidates
#                  .workplace, kept raw for audit/reporting) must be one of
#                  the rule's supported sites -- guards real contradictions
#                  in the data, e.g. location "United Arab Emirates, Dubai"
#                  with site "RAK Live Casino", or Romania + "Bulgaria Live
#                  Casino". Supported sites validated 2026-12-10 against
#                  every Jobvite requisition (company x location x site).
# Anything else (missing company, Pragmatic Play, Canada/Colombia +
# ARRISE, Bulgaria + ARRISE Live, a contradictory site, ...) resolves to
# None -> PENDING_OFFICE_MAPPING; there is never a fallback to another
# company's or another city's workplace.
#
# Gibraltar is deliberately absent: Mobility lists both "Gibraltar (Head
# Office)" and "Gibraltar (ARRISE)", and no Jobvite field distinguishes them
# (sites are "Gibraltar ARRISE" / "Gibraltar - Elm", location is always
# "Gibraltar, Gibraltar", for both companies). Pending Mobility clarification.
#
# officeId is intentionally NEVER stored here: it is always looked up by
# exact officeName in the current environment's live refdata (UAT and
# production ids differ; Benivo confirmed 2026-08-06 that refdata's id is
# its PublicId). An officeName missing from refdata resolves to no office --
# an existing office's id is never reused because the country matches.
class WorkplaceRule(NamedTuple):
    country: str
    city: Optional[str]  # None = any city in the country
    company: str
    sites: FrozenSet[str]
    office_name: str


_ARRISE = "arrise"
_ARRISE_LIVE = "arrise live"
_UAE = "united arab emirates"
_RAK = "ras al-khaimah"

_MALTA_SITES = frozenset({"malta"})
_BULGARIA_SITES = frozenset({"bulgaria", "bulgaria live casino"})
_LATVIA_SITES = frozenset({"latvia"})
_SERBIA_SITES = frozenset({"serbia", "serbia live casino"})
_ROMANIA_SITES = frozenset({"romania", "romania live casino"})
_UAE_DUBAI_SITES = frozenset({"uae"})
_UAE_RAK_SITES = frozenset({"rak live casino", "uae", "uae (rak)"})
_CANADA_SITES = frozenset({"canada live casino"})
_COLOMBIA_SITES = frozenset({"colombia live casino"})
_INDIA_SITES = frozenset({"india"})
_ISLE_OF_MAN_SITES = frozenset({"isle of man"})
_POLAND_SITES = frozenset({"poland"})

WORKPLACE_RULES: Tuple[WorkplaceRule, ...] = (
    WorkplaceRule("malta", None, _ARRISE, _MALTA_SITES, "Malta (ARRISE)"),
    WorkplaceRule("bulgaria", None, _ARRISE, _BULGARIA_SITES, "Bulgaria (ARRISE)"),
    WorkplaceRule("latvia", None, _ARRISE, _LATVIA_SITES, "Latvia (ARRISE)"),
    WorkplaceRule("serbia", None, _ARRISE_LIVE, _SERBIA_SITES, "Serbia (ARRISE Live)"),
    WorkplaceRule("serbia", None, _ARRISE, _SERBIA_SITES, "Serbia (ARRISE)"),
    WorkplaceRule("romania", None, _ARRISE_LIVE, _ROMANIA_SITES, "Romania (ARRISE Live)"),
    WorkplaceRule("romania", None, _ARRISE, _ROMANIA_SITES, "Romania (ARRISE)"),
    WorkplaceRule(_UAE, "dubai", _ARRISE, _UAE_DUBAI_SITES, "UAE, Dubai (ARRISE)"),
    WorkplaceRule(_UAE, _RAK, _ARRISE_LIVE, _UAE_RAK_SITES, "UAE, RAK (ARRISE Live)"),
    WorkplaceRule(_UAE, _RAK, _ARRISE, _UAE_RAK_SITES, "UAE, RAK (ARRISE)"),
    WorkplaceRule("canada", None, _ARRISE_LIVE, _CANADA_SITES, "Canada (ARRISE Live)"),
    WorkplaceRule("colombia", None, _ARRISE_LIVE, _COLOMBIA_SITES, "Colombia (ARRISE Live)"),
    WorkplaceRule("india", "noida", _ARRISE, _INDIA_SITES, "India, Noida (ARRISE)"),
    WorkplaceRule("india", "pune", _ARRISE_LIVE, _INDIA_SITES, "India, Pune (ARRISE Live)"),
    WorkplaceRule("isle of man", None, _ARRISE, _ISLE_OF_MAN_SITES, "Isle of Man (ARRISE)"),
    WorkplaceRule("poland", None, _ARRISE, _POLAND_SITES, "Poland (ARRISE)"),
)

# Explicit, reviewed Benivo officeName -> hostCountry mapping. Confirmed
# 2026-08-06 by official email from Benivo listing the full office
# catalogue (display name + PublicId) -- this is a business mapping over
# that confirmed catalogue, not inferred from any candidate data. Covers
# every office in the catalogue, including ones WORKPLACE_TO_OFFICE_NAME
# doesn't route to yet, since it's a property of the office itself.
#
# Deliberately NOT derived from the candidate's address/location fields
# (jv_arrise_data_schema country/city, candidates.host_country/
# host_city) -- those were investigated and found to have no confirmed
# Jobvite source (see synchronization_service.py comments). hostCountry
# here comes only from which Benivo office the candidate's workplace
# resolves to.
OFFICE_NAME_TO_HOST_COUNTRY = {
    "Serbia (Live Casino)": "Serbia",
    "Serbia (Global)": "Serbia",
    "UAE (Live Casino)": "UAE",
    "UAE (Global)": "UAE",
    "Bulgaria (Live Casino)": "Bulgaria",
    "Malta (Global)": "Malta",
    "Romania (Live Casino)": "Romania",
    "Romania (Global)": "Romania",
    "Colombia (Live Casino)": "Colombia",
    "Canada (Live Casino)": "Canada",
    "Brazil (Live Casino)": "Brazil",
    "Latvia (Global)": "Latvia",
    "Gibraltar (Head office)": "Gibraltar",
    # Mobility 2026-12 Workplace list (see WORKPLACE_RULES).
    "Malta (ARRISE)": "Malta",
    "Bulgaria (ARRISE)": "Bulgaria",
    "Latvia (ARRISE)": "Latvia",
    "Serbia (ARRISE Live)": "Serbia",
    "Serbia (ARRISE)": "Serbia",
    "Romania (ARRISE Live)": "Romania",
    "Romania (ARRISE)": "Romania",
    "UAE, Dubai (ARRISE)": "UAE",
    "UAE, RAK (ARRISE Live)": "UAE",
    "UAE, RAK (ARRISE)": "UAE",
    "Canada (ARRISE Live)": "Canada",
    "Colombia (ARRISE Live)": "Colombia",
    "India, Noida (ARRISE)": "India",
    "India, Pune (ARRISE Live)": "India",
    "Isle of Man (ARRISE)": "Isle of Man",
    "Poland (ARRISE)": "Poland",
    "Gibraltar (ARRISE)": "Gibraltar",
}


def normalize_for_lookup(value: Optional[str]) -> str:
    """Whitespace/casing normalization for lookup only -- never stored or sent to Benivo."""
    if not value:
        return ""
    return " ".join(value.strip().split()).lower()


def parse_job_location(location: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    """Jobvite job location "Country, City" -> (country, city), each trimmed; None for missing parts."""
    if not location or not location.strip():
        return None, None

    country, _, city = location.partition(",")
    return country.strip() or None, city.strip() or None


def resolve_office_name(workplace: Optional[str], company: Optional[str], location: Optional[str]) -> Optional[str]:
    """
    Exact WORKPLACE_RULES match on (company, country, city where required,
    supported site): the Benivo officeName to look up, or None. No fuzzy or
    partial matching and no fallback.
    """
    site = normalize_for_lookup(workplace)
    company_key = normalize_for_lookup(company)
    country, city = (normalize_for_lookup(part) for part in parse_job_location(location))

    if not (site and company_key and country):
        return None

    matches = [
        rule
        for rule in WORKPLACE_RULES
        if rule.company == company_key
        and rule.country == country
        and (rule.city is None or rule.city == city)
        and site in rule.sites
    ]

    # The rule table is unambiguous by construction (see tests); an overlap
    # would be a configuration error -- never pick one of several.
    return matches[0].office_name if len(matches) == 1 else None


def resolve_candidate_office_name(candidate: Dict[str, Any]) -> Optional[str]:
    """resolve_office_name() over the candidate fields candidate_repository selects."""
    return resolve_office_name(candidate.get("workplace"), candidate.get("job_company"), candidate.get("location"))


def available_office_names(refdata: Optional[Dict[str, Any]]) -> Optional[Set[str]]:
    """Exact officeNames that carry an id in live refdata; None when refdata is absent or malformed."""
    offices = refdata.get("offices") if isinstance(refdata, dict) else None

    if not isinstance(offices, list):
        return None

    return {o["officeName"] for o in offices if isinstance(o, dict) and o.get("officeName") and o.get("id")}


def resolve_host_country(office_name: Optional[str]) -> Optional[str]:
    """Explicit OFFICE_NAME_TO_HOST_COUNTRY mapping only. office_name must be an exact Benivo officeName, not a workplace."""
    if office_name is None:
        return None
    return OFFICE_NAME_TO_HOST_COUNTRY.get(office_name)


def resolve_office(candidate: Dict[str, Any], refdata: Optional[Dict[str, Any]]) -> Optional[Dict[str, str]]:
    """
    1. Read candidate.workplace (raw site), job_company and location.
    2/3. Normalize + translate via the explicit WORKPLACE_RULES.
    4/5. Find that exact officeName in live refdata, retrieve the real officeId (Benivo's PublicId).
    6. Attach hostCountry via the explicit OFFICE_NAME_TO_HOST_COUNTRY mapping.
    Never guesses, never generates or infers an officeId or hostCountry, no
    fuzzy matching, and hostCountry is never derived from the candidate's
    own address/location data -- only from the resolved Benivo office.
    """
    if refdata is None:
        return None

    workplace = candidate.get("workplace")
    office_name = resolve_candidate_office_name(candidate)

    if office_name is None:
        logger.info(
            "Unresolved workplace: site=%r company=%r location=%r matches no WORKPLACE_RULES entry.",
            workplace,
            candidate.get("job_company"),
            candidate.get("location"),
        )
        return None

    offices = refdata.get("offices")

    if not isinstance(offices, list):
        return None

    for office in offices:
        if isinstance(office, dict) and office.get("officeName") == office_name and office.get("id"):
            resolved_office_name = office.get("officeName", "")
            return {
                "officeId": office.get("id"),
                "officeName": resolved_office_name,
                "hostCountry": resolve_host_country(resolved_office_name),
            }

    logger.info(
        "Unresolved office: workplace=%r translated to expected Benivo officeName=%r, "
        "but no matching office exists in the current environment's reference data.",
        workplace,
        office_name,
    )
    return None

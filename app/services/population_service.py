"""Centralized Benivo Population resolution: dealer_shuffler (Jobvite controlled
selector) + mobility_vip (is_vip) -> population.

This module is the ONE place the Population business rule lives -- every
consumer (Create User payload, Payload Preview, Ready To Post, Executive
Summary) calls resolve_population_values()/resolve_population() rather than
re-deriving it from dealer_shuffler/is_vip itself.

SUPERSEDES the 2026-09-04 version of this module, which special-cased an
exact-match allowlist of only "Presenter"/"Game Presenter"/"Shuffler".
Confirmed with Mobility 2026-09-04 (second round): dealer_shuffler
(Jobvite's job.customField[fieldCode='dealer__shuffler'], the real
fieldCode confirmed against actual data -- see candidate_repository.
DEALER_SHUFFLER_SUBQUERY) is a CONTROLLED SELECTOR (a fixed dropdown on the
job posting form, not free text). The confirmed rule is deliberately
broader than any named allowlist: ANY real catalog value the field can
hold -- not just "Presenter"/"Shuffler" -- means the candidate is a Game
Presenter/Shuffler/Dealer-type role and Population is "Game Presenters and
Shufflers". The only case that does NOT qualify is the field genuinely
carrying no real selection (missing/null, or the field's own "not
applicable" placeholder value) -- see is_dealer_shuffler_catalog_value().

Real catalog inspected 2026-09-04 (job-level, ALL 372,747 Jobvite
applications, no LIMIT): exactly 6 distinct values --
  "Presenter"                 83,702
  "Dealer"                    64,218
  "Shuffler"                  14,709
  "Gameshow host"              1,515
  "n/a"                          105  <- the field's own "not applicable" placeholder
  "Prive Specialist Dealer"        70
"n/a" is deliberately excluded from the catalog match -- confirmed by
checking where it actually occurs: dealer_shuffler is asked on EVERY job
posting (164,319 total rows, far more than only Presenter/Shuffler/Dealer-
titled jobs), so "n/a" is how a non-Presenter/Shuffler/Dealer job (e.g. a
Software Engineer posting) answers this question -- it means "this role is
not any of those", the functional equivalent of the field being unset, not
a 7th real role. "Premium Game Host" (mentioned as a possible catalog value)
was investigated and is NOT a dealer_shuffler value in the real data -- it
is a job TITLE (382 rows); every one of those job postings' own
dealer_shuffler value is "Presenter", already covered by the catalog match.
Should a genuinely new catalog value appear in the future (e.g. "Premium
Game Host" is ever actually added as a dealer_shuffler selector option),
is_dealer_shuffler_catalog_value() already matches it automatically -- no
allowlist to update, since ANY non-blank, non-"n/a" value qualifies.

Confirmed business rule (2026-09-04, second round):
  1. dealer_shuffler holds any real catalog value (i.e. is present and is
     not the field's "n/a"/blank placeholder)
       -> "Game Presenters and Shufflers"
  2. Otherwise, Host Country United Arab Emirates + Host City Ras
     Al-Khaimah + Company ARRISE Live + a confirmed non-Presenter/Shuffler
     position (Mobility, 2026-12 -- see resolve_population())
       -> "RAK Operational Staff"
  3. Otherwise, mobility_vip (is_vip) is True
       -> "Tier 1"
  4. Otherwise
       -> "Tier 3"

Do NOT infer this from Jobvite job_title or HiBob hr_work_title -- both
were investigated and rejected as sources; dealer_shuffler alone is
authoritative.

These three Population strings are simultaneously the business label AND
the exact Benivo API value -- Mobility's rule already speaks in Benivo's
own refdata['policies'] vocabulary ("Tier 1", "Tier 3", "Game Presenters
and Shufflers" all appear there verbatim -- see migrations/0004's
comment), so there is no separate translation step to guess or misspell.

Which Benivo API field carries this value: confirmed 2026-09-04 -- UAT
evidence shows the Create User "policy" value is what appears as
Population in the Benivo UI. See posting_service.build_benivo_payload()
for the one place that value is wired into the outbound "policy" field.
"""

from typing import Any, Dict, Optional, Tuple

from app.models.domain import (
    POPULATION_GAME_PRESENTERS_AND_SHUFFLERS,
    POPULATION_RAK_OPERATIONAL_STAFF,
    POPULATION_TIER_1,
    POPULATION_TIER_3,
)
from app.services.office_resolution_service import normalize_for_lookup, parse_job_location

# The field's own "not applicable" placeholder(s) -- confirmed real value
# is "n/a" (105 rows); the other spellings are defensive normalization,
# not separately confirmed in real data, in case of future data variance.
_NOT_A_REAL_CATALOG_VALUE = {"n/a", "na", "none", "not applicable"}

_VALID_POPULATION_VALUES = (
    POPULATION_GAME_PRESENTERS_AND_SHUFFLERS,
    POPULATION_RAK_OPERATIONAL_STAFF,
    POPULATION_TIER_1,
    POPULATION_TIER_3,
)

# RAK Operational Staff (Mobility, 2026-12). Host Country/City come from
# Jobvite application.job.location ("Country, City" -- candidates
# .location), Company from application.job.company. Exact normalized
# matches only: "ARRISE" is never treated as "ARRISE Live".
_RAK_HOST_COUNTRY = "united arab emirates"
_RAK_HOST_CITY = "ras al-khaimah"
_RAK_COMPANY = "arrise live"

# Jobvite application.job.categoryName for the Presenter/Shuffler
# requisition template. The payload carries no template id; validated
# 2026-12-10 against every Jobvite requisition: dealer__shuffler is present
# ONLY on this category (266 requisitions) and on no other category, so the
# category is the structured template equivalent.
GAME_PRESENTER_SHUFFLER_CATEGORY = "game presenters and shufflers"

POSITION_GAME_PRESENTER_SHUFFLER = "game_presenter_shuffler"
POSITION_OTHER = "other"
POSITION_UNKNOWN = "unknown"


def is_dealer_shuffler_catalog_value(dealer_shuffler: Optional[str]) -> bool:
    """
    True for any real, non-blank dealer_shuffler value OTHER than the
    field's own "n/a" placeholder -- confirmed 2026-09-04: dealer_shuffler
    is a controlled selector (closed dropdown), so trusting the field's
    mere presence (rather than matching specific named strings) is the
    authoritative signal, per Mobility's explicit instruction not to
    special-case only Presenter/Shuffler.
    """
    if not dealer_shuffler:
        return False

    normalized = dealer_shuffler.strip().lower()

    if not normalized:
        return False

    return normalized not in _NOT_A_REAL_CATALOG_VALUE


def classify_position(dealer_shuffler: Optional[str], job_category: Optional[str]) -> str:
    """
    Structured position type, never from job title text:
      - Presenter/Shuffler: dealer_shuffler holds a catalog value OR the
        requisition category is the Presenter/Shuffler template category
        (covers that category's "n/a" rows -- ambiguous, so treated as
        Presenter/Shuffler rather than as confirmed operational staff).
      - other: a non-blank, different category and no catalog value.
      - unknown: category missing -- never assumed to be "other".
    """
    category = normalize_for_lookup(job_category)

    if is_dealer_shuffler_catalog_value(dealer_shuffler) or category == GAME_PRESENTER_SHUFFLER_CATEGORY:
        return POSITION_GAME_PRESENTER_SHUFFLER

    if not category:
        return POSITION_UNKNOWN

    return POSITION_OTHER


def is_rak_operational_staff(
    location: Optional[str], company: Optional[str], job_category: Optional[str], dealer_shuffler: Optional[str]
) -> bool:
    """All four Mobility conditions; any missing/ambiguous input -> False."""
    host_country, host_city = parse_job_location(location)

    return (
        normalize_for_lookup(host_country) == _RAK_HOST_COUNTRY
        and normalize_for_lookup(host_city) == _RAK_HOST_CITY
        and normalize_for_lookup(company) == _RAK_COMPANY
        and classify_position(dealer_shuffler, job_category) == POSITION_OTHER
    )


def resolve_population(
    dealer_shuffler: Optional[str],
    is_vip: Optional[bool],
    location: Optional[str] = None,
    company: Optional[str] = None,
    job_category: Optional[str] = None,
) -> str:
    """
    The one centralized Population-resolution rule. Precedence:
      1. dealer_shuffler catalog value          -> Game Presenters and Shufflers
      2. RAK Operational Staff (all conditions) -> RAK Operational Staff
         (Mobility: takes precedence over the existing rules whenever all
         its conditions hold -- including over Tier 1 for a VIP)
      3. is_vip                                 -> Tier 1
      4. otherwise                              -> Tier 3
    Rule 2 can never fire when rule 1 would (it requires a non-Presenter/
    Shuffler position), so its position relative to rule 1 is immaterial.
    """
    if is_dealer_shuffler_catalog_value(dealer_shuffler):
        return POPULATION_GAME_PRESENTERS_AND_SHUFFLERS

    if is_rak_operational_staff(location, company, job_category, dealer_shuffler):
        return POPULATION_RAK_OPERATIONAL_STAFF

    if is_vip is True:
        return POPULATION_TIER_1

    return POPULATION_TIER_3


def resolve_population_api_value(population_name: str) -> Optional[str]:
    """
    Exact Benivo API value for a business population_name, or None if
    unrecognized (fails safe). In practice every value resolve_population()
    can return is already a confirmed API value; this stays a separate
    step only for symmetry and to guard against a future caller passing an
    arbitrary string.
    """
    return population_name if population_name in _VALID_POPULATION_VALUES else None


def resolve_population_values(
    dealer_shuffler: Optional[str],
    is_vip: Optional[bool],
    location: Optional[str] = None,
    company: Optional[str] = None,
    job_category: Optional[str] = None,
) -> Tuple[str, Optional[str]]:
    """(population_name, population_api_value) -- population_name is never overwritten by the API-specific label."""
    population_name = resolve_population(dealer_shuffler, is_vip, location, company, job_category)
    return population_name, resolve_population_api_value(population_name)


def resolve_candidate_population_values(candidate: Dict[str, Any]) -> Tuple[str, Optional[str]]:
    """resolve_population_values() over the candidate fields candidate_repository selects."""
    return resolve_population_values(
        candidate.get("dealer_shuffler"),
        candidate.get("is_vip"),
        candidate.get("location"),
        candidate.get("job_company"),
        candidate.get("job_category"),
    )

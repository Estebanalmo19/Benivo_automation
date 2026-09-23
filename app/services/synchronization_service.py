"""Structural synchronization of benivo.candidates from jv_arrise_data_schema.jobvite_applications.

Pure data synchronization only: no business classification, no posting
decisions. See classification_service.py for business rules.
"""

import logging
import time
from typing import Any, Dict

import psycopg2

from app.clients.database_client import transaction
from app.models.domain import MOBILITY_WORKFLOW_STATE, NO_LONGER_ELIGIBLE, POSTED
from app.services.phone_service import INTERNATIONAL_PHONE_PATTERN, SEPARATOR_CHARS_PATTERN

logger = logging.getLogger(__name__)

WORKFLOW_STATE = MOBILITY_WORKFLOW_STATE
RELOCATION_FIELD_CODE = "is_relocation_required"
RELOCATION_VALUES = ("Yes", "No")
DEFAULT_BENIVO_STATUS = "PENDING"

# benivo_status, benivo_user_id, benivo_assignment_id, benivo_profile_url,
# and benivo_response are integration-owned: intentionally absent from both
# the INSERT column list's dependency on source data and DO UPDATE SET, so
# a sync never overwrites them. benivo_status is only set to
# DEFAULT_BENIVO_STATUS on first insert; classification happens later, in
# classification_service.
#
# is_vip: confirmed 2026-08-24 -- application.customField[fieldCode=
# 'mobility_vip'] (values "Yes"/"No") is the real Jobvite source for VIP,
# superseding the earlier finding that no confirmed source existed (that
# finding covered host_country/host_city/population/the old unconfirmed
# "vip" text column -- NOT this field, which didn't exist in Jobvite yet at
# the time). is_vip IS now source-owned and refreshed every sync, exactly
# like start_date/workplace/home_country below: TRUE only when
# mobility_vip = 'Yes', FALSE when it's 'No' or the field is absent
# entirely (COALESCE guards the "absent" case, since a raw SQL comparison
# against NULL would itself evaluate to NULL, not FALSE). See
# app/services/population_service.py for the one centralized place this
# value (alongside dealer_shuffler, joined separately -- see
# candidate_repository.DEALER_SHUFFLER_SUBQUERY) feeds into a Benivo
# Population value -- never duplicate that mapping here or anywhere else.
#
# start_date, workplace, and home_country ARE source-owned and must be
# refreshed every sync (per confirmed evidence, see git history and the
# 2026-08-06 Jobvite data audit):
#   start_date    <- application.startDate (epoch-ms string), formula
#     verified against 5 rows where both source and legacy target values
#     existed: to_timestamp(ms::bigint / 1000)::date matched exactly in all 5.
#   workplace     <- application.job.customField['site'], verified against
#     816 existing target rows: 812 (99.5%) already matched this value
#     exactly.
#   home_country  <- application.customField['candidate_home_country']
#     (label "Candidate home country"). Confirmed as the correct,
#     purpose-built source (distinct from the candidate's top-level mailing
#     address country) during the 2026-08-06 audit; previously present in
#     raw_payload but never wired into this UPSERT -- benivo.candidates
#     .home_country stayed NULL despite the column already existing.
#   current_country <- raw_payload.countryName (top-level candidate-profile
#     field, sibling of firstName/lastName/email -- NOT parsed from the
#     'location' display string "city, state country", NOT
#     application.job.location which is the JOB's location). Confirmed
#     2026-08-10 while investigating why candidates with country data
#     visible in Jobvite were showing as missing home_country: neither
#     example candidate has a candidate_home_country customField entry, but
#     both -- and 100% of the 99 candidates missing home_country as of that
#     investigation -- have a populated countryName. This is the FALLBACK
#     source only; app/services/home_country_service.py resolves the
#     effective value candidates/postings actually use. home_country itself
#     is never overwritten by this fallback.
#   agency_name   <- application.sourceType / application.source (Jobvite's
#     own native ATS fields, NOT a customField -- confirmed 2026-09-08:
#     no customField named agency/recruiting_agency/vendor exists anywhere
#     in the data). sourceType is a clean, controlled enum ("Job board",
#     "Career site", "Referral", "Agency", "Sourcing", "Internal", ...);
#     source is free text whose MEANING depends entirely on sourceType --
#     confirmed by sampling real values: the job board name when
#     sourceType="Job board" (LinkedIn, Indeed, ...), an ARRISE TA team
#     member's own name when sourceType="Sourcing", an internal HiBob
#     reference when sourceType="Referral", and only the actual submitting
#     agency/contact name when sourceType="Agency" (e.g. "Randstad Romania",
#     "GRS Recruit"). So agency_name = source ONLY when sourceType='Agency',
#     else NULL -- never derived from source alone, which would incorrectly
#     capture LinkedIn/Referral/Internal/etc. as if they were agencies. See
#     migrations/0010_add_agency_name_column.sql for the full investigation.
#     Business context: Mihai/Mobility, 2026-09-08 -- Benivo scheduled
#     reporting for recruiting agencies; the Benivo-side destination field
#     is not yet confirmed (see posting_service.py), this is the Jobvite/
#     data-model half only.
#   gender        <- application.gender (a native Jobvite application
#     attribute -- same category as veteranStatus/race -- NOT a
#     customField). Confirmed 2026-09-11 while investigating UAT feedback:
#     values across all Jobvite applications are a clean 3-value set
#     (Male/Female/Undefined, no free text) with no separate gender/sex/
#     pronoun customField anywhere (application- or job-level). Stored
#     as-is, INCLUDING "Undefined" -- per the same "never normalize until
#     the destination's accepted values are known" rule agency_name and
#     every other field in this UPSERT already follow, "Undefined" is
#     Jobvite's own value, not a blank to be NULLed out. The benivo.
#     candidates.gender column already existed (pre-dates this UPSERT,
#     see legacy/legacy_candidate_upsert.py) but was never populated by
#     this active sync. Same status as agency_name: Jobvite-side data
#     preparation only -- Benivo has not confirmed a destination field, so
#     this is NOT sent in build_benivo_payload()/build_case_update_payload()
#     (see posting_service.py).
# host_country, host_city, population, vip have NO confirmed source field
# anywhere in jv_arrise_data_schema.jobvite_applications (application
# customFields, job customFields, and top-level candidate/application keys
# were all inspected) and are deliberately NOT included here.
#
# phone_number source selection (confirmed 2026-09-23, application_eid=
# pQAYmzwO / Benivo User ID 605372 investigation): plain `j.mobile AS
# phone_number` was the ORIGINAL, INCORRECT rule -- pQAYmzwO's own
# mobile="0000000" (an all-zero placeholder) while the real, "+"-prefixed
# number a recruiter had entered lived in raw_payload.homePhone instead
# (a top-level candidate field, sibling of `mobile`, NOT a customField).
# raw_payload.workPhone is a third, rarely-populated sibling. Priority
# mobile -> homePhone -> workPhone: the first candidate that would resolve
# to a valid, non-placeholder Benivo phoneNumber is stored AS-IS (raw,
# unnormalized -- phone_service.normalize_phone_number() remains the one
# place that actually cleans/validates the value, at posting time, exactly
# like the pre-existing "synced as-is" contract for mobile alone). A
# candidate is never chosen based on NULL/blank alone -- an invalid but
# non-blank mobile (placeholder or bare national number) is skipped in
# favor of a later candidate that actually resolves.
#
# This UPSERT is one bulk, set-based SQL statement across the whole
# Jobvite table -- it cannot call phone_service.normalize_phone_number()
# per row. PHONE_SOURCE_SELECTION_SQL below is instead built directly from
# that module's own SEPARATOR_CHARS_PATTERN/INTERNATIONAL_PHONE_PATTERN
# string constants (imported above, never retyped), so this SQL rule and
# the Python function can never silently drift on WHAT counts as valid --
# only their execution engine differs. See
# phone_service.select_best_phone_source() for the equivalent pure-Python
# selection logic, and test_synchronization_service.py for tests proving
# the two share the exact same pattern text.
PHONE_SOURCE_SELECTION_SQL = f"""(
        CASE
            WHEN regexp_replace(COALESCE(j.mobile, ''), '{SEPARATOR_CHARS_PATTERN}', '', 'g') ~ '{INTERNATIONAL_PHONE_PATTERN}'
                THEN j.mobile
            WHEN regexp_replace(COALESCE(j.raw_payload->>'homePhone', ''), '{SEPARATOR_CHARS_PATTERN}', '', 'g') ~ '{INTERNATIONAL_PHONE_PATTERN}'
                THEN j.raw_payload->>'homePhone'
            WHEN regexp_replace(COALESCE(j.raw_payload->>'workPhone', ''), '{SEPARATOR_CHARS_PATTERN}', '', 'g') ~ '{INTERNATIONAL_PHONE_PATTERN}'
                THEN j.raw_payload->>'workPhone'
            ELSE NULL
        END
    ) AS phone_number"""

_UPSERT_SQL = f"""
INSERT INTO benivo.candidates (
    application_eid,
    candidate_eid,
    email,
    first_name,
    last_name,
    phone_number,
    workflow_state,
    is_relocation_required,
    job_title,
    requisition_id,
    department,
    location,
    start_date,
    workplace,
    home_country,
    current_country,
    is_vip,
    agency_name,
    gender,
    source_payload,
    benivo_status,
    updated_at
)
SELECT
    j.application_eid,
    j.candidate_eid,
    LOWER(TRIM(j.email)) AS email,
    j.first_name,
    j.last_name,
    {PHONE_SOURCE_SELECTION_SQL},
    j.workflow_state,
    cf->>'value' AS is_relocation_required,
    j.job_title,
    j.requisition_id,
    j.department,
    j.location,
    CASE
        WHEN (j.raw_payload->'application'->>'startDate') ~ '^[0-9]+$'
        THEN to_timestamp((j.raw_payload->'application'->>'startDate')::bigint / 1000)::date
        ELSE NULL
    END AS start_date,
    (
        SELECT job_cf->>'value'
        FROM jsonb_array_elements(j.raw_payload->'application'->'job'->'customField') job_cf
        WHERE job_cf->>'fieldCode' = 'site'
        LIMIT 1
    ) AS workplace,
    (
        SELECT app_cf->>'value'
        FROM jsonb_array_elements(j.raw_payload->'application'->'customField') app_cf
        WHERE app_cf->>'fieldCode' = 'candidate_home_country'
        LIMIT 1
    ) AS home_country,
    NULLIF(j.raw_payload->>'countryName', '') AS current_country,
    COALESCE(
        (
            SELECT app_cf->>'value'
            FROM jsonb_array_elements(j.raw_payload->'application'->'customField') app_cf
            WHERE app_cf->>'fieldCode' = 'mobility_vip'
            LIMIT 1
        ) = 'Yes',
        FALSE
    ) AS is_vip,
    CASE
        WHEN j.raw_payload->'application'->>'sourceType' = 'Agency'
        THEN NULLIF(j.raw_payload->'application'->>'source', '')
        ELSE NULL
    END AS agency_name,
    j.raw_payload->'application'->>'gender' AS gender,
    j.raw_payload,
    %(default_status)s,
    NOW()
FROM jv_arrise_data_schema.jobvite_applications j
CROSS JOIN LATERAL jsonb_array_elements(
    j.raw_payload->'application'->'customField'
) cf
WHERE j.workflow_state = %(workflow_state)s
  AND cf->>'fieldCode' = %(relocation_field_code)s
  AND cf->>'value' IN %(relocation_values)s
ON CONFLICT (application_eid)
DO UPDATE SET
    candidate_eid = EXCLUDED.candidate_eid,
    email = EXCLUDED.email,
    first_name = EXCLUDED.first_name,
    last_name = EXCLUDED.last_name,
    phone_number = EXCLUDED.phone_number,
    workflow_state = EXCLUDED.workflow_state,
    is_relocation_required = EXCLUDED.is_relocation_required,
    job_title = EXCLUDED.job_title,
    requisition_id = EXCLUDED.requisition_id,
    department = EXCLUDED.department,
    location = EXCLUDED.location,
    start_date = EXCLUDED.start_date,
    workplace = EXCLUDED.workplace,
    home_country = EXCLUDED.home_country,
    current_country = EXCLUDED.current_country,
    is_vip = EXCLUDED.is_vip,
    agency_name = EXCLUDED.agency_name,
    gender = EXCLUDED.gender,
    source_payload = EXCLUDED.source_payload,
    updated_at = NOW();
"""

# Durable, append-only record of the first time an application_eid was ever
# detected inside this same scope predicate -- see migrations/0008 and
# app/config.go_live_at()/candidate_repository.get_ready_candidates() for
# how it gates automatic posting on go-live. ON CONFLICT DO NOTHING is the
# whole mechanism: an application_eid is inserted here exactly once, ever,
# so first_seen_in_scope_at survives _DELETE_OUT_OF_SCOPE_SQL below
# removing (and a later sync re-inserting) the SAME application_eid's
# benivo.candidates row any number of times -- a candidate leaving Mobility
# and re-entering later never looks "new" again. Uses the identical scope
# predicate as _UPSERT_SQL so the two never disagree about who's in scope.
_SCOPE_HISTORY_UPSERT_SQL = """
INSERT INTO benivo.scope_history (application_eid, candidate_eid, first_seen_in_scope_at)
SELECT DISTINCT j.application_eid, j.candidate_eid, NOW()
FROM jv_arrise_data_schema.jobvite_applications j
CROSS JOIN LATERAL jsonb_array_elements(
    j.raw_payload->'application'->'customField'
) cf
WHERE j.workflow_state = %(workflow_state)s
  AND cf->>'fieldCode' = %(relocation_field_code)s
  AND cf->>'value' IN %(relocation_values)s
ON CONFLICT (application_eid) DO NOTHING;
"""

# Lifecycle transition for candidates that no longer belong to the active
# source universe (workflow_state moved on, relocation field changed/
# disappeared) -- REPLACES a prior hard DELETE (confirmed 2026-09-08 to be
# the wrong behavior: it silently erased the operational/historical record,
# including for candidates who had already reached READY_TO_POST). The
# NOT EXISTS predicate is unchanged and identical to _UPSERT_SQL's own WHERE
# -- the two must never disagree about who's in scope.
#
# Instead of deleting, this UPDATEs the row in place:
#   - workflow_state is refreshed to the candidate's CURRENT Jobvite value
#     (via the correlated subquery) so the row always reflects reality, even
#     though the UPSERT above can structurally never reach it again once it
#     stops matching MOBILITY_WORKFLOW_STATE. If the source row has since
#     disappeared entirely from jv_arrise_data_schema.jobvite_applications
#     (rare -- confirmed 0 such rows as of the 2026-09-08 investigation),
#     the subquery returns NULL and COALESCE preserves the last-known value
#     rather than overwriting it with a guess.
#   - benivo_status is set to NO_LONGER_ELIGIBLE -- a SOURCE-eligibility
#     exclusion, deliberately distinct from EXCLUDED_MOBILITY_SUPPORT (a
#     BUSINESS-scope exclusion classification_service.py applies to
#     candidates who ARE still in Jobvite scope) -- see domain.py.
#   - POSTED is explicitly never touched here: a successfully posted
#     candidate's workflow moving on afterward (e.g. to "Hired") must never
#     make them eligible for a duplicate Create User call, and their
#     terminal historical status must never be overwritten.
#
# NOT terminal (see domain.py/classify()): a candidate who legitimately
# returns to MOBILITY_WORKFLOW_STATE is picked up again by the UPSERT above
# (which refreshes their other fields once they match again) and then
# reclassified normally by classification_service.classify() on the next
# run -- nothing prevents re-entry.
_MARK_OUT_OF_SCOPE_SQL = """
UPDATE benivo.candidates c
SET workflow_state = COALESCE(
        (
            SELECT j.workflow_state
            FROM jv_arrise_data_schema.jobvite_applications j
            WHERE j.application_eid = c.application_eid
        ),
        c.workflow_state
    ),
    benivo_status = %(no_longer_eligible_status)s,
    updated_at = NOW()
WHERE c.benivo_status IS DISTINCT FROM %(posted_status)s
  AND NOT EXISTS (
      SELECT 1
      FROM jv_arrise_data_schema.jobvite_applications j
      CROSS JOIN LATERAL jsonb_array_elements(
          j.raw_payload->'application'->'customField'
      ) cf
      WHERE j.application_eid = c.application_eid
        AND j.workflow_state = %(workflow_state)s
        AND cf->>'fieldCode' = %(relocation_field_code)s
        AND cf->>'value' IN %(relocation_values)s
  );
"""


def sync_candidates() -> Dict[str, Any]:
    """
    Refresh benivo.candidates from jv_arrise_data_schema.jobvite_applications:
    upsert current matches, transition rows no longer in scope to
    NO_LONGER_ELIGIBLE (never deleted -- see _MARK_OUT_OF_SCOPE_SQL). One
    transaction; rolls back entirely on failure. Contains no business
    classification.
    """
    logger.info(
        "Candidate synchronization started "
        "(jv_arrise_data_schema.jobvite_applications -> benivo.candidates)."
    )

    params = {
        "default_status": DEFAULT_BENIVO_STATUS,
        "workflow_state": WORKFLOW_STATE,
        "relocation_field_code": RELOCATION_FIELD_CODE,
        "relocation_values": RELOCATION_VALUES,
        "no_longer_eligible_status": NO_LONGER_ELIGIBLE,
        "posted_status": POSTED,
    }

    started_at = time.perf_counter()

    try:
        with transaction() as cur:
            cur.execute(_UPSERT_SQL, params)
            upserted = cur.rowcount

            # Must run BEFORE the out-of-scope transition below and in the
            # same transaction: this is what makes first_seen_in_scope_at
            # durable across a candidate leaving and later re-entering scope
            # in-between syncs.
            cur.execute(_SCOPE_HISTORY_UPSERT_SQL, params)

            cur.execute(_MARK_OUT_OF_SCOPE_SQL, params)
            marked_no_longer_eligible = cur.rowcount
    except psycopg2.Error:
        duration_seconds = time.perf_counter() - started_at
        logger.exception(
            "Candidate synchronization failed after %.2fs.", duration_seconds
        )
        raise

    duration_seconds = time.perf_counter() - started_at

    logger.info(
        "Candidate synchronization finished: %d row(s) upserted, %d row(s) marked no_longer_eligible, in %.2fs.",
        upserted,
        marked_no_longer_eligible,
        duration_seconds,
    )

    return {
        "inserted_or_updated": upserted,
        "marked_no_longer_eligible": marked_no_longer_eligible,
        "duration_seconds": round(duration_seconds, 2),
    }

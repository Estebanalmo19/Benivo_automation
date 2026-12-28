from unittest.mock import MagicMock, patch

from app.services import synchronization_service


def test_upsert_sql_refreshes_source_owned_fields_on_conflict():
    sql = synchronization_service._UPSERT_SQL

    for column in ("start_date", "workplace", "job_title", "department", "location", "email", "first_name", "last_name"):
        assert f"{column} = EXCLUDED.{column}" in sql, f"{column} should be refreshed on every sync"


def test_upsert_sql_never_touches_integration_owned_fields_on_conflict():
    sql = synchronization_service._UPSERT_SQL
    do_update_clause = sql.split("DO UPDATE SET")[1]

    for column in ("benivo_status", "benivo_user_id", "benivo_assignment_id", "benivo_profile_url", "benivo_response"):
        assert f"{column} = EXCLUDED.{column}" not in do_update_clause, f"{column} must be preserved, not overwritten by sync"


def test_upsert_sql_refreshes_is_vip_from_mobility_vip_on_conflict():
    # Confirmed 2026-08-24: mobility_vip IS a confirmed Jobvite source for
    # VIP, so is_vip is now source-owned and refreshed every sync -- the
    # opposite of the pre-2026-08-24 rule (see population_service.py for
    # the one centralized place this then feeds into a Benivo Population
    # value, alongside dealer_shuffler).
    sql = synchronization_service._UPSERT_SQL
    assert "mobility_vip" in sql
    assert "is_vip = EXCLUDED.is_vip" in sql.split("DO UPDATE SET")[1]

    insert_columns = sql.split("INSERT INTO candidates (")[1].split(")")[0]
    assert "is_vip" in insert_columns


def test_upsert_sql_defaults_is_vip_false_when_mobility_vip_absent_or_no():
    # COALESCE(... = 'Yes', FALSE) must never leave is_vip NULL just
    # because the customField is missing for a given candidate -- absent
    # means "No" (-> Tier 1), the same as an explicit "No".
    sql = synchronization_service._UPSERT_SQL
    assert "COALESCE(" in sql
    assert "= 'Yes'" in sql
    assert "AS is_vip" in sql
    # rsplit, not split: PHONE_SOURCE_SELECTION_SQL's own COALESCE(...) calls
    # (mobile/homePhone/workPhone validity guards) now appear earlier in the
    # SQL, before is_vip's -- the LAST "COALESCE(" before "AS is_vip" is the
    # one that actually feeds it.
    coalesce_to_is_vip = sql.split("AS is_vip")[0].rsplit("COALESCE(", 1)[1]
    assert "FALSE" in coalesce_to_is_vip


def test_upsert_sql_inserts_start_date_and_workplace():
    sql = synchronization_service._UPSERT_SQL
    insert_columns = sql.split("INSERT INTO candidates (")[1].split(")")[0]

    assert "start_date" in insert_columns
    assert "workplace" in insert_columns


def test_upsert_sql_syncs_home_country_from_candidate_home_country_custom_field():
    sql = synchronization_service._UPSERT_SQL

    assert "candidate_home_country" in sql
    assert "home_country = EXCLUDED.home_country" in sql

    insert_columns = sql.split("INSERT INTO candidates (")[1].split(")")[0]
    assert "home_country" in insert_columns


def test_upsert_sql_syncs_current_country_from_country_name():
    # Fallback source for the home-country business rule (see
    # app/services/home_country_service.py) -- must never be confused with
    # 'location' (a display string) or application.job.location (the job's
    # location, not the candidate's).
    sql = synchronization_service._UPSERT_SQL

    assert "countryName" in sql
    assert "current_country = EXCLUDED.current_country" in sql

    insert_columns = sql.split("INSERT INTO candidates (")[1].split(")")[0]
    assert "current_country" in insert_columns


def test_mark_out_of_scope_uses_same_eligibility_filter_as_upsert():
    upsert_sql = synchronization_service._UPSERT_SQL
    mark_sql = synchronization_service._MARK_OUT_OF_SCOPE_SQL

    for fragment in ("workflow_state = %(workflow_state)s", "relocation_field_code)s", "relocation_values)s"):
        assert fragment in upsert_sql
        assert fragment in mark_sql


def test_mark_out_of_scope_is_an_update_not_a_delete():
    # Confirmed 2026-09-08: candidates leaving scope must be preserved
    # (workflow_state refreshed, benivo_status transitioned), never deleted.
    sql = synchronization_service._MARK_OUT_OF_SCOPE_SQL
    assert sql.strip().upper().startswith("UPDATE CANDIDATES")
    assert "DELETE" not in sql.upper()


def test_mark_out_of_scope_sets_no_longer_eligible_status():
    sql = synchronization_service._MARK_OUT_OF_SCOPE_SQL
    assert "benivo_status = %(no_longer_eligible_status)s" in sql


def test_mark_out_of_scope_refreshes_workflow_state_from_live_source():
    sql = synchronization_service._MARK_OUT_OF_SCOPE_SQL
    assert "workflow_state = COALESCE(" in sql
    assert "jv_arrise_data_schema.jobvite_applications" in sql
    # Falls back to the row's own current value (never a guess) when the
    # source row has disappeared entirely.
    assert "c.workflow_state" in sql


def test_mark_out_of_scope_never_touches_posted_candidates():
    # Confirmed 2026-09-08: a successfully posted candidate must never
    # become eligible for a duplicate Create User call because their
    # workflow later moved on, and their terminal historical status must
    # never be overwritten.
    sql = synchronization_service._MARK_OUT_OF_SCOPE_SQL
    assert "c.benivo_status IS DISTINCT FROM %(posted_status)s" in sql


def test_scope_history_upsert_uses_same_eligibility_filter_as_upsert():
    # Go-live gating depends on scope_history and candidates always
    # agreeing on who's "in scope" -- see candidate_repository.
    # get_ready_candidates() and migrations/0008.
    upsert_sql = synchronization_service._UPSERT_SQL
    scope_history_sql = synchronization_service._SCOPE_HISTORY_UPSERT_SQL

    for fragment in ("workflow_state = %(workflow_state)s", "relocation_field_code)s", "relocation_values)s"):
        assert fragment in upsert_sql
        assert fragment in scope_history_sql


def test_scope_history_upsert_never_overwrites_first_seen_on_conflict():
    # ON CONFLICT DO NOTHING (not DO UPDATE) is the entire mechanism that
    # makes first_seen_in_scope_at survive a candidate leaving and
    # re-entering scope -- it must never be touched once set.
    sql = synchronization_service._SCOPE_HISTORY_UPSERT_SQL
    assert "ON CONFLICT (application_eid) DO NOTHING" in sql
    assert "INSERT INTO scope_history" in sql


def test_sync_candidates_writes_scope_history_before_marking_out_of_scope():
    sql_calls = []

    class FakeCursor:
        def execute(self, sql, params=None):
            sql_calls.append(sql)
            self.rowcount = 0

    class FakeTransaction:
        def __enter__(self):
            return FakeCursor()

        def __exit__(self, *args):
            return False

    import unittest.mock as mock

    with mock.patch("app.services.synchronization_service.transaction", return_value=FakeTransaction()):
        synchronization_service.sync_candidates()

    assert sql_calls == [
        synchronization_service._UPSERT_SQL,
        synchronization_service._SCOPE_HISTORY_UPSERT_SQL,
        synchronization_service._MARK_OUT_OF_SCOPE_SQL,
    ]


def test_sync_candidates_returns_marked_no_longer_eligible_not_removed():
    # Confirmed 2026-09-08: the "removed" metric key no longer exists --
    # nothing is deleted from candidates anymore.
    mock_cursor = MagicMock()
    mock_cursor.rowcount = 5

    class FakeTransaction:
        def __enter__(self):
            return mock_cursor

        def __exit__(self, *args):
            return False

    with patch("app.services.synchronization_service.transaction", return_value=FakeTransaction()):
        metrics = synchronization_service.sync_candidates()

    assert "marked_no_longer_eligible" in metrics
    assert "removed" not in metrics


# ---------------------------------------------------------------------------
# agency_name (confirmed 2026-09-08, Mihai/Mobility business request):
# source-owned, extracted only when application.sourceType='Agency', tested
# the same way every other SQL-embedded, source-owned extraction column in
# this UPSERT already is (home_country, current_country) -- SQL-shape
# assertions against the real CASE expression, since the extraction itself
# runs inside the UPSERT, not a separately callable Python function.
# ---------------------------------------------------------------------------

def test_upsert_sql_inserts_and_refreshes_agency_name():
    sql = synchronization_service._UPSERT_SQL

    insert_columns = sql.split("INSERT INTO candidates (")[1].split(")")[0]
    assert "agency_name" in insert_columns
    assert "agency_name = EXCLUDED.agency_name" in sql.split("DO UPDATE SET")[1]


def test_upsert_sql_agency_name_only_extracted_when_source_type_is_agency():
    # "agency candidate gets correct Agency Name": the CASE expression's
    # THEN branch pulls application.source only inside the
    # sourceType='Agency' WHEN clause.
    sql = synchronization_service._UPSERT_SQL
    case_expr = sql.split("AS agency_name")[0].split("CASE")[-1]

    assert "sourceType" in case_expr
    assert "'Agency'" in case_expr
    assert "->>'source'" in case_expr


def test_upsert_sql_agency_name_defaults_to_null_for_non_agency_source_types():
    # "direct/LinkedIn/referral/etc. candidate does not get a fake agency":
    # every sourceType other than the literal 'Agency' match falls through
    # to the ELSE NULL branch -- there is no second WHEN clause that could
    # catch Job board/Referral/Internal/Sourcing/etc.
    sql = synchronization_service._UPSERT_SQL
    case_expr = sql.split("AS agency_name")[0].split("CASE")[-1]

    when_clauses = case_expr.count("WHEN")
    assert when_clauses == 1  # exactly one condition (sourceType = 'Agency'), no others
    assert "ELSE NULL" in case_expr


def test_upsert_sql_agency_name_blank_source_becomes_null_not_empty_string():
    # "null agency handled safely": NULLIF(...,'') mirrors the same
    # blank-handling pattern current_country already uses.
    sql = synchronization_service._UPSERT_SQL
    case_expr = sql.split("AS agency_name")[0].split("CASE")[-1]

    assert "NULLIF(" in case_expr
    assert "->>'source', ''" in case_expr


# ---------------------------------------------------------------------------
# gender (confirmed 2026-09-11, UAT feedback investigation): source-owned,
# extracted from application.gender (a native attribute, not a customField).
# Deliberately NOT normalized ("Undefined" included as-is) and NOT sent to
# Benivo -- same unconfirmed-destination status as agency_name -- see
# posting_service.build_benivo_payload()/build_case_update_payload().
# ---------------------------------------------------------------------------

def test_upsert_sql_inserts_and_refreshes_gender():
    sql = synchronization_service._UPSERT_SQL

    insert_columns = sql.split("INSERT INTO candidates (")[1].split(")")[0]
    assert "gender" in insert_columns
    assert "gender = EXCLUDED.gender" in sql.split("DO UPDATE SET")[1]


def test_upsert_sql_gender_sourced_from_application_gender_not_a_custom_field():
    # Must read the native application.gender attribute directly -- not a
    # customField extraction (no jsonb_array_elements/fieldCode lookup),
    # since no gender/sex/pronoun customField was found anywhere in the
    # source data during the 2026-09-11 investigation.
    sql = synchronization_service._UPSERT_SQL
    select_expr = sql.split("AS gender")[0].split(",\n")[-1]

    assert "raw_payload->'application'->>'gender'" in select_expr


def test_upsert_sql_gender_does_not_normalize_undefined_value():
    # "Undefined" is Jobvite's own value for an unfilled EEO-style field
    # (same category as veteranStatus/race) -- it must be stored as-is, not
    # NULLed out or mapped, until Benivo's accepted values are confirmed.
    sql = synchronization_service._UPSERT_SQL
    select_expr = sql.split("AS gender")[0].split(",\n")[-1]

    assert "NULLIF" not in select_expr
    assert "CASE" not in select_expr


# ---------------------------------------------------------------------------
# phone_number source selection (confirmed 2026-09-23, application_eid=
# pQAYmzwO / Benivo User ID 605372 investigation): mobile -> homePhone ->
# workPhone priority, each candidate validated with the exact same rule as
# phone_service.normalize_phone_number() -- see PHONE_SOURCE_SELECTION_SQL's
# own module comment for why this bulk sync can't just call that function
# per row, and phone_service.select_best_phone_source() for the equivalent
# pure-Python selection logic (this file cannot execute the SQL against a
# real database, so these tests assert on the SQL text and on the imported
# pattern constants, mirroring every other _UPSERT_SQL test in this file).
# ---------------------------------------------------------------------------

def test_phone_source_selection_still_refreshed_on_conflict():
    sql = synchronization_service._UPSERT_SQL
    assert "phone_number = EXCLUDED.phone_number" in sql.split("DO UPDATE SET")[1]

    insert_columns = sql.split("INSERT INTO candidates (")[1].split(")")[0]
    assert "phone_number" in insert_columns


def test_phone_source_selection_priority_order_is_mobile_then_home_then_work():
    case_expr = synchronization_service.PHONE_SOURCE_SELECTION_SQL

    mobile_idx = case_expr.find("j.mobile")
    home_idx = case_expr.find("homePhone")
    work_idx = case_expr.find("workPhone")

    assert mobile_idx != -1 and home_idx != -1 and work_idx != -1
    assert mobile_idx < home_idx < work_idx
    assert case_expr.rstrip().endswith("AS phone_number")


def test_phone_source_selection_reads_home_and_work_phone_from_raw_payload_not_a_custom_field():
    # homePhone/workPhone are top-level candidate fields (siblings of
    # mobile), NOT application.customField/job.customField entries -- no
    # jsonb_array_elements/fieldCode lookup for either.
    case_expr = synchronization_service.PHONE_SOURCE_SELECTION_SQL

    assert "j.raw_payload->>'homePhone'" in case_expr
    assert "j.raw_payload->>'workPhone'" in case_expr
    assert "customField" not in case_expr


def test_phone_source_selection_each_candidate_guarded_by_coalesce_blank_default():
    # A NULL candidate must never make regexp_replace/the `~` match itself
    # error or behave unpredictably -- each candidate is COALESCE()'d to ''
    # before the same regex check normalize_phone_number() applies.
    case_expr = synchronization_service.PHONE_SOURCE_SELECTION_SQL

    assert case_expr.count("COALESCE(") == 3
    assert "COALESCE(j.mobile, '')" in case_expr
    assert "COALESCE(j.raw_payload->>'homePhone', '')" in case_expr
    assert "COALESCE(j.raw_payload->>'workPhone', '')" in case_expr


def test_phone_source_selection_sql_reuses_phone_service_pattern_constants_verbatim():
    # The whole point of importing these rather than hand-copying equivalent
    # regex text: the SQL validity rule and phone_service.normalize_phone_
    # number()'s Python validity rule can never silently drift apart.
    from app.services.phone_service import INTERNATIONAL_PHONE_PATTERN, SEPARATOR_CHARS_PATTERN

    case_expr = synchronization_service.PHONE_SOURCE_SELECTION_SQL

    assert case_expr.count(SEPARATOR_CHARS_PATTERN) == 3
    assert case_expr.count(INTERNATIONAL_PHONE_PATTERN) == 3
    assert synchronization_service.SEPARATOR_CHARS_PATTERN == SEPARATOR_CHARS_PATTERN
    assert synchronization_service.INTERNATIONAL_PHONE_PATTERN == INTERNATIONAL_PHONE_PATTERN


def test_phone_source_selection_sql_pattern_agrees_with_normalize_phone_number():
    # Parity check: for a spread of raw values (including the exact
    # pQAYmzwO shapes), the SQL regex embedded in PHONE_SOURCE_SELECTION_SQL
    # must accept/reject exactly the same values as
    # phone_service.normalize_phone_number() does, since Postgres's `~`
    # operator and Python's `re` both support this simple pattern's syntax
    # identically.
    import re as re_module

    from app.services.phone_service import INTERNATIONAL_PHONE_PATTERN, SEPARATOR_CHARS_PATTERN, normalize_phone_number

    separator_re = re_module.compile(SEPARATOR_CHARS_PATTERN)
    international_re = re_module.compile(INTERNATIONAL_PHONE_PATTERN)

    def sql_would_accept(raw_value):
        cleaned = separator_re.sub("", raw_value or "")
        return bool(international_re.match(cleaned))

    examples = [
        "+639763463233",  # pQAYmzwO's real homePhone value
        "0000000",         # pQAYmzwO's placeholder mobile value
        "+0000000",
        "+00000000000",
        "",
        None,
        "0721123456",
        "+44 7700 900123",
        "+40-721-123-456",
        "+(353) 87 123 4567",
        "+44 abc 900123",
        "++447700900123",
        # Structural E.164 (2026-12 incident shape, synthetic digits).
        "+973 1234567890123",
        "+9731234567890123",
        "+973123456789012",
        "+0447700900123",
    ]

    for raw_value in examples:
        assert sql_would_accept(raw_value) == (normalize_phone_number(raw_value) is not None), raw_value

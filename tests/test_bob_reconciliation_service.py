"""HiBob -> Benivo date reconciliation (read-only observation). Every external call is mocked; nothing here can reach Benivo, HiBob or Postgres."""

import inspect
from datetime import date, datetime, timezone
from unittest.mock import patch

import pytest

from app.models import bob_reconciliation as rc
from app.services import bob_reconciliation_service as svc

GO_LIVE = datetime(2026, 11, 1, tzinfo=timezone.utc)
_ids = iter(range(1000, 9999))


def _case(eid, email, assignment_id):
    return {
        "application_eid": eid,
        "candidate_eid": f"C-{eid}",
        "email": email,
        "benivo_user_id": f"U-{eid}",
        "benivo_assignment_id": assignment_id,
        "case_created_at": datetime(2026, 11, 2, tzinfo=timezone.utc),
    }


def _row(start="2026-11-23", lwd=None, hibob_id=None, current=True, email="jane@x.com", key=rc.BOB_MATCH_KEY_ROOT_EMAIL):
    return {
        "match_key": key,
        "match_email": email,
        "hibob_root_id": hibob_id or str(next(_ids)),
        "raw_work_startdate": start,
        "raw_employee_lastdayofwork": lwd,
        "in_latest_extract": current,
    }


def _assignment(case_id, start="2026-11-23T00:00:00+00:00", end=None):
    return {"assignmentId": case_id, "startDateOfAssignment": start, "endDateOfAssignment": end}


def _lookup(email, assignments, success=True, error=None):
    return {"success": success, "status_code": 200 if success else 500, "user_email": email, "assignments": assignments, "error": error}


def _by_eid(run):
    return {r.application_eid: r for r in run.results}


# ---------------------------------------------------------------------------
# Date parsing -- copied as-is, never inferred
# ---------------------------------------------------------------------------

def test_parse_bob_date_valid_is_copied_as_is():
    assert svc.parse_bob_date("2026-11-23") == (date(2026, 11, 23), None)


@pytest.mark.parametrize("value", [None, "", "   "])
def test_parse_bob_date_missing(value):
    assert svc.parse_bob_date(value) == (None, svc._MISSING)


@pytest.mark.parametrize("value", ["23/11/2026", "2026-02-30", "2026-11-23T00:00:00", 20261123, "2026-1-5"])
def test_parse_bob_date_invalid_never_fabricates_a_date(value):
    assert svc.parse_bob_date(value) == (None, svc._INVALID)


@pytest.mark.parametrize(
    "value",
    [
        "2026-11-23",
        "2026-11-23T00:00:00Z",
        "2026-11-23T00:00:00+00:00",
        "2026-11-23T00:00:00+01:00",
        "2026-11-23T00:00:00-05:00",
        "2026-11-23T00:00:00.000+02:00",
        "2026-11-23T00:00:00",
    ],
)
def test_normalize_benivo_date_accepted_representations(value):
    assert svc.normalize_benivo_date(value) == (date(2026, 11, 23), None)


def test_normalize_benivo_date_non_zero_offset_does_not_shift_calendar_day():
    # UTC conversion would turn this into 2026-11-22 -- must NOT happen.
    assert svc.normalize_benivo_date("2026-11-23T00:00:00+01:00") == (date(2026, 11, 23), None)


@pytest.mark.parametrize(
    "value",
    [
        "2026-11-23T10:30:00Z",
        "2026-11-23T00:00:01+00:00",
        "2026-11-23T23:00:00Z",
        "2026-11-23T00:00Z",
        "2026-11-23T00:00:00+25:00",
        "2026-11-23 00:00:00",
        "23/11/2026",
        "2026-13-01",
        "2026-11-23T00:00:00Zjunk",
        20261123,
    ],
)
def test_normalize_benivo_date_unexpected_formats_fail_closed(value):
    assert svc.normalize_benivo_date(value) == (None, svc._INVALID)


@pytest.mark.parametrize("value", [None, ""])
def test_normalize_benivo_date_missing(value):
    assert svc.normalize_benivo_date(value) == (None, svc._MISSING)


# ---------------------------------------------------------------------------
# Bob record selection -- latest valid Start Date, deterministic
# ---------------------------------------------------------------------------

def test_select_single_record():
    selection = svc.select_bob_record([_row("2026-11-23", lwd="2027-11-22", hibob_id="A")])
    assert selection.status == rc.MATCH_SELECTED
    assert selection.row["hibob_root_id"] == "A"
    assert (selection.start_date, selection.end_date) == (date(2026, 11, 23), date(2027, 11, 22))
    assert selection.records_found == 1


def test_select_latest_of_two():
    selection = svc.select_bob_record([_row("2022-03-01", hibob_id="OLD"), _row("2026-11-23", hibob_id="NEW")])
    assert selection.row["hibob_root_id"] == "NEW" and selection.start_date == date(2026, 11, 23)
    assert selection.records_found == 2


def test_select_latest_of_three_regardless_of_input_order():
    rows = [_row("2025-01-06", hibob_id="MID"), _row("2026-11-23", hibob_id="NEW"), _row("2022-03-01", hibob_id="OLD")]
    for ordering in (rows, list(reversed(rows)), [rows[1], rows[2], rows[0]]):
        assert svc.select_bob_record(ordering).row["hibob_root_id"] == "NEW"


def test_old_employment_with_end_and_recent_employment_selects_recent_and_its_own_end():
    rows = [
        _row("2022-03-01", lwd="2026-10-31", hibob_id="OLD-EMPLOYMENT"),
        _row("2026-11-23", lwd=None, hibob_id="RECENT-EMPLOYMENT"),
    ]
    selection = svc.select_bob_record(rows)
    assert selection.row["hibob_root_id"] == "RECENT-EMPLOYMENT"
    assert selection.end_date is None  # never borrows the old row's Last Working Day


def test_end_date_always_comes_from_the_selected_row():
    rows = [_row("2026-11-23", lwd="2027-06-30", hibob_id="NEW"), _row("2024-01-01", lwd="2025-01-01", hibob_id="OLD")]
    selection = svc.select_bob_record(rows)
    assert selection.row["hibob_root_id"] == "NEW" and selection.end_date == date(2027, 6, 30)


def test_no_rows_is_not_found():
    assert svc.select_bob_record([]).status == rc.BOB_PROFILE_NOT_FOUND


def test_same_latest_start_with_conflicting_last_working_day_is_ambiguous():
    rows = [_row("2026-11-23", lwd="2027-01-31", hibob_id="A"), _row("2026-11-23", lwd=None, hibob_id="B")]
    selection = svc.select_bob_record(rows)
    assert selection.status == rc.MATCH_AMBIGUOUS and selection.row is None

    rows = [_row("2026-11-23", lwd="2027-01-31"), _row("2026-11-23", lwd="2027-02-28")]
    assert svc.select_bob_record(rows).status == rc.MATCH_AMBIGUOUS


def test_conflict_only_matters_among_rows_tied_on_the_latest_start():
    rows = [_row("2026-11-23", lwd=None, hibob_id="NEW"), _row("2024-01-01", lwd="2025-01-01"), _row("2024-01-01", lwd=None)]
    assert svc.select_bob_record(rows).row["hibob_root_id"] == "NEW"


def test_equivalent_duplicate_rows_select_smallest_hibob_id_deterministically():
    rows = [_row("2026-10-05", lwd=None, hibob_id="9001"), _row("2026-10-05", lwd=None, hibob_id="1001")]
    for ordering in (rows, list(reversed(rows))):
        selection = svc.select_bob_record(ordering)
        assert selection.status == rc.MATCH_SELECTED
        assert selection.row["hibob_root_id"] == "1001"
        assert selection.records_found == 2


def test_invalid_or_blank_rows_never_beat_a_valid_latest_record():
    rows = [_row("2099-99-99", hibob_id="BAD"), _row(None, hibob_id="BLANK"), _row("2026-11-23", hibob_id="GOOD"), _row("2022-01-01", hibob_id="OLD")]
    selection = svc.select_bob_record(rows)
    assert selection.row["hibob_root_id"] == "GOOD"
    assert selection.records_without_valid_start == 2  # visible in diagnostics


def test_all_start_dates_missing():
    selection = svc.select_bob_record([_row(None), _row("")])
    assert selection.status == rc.BOB_START_DATE_MISSING and selection.records_found == 2


def test_all_start_dates_invalid_or_mixed_invalid_and_missing():
    assert svc.select_bob_record([_row("23/11/2026"), _row("2026-02-30")]).status == rc.BOB_START_DATE_INVALID
    assert svc.select_bob_record([_row("23/11/2026"), _row(None)]).status == rc.BOB_START_DATE_INVALID


def test_stale_rows_hibob_no_longer_returns_are_ignored_and_counted():
    rows = [_row("2027-05-01", hibob_id="DELETED-PROFILE", current=False), _row("2026-11-23", hibob_id="CURRENT")]
    selection = svc.select_bob_record(rows)
    assert selection.row["hibob_root_id"] == "CURRENT"
    assert (selection.records_found, selection.stale_records_ignored) == (1, 1)

    only_stale = svc.select_bob_record([_row("2026-11-23", current=False)])
    assert only_stale.status == rc.BOB_PROFILE_NOT_FOUND and only_stale.stale_records_ignored == 1


def test_selected_row_with_malformed_last_working_day_is_flagged():
    selection = svc.select_bob_record([_row("2026-11-23", lwd="31/01/2027")])
    assert selection.status == rc.MATCH_SELECTED and selection.end_date_invalid is True and selection.end_date is None


def test_no_fuzzy_or_name_matching_anywhere():
    source = inspect.getsource(svc) + inspect.getsource(svc.hibob_repository)
    for name_column in ("firstname", "surname", "fullname", "displayname", "first_name", "last_name"):
        assert name_column not in source.lower()

    profiles = {"jane.doe@x.com": [_row(email="jane.doe@x.com")]}
    result, selection = svc.evaluate_bob_side(_case("A", "janedoe@x.com", 1), profiles, GO_LIVE)
    assert result.result == rc.BOB_PROFILE_NOT_FOUND and selection is None


def test_match_key_missing():
    result, selection = svc.evaluate_bob_side(_case("A", "  ", 1), {}, GO_LIVE)
    assert result.result == rc.MATCH_KEY_MISSING and selection is None


def test_bob_side_normalizes_email_case_and_whitespace():
    profiles = {"jane@x.com": [_row(hibob_id="J")]}
    result, selection = svc.evaluate_bob_side(_case("A", " Jane@X.com ", 1), profiles, GO_LIVE)
    assert result.result is None and result.selected_hibob_id == "J"


# ---------------------------------------------------------------------------
# Identity -- root email, then private email fallback, fail closed on doubt
# ---------------------------------------------------------------------------

ROOT, PRIVATE = rc.BOB_MATCH_KEY_ROOT_EMAIL, rc.BOB_MATCH_KEY_PRIVATE_EMAIL


def _bob(email, rows):
    return svc.evaluate_bob_side(_case("A", email, 1), {svc.normalize_email(email): rows}, GO_LIVE)


def test_single_root_email_match():
    result, selection = _bob("jane@x.com", [_row(hibob_id="R")])
    assert result.result is None and result.bob_match_key == ROOT and result.selected_hibob_id == "R"
    assert selection.row["hibob_root_id"] == "R"


def test_root_email_match_is_normalized_for_case_and_whitespace():
    profiles = {"jane@x.com": [_row(hibob_id="R")]}
    result, _ = svc.evaluate_bob_side(_case("A", "  JANE@X.com\t", 1), profiles, GO_LIVE)
    assert result.bob_match_key == ROOT and result.selected_hibob_id == "R"


def test_private_fallback_used_when_root_has_zero_matches():
    result, _ = _bob("jane@gmail.com", [_row(hibob_id="P", key=PRIVATE)])
    assert result.result is None and result.bob_match_key == PRIVATE and result.selected_hibob_id == "P"


def test_private_email_match_is_normalized_for_case_and_whitespace():
    profiles = {"jane@gmail.com": [_row(hibob_id="P", key=PRIVATE, email="jane@gmail.com")]}
    result, _ = svc.evaluate_bob_side(_case("A", " Jane@GMAIL.com ", 1), profiles, GO_LIVE)
    assert result.bob_match_key == PRIVATE and result.selected_hibob_id == "P"


def test_private_rows_never_compete_when_root_uniquely_matches():
    # The private row is a different (older-starting) row of the SAME person: root rows alone are selected from.
    rows = [_row("2026-11-23", hibob_id="R"), _row("2027-01-01", hibob_id="R", key=PRIVATE)]
    result, _ = _bob("jane@x.com", rows)
    assert result.result is None and result.bob_match_key == ROOT and result.selected_hibob_id == "R"
    assert result.selected_bob_start_date == "2026-11-23" and result.bob_records_found == 1


def test_root_and_private_on_same_profile_reports_root_email():
    rows = [_row(hibob_id="SAME"), _row(hibob_id="SAME", key=PRIVATE)]
    result, _ = _bob("jane@x.com", rows)
    assert result.bob_match_key == ROOT and result.selected_hibob_id == "SAME" and result.error_reason is None


def test_root_and_private_on_different_profiles_is_cross_key_conflict():
    rows = [_row(hibob_id="A"), _row(hibob_id="B", key=PRIVATE)]
    result, selection = _bob("jane@x.com", rows)
    assert result.result == result.match_status == rc.MATCH_AMBIGUOUS and selection is None
    assert result.error_reason == rc.AMBIGUITY_CROSS_KEY_CONFLICT
    assert result.bob_match_key is None and result.selected_hibob_id is None and result.bob_records_found == 2


def test_stale_private_profile_does_not_create_a_cross_key_conflict():
    rows = [_row(hibob_id="A"), _row(hibob_id="B", key=PRIVATE, current=False)]
    result, _ = _bob("jane@x.com", rows)
    assert result.result is None and result.bob_match_key == ROOT and result.selected_hibob_id == "A"


def test_more_than_one_private_profile_is_ambiguous():
    rows = [_row(hibob_id="P1", key=PRIVATE), _row(hibob_id="P2", key=PRIVATE)]
    result, selection = _bob("jane@gmail.com", rows)
    assert result.result == rc.MATCH_AMBIGUOUS and selection is None
    assert result.error_reason == rc.AMBIGUITY_MULTIPLE_PRIVATE_PROFILES and result.bob_match_key is None


def test_more_than_one_root_profile_is_ambiguous():
    rows = [_row("2021-09-21", hibob_id="R1"), _row("2026-11-23", hibob_id="R2")]
    result, selection = _bob("jane@x.com", rows)
    assert result.result == rc.MATCH_AMBIGUOUS and selection is None
    assert result.error_reason == rc.AMBIGUITY_MULTIPLE_ROOT_PROFILES and result.bob_records_found == 2


def test_multiple_rows_of_the_same_person_are_not_identity_ambiguity():
    rows = [_row("2021-09-21", lwd="2026-10-31", hibob_id="P"), _row("2026-11-23", hibob_id="P")]
    result, selection = _bob("jane@x.com", rows)
    assert result.result is None and result.bob_match_key == ROOT
    assert selection.start_date == date(2026, 11, 23) and selection.end_date is None


def test_blank_or_null_email_never_matches_a_blank_private_email():
    # The repository never queries blank emails; a blank case email is MATCH_KEY_MISSING before any lookup.
    for blank in ("", "   ", None):
        result, selection = svc.evaluate_bob_side(_case("A", blank, 1), {"": [_row(key=PRIVATE, email="")]}, GO_LIVE)
        assert result.result == rc.MATCH_KEY_MISSING and selection is None and result.bob_match_key is None


def test_stale_root_row_is_ignored_and_private_fallback_applies():
    rows = [_row(hibob_id="OLD", current=False), _row(hibob_id="P", key=PRIVATE)]
    result, _ = _bob("jane@x.com", rows)
    assert result.bob_match_key == PRIVATE and result.selected_hibob_id == "P"


def test_stale_private_row_is_ignored():
    result, selection = _bob("jane@gmail.com", [_row(hibob_id="P", key=PRIVATE, current=False)])
    assert result.result == rc.BOB_PROFILE_NOT_FOUND and selection is None and result.bob_stale_records_ignored == 1


def test_stale_rows_only_under_either_key_is_not_found_and_counted_once():
    rows = [_row(hibob_id="OLD", current=False), _row(hibob_id="OLD", key=PRIVATE, current=False),
            _row(hibob_id="GONE", key=PRIVATE, current=False)]
    result, selection = _bob("jane@x.com", rows)
    assert result.result == rc.BOB_PROFILE_NOT_FOUND and selection is None
    assert result.bob_stale_records_ignored == 2 and result.bob_match_key is None


def test_not_found_when_neither_key_matches():
    result, selection = _bob("nobody@x.com", [])
    assert result.result == rc.BOB_PROFILE_NOT_FOUND and selection is None and result.bob_match_key is None


def test_private_match_keeps_latest_start_and_same_row_last_working_day():
    rows = [_row("2024-01-15", lwd="2025-12-31", hibob_id="P", key=PRIVATE),
            _row("2026-08-04", lwd="2027-08-03", hibob_id="P", key=PRIVATE)]
    result, _ = _bob("jane@gmail.com", rows)
    assert result.bob_match_key == PRIVATE
    assert result.selected_bob_start_date == "2026-08-04" and result.selected_bob_last_working_day == "2027-08-03"


def test_existing_employee_with_old_start_date_is_valid_pt6vwzwE_shape():
    # Existing employee entering Mobility later: a 2025 Start Date for a 2026 case is NOT skipped.
    case = _case("pt6vwzwE", "person@personal.example", 15)
    case["case_created_at"] = datetime(2026, 10, 15, tzinfo=timezone.utc)
    profiles = {"person@personal.example": [_row("2025-02-03", hibob_id="3551", key=PRIVATE)]}
    result, selection = svc.evaluate_bob_side(case, profiles, GO_LIVE)
    assert result.result is None and selection.status == rc.MATCH_SELECTED
    assert result.bob_match_key == PRIVATE and result.selected_bob_start_date == "2025-02-03"
    assert result.selected_bob_last_working_day is None


def test_personal_email_case_recovers_through_private_email_pubTgzwS_shape():
    cohort = [_case("pubTgzwS", "person@gmail.example", 21)]
    profiles = {"person@gmail.example": [_row("2026-10-19", hibob_id="CORP", key=PRIVATE)]}
    lookups = {"person@gmail.example": _lookup("person@gmail.example", [_assignment(21, "2026-10-12")])}

    with _Env(cohort, profiles, lookups):
        run = svc.reconcile_bob_dates()

    result = run.results[0]
    assert result.bob_match_key == PRIVATE and result.selected_hibob_id == "CORP"
    assert result.selected_bob_start_date == "2026-10-19" and result.result == rc.START_UPDATE_REQUIRED


def test_original_start_date_is_never_read():
    source = inspect.getsource(svc).lower() + svc.hibob_repository.PROFILES_BY_EMAIL_SQL.lower()
    assert "originalstartdate" not in source.replace("work.originalstartdate is never used", "")


# ---------------------------------------------------------------------------
# Comparison -- Start, End and combined results
# ---------------------------------------------------------------------------

def _evaluate(rows, assignment, case_id=500):
    case = _case("A", "a@x.com", case_id)
    result, selection = svc.evaluate_bob_side(case, {"a@x.com": rows}, GO_LIVE)
    assert result.result is None, result.result
    return svc.evaluate_benivo_side(result, selection, _lookup("a@x.com", [assignment]), "a@x.com")


@pytest.mark.parametrize(
    "bob_start,bob_end,benivo_start,benivo_end,start_cmp,end_cmp,expected",
    [
        ("2026-11-23", "2027-11-22", "2026-11-23T00:00:00+01:00", "2027-11-22T00:00:00Z", "SAME", "SAME", rc.NO_CHANGE),
        ("2026-11-30", "2027-11-22", "2026-11-23", "2027-11-22", "DIFFERENT", "SAME", rc.START_UPDATE_REQUIRED),
        ("2026-11-23", "2027-12-31", "2026-11-23", "2027-11-22", "SAME", "DIFFERENT", rc.END_UPDATE_REQUIRED),
        ("2026-11-30", "2027-12-31", "2026-11-23", "2027-11-22", "DIFFERENT", "DIFFERENT", rc.BOTH_UPDATE_REQUIRED),
        ("2026-11-23", "2027-11-22", "2026-11-23", None, "SAME", "DIFFERENT", rc.END_UPDATE_REQUIRED),
        ("2026-11-23", None, "2026-11-23", "2027-11-22", "SAME", rc.COMPARISON_NO_BOB_END_DATE, rc.NO_CHANGE),
        ("2026-11-23", None, "2026-11-23", None, "SAME", "SAME", rc.NO_CHANGE),
        ("2026-11-30", None, "2026-11-23", "2027-11-22", "DIFFERENT", rc.COMPARISON_NO_BOB_END_DATE, rc.START_UPDATE_REQUIRED),
    ],
)
def test_start_end_comparison_matrix(bob_start, bob_end, benivo_start, benivo_end, start_cmp, end_cmp, expected):
    result = _evaluate([_row(bob_start, lwd=bob_end)], _assignment(500, benivo_start, benivo_end))
    assert (result.start_comparison, result.end_comparison, result.result) == (start_cmp, end_cmp, expected)


def test_null_bob_end_never_marks_benivo_end_for_clearing():
    result = _evaluate([_row("2026-11-23", lwd=None)], _assignment(500, "2026-11-23", "2027-11-22"))
    assert result.result == rc.NO_CHANGE
    assert result.end_comparison == rc.COMPARISON_NO_BOB_END_DATE
    assert result.selected_bob_last_working_day is None and result.benivo_end_date == "2027-11-22"


def test_latest_start_is_compared_with_current_benivo_value():
    rows = [_row("2022-03-01", lwd="2026-10-31", hibob_id="P"), _row("2026-11-23", hibob_id="P")]
    result = _evaluate(rows, _assignment(500, "2026-11-23T00:00:00+01:00"))
    assert result.selected_bob_start_date == "2026-11-23" and result.result == rc.NO_CHANGE


def test_malformed_bob_last_working_day_fails_closed():
    result = _evaluate([_row("2026-11-30", lwd="31/01/2027")], _assignment(500, "2026-11-23"))
    assert result.result == rc.BOB_END_DATE_INVALID
    assert result.start_comparison == rc.COMPARISON_DIFFERENT  # still visible, but no update result
    assert result.end_comparison == rc.COMPARISON_NOT_EVALUATED
    assert result.selected_bob_last_working_day == "31/01/2027"


def test_unexpected_benivo_end_format_fails_closed_when_bob_end_present():
    result = _evaluate([_row("2026-11-23", lwd="2027-11-22")], _assignment(500, "2026-11-23", "2027-11-22T09:00:00Z"))
    assert result.result == rc.BENIVO_DATE_UNEXPECTED_FORMAT
    assert "endDateOfAssignment" in result.error_reason


def test_unexpected_benivo_end_format_irrelevant_when_bob_end_null():
    result = _evaluate([_row("2026-11-23", lwd=None)], _assignment(500, "2026-11-23", "garbage"))
    assert result.result == rc.NO_CHANGE and result.end_comparison == rc.COMPARISON_NO_BOB_END_DATE


@pytest.mark.parametrize("benivo_start,expected", [(None, rc.BENIVO_START_DATE_MISSING), ("2026-11-23T08:00:00Z", rc.BENIVO_DATE_UNEXPECTED_FORMAT)])
def test_bad_benivo_start_fails_closed(benivo_start, expected):
    assert _evaluate([_row("2026-11-23")], _assignment(500, benivo_start)).result == expected


def test_lookup_failure_and_user_mismatch():
    case = _case("A", "a@x.com", 500)
    result, selection = svc.evaluate_bob_side(case, {"a@x.com": [_row()]}, GO_LIVE)
    failed = svc.evaluate_benivo_side(result, selection, _lookup(None, [], success=False, error="HTTP 500: boom"), "a@x.com")
    assert failed.result == rc.BENIVO_LOOKUP_FAILED and failed.error_reason == "HTTP 500: boom"

    result, selection = svc.evaluate_bob_side(case, {"a@x.com": [_row()]}, GO_LIVE)
    mismatch = svc.evaluate_benivo_side(result, selection, _lookup("other@x.com", [_assignment(500)]), "a@x.com")
    assert mismatch.result == rc.BENIVO_LOOKUP_FAILED


def test_benivo_returns_no_user_is_its_own_result():
    # Observed in UAT 2026-10-20: HTTP 200, hasError=false, data.user=null, no assignments.
    case = _case("A", "a@x.com", 500)
    result, selection = svc.evaluate_bob_side(case, {"a@x.com": [_row()]}, GO_LIVE)
    no_user = svc.evaluate_benivo_side(result, selection, _lookup(None, []), "a@x.com")
    assert no_user.result == rc.BENIVO_USER_NOT_FOUND
    assert (no_user.start_comparison, no_user.end_comparison) == (rc.COMPARISON_NOT_EVALUATED, rc.COMPARISON_NOT_EVALUATED)


# ---------------------------------------------------------------------------
# Assignment selection -- strictly assignmentId == caseId
# ---------------------------------------------------------------------------

def test_select_assignment_by_case_id_never_first_element():
    assignments = [_assignment(111, "2020-01-01"), _assignment(222, "2026-11-23")]
    assignment, error = svc.select_assignment(assignments, 222)
    assert error is None and assignment["startDateOfAssignment"] == "2026-11-23"

    result = _evaluate([_row("2026-11-23")], _assignment(500), case_id=500)
    assert result.result == rc.NO_CHANGE

    case = _case("A", "a@x.com", 222)
    result, selection = svc.evaluate_bob_side(case, {"a@x.com": [_row("2026-11-23")]}, GO_LIVE)
    svc.evaluate_benivo_side(result, selection, _lookup("a@x.com", assignments), "a@x.com")
    assert result.benivo_start_date == "2026-11-23" and result.result == rc.NO_CHANGE


def test_select_assignment_accepts_string_ids_and_legacy_key():
    assert svc.select_assignment([{"assignmentId": "222"}], 222)[0] == {"assignmentId": "222"}
    assert svc.select_assignment([{"assignmentID": 222}], "222")[0] == {"assignmentID": 222}


def test_select_assignment_not_found_and_ambiguous():
    assert svc.select_assignment([{"assignmentId": 111}], 222) == (None, rc.BENIVO_ASSIGNMENT_NOT_FOUND)
    assert svc.select_assignment([], 222) == (None, rc.BENIVO_ASSIGNMENT_NOT_FOUND)
    assert svc.select_assignment([{"assignmentId": 1}], None) == (None, rc.BENIVO_ASSIGNMENT_NOT_FOUND)
    assert svc.select_assignment([{"assignmentId": 222}, {"assignmentId": "222"}], 222) == (None, rc.BENIVO_ASSIGNMENT_AMBIGUOUS)


# ---------------------------------------------------------------------------
# Orchestration: reconcile_bob_dates()
# ---------------------------------------------------------------------------

class _Env:
    """Patches every boundary the service touches. Benivo write functions explode if ever called."""

    def __init__(self, cohort, profiles, lookups=None, go_live=GO_LIVE, token_error=None, hibob_error=None):
        self.cohort, self.profiles, self.lookups = cohort, profiles, lookups or {}
        self.go_live, self.token_error, self.hibob_error = go_live, token_error, hibob_error

    def __enter__(self):
        self.patches = [
            patch.object(svc.config, "hibob_reconciliation_go_live_at", return_value=self.go_live),
            patch.object(svc.reconciliation_repository, "get_reconciliation_cohort", return_value=self.cohort),
            patch.object(svc.hibob_repository, "get_profiles_by_emails", side_effect=self.hibob_error or self._profiles),
            patch.object(svc.benivo_client, "get_access_token", side_effect=self.token_error, return_value="tok"),
            patch.object(svc.benivo_client, "get_user_assignments", side_effect=self._lookup),
            patch.object(svc.benivo_client, "create_user", side_effect=AssertionError("create_user must never be called")),
            patch.object(svc.benivo_client, "update_case", side_effect=AssertionError("update_case must never be called")),
            patch("app.clients.benivo_client.requests.patch", side_effect=AssertionError("no PATCH allowed")),
            patch("app.clients.benivo_client.requests.put", side_effect=AssertionError("no PUT allowed")),
        ]
        mocks = [p.start() for p in self.patches]
        self.go_live_mock, self.cohort_mock, self.hibob_mock, self.token_mock, self.lookup_mock = mocks[:5]
        return self

    def _profiles(self, emails):
        list(emails)
        return self.profiles

    def _lookup(self, token, email):
        value = self.lookups[email]
        if isinstance(value, Exception):
            raise value
        return value

    def __exit__(self, *exc):
        for p in reversed(self.patches):
            p.stop()
        return False


def test_disabled_when_go_live_unset_makes_no_io():
    with _Env([], {}, go_live=None) as env:
        run = svc.reconcile_bob_dates()

    assert run.status == rc.STEP_DISABLED and run.results == []
    for mock in (env.cohort_mock, env.hibob_mock, env.token_mock, env.lookup_mock):
        mock.assert_not_called()


def test_go_live_boundary_is_passed_to_cohort_query():
    with _Env([], {}) as env:
        svc.reconcile_bob_dates()

    env.cohort_mock.assert_called_once_with(GO_LIVE)


def test_empty_cohort_completes_without_hibob_or_benivo_calls():
    with _Env([], {}) as env:
        run = svc.reconcile_bob_dates()

    assert run.status == rc.STEP_COMPLETED and run.go_live_at == GO_LIVE
    env.hibob_mock.assert_not_called()
    env.token_mock.assert_not_called()


def test_malformed_go_live_raises_from_service():
    with patch.object(svc.config, "hibob_reconciliation_go_live_at", side_effect=ValueError("bad")):
        with pytest.raises(ValueError):
            svc.reconcile_bob_dates()


def test_mixed_cohort_is_candidate_isolated_and_never_writes():
    cohort = [
        _case("A-SAME", "same@x.com", 1),
        _case("B-START", "start@x.com", 2),
        _case("C-NOBOB", "nobob@x.com", 3),
        _case("D-AMBIG", "ambig@x.com", 4),
        _case("E-HTTPFAIL", "httpfail@x.com", 5),
        _case("F-RAISES", "raises@x.com", 6),
        _case("G-END", "end@x.com", 7),
        _case("H-BOTH", "both@x.com", 8),
        _case("I-NOSTART", "nostart@x.com", 9),
        _case("J-BADSTART", "badstart@x.com", 10),
        _case("K-MULTI", "multi@x.com", 11),
    ]
    profiles = {
        "same@x.com": [_row("2026-11-23")],
        "start@x.com": [_row("2026-11-30")],
        "ambig@x.com": [_row("2026-11-23", lwd="2027-01-31", hibob_id="AMB"), _row("2026-11-23", lwd="2027-02-28", hibob_id="AMB")],
        "httpfail@x.com": [_row()],
        "raises@x.com": [_row()],
        "end@x.com": [_row("2026-11-23", lwd="2027-06-30")],
        "both@x.com": [_row("2026-11-30", lwd="2027-06-30")],
        "nostart@x.com": [_row(None)],
        "badstart@x.com": [_row("23/11/2026")],
        "multi@x.com": [_row("2021-09-21", lwd="2026-10-31", hibob_id="MULTI"), _row("2026-11-23", lwd=None, hibob_id="MULTI")],
    }
    lookups = {
        "same@x.com": _lookup("same@x.com", [_assignment(1, "2026-11-23T00:00:00+01:00")]),
        "start@x.com": _lookup("start@x.com", [_assignment(2, "2026-11-23T00:00:00Z")]),
        "httpfail@x.com": _lookup(None, [], success=False, error="HTTP 503: unavailable"),
        "raises@x.com": ConnectionError("network down"),
        "end@x.com": _lookup("end@x.com", [_assignment(7, "2026-11-23", None)]),
        "both@x.com": _lookup("both@x.com", [_assignment(8, "2026-11-23", "2027-01-01")]),
        "multi@x.com": _lookup("multi@x.com", [_assignment(11, "2026-11-23")]),
    }

    with _Env(cohort, profiles, lookups) as env:
        run = svc.reconcile_bob_dates()

    results = _by_eid(run)
    assert run.status == rc.STEP_COMPLETED
    assert results["A-SAME"].result == rc.NO_CHANGE
    assert results["B-START"].result == rc.START_UPDATE_REQUIRED
    assert results["C-NOBOB"].result == rc.BOB_PROFILE_NOT_FOUND
    assert results["D-AMBIG"].result == rc.MATCH_AMBIGUOUS
    assert results["E-HTTPFAIL"].result == rc.BENIVO_LOOKUP_FAILED
    assert results["F-RAISES"].result == rc.BENIVO_LOOKUP_FAILED
    assert results["G-END"].result == rc.END_UPDATE_REQUIRED  # processed although E and F failed before it
    assert results["H-BOTH"].result == rc.BOTH_UPDATE_REQUIRED
    assert results["I-NOSTART"].result == rc.BOB_START_DATE_MISSING
    assert results["J-BADSTART"].result == rc.BOB_START_DATE_INVALID
    assert results["K-MULTI"].result == rc.NO_CHANGE
    assert results["K-MULTI"].bob_records_found == 2

    looked_up = sorted(call.args[1] for call in env.lookup_mock.call_args_list)
    assert looked_up == ["both@x.com", "end@x.com", "httpfail@x.com", "multi@x.com", "raises@x.com", "same@x.com", "start@x.com"]
    env.token_mock.assert_called_once()  # one token for the whole step
    env.hibob_mock.assert_called_once()  # one batched HiBob read


def test_bob_missing_at_creation_then_found_later_is_compared():
    cohort = [_case("C", "later@x.com", 3)]

    with _Env(cohort, {}):
        first = svc.reconcile_bob_dates()

    assert first.status == rc.STEP_COMPLETED and first.results[0].result == rc.BOB_PROFILE_NOT_FOUND

    profiles = {"later@x.com": [_row("2026-11-30")]}
    lookups = {"later@x.com": _lookup("later@x.com", [_assignment(3, "2026-11-02")])}
    with _Env(cohort, profiles, lookups):
        later = svc.reconcile_bob_dates()

    assert later.results[0].result == rc.START_UPDATE_REQUIRED


def test_read_only_lookups_run_regardless_of_benivo_dry_run(monkeypatch):
    monkeypatch.setenv("BENIVO_DRY_RUN", "true")
    cohort = [_case("A", "same@x.com", 1)]
    profiles = {"same@x.com": [_row("2026-11-23")]}
    lookups = {"same@x.com": _lookup("same@x.com", [_assignment(1, "2026-11-23")])}

    with _Env(cohort, profiles, lookups) as env:
        run = svc.reconcile_bob_dates()

    assert run.results[0].result == rc.NO_CHANGE
    env.lookup_mock.assert_called_once()


def test_token_failure_marks_pending_cases_failed_but_step_completes():
    cohort = [_case("A", "same@x.com", 1), _case("C", "nobob@x.com", 3)]
    profiles = {"same@x.com": [_row()]}

    with _Env(cohort, profiles, token_error=RuntimeError("Failed to obtain Benivo token: 401 secret-ish body")) as env:
        run = svc.reconcile_bob_dates()

    results = _by_eid(run)
    assert run.status == rc.STEP_COMPLETED
    assert results["A"].result == rc.BENIVO_LOOKUP_FAILED
    assert "secret-ish" not in (results["A"].error_reason or "")
    assert results["C"].result == rc.BOB_PROFILE_NOT_FOUND
    env.lookup_mock.assert_not_called()


def test_hibob_source_unavailable_returns_step_status_without_lookups():
    with _Env([_case("A", "same@x.com", 1)], {}, hibob_error=RuntimeError("connection refused")) as env:
        run = svc.reconcile_bob_dates()

    assert run.status == rc.STEP_BOB_SOURCE_UNAVAILABLE and run.results == []
    assert "connection refused" in run.error
    env.token_mock.assert_not_called()


def test_unexpected_error_in_one_case_does_not_stop_the_next():
    cohort = [_case("BOOM", "boom@x.com", 1), _case("OK", "ok@x.com", 2)]
    profiles = {"boom@x.com": [_row()], "ok@x.com": [_row()]}
    lookups = {"ok@x.com": _lookup("ok@x.com", [_assignment(2, "2026-11-23")])}
    real_select = svc.select_bob_record
    calls = {"n": 0}

    def flaky_select(rows):
        calls["n"] += 1
        if calls["n"] == 1:
            raise KeyError("unexpected row shape")
        return real_select(rows)

    with _Env(cohort, profiles, lookups), patch.object(svc, "select_bob_record", side_effect=flaky_select):
        run = svc.reconcile_bob_dates()

    results = _by_eid(run)
    assert results["BOOM"].result == rc.UNEXPECTED_ERROR
    assert results["OK"].result == rc.NO_CHANGE


def test_results_carry_masked_email_only():
    with _Env([_case("A", "jane@example.com", 1)], {}):
        run = svc.reconcile_bob_dates()

    assert run.results[0].email_masked == "j***@example.com"
    assert "jane@example.com" not in repr(run.results[0])


def test_repeated_runs_are_read_only_and_identical():
    cohort = [_case("B", "start@x.com", 2)]
    profiles = {"start@x.com": [_row("2026-11-30")]}
    lookups = {"start@x.com": _lookup("start@x.com", [_assignment(2, "2026-11-23")])}

    with _Env(cohort, profiles, lookups):
        first = svc.reconcile_bob_dates()
        second = svc.reconcile_bob_dates()

    assert first.results[0].result == second.results[0].result == rc.START_UPDATE_REQUIRED


# ---------------------------------------------------------------------------
# Obsolete heuristics removed + static no-write guarantees
# ---------------------------------------------------------------------------

def test_profile_classification_heuristic_is_gone():
    for name in ("PROVISIONAL_NEW_HIRE_PROFILE", "EXISTING_EMPLOYEE_PROFILE", "PROFILE_CLASSIFICATION_UNKNOWN", "BENIVO_LOOKUP_SKIPPED_DRY_RUN", "UPDATE_REQUIRED"):
        assert not hasattr(rc, name), name
    source = inspect.getsource(svc).lower()
    for fragment in ("classify_profile", "sentdate", "creationdatetime", "lifecyclestatus"):
        assert fragment not in source, fragment
    # Read-only observation: the step takes no dry-run switch at all.
    assert list(inspect.signature(svc.reconcile_bob_dates).parameters) == []


def test_compare_end_dates_treats_unparseable_benivo_end_as_present():
    assert svc.compare_end_dates(None, None, benivo_end_present=True) == rc.COMPARISON_NO_BOB_END_DATE
    assert svc.compare_end_dates(None, None, benivo_end_present=False) == rc.COMPARISON_SAME


def test_termination_date_is_never_used_as_end_date():
    source = inspect.getsource(svc).lower() + inspect.getsource(svc.hibob_repository).lower()
    assert "terminationdate" not in source.replace("internal.terminationdate", "")  # only the docstring disclaimer
    assert "raw_employee_lastdayofwork" in source


def test_service_contains_no_write_paths():
    source = inspect.getsource(svc)
    for forbidden in ("update_case", "create_user", "requests.patch", "requests.put", "insert_post_log_row", "transaction(", "post_log_repository"):
        assert forbidden not in source, forbidden


def test_reconciliation_sql_is_select_only():
    from app.repositories import hibob_repository, reconciliation_repository

    for sql in (reconciliation_repository.COHORT_SQL, hibob_repository.PROFILES_BY_EMAIL_SQL):
        upper = sql.upper()
        assert upper.strip().startswith(("SELECT", "WITH"))
        for keyword in ("INSERT ", "UPDATE ", "DELETE ", "MERGE ", "TRUNCATE ", "ALTER ", "DROP "):
            assert keyword not in upper, keyword


def test_write_authorization_constant_is_explicitly_negative():
    assert "NOT AUTHORIZED" in rc.WRITE_NOT_AUTHORIZED

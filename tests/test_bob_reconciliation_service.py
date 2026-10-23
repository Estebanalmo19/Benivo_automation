"""HiBob -> Benivo date reconciliation (last-known-sent comparison + gated, audited Case PATCH). Every external call is mocked; nothing here can reach Benivo, HiBob or Postgres."""

import inspect
import json
from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from app.models import bob_reconciliation as rc
from app.models.domain import SUCCESS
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


def test_original_start_date_is_never_read():
    source = inspect.getsource(svc).lower() + svc.hibob_repository.PROFILES_BY_EMAIL_SQL.lower()
    assert "originalstartdate" not in source.replace("work.originalstartdate is never used", "")


# ---------------------------------------------------------------------------
# Last-known-sent state -- rebuilt from our own successful audit history
# ---------------------------------------------------------------------------

T0 = datetime(2026, 10, 2, 9, 0, tzinfo=timezone.utc)


def _at(days):
    return T0 + timedelta(days=days)


def _create_row(start="2026-11-23", eid="A", posted_at=T0, status=SUCCESS):
    # The real CREATE_USER request_payload key set (benivo.post_log, 2026-10-23).
    payload = {
        "firstName": "Jane", "lastName": "Doe", "email": "jane@x.com", "policy": "Tier 1", "officeId": 7,
        "officeName": "Bucharest", "startDateOfAssignment": start, "homeCountry": "Romania", "phoneNumber": "+40700000000",
    }
    return {"application_eid": eid, "action": "CREATE_USER", "status": status, "request_payload": payload,
            "posted_at": posted_at, "id": next(_ids)}


def _bob_row(start=None, end=None, eid="A", posted_at=None, status=SUCCESS, case_id=1):
    data = {}
    if start is not None:
        data["startDateOfAssignment"] = start
    if end is not None:
        data["endDateOfAssignment"] = end
    return {"application_eid": eid, "action": "UPDATE_BOB_DATES", "status": status,
            "request_payload": {"findBy": {"caseId": case_id}, "data": data}, "posted_at": posted_at or _at(1), "id": next(_ids)}


def test_state_initial_start_from_real_create_user_payload_shape():
    state = svc.reconstruct_last_sent_state([_create_row("2026-11-16")])
    assert state.error is None and state.start_date == date(2026, 11, 16)
    assert state.source_action == "CREATE_USER" and state.source_posted_at == T0


def test_state_initial_end_absent_because_create_user_never_sends_one():
    state = svc.reconstruct_last_sent_state([_create_row()])
    assert state.end_date is None


def test_state_legacy_midnight_datetime_start_is_its_calendar_date():
    assert svc.reconstruct_last_sent_state([_create_row("2026-11-02T00:00:00Z")]).start_date == date(2026, 11, 2)


def test_state_start_only_update_replaces_start():
    state = svc.reconstruct_last_sent_state([_create_row("2026-11-23"), _bob_row(start="2026-12-01")])
    assert (state.start_date, state.end_date, state.source_action) == (date(2026, 12, 1), None, "UPDATE_BOB_DATES")


def test_state_end_only_update_sets_end_and_keeps_start():
    state = svc.reconstruct_last_sent_state([_create_row("2026-11-23"), _bob_row(end="2027-10-31")])
    assert (state.start_date, state.end_date) == (date(2026, 11, 23), date(2027, 10, 31))


def test_state_both_fields_update():
    state = svc.reconstruct_last_sent_state([_create_row(), _bob_row(start="2026-12-01", end="2027-11-30")])
    assert (state.start_date, state.end_date) == (date(2026, 12, 1), date(2027, 11, 30))


def test_state_replays_chronologically_by_posted_at_not_input_or_created_order():
    rows = [
        _bob_row(end="2027-09-30", posted_at=_at(300)),
        _create_row("2026-11-23", posted_at=_at(0)),
        _bob_row(start="2027-01-15", posted_at=_at(100)),
        _bob_row(start="2026-12-01", posted_at=_at(10)),
    ]
    rows[0]["created_at"], rows[2]["created_at"] = _at(1), _at(999)  # created_at must play no part
    state = svc.reconstruct_last_sent_state(rows)
    assert (state.start_date, state.end_date, state.source_posted_at) == (date(2027, 1, 15), date(2027, 9, 30), _at(300))


def test_state_omitted_fields_preserve_previous_values():
    rows = [_create_row("2026-11-23"), _bob_row(start="2026-12-01", end="2027-11-30", posted_at=_at(1)),
            _bob_row(start="2027-02-01", posted_at=_at(2))]
    assert svc.reconstruct_last_sent_state(rows).end_date == date(2027, 11, 30)


@pytest.mark.parametrize("status", ["FAILED", "PENDING", "ALREADY_EXISTS", None])
def test_state_ignores_every_non_success_update(status):
    rows = [_create_row("2026-11-23"), _bob_row(start="2030-01-01", end="2031-01-01", status=status)]
    state = svc.reconstruct_last_sent_state(rows)
    assert (state.start_date, state.end_date, state.source_action) == (date(2026, 11, 23), None, "CREATE_USER")


def test_state_ignores_update_case_rows():
    update_case = {"application_eid": "A", "action": "UPDATE_CASE", "status": SUCCESS, "posted_at": _at(1), "id": 1,
                   "request_payload": {"findBy": {"caseId": 1}, "data": {"startDateOfAssignment": "2030-01-01"}}}
    assert svc.reconstruct_last_sent_state([_create_row("2026-11-23"), update_case]).start_date == date(2026, 11, 23)


def test_state_without_successful_create_user_fails_closed():
    assert svc.reconstruct_last_sent_state([]).error
    assert svc.reconstruct_last_sent_state([_create_row(status="FAILED"), _bob_row(start="2026-12-01")]).error


@pytest.mark.parametrize("bad_start", ["2026-11-23T10:30:00Z", "23/11/2026", None])
def test_state_with_unusable_start_fails_closed(bad_start):
    assert svc.reconstruct_last_sent_state([_create_row(bad_start)]).error


# ---------------------------------------------------------------------------
# Comparison against last sent + minimal PATCH payload
# ---------------------------------------------------------------------------

def _evaluate(bob_rows, history, case_id=500):
    case = _case("A", "a@x.com", case_id)
    profiles = {"a@x.com": [dict(r, match_email="a@x.com") for r in bob_rows]}
    return svc.evaluate_case(case, profiles, {"A": history}, GO_LIVE)


@pytest.mark.parametrize(
    "bob_start,bob_end,history,start_cmp,end_cmp,expected,data",
    [
        ("2026-11-23", None, [_create_row("2026-11-23")], "SAME", "SAME", rc.NO_CHANGE, None),
        ("2026-11-30", None, [_create_row("2026-11-23")], "DIFFERENT", "SAME", rc.START_UPDATE_REQUIRED,
         {"startDateOfAssignment": "2026-11-30"}),
        ("2026-11-23", "2027-10-31", [_create_row("2026-11-23")], "SAME", "DIFFERENT", rc.END_UPDATE_REQUIRED,
         {"endDateOfAssignment": "2027-10-31"}),
        ("2026-11-30", "2027-10-31", [_create_row("2026-11-23")], "DIFFERENT", "DIFFERENT", rc.BOTH_UPDATE_REQUIRED,
         {"startDateOfAssignment": "2026-11-30", "endDateOfAssignment": "2027-10-31"}),
        ("2026-11-23", "2027-10-31", [_create_row("2026-11-23"), _bob_row(end="2027-10-31")], "SAME", "SAME", rc.NO_CHANGE, None),
        ("2026-11-23", "2027-12-31", [_create_row("2026-11-23"), _bob_row(end="2027-10-31")], "SAME", "DIFFERENT",
         rc.END_UPDATE_REQUIRED, {"endDateOfAssignment": "2027-12-31"}),
    ],
)
def test_comparison_matrix_and_minimal_payload(bob_start, bob_end, history, start_cmp, end_cmp, expected, data):
    result, payload = _evaluate([_row(bob_start, lwd=bob_end)], history)
    assert (result.start_comparison, result.end_comparison, result.result) == (start_cmp, end_cmp, expected)
    if data is None:
        assert payload is None and result.write_status == rc.WRITE_NOT_REQUIRED and result.patch_fields is None
    else:
        assert payload == {"findBy": {"caseId": 500}, "data": data}  # never an unchanged field
        assert result.patch_fields == ",".join(data)


def test_bob_null_end_never_clears_last_sent_end():
    history = [_create_row("2026-11-23"), _bob_row(end="2027-10-31")]
    result, payload = _evaluate([_row("2026-11-23", lwd=None)], history)
    assert result.end_comparison == rc.COMPARISON_NO_BOB_END_DATE and result.result == rc.NO_CHANGE and payload is None

    result, payload = _evaluate([_row("2026-12-01", lwd=None)], history)
    assert result.result == rc.START_UPDATE_REQUIRED
    assert payload["data"] == {"startDateOfAssignment": "2026-12-01"}  # End omitted -- never null
    assert result.last_sent_end_date == "2027-10-31"


def test_last_sent_columns_come_from_the_audit_history():
    history = [_create_row("2026-11-23"), _bob_row(end="2027-10-31", posted_at=_at(5))]
    result, _ = _evaluate([_row("2026-11-23", lwd="2027-10-31")], history)
    assert (result.last_sent_start_date, result.last_sent_end_date) == ("2026-11-23", "2027-10-31")
    assert (result.last_sent_source_action, result.last_sent_at) == ("UPDATE_BOB_DATES", _at(5))


def test_malformed_bob_last_working_day_blocks_the_whole_case():
    result, payload = _evaluate([_row("2026-12-01", lwd="31/01/2027")], [_create_row("2026-11-23")])
    assert result.result == rc.BOB_END_DATE_INVALID and payload is None and result.write_status == rc.WRITE_BLOCKED


def test_unusable_last_sent_state_blocks_the_case():
    result, payload = _evaluate([_row("2026-12-01")], [])
    assert result.result == rc.LAST_SENT_STATE_INVALID and payload is None and result.write_status == rc.WRITE_BLOCKED
    assert result.error_reason


def test_patch_payload_dates_are_yyyy_mm_dd_and_none_is_omitted():
    payload = svc.build_bob_dates_patch_payload("1013610", date(2026, 11, 1), None)
    assert payload == {"findBy": {"caseId": 1013610}, "data": {"startDateOfAssignment": "2026-11-01"}}
    assert "null" not in json.dumps(payload)
    assert svc.build_bob_dates_patch_payload(1, None, date(2027, 10, 31))["data"] == {"endDateOfAssignment": "2027-10-31"}


@pytest.mark.parametrize("case_id,start,end", [(None, date(2026, 1, 1), None), ("abc", date(2026, 1, 1), None), (True, date(2026, 1, 1), None), (1, None, None)])
def test_patch_payload_refuses_invalid_case_id_or_empty_data(case_id, start, end):
    with pytest.raises(ValueError):
        svc.build_bob_dates_patch_payload(case_id, start, end)


# ---------------------------------------------------------------------------
# Orchestration: reconcile_bob_dates(run_id) -- gates, PATCH, audit, isolation
# ---------------------------------------------------------------------------

RUN_ID = "run-123"


def _ok(status_code=204):
    return {"success": True, "status_code": status_code, "raw_response": {}, "error": None}


def _err(status_code=400, error='{"hasError": true}'):
    return {"success": False, "status_code": status_code, "raw_response": {"hasError": True}, "error": error}


class _Env:
    """Patches every boundary the service touches. Benivo calls other than token + update_case explode if ever called."""

    def __init__(self, cohort, profiles, history=None, responses=None, go_live=GO_LIVE, write_enabled=True, dry_run=False,
                 token_error=None, hibob_error=None, audit_error=None, allowlist=frozenset({"ALL"})):
        self.cohort, self.profiles, self.history = cohort, profiles, history or {}
        self.responses = responses or {}
        self.go_live, self.write_enabled, self.dry_run = go_live, write_enabled, dry_run
        self.token_error, self.hibob_error, self.audit_error = token_error, hibob_error, audit_error
        self.allowlist = allowlist  # explicit ALL by default so the write-path tests exercise gates 1-4; gate 5 tests narrow it
        self.audited = []

    def __enter__(self):
        self.patches = [
            patch.object(svc.config, "hibob_reconciliation_go_live_at", return_value=self.go_live),
            patch.object(svc.config, "hibob_reconciliation_write_enabled", return_value=self.write_enabled),
            patch.object(svc.config, "is_dry_run", return_value=self.dry_run),
            patch.object(svc.config, "hibob_reconciliation_write_application_eids", return_value=self.allowlist),
            patch.object(svc.reconciliation_repository, "get_reconciliation_cohort", return_value=self.cohort),
            patch.object(svc.reconciliation_repository, "get_successful_date_history", side_effect=self._history),
            patch.object(svc.hibob_repository, "get_profiles_by_emails", side_effect=self.hibob_error or self._profiles),
            patch.object(svc.benivo_client, "get_access_token", side_effect=self.token_error, return_value="tok"),
            patch.object(svc.benivo_client, "update_case", side_effect=self._update_case),
            patch.object(svc.post_log_repository, "record_post_log_row", side_effect=self._audit),
            patch.object(svc.benivo_client, "create_user", side_effect=AssertionError("create_user must never be called")),
            patch.object(svc.benivo_client, "get_user_assignments", side_effect=AssertionError("no live Benivo read")),
            patch.object(svc.benivo_client, "find_user_by_email", side_effect=AssertionError("no live Benivo read")),
            patch("app.clients.benivo_client.requests.put", side_effect=AssertionError("no PUT allowed")),
            patch("app.clients.benivo_client.requests.patch", side_effect=AssertionError("only via the mocked update_case")),
        ]
        mocks = [p.start() for p in self.patches]
        self.cohort_mock, self.history_mock, self.hibob_mock, self.token_mock, self.patch_mock = mocks[4], mocks[5], mocks[6], mocks[7], mocks[8]
        return self

    def _profiles(self, emails):
        list(emails)
        return self.profiles

    def _history(self, eids):
        list(eids)
        return self.history

    def _update_case(self, token, payload):
        value = self.responses.get(payload["findBy"]["caseId"], _ok())
        if isinstance(value, Exception):
            raise value
        return value

    def _audit(self, row):
        if self.audit_error:
            raise self.audit_error
        self.audited.append(row)

    def __exit__(self, *exc):
        for p in reversed(self.patches):
            p.stop()
        return False


def _one_case(start="2026-11-30", lwd=None, case_id=1013610, last_sent="2026-11-23", key=rc.BOB_MATCH_KEY_ROOT_EMAIL):
    cohort = [_case("A", "jane@x.com", case_id)]
    profiles = {"jane@x.com": [_row(start, lwd=lwd, key=key)]}
    history = {"A": [_create_row(last_sent)]}
    return cohort, profiles, history


def test_config_write_flag_defaults_false_and_needs_explicit_true(monkeypatch):
    from app import config
    monkeypatch.delenv("HIBOB_RECONCILIATION_WRITE_ENABLED", raising=False)
    assert config.hibob_reconciliation_write_enabled() is False
    for value, expected in (("true", True), ("1", True), ("yes", True), ("false", False), ("on", False), ("", False)):
        monkeypatch.setenv("HIBOB_RECONCILIATION_WRITE_ENABLED", value)
        assert config.hibob_reconciliation_write_enabled() is expected, value


def test_gate_go_live_unset_makes_no_io_and_no_write():
    with _Env([], {}, go_live=None) as env:
        run = svc.reconcile_bob_dates(RUN_ID)

    assert run.status == rc.STEP_DISABLED and run.results == []
    for mock in (env.cohort_mock, env.history_mock, env.hibob_mock, env.token_mock, env.patch_mock):
        mock.assert_not_called()


def test_go_live_boundary_is_passed_to_cohort_query():
    with _Env([], {}) as env:
        svc.reconcile_bob_dates(RUN_ID)

    env.cohort_mock.assert_called_once_with(GO_LIVE)


def test_empty_cohort_completes_without_hibob_or_benivo_calls():
    with _Env([], {}) as env:
        run = svc.reconcile_bob_dates(RUN_ID)

    assert run.status == rc.STEP_COMPLETED and run.write_mode == rc.WRITE_MODE_ENABLED
    env.hibob_mock.assert_not_called()
    env.token_mock.assert_not_called()


def test_malformed_go_live_raises_from_service():
    with patch.object(svc.config, "hibob_reconciliation_go_live_at", side_effect=ValueError("bad")):
        with pytest.raises(ValueError):
            svc.reconcile_bob_dates(RUN_ID)


@pytest.mark.parametrize(
    "write_enabled,dry_run,mode,write_status",
    [(False, False, rc.WRITE_MODE_DISABLED, rc.WRITE_DISABLED), (False, True, rc.WRITE_MODE_DISABLED, rc.WRITE_DISABLED),
     (True, True, rc.WRITE_MODE_DRY_RUN, rc.WRITE_DRY_RUN)],
)
def test_closed_write_gate_sends_nothing_but_still_reports_the_would_be_patch(write_enabled, dry_run, mode, write_status):
    cohort, profiles, history = _one_case()

    with _Env(cohort, profiles, history, write_enabled=write_enabled, dry_run=dry_run) as env:
        run = svc.reconcile_bob_dates(RUN_ID)

    result = run.results[0]
    assert run.write_mode == mode and result.write_status == write_status
    assert result.result == rc.START_UPDATE_REQUIRED and result.patch_fields == "startDateOfAssignment"
    env.token_mock.assert_not_called()
    env.patch_mock.assert_not_called()
    assert env.audited == []


def test_all_gates_open_patches_the_stored_case_id_and_audits_success():
    cohort, profiles, history = _one_case(start="2026-11-30", lwd="2027-10-31", case_id=1013610)

    with _Env(cohort, profiles, history, responses={1013610: _ok(204)}) as env:
        run = svc.reconcile_bob_dates(RUN_ID)

    env.patch_mock.assert_called_once_with(
        "tok", {"findBy": {"caseId": 1013610}, "data": {"startDateOfAssignment": "2026-11-30", "endDateOfAssignment": "2027-10-31"}}
    )
    result = run.results[0]
    assert (result.result, result.write_status, result.http_status_code) == (rc.BOTH_UPDATE_REQUIRED, rc.WRITE_SUCCESS, 204)
    assert len(env.audited) == 1
    row = env.audited[0]
    assert (row["action"], row["status"], row["run_id"], row["application_eid"]) == ("UPDATE_BOB_DATES", "SUCCESS", RUN_ID, "A")
    assert row["benivo_assignment_id"] == 1013610 and row["benivo_user_id"] == "U-A" and row["http_status_code"] == 204
    assert row["request_payload"] == env.patch_mock.call_args.args[1]  # exactly what was sent
    env.token_mock.assert_called_once()


def test_non_2xx_patch_is_audited_failed():
    cohort, profiles, history = _one_case()

    with _Env(cohort, profiles, history, responses={1013610: _err(400)}) as env:
        run = svc.reconcile_bob_dates(RUN_ID)

    result = run.results[0]
    assert (result.write_status, result.http_status_code) == (rc.WRITE_FAILED, 400) and result.write_error
    assert [(r["status"], r["http_status_code"]) for r in env.audited] == [("FAILED", 400)]
    assert result.result == rc.START_UPDATE_REQUIRED  # the comparison stays visible


def test_transport_exception_is_audited_failed_never_success():
    cohort, profiles, history = _one_case()

    with _Env(cohort, profiles, history, responses={1013610: ConnectionError("reset")}) as env:
        run = svc.reconcile_bob_dates(RUN_ID)

    assert run.results[0].write_status == rc.WRITE_FAILED and "ConnectionError" in run.results[0].write_error
    assert [(r["status"], r["http_status_code"]) for r in env.audited] == [("FAILED", None)]


def test_patch_success_but_audit_failure_is_loud_and_does_not_claim_success(caplog):
    cohort, profiles, history = _one_case()

    with _Env(cohort, profiles, history, audit_error=RuntimeError("db down")):
        run = svc.reconcile_bob_dates(RUN_ID)

    assert run.results[0].write_status == rc.WRITE_AUDIT_FAILED and "audit insert failed" in run.results[0].write_error
    assert any(record.levelname == "CRITICAL" for record in caplog.records)


def test_patch_failure_and_audit_failure_stays_failed():
    cohort, profiles, history = _one_case()

    with _Env(cohort, profiles, history, responses={1013610: _err(500)}, audit_error=RuntimeError("db down")):
        run = svc.reconcile_bob_dates(RUN_ID)

    assert run.results[0].write_status == rc.WRITE_FAILED and "audit insert failed" in run.results[0].write_error


def test_token_failure_fails_due_writes_without_patch_or_audit_and_step_completes():
    cohort, profiles, history = _one_case()

    with _Env(cohort, profiles, history, token_error=ConnectionError("down")) as env:
        run = svc.reconcile_bob_dates(RUN_ID)

    assert run.status == rc.STEP_COMPLETED and run.results[0].write_status == rc.WRITE_FAILED
    env.patch_mock.assert_not_called()
    assert env.audited == []


def test_one_failed_patch_never_stops_the_next_cases():
    cohort = [_case("A", "a@x.com", 1), _case("B", "b@x.com", 2), _case("C", "c@x.com", 3), _case("D", "d@x.com", 4)]
    profiles = {e: [_row("2026-12-01", email=e)] for e in ("a@x.com", "b@x.com", "c@x.com", "d@x.com")}
    history = {eid: [_create_row("2026-11-23", eid=eid)] for eid in "ABCD"}
    responses = {1: _err(403), 2: ConnectionError("reset"), 3: _err(500), 4: _ok(204)}

    with _Env(cohort, profiles, history, responses=responses) as env:
        run = svc.reconcile_bob_dates(RUN_ID)

    statuses = {r.application_eid: r.write_status for r in run.results}
    assert statuses == {"A": rc.WRITE_FAILED, "B": rc.WRITE_FAILED, "C": rc.WRITE_FAILED, "D": rc.WRITE_SUCCESS}
    assert env.patch_mock.call_count == 4 and len(env.audited) == 4


def test_unexpected_write_error_in_one_case_does_not_stop_the_next():
    cohort = [_case("A", "a@x.com", 1), _case("B", "b@x.com", 2)]
    profiles = {e: [_row("2026-12-01", email=e)] for e in ("a@x.com", "b@x.com")}
    history = {eid: [_create_row("2026-11-23", eid=eid)] for eid in "AB"}
    real = svc._patch_and_audit
    calls = {"n": 0}

    def flaky(*args):
        calls["n"] += 1
        if calls["n"] == 1:
            raise KeyError("boom")
        return real(*args)

    with _Env(cohort, profiles, history), patch.object(svc, "_patch_and_audit", side_effect=flaky):
        run = svc.reconcile_bob_dates(RUN_ID)

    assert [r.write_status for r in run.results] == [rc.WRITE_FAILED, rc.WRITE_SUCCESS]


def test_unexpected_evaluation_error_in_one_case_does_not_stop_the_next():
    cohort = [_case("BOOM", "boom@x.com", 1), _case("OK", "ok@x.com", 2)]
    profiles = {"boom@x.com": [_row(email="boom@x.com")], "ok@x.com": [_row("2026-12-01", email="ok@x.com")]}
    history = {"BOOM": [_create_row(eid="BOOM")], "OK": [_create_row("2026-11-23", eid="OK")]}
    real_select = svc.select_bob_record
    calls = {"n": 0}

    def flaky_select(rows):
        calls["n"] += 1
        if calls["n"] == 1:
            raise KeyError("unexpected row shape")
        return real_select(rows)

    with _Env(cohort, profiles, history), patch.object(svc, "select_bob_record", side_effect=flaky_select):
        run = svc.reconcile_bob_dates(RUN_ID)

    results = _by_eid(run)
    assert (results["BOOM"].result, results["BOOM"].write_status) == (rc.UNEXPECTED_ERROR, rc.WRITE_BLOCKED)
    assert results["OK"].write_status == rc.WRITE_SUCCESS


def test_hibob_source_unavailable_returns_step_status_without_writes():
    cohort, profiles, history = _one_case()

    with _Env(cohort, profiles, history, hibob_error=RuntimeError("no successful ETL run")) as env:
        run = svc.reconcile_bob_dates(RUN_ID)

    assert run.status == rc.STEP_BOB_SOURCE_UNAVAILABLE and "no successful ETL run" in run.error
    env.patch_mock.assert_not_called()


def test_mixed_cohort_outcomes_and_only_update_required_cases_are_patched():
    cohort = [
        _case("SAME", "same@x.com", 1), _case("START", "start@x.com", 2), _case("NOBOB", "nobob@x.com", 3),
        _case("AMBIG", "ambig@x.com", 4), _case("END", "end@x.com", 5), _case("NOSTART", "nostart@x.com", 6),
        _case("NOHIST", "nohist@x.com", 7),
    ]
    profiles = {
        "same@x.com": [_row("2026-11-23", email="same@x.com")],
        "start@x.com": [_row("2026-11-30", email="start@x.com")],
        "ambig@x.com": [_row(hibob_id="X1", email="ambig@x.com"), _row(hibob_id="X2", email="ambig@x.com", key=rc.BOB_MATCH_KEY_PRIVATE_EMAIL)],
        "end@x.com": [_row("2026-11-23", lwd="2027-06-30", email="end@x.com")],
        "nostart@x.com": [_row(None, email="nostart@x.com")],
        "nohist@x.com": [_row("2026-11-30", email="nohist@x.com")],
    }
    history = {eid: [_create_row("2026-11-23", eid=eid)] for eid in ("SAME", "START", "NOBOB", "AMBIG", "END", "NOSTART")}

    with _Env(cohort, profiles, history) as env:
        run = svc.reconcile_bob_dates(RUN_ID)

    r = _by_eid(run)
    assert (r["SAME"].result, r["SAME"].write_status) == (rc.NO_CHANGE, rc.WRITE_NOT_REQUIRED)
    assert (r["START"].result, r["START"].write_status) == (rc.START_UPDATE_REQUIRED, rc.WRITE_SUCCESS)
    assert (r["NOBOB"].result, r["NOBOB"].write_status) == (rc.BOB_PROFILE_NOT_FOUND, rc.WRITE_BLOCKED)
    assert (r["AMBIG"].result, r["AMBIG"].write_status) == (rc.MATCH_AMBIGUOUS, rc.WRITE_BLOCKED)
    assert (r["END"].result, r["END"].write_status) == (rc.END_UPDATE_REQUIRED, rc.WRITE_SUCCESS)
    assert (r["NOSTART"].result, r["NOSTART"].write_status) == (rc.BOB_START_DATE_MISSING, rc.WRITE_BLOCKED)
    assert (r["NOHIST"].result, r["NOHIST"].write_status) == (rc.LAST_SENT_STATE_INVALID, rc.WRITE_BLOCKED)
    assert sorted(call.args[1]["findBy"]["caseId"] for call in env.patch_mock.call_args_list) == [2, 5]
    env.hibob_mock.assert_called_once()  # one batched HiBob read
    env.history_mock.assert_called_once()  # one batched audit-history read


def test_repeated_run_after_success_is_no_change_from_replayed_history():
    cohort, profiles, history = _one_case(start="2026-11-30")

    with _Env(cohort, profiles, history) as env:
        first = svc.reconcile_bob_dates(RUN_ID)

    assert first.results[0].write_status == rc.WRITE_SUCCESS
    history["A"].extend(dict(row, posted_at=_at(1), id=next(_ids)) for row in env.audited)  # what the DB would now hold

    with _Env(cohort, profiles, history) as env2:
        second = svc.reconcile_bob_dates(RUN_ID)

    assert (second.results[0].result, second.results[0].write_status) == (rc.NO_CHANGE, rc.WRITE_NOT_REQUIRED)
    env2.patch_mock.assert_not_called()


def test_failed_patch_is_retried_next_run_because_state_did_not_advance():
    cohort, profiles, history = _one_case(start="2026-11-30")

    with _Env(cohort, profiles, history, responses={1013610: _err(500)}) as env:
        svc.reconcile_bob_dates(RUN_ID)

    history["A"].extend(dict(row, posted_at=_at(1), id=next(_ids)) for row in env.audited)  # a FAILED row

    with _Env(cohort, profiles, history) as env2:
        second = svc.reconcile_bob_dates(RUN_ID)

    assert second.results[0].result == rc.START_UPDATE_REQUIRED and second.results[0].write_status == rc.WRITE_SUCCESS


# ---------------------------------------------------------------------------
# Matching regression through the write path
# ---------------------------------------------------------------------------

def test_ambiguous_and_not_found_never_reach_benivo_even_with_writes_enabled():
    cohort = [_case("AMB", "amb@x.com", 1), _case("NF", "nf@x.com", 2)]
    profiles = {"amb@x.com": [_row(hibob_id="P1", key=rc.BOB_MATCH_KEY_PRIVATE_EMAIL, email="amb@x.com"),
                              _row(hibob_id="P2", key=rc.BOB_MATCH_KEY_PRIVATE_EMAIL, email="amb@x.com")]}
    history = {"AMB": [_create_row(eid="AMB")], "NF": [_create_row(eid="NF")]}

    with _Env(cohort, profiles, history) as env:
        run = svc.reconcile_bob_dates(RUN_ID)

    assert [r.write_status for r in run.results] == [rc.WRITE_BLOCKED, rc.WRITE_BLOCKED]
    env.token_mock.assert_not_called()
    env.patch_mock.assert_not_called()


def test_personal_email_case_recovers_through_private_email_pubTgzwS_shape():
    cohort = [_case("pubTgzwS", "person@gmail.example", 21)]
    profiles = {"person@gmail.example": [_row("2026-10-19", hibob_id="CORP", key=PRIVATE)]}
    history = {"pubTgzwS": [_create_row("2026-10-12", eid="pubTgzwS")]}

    with _Env(cohort, profiles, history) as env:
        run = svc.reconcile_bob_dates(RUN_ID)

    result = run.results[0]
    assert result.bob_match_key == PRIVATE and result.selected_hibob_id == "CORP"
    assert result.result == rc.START_UPDATE_REQUIRED and result.write_status == rc.WRITE_SUCCESS
    assert env.patch_mock.call_args.args[1] == {"findBy": {"caseId": 21}, "data": {"startDateOfAssignment": "2026-10-19"}}


def test_old_start_date_is_patched_for_existing_employee_pt6vwzwE_shape():
    case = _case("pt6vwzwE", "person@personal.example", 15)
    case["case_created_at"] = datetime(2026, 10, 15, tzinfo=timezone.utc)
    profiles = {"person@personal.example": [_row("2025-02-03", hibob_id="3551", key=PRIVATE)]}
    history = {"pt6vwzwE": [_create_row("2026-11-02", eid="pt6vwzwE")]}

    with _Env([case], profiles, history) as env:
        run = svc.reconcile_bob_dates(RUN_ID)

    assert run.results[0].write_status == rc.WRITE_SUCCESS
    assert env.patch_mock.call_args.args[1]["data"] == {"startDateOfAssignment": "2025-02-03"}  # not skipped, no End


# ---------------------------------------------------------------------------
# Obsolete paths removed + static guarantees
# ---------------------------------------------------------------------------

def test_obsolete_heuristics_and_live_benivo_codes_are_gone():
    for name in ("PROVISIONAL_NEW_HIRE_PROFILE", "EXISTING_EMPLOYEE_PROFILE", "PROFILE_CLASSIFICATION_UNKNOWN", "BENIVO_LOOKUP_SKIPPED_DRY_RUN",
                 "UPDATE_REQUIRED", "BENIVO_LOOKUP_FAILED", "BENIVO_USER_NOT_FOUND", "BENIVO_ASSIGNMENT_NOT_FOUND",
                 "BENIVO_ASSIGNMENT_AMBIGUOUS", "BENIVO_START_DATE_MISSING", "BENIVO_DATE_UNEXPECTED_FORMAT", "WRITE_NOT_AUTHORIZED"):
        assert not hasattr(rc, name), name
    for name in ("evaluate_benivo_side", "select_assignment", "_compare_with_live_benivo"):
        assert not hasattr(svc, name), name
    source = inspect.getsource(svc).lower()
    for fragment in ("classify_profile", "sentdate", "creationdatetime", "lifecyclestatus", "get_user_assignments", "find_user_by_email"):
        assert fragment not in source, fragment
    assert list(inspect.signature(svc.reconcile_bob_dates).parameters) == ["run_id"]


def test_compare_end_dates_null_bob_end():
    assert svc.compare_end_dates(None, date(2027, 1, 1)) == rc.COMPARISON_NO_BOB_END_DATE
    assert svc.compare_end_dates(None, None) == rc.COMPARISON_SAME


def test_termination_date_is_never_used_as_end_date():
    source = inspect.getsource(svc).lower() + inspect.getsource(svc.hibob_repository).lower()
    assert "terminationdate" not in source.replace("internal.terminationdate", "")  # only the docstring disclaimer
    assert "raw_employee_lastdayofwork" in source


def test_only_write_path_is_the_audited_case_patch():
    source = inspect.getsource(svc)
    assert "benivo_client.update_case(" in source and "post_log_repository.record_post_log_row(" in source
    for forbidden in ("create_user", "requests.", "insert_post_log_row", "candidate_repository", "transaction("):
        assert forbidden not in source, forbidden


def test_reconciliation_sql_is_select_only():
    from app.repositories import hibob_repository, reconciliation_repository

    for sql in (reconciliation_repository.COHORT_SQL, reconciliation_repository.DATE_HISTORY_SQL, hibob_repository.PROFILES_BY_EMAIL_SQL):
        upper = sql.upper()
        assert upper.strip().startswith(("SELECT", "WITH"))
        for keyword in ("INSERT ", "UPDATE ", "DELETE ", "MERGE ", "TRUNCATE ", "ALTER ", "DROP "):
            assert keyword not in upper, keyword


# ---------------------------------------------------------------------------
# Canary controls: write allowlist (gate 5)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("raw", [None, "", "   ", " , ,, "])
def test_allowlist_unset_empty_or_blank_authorizes_nobody(monkeypatch, raw):
    from app import config
    if raw is None:
        monkeypatch.delenv("HIBOB_RECONCILIATION_WRITE_APPLICATION_EIDS", raising=False)
    else:
        monkeypatch.setenv("HIBOB_RECONCILIATION_WRITE_APPLICATION_EIDS", raw)
    allowlist = config.hibob_reconciliation_write_application_eids()
    assert allowlist == frozenset()
    assert not svc.is_write_authorized("pfKv6zwE", allowlist)


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("pfKv6zwE", {"pfKv6zwE"}),
        ("pfKv6zwE,pGvMnzwo", {"pfKv6zwE", "pGvMnzwo"}),
        ("  pfKv6zwE ,\tpGvMnzwo  ,", {"pfKv6zwE", "pGvMnzwo"}),
        ("ALL", {"ALL"}),
        ("pfKv6zwE, ALL ,pGvMnzwo", {"ALL"}),
        ("all", {"all"}),  # only the exact token ALL means everything
    ],
)
def test_allowlist_parsing(monkeypatch, raw, expected):
    from app import config
    monkeypatch.setenv("HIBOB_RECONCILIATION_WRITE_APPLICATION_EIDS", raw)
    assert config.hibob_reconciliation_write_application_eids() == frozenset(expected)


def test_allowlist_matching_is_exact_and_case_sensitive():
    allowlist = frozenset({"pfKv6zwE"})
    assert svc.is_write_authorized("pfKv6zwE", allowlist)
    for other in ("PFKV6ZWE", "pfkv6zwe", "pfKv6zw", " pfKv6zwE", None):
        assert not svc.is_write_authorized(other, allowlist), other
    assert not svc.is_write_authorized("anything", frozenset({"all"}))
    assert svc.is_write_authorized("anything", frozenset({"ALL"}))


def _three_update_cases():
    cohort = [_case(eid, f"{eid.lower()}@x.com", case_id) for eid, case_id in (("pfKv6zwE", 11), ("pGvMnzwo", 12), ("pOther01", 13))]
    profiles = {f"{eid.lower()}@x.com": [_row("2026-11-23", email=f"{eid.lower()}@x.com")] for eid in ("pfKv6zwE", "pGvMnzwo", "pOther01")}
    history = {eid: [_create_row("2026-11-02", eid=eid)] for eid in ("pfKv6zwE", "pGvMnzwo", "pOther01")}
    return cohort, profiles, history


def test_not_allowlisted_never_calls_benivo_but_keeps_the_proposed_patch_visible():
    cohort, profiles, history = _three_update_cases()

    with _Env(cohort, profiles, history, allowlist=frozenset()) as env:
        run = svc.reconcile_bob_dates(RUN_ID)

    for result in run.results:
        assert result.result == rc.START_UPDATE_REQUIRED and result.patch_fields == "startDateOfAssignment"
        assert (result.write_status, result.write_attempted) == (rc.WRITE_NOT_ALLOWLISTED, False)
        assert result.selected_bob_start_date == "2026-11-23" and result.last_sent_start_date == "2026-11-02"
    assert run.write_mode == rc.WRITE_MODE_ENABLED and run.write_allowlist == ""
    env.token_mock.assert_not_called()
    env.patch_mock.assert_not_called()
    assert env.audited == []


def test_only_the_allowlisted_case_is_patched_and_the_whole_cohort_is_reported():
    cohort, profiles, history = _three_update_cases()

    with _Env(cohort, profiles, history, allowlist=frozenset({"pfKv6zwE"})) as env:
        run = svc.reconcile_bob_dates(RUN_ID)

    statuses = {r.application_eid: (r.write_status, r.write_attempted) for r in run.results}
    assert statuses == {
        "pfKv6zwE": (rc.WRITE_SUCCESS, True),
        "pGvMnzwo": (rc.WRITE_NOT_ALLOWLISTED, False),
        "pOther01": (rc.WRITE_NOT_ALLOWLISTED, False),
    }
    env.patch_mock.assert_called_once_with("tok", {"findBy": {"caseId": 11}, "data": {"startDateOfAssignment": "2026-11-23"}})
    assert [row["application_eid"] for row in env.audited] == ["pfKv6zwE"]
    assert run.write_allowlist == "pfKv6zwE"


def test_explicit_all_authorizes_every_eligible_case():
    cohort, profiles, history = _three_update_cases()

    with _Env(cohort, profiles, history, allowlist=frozenset({"ALL"})) as env:
        run = svc.reconcile_bob_dates(RUN_ID)

    assert {r.write_status for r in run.results} == {rc.WRITE_SUCCESS}
    assert env.patch_mock.call_count == 3


def test_allowlisted_eid_outside_the_cohort_is_never_written_and_never_widens_it():
    cohort, profiles, history = _three_update_cases()
    cohort = cohort[1:]  # pfKv6zwE NOT in the go-live cohort

    with _Env(cohort, profiles, history, allowlist=frozenset({"pfKv6zwE"})) as env:
        run = svc.reconcile_bob_dates(RUN_ID)

    assert [r.application_eid for r in run.results] == ["pGvMnzwo", "pOther01"]  # cohort unchanged
    assert {r.write_status for r in run.results} == {rc.WRITE_NOT_ALLOWLISTED}
    assert run.allowlisted_outside_cohort == ["pfKv6zwE"]
    env.cohort_mock.assert_called_once_with(GO_LIVE)  # the allowlist never reaches the cohort query
    env.patch_mock.assert_not_called()


def test_no_change_case_never_writes_even_when_allowlisted():
    cohort, profiles, history = _one_case(start="2026-11-23", last_sent="2026-11-23")

    with _Env(cohort, profiles, history, allowlist=frozenset({"A"})) as env:
        run = svc.reconcile_bob_dates(RUN_ID)

    assert (run.results[0].result, run.results[0].write_status, run.results[0].write_attempted) == (rc.NO_CHANGE, rc.WRITE_NOT_REQUIRED, False)
    env.patch_mock.assert_not_called()


def test_ambiguous_and_not_found_never_write_even_when_allowlisted():
    cohort = [_case("AMB", "amb@x.com", 1), _case("NF", "nf@x.com", 2)]
    profiles = {"amb@x.com": [_row(hibob_id="R1", email="amb@x.com"), _row(hibob_id="R2", email="amb@x.com")]}
    history = {"AMB": [_create_row(eid="AMB")], "NF": [_create_row(eid="NF")]}

    with _Env(cohort, profiles, history, allowlist=frozenset({"AMB", "NF"})) as env:
        run = svc.reconcile_bob_dates(RUN_ID)

    r = _by_eid(run)
    assert (r["AMB"].result, r["AMB"].write_status) == (rc.MATCH_AMBIGUOUS, rc.WRITE_BLOCKED)
    assert (r["NF"].result, r["NF"].write_status) == (rc.BOB_PROFILE_NOT_FOUND, rc.WRITE_BLOCKED)
    env.patch_mock.assert_not_called()


@pytest.mark.parametrize(
    "write_enabled,dry_run,expected",
    [(True, True, rc.WRITE_DRY_RUN), (False, False, rc.WRITE_DISABLED), (False, True, rc.WRITE_DISABLED)],
)
def test_allowlist_never_overrides_the_general_write_gates(write_enabled, dry_run, expected):
    cohort, profiles, history = _one_case()

    with _Env(cohort, profiles, history, write_enabled=write_enabled, dry_run=dry_run, allowlist=frozenset({"A", "ALL"})) as env:
        run = svc.reconcile_bob_dates(RUN_ID)

    assert run.results[0].write_status == expected and run.results[0].write_attempted is False
    env.patch_mock.assert_not_called()


def test_go_live_unset_blocks_writes_even_with_allowlist_and_gates_open():
    with _Env([_case("A", "a@x.com", 1)], {}, go_live=None, allowlist=frozenset({"A"})) as env:
        run = svc.reconcile_bob_dates(RUN_ID)

    assert run.status == rc.STEP_DISABLED
    env.cohort_mock.assert_not_called()
    env.patch_mock.assert_not_called()


def test_allowlisted_success_advances_state_and_allowlisted_failure_does_not():
    ok_cohort, ok_profiles, ok_history = _one_case(start="2026-11-30")
    with _Env(ok_cohort, ok_profiles, ok_history, allowlist=frozenset({"A"})) as env:
        svc.reconcile_bob_dates(RUN_ID)
    ok_history["A"].extend(dict(row, posted_at=_at(1), id=next(_ids)) for row in env.audited)
    assert svc.reconstruct_last_sent_state(ok_history["A"]).start_date == date(2026, 11, 30)

    bad_cohort, bad_profiles, bad_history = _one_case(start="2026-11-30")
    with _Env(bad_cohort, bad_profiles, bad_history, allowlist=frozenset({"A"}), responses={1013610: _err(500)}) as env:
        svc.reconcile_bob_dates(RUN_ID)
    bad_history["A"].extend(dict(row, posted_at=_at(1), id=next(_ids)) for row in env.audited)
    assert [row["status"] for row in env.audited] == ["FAILED"]
    assert svc.reconstruct_last_sent_state(bad_history["A"]).start_date == date(2026, 11, 23)


def test_summarize_run_counts_for_the_reconcile_command():
    cohort, profiles, history = _three_update_cases()
    cohort.append(_case("SAME", "same@x.com", 14))
    profiles["same@x.com"] = [_row("2026-11-02", email="same@x.com")]
    history["SAME"] = [_create_row("2026-11-02", eid="SAME")]
    cohort.append(_case("NF", "nf@x.com", 15))
    history["NF"] = [_create_row(eid="NF")]

    with _Env(cohort, profiles, history, allowlist=frozenset({"pfKv6zwE", "ghost"}), responses={11: _ok(204)}):
        run = svc.reconcile_bob_dates(RUN_ID)

    summary = svc.summarize_run(run)
    assert summary["cohort_evaluated"] == 5
    assert (summary["no_change"], summary["start_update_required"], summary["bob_profile_not_found"]) == (1, 3, 1)
    assert (summary["not_allowlisted"], summary["writes_attempted"], summary["writes_succeeded"], summary["writes_failed"]) == (2, 1, 1, 0)
    assert summary["write_allowlist"] == "ghost,pfKv6zwE" and summary["allowlisted_outside_cohort"] == ["ghost"]
    for key in ("end_update_required", "both_update_required", "match_ambiguous", "writes_disabled"):
        assert summary[key] == 0, key


def test_reconciliation_never_reads_posting_selectors():
    source = inspect.getsource(svc)
    for posting_only in ("max_candidates", "uat_application_eid", "approved_batch", "BENIVO_MAX_CANDIDATES", "BENIVO_UAT_APPLICATION_EID"):
        assert posting_only not in source, posting_only


def test_posting_selectors_ignore_the_reconciliation_allowlist(monkeypatch):
    from app import config
    monkeypatch.setenv("HIBOB_RECONCILIATION_WRITE_APPLICATION_EIDS", "pfKv6zwE")
    monkeypatch.delenv("BENIVO_UAT_APPLICATION_EID", raising=False)
    monkeypatch.delenv("BENIVO_MAX_CANDIDATES", raising=False)
    assert config.uat_application_eid() is None
    assert config.max_candidates() == 1

"""Recruiter (Case contactRolesByType) and Recruitment Agency (Case recruitmentAgency) enrichment.

Every Benivo HTTP call is mocked at the requests layer -- nothing here
touches UAT. Numbered comments map to the agreed test checklist.
"""

import datetime
import json
import logging
from unittest.mock import MagicMock, patch

import pytest
import requests

from app import config
from app.clients import benivo_client
from app.repositories import candidate_repository
from app.services import case_enrichment_service as enrichment
from app.services import posting_service as posting

BENIVO_POST = "app.clients.benivo_client.requests.post"
BENIVO_PATCH = "app.clients.benivo_client.requests.patch"
EXECUTION_TIMESTAMP = datetime.datetime(2026, 11, 24, tzinfo=datetime.timezone.utc)
CASE_ID = 1013752
REFDATA = {"offices": [{"id": "office-1", "officeName": "Colombia (ARRISE Live)"}]}

# Real Jobvite job.recruiters[] entry shape (confirmed 2026-11-24): no
# "email" key, userName holds it.
JOBVITE_RECRUITER = {
    "firstName": "Mapping",
    "lastName": "RecruiterTest",
    "userId": "sex7YlwG",
    "userName": "mapping.recruiter.test@example.com",
}

# Application pZeYGzwV (UAT 2026-11-25), anonymised domain: the requisition's
# primaryRecruiter (Rodel Tahir) is NOT the recruiter assigned to the
# candidate (customField fieldCode=recruiter -> Rashma Rani).
PRIMARY_RECRUITER = {"userId": "sHl4dmwa", "lastName": "Tahir", "userName": "rodel.tahir@example.com", "firstName": "Rodel"}
ASSIGNED_RECRUITER = {"userId": "sNLchmwS", "lastName": "Rani", "userName": "rashma.rani@example.com", "firstName": "Rashma"}
PZEYGZWV_JOB_RECRUITERS = [PRIMARY_RECRUITER, ASSIGNED_RECRUITER]


def _case_get_response(roles, status_code=200, agency=None, **fields):
    response = MagicMock(status_code=status_code, content=b"{}")
    response.json.return_value = {"caseId": 1, "contactRoles": roles, "recruitmentAgency": agency, **fields}
    return response


MATCHING_RECRUITER_ROLE = {"type": "Recruiter", "name": "Mapping RecruiterTest", "email": "mapping.recruiter.test@example.com"}


@pytest.fixture(autouse=True)
def recruiter_read_back(monkeypatch):
    """Default Case GET: read-back holds exactly the Recruiter these tests send. No test reaches the network."""
    mock_get = MagicMock(return_value=_case_get_response([MATCHING_RECRUITER_ROLE]))
    monkeypatch.setattr("app.clients.benivo_client.requests.get", mock_get)
    monkeypatch.setattr(benivo_client, "CASE_URL", "https://externalapi.uat.benivo.com/clients/v1/Case")
    return mock_get


@pytest.fixture
def recruiter_on(monkeypatch):
    monkeypatch.setenv("BENIVO_RECRUITER_SYNC_ENABLED", "true")


@pytest.fixture
def agency_on(monkeypatch):
    monkeypatch.setenv("BENIVO_AGENCY_SYNC_ENABLED", "true")


@pytest.fixture(autouse=True)
def flags_off_by_default(monkeypatch):
    monkeypatch.delenv("BENIVO_RECRUITER_SYNC_ENABLED", raising=False)
    monkeypatch.delenv("BENIVO_AGENCY_SYNC_ENABLED", raising=False)


def _candidate(**overrides):
    candidate = {
        "application_eid": "APP-1",
        "candidate_eid": "CAND-1",
        "email": "jane@example.com",
        "first_name": "Jane",
        "last_name": "Doe",
        "workplace": "Colombia Live Casino", "job_company": "ARRISE Live", "location": "Colombia, Bogota",
        "start_date": datetime.date(2026, 12, 1),
        "is_vip": False,
        "job_title": "Game Presenter",
        "home_country": "Serbia",
        "phone_number": "+40 712 345 678",
        "assigned_recruiter_email": JOBVITE_RECRUITER["userName"],
        "job_recruiters": [dict(JOBVITE_RECRUITER)],
        "agency_name": None,
    }
    candidate.update(overrides)
    return candidate


def _response(status_code=200, body=None):
    response = MagicMock(status_code=status_code, content=b"{}" if body is not None else b"")
    response.json.return_value = body if body is not None else {}
    return response


def _lookup_not_found():
    return _response(200, {"hasError": False, "data": {"user": None, "assignments": []}})


def _create_ok():
    return _response(200, {"hasError": False, "data": [{"benivoId": 607336, "assignmentId": CASE_ID, "email": "jane@example.com"}]})


def _post_side_effect():
    """requests.post: lookup, then create-user. Every enrichment is a Case PATCH."""
    return [_lookup_not_found(), _create_ok()]


def _run(candidate, patch_responses, post_responses):
    with patch(BENIVO_POST, side_effect=post_responses) as mock_post, \
         patch(BENIVO_PATCH, side_effect=patch_responses) as mock_patch:
        result = posting.post_single_candidate("fake-token", candidate, REFDATA, EXECUTION_TIMESTAMP)
    return result, mock_post, mock_patch


def _enrichment(result, action):
    return next((u for u in result["enrichment_updates"] if u["action"] == action), None)


# ---------------------------------------------------------------------------
# Recruiter -- pure resolution / payload
# ---------------------------------------------------------------------------

def test_1_assigned_recruiter_resolves_to_name_and_email():
    recruiter, reason = enrichment.resolve_assigned_recruiter(JOBVITE_RECRUITER["userName"], [JOBVITE_RECRUITER])

    assert reason is None
    assert recruiter == {"name": "Mapping RecruiterTest", "email": "mapping.recruiter.test@example.com"}


def test_pzeygzwv_assigned_recruiter_differs_from_primary_recruiter():
    recruiter, reason = enrichment.resolve_assigned_recruiter("rashma.rani@example.com", PZEYGZWV_JOB_RECRUITERS)

    assert reason is None
    assert recruiter == {"name": "Rashma Rani", "email": "rashma.rani@example.com"}


def test_assigned_recruiter_same_as_primary_recruiter():
    recruiter, reason = enrichment.resolve_assigned_recruiter("rodel.tahir@example.com", PZEYGZWV_JOB_RECRUITERS)

    assert reason is None
    assert recruiter == {"name": "Rodel Tahir", "email": "rodel.tahir@example.com"}


def test_2_email_matched_case_insensitively_and_name_normalized():
    recruiter, reason = enrichment.resolve_assigned_recruiter(
        "  Ana.Popescu@ARRISE.com ",
        [{"firstName": "  Ana  Maria ", "lastName": " Popescu	Ionescu ", "userName": " ana.POPESCU@Arrise.com "}],
    )

    assert reason is None
    assert recruiter == {"name": "Ana Maria Popescu Ionescu", "email": "ana.popescu@arrise.com"}


@pytest.mark.parametrize("assigned", [None, "", "   ", "sex7YlwG", 123])
def test_3_missing_or_non_email_assigned_recruiter_is_skipped(assigned):
    recruiter, reason = enrichment.resolve_assigned_recruiter(assigned, PZEYGZWV_JOB_RECRUITERS)

    assert recruiter is None
    assert "assigned recruiter" in reason


@pytest.mark.parametrize("job_recruiters", [[PRIMARY_RECRUITER], [], None, "x", [None, "x"]])
def test_assigned_recruiter_not_in_job_recruiters_is_skipped_never_primary(job_recruiters):
    recruiter, reason = enrichment.resolve_assigned_recruiter("rashma.rani@example.com", job_recruiters)

    assert recruiter is None
    assert "not found" in reason


@pytest.mark.parametrize("first_name", [None, "", "   "])
def test_4_missing_first_name_is_skipped(first_name):
    recruiter, reason = enrichment.resolve_assigned_recruiter(
        "rashma.rani@example.com", [PRIMARY_RECRUITER, {**ASSIGNED_RECRUITER, "firstName": first_name}]
    )
    assert recruiter is None
    assert "firstName" in reason


@pytest.mark.parametrize("last_name", [None, "", "   "])
def test_5_missing_last_name_is_skipped(last_name):
    recruiter, reason = enrichment.resolve_assigned_recruiter(
        "rashma.rani@example.com", [PRIMARY_RECRUITER, {**ASSIGNED_RECRUITER, "lastName": last_name}]
    )
    assert recruiter is None
    assert "lastName" in reason


def test_ambiguous_job_recruiter_match_is_skipped():
    recruiter, reason = enrichment.resolve_assigned_recruiter(
        "rashma.rani@example.com", [ASSIGNED_RECRUITER, {**ASSIGNED_RECRUITER, "lastName": "Other"}]
    )
    assert recruiter is None
    assert "multiple" in reason


def test_sourcer_and_primary_recruiter_keys_are_ignored():
    candidate = _candidate(
        assigned_recruiter_email=None,
        job_recruiters=PZEYGZWV_JOB_RECRUITERS,
        primary_recruiter=PRIMARY_RECRUITER,
        sourcer="rashma.rani@example.com",
    )
    recruiter, reason = enrichment.resolve_candidate_recruiter(candidate)
    assert recruiter is None
    assert reason


def test_no_recruiter_custom_field_is_skipped_never_job_level_people():
    # Applications pZBeHzwz / pYoc8zwK (2026-12-01/02): Jobvite carries NO
    # application customField fieldCode=recruiter at all; the only arrise
    # emails are job-level (primaryRecruiter, job.recruiters, and job
    # customFields coordinator / senior_leader_2). None of them says who is
    # assigned to THIS candidate, so nothing is sent.
    reetta = {"userId": "smg7tlw2", "firstName": "Reetta", "lastName": "Laukkanen", "userName": "reetta.l@example.com"}
    ekaterine = {"userId": "s3uRymwN", "firstName": "Ekaterine", "lastName": "K", "userName": "ekaterine.k@example.com"}
    candidate = _candidate(
        assigned_recruiter_email=None,
        job_recruiters=[reetta, ekaterine],
        source_payload={"application": {
            "customField": [{"fieldCode": "reporting_manager", "value": "Terry Wang"}],
            "job": {"primaryRecruiter": reetta, "recruiters": [reetta, ekaterine],
                    "customField": [{"fieldCode": "coordinator", "value": "reetta.l@example.com"}]},
        }},
    )

    recruiter, reason = enrichment.resolve_candidate_recruiter(candidate)

    assert recruiter is None
    assert "customField 'recruiter'" in reason


def test_7_recruiter_payload_uses_contact_roles_by_type_never_contact_roles():
    payload = enrichment.build_recruiter_case_payload(CASE_ID, {"name": "Mapping RecruiterTest", "email": "m@example.com"})

    assert payload == {
        "findBy": {"caseId": CASE_ID},
        "data": {"contactRolesByType": {"Recruiter": {"name": "Mapping RecruiterTest", "email": "m@example.com"}}},
    }
    assert "contactRoles" not in payload["data"]
    assert '"contactRoles"' not in json.dumps(payload)


def test_8_recruiter_payload_touches_only_the_recruiter_role():
    # contactRolesByType merges per supplied type: sending ONLY "Recruiter"
    # (and no other data key) is what leaves every other existing role and
    # Case field untouched.
    payload = enrichment.build_recruiter_case_payload(CASE_ID, {"name": "X Y", "email": "x@example.com"})

    assert set(payload["data"]) == {"contactRolesByType"}
    assert set(payload["data"]["contactRolesByType"]) == {"Recruiter"}
    assert set(payload["data"]["contactRolesByType"]["Recruiter"]) == {"name", "email"}  # no phone / job title


# ---------------------------------------------------------------------------
# Recruiter -- end-to-end through post_single_candidate (mocked HTTP)
# ---------------------------------------------------------------------------

def test_1_recruiter_patch_sent_after_create_and_case_update(recruiter_on):
    result, _mock_post, mock_patch = _run(_candidate(), [_response(200, {}), _response(204)], _post_side_effect())

    assert result["outcome"] == "success"
    assert mock_patch.call_count == 2
    first_body = mock_patch.call_args_list[0].kwargs["json"]
    second_body = mock_patch.call_args_list[1].kwargs["json"]
    assert first_body["data"] == {"hostJobRole": "Game Presenter", "homeLocation": {"country": "RS"}}  # existing UPDATE_CASE first
    assert second_body == {
        "findBy": {"caseId": CASE_ID},
        "data": {"contactRolesByType": {"Recruiter": {"name": "Mapping RecruiterTest", "email": "mapping.recruiter.test@example.com"}}},
    }
    update = _enrichment(result, "UPDATE_CASE_RECRUITER")
    assert update["success"] is True
    assert update["case_id"] == CASE_ID


def test_pzeygzwv_patch_sends_assigned_recruiter_not_primary(recruiter_on, recruiter_read_back):
    rashma = {"type": "Recruiter", "name": "Rashma Rani", "email": "rashma.rani@example.com"}
    recruiter_read_back.return_value = _case_get_response([rashma])
    candidate = _candidate(
        application_eid="pZeYGzwV",
        assigned_recruiter_email="Rashma.Rani@example.com ",
        job_recruiters=PZEYGZWV_JOB_RECRUITERS,
    )

    result, _mock_post, mock_patch = _run(candidate, [_response(200, {}), _response(204)], _post_side_effect())

    sent = mock_patch.call_args_list[1].kwargs["json"]["data"]["contactRolesByType"]["Recruiter"]
    assert sent == {"name": "Rashma Rani", "email": "rashma.rani@example.com"}
    assert "Rodel" not in json.dumps(mock_patch.call_args_list[1].kwargs["json"])
    assert _enrichment(result, "UPDATE_CASE_RECRUITER")["success"] is True


@pytest.mark.parametrize(
    "overrides",
    [
        {"assigned_recruiter_email": None},
        {"job_recruiters": [{"firstName": "A", "lastName": "B", "userName": "someone.else@example.com"}]},
        {"job_recruiters": [{**JOBVITE_RECRUITER, "lastName": None}]},
    ],
)
def test_3_6_incomplete_or_missing_recruiter_skips_patch_and_posting_succeeds(recruiter_on, caplog, overrides):
    with caplog.at_level(logging.WARNING, logger="app.services.posting_service"):
        result, _mock_post, mock_patch = _run(_candidate(**overrides), [_response(200, {})], _post_side_effect())

    assert result["outcome"] == "success"
    assert result["benivo_user_id"] == 607336
    assert mock_patch.call_count == 1  # only the existing UPDATE_CASE
    assert result["enrichment_updates"] == []
    assert any("Recruiter not sent for application_eid=APP-1" in r.message for r in caplog.records)


def test_recruiter_patch_failure_does_not_change_create_user_outcome(recruiter_on):
    result, _, _ = _run(_candidate(), [_response(200, {}), _response(400, {"hasError": True, "message": "bad role"})], _post_side_effect())

    assert result["outcome"] == "success"
    assert result["case_update"]["success"] is True
    update = _enrichment(result, "UPDATE_CASE_RECRUITER")
    assert update["success"] is False
    assert update["status_code"] == 400
    assert "bad role" in update["error_message"]


def test_recruiter_transport_exception_is_isolated(recruiter_on):
    result, _, _ = _run(_candidate(), [_response(200, {}), requests.Timeout("read timed out")], _post_side_effect())

    assert result["outcome"] == "success"
    update = _enrichment(result, "UPDATE_CASE_RECRUITER")
    assert update["success"] is False
    assert update["error_message"].startswith("Timeout:")


def test_recruiter_disabled_by_default_sends_nothing_extra():
    result, mock_post, mock_patch = _run(_candidate(agency_name="Randstad Romania"), [_response(200, {})], _post_side_effect())

    assert result["outcome"] == "success"
    assert mock_patch.call_count == 1
    assert mock_post.call_count == 2  # lookup + create only
    assert result["enrichment_updates"] == []


# ---------------------------------------------------------------------------
# Agency -- pure payload / verification
# ---------------------------------------------------------------------------

def test_9_agency_payload_is_case_patch_with_only_recruitment_agency():
    payload = enrichment.build_agency_case_payload(CASE_ID, "ARRISE UAT Test Agency")

    assert payload == {"findBy": {"caseId": CASE_ID}, "data": {"recruitmentAgency": "ARRISE UAT Test Agency"}}


def test_9_agency_name_sent_exactly_as_stored():
    assert enrichment.resolve_agency_name("Sofia Astrea Recruitment LTD") == "Sofia Astrea Recruitment LTD"


@pytest.mark.parametrize("value", [None, "", "   ", 0])
def test_10_empty_agency_name_resolves_to_none(value):
    assert enrichment.resolve_agency_name(value) is None


def test_12_agency_payload_preserves_unrelated_fields_by_omission():
    # Benivo Case PATCH is partial: only fields present in data are written.
    # Sending ONLY recruitmentAgency is what leaves every other field --
    # Recruiter contact role, dates, Employee ID, recruiterName -- untouched.
    payload = enrichment.build_agency_case_payload(CASE_ID, "Randstad Romania")

    assert set(payload) == {"findBy", "data"}
    assert set(payload["data"]) == {"recruitmentAgency"}
    assert "recruiterName" not in json.dumps(payload)
    assert "contactRoles" not in json.dumps(payload)


@pytest.mark.parametrize(
    "case, expected_error",
    [
        ({"recruitmentAgency": "Randstad Romania"}, None),
        ({"recruitmentAgency": "  Randstad   Romania "}, None),
        ({"recruitmentAgency": None}, "empty on read-back"),
        ({}, "empty on read-back"),
        ({"recruitmentAgency": "randstad romania"}, "differs"),
        ({"recruitmentAgency": "Other Agency"}, "differs"),
        (None, "empty on read-back"),
    ],
)
def test_agency_read_back_verification(case, expected_error):
    error = enrichment.verify_agency_read_back(case, "Randstad Romania")

    if expected_error is None:
        assert error is None
    else:
        assert expected_error in error


# ---------------------------------------------------------------------------
# Agency -- end-to-end through post_single_candidate (mocked HTTP)
# ---------------------------------------------------------------------------

def test_9_agency_case_patch_sent_after_create_and_verified(agency_on, recruiter_read_back):
    recruiter_read_back.return_value = _case_get_response([], agency="ARRISE UAT Test Agency")

    result, mock_post, mock_patch = _run(
        _candidate(agency_name="ARRISE UAT Test Agency"), [_response(200, {}), _response(204)], _post_side_effect()
    )

    assert result["outcome"] == "success"
    assert mock_post.call_count == 2  # lookup + create only -- no ClientForm POST
    assert mock_patch.call_count == 2
    assert mock_patch.call_args_list[0].kwargs["json"]["data"] == {"hostJobRole": "Game Presenter", "homeLocation": {"country": "RS"}}  # existing UPDATE_CASE first
    assert mock_patch.call_args_list[1].kwargs["json"] == {
        "findBy": {"caseId": CASE_ID},
        "data": {"recruitmentAgency": "ARRISE UAT Test Agency"},
    }
    assert recruiter_read_back.call_args.args[0].endswith(f"/Case/{CASE_ID}")
    update = _enrichment(result, "UPDATE_CASE_AGENCY")
    assert update["success"] is True
    assert update["status_code"] == 204
    assert update["response_payload"]["verification"] == {"read_back_http_status": 200, "verified": True}


@pytest.mark.parametrize("stored", [None, "Some Other Agency"])
def test_agency_204_with_mismatched_read_back_is_failed(agency_on, recruiter_read_back, stored):
    recruiter_read_back.return_value = _case_get_response([], agency=stored)

    result, _, _ = _run(_candidate(agency_name="Randstad Romania"), [_response(200, {}), _response(204)], _post_side_effect())

    assert result["outcome"] == "success"
    update = _enrichment(result, "UPDATE_CASE_AGENCY")
    assert update["success"] is False
    assert update["status_code"] == 204
    assert "verification mismatch" in update["error_message"]


def test_agency_read_back_http_failure_is_failed(agency_on, recruiter_read_back):
    recruiter_read_back.return_value = _case_get_response([], status_code=404)

    result, _, _ = _run(_candidate(agency_name="Randstad Romania"), [_response(200, {}), _response(204)], _post_side_effect())

    update = _enrichment(result, "UPDATE_CASE_AGENCY")
    assert update["success"] is False
    assert "read-back failed" in update["error_message"]


def test_10_null_agency_makes_no_agency_request(agency_on, recruiter_read_back):
    result, mock_post, mock_patch = _run(_candidate(agency_name=None), [_response(200, {})], _post_side_effect())

    assert result["outcome"] == "success"
    assert mock_post.call_count == 2
    assert mock_patch.call_count == 1  # only the existing UPDATE_CASE
    recruiter_read_back.assert_not_called()
    assert result["enrichment_updates"] == []


def test_11_non_agency_source_is_never_sent(agency_on):
    # The sync stores agency_name only when sourceType='Agency'; a "Job board"
    # candidate therefore arrives with agency_name=None even though Jobvite's
    # raw source is populated. Posting must never fall back to the raw source.
    candidate = _candidate(agency_name=None, source_payload={"application": {"sourceType": "Job board", "source": "LinkedIn"}})

    result, _, mock_patch = _run(candidate, [_response(200, {})], _post_side_effect())

    assert mock_patch.call_count == 1
    assert "LinkedIn" not in json.dumps(result["enrichment_updates"])


def test_11_sync_sql_still_gates_agency_name_on_source_type_agency():
    from app.services import synchronization_service

    sql = " ".join(synchronization_service._UPSERT_SQL.split())
    assert "WHEN j.raw_payload->'application'->>'sourceType' = 'Agency' THEN NULLIF(j.raw_payload->'application'->>'source', '') ELSE NULL END AS agency_name" in sql


@pytest.mark.parametrize(
    "agency_response",
    [
        _response(500, {"message": "server error"}),
        _response(400, {"hasError": True, "message": "invalid field"}),
        requests.ConnectionError("connection reset"),
    ],
)
def test_13_agency_failure_does_not_undo_candidate_creation(agency_on, agency_response):
    result, _, _ = _run(_candidate(agency_name="Randstad Romania"), [_response(200, {}), agency_response], _post_side_effect())

    assert result["outcome"] == "success"
    assert result["benivo_user_id"] == 607336
    assert result["benivo_assignment_id"] == CASE_ID
    assert result["case_update"]["success"] is True
    update = _enrichment(result, "UPDATE_CASE_AGENCY")
    assert update["success"] is False
    assert update["error_message"]


def test_recruiter_and_agency_are_isolated_from_each_other(recruiter_on, agency_on, recruiter_read_back):
    recruiter_read_back.return_value = _case_get_response([MATCHING_RECRUITER_ROLE], agency="Randstad Romania")

    result, _, mock_patch = _run(
        _candidate(agency_name="Randstad Romania"),
        [_response(200, {}), _response(500, {"message": "boom"}), _response(204)],
        _post_side_effect(),
    )

    assert mock_patch.call_count == 3  # UPDATE_CASE, Recruiter, Agency -- in that order
    assert "contactRolesByType" in mock_patch.call_args_list[1].kwargs["json"]["data"]
    assert mock_patch.call_args_list[2].kwargs["json"]["data"] == {"recruitmentAgency": "Randstad Romania"}
    assert _enrichment(result, "UPDATE_CASE_RECRUITER")["success"] is False
    assert _enrichment(result, "UPDATE_CASE_AGENCY")["success"] is True


def test_enrichment_not_attempted_when_user_already_exists(recruiter_on, agency_on):
    lookup_found = _response(200, {"hasError": False, "data": {"user": {"email": "jane@example.com", "benivoId": 1}, "assignments": [{"assignmentId": 9}]}})

    with patch(BENIVO_POST, return_value=lookup_found) as mock_post, patch(BENIVO_PATCH) as mock_patch:
        result = posting.post_single_candidate("fake-token", _candidate(agency_name="Randstad Romania"), REFDATA, EXECUTION_TIMESTAMP)

    assert result["outcome"] == "already_exists"
    assert "enrichment_updates" not in result
    assert mock_post.call_count == 1
    mock_patch.assert_not_called()


# ---------------------------------------------------------------------------
# Audit -- post_log rows
# ---------------------------------------------------------------------------

class _FakeTransaction:
    def __init__(self, cursor):
        self.cursor = cursor

    def __enter__(self):
        return self.cursor

    def __exit__(self, *args):
        return False


def test_13_record_post_result_keeps_posted_and_audits_failed_enrichment(recruiter_on, agency_on):
    result, _, _ = _run(
        _candidate(agency_name="Randstad Romania"),
        [_response(200, {}), _response(204), _response(500, {"message": "boom"})],
        _post_side_effect(),
    )
    cursor = MagicMock()

    with patch("app.services.posting_service.transaction", return_value=_FakeTransaction(cursor)) as mock_transaction:
        posting.record_post_result(_candidate(agency_name="Randstad Romania"), result, run_id="run-1")

    mock_transaction.assert_called_once()
    inserts = [c.args[1] for c in cursor.execute.call_args_list if "INSERT INTO post_log" in c.args[0]]
    assert [(p[4], p[5]) for p in inserts] == [
        ("CREATE_USER", "SUCCESS"),
        ("UPDATE_CASE", "SUCCESS"),
        ("UPDATE_CASE_RECRUITER", "SUCCESS"),
        ("UPDATE_CASE_AGENCY", "FAILED"),
    ]
    agency_row = inserts[3]
    assert agency_row[10] == CASE_ID  # benivo_assignment_id -> retry target
    assert agency_row[-1] == 500  # http_status_code

    update_sql, update_params = cursor.execute.call_args_list[-1].args
    assert "UPDATE candidates" in update_sql
    assert update_params[0] == "POSTED"


def test_build_enrichment_post_log_insert_maps_columns():
    update = {
        "action": "UPDATE_CASE_RECRUITER",
        "success": False,
        "case_id": CASE_ID,
        "status_code": 400,
        "request_payload": {"findBy": {"caseId": CASE_ID}},
        "response_payload": {"hasError": True},
        "error_message": "bad",
    }

    row = posting.build_enrichment_post_log_insert("run-1", _candidate(), update)

    assert row["action"] == "UPDATE_CASE_RECRUITER"
    assert row["status"] == "FAILED"
    assert row["benivo_assignment_id"] == CASE_ID
    assert row["http_status_code"] == 400
    assert row["request_payload"] == {"findBy": {"caseId": CASE_ID}}
    assert row["policy_name"] is None and row["benivo_user_id"] is None


def test_enrichment_actions_are_not_posting_result_actions():
    # Posting Results report sheet is unchanged by this feature.
    from app.models.domain import POSTING_RESULT_ACTIONS

    assert POSTING_RESULT_ACTIONS == ("CREATE_USER", "UPDATE_CASE")


# ---------------------------------------------------------------------------
# Dry-run preview
# ---------------------------------------------------------------------------

def test_dry_run_preview_shows_masked_recruiter_and_agency_payloads(monkeypatch):
    monkeypatch.setenv("BENIVO_ALLOW_REFERENCE_DATA_CALLS", "false")

    with patch(BENIVO_POST) as mock_post, patch(BENIVO_PATCH) as mock_patch:
        previews = posting.post_candidates([_candidate(agency_name="Randstad Romania")], dry_run=True)

    mock_post.assert_not_called()
    mock_patch.assert_not_called()
    preview = previews[0]
    assert preview["recruiter_sync_enabled"] is False
    assert preview["recruiter_payload_preview"]["data"]["contactRolesByType"]["Recruiter"] == {
        "name": "Mapping RecruiterTest",
        "email": "m***@example.com",
    }
    assert preview["agency_payload_preview"] == {"findBy": {"caseId": None}, "data": {"recruitmentAgency": "Randstad Romania"}}


# ---------------------------------------------------------------------------
# Client / config / repository
# ---------------------------------------------------------------------------

def test_client_form_integration_is_removed():
    assert not hasattr(benivo_client, "update_client_form")
    assert not hasattr(benivo_client, "CLIENT_FORM_URL")
    assert not hasattr(config, "BENIVO_CLIENT_FORM_URL")
    assert not hasattr(config, "benivo_agency_client_form_field_id")
    assert not hasattr(enrichment, "build_agency_client_form_payload")


def test_enrichment_flags_default_false():
    assert config.benivo_recruiter_sync_enabled() is False
    assert config.benivo_agency_sync_enabled() is False


def test_validate_passes_when_agency_enabled_without_any_client_form_setting(monkeypatch):
    monkeypatch.setattr(config, "REQUIRED_SETTINGS", {"DB_HOST": "x", **{n: "https://externalapi.uat.benivo.com/x" for n in config.BENIVO_URL_SETTING_NAMES}})
    monkeypatch.setattr(config, "DB_SCHEMA", "benivo")
    monkeypatch.setattr(config, "BENIVO_GRANT_TYPE", "client_credentials")
    monkeypatch.setenv("BENIVO_AGENCY_SYNC_ENABLED", "true")

    config.validate()


def test_posting_queries_select_assigned_recruiter_reporting_queries_do_not():
    fields = candidate_repository.RECRUITER_SOURCE_FIELDS
    assert fields in candidate_repository.READY_CANDIDATE_FIELDS
    assert "fieldCode' = 'recruiter'" in fields
    assert "primaryRecruiter" not in fields
    assert "sourcer" not in fields
    for column in ("assigned_recruiter_email", "job_recruiters"):
        assert column not in candidate_repository.REPORTING_FIELDS
        assert column not in candidate_repository.FULL_REPORT_FIELDS

    cursor = MagicMock()
    cursor.fetchone.return_value = None
    context_manager = MagicMock()
    context_manager.__enter__.return_value = cursor
    with patch("app.repositories.candidate_repository.db_cursor", return_value=context_manager):
        candidate_repository.get_candidate_by_application_eid("APP-1")

    assert "AS assigned_recruiter_email" in cursor.execute.call_args.args[0]
    assert "AS job_recruiters" in cursor.execute.call_args.args[0]




# ---------------------------------------------------------------------------
# Job Title (Mobility final decision 2026-12): the Jobvite title is sent as
# hostJobRole (Benivo may create the option); missing/blank is omitted. Job
# Title never blocks create-user, the Case PATCH or Recruiter/Agency.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "job_title, expected_data",
    [
        ("Game Presenter", {"hostJobRole": "Game Presenter", "homeLocation": {"country": "RS"}}),
        ("  Chief  Fun Officer ", {"hostJobRole": "Chief Fun Officer", "homeLocation": {"country": "RS"}}),
        (None, {"homeLocation": {"country": "RS"}}),
        ("   ", {"homeLocation": {"country": "RS"}}),
    ],
)
def test_job_title_sent_when_present_omitted_when_blank_and_enrichment_still_runs(
    job_title, expected_data, recruiter_on, agency_on, recruiter_read_back
):
    recruiter_read_back.return_value = _case_get_response([MATCHING_RECRUITER_ROLE], agency="ARRISE UAT Test Agency")

    result, mock_post, mock_patch = _run(
        _candidate(job_title=job_title, agency_name="ARRISE UAT Test Agency"),
        [_response(200, {}), _response(204), _response(204)],
        _post_side_effect(),
    )

    assert result["outcome"] == "success"  # candidate creation not blocked
    assert mock_post.call_count == 2  # lookup + create-user only -- no separate Job Title call
    assert mock_patch.call_args_list[0].kwargs["json"] == {"findBy": {"caseId": CASE_ID}, "data": expected_data}
    assert result["case_update"]["success"] is True
    assert _enrichment(result, "UPDATE_CASE_RECRUITER")["success"] is True
    assert _enrichment(result, "UPDATE_CASE_AGENCY")["success"] is True
    for call in mock_patch.call_args_list:
        assert call.kwargs["json"]["data"].get("hostJobRole", "x") not in (None, "")


def test_rejected_job_title_patch_does_not_block_creation_or_enrichment(recruiter_on, agency_on, recruiter_read_back):
    # Benivo rejects the Case PATCH (e.g. a Job Title it won't accept): the
    # failure is recorded on case_update only; create-user stays success and
    # Recruiter/Agency still run.
    recruiter_read_back.return_value = _case_get_response([MATCHING_RECRUITER_ROLE], agency="ARRISE UAT Test Agency")

    result, _mock_post, mock_patch = _run(
        _candidate(job_title="Chief Fun Officer", agency_name="ARRISE UAT Test Agency"),
        [_response(400, {"hasError": True}), _response(204), _response(204)],
        _post_side_effect(),
    )

    assert result["outcome"] == "success"
    assert result["case_update"]["success"] is False
    assert mock_patch.call_count == 3
    assert _enrichment(result, "UPDATE_CASE_RECRUITER")["success"] is True
    assert _enrichment(result, "UPDATE_CASE_AGENCY")["success"] is True


def test_case_patch_skipped_when_nothing_resolves_and_enrichment_still_runs(recruiter_on, recruiter_read_back):
    # No Job Title and no resolvable home country: no empty/null Case PATCH
    # is sent (no UPDATE_CASE row), Recruiter still runs.
    result, _mock_post, mock_patch = _run(
        _candidate(job_title="  ", home_country="Neverland"), [_response(204)], _post_side_effect()
    )

    assert result["outcome"] == "success"
    assert result["case_update"] is None
    assert mock_patch.call_count == 1
    assert "contactRolesByType" in mock_patch.call_args_list[0].kwargs["json"]["data"]
    assert _enrichment(result, "UPDATE_CASE_RECRUITER")["success"] is True


# ---------------------------------------------------------------------------
# Post-create UPDATE_CASE raising (timeout / connection / non-JSON body)
# ---------------------------------------------------------------------------

def _malformed_json_response():
    response = MagicMock(status_code=200, content=b"<html>")
    response.json.side_effect = json.JSONDecodeError("Expecting value", "<html>", 0)
    return response


def _update_case_raises(name):
    return {
        "timeout": lambda: requests.Timeout("read timed out"),
        "connection_error": lambda: requests.ConnectionError("connection reset"),
        "malformed_json": _malformed_json_response,
    }[name]()


@pytest.mark.parametrize("name, expected_error", [
    ("timeout", "Case PATCH raised Timeout."),
    ("connection_error", "Case PATCH raised ConnectionError."),
    ("malformed_json", "Case PATCH raised JSONDecodeError."),
])
def test_update_case_exception_keeps_create_success_and_runs_enrichment(
    recruiter_on, agency_on, recruiter_read_back, name, expected_error
):
    recruiter_read_back.return_value = _case_get_response([MATCHING_RECRUITER_ROLE], agency="Randstad Romania")
    result, mock_post, mock_patch = _run(
        _candidate(agency_name="Randstad Romania"),
        [_update_case_raises(name), _response(204), _response(204)],
        _post_side_effect(),
    )

    assert result["outcome"] == "success"
    assert result["benivo_user_id"] == 607336
    assert result["benivo_assignment_id"] == CASE_ID
    assert result["error_message"] is None
    assert result["case_update"]["success"] is False
    assert result["case_update"]["status_code"] is None
    assert result["case_update"]["response_payload"] is None
    assert result["case_update"]["error_message"] == expected_error
    assert "jane@example.com" not in expected_error and "fake-token" not in expected_error
    assert mock_post.call_count == 2  # lookup + create-user only
    assert mock_patch.call_count == 3  # UPDATE_CASE, Recruiter, Agency still attempted
    assert _enrichment(result, "UPDATE_CASE_RECRUITER")["success"] is True
    assert _enrichment(result, "UPDATE_CASE_AGENCY")["success"] is True


def test_update_case_exception_is_audited_failed_and_candidate_stays_posted(recruiter_on, agency_on, recruiter_read_back):
    recruiter_read_back.return_value = _case_get_response([MATCHING_RECRUITER_ROLE], agency="Randstad Romania")
    result, _, _ = _run(
        _candidate(agency_name="Randstad Romania"),
        [requests.Timeout("read timed out"), _response(204), _response(204)],
        _post_side_effect(),
    )
    cursor = MagicMock()

    with patch("app.services.posting_service.transaction", return_value=_FakeTransaction(cursor)):
        posting.record_post_result(_candidate(agency_name="Randstad Romania"), result, run_id="run-1")

    inserts = [c.args[1] for c in cursor.execute.call_args_list if "INSERT INTO post_log" in c.args[0]]
    assert [(p[4], p[5]) for p in inserts] == [
        ("CREATE_USER", "SUCCESS"),
        ("UPDATE_CASE", "FAILED"),
        ("UPDATE_CASE_RECRUITER", "SUCCESS"),
        ("UPDATE_CASE_AGENCY", "SUCCESS"),
    ]
    create_row, case_row = inserts[0], inserts[1]
    assert create_row[9] == 607336 and create_row[10] == CASE_ID  # Benivo IDs preserved
    assert case_row[10] == CASE_ID
    assert "Case PATCH raised Timeout." in case_row

    update_sql, update_params = cursor.execute.call_args_list[-1].args
    assert "UPDATE candidates" in update_sql
    assert update_params[0] == "POSTED"


def test_update_case_exception_does_not_stop_remaining_candidates(monkeypatch):
    monkeypatch.setattr(benivo_client, "get_access_token", lambda: "fake-token")
    monkeypatch.setattr(benivo_client, "get_refdata", lambda token: REFDATA)
    post_responses = [_lookup_not_found(), _create_ok(), _lookup_not_found(), _create_ok()]
    patch_responses = [requests.Timeout("read timed out"), _response(204)]

    with patch(BENIVO_POST, side_effect=post_responses) as mock_post, \
         patch(BENIVO_PATCH, side_effect=patch_responses) as mock_patch:
        results = posting.post_candidates(
            [_candidate(application_eid="APP-1"), _candidate(application_eid="APP-2")], dry_run=False
        )

    assert [r["outcome"] for r in results] == ["success", "success"]
    assert results[0]["case_update"]["success"] is False
    assert results[1]["case_update"]["success"] is True
    assert mock_post.call_count == 4
    assert mock_patch.call_count == 2

"""Recruiter (Case contactRolesByType) and Recruitment Agency (ClientForm) enrichment.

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
CLIENT_FORM_URL = "https://hubapi.uat.benivo.com/v3/api/ClientForm"
EXECUTION_TIMESTAMP = datetime.datetime(2026, 11, 24, tzinfo=datetime.timezone.utc)
CASE_ID = 1013752
REFDATA = {"offices": [{"id": "office-1", "officeName": "Colombia (Live Casino)"}]}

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


def _case_get_response(roles, status_code=200):
    response = MagicMock(status_code=status_code, content=b"{}")
    response.json.return_value = {"caseId": 1, "contactRoles": roles}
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
    monkeypatch.setenv("BENIVO_AGENCY_CLIENT_FORM_FIELD_ID", "251")
    monkeypatch.setattr(benivo_client, "CLIENT_FORM_URL", CLIENT_FORM_URL)


@pytest.fixture(autouse=True)
def flags_off_by_default(monkeypatch):
    monkeypatch.delenv("BENIVO_RECRUITER_SYNC_ENABLED", raising=False)
    monkeypatch.delenv("BENIVO_AGENCY_SYNC_ENABLED", raising=False)
    monkeypatch.delenv("BENIVO_AGENCY_CLIENT_FORM_FIELD_ID", raising=False)


def _candidate(**overrides):
    candidate = {
        "application_eid": "APP-1",
        "candidate_eid": "CAND-1",
        "email": "jane@example.com",
        "first_name": "Jane",
        "last_name": "Doe",
        "workplace": "Colombia Live Casino",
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


def _post_side_effect(client_form_response=None):
    """requests.post: lookup, create-user, then (optionally) ClientForm."""
    responses = [_lookup_not_found(), _create_ok()]
    if client_form_response is not None:
        responses.append(client_form_response)
    return responses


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
    assert "hostJobRole" in first_body["data"]  # existing UPDATE_CASE first, unchanged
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
# Agency -- pure payload
# ---------------------------------------------------------------------------

def test_9_agency_payload_sends_exact_text_to_field_251():
    payload = enrichment.build_agency_client_form_payload(CASE_ID, 251, "ARRISE_AGENCY_MAPPING_TEST_3")

    assert payload == {
        "memberId": CASE_ID,
        "clientOptions": [{"fieldId": 251, "optionId": None, "userInput": "ARRISE_AGENCY_MAPPING_TEST_3", "isClientForm": True}],
    }


def test_9_agency_name_sent_exactly_as_stored():
    assert enrichment.resolve_agency_name("Sofia Astrea Recruitment LTD") == "Sofia Astrea Recruitment LTD"


@pytest.mark.parametrize("value", [None, "", "   ", 0])
def test_10_empty_agency_name_resolves_to_none(value):
    assert enrichment.resolve_agency_name(value) is None


def test_12_agency_payload_never_carries_benivo_fields_or_other_client_options():
    payload = enrichment.build_agency_client_form_payload(CASE_ID, 251, "Randstad Romania")

    assert set(payload) == {"memberId", "clientOptions"}
    assert "benivoFields" not in payload
    assert len(payload["clientOptions"]) == 1
    assert payload["clientOptions"][0]["fieldId"] == 251


# ---------------------------------------------------------------------------
# Agency -- end-to-end through post_single_candidate (mocked HTTP)
# ---------------------------------------------------------------------------

def test_9_agency_client_form_posted_after_create(agency_on):
    result, mock_post, _ = _run(
        _candidate(agency_name="ARRISE_AGENCY_MAPPING_TEST_3"),
        [_response(200, {})],
        _post_side_effect(_response(200, {"hasError": False})),
    )

    assert result["outcome"] == "success"
    assert mock_post.call_count == 3
    url = mock_post.call_args_list[2].args[0]
    body = mock_post.call_args_list[2].kwargs["json"]
    assert url == CLIENT_FORM_URL
    assert body == {
        "memberId": CASE_ID,
        "clientOptions": [{"fieldId": 251, "optionId": None, "userInput": "ARRISE_AGENCY_MAPPING_TEST_3", "isClientForm": True}],
    }
    assert _enrichment(result, "UPDATE_CLIENT_FORM_AGENCY")["success"] is True


def test_10_null_agency_makes_no_client_form_request(agency_on):
    result, mock_post, _ = _run(_candidate(agency_name=None), [_response(200, {})], _post_side_effect())

    assert result["outcome"] == "success"
    assert mock_post.call_count == 2
    assert result["enrichment_updates"] == []


def test_11_non_agency_source_is_never_sent(agency_on):
    # The sync stores agency_name only when sourceType='Agency'; a "Job board"
    # candidate therefore arrives with agency_name=None even though Jobvite's
    # raw source is populated. Posting must never fall back to the raw source.
    candidate = _candidate(agency_name=None, source_payload={"application": {"sourceType": "Job board", "source": "LinkedIn"}})

    result, mock_post, _ = _run(candidate, [_response(200, {})], _post_side_effect())

    assert mock_post.call_count == 2
    assert "LinkedIn" not in json.dumps(result["enrichment_updates"])


def test_11_sync_sql_still_gates_agency_name_on_source_type_agency():
    from app.services import synchronization_service

    sql = " ".join(synchronization_service._UPSERT_SQL.split())
    assert "WHEN j.raw_payload->'application'->>'sourceType' = 'Agency' THEN NULLIF(j.raw_payload->'application'->>'source', '') ELSE NULL END AS agency_name" in sql


@pytest.mark.parametrize(
    "client_form_response",
    [
        _response(500, {"message": "server error"}),
        _response(200, {"hasError": True, "message": "invalid field"}),
        requests.ConnectionError("connection reset"),
    ],
)
def test_13_agency_failure_does_not_undo_candidate_creation(agency_on, client_form_response):
    result, _, _ = _run(_candidate(agency_name="Randstad Romania"), [_response(200, {})], _post_side_effect(client_form_response))

    assert result["outcome"] == "success"
    assert result["benivo_user_id"] == 607336
    assert result["benivo_assignment_id"] == CASE_ID
    assert result["case_update"]["success"] is True
    update = _enrichment(result, "UPDATE_CLIENT_FORM_AGENCY")
    assert update["success"] is False
    assert update["error_message"]


def test_recruiter_and_agency_are_isolated_from_each_other(recruiter_on, agency_on):
    result, _, _ = _run(
        _candidate(agency_name="Randstad Romania"),
        [_response(200, {}), _response(500, {"message": "boom"})],
        _post_side_effect(_response(200, {"hasError": False})),
    )

    assert _enrichment(result, "UPDATE_CASE_RECRUITER")["success"] is False
    assert _enrichment(result, "UPDATE_CLIENT_FORM_AGENCY")["success"] is True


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
        [_response(200, {}), _response(204)],
        _post_side_effect(_response(500, {"message": "boom"})),
    )
    cursor = MagicMock()

    with patch("app.services.posting_service.transaction", return_value=_FakeTransaction(cursor)) as mock_transaction:
        posting.record_post_result(_candidate(agency_name="Randstad Romania"), result, run_id="run-1")

    mock_transaction.assert_called_once()
    inserts = [c.args[1] for c in cursor.execute.call_args_list if "INSERT INTO benivo.post_log" in c.args[0]]
    assert [(p[4], p[5]) for p in inserts] == [
        ("CREATE_USER", "SUCCESS"),
        ("UPDATE_CASE", "SUCCESS"),
        ("UPDATE_CASE_RECRUITER", "SUCCESS"),
        ("UPDATE_CLIENT_FORM_AGENCY", "FAILED"),
    ]
    agency_row = inserts[3]
    assert agency_row[10] == CASE_ID  # benivo_assignment_id -> retry target
    assert agency_row[-1] == 500  # http_status_code

    update_sql, update_params = cursor.execute.call_args_list[-1].args
    assert "UPDATE benivo.candidates" in update_sql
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
    monkeypatch.setenv("BENIVO_AGENCY_CLIENT_FORM_FIELD_ID", "251")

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
    assert preview["agency_payload_preview"]["clientOptions"][0]["userInput"] == "Randstad Romania"


# ---------------------------------------------------------------------------
# Client / config / repository
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("status_code, body", [(200, {"hasError": False}), (204, None)])
def test_update_client_form_success(monkeypatch, status_code, body):
    monkeypatch.setattr(benivo_client, "CLIENT_FORM_URL", CLIENT_FORM_URL)

    with patch(BENIVO_POST, return_value=_response(status_code, body)) as mock_post:
        result = benivo_client.update_client_form("fake-token", {"memberId": 1})

    assert result["success"] is True
    assert result["status_code"] == status_code
    assert mock_post.call_args.args[0] == CLIENT_FORM_URL


def test_update_client_form_reports_non_json_body(monkeypatch):
    monkeypatch.setattr(benivo_client, "CLIENT_FORM_URL", CLIENT_FORM_URL)
    response = MagicMock(status_code=502, content=b"<html>")
    response.json.side_effect = ValueError("no json")

    with patch(BENIVO_POST, return_value=response):
        result = benivo_client.update_client_form("fake-token", {"memberId": 1})

    assert result["success"] is False
    assert "not valid JSON" in result["error"]


def test_update_client_form_without_url_never_calls_http(monkeypatch):
    monkeypatch.setattr(benivo_client, "CLIENT_FORM_URL", None)

    with patch(BENIVO_POST) as mock_post:
        result = benivo_client.update_client_form("fake-token", {"memberId": 1})

    assert result["success"] is False
    mock_post.assert_not_called()


@pytest.mark.parametrize("raw, expected", [("251", 251), (" 251 ", 251), ("", None), ("0", None), ("-1", None), ("abc", None)])
def test_agency_field_id_parsing(monkeypatch, raw, expected):
    monkeypatch.setenv("BENIVO_AGENCY_CLIENT_FORM_FIELD_ID", raw)
    assert config.benivo_agency_client_form_field_id() == expected


def test_enrichment_flags_default_false():
    assert config.benivo_recruiter_sync_enabled() is False
    assert config.benivo_agency_sync_enabled() is False


def test_validate_fails_when_agency_enabled_without_url_or_field_id(monkeypatch):
    monkeypatch.setattr(config, "REQUIRED_SETTINGS", {"DB_HOST": "x"})
    monkeypatch.setattr(config, "BENIVO_GRANT_TYPE", "client_credentials")
    monkeypatch.setattr(config, "BENIVO_CLIENT_FORM_URL", None)
    monkeypatch.setenv("BENIVO_AGENCY_SYNC_ENABLED", "true")

    with pytest.raises(RuntimeError, match="BENIVO_CLIENT_FORM_URL.*BENIVO_AGENCY_CLIENT_FORM_FIELD_ID"):
        config.validate()


def test_validate_passes_when_agency_enabled_and_configured(monkeypatch):
    monkeypatch.setattr(config, "REQUIRED_SETTINGS", {"DB_HOST": "x"})
    monkeypatch.setattr(config, "BENIVO_GRANT_TYPE", "client_credentials")
    monkeypatch.setattr(config, "BENIVO_CLIENT_FORM_URL", CLIENT_FORM_URL)
    monkeypatch.setenv("BENIVO_AGENCY_SYNC_ENABLED", "true")
    monkeypatch.setenv("BENIVO_AGENCY_CLIENT_FORM_FIELD_ID", "251")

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

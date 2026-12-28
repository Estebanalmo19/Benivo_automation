"""Duplicate lookup must fail closed: create-user only after an unambiguous "not found"."""

import datetime
from unittest.mock import MagicMock, patch

import pytest
import requests

from app import config
from app.clients import benivo_client
from app.services import posting_service as posting

BENIVO_POST = "app.clients.benivo_client.requests.post"
BENIVO_PATCH = "app.clients.benivo_client.requests.patch"
EMAIL = "jane@example.com"
EXECUTION_TIMESTAMP = datetime.datetime(2026, 8, 6, tzinfo=datetime.timezone.utc)
REFDATA = {"offices": [{"id": "office-1", "officeName": "Colombia (ARRISE Live)"}]}


@pytest.fixture(autouse=True)
def _enrichment_flags_off(monkeypatch):
    monkeypatch.setattr(config, "benivo_recruiter_sync_enabled", lambda: False)
    monkeypatch.setattr(config, "benivo_agency_sync_enabled", lambda: False)


def _candidate(**overrides):
    candidate = {
        "application_eid": "APP-1",
        "email": EMAIL,
        "first_name": "Jane",
        "last_name": "Doe",
        "workplace": "Colombia Live Casino", "job_company": "ARRISE Live", "location": "Colombia, Bogota",
        "start_date": datetime.date(2026, 1, 1),
        "is_vip": False,
        "job_title": "Game Presenter",
        "home_country": "Mongolia",
    }
    candidate.update(overrides)
    return candidate


def _response(status_code, body=None, content=b"{}", json_error=False):
    response = MagicMock(status_code=status_code, content=content)
    if json_error:
        response.json.side_effect = ValueError("bad json")
    else:
        response.json.return_value = body
    return response


def _not_found():
    return _response(200, {"hasError": False, "data": {"user": None, "assignments": []}})


def _create_ok():
    return _response(200, {"hasError": False, "data": [{"benivoId": 1, "assignmentId": 1010644, "email": EMAIL}]})


def _failed_lookups():
    return {
        "http_500": _response(500, {"hasError": True, "message": {"description": f"boom for {EMAIL.upper()}"}}),
        "http_404": _response(404, {}),
        "http_401": _response(401, {"message": "unauthorized"}),
        "empty_body_200": _response(200, None, content=b""),
        "malformed_json": _response(200, json_error=True),
        "non_object_body": _response(200, ["unexpected"]),
        "api_error_200": _response(200, {"hasError": True, "message": {"description": "lookup error"}}),
        "missing_data": _response(200, {"hasError": False}),
        "null_data": _response(200, {"hasError": False, "data": None}),
        "data_not_object": _response(200, {"hasError": False, "data": "x"}),
        "user_email_mismatch": _response(200, {"hasError": False, "data": {"user": {"email": "other@example.com"}, "assignments": []}}),
        "user_without_email": _response(200, {"hasError": False, "data": {"user": {"benivoId": 5}, "assignments": []}}),
        "user_not_object": _response(200, {"hasError": False, "data": {"user": "jane", "assignments": []}}),
        "no_user_but_assignments": _response(200, {"hasError": False, "data": {"user": None, "assignments": [{"assignmentId": 9}]}}),
        "assignments_not_list": _response(200, {"hasError": False, "data": {"user": None, "assignments": "x"}}),
    }


FAILED_LOOKUP_NAMES = list(_failed_lookups())


# --- benivo_client.find_user_by_email() ----------------------------------------------------

@pytest.mark.parametrize("name", FAILED_LOOKUP_NAMES)
def test_lookup_failure_is_never_not_found(name):
    with patch(BENIVO_POST, return_value=_failed_lookups()[name]):
        result = benivo_client.find_user_by_email("fake-token", EMAIL)

    assert result["lookup_ok"] is False
    assert result["found"] is False
    assert result["error"]
    assert EMAIL not in result["error"].lower()
    assert "fake-token" not in result["error"]


@pytest.mark.parametrize("exc", [requests.Timeout("t"), requests.ConnectionError("c")])
def test_lookup_transport_error_fails_closed(exc):
    with patch(BENIVO_POST, side_effect=exc):
        result = benivo_client.find_user_by_email("fake-token", EMAIL)

    assert result["lookup_ok"] is False
    assert result["status_code"] is None
    assert type(exc).__name__ in result["error"]


@pytest.mark.parametrize(
    "data",
    [{"user": None, "assignments": []}, {"user": None}, {"assignments": None}, {}],
)
def test_lookup_confirmed_not_found(data):
    with patch(BENIVO_POST, return_value=_response(200, {"hasError": False, "data": data})):
        result = benivo_client.find_user_by_email("fake-token", EMAIL)

    assert result["lookup_ok"] is True
    assert result["found"] is False
    assert result["error"] is None


def test_lookup_found_is_case_insensitive():
    body = {"hasError": False, "data": {"user": {"email": "Jane@Example.com", "benivoId": 7}, "assignments": []}}
    with patch(BENIVO_POST, return_value=_response(200, body)):
        result = benivo_client.find_user_by_email("fake-token", EMAIL)

    assert result["lookup_ok"] is True
    assert result["found"] is True
    assert result["benivo_user_id"] == 7
    assert result["benivo_assignment_id"] is None


# --- posting_service.post_single_candidate() ------------------------------------------------

@pytest.mark.parametrize("name", FAILED_LOOKUP_NAMES)
def test_failed_lookup_records_retryable_failure_without_create(name):
    with patch(BENIVO_POST, return_value=_failed_lookups()[name]) as mock_post, patch(BENIVO_PATCH) as mock_patch:
        result = posting.post_single_candidate("fake-token", _candidate(), REFDATA, EXECUTION_TIMESTAMP)

    assert result["outcome"] == "failed"
    assert posting._post_log_status_from_outcome(result["outcome"]) == "FAILED"
    assert result["error_message"].startswith("Duplicate check failed")
    assert EMAIL not in result["error_message"].lower()
    assert result["response_payload"] is None
    mock_post.assert_called_once()  # lookup only, create-user never called
    mock_patch.assert_not_called()


def test_lookup_timeout_records_failure_without_create():
    with patch(BENIVO_POST, side_effect=requests.Timeout("t")) as mock_post, patch(BENIVO_PATCH) as mock_patch:
        result = posting.post_single_candidate("fake-token", _candidate(), REFDATA, EXECUTION_TIMESTAMP)

    assert result["outcome"] == "failed"
    assert result["status_code"] is None
    assert "Timeout" in result["error_message"]
    mock_post.assert_called_once()
    mock_patch.assert_not_called()


def test_lookup_unexpected_exception_records_failure_without_create():
    with patch.object(benivo_client, "find_user_by_email", side_effect=RuntimeError("x")), \
         patch.object(benivo_client, "create_user") as create_user:
        result = posting.post_single_candidate("fake-token", _candidate(), REFDATA, EXECUTION_TIMESTAMP)

    assert result["outcome"] == "failed"
    create_user.assert_not_called()


def test_existing_user_is_already_exists_without_any_update():
    body = {"hasError": False, "data": {"user": {"email": EMAIL, "benivoId": 1}, "assignments": [{"assignmentId": 99}]}}
    with patch(BENIVO_POST, return_value=_response(200, body)) as mock_post, patch(BENIVO_PATCH) as mock_patch:
        result = posting.post_single_candidate("fake-token", _candidate(), REFDATA, EXECUTION_TIMESTAMP)

    assert result["outcome"] == "already_exists"
    assert posting._post_log_status_from_outcome(result["outcome"]) == "ALREADY_EXISTS"
    assert result["benivo_user_id"] == 1
    assert result["benivo_assignment_id"] == 99
    mock_post.assert_called_once()
    mock_patch.assert_not_called()


def test_confirmed_not_found_creates_user_and_patches_case():
    with patch(BENIVO_POST, side_effect=[_not_found(), _create_ok()]) as mock_post, \
         patch(BENIVO_PATCH, return_value=_response(204, content=b"")) as mock_patch:
        result = posting.post_single_candidate("fake-token", _candidate(), REFDATA, EXECUTION_TIMESTAMP)

    assert result["outcome"] == "success"
    assert result["benivo_assignment_id"] == 1010644
    assert mock_post.call_count == 2
    assert result["case_update"]["request_payload"]["data"]["homeLocation"] == {"country": "MN"}
    mock_patch.assert_called_once()


# --- posting_service.post_candidates() per-candidate isolation -------------------------------

def test_one_candidate_exception_does_not_stop_the_batch(monkeypatch):
    monkeypatch.setattr(benivo_client, "get_access_token", lambda: "fake-token")
    monkeypatch.setattr(benivo_client, "get_refdata", lambda token: REFDATA)
    candidates = [_candidate(application_eid=eid) for eid in ("A", "B", "C")]

    def fake_post(token, candidate, refdata, ts, **_kwargs):
        if candidate["application_eid"] == "B":
            raise requests.Timeout("create timed out")
        return {"outcome": "success"}

    monkeypatch.setattr(posting, "post_single_candidate", fake_post)

    results = posting.post_candidates(candidates, dry_run=False)

    assert [r["outcome"] for r in results] == ["success", "failed", "success"]
    assert results[1]["error_message"] == "Posting raised Timeout; retryable."
    assert posting.build_post_log_insert("run-1", candidates[1], results[1])["status"] == "FAILED"


def test_lookup_failure_for_one_candidate_does_not_block_the_next(monkeypatch):
    monkeypatch.setattr(benivo_client, "get_access_token", lambda: "fake-token")
    monkeypatch.setattr(benivo_client, "get_refdata", lambda token: REFDATA)
    responses = [_failed_lookups()["http_500"], _not_found(), _create_ok()]

    with patch(BENIVO_POST, side_effect=responses) as mock_post, \
         patch(BENIVO_PATCH, return_value=_response(204, content=b"")):
        results = posting.post_candidates([_candidate(application_eid="A"), _candidate(application_eid="B")], dry_run=False)

    assert [r["outcome"] for r in results] == ["failed", "success"]
    assert mock_post.call_count == 3

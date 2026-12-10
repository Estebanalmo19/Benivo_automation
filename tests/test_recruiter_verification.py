"""Recruiter read-back verification: a 204 PATCH is SUCCESS only if a Case GET shows exactly what was sent.

UAT 2026-11-24 (case 1013752) returned 204 for a Recruiter change Benivo
did not apply. All HTTP is mocked; nothing reaches Benivo.
"""

import datetime
from unittest.mock import MagicMock, patch

import pytest
import requests

from app.clients import benivo_client
from app.repositories import post_log_repository
from app.services import case_enrichment_service as enrichment
from app.services import enrichment_retry_service as retry
from app.services import posting_service as posting
from tests.test_enrichment_retry import FakePostLog

BENIVO_POST = "app.clients.benivo_client.requests.post"
BENIVO_PATCH = "app.clients.benivo_client.requests.patch"
BENIVO_GET = "app.clients.benivo_client.requests.get"
EXECUTION_TIMESTAMP = datetime.datetime(2026, 11, 24, tzinfo=datetime.timezone.utc)
CASE_ID = 1013932
REFDATA = {"offices": [{"id": "office-1", "officeName": "UAE, RAK (ARRISE Live)"}]}
SENT = {"name": "Automation Recruiter Canary", "email": "automation.recruiter.canary.20261124@example.com"}
SENT_ROLE = {"type": "Recruiter", **SENT}
OTHER_ROLE = {"type": "MobilityConsultant", "name": "***** *****", "email": "A6CE74C8-0C7F-4996-86C6-2BF9418D185C"}
ACTION = "UPDATE_CASE_RECRUITER"


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setenv("BENIVO_RECRUITER_SYNC_ENABLED", "true")
    monkeypatch.delenv("BENIVO_AGENCY_SYNC_ENABLED", raising=False)
    monkeypatch.delenv("BENIVO_ENRICHMENT_MAX_ATTEMPTS", raising=False)
    monkeypatch.setenv("BENIVO_ENRICHMENT_RETRY_SINCE", "2026-11-01T00:00:00Z")
    monkeypatch.setattr(benivo_client, "CASE_URL", "https://externalapi.uat.benivo.com/clients/v1/Case")


def test_get_case_without_configured_url_never_calls_http(monkeypatch):
    monkeypatch.setattr(benivo_client, "CASE_URL", None)

    with patch(BENIVO_GET) as mock_get:
        result = benivo_client.get_case("fake-token", CASE_ID)

    assert result["success"] is False
    mock_get.assert_not_called()


def _response(status_code, body=None):
    response = MagicMock(status_code=status_code, content=b"{}" if body is not None else b"")
    response.json.return_value = body if body is not None else {}
    return response


def _case(roles, wrapped=False):
    case = {"caseId": CASE_ID, "contactRoles": roles}
    return _response(200, {"data": case, "hasError": False} if wrapped else case)


def _candidate():
    return {
        "application_eid": "APP-V", "candidate_eid": "CAND-V", "email": "canary@example.com",
        "first_name": "Benivo", "last_name": "Integration Canary", "workplace": "UAE", "job_company": "ARRISE Live", "location": "United Arab Emirates, Ras Al-Khaimah", "is_vip": False,
        "start_date": datetime.date(2027, 2, 1), "home_country": "Serbia", "job_title": "Game Presenter",
        "assigned_recruiter_email": SENT["email"],
        "job_recruiters": [{"firstName": "Automation", "lastName": "Recruiter Canary", "userName": SENT["email"]}],
    }


def _post(read_back, recruiter_patch=None):
    """Full post_single_candidate: lookup + create (POST), UPDATE_CASE + Recruiter (PATCH), read-back (GET)."""
    lookup = _response(200, {"hasError": False, "data": {"user": None, "assignments": []}})
    create = _response(200, {"hasError": False, "data": [{"benivoId": 607480, "assignmentId": CASE_ID, "email": "canary@example.com"}]})
    get_kwargs = {"side_effect": read_back} if isinstance(read_back, (list, Exception)) else {"return_value": read_back}

    with patch(BENIVO_POST, side_effect=[lookup, create]), \
         patch(BENIVO_PATCH, side_effect=[_response(204), recruiter_patch or _response(204)]) as mock_patch, \
         patch(BENIVO_GET, **get_kwargs) as mock_get:
        result = posting.post_single_candidate("fake-token", _candidate(), REFDATA, EXECUTION_TIMESTAMP)

    update = next(u for u in result["enrichment_updates"] if u["action"] == ACTION)
    return result, update, mock_patch, mock_get


def _audit_rows(result):
    cursor = MagicMock()

    class FakeTransaction:
        def __enter__(self):
            return cursor

        def __exit__(self, *args):
            return False

    with patch("app.services.posting_service.transaction", return_value=FakeTransaction()):
        posting.record_post_result(_candidate(), result, run_id="run-1")

    inserts = [c.args[1] for c in cursor.execute.call_args_list if "INSERT INTO post_log" in c.args[0]]
    candidate_update = cursor.execute.call_args_list[-1].args[1]
    return {p[4]: p for p in inserts}, candidate_update


# ---------------------------------------------------------------------------
# Required cases
# ---------------------------------------------------------------------------

def test_204_with_matching_read_back_is_success():
    result, update, _, mock_get = _post(_case([OTHER_ROLE, SENT_ROLE]))

    assert update["success"] is True
    assert update["error_message"] is None
    assert update["status_code"] == 204
    assert update["response_payload"]["verification"] == {"read_back_http_status": 200, "verified": True}
    assert mock_get.call_args.args[0].endswith(f"/{CASE_ID}")
    rows, _ = _audit_rows(result)
    assert rows[ACTION][5] == "SUCCESS"


def test_204_with_different_recruiter_name_is_failed():
    # Exactly the UAT behaviour: 204, but Benivo still holds the previous name.
    result, update, _, _ = _post(_case([{**SENT_ROLE, "name": "Automation Recruiter Second"}]))

    assert update["success"] is False
    assert update["status_code"] == 204
    assert "verification mismatch" in update["error_message"] and "name" in update["error_message"]
    assert update["response_payload"]["verification"]["verified"] is False
    rows, _ = _audit_rows(result)
    assert rows[ACTION][5] == "FAILED"


def test_204_with_different_recruiter_email_is_failed():
    result, update, _, _ = _post(_case([{**SENT_ROLE, "email": "someone.else@example.com"}]))

    assert update["success"] is False
    assert "verification mismatch" in update["error_message"] and "email" in update["error_message"]
    assert "name" not in update["error_message"].split(":")[-1]


@pytest.mark.parametrize("roles", [[], [OTHER_ROLE], None])
def test_204_with_missing_recruiter_role_is_failed(roles):
    result, update, _, _ = _post(_case(roles))

    assert update["success"] is False
    assert "found 0" in update["error_message"]
    rows, _ = _audit_rows(result)
    assert rows[ACTION][5] == "FAILED"


@pytest.mark.parametrize(
    "read_back",
    [
        _response(500, {"hasError": True, "message": {"description": "server error"}}),
        _response(404, {"hasError": True, "message": {"description": "Case not found"}}),
        requests.Timeout("read timed out"),
    ],
)
def test_read_back_api_failure_is_failed_and_candidate_stays_posted(read_back):
    result, update, _, _ = _post(read_back)

    assert result["outcome"] == "success"  # create-user unaffected
    assert update["success"] is False
    assert update["error_message"]
    rows, candidate_update = _audit_rows(result)
    assert rows["CREATE_USER"][5] == "SUCCESS"
    assert rows[ACTION][5] == "FAILED"
    assert candidate_update[0] == "POSTED"


def test_verified_success_is_not_retried(monkeypatch):
    store = _store(monkeypatch)
    store.add(*("APP-V", ACTION, "SUCCESS"), run_id="run-1")

    with patch(BENIVO_PATCH) as mock_patch, patch(BENIVO_GET) as mock_get:
        summary = retry.retry_enrichment("run-2", dry_run=False)

    mock_patch.assert_not_called()
    mock_get.assert_not_called()
    assert summary["actions"][ACTION]["cohort"] == 0


def test_failed_verification_is_eligible_for_retry(monkeypatch):
    store = _store(monkeypatch)

    # Run 1: 204 but Benivo did not apply it -> FAILED.
    with patch(BENIVO_PATCH, return_value=_response(204)), patch(BENIVO_GET, return_value=_case([])):
        retry.retry_enrichment("run-1", dry_run=False)
    assert [r["status"] for r in store.rows_for("APP-V", ACTION)] == ["FAILED"]

    # Run 2: retried, and this time the read-back matches -> SUCCESS.
    with patch(BENIVO_PATCH, return_value=_response(204)) as mock_patch, patch(BENIVO_GET, return_value=_case([SENT_ROLE])):
        summary = retry.retry_enrichment("run-2", dry_run=False)
    mock_patch.assert_called_once()
    assert summary["actions"][ACTION]["succeeded"] == 1

    # Run 3: verified SUCCESS exists -> nothing sent.
    with patch(BENIVO_PATCH) as mock_patch:
        retry.retry_enrichment("run-3", dry_run=False)
    mock_patch.assert_not_called()
    assert [r["status"] for r in store.rows_for("APP-V", ACTION)] == ["FAILED", "SUCCESS"]


def _store(monkeypatch):
    store = FakePostLog()
    store.add_posted_case(
        application_eid="APP-V", case_id=CASE_ID,
        posted_at=datetime.datetime(2026, 11, 24, tzinfo=datetime.timezone.utc),
        assigned_recruiter_email=SENT["email"],
        job_recruiters=[{"firstName": "Automation", "lastName": "Recruiter Canary", "userName": SENT["email"]}],
    )
    monkeypatch.setattr(post_log_repository, "get_enrichment_retry_cohort", store.cohort)
    monkeypatch.setattr(post_log_repository, "record_post_log_row", store.record)
    monkeypatch.setattr(benivo_client, "get_access_token", lambda: "fake-token")
    return store


# ---------------------------------------------------------------------------
# Edges
# ---------------------------------------------------------------------------

def test_failed_patch_skips_read_back():
    _, update, _, mock_get = _post(_case([SENT_ROLE]), recruiter_patch=_response(400, {"hasError": True, "code": 4422}))

    assert update["success"] is False
    assert update["status_code"] == 400
    mock_get.assert_not_called()


def test_read_back_comparison_uses_builder_normalization():
    case = {"contactRoles": [{"type": "Recruiter", "name": "  Automation  Recruiter Canary ", "email": " AUTOMATION.Recruiter.Canary.20261124@Example.com "}]}
    assert enrichment.verify_recruiter_read_back(case, SENT) is None


def test_read_back_name_comparison_is_case_sensitive():
    case = {"contactRoles": [{"type": "Recruiter", "name": "automation recruiter canary", "email": SENT["email"]}]}
    assert "name" in enrichment.verify_recruiter_read_back(case, SENT)


def test_more_than_one_recruiter_role_is_a_mismatch():
    assert "found 2" in enrichment.verify_recruiter_read_back({"contactRoles": [SENT_ROLE, SENT_ROLE]}, SENT)


def test_mismatch_error_never_echoes_the_other_recruiters_values():
    error = enrichment.verify_recruiter_read_back({"contactRoles": [{"type": "Recruiter", "name": "Someone Else", "email": "x@y.com"}]}, SENT)
    assert "Someone Else" not in error and "x@y.com" not in error


@pytest.mark.parametrize("wrapped", [False, True])
def test_get_case_accepts_bare_or_data_wrapped_case(wrapped):
    with patch(BENIVO_GET, return_value=_case([SENT_ROLE], wrapped=wrapped)) as mock_get:
        result = benivo_client.get_case("fake-token", CASE_ID)

    assert result["success"] is True
    assert result["case"]["contactRoles"] == [SENT_ROLE]
    assert mock_get.call_args.args[0] == f"{benivo_client.CASE_URL.rstrip('/')}/{CASE_ID}"


def test_get_case_reports_non_json_body():
    response = MagicMock(status_code=502, content=b"<html>")
    response.json.side_effect = ValueError("no json")

    with patch(BENIVO_GET, return_value=response):
        result = benivo_client.get_case("fake-token", CASE_ID)

    assert result["success"] is False
    assert "not valid JSON" in result["error"]

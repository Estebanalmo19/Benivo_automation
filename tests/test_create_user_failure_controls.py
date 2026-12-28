"""Controlled phone-free retry, failure classification and repeated-permanent-failure suppression (2026-12 incident).

All phone numbers and emails are synthetic.
"""

import datetime
import json
from unittest.mock import MagicMock, patch

import pytest
import requests

from app import config
from app.clients import benivo_client
from app.services import posting_failure_service as pf
from app.services import posting_service as posting

BENIVO_POST = "app.clients.benivo_client.requests.post"
BENIVO_PATCH = "app.clients.benivo_client.requests.patch"
EMAIL = "jane@example.com"
EXECUTION_TIMESTAMP = datetime.datetime(2026, 12, 20, tzinfo=datetime.timezone.utc)
REFDATA = {"offices": [{"id": "office-1", "officeName": "Colombia (ARRISE Live)"}]}
VALID_SHAPE_PHONE = "+447700900123"  # passes the structural rule; Benivo (mocked) still rejects it
SYNTHETIC_EMAIL = "synthetic@example.com"


def _production_400(errors=None, **overrides):
    """The exact Create User HTTP 400 body shape observed in Production (2026-12), synthetic values."""
    row = {
        "benivoId": None,
        "assignmentId": None,
        "email": SYNTHETIC_EMAIL,
        "success": False,
        "errors": [{"type": "Invalid phone number", "message": " Invalid phone number"}] if errors is None else errors,
        "warnings": [],
    }
    row.update(overrides)
    return [row]


PHONE_ONLY_BODY = _production_400()


@pytest.fixture(autouse=True)
def _flags(monkeypatch):
    monkeypatch.setattr(config, "benivo_recruiter_sync_enabled", lambda: False)
    monkeypatch.setattr(config, "benivo_agency_sync_enabled", lambda: False)
    monkeypatch.setattr(config, "benivo_suppress_repeated_permanent_failures", lambda: True)


def _candidate(**overrides):
    candidate = {
        "application_eid": "APP-1",
        "email": EMAIL,
        "first_name": "Jane",
        "last_name": "Doe",
        "phone_number": VALID_SHAPE_PHONE,
        "workplace": "Colombia Live Casino", "job_company": "ARRISE Live", "location": "Colombia, Bogota",
        "start_date": datetime.date(2027, 1, 1),
        "is_vip": False,
        "job_title": "Game Presenter",
        "home_country": "Mongolia",
    }
    candidate.update(overrides)
    return candidate


def _response(status_code, body=None, content=b"{}"):
    response = MagicMock(status_code=status_code, content=content)
    response.json.return_value = body
    return response


def _not_found():
    return _response(200, {"hasError": False, "data": {"user": None, "assignments": []}})


def _found():
    return _response(200, {"hasError": False, "data": {"user": {"email": EMAIL, "benivoId": 5}, "assignments": [{"assignmentId": 77}]}})


def _create_ok():
    return _response(200, {"hasError": False, "data": [{"benivoId": 1, "assignmentId": 1010644, "email": EMAIL}]})


def _sent_create_payloads(mock_post):
    return [c.kwargs["json"][0] for c in mock_post.call_args_list if isinstance(c.kwargs.get("json"), list)]


# --- is_phone_only_rejection() -----------------------------------------------------------

def test_phone_only_rejection_detected_for_exact_production_shape():
    body = json.loads("""[
      {
        "benivoId": null,
        "assignmentId": null,
        "email": "synthetic@example.com",
        "success": false,
        "errors": [
          {
            "type": "Invalid phone number",
            "message": " Invalid phone number"
          }
        ],
        "warnings": []
      }
    ]""")
    assert body == PHONE_ONLY_BODY
    assert pf.is_phone_only_rejection(400, body) is True


@pytest.mark.parametrize(
    "body",
    [
        _production_400(errors=[{"type": "Invalid phone number", "message": "Invalid phone number."}]),
        _production_400(errors=[{"type": "Invalid phone number", "message": "Invalid phone number"}] * 2),
        _production_400(email="someone.else@example.org"),  # email is metadata, never error text
        _production_400(email=None),
    ],
)
def test_phone_only_rejection_detected_variants_of_production_shape(body):
    assert pf.is_phone_only_rejection(400, body) is True


@pytest.mark.parametrize(
    "status_code, body",
    [
        (422, PHONE_ONLY_BODY),  # not HTTP 400
        (500, PHONE_ONLY_BODY),
        (200, PHONE_ONLY_BODY),
        (None, PHONE_ONLY_BODY),
        # mixed errors
        (400, _production_400(errors=[
            {"type": "Invalid phone number", "message": " Invalid phone number"},
            {"type": "Invalid email", "message": "Invalid email"},
        ])),
        (400, _production_400(errors=[{"type": "Invalid office", "message": " Invalid phone number"}])),
        (400, _production_400(errors=[{"type": "Invalid phone number", "message": "Invalid office"}])),
        (400, _production_400(warnings=["Start date adjusted"])),
        (400, _production_400(errors=[{"type": "Invalid phone number", "message": "Invalid phone number", "detail": "x"}])),
        # ambiguous outcome: something may have been created / reported success
        (400, _production_400(benivoId=605372)),
        (400, _production_400(assignmentId=1010644)),
        (400, _production_400(success=True)),
        (400, _production_400(success=None)),
        # unexpected shapes
        (400, _production_400(errors=[])),
        (400, [{**PHONE_ONLY_BODY[0], "errors": None}]),
        (400, _production_400(errors=["Invalid phone number"])),  # errors not objects
        (400, PHONE_ONLY_BODY * 2),  # more than the one user we sent
        (400, []),
        (400, [None]),
        (400, {"hasError": True, "message": "Invalid phone number"}),  # dict body: not the confirmed shape
        (400, {"hasError": True, "errors": [{"type": "Invalid phone number", "message": "Invalid phone number"}]}),
        (400, "Invalid phone number"),
        (400, None),
    ],
)
def test_phone_only_rejection_not_detected(status_code, body):
    assert pf.is_phone_only_rejection(status_code, body) is False


# --- controlled phone-free retry ---------------------------------------------------------

def test_phone_only_400_retries_once_without_phone_after_fresh_duplicate_check():
    responses = [_not_found(), _response(400, PHONE_ONLY_BODY), _not_found(), _create_ok()]

    with patch(BENIVO_POST, side_effect=responses) as mock_post, patch(BENIVO_PATCH, return_value=_response(204, content=b"")):
        result = posting.post_single_candidate("fake-token", _candidate(), REFDATA, EXECUTION_TIMESTAMP)

    assert mock_post.call_count == 4  # lookup, create, lookup again, create without phone
    first, second = _sent_create_payloads(mock_post)
    assert first["phoneNumber"] == VALID_SHAPE_PHONE
    assert "phoneNumber" not in second
    assert {k: v for k, v in first.items() if k != "phoneNumber"} == second  # nothing else changed, no prefix invented

    assert result["outcome"] == "success"
    assert "phoneNumber" not in result["request_payload"]
    assert len(result["prior_attempts"]) == 1
    prior = result["prior_attempts"][0]
    assert prior["outcome"] == "failed"
    assert prior["status_code"] == 400
    assert prior["request_payload"]["phoneNumber"] == VALID_SHAPE_PHONE
    assert prior["response_payload"] == PHONE_ONLY_BODY


def test_phone_retry_failure_is_not_retried_again():
    other_400 = {"hasError": True, "message": "Invalid office"}
    responses = [_not_found(), _response(400, PHONE_ONLY_BODY), _not_found(), _response(400, other_400)]

    with patch(BENIVO_POST, side_effect=responses) as mock_post, patch(BENIVO_PATCH) as mock_patch:
        result = posting.post_single_candidate("fake-token", _candidate(), REFDATA, EXECUTION_TIMESTAMP)

    assert mock_post.call_count == 4
    assert result["outcome"] == "failed"
    assert result["status_code"] == 400
    assert result["response_payload"] == other_400
    assert len(result["prior_attempts"]) == 1
    mock_patch.assert_not_called()


def test_phone_retry_skipped_when_duplicate_recheck_fails():
    responses = [_not_found(), _response(400, PHONE_ONLY_BODY), _response(500, {"hasError": True, "message": "boom"})]

    with patch(BENIVO_POST, side_effect=responses) as mock_post:
        result = posting.post_single_candidate("fake-token", _candidate(), REFDATA, EXECUTION_TIMESTAMP)

    assert mock_post.call_count == 3  # no second create-user
    assert result["outcome"] == "failed"
    assert result["error_message"].startswith(pf.DUPLICATE_CHECK_FAILED_PREFIX)
    assert pf.classify_failure("CREATE_USER", result["error_message"], result["status_code"]).failure_class == pf.CLASS_RETRYABLE
    assert len(result["prior_attempts"]) == 1


def test_phone_retry_recheck_finding_user_is_already_exists_without_second_create():
    responses = [_not_found(), _response(400, PHONE_ONLY_BODY), _found()]

    with patch(BENIVO_POST, side_effect=responses) as mock_post:
        result = posting.post_single_candidate("fake-token", _candidate(), REFDATA, EXECUTION_TIMESTAMP)

    assert mock_post.call_count == 3
    assert result["outcome"] == "already_exists"
    assert result["benivo_user_id"] == 5


def test_phone_retry_exception_is_ambiguous_and_not_retried():
    responses = [_not_found(), _response(400, PHONE_ONLY_BODY), _not_found(), requests.Timeout("t")]

    with patch(BENIVO_POST, side_effect=responses) as mock_post:
        result = posting.post_single_candidate("fake-token", _candidate(), REFDATA, EXECUTION_TIMESTAMP)

    assert mock_post.call_count == 4
    assert result["outcome"] == "failed"
    assert pf.classify_failure("CREATE_USER", result["error_message"], None).failure_class == pf.CLASS_AMBIGUOUS
    assert len(result["prior_attempts"]) == 1


@pytest.mark.parametrize(
    "create_response",
    [
        _response(400, _production_400(errors=[{"type": "Invalid email", "message": "Invalid email"}])),
        _response(400, _production_400(errors=[
            {"type": "Invalid phone number", "message": " Invalid phone number"},
            {"type": "Invalid email", "message": "Invalid email"},
        ])),
        _response(400, _production_400(benivoId=605372)),
        _response(400, {"hasError": True, "message": "Invalid phone number"}),
        _response(500, PHONE_ONLY_BODY),
        _response(200, {"hasError": False, "data": []}),
    ],
)
def test_no_retry_for_other_or_ambiguous_create_failures(create_response):
    with patch(BENIVO_POST, side_effect=[_not_found(), create_response]) as mock_post:
        result = posting.post_single_candidate("fake-token", _candidate(), REFDATA, EXECUTION_TIMESTAMP)

    assert mock_post.call_count == 2
    assert result["outcome"] == "failed"
    assert result["prior_attempts"] == []


def test_no_retry_when_payload_had_no_phone():
    with patch(BENIVO_POST, side_effect=[_not_found(), _response(400, PHONE_ONLY_BODY)]) as mock_post:
        result = posting.post_single_candidate("fake-token", _candidate(phone_number=None), REFDATA, EXECUTION_TIMESTAMP)

    assert mock_post.call_count == 2
    assert result["outcome"] == "failed"


def test_create_user_transport_exception_is_not_retried_in_run():
    with patch(BENIVO_POST, side_effect=[_not_found(), requests.Timeout("t")]) as mock_post:
        with pytest.raises(requests.Timeout):
            posting.post_single_candidate("fake-token", _candidate(), REFDATA, EXECUTION_TIMESTAMP)

    assert mock_post.call_count == 2


def test_incident_shape_phone_is_omitted_before_sending():
    # Structural validation removes the 16-digit value up front, so no 400 occurs.
    with patch(BENIVO_POST, side_effect=[_not_found(), _create_ok()]) as mock_post, patch(BENIVO_PATCH, return_value=_response(204, content=b"")):
        result = posting.post_single_candidate(
            "fake-token", _candidate(phone_number="+973 1234567890123"), REFDATA, EXECUTION_TIMESTAMP
        )

    assert result["outcome"] == "success"
    assert "phoneNumber" not in _sent_create_payloads(mock_post)[0]


# --- record_post_result(): every attempt audited ------------------------------------------

def test_record_post_result_writes_prior_attempt_rows_before_final_row(monkeypatch):
    written = []
    monkeypatch.setattr(posting, "insert_post_log_row", lambda cur, row: written.append(row))
    monkeypatch.setattr(posting.candidate_repository, "update_candidate_after_posting", lambda cur, **kwargs: None)

    class _Tx:
        def __enter__(self):
            return object()

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(posting, "transaction", lambda: _Tx())

    responses = [_not_found(), _response(400, PHONE_ONLY_BODY), _not_found(), _create_ok()]
    with patch(BENIVO_POST, side_effect=responses), patch(BENIVO_PATCH, return_value=_response(204, content=b"")):
        result = posting.post_single_candidate("fake-token", _candidate(), REFDATA, EXECUTION_TIMESTAMP)

    posting.record_post_result(_candidate(), result, run_id="run-1")

    create_rows = [r for r in written if r["action"] == "CREATE_USER"]
    assert [r["status"] for r in create_rows] == ["FAILED", "SUCCESS"]
    assert create_rows[0]["http_status_code"] == 400
    assert create_rows[0]["response_payload"] == PHONE_ONLY_BODY
    assert create_rows[0]["request_payload"]["phoneNumber"] == VALID_SHAPE_PHONE
    assert "phoneNumber" not in create_rows[1]["request_payload"]


# --- classify_failure() ------------------------------------------------------------------

@pytest.mark.parametrize(
    "action, message, status, stage, failure_class",
    [
        ("CREATE_USER", json.dumps(PHONE_ONLY_BODY), 400, pf.STAGE_CREATE_USER, pf.CLASS_PERMANENT_VALIDATION),
        ("CREATE_USER", "{}", 422, pf.STAGE_CREATE_USER, pf.CLASS_PERMANENT_VALIDATION),
        ("CREATE_USER", "{}", 500, pf.STAGE_CREATE_USER, pf.CLASS_RETRYABLE),
        ("CREATE_USER", "{}", 401, pf.STAGE_CREATE_USER, pf.CLASS_RETRYABLE),
        ("CREATE_USER", "{}", 429, pf.STAGE_CREATE_USER, pf.CLASS_RETRYABLE),
        ("CREATE_USER", "{}", 409, pf.STAGE_CREATE_USER, pf.CLASS_RETRYABLE),
        ("CREATE_USER", "Create response did not include data.", 200, pf.STAGE_CREATE_USER, pf.CLASS_AMBIGUOUS),
        ("CREATE_USER", None, None, pf.STAGE_CREATE_USER, pf.CLASS_AMBIGUOUS),
        ("CREATE_USER", "Duplicate check failed, create-user not attempted: HTTP 400: x", 400, pf.STAGE_DUPLICATE_CHECK, pf.CLASS_RETRYABLE),
        ("CREATE_USER", "Posting raised Timeout; retryable.", None, pf.STAGE_UNEXPECTED_ERROR, pf.CLASS_AMBIGUOUS),
        ("CREATE_USER", "Could not resolve Benivo officeId for workplace='x'", None, pf.STAGE_PRE_VALIDATION, pf.CLASS_PRE_VALIDATION),
        ("CREATE_USER", "Payload invalid before sending to Benivo -- x", None, pf.STAGE_PRE_VALIDATION, pf.CLASS_PRE_VALIDATION),
        ("UPDATE_CASE", "{}", 400, pf.STAGE_ENRICHMENT, pf.CLASS_PERMANENT_VALIDATION),
        ("UPDATE_CASE_AGENCY", "boom", 500, pf.STAGE_ENRICHMENT, pf.CLASS_RETRYABLE),
    ],
)
def test_classify_failure(action, message, status, stage, failure_class):
    classification = pf.classify_failure(action, message, status)
    assert (classification.stage, classification.failure_class) == (stage, failure_class)
    assert classification.retry_policy


@pytest.mark.parametrize("status", [400, 422, 500, None])
@pytest.mark.parametrize(
    "action, expected_fragment",
    [
        ("UPDATE_CASE", "Not retried automatically"),
        ("UPDATE_CASE_RECRUITER", "enrichment retry step"),
        ("UPDATE_CASE_AGENCY", "enrichment retry step"),
        ("UPDATE_BOB_DATES", "HiBob reconciliation run"),
        ("UPDATE_BOB_EMPLOYEE_ID", "HiBob reconciliation run"),
        ("SOMETHING_NEW", "No automatic retry known"),
    ],
)
def test_enrichment_retry_policy_reflects_its_own_mechanism_never_create_user_suppression(action, expected_fragment, status):
    policy = pf.classify_failure(action, "boom", status).retry_policy
    assert expected_fragment in policy
    assert policy not in pf.RETRY_POLICY_TEXT.values()  # never the Create User wording


def test_create_user_retry_policy_unchanged():
    assert pf.classify_failure("CREATE_USER", "{}", 400).retry_policy == pf.RETRY_POLICY_TEXT[pf.CLASS_PERMANENT_VALIDATION]
    assert pf.classify_failure("CREATE_USER", "{}", 503).retry_policy == pf.RETRY_POLICY_TEXT[pf.CLASS_RETRYABLE]


@pytest.mark.parametrize(
    "status, message, http, evidence",
    [
        ("SUCCESS", None, 200, pf.EVIDENCE_CONFIRMED_SUCCESS),
        ("ALREADY_EXISTS", None, None, pf.EVIDENCE_LOOKUP_ONLY),
        ("FAILED", json.dumps(PHONE_ONLY_BODY), 400, pf.EVIDENCE_CONFIRMED_ERROR),
        ("FAILED", "{}", 503, pf.EVIDENCE_CONFIRMED_ERROR),
        ("FAILED", "Create response did not include data.", 200, pf.EVIDENCE_CONFIRMED_ERROR),
        ("FAILED", "Could not resolve Benivo officeId for workplace='x'", None, pf.EVIDENCE_NOT_SENT),
        ("FAILED", "Payload invalid before sending to Benivo -- x", None, pf.EVIDENCE_NOT_SENT),
        ("FAILED", "Duplicate check failed, create-user not attempted: HTTP 500: x", 500, pf.EVIDENCE_NOT_SENT),
        ("FAILED", "Posting raised Timeout; retryable.", None, pf.EVIDENCE_UNKNOWN),
        ("FAILED", "{}", None, pf.EVIDENCE_UNKNOWN),
    ],
)
def test_create_user_row_evidence(status, message, http, evidence):
    assert pf.create_user_row_evidence(status, message, http) == evidence


def test_lookup_failure_message_prefix_still_matches_classifier():
    # The literal text posting_service writes must keep classifying as DUPLICATE_CHECK.
    lookup = {"lookup_ok": False, "status_code": 500, "error": "HTTP 500: boom"}
    result = posting._duplicate_check_failed(_candidate(), {}, lookup, {})
    assert pf.classify_failure("CREATE_USER", result["error_message"], 500).stage == pf.STAGE_DUPLICATE_CHECK


def test_sanitize_error_message_redacts_email_and_phone_and_truncates():
    text = pf.sanitize_error_message(
        f'{{"message": "Invalid phone number +973 1234567890123 for {EMAIL}", "id": 123456789012}}' + "x" * 400
    )
    assert EMAIL not in text
    assert "1234567890123" not in text
    assert "123456789012" not in text
    assert "<email>" in text and "<number>" in text
    assert len(text) <= pf.SANITIZED_MAX_LENGTH
    assert pf.sanitize_error_message(None) is None


# --- should_suppress_attempt() -----------------------------------------------------------

def _payload(**overrides):
    payload = {"firstName": "Jane", "email": EMAIL, "officeId": "office-1", "startDateOfAssignment": "2027-01-01"}
    payload.update(overrides)
    return payload


def _row(status="FAILED", http=400, message='{"hasError": true}', payload=None):
    return {"status": status, "http_status_code": http, "error_message": message, "request_payload": payload}


def test_suppress_identical_payload_permanently_rejected():
    assert pf.should_suppress_attempt(_payload(), [_row(payload=_payload())]) is True


def test_no_suppression_when_payload_changed():
    assert pf.should_suppress_attempt(_payload(), [_row(payload=_payload(firstName="Janet"))]) is False


def test_no_suppression_without_history():
    assert pf.should_suppress_attempt(_payload(), None) is False
    assert pf.should_suppress_attempt(_payload(), []) is False


@pytest.mark.parametrize(
    "row",
    [
        _row(http=500),
        _row(http=None),
        _row(http=429),
        _row(http=400, message="Duplicate check failed, create-user not attempted: HTTP 400: x"),
        _row(http=None, message="Posting raised Timeout; retryable."),
        _row(http=None, message="Could not resolve Benivo officeId for workplace='x'"),
    ],
)
def test_transient_or_ambiguous_failures_are_never_suppressed(row):
    row["request_payload"] = _payload()
    assert pf.should_suppress_attempt(_payload(), [row]) is False


def test_no_suppression_when_latest_run_mixes_permanent_and_transient():
    rows = [_row(payload=_payload(phoneNumber=VALID_SHAPE_PHONE)), _row(http=503, payload=_payload())]
    assert pf.should_suppress_attempt(_payload(phoneNumber=VALID_SHAPE_PHONE), rows) is False


def test_phone_retry_chain_both_rejected_suppresses_the_phone_payload_next_run():
    rows = [_row(payload=_payload(phoneNumber=VALID_SHAPE_PHONE)), _row(payload=_payload())]
    assert pf.should_suppress_attempt(_payload(phoneNumber=VALID_SHAPE_PHONE), rows) is True


def test_suppression_compares_after_json_round_trip():
    stored = json.loads(json.dumps(_payload(startDateOfAssignment="2027-01-01")))
    assert pf.should_suppress_attempt(_payload(startDateOfAssignment=datetime.date(2027, 1, 1)), [_row(payload=stored)]) is True


def test_post_single_candidate_suppressed_makes_no_benivo_call():
    candidate = _candidate(phone_number=None)
    office = posting.resolve_office(candidate, REFDATA)
    payload = posting.build_benivo_payload(candidate, office, datetime.date(2027, 1, 1))

    with patch(BENIVO_POST) as mock_post:
        result = posting.post_single_candidate(
            "fake-token", candidate, REFDATA, EXECUTION_TIMESTAMP, latest_attempt_rows=[_row(payload=payload)]
        )

    assert result["outcome"] == "suppressed"
    mock_post.assert_not_called()


def test_post_single_candidate_attempts_when_suppression_disabled(monkeypatch):
    monkeypatch.setattr(config, "benivo_suppress_repeated_permanent_failures", lambda: False)
    candidate = _candidate(phone_number=None)
    office = posting.resolve_office(candidate, REFDATA)
    payload = posting.build_benivo_payload(candidate, office, datetime.date(2027, 1, 1))

    with patch(BENIVO_POST, side_effect=[_not_found(), _create_ok()]) as mock_post, patch(BENIVO_PATCH, return_value=_response(204, content=b"")):
        result = posting.post_single_candidate(
            "fake-token", candidate, REFDATA, EXECUTION_TIMESTAMP, latest_attempt_rows=[_row(payload=payload)]
        )

    assert result["outcome"] == "success"
    assert mock_post.call_count == 2


def test_post_candidates_passes_latest_attempts_and_fails_open(monkeypatch):
    monkeypatch.setattr(benivo_client, "get_access_token", lambda: "fake-token")
    monkeypatch.setattr(benivo_client, "get_refdata", lambda token: REFDATA)
    seen = {}

    def fake_post(token, candidate, refdata, ts, latest_attempt_rows=None):
        seen[candidate["application_eid"]] = latest_attempt_rows
        return {"outcome": "success"}

    monkeypatch.setattr(posting, "post_single_candidate", fake_post)
    monkeypatch.setattr(
        posting.post_log_repository, "get_latest_create_user_attempt_rows", lambda eids: {"A": [_row(payload=_payload())]}
    )
    posting.post_candidates([_candidate(application_eid="A"), _candidate(application_eid="B")], dry_run=False)
    assert seen == {"A": [_row(payload=_payload())], "B": None}

    def boom(eids):
        raise RuntimeError("db down")

    monkeypatch.setattr(posting.post_log_repository, "get_latest_create_user_attempt_rows", boom)
    seen.clear()
    posting.post_candidates([_candidate(application_eid="A")], dry_run=False)
    assert seen == {"A": None}


def test_main_does_not_record_suppressed_outcomes(monkeypatch):
    from app import main

    candidates = [_candidate(application_eid="A"), _candidate(application_eid="B")]
    recorded = []
    monkeypatch.setattr(main.posting_service, "is_dry_run", lambda: False)
    monkeypatch.setattr(main.posting_service, "_get_max_candidates", lambda: 5)
    monkeypatch.setattr(main.posting_service, "select_postable_candidates", lambda limit: candidates)
    monkeypatch.setattr(
        main.posting_service, "post_candidates", lambda c, dry_run: [{"outcome": "suppressed"}, {"outcome": "failed"}]
    )
    monkeypatch.setattr(main.posting_service, "record_post_result", lambda candidate, result, run_id: recorded.append(candidate["application_eid"]))

    main._select_and_post("run-1")

    assert recorded == ["B"]

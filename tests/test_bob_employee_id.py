"""HiBob Employee ID -> Benivo Case employeeId, inside the HiBob reconciliation step.

Independent of the date reconciliation: same identity/selection rules and
write gates, its own audit action (UPDATE_BOB_EMPLOYEE_ID) and a mandatory
GET read-back. Every external call is mocked; nothing here can reach
Benivo, HiBob or Postgres.
"""

from datetime import datetime, timezone
from unittest.mock import patch

import pytest

from app.models import bob_reconciliation as rc
from app.models.domain import SUCCESS
from app.repositories import hibob_repository
from app.services import bob_reconciliation_service as svc

GO_LIVE = datetime(2026, 11, 1, tzinfo=timezone.utc)
T0 = datetime(2026, 11, 2, 9, 0, tzinfo=timezone.utc)
RUN_ID = "run-emp"
CASE_ID = 1023912
HIBOB_PROFILE_ID = "4043119285638267401"  # internal HiBob id -- never sent
EMPLOYEE_ID = "57549"  # company Employee ID (work.employeeIdInCompany)
START = "2027-02-01"


def _case(eid="A", email="jane@x.com", case_id=CASE_ID):
    return {"application_eid": eid, "candidate_eid": f"C-{eid}", "email": email, "benivo_user_id": f"U-{eid}",
            "benivo_assignment_id": case_id, "case_created_at": T0}


def _row(employee_id=EMPLOYEE_ID, key=rc.BOB_MATCH_KEY_ROOT_EMAIL, start=START, lwd=None, hibob_id=HIBOB_PROFILE_ID, current=True):
    return {"match_key": key, "match_email": "jane@x.com", "hibob_root_id": hibob_id, "raw_work_startdate": start,
            "raw_employee_lastdayofwork": lwd, "raw_work_employeeidincompany": employee_id, "in_latest_extract": current}


def _create_row(start=START, eid="A"):
    return {"application_eid": eid, "action": "CREATE_USER", "status": SUCCESS, "posted_at": T0, "id": 1,
            "request_payload": {"email": "jane@x.com", "startDateOfAssignment": start}}


def _employee_row(employee_id=EMPLOYEE_ID, eid="A", status=SUCCESS, posted_at=T0, row_id=5):
    return {"application_eid": eid, "action": "UPDATE_BOB_EMPLOYEE_ID", "status": status, "posted_at": posted_at, "id": row_id,
            "request_payload": {"findBy": {"caseId": CASE_ID}, "data": {"employeeId": employee_id}}}


def _ok(status_code=204):
    return {"success": True, "status_code": status_code, "raw_response": {}, "error": None}


def _read(employee_id=None, success=True, **fields):
    if not success:
        return {"success": False, "status_code": 404, "case": None, "error": "HTTP 404: Case not found."}
    return {"success": True, "status_code": 200, "case": {"caseId": CASE_ID, "employeeId": employee_id, **fields}, "error": None}


class _Env:
    """Patches every boundary. reads: the successive get_case results; patches: the successive update_case results."""

    def __init__(self, rows, history=None, reads=None, patches=None, write_enabled=True, dry_run=False,
                 allowlist=frozenset({"ALL"}), audit_error=None):
        self.rows, self.history = rows, history if history is not None else [_create_row()]
        self.reads, self.patches_ = list(reads or []), list(patches or [])
        self.write_enabled, self.dry_run, self.allowlist, self.audit_error = write_enabled, dry_run, allowlist, audit_error
        self.audited = []

    def __enter__(self):
        self._patches = [
            patch.object(svc.config, "hibob_reconciliation_go_live_at", return_value=GO_LIVE),
            patch.object(svc.config, "hibob_reconciliation_write_enabled", return_value=self.write_enabled),
            patch.object(svc.config, "is_dry_run", return_value=self.dry_run),
            patch.object(svc.config, "hibob_reconciliation_write_application_eids", return_value=self.allowlist),
            patch.object(svc.reconciliation_repository, "get_reconciliation_cohort", return_value=[_case()]),
            patch.object(svc.reconciliation_repository, "get_successful_date_history", return_value={"A": self.history}),
            patch.object(svc.hibob_repository, "get_profiles_by_emails", return_value={"jane@x.com": self.rows}),
            patch.object(svc.benivo_client, "get_access_token", return_value="tok"),
            patch.object(svc.benivo_client, "update_case", side_effect=self._update_case),
            patch.object(svc.benivo_client, "get_case", side_effect=self._get_case),
            patch.object(svc.post_log_repository, "record_post_log_row", side_effect=self._audit),
            patch.object(svc.benivo_client, "create_user", side_effect=AssertionError("create_user must never be called")),
            patch("app.clients.benivo_client.requests.patch", side_effect=AssertionError("only via the mocked update_case")),
            patch("app.clients.benivo_client.requests.get", side_effect=AssertionError("only via the mocked get_case")),
        ]
        mocks = [p.start() for p in self._patches]
        self.token_mock, self.patch_mock, self.get_mock = mocks[7], mocks[8], mocks[9]
        return self

    def _update_case(self, token, payload):
        return self.patches_.pop(0) if self.patches_ else _ok()

    def _get_case(self, token, case_id):
        assert case_id == CASE_ID
        return self.reads.pop(0)

    def _audit(self, row):
        if self.audit_error:
            raise self.audit_error
        self.audited.append(row)

    def __exit__(self, *exc):
        for p in reversed(self._patches):
            p.stop()
        return False

    def run(self):
        return svc.reconcile_bob_dates(RUN_ID).results[0]

    def patch_bodies(self):
        return [c.args[1] for c in self.patch_mock.call_args_list]


# ---------------------------------------------------------------------------
# Source column and pure helpers
# ---------------------------------------------------------------------------

def test_hibob_query_selects_company_employee_id_on_both_keys():
    sql = hibob_repository.PROFILES_BY_EMAIL_SQL
    assert sql.count("e.raw_work_employeeidincompany") == 2


@pytest.mark.parametrize("value, expected", [("57549", "57549"), (" 00123 ", "00123"), ("A-0042", "A-0042"),
                                             (None, None), ("", None), ("   ", None), (57549, None)])
def test_normalize_employee_id_is_text_preserving_leading_zeros(value, expected):
    assert svc.normalize_employee_id(value) == expected


def test_employee_id_payload_carries_only_employee_id():
    assert svc.build_employee_id_patch_payload(str(CASE_ID), "00123") == {"findBy": {"caseId": CASE_ID}, "data": {"employeeId": "00123"}}


@pytest.mark.parametrize("case_id, employee_id", [(CASE_ID, None), (CASE_ID, ""), (CASE_ID, "  "), (None, "1"), ("abc", "1")])
def test_employee_id_payload_never_null_or_empty(case_id, employee_id):
    with pytest.raises(ValueError):
        svc.build_employee_id_patch_payload(case_id, employee_id)


def test_last_sent_employee_id_reads_only_successful_employee_id_rows():
    history = [_create_row(), _employee_row("111", status="FAILED", row_id=2), _employee_row("222", row_id=3)]
    assert svc.last_sent_employee_id(history) == "222"
    assert svc.last_sent_employee_id([_create_row()]) is None


def test_date_replay_ignores_employee_id_rows():
    with_employee = svc.reconstruct_last_sent_state([_create_row(), _employee_row()])
    without = svc.reconstruct_last_sent_state([_create_row()])
    assert (with_employee.start_date, with_employee.end_date, with_employee.source_action) == (
        without.start_date, without.end_date, without.source_action)


# ---------------------------------------------------------------------------
# Identity: root and private email; internal id vs company Employee ID
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("key", [rc.BOB_MATCH_KEY_ROOT_EMAIL, rc.BOB_MATCH_KEY_PRIVATE_EMAIL])
def test_employee_id_synced_for_root_and_private_email_match(key):
    with _Env([_row(key=key)], reads=[_read(None), _read(EMPLOYEE_ID)]) as env:
        result = env.run()

    assert result.bob_match_key == key
    assert result.employee_id_write_status == rc.WRITE_SUCCESS
    assert env.patch_bodies() == [{"findBy": {"caseId": CASE_ID}, "data": {"employeeId": EMPLOYEE_ID}}]


def test_company_employee_id_is_sent_never_internal_hibob_profile_id():
    with _Env([_row()], reads=[_read(None), _read(EMPLOYEE_ID)]) as env:
        result = env.run()

    assert result.selected_hibob_id == HIBOB_PROFILE_ID  # still reported for diagnostics
    assert result.bob_employee_id == EMPLOYEE_ID
    sent = str(env.patch_bodies()) + str(env.audited)
    assert HIBOB_PROFILE_ID not in sent


def test_ambiguous_identity_never_evaluates_employee_id():
    rows = [_row(hibob_id="1"), _row(hibob_id="2")]

    with _Env(rows) as env:
        result = env.run()

    assert result.result == rc.MATCH_AMBIGUOUS
    assert result.employee_id_result == rc.EMPLOYEE_ID_NOT_EVALUATED
    assert result.employee_id_write_status == rc.WRITE_BLOCKED
    env.token_mock.assert_not_called()
    env.get_mock.assert_not_called()


# ---------------------------------------------------------------------------
# Core behavior
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("missing", [None, "", "   "])
def test_missing_employee_id_is_skipped_without_any_benivo_call(missing):
    with _Env([_row(employee_id=missing)]) as env:
        result = env.run()

    assert result.employee_id_result == rc.EMPLOYEE_ID_MISSING_IN_BOB
    assert result.employee_id_write_status == rc.WRITE_NOT_REQUIRED
    assert result.result == rc.NO_CHANGE  # dates unaffected
    env.token_mock.assert_not_called()
    env.get_mock.assert_not_called()
    env.patch_mock.assert_not_called()
    assert env.audited == []


def test_employee_id_synced_when_dates_unchanged_and_verified_by_read_back():
    with _Env([_row(employee_id="00123")], reads=[_read(None), _read("00123")]) as env:
        result = env.run()

    assert result.result == rc.NO_CHANGE and result.write_status == rc.WRITE_NOT_REQUIRED  # no date PATCH
    assert result.employee_id_result == rc.EMPLOYEE_ID_UPDATE_REQUIRED
    assert result.employee_id_write_status == rc.WRITE_SUCCESS
    assert result.employee_id_write_attempted is True and result.employee_id_http_status_code == 204
    assert env.patch_bodies() == [{"findBy": {"caseId": CASE_ID}, "data": {"employeeId": "00123"}}]  # leading zeros kept
    assert env.get_mock.call_count == 2  # pre-check + read-back
    [audit] = env.audited
    assert audit["action"] == "UPDATE_BOB_EMPLOYEE_ID" and audit["status"] == "SUCCESS"
    assert audit["request_payload"]["data"] == {"employeeId": "00123"}
    assert audit["response_payload"]["verification"] == {"read_back_http_status": 200, "verified": True}


def test_dates_and_employee_id_are_separate_patches():
    rows = [_row(start="2027-03-01")]

    with _Env(rows, reads=[_read(None), _read(EMPLOYEE_ID)]) as env:
        result = env.run()

    assert result.result == rc.START_UPDATE_REQUIRED and result.write_status == rc.WRITE_SUCCESS
    assert result.employee_id_write_status == rc.WRITE_SUCCESS
    assert env.patch_bodies() == [
        {"findBy": {"caseId": CASE_ID}, "data": {"startDateOfAssignment": "2027-03-01"}},
        {"findBy": {"caseId": CASE_ID}, "data": {"employeeId": EMPLOYEE_ID}},
    ]
    assert [a["action"] for a in env.audited] == ["UPDATE_BOB_DATES", "UPDATE_BOB_EMPLOYEE_ID"]


def test_employee_id_still_evaluated_when_date_state_is_invalid():
    history = [{**_create_row(), "request_payload": {"startDateOfAssignment": "not-a-date"}}]

    with _Env([_row()], history=history, reads=[_read(None), _read(EMPLOYEE_ID)]) as env:
        result = env.run()

    assert result.result == rc.LAST_SENT_STATE_INVALID and result.write_status == rc.WRITE_BLOCKED
    assert result.employee_id_write_status == rc.WRITE_SUCCESS


def test_existing_conflicting_benivo_employee_id_is_preserved_and_reported(caplog):
    with _Env([_row()], reads=[_read("99999")]) as env:
        result = env.run()

    assert result.employee_id_result == rc.EMPLOYEE_ID_CONFLICT
    assert result.employee_id_write_status == rc.WRITE_BLOCKED
    assert result.benivo_employee_id == "99999" and result.bob_employee_id == EMPLOYEE_ID
    assert "not overwritten" in result.employee_id_error
    env.patch_mock.assert_not_called()
    assert env.audited == []
    assert any("CONFLICT" in r.message for r in caplog.records)


def test_benivo_already_holding_the_value_is_not_patched():
    with _Env([_row()], reads=[_read(f" {EMPLOYEE_ID} ")]) as env:
        result = env.run()

    assert result.employee_id_result == rc.EMPLOYEE_ID_ALREADY_IN_BENIVO
    assert result.employee_id_write_status == rc.WRITE_NOT_REQUIRED
    env.patch_mock.assert_not_called()
    assert env.audited == []


@pytest.mark.parametrize("read_back", [_read(None), _read("57548"), _read(success=False)])
def test_failed_verification_is_audited_as_failed(read_back):
    with _Env([_row()], reads=[_read(None), read_back]) as env:
        result = env.run()

    assert result.employee_id_write_status == rc.WRITE_FAILED
    assert ("verification mismatch" in result.employee_id_error) or ("read-back failed" in result.employee_id_error)
    [audit] = env.audited
    assert audit["action"] == "UPDATE_BOB_EMPLOYEE_ID" and audit["status"] == "FAILED"
    assert audit["http_status_code"] == 204


def test_patch_rejected_is_audited_as_failed():
    failure = {"success": False, "status_code": 400, "raw_response": {"hasError": True}, "error": "bad"}

    with _Env([_row()], reads=[_read(None)], patches=[failure]) as env:
        result = env.run()

    assert result.employee_id_write_status == rc.WRITE_FAILED and result.employee_id_http_status_code == 400
    assert env.get_mock.call_count == 1  # no read-back after a rejected PATCH
    assert [a["status"] for a in env.audited] == ["FAILED"]


def test_read_failure_before_patch_sends_nothing_and_writes_no_audit():
    with _Env([_row()], reads=[_read(success=False)]) as env:
        result = env.run()

    assert result.employee_id_write_status == rc.WRITE_FAILED
    assert "nothing sent" in result.employee_id_error
    assert result.employee_id_write_attempted is False
    env.patch_mock.assert_not_called()
    assert env.audited == []


def test_audit_failure_after_verified_patch_is_audit_failed():
    with _Env([_row()], reads=[_read(None), _read(EMPLOYEE_ID)], audit_error=RuntimeError("db down")) as env:
        result = env.run()

    assert result.employee_id_write_status == rc.WRITE_AUDIT_FAILED


# ---------------------------------------------------------------------------
# Idempotency
# ---------------------------------------------------------------------------

def test_repeated_run_after_success_makes_no_benivo_call():
    history = [_create_row(), _employee_row(EMPLOYEE_ID)]

    with _Env([_row()], history=history) as env:
        result = env.run()

    assert result.employee_id_result == rc.EMPLOYEE_ID_ALREADY_SENT
    assert result.employee_id_write_status == rc.WRITE_NOT_REQUIRED
    env.token_mock.assert_not_called()
    env.get_mock.assert_not_called()
    env.patch_mock.assert_not_called()
    assert env.audited == []


def test_hibob_value_changed_after_success_is_reported_not_resent():
    history = [_create_row(), _employee_row("57549")]

    with _Env([_row(employee_id="60000")], history=history) as env:
        result = env.run()

    assert result.employee_id_result == rc.EMPLOYEE_ID_CONFLICT
    assert result.employee_id_write_status == rc.WRITE_BLOCKED
    env.get_mock.assert_not_called()
    env.patch_mock.assert_not_called()


def test_failed_attempt_is_retried_on_next_run():
    history = [_create_row(), _employee_row(status="FAILED")]

    with _Env([_row()], history=history, reads=[_read(None), _read(EMPLOYEE_ID)]) as env:
        result = env.run()

    assert result.employee_id_write_status == rc.WRITE_SUCCESS


# ---------------------------------------------------------------------------
# Write gates
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("write_enabled, dry_run, expected", [(False, False, rc.WRITE_DISABLED), (True, True, rc.WRITE_DRY_RUN)])
def test_closed_write_gate_makes_no_benivo_call(write_enabled, dry_run, expected):
    with _Env([_row()], write_enabled=write_enabled, dry_run=dry_run) as env:
        result = env.run()

    assert result.employee_id_result == rc.EMPLOYEE_ID_UPDATE_REQUIRED
    assert result.employee_id_write_status == expected
    env.token_mock.assert_not_called()
    env.get_mock.assert_not_called()
    env.patch_mock.assert_not_called()
    assert env.audited == []


def test_not_allowlisted_case_is_never_written():
    with _Env([_row()], allowlist=frozenset({"OTHER"})) as env:
        result = env.run()

    assert result.employee_id_write_status == rc.WRITE_NOT_ALLOWLISTED
    env.get_mock.assert_not_called()
    env.patch_mock.assert_not_called()


def test_summary_counts_employee_id_outcomes():
    with _Env([_row()], reads=[_read(None), _read(EMPLOYEE_ID)]) as env:
        run = svc.reconcile_bob_dates(RUN_ID)

    summary = svc.summarize_run(run)
    assert summary["employee_id_update_required"] == 1
    assert summary["employee_id_writes_attempted"] == 1 and summary["employee_id_writes_succeeded"] == 1
    assert summary["employee_id_conflict"] == 0 and summary["employee_id_missing_in_bob"] == 0

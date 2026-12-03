"""Enrichment retry (enrichment_retry_service): idempotent per case/action, never re-creates users.

post_log is simulated by an in-memory store whose cohort function mirrors
post_log_repository.get_enrichment_retry_cohort()'s rules; the real SQL is
asserted structurally at the bottom. All Benivo HTTP is mocked.
"""

import datetime
from unittest.mock import MagicMock, patch

import pytest

from app import main
from app.clients import benivo_client
from app.repositories import post_log_repository
from app.services import enrichment_retry_service as retry

BENIVO_POST = "app.clients.benivo_client.requests.post"
BENIVO_PATCH = "app.clients.benivo_client.requests.patch"
SINCE = datetime.datetime(2026, 12, 1, tzinfo=datetime.timezone.utc)
CASE_ID = 1013752
RECRUITER = "UPDATE_CASE_RECRUITER"
AGENCY = "UPDATE_CASE_AGENCY"


def _case_get_response(roles, status_code=200, agency="Randstad Romania"):
    response = MagicMock(status_code=status_code, content=b"{}")
    response.json.return_value = {"caseId": 1, "contactRoles": roles, "recruitmentAgency": agency}
    return response


MATCHING_RECRUITER_ROLE = {"type": "Recruiter", "name": "Mapping RecruiterTest", "email": "mapping.recruiter.test@example.com"}


@pytest.fixture(autouse=True)
def recruiter_read_back(monkeypatch):
    """Default Case GET: read-back holds exactly the Recruiter and Agency these tests send. No test reaches the network."""
    mock_get = MagicMock(return_value=_case_get_response([MATCHING_RECRUITER_ROLE]))
    monkeypatch.setattr("app.clients.benivo_client.requests.get", mock_get)
    monkeypatch.setattr(benivo_client, "CASE_URL", "https://externalapi.uat.benivo.com/clients/v1/Case")
    return mock_get


class FakePostLog:
    """In-memory benivo.post_log + candidates join, same selection rules as the SQL."""

    def __init__(self):
        self.rows = []
        self.candidates = {}

    def add_posted_case(self, application_eid="APP-1", case_id=CASE_ID, posted_at=SINCE, create_status="SUCCESS", **candidate):
        self.rows.append({"application_eid": application_eid, "action": "CREATE_USER", "status": create_status,
                          "benivo_assignment_id": case_id, "posted_at": posted_at, "run_id": "run-0"})
        self.candidates[application_eid] = {
            "candidate_eid": "CAND-1", "email": "jane@example.com", "is_vip": False, "agency_name": None,
            "assigned_recruiter_email": "mapping.recruiter.test@example.com",
            "job_recruiters": [{"firstName": "Mapping", "lastName": "RecruiterTest", "userName": "mapping.recruiter.test@example.com"}],
            **candidate,
        }

    def add(self, application_eid, action, status, run_id="run-0"):
        self.rows.append({"application_eid": application_eid, "action": action, "status": status, "run_id": run_id})

    def rows_for(self, application_eid, action):
        return [r for r in self.rows if r["application_eid"] == application_eid and r["action"] == action]

    def cohort(self, action, since, run_id, max_attempts):
        result = []
        for cu in self.rows:
            if cu["action"] != "CREATE_USER" or cu["status"] != "SUCCESS" or cu["benivo_assignment_id"] is None or cu["posted_at"] < since:
                continue
            existing = self.rows_for(cu["application_eid"], action)
            failed = sum(1 for r in existing if r["status"] == "FAILED")
            if any(r["status"] == "SUCCESS" for r in existing) or any(r["run_id"] == run_id for r in existing) or failed >= max_attempts:
                continue
            result.append({"application_eid": cu["application_eid"], "case_id": cu["benivo_assignment_id"],
                           "failed_attempts": failed, **self.candidates[cu["application_eid"]]})
        return result

    def record(self, row):
        self.add(row["application_eid"], row["action"], row["status"], row["run_id"])


@pytest.fixture
def store(monkeypatch):
    fake = FakePostLog()
    monkeypatch.setattr(post_log_repository, "get_enrichment_retry_cohort", fake.cohort)
    monkeypatch.setattr(post_log_repository, "record_post_log_row", fake.record)
    monkeypatch.setattr(benivo_client, "get_access_token", lambda: "fake-token")
    return fake


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in ("BENIVO_RECRUITER_SYNC_ENABLED", "BENIVO_AGENCY_SYNC_ENABLED", "BENIVO_ENRICHMENT_RETRY_SINCE",
                 "BENIVO_ENRICHMENT_MAX_ATTEMPTS"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def recruiter_on(monkeypatch):
    monkeypatch.setenv("BENIVO_RECRUITER_SYNC_ENABLED", "true")
    monkeypatch.setenv("BENIVO_ENRICHMENT_RETRY_SINCE", "2026-12-01T00:00:00Z")


@pytest.fixture
def agency_on(monkeypatch):
    monkeypatch.setenv("BENIVO_AGENCY_SYNC_ENABLED", "true")
    monkeypatch.setenv("BENIVO_ENRICHMENT_RETRY_SINCE", "2026-12-01T00:00:00Z")


def _ok(status_code=200):
    response = MagicMock(status_code=status_code, content=b"{}")
    response.json.return_value = {"hasError": False}
    return response


def _fail(status_code=500):
    response = MagicMock(status_code=status_code, content=b"{}")
    response.json.return_value = {"hasError": True, "message": "boom"}
    return response


def _run(run_id, dry_run=False, post=None, patch_=None):
    with patch(BENIVO_POST, side_effect=post) as mock_post, patch(BENIVO_PATCH, side_effect=patch_) as mock_patch, \
         patch("app.repositories.candidate_repository.update_candidate_after_posting") as mock_status:
        summary = retry.retry_enrichment(run_id, dry_run)
    return summary, mock_post, mock_patch, mock_status


# ---------------------------------------------------------------------------
# 1-2. A previously FAILED enrichment is retried on a later run
# ---------------------------------------------------------------------------

def test_1_failed_recruiter_is_retried_on_a_later_run(store, recruiter_on):
    store.add_posted_case()
    store.add("APP-1", RECRUITER, "FAILED", run_id="run-1")

    summary, mock_post, mock_patch, _ = _run("run-2", patch_=[_ok(204)])

    assert summary["actions"][RECRUITER]["succeeded"] == 1
    mock_patch.assert_called_once()
    assert mock_patch.call_args.kwargs["json"] == {
        "findBy": {"caseId": CASE_ID},
        "data": {"contactRolesByType": {"Recruiter": {"name": "Mapping RecruiterTest", "email": "mapping.recruiter.test@example.com"}}},
    }
    mock_post.assert_not_called()
    assert [r["status"] for r in store.rows_for("APP-1", RECRUITER)] == ["FAILED", "SUCCESS"]


def test_2_failed_agency_is_retried_on_a_later_run(store, agency_on):
    store.add_posted_case(agency_name="Randstad Romania")
    store.add("APP-1", AGENCY, "FAILED", run_id="run-1")

    summary, mock_post, mock_patch, _ = _run("run-2", patch_=[_ok(204)])

    assert summary["actions"][AGENCY]["succeeded"] == 1
    mock_patch.assert_called_once()
    assert mock_patch.call_args.kwargs["json"] == {"findBy": {"caseId": CASE_ID}, "data": {"recruitmentAgency": "Randstad Romania"}}
    mock_post.assert_not_called()
    assert [r["status"] for r in store.rows_for("APP-1", AGENCY)] == ["FAILED", "SUCCESS"]


def test_agency_mismatched_read_back_is_failed_and_retried_later(store, agency_on, recruiter_read_back):
    store.add_posted_case(agency_name="Randstad Romania")
    recruiter_read_back.return_value = _case_get_response([MATCHING_RECRUITER_ROLE], agency=None)

    first, _, _, _ = _run("run-2", patch_=[_ok(204)])  # 204, but Benivo did not store it

    recruiter_read_back.return_value = _case_get_response([MATCHING_RECRUITER_ROLE])
    second, _, mock_patch, _ = _run("run-3", patch_=[_ok(204)])

    assert first["actions"][AGENCY]["failed"] == 1
    assert second["actions"][AGENCY]["succeeded"] == 1
    mock_patch.assert_called_once()
    assert [r["status"] for r in store.rows_for("APP-1", AGENCY)] == ["FAILED", "SUCCESS"]


def test_recruiter_assigned_later_in_jobvite_is_sent_by_retry(store, recruiter_on):
    # pZBeHzwz / pYoc8zwK: no assigned recruiter at posting time -> skipped
    # with no audit row (no attempt consumed). Once the sync refreshes the
    # Jobvite customField, the retry cohort sends it.
    store.add_posted_case(assigned_recruiter_email=None)

    first, _, first_patch, _ = _run("run-2")
    store.candidates["APP-1"]["assigned_recruiter_email"] = "mapping.recruiter.test@example.com"
    second, _, second_patch, _ = _run("run-3", patch_=[_ok(204)])

    assert first["actions"][RECRUITER]["skipped_no_source"] == 1
    first_patch.assert_not_called()
    assert second["actions"][RECRUITER]["succeeded"] == 1
    second_patch.assert_called_once()
    assert [r["status"] for r in store.rows_for("APP-1", RECRUITER)] == ["SUCCESS"]


def test_missing_enrichment_row_is_sent_and_a_failed_retry_stays_retryable(store, recruiter_on):
    store.add_posted_case()  # e.g. posted while the flag was still off

    _run("run-2", patch_=[_fail()])
    summary, _, mock_patch, _ = _run("run-3", patch_=[_ok()])

    mock_patch.assert_called_once()
    assert summary["actions"][RECRUITER]["succeeded"] == 1
    assert [r["status"] for r in store.rows_for("APP-1", RECRUITER)] == ["FAILED", "SUCCESS"]


# ---------------------------------------------------------------------------
# 3-4. A SUCCESS is never repeated
# ---------------------------------------------------------------------------

def test_3_successful_recruiter_is_never_repeated(store, recruiter_on):
    store.add_posted_case()
    store.add("APP-1", RECRUITER, "SUCCESS", run_id="run-1")

    for run_id in ("run-2", "run-3"):
        summary, mock_post, mock_patch, _ = _run(run_id)
        mock_patch.assert_not_called()
        mock_post.assert_not_called()
        assert summary["actions"][RECRUITER]["cohort"] == 0

    assert len(store.rows_for("APP-1", RECRUITER)) == 1


def test_4_successful_agency_is_never_repeated(store, agency_on):
    store.add_posted_case(agency_name="Randstad Romania")
    store.add("APP-1", AGENCY, "FAILED", run_id="run-1")
    store.add("APP-1", AGENCY, "SUCCESS", run_id="run-2")

    summary, mock_post, _, _ = _run("run-3")

    mock_post.assert_not_called()
    assert summary["actions"][AGENCY]["cohort"] == 0


def test_retry_success_then_next_run_sends_nothing(store, recruiter_on, agency_on):
    store.add_posted_case(agency_name="Randstad Romania")
    _run("run-2", patch_=[_ok(), _ok()])

    summary, mock_post, mock_patch, _ = _run("run-3")

    mock_post.assert_not_called()
    mock_patch.assert_not_called()
    assert summary["actions"][RECRUITER]["cohort"] == 0 and summary["actions"][AGENCY]["cohort"] == 0


# ---------------------------------------------------------------------------
# 5. CREATE_USER is never repeated; POSTED status never touched
# ---------------------------------------------------------------------------

def test_5_retry_never_calls_create_user_lookup_or_changes_candidate_status(store, recruiter_on, agency_on, monkeypatch):
    store.add_posted_case(agency_name="Randstad Romania")
    store.add("APP-1", RECRUITER, "FAILED", run_id="run-1")
    store.add("APP-1", AGENCY, "FAILED", run_id="run-1")
    create_user = MagicMock()
    lookup = MagicMock()
    monkeypatch.setattr(benivo_client, "create_user", create_user)
    monkeypatch.setattr(benivo_client, "find_user_by_email", lookup)

    _, mock_post, mock_patch, mock_status = _run("run-2", patch_=[_ok(), _ok()])

    create_user.assert_not_called()
    lookup.assert_not_called()
    mock_status.assert_not_called()
    mock_post.assert_not_called()  # Recruiter and Agency are both Case PATCHes now
    assert mock_patch.call_count == 2
    assert len(store.rows_for("APP-1", "CREATE_USER")) == 1


def test_already_exists_cases_are_never_enriched(store, recruiter_on):
    store.add_posted_case(create_status="ALREADY_EXISTS")

    summary, _, mock_patch, _ = _run("run-2")

    mock_patch.assert_not_called()
    assert summary["actions"][RECRUITER]["cohort"] == 0


# ---------------------------------------------------------------------------
# 6. Flags off / boundary unset -> existing behavior, nothing touched
# ---------------------------------------------------------------------------

def test_6_flags_off_retry_is_disabled_and_touches_nothing(monkeypatch):
    monkeypatch.setenv("BENIVO_ENRICHMENT_RETRY_SINCE", "2026-12-01T00:00:00Z")
    cohort = MagicMock()
    monkeypatch.setattr(post_log_repository, "get_enrichment_retry_cohort", cohort)

    summary, mock_post, mock_patch, _ = _run("run-2")

    assert summary["status"] == retry.STATUS_DISABLED
    cohort.assert_not_called()
    mock_post.assert_not_called()
    mock_patch.assert_not_called()


def test_6_flag_on_without_boundary_is_disabled(monkeypatch):
    monkeypatch.setenv("BENIVO_RECRUITER_SYNC_ENABLED", "true")
    cohort = MagicMock()
    monkeypatch.setattr(post_log_repository, "get_enrichment_retry_cohort", cohort)

    summary, _, mock_patch, _ = _run("run-2")

    assert summary["status"] == retry.STATUS_DISABLED
    assert "BENIVO_ENRICHMENT_RETRY_SINCE" in summary["reason"]
    cohort.assert_not_called()
    mock_patch.assert_not_called()


def test_only_the_enabled_action_is_retried(store, recruiter_on):
    store.add_posted_case(agency_name="Randstad Romania")

    summary, mock_post, mock_patch, _ = _run("run-2", patch_=[_ok()])

    assert set(summary["actions"]) == {RECRUITER}
    mock_patch.assert_called_once()
    mock_post.assert_not_called()


def test_6_main_post_with_defaults_runs_disabled_step_and_still_reports(monkeypatch):
    for name in ("BENIVO_RECRUITER_SYNC_ENABLED", "BENIVO_AGENCY_SYNC_ENABLED"):
        monkeypatch.delenv(name, raising=False)
    args = main.build_parser().parse_args(["post"])

    with patch("app.main.posting_service.is_dry_run", return_value=False), \
         patch("app.main.posting_service._get_max_candidates", return_value=1), \
         patch("app.main.posting_service.select_postable_candidates", return_value=[]), \
         patch("app.main.posting_service.post_candidates", return_value=[]), \
         patch("app.repositories.post_log_repository.get_enrichment_retry_cohort") as cohort, \
         patch("app.main.reporting_service.generate_reports", return_value=("report.xlsx", {})) as mock_report, \
         patch("app.main.report_delivery_service.deliver_report"):
        assert main.cmd_post(args) == 0

    cohort.assert_not_called()
    mock_report.assert_called_once()


def test_main_retry_step_failure_never_blocks_report(monkeypatch):
    args = main.build_parser().parse_args(["post"])

    with patch("app.main.posting_service.is_dry_run", return_value=False), \
         patch("app.main.posting_service._get_max_candidates", return_value=1), \
         patch("app.main.posting_service.select_postable_candidates", return_value=[]), \
         patch("app.main.posting_service.post_candidates", return_value=[]), \
         patch("app.main.enrichment_retry_service.retry_enrichment", side_effect=RuntimeError("db down")), \
         patch("app.main.reporting_service.generate_reports", return_value=("report.xlsx", {})) as mock_report, \
         patch("app.main.report_delivery_service.deliver_report"):
        assert main.cmd_post(args) == 0

    mock_report.assert_called_once()


def test_report_command_never_runs_retry():
    args = main.build_parser().parse_args(["report"])

    with patch("app.main.posting_service.select_postable_candidates", return_value=[]), \
         patch("app.main.posting_service._get_max_candidates", return_value=1), \
         patch("app.main.posting_service.post_candidates", return_value=[]), \
         patch("app.main.enrichment_retry_service.retry_enrichment") as mock_retry, \
         patch("app.main.reporting_service.generate_reports", return_value=("report.xlsx", {})), \
         patch("app.main.report_delivery_service.deliver_report"):
        main.cmd_report(args)

    mock_retry.assert_not_called()


# ---------------------------------------------------------------------------
# 7. Dry run: no HTTP, no audit writes
# ---------------------------------------------------------------------------

def test_7_dry_run_reports_but_sends_and_writes_nothing(store, recruiter_on, agency_on, monkeypatch):
    store.add_posted_case(agency_name="Randstad Romania")
    store.add_posted_case(application_eid="APP-2", case_id=1013753, assigned_recruiter_email=None)
    token = MagicMock()
    monkeypatch.setattr(benivo_client, "get_access_token", token)
    rows_before = list(store.rows)

    summary, mock_post, mock_patch, mock_status = _run("run-2", dry_run=True)

    mock_post.assert_not_called()
    mock_patch.assert_not_called()
    token.assert_not_called()
    mock_status.assert_not_called()
    assert store.rows == rows_before
    assert summary["actions"][RECRUITER] == {**retry._empty_counts(), "cohort": 2, "would_send": 1, "skipped_no_source": 1}
    assert summary["actions"][AGENCY] == {**retry._empty_counts(), "cohort": 2, "would_send": 1, "skipped_no_source": 1}


# ---------------------------------------------------------------------------
# Boundaries and isolation
# ---------------------------------------------------------------------------

def test_cases_before_boundary_are_not_backfilled(store, recruiter_on):
    store.add_posted_case(posted_at=SINCE - datetime.timedelta(seconds=1))

    summary, _, mock_patch, _ = _run("run-2")

    mock_patch.assert_not_called()
    assert summary["actions"][RECRUITER]["cohort"] == 0


def test_inline_attempt_in_same_run_is_not_immediately_resent(store, recruiter_on):
    store.add_posted_case()
    store.add("APP-1", RECRUITER, "FAILED", run_id="run-2")

    _, _, mock_patch, _ = _run("run-2")

    mock_patch.assert_not_called()


def test_max_attempts_stops_automatic_retry(store, recruiter_on, monkeypatch):
    monkeypatch.setenv("BENIVO_ENRICHMENT_MAX_ATTEMPTS", "2")
    store.add_posted_case()
    store.add("APP-1", RECRUITER, "FAILED", run_id="run-1")
    store.add("APP-1", RECRUITER, "FAILED", run_id="run-2")

    _, _, mock_patch, _ = _run("run-3")

    mock_patch.assert_not_called()


def test_missing_source_is_skipped_without_audit_row(store, recruiter_on):
    store.add_posted_case(job_recruiters=[{"firstName": "A", "lastName": "B", "userName": "someone.else@example.com"}])

    summary, _, mock_patch, _ = _run("run-2")

    mock_patch.assert_not_called()
    assert summary["actions"][RECRUITER]["skipped_no_source"] == 1
    assert store.rows_for("APP-1", RECRUITER) == []


def test_failures_are_isolated_per_case(store, recruiter_on):
    store.add_posted_case(application_eid="APP-1", case_id=1)
    store.add_posted_case(application_eid="APP-2", case_id=2)

    summary, _, mock_patch, _ = _run("run-2", patch_=[_fail(), _ok()])

    assert mock_patch.call_count == 2
    assert summary["actions"][RECRUITER]["failed"] == 1 and summary["actions"][RECRUITER]["succeeded"] == 1
    assert store.rows_for("APP-1", RECRUITER)[0]["status"] == "FAILED"
    assert store.rows_for("APP-2", RECRUITER)[0]["status"] == "SUCCESS"


def test_audit_write_failure_does_not_stop_other_cases(store, recruiter_on, monkeypatch):
    store.add_posted_case(application_eid="APP-1", case_id=1)
    store.add_posted_case(application_eid="APP-2", case_id=2)
    calls = []

    def flaky_record(row):
        calls.append(row["application_eid"])
        if row["application_eid"] == "APP-1":
            raise RuntimeError("db write failed")
        store.record(row)

    monkeypatch.setattr(post_log_repository, "record_post_log_row", flaky_record)

    summary, _, mock_patch, _ = _run("run-2", patch_=[_ok(), _ok()])

    assert calls == ["APP-1", "APP-2"]
    assert summary["actions"][RECRUITER]["audit_write_failed"] == 1
    assert store.rows_for("APP-2", RECRUITER)[0]["status"] == "SUCCESS"


# ---------------------------------------------------------------------------
# Real SQL / config
# ---------------------------------------------------------------------------

def test_cohort_sql_encodes_every_selection_rule():
    cursor = MagicMock()
    cursor.fetchall.return_value = []
    context_manager = MagicMock()
    context_manager.__enter__.return_value = cursor

    with patch("app.repositories.post_log_repository.db_cursor", return_value=context_manager):
        post_log_repository.get_enrichment_retry_cohort(RECRUITER, SINCE, "run-9", 5)

    sql, params = cursor.execute.call_args.args
    flat = " ".join(sql.split())
    assert "cu.action = %(create_action)s AND cu.status = 'SUCCESS'" in flat  # never ALREADY_EXISTS
    assert "cu.benivo_assignment_id IS NOT NULL" in flat
    assert "cu.posted_at >= %(since)s" in flat
    assert "s.action = %(action)s AND s.status = 'SUCCESS'" in flat
    assert "r.action = %(action)s AND r.run_id = %(run_id)s" in flat
    assert "< %(max_attempts)s" in flat
    assert "AS assigned_recruiter_email" in flat
    assert "AS job_recruiters" in flat
    assert params == {"action": RECRUITER, "create_action": "CREATE_USER", "since": SINCE, "run_id": "run-9", "max_attempts": 5}


def test_retry_since_requires_timezone(monkeypatch):
    from app import config

    monkeypatch.setenv("BENIVO_ENRICHMENT_RETRY_SINCE", "2026-12-01T00:00:00")
    with pytest.raises(ValueError):
        config.benivo_enrichment_retry_since()

    monkeypatch.setenv("BENIVO_ENRICHMENT_RETRY_SINCE", "2026-12-01T00:00:00Z")
    assert config.benivo_enrichment_retry_since() == SINCE


def test_max_attempts_defaults_to_5():
    from app import config

    assert config.benivo_enrichment_max_attempts() == 5

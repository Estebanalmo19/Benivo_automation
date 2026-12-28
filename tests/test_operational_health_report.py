"""Report: scheduled-eligibility Ready To Post, Outstanding Failures, Posting Results detail, cumulative totals,
HiBob Employee ID and Source Health (2026-12 operational health review). Synthetic data only."""

import datetime
import json

from openpyxl import load_workbook

from app.models import bob_reconciliation as rc
from app.repositories import candidate_repository, post_log_repository, source_health_repository
from app.services import posting_failure_service as pf
from app.services import reporting_service as reporting
from app.services import source_health_service as sh

from tests.test_reporting_service import (
    AFTER_GO_LIVE,
    BEFORE_GO_LIVE,
    GO_LIVE_AT,
    _bob_result,
    _candidate,
    _complete_candidate,
    _patch_common,
    _summary,
)

NOW = datetime.datetime(2026, 12, 28, 12, tzinfo=datetime.timezone.utc)


def _sheet(wb, name):
    ws = wb[name]
    header = [c.value for c in ws[2]]
    return [dict(zip(header, row)) for row in ws.iter_rows(min_row=3, values_only=True)]


def _generate(tmp_path, monkeypatch, population, **kwargs):
    extra = {k: kwargs.pop(k) for k in ("outstanding", "cumulative", "source_health", "eligible") if k in kwargs}
    _patch_common(monkeypatch, tmp_path, population, **kwargs)
    if "outstanding" in extra:
        monkeypatch.setattr(reporting.post_log_repository, "get_outstanding_failures", lambda: extra["outstanding"])
    if "cumulative" in extra:
        monkeypatch.setattr(reporting.post_log_repository, "get_create_user_rows_since", lambda since: extra["cumulative"])
    if "source_health" in extra:
        monkeypatch.setattr(reporting.source_health_service, "collect_source_health", lambda now=None: extra["source_health"])
    if "eligible" in extra:
        monkeypatch.setattr(reporting.candidate_repository, "get_scheduled_eligible_application_eids", lambda: extra["eligible"])
    return reporting.generate_reports(selected_candidates=[], dry_run=True, posting_limit=5, run_id="run-1")


# --- Ready To Post = scheduled eligibility ---------------------------------------------------

def test_ready_to_post_excludes_pre_go_live_backlog_but_keeps_it_on_go_live_status(tmp_path, monkeypatch):
    population = [_complete_candidate("NEW-1"), _complete_candidate("OLD-1"), _complete_candidate("OLD-2")]
    scope_history = {"NEW-1": AFTER_GO_LIVE, "OLD-1": BEFORE_GO_LIVE}  # OLD-2: no scope_history -> backlog

    report_path, metrics = _generate(tmp_path, monkeypatch, population, scope_history=scope_history, go_live_at=GO_LIVE_AT)
    wb, summary = _summary(report_path)

    assert [r["Application EID"] for r in _sheet(wb, "Ready To Post")] == ["NEW-1"]
    assert [r["application_eid"] for r in _sheet(wb, "Payload Preview")] == ["NEW-1"]
    go_live = {r["application_eid"]: r["go_live_category"] for r in _sheet(wb, "Go-Live Status")}
    assert go_live == {
        "NEW-1": reporting.GO_LIVE_AUTOMATICALLY_ELIGIBLE,
        "OLD-1": reporting.GO_LIVE_PRE_GO_LIVE_BACKLOG,
        "OLD-2": reporting.GO_LIVE_PRE_GO_LIVE_BACKLOG,
    }
    assert summary["Ready To Post - Pre-Go-Live Backlog (not auto-posted)"] == 2
    assert metrics["ready_to_post"] == 1
    assert metrics["ready_to_post_pre_go_live_backlog"] == 2


def test_ready_to_post_excludes_terminal_create_user_results(tmp_path, monkeypatch):
    population = [_complete_candidate("A"), _complete_candidate("B")]
    _patch_common(monkeypatch, tmp_path, population)
    monkeypatch.setattr(reporting.post_log_repository, "get_terminal_post_log_application_eids", lambda: {"B"})
    monkeypatch.setattr(reporting.candidate_repository, "get_scheduled_eligible_application_eids", lambda: {"A"})

    report_path, _ = reporting.generate_reports(selected_candidates=[], dry_run=True, posting_limit=5, run_id="run-1")
    wb, summary = _summary(report_path)

    assert [r["Application EID"] for r in _sheet(wb, "Ready To Post")] == ["A"]
    assert summary["Ready To Post - Already Has Terminal Create User Result"] == 1
    assert summary["Ready To Post - Pre-Go-Live Backlog (not auto-posted)"] == 0


def test_ready_to_post_uses_the_repository_eligibility_set_not_only_status(tmp_path, monkeypatch):
    # e.g. the live Jobvite workflow re-check excluded "STALE-1" even though its cached status is READY_TO_POST.
    population = [_complete_candidate("OK-1"), _complete_candidate("STALE-1")]
    report_path, _ = _generate(tmp_path, monkeypatch, population, eligible={"OK-1"})
    wb, summary = _summary(report_path)

    assert [r["Application EID"] for r in _sheet(wb, "Ready To Post")] == ["OK-1"]
    assert summary["Ready To Post - Other Eligibility Gate (not auto-posted)"] == 1


def test_scheduled_eligibility_is_shared_with_posting_selection():
    from unittest.mock import MagicMock, patch

    cursor = MagicMock()
    cursor.fetchall.return_value = [{"application_eid": "A"}]
    db = MagicMock()
    db.__enter__.return_value = cursor

    with patch.object(candidate_repository, "db_cursor", return_value=db), \
         patch.object(candidate_repository.config, "go_live_at", return_value=GO_LIVE_AT):
        assert candidate_repository.get_scheduled_eligible_application_eids() == {"A"}
        eligible_sql, eligible_params = cursor.execute.call_args.args
        candidate_repository.get_ready_candidates(limit=3)
        ready_sql, ready_params = cursor.execute.call_args.args

    assert candidate_repository.SCHEDULED_ELIGIBILITY_WHERE in eligible_sql
    assert candidate_repository.SCHEDULED_ELIGIBILITY_WHERE in ready_sql
    assert "first_seen_in_scope_at >= %(go_live_at)s" in candidate_repository.SCHEDULED_ELIGIBILITY_WHERE
    assert eligible_params["go_live_at"] == GO_LIVE_AT
    assert {k: v for k, v in ready_params.items() if k != "limit"} == eligible_params


# --- Posting Note (suppression visible on Ready To Post) --------------------------------------

def test_posting_note_reports_retry_for_transient_failure_and_unknown_without_refdata():
    rows = [{"status": "FAILED", "http_status_code": 503, "error_message": "{}", "request_payload": {}}]
    assert "RETRYABLE" in reporting._posting_note({}, False, rows)

    permanent = [{"status": "FAILED", "http_status_code": 400, "error_message": "{}", "request_payload": {"a": 1}}]
    assert reporting._posting_note({"a": 1}, False, permanent) == reporting.POSTING_NOTE_UNKNOWN
    assert reporting._posting_note({"a": 1}, True, permanent) == reporting.POSTING_NOTE_SUPPRESSED
    assert reporting._posting_note({"a": 2}, True, permanent).startswith("Previous attempt failed (PERMANENT_VALIDATION)")
    assert reporting._posting_note({"a": 1}, True, None) is None


# --- Outstanding Failures ---------------------------------------------------------------------

def test_outstanding_failures_sheet_classifies_and_sanitizes(tmp_path, monkeypatch):
    population = [_complete_candidate("YANG-1", benivo_status="POST_FAILED")]
    outstanding = [
        {
            "application_eid": "YANG-1",
            "action": "CREATE_USER",
            "http_status_code": 400,
            "error_message": json.dumps({"hasError": True, "message": "Invalid phone number +973 1234567890123 for x@example.com"}),
            "attempt_count": 22,
            "first_failure_at": datetime.datetime(2026, 12, 18, 17, tzinfo=datetime.timezone.utc),
            "last_failure_at": datetime.datetime(2026, 12, 28, 6, tzinfo=datetime.timezone.utc),
        },
        {
            "application_eid": "OTHER-1",
            "action": "UPDATE_CASE_AGENCY",
            "http_status_code": 500,
            "error_message": "boom",
            "attempt_count": 1,
            "first_failure_at": NOW,
            "last_failure_at": NOW,
        },
    ]

    report_path, metrics = _generate(tmp_path, monkeypatch, population, outstanding=outstanding)
    wb, summary = _summary(report_path)
    rows = {r["Application EID"]: r for r in _sheet(wb, "Outstanding Failures")}

    yang = rows["YANG-1"]
    assert yang["Failure Stage"] == pf.STAGE_CREATE_USER
    assert yang["Failure Class"] == pf.CLASS_PERMANENT_VALIDATION
    assert yang["HTTP Status"] == 400
    assert yang["Attempts"] == 22
    assert yang["Benivo Status"] == "POST_FAILED"
    assert "1234567890123" not in yang["Failure Reason"] and "x@example.com" not in yang["Failure Reason"]
    assert rows["OTHER-1"]["Failure Stage"] == pf.STAGE_ENRICHMENT
    assert rows["OTHER-1"]["Failure Class"] == pf.CLASS_RETRYABLE
    assert "enrichment retry step" in rows["OTHER-1"]["Retry Policy"]
    assert yang["Retry Policy"] == pf.RETRY_POLICY_TEXT[pf.CLASS_PERMANENT_VALIDATION]
    assert summary["Outstanding Failures (all actions)"] == 2
    assert summary["Outstanding Create User Failures"] == 1
    assert summary["Outstanding Permanent Validation Failures (all actions)"] == 1
    assert metrics["outstanding_failures"] == 2


def test_outstanding_failures_sheet_always_present_with_note_when_empty(tmp_path, monkeypatch):
    report_path, _ = _generate(tmp_path, monkeypatch, [_complete_candidate("A")])
    ws = load_workbook(report_path)["Outstanding Failures"]
    assert "No outstanding failures" in ws.cell(row=2, column=1).value


def test_outstanding_failures_query_uses_latest_row_and_streak_since_last_success():
    from unittest.mock import MagicMock, patch

    cursor = MagicMock()
    cursor.fetchall.return_value = []
    db = MagicMock()
    db.__enter__.return_value = cursor

    with patch.object(post_log_repository, "db_cursor", return_value=db):
        post_log_repository.get_outstanding_failures()

    sql, params = cursor.execute.call_args.args
    assert "ROW_NUMBER() OVER (PARTITION BY application_eid, action ORDER BY posted_at DESC, id DESC)" in sql
    assert "r.rn = 1" in sql and "r.status = 'FAILED'" in sql
    assert "f.posted_at > r.last_success_at" in sql
    assert "email" not in sql.lower()
    assert params["terminal_statuses"] == ["SUCCESS", "ALREADY_EXISTS"]


# --- Posting Results detail ------------------------------------------------------------------

def test_posting_results_show_http_status_stage_reason_and_call_count(tmp_path, monkeypatch):
    population = [_complete_candidate("A"), _complete_candidate("B")]
    ts = datetime.datetime(2026, 12, 28, 6, tzinfo=datetime.timezone.utc)
    post_log_rows = [
        {"application_eid": "A", "action": "CREATE_USER", "status": "FAILED", "http_status_code": 400,
         "error_message": json.dumps({"hasError": True, "message": "Invalid phone number"}), "posted_at": ts},
        {"application_eid": "A", "action": "CREATE_USER", "status": "SUCCESS", "http_status_code": 200,
         "error_message": None, "benivo_user_id": "9", "benivo_assignment_id": 99, "posted_at": ts},
        {"application_eid": "A", "action": "UPDATE_CASE", "status": "SUCCESS", "http_status_code": 204,
         "error_message": None, "posted_at": ts},
        {"application_eid": "B", "action": "CREATE_USER", "status": "FAILED", "http_status_code": None,
         "error_message": "Duplicate check failed, create-user not attempted: HTTP 500: boom", "posted_at": ts},
    ]

    report_path, _ = _generate(tmp_path, monkeypatch, population, post_log_rows=post_log_rows)
    rows = {r["Application EID"]: r for r in _sheet(load_workbook(report_path), "Posting Results")}

    assert rows["A"]["Create User Result"] == "SUCCESS"
    assert rows["A"]["Create User Audit Rows"] == 2
    assert rows["A"]["HTTP Status"] == 200
    assert rows["A"]["Failure Stage"] is None
    assert rows["A"]["Case Update HTTP Status"] == 204
    assert rows["B"]["Create User Result"] == "FAILED"
    assert rows["B"]["Failure Stage"] == pf.STAGE_DUPLICATE_CHECK
    assert rows["B"]["Failure Class"] == pf.CLASS_RETRYABLE
    assert rows["B"]["Failure Reason"].startswith("Duplicate check failed")


# --- cumulative Production totals ------------------------------------------------------------

def _cu(eid, status, http=None, message=None, hour=6):
    return {"application_eid": eid, "status": status, "http_status_code": http, "error_message": message,
            "posted_at": datetime.datetime(2026, 12, 20, hour, tzinfo=datetime.timezone.utc)}


CUMULATIVE_ROWS = [
    _cu("A", "SUCCESS", 200),
    _cu("B", "ALREADY_EXISTS", None),  # lookup only -- no Create User call
    _cu("C", "FAILED", 400, '[{"success": false}]'),  # Benivo Create User error (confirmed response)
    _cu("C", "FAILED", 400, '[{"success": false}]'),
    _cu("D", "FAILED", None, "Could not resolve Benivo officeId for workplace='x'"),  # never sent
    _cu("E", "FAILED", 500, "Duplicate check failed, create-user not attempted: HTTP 500: boom"),  # never sent
    _cu("F", "FAILED", None, "Posting raised Timeout; retryable.", hour=7),  # unknown outcome
    _cu("F", "SUCCESS", 200, hour=8),
]


def test_cumulative_metrics_distinguish_audit_rows_from_confirmed_api_calls(tmp_path, monkeypatch):
    _patch_common(monkeypatch, tmp_path, [_complete_candidate("A")], go_live_at=GO_LIVE_AT)
    monkeypatch.setattr(reporting.post_log_repository, "get_create_user_rows_since", lambda since: CUMULATIVE_ROWS)
    monkeypatch.setattr(reporting.post_log_repository, "get_terminal_post_log_application_eids", lambda: {"A", "B", "F"})

    report_path, _ = reporting.generate_reports(selected_candidates=[], dry_run=True, posting_limit=5, run_id="run-1")
    _wb, summary = _summary(report_path)

    assert summary["Create User Audit Rows (all outcomes)"] == 8
    assert summary["Unique Candidates With Create User Audit Rows"] == 6
    assert summary["Created In Benivo (SUCCESS)"] == "2 (33.3%)"
    assert summary["Already Existed In Benivo (ALREADY_EXISTS -- lookup only, no Create User call)"] == "1 (16.7%)"
    assert summary["Failed Audit Rows"] == 5
    assert summary["Failed -- Benivo Create User Returned An Error"] == 2
    assert summary["Failed -- Blocked Before Create User (pre-validation / duplicate check)"] == 2
    assert summary["Failed -- Outcome Unknown (exception, no HTTP response recorded)"] == 1
    # SUCCESS (2) + Benivo errors (2); ALREADY_EXISTS, blocked and unknown rows are never counted as calls.
    assert summary["Confirmed Create User API Responses (SUCCESS + Benivo errors)"] == 4
    assert summary["Candidates With At Least One Failure"] == 4
    assert summary["Candidates Still Failing (no success yet)"] == 3  # C, D, E (F later succeeded)
    assert not any("Attempts (calls" in str(label) for label in summary)


def test_cumulative_metrics_not_applicable_without_go_live(tmp_path, monkeypatch):
    report_path, _ = _generate(tmp_path, monkeypatch, [_complete_candidate("A")], go_live_at=None)
    _wb, summary = _summary(report_path)
    assert summary["Production Totals"] == "N/A (BENIVO_GO_LIVE_AT not configured)"


def test_create_user_rows_query_scoped_to_create_user_since_go_live_without_pii():
    from unittest.mock import MagicMock, patch

    cursor = MagicMock()
    cursor.fetchall.return_value = []
    db = MagicMock()
    db.__enter__.return_value = cursor

    with patch.object(post_log_repository, "db_cursor", return_value=db):
        assert post_log_repository.get_create_user_rows_since(GO_LIVE_AT) == []

    sql, params = cursor.execute.call_args.args
    assert "posted_at >= %(since)s" in sql
    assert "email" not in sql.lower() and "payload" not in sql.lower()
    assert params == {"action": "CREATE_USER", "since": GO_LIVE_AT}


# --- HiBob Employee ID reporting -------------------------------------------------------------

def test_bob_reconciliation_sheet_and_summary_include_employee_id(tmp_path, monkeypatch):
    _patch_common(monkeypatch, tmp_path, [_complete_candidate("A")])
    run = rc.BobReconciliationRun(
        status=rc.STEP_COMPLETED,
        go_live_at=GO_LIVE_AT,
        write_mode=rc.WRITE_MODE_DISABLED,
        results=[
            _bob_result("A", rc.NO_CHANGE, bob_employee_id="57549", employee_id_result=rc.EMPLOYEE_ID_UPDATE_REQUIRED,
                        employee_id_write_status=rc.WRITE_DISABLED),
            _bob_result("B", rc.NO_CHANGE, bob_employee_id="1", benivo_employee_id="2",
                        employee_id_result=rc.EMPLOYEE_ID_CONFLICT, employee_id_write_status=rc.WRITE_BLOCKED),
            _bob_result("C", rc.NO_CHANGE, employee_id_result=rc.EMPLOYEE_ID_MISSING_IN_BOB),
        ],
    )

    report_path, _ = reporting.generate_reports(
        selected_candidates=[], dry_run=True, posting_limit=5, run_id="run-1", bob_reconciliation=run
    )
    wb, summary = _summary(report_path)
    rows = {r["application_eid"]: r for r in _sheet(wb, "Bob Date Reconciliation")}

    assert rows["A"]["bob_employee_id"] == "57549"
    assert rows["A"]["employee_id_result"] == rc.EMPLOYEE_ID_UPDATE_REQUIRED
    assert rows["B"]["benivo_employee_id"] == "2"
    assert summary["Employee ID Update Required"] == "1 (33.3%)"
    assert summary["Employee ID Conflict (never overwritten)"] == "1 (33.3%)"
    assert summary["Employee ID Missing In HiBob"] == "1 (33.3%)"


# --- Source health ---------------------------------------------------------------------------

def _hibob_meta(**overrides):
    meta = {
        "last_success_started_at": NOW - datetime.timedelta(hours=5),
        "last_run_started_at": NOW - datetime.timedelta(hours=5),
        "last_run_status": "SUCCESS",
        "failed_runs_since_last_success": 0,
        "record_count": 4000,
        "last_record_change_at": NOW - datetime.timedelta(hours=5),
    }
    meta.update(overrides)
    return meta


def test_hibob_healthy_with_recent_successful_run():
    health = sh.evaluate_hibob(_hibob_meta(), NOW, 36)
    assert health.extraction_health == sh.HEALTHY
    assert health.warning is None


def test_hibob_failing_when_runs_after_last_success_failed():
    meta = _hibob_meta(last_run_started_at=NOW - datetime.timedelta(hours=1), last_run_status="FAILED", failed_runs_since_last_success=3)
    health = sh.evaluate_hibob(meta, NOW, 36)
    assert health.extraction_health == sh.FAILING
    assert "3 HiBob extraction run(s)" in health.warning


def test_hibob_stale_when_last_success_too_old():
    health = sh.evaluate_hibob(_hibob_meta(last_success_started_at=NOW - datetime.timedelta(days=7)), NOW, 36)
    assert health.extraction_health == sh.STALE


def test_hibob_unverified_without_any_successful_run():
    health = sh.evaluate_hibob(_hibob_meta(last_success_started_at=None), NOW, 36)
    assert health.extraction_health == sh.UNVERIFIED


def test_hibob_unchanged_records_alone_are_not_a_failure():
    # Successful recent run, but no profile rewritten for a long time: still HEALTHY.
    meta = _hibob_meta(last_record_change_at=NOW - datetime.timedelta(days=30))
    assert sh.evaluate_hibob(meta, NOW, 36).extraction_health == sh.HEALTHY


def test_jobvite_is_always_unverified_and_never_called_failed():
    recent = sh.evaluate_jobvite({"record_count": 403946, "last_record_change_at": NOW - datetime.timedelta(hours=2)}, NOW, 36)
    quiet = sh.evaluate_jobvite({"record_count": 402374, "last_record_change_at": NOW - datetime.timedelta(days=7)}, NOW, 36)

    assert recent.extraction_health == quiet.extraction_health == sh.UNVERIFIED
    assert "cannot be verified" in recent.warning
    assert "quiet period or a stopped ETL" in quiet.warning
    assert "quiet period" not in recent.warning
    assert quiet.record_count == 402374


def test_collect_source_health_never_raises_and_reports_unavailable(monkeypatch):
    def boom():
        raise RuntimeError("password authentication failed")

    monkeypatch.setattr(sh.source_health_repository, "get_jobvite_source_metadata", boom)
    monkeypatch.setattr(sh.source_health_repository, "get_hibob_source_metadata", lambda: _hibob_meta())
    monkeypatch.setattr(sh.config, "source_freshness_max_age_hours", lambda: 36)

    jobvite, hibob = sh.collect_source_health(NOW)

    assert jobvite.extraction_health == sh.UNAVAILABLE
    assert "cannot be verified" in jobvite.warning
    assert "password" not in jobvite.warning  # exception text never surfaced
    assert hibob.extraction_health == sh.HEALTHY


def test_source_health_shown_in_report(tmp_path, monkeypatch):
    health = [
        sh.evaluate_jobvite({"record_count": 403946, "last_record_change_at": NOW}, NOW, 36),
        sh.evaluate_hibob(_hibob_meta(), NOW, 36),
    ]
    report_path, metrics = _generate(tmp_path, monkeypatch, [_complete_candidate("A")], source_health=health)
    wb, summary = _summary(report_path)

    assert summary["Jobvite Extraction Health"].startswith("UNVERIFIED -- Jobvite extraction health cannot be verified")
    assert summary["HiBob Extraction Health"] == "HEALTHY"
    assert summary["Jobvite Record Count"] == 403946
    assert {r["Source"] for r in _sheet(wb, "Source Health")} == {"Jobvite", "HiBob"}
    assert metrics["source_health"] == {"Jobvite": "UNVERIFIED", "HiBob": "HEALTHY"}


def test_source_health_sql_uses_successful_run_metadata_and_lastupdateddate():
    assert "status = 'SUCCESS'" in source_health_repository.HIBOB_RUNS_SQL
    assert "target_table = %(target_table)s" in source_health_repository.HIBOB_RUNS_SQL
    assert "lastUpdatedDate" in source_health_repository.JOBVITE_RECORDS_SQL
    assert "/ 1000.0" in source_health_repository.JOBVITE_RECORDS_SQL

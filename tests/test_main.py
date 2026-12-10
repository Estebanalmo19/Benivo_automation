from unittest.mock import patch

import pytest

from app import main as app_main


@pytest.fixture(autouse=True)
def _schema_check_passes():
    with patch("app.main.verify_active_schema", return_value="benivo") as mock_verify:
        yield mock_verify


def test_main_returns_1_on_missing_configuration(monkeypatch):
    with patch("app.main.config.validate", side_effect=RuntimeError("Missing required configuration: DB_HOST")):
        assert app_main.main(["sync"]) == 1


def test_main_rejects_unknown_command():
    with patch("app.main.config.validate"):
        with pytest.raises(SystemExit):
            app_main.main(["not-a-real-command"])


def test_cmd_sync_returns_0_on_success():
    with patch("app.main.config.validate"), \
         patch("app.main.synchronization_service.sync_candidates", return_value={"inserted_or_updated": 5, "removed": 0}):
        assert app_main.main(["sync"]) == 0


def test_run_aborts_before_classify_if_sync_fails():
    with patch("app.main.config.validate"), \
         patch("app.main.synchronization_service.sync_candidates", side_effect=Exception("db down")) as mock_sync, \
         patch("app.main.classification_service.classify_candidates") as mock_classify:
        exit_code = app_main.main(["run"])

    assert exit_code == 1
    mock_sync.assert_called_once()
    mock_classify.assert_not_called()  # a failed candidate shouldn't crash the batch, but a fatal sync failure must stop the run


def test_run_aborts_before_posting_if_classify_fails():
    with patch("app.main.config.validate"), \
         patch("app.main.synchronization_service.sync_candidates", return_value={}), \
         patch("app.main.classification_service.classify_candidates", side_effect=Exception("boom")), \
         patch("app.main.posting_service.select_postable_candidates") as mock_select:
        exit_code = app_main.main(["run"])

    assert exit_code == 1
    mock_select.assert_not_called()


def test_cmd_report_never_posts_for_real_even_if_dry_run_is_false():
    with patch("app.main.config.validate"), \
         patch("app.main.posting_service.is_dry_run", return_value=False), \
         patch("app.main.posting_service._get_max_candidates", return_value=1), \
         patch("app.main.posting_service.select_postable_candidates", return_value=[{"application_eid": "APP-1"}]) as mock_select, \
         patch("app.main.posting_service.post_candidates", return_value=[{"office_resolved": True, "payload": {}}]) as mock_post, \
         patch("app.main.posting_service.record_post_result") as mock_record, \
         patch("app.main.reporting_service.generate_reports", return_value=("report.xlsx", {})), \
         patch("app.main.report_delivery_service.deliver_report") as mock_deliver:
        exit_code = app_main.main(["report"])

    assert exit_code == 0
    mock_select.assert_called_once()
    # dry_run=True was forced regardless of posting_service.is_dry_run() -> False
    assert mock_post.call_args.kwargs.get("dry_run") is True or mock_post.call_args[0][1] is True
    mock_record.assert_not_called()  # never writes post_log/candidate status
    mock_deliver.assert_called_once()  # report delivery still attempted, independent of posting


def test_cmd_post_records_results_when_not_dry_run():
    with patch("app.main.config.validate"), \
         patch("app.main.posting_service.is_dry_run", return_value=False), \
         patch("app.main.posting_service._get_max_candidates", return_value=1), \
         patch("app.main.posting_service.select_postable_candidates", return_value=[{"application_eid": "APP-1"}]), \
         patch("app.main.posting_service.post_candidates", return_value=[{"outcome": "success"}]), \
         patch("app.main.posting_service.record_post_result") as mock_record, \
         patch("app.main.reporting_service.generate_reports", return_value=("report.xlsx", {})), \
         patch("app.main.report_delivery_service.deliver_report") as mock_deliver:
        exit_code = app_main.main(["post"])

    assert exit_code == 0
    mock_record.assert_called_once()
    mock_deliver.assert_called_once()


def test_cmd_post_skips_recording_when_dry_run():
    with patch("app.main.config.validate"), \
         patch("app.main.posting_service.is_dry_run", return_value=True), \
         patch("app.main.posting_service._get_max_candidates", return_value=1), \
         patch("app.main.posting_service.select_postable_candidates", return_value=[{"application_eid": "APP-1"}]), \
         patch("app.main.posting_service.post_candidates", return_value=[{"office_resolved": True, "payload": {}}]), \
         patch("app.main.posting_service.record_post_result") as mock_record, \
         patch("app.main.reporting_service.generate_reports", return_value=("report.xlsx", {})), \
         patch("app.main.report_delivery_service.deliver_report") as mock_deliver:
        exit_code = app_main.main(["post"])

    assert exit_code == 0
    mock_record.assert_not_called()
    mock_deliver.assert_called_once()


def test_generate_and_deliver_report_calls_delivery_exactly_once():
    # The single orchestration boundary: one generate_reports() call must
    # produce exactly one deliver_report() call, regardless of command.
    with patch("app.main.reporting_service.generate_reports", return_value=("report.xlsx", {"ready_to_post": 1})) as mock_generate, \
         patch("app.main.report_delivery_service.deliver_report", return_value={"attempted": True, "success": True}) as mock_deliver:
        report_path = app_main._generate_and_deliver_report([{"application_eid": "APP-1"}], dry_run=True, posting_limit=1, run_id="run-1")

    assert report_path == "report.xlsx"
    mock_generate.assert_called_once()
    mock_deliver.assert_called_once_with("report.xlsx", "run-1", {"ready_to_post": 1})


# ---------------------------------------------------------------------------
# post --no-report-delivery (confirmed 2026-09-08, UAT canary safeguard):
# posting behavior is unaffected; only whether the report generated
# afterward is also delivered to Power Automate.
# ---------------------------------------------------------------------------

def test_cmd_post_without_flag_still_delivers_report_by_default():
    with patch("app.main.config.validate"), \
         patch("app.main.posting_service.is_dry_run", return_value=True), \
         patch("app.main.posting_service._get_max_candidates", return_value=1), \
         patch("app.main.posting_service.select_postable_candidates", return_value=[{"application_eid": "APP-1"}]), \
         patch("app.main.posting_service.post_candidates", return_value=[{"office_resolved": True, "payload": {}}]), \
         patch("app.main.posting_service.record_post_result"), \
         patch("app.main.reporting_service.generate_reports", return_value=("report.xlsx", {})), \
         patch("app.main.report_delivery_service.deliver_report") as mock_deliver:
        exit_code = app_main.main(["post"])

    assert exit_code == 0
    mock_deliver.assert_called_once()  # unchanged default behavior


def test_cmd_post_with_flag_still_posts_but_skips_delivery(caplog):
    with patch("app.main.config.validate"), \
         patch("app.main.posting_service.is_dry_run", return_value=False), \
         patch("app.main.posting_service._get_max_candidates", return_value=1), \
         patch("app.main.posting_service.select_postable_candidates", return_value=[{"application_eid": "APP-1"}]), \
         patch("app.main.posting_service.post_candidates", return_value=[{"outcome": "success"}]) as mock_post, \
         patch("app.main.posting_service.record_post_result") as mock_record, \
         patch("app.main.reporting_service.generate_reports", return_value=("report.xlsx", {})) as mock_generate, \
         patch("app.main.report_delivery_service.deliver_report") as mock_deliver, \
         caplog.at_level("INFO"):
        exit_code = app_main.main(["post", "--no-report-delivery"])

    assert exit_code == 0
    mock_post.assert_called_once()  # posting still happened
    mock_record.assert_called_once()  # post_log/candidate status write still happened (dry_run=False)
    mock_generate.assert_called_once()  # local Excel report still generated (Option A)
    mock_deliver.assert_not_called()  # Power Automate delivery skipped
    assert "REPORT_DELIVERY = DISABLED_FOR_THIS_RUN" in caplog.text


def test_cmd_post_no_report_delivery_flag_does_not_change_business_posting_logic():
    # The flag must reach only report delivery -- record_post_result still
    # gets the exact same candidate/result objects select_postable_candidates()
    # and post_candidates() produced, untouched by the flag.
    candidate = {"application_eid": "APP-1"}
    result = {"outcome": "success"}

    with patch("app.main.config.validate"), \
         patch("app.main.posting_service.is_dry_run", return_value=False), \
         patch("app.main.posting_service._get_max_candidates", return_value=1), \
         patch("app.main.posting_service.select_postable_candidates", return_value=[candidate]), \
         patch("app.main.posting_service.post_candidates", return_value=[result]), \
         patch("app.main.posting_service.record_post_result") as mock_record, \
         patch("app.main.reporting_service.generate_reports", return_value=("report.xlsx", {})), \
         patch("app.main.report_delivery_service.deliver_report"):
        app_main.main(["post", "--no-report-delivery"])

    mock_record.assert_called_once()
    called_candidate, called_result = mock_record.call_args[0]
    assert called_candidate is candidate
    assert called_result is result
    assert "run_id" in mock_record.call_args.kwargs


def test_cmd_post_no_report_delivery_handled_failure_still_recorded_as_post_failed():
    with patch("app.main.config.validate"), \
         patch("app.main.posting_service.is_dry_run", return_value=False), \
         patch("app.main.posting_service._get_max_candidates", return_value=1), \
         patch("app.main.posting_service.select_postable_candidates", return_value=[{"application_eid": "APP-1"}]), \
         patch("app.main.posting_service.post_candidates", return_value=[{"outcome": "failed"}]), \
         patch("app.main.posting_service.record_post_result") as mock_record, \
         patch("app.main.reporting_service.generate_reports", return_value=("report.xlsx", {})), \
         patch("app.main.report_delivery_service.deliver_report") as mock_deliver:
        exit_code = app_main.main(["post", "--no-report-delivery"])

    assert exit_code == 0  # cmd_post() itself doesn't fail the process on a handled posting failure
    mock_record.assert_called_once()
    mock_deliver.assert_not_called()


def test_generate_and_deliver_report_deliver_false_skips_delivery_but_still_generates(caplog):
    with patch("app.main.reporting_service.generate_reports", return_value=("report.xlsx", {"ready_to_post": 1})) as mock_generate, \
         patch("app.main.report_delivery_service.deliver_report") as mock_deliver, \
         caplog.at_level("INFO"):
        report_path = app_main._generate_and_deliver_report(
            [{"application_eid": "APP-1"}], dry_run=True, posting_limit=1, run_id="run-1", deliver=False
        )

    assert report_path == "report.xlsx"
    mock_generate.assert_called_once()
    mock_deliver.assert_not_called()
    assert "REPORT_DELIVERY = DISABLED_FOR_THIS_RUN" in caplog.text


def test_generate_and_deliver_report_deliver_default_true_unchanged():
    with patch("app.main.reporting_service.generate_reports", return_value=("report.xlsx", {})), \
         patch("app.main.report_delivery_service.deliver_report") as mock_deliver:
        app_main._generate_and_deliver_report([{"application_eid": "APP-1"}], dry_run=True, posting_limit=1, run_id="run-1")

    mock_deliver.assert_called_once()


# ---------------------------------------------------------------------------
# HiBob date reconciliation (read-only): sync -> classify -> post ->
# reconcile -> report. Never able to fail or alter the rest of the run.
# ---------------------------------------------------------------------------

from unittest.mock import MagicMock  # noqa: E402

from app.models import bob_reconciliation as rc  # noqa: E402


def _run_patches(manager, dry_run=True, reconcile=None):
    reconcile = reconcile or MagicMock(return_value=rc.BobReconciliationRun(status=rc.STEP_COMPLETED))
    manager.attach_mock(reconcile, "reconcile")
    return [
        patch("app.main.config.validate"),
        patch("app.main.synchronization_service.sync_candidates", return_value={}),
        patch("app.main.classification_service.classify_candidates"),
        patch("app.main.posting_service.is_dry_run", return_value=dry_run),
        patch("app.main.posting_service._get_max_candidates", return_value=1),
        patch("app.main.posting_service.select_postable_candidates", return_value=[{"application_eid": "NEW-1"}]),
        patch("app.main.posting_service.post_candidates", side_effect=lambda *a, **k: (manager.post(), [{"outcome": "success"}])[1]),
        patch("app.main.posting_service.record_post_result"),
        patch("app.main.bob_reconciliation_service.reconcile_bob_dates", reconcile),
        patch(
            "app.main.reporting_service.generate_reports",
            side_effect=lambda *a, **k: (manager.report(**k), ("report.xlsx", {}))[1],
        ),
        patch("app.main.report_delivery_service.deliver_report", side_effect=lambda *a, **k: manager.deliver()),
    ]


def _start(patches):
    for p in patches:
        p.start()


def _stop(patches):
    for p in reversed(patches):
        p.stop()


def test_run_reconciles_after_posting_and_before_report():
    manager = MagicMock()
    expected_run = rc.BobReconciliationRun(status=rc.STEP_COMPLETED)
    patches = _run_patches(manager, reconcile=MagicMock(return_value=expected_run))
    _start(patches)
    try:
        exit_code = app_main.main(["run"])
    finally:
        _stop(patches)

    assert exit_code == 0
    order = [c[0] for c in manager.mock_calls]
    assert order.index("post") < order.index("reconcile") < order.index("report") < order.index("deliver")
    report_kwargs = [c for c in manager.mock_calls if c[0] == "report"][0].kwargs
    assert report_kwargs["bob_reconciliation"] is expected_run


@pytest.mark.parametrize("dry_run", [True, False])
def test_run_reconciliation_gets_the_run_id_and_no_dry_run_switch(dry_run):
    manager = MagicMock()
    reconcile = MagicMock(return_value=rc.BobReconciliationRun(status=rc.STEP_DISABLED))
    patches = _run_patches(manager, dry_run=dry_run, reconcile=reconcile)
    _start(patches)
    try:
        app_main.main(["run"])
    finally:
        _stop(patches)

    # Its write gates are read by the service itself (HIBOB_RECONCILIATION_WRITE_ENABLED + BENIVO_DRY_RUN);
    # app.main only passes the run_id that tags the UPDATE_BOB_DATES audit rows.
    report_kwargs = [c for c in manager.mock_calls if c[0] == "report"][0].kwargs
    reconcile.assert_called_once_with(report_kwargs["run_id"])


def test_run_reconciliation_failure_still_reports_and_delivers():
    manager = MagicMock()
    reconcile = MagicMock(side_effect=RuntimeError("hibob database unreachable"))
    patches = _run_patches(manager, dry_run=False, reconcile=reconcile)
    _start(patches)
    try:
        exit_code = app_main.main(["run"])
    finally:
        _stop(patches)

    assert exit_code == 0
    report_call = [c for c in manager.mock_calls if c[0] == "report"][0]
    assert report_call.kwargs["bob_reconciliation"].status == rc.STEP_FAILED
    assert "hibob database unreachable" in report_call.kwargs["bob_reconciliation"].error
    assert "deliver" in [c[0] for c in manager.mock_calls]
    assert "post" in [c[0] for c in manager.mock_calls]  # posting already happened, untouched


def test_run_bob_reconciliation_never_raises_on_malformed_go_live():
    with patch("app.main.bob_reconciliation_service.config.hibob_reconciliation_go_live_at", side_effect=ValueError("bad value")):
        run = app_main._run_bob_reconciliation("run-1")

    assert run.status == rc.STEP_FAILED
    assert "ValueError" in run.error


def test_post_and_report_commands_do_not_run_reconciliation():
    common = [
        patch("app.main.config.validate"),
        patch("app.main.posting_service.is_dry_run", return_value=True),
        patch("app.main.posting_service._get_max_candidates", return_value=1),
        patch("app.main.posting_service.select_postable_candidates", return_value=[]),
        patch("app.main.posting_service.post_candidates", return_value=[]),
        patch("app.main.reporting_service.generate_reports", return_value=("report.xlsx", {})),
        patch("app.main.report_delivery_service.deliver_report"),
    ]
    _start(common)
    try:
        with patch("app.main.bob_reconciliation_service.reconcile_bob_dates") as mock_reconcile:
            app_main.main(["post"])
            app_main.main(["report"])
    finally:
        _stop(common)

    mock_reconcile.assert_not_called()


def test_run_with_reconciliation_disabled_by_default_makes_no_hibob_or_benivo_lookup(monkeypatch):
    monkeypatch.delenv("HIBOB_RECONCILIATION_GO_LIVE_AT", raising=False)
    manager = MagicMock()
    patches = _run_patches(manager)
    patches[8] = patch("app.main.bob_reconciliation_service.reconcile_bob_dates", wraps=app_main.bob_reconciliation_service.reconcile_bob_dates)
    _start(patches)
    try:
        with patch("app.services.bob_reconciliation_service.reconciliation_repository.get_reconciliation_cohort") as mock_cohort, \
             patch("app.services.bob_reconciliation_service.hibob_repository.get_profiles_by_emails") as mock_hibob, \
             patch("app.services.bob_reconciliation_service.benivo_client.get_user_assignments") as mock_lookup:
            exit_code = app_main.main(["run"])
    finally:
        _stop(patches)

    assert exit_code == 0
    mock_cohort.assert_not_called()
    mock_hibob.assert_not_called()
    mock_lookup.assert_not_called()
    report_call = [c for c in manager.mock_calls if c[0] == "report"][0]
    assert report_call.kwargs["bob_reconciliation"].status == rc.STEP_DISABLED


# ---------------------------------------------------------------------------
# "reconcile": the reconciliation-only operational entry point
# ---------------------------------------------------------------------------

def _reconcile_patches(reconcile_run, report_error=None):
    explode = lambda name: MagicMock(side_effect=AssertionError(f"{name} must not run in reconcile"))  # noqa: E731
    mocks = {
        "validate": MagicMock(),
        "sync": explode("sync"),
        "classify": explode("classify"),
        "select": explode("candidate selection"),
        "post": explode("candidate posting"),
        "record": explode("post_log candidate write"),
        "generate_reports": explode("operational report"),
        "deliver": explode("report delivery"),
        "reconcile": MagicMock(return_value=reconcile_run),
        "reconcile_report": MagicMock(side_effect=report_error, return_value="reconciliation.xlsx"),
    }
    patches = [
        patch("app.main.config.validate", mocks["validate"]),
        patch("app.main.synchronization_service.sync_candidates", mocks["sync"]),
        patch("app.main.classification_service.classify_candidates", mocks["classify"]),
        patch("app.main.posting_service.select_postable_candidates", mocks["select"]),
        patch("app.main.posting_service.post_candidates", mocks["post"]),
        patch("app.main.posting_service.record_post_result", mocks["record"]),
        patch("app.main.reporting_service.generate_reports", mocks["generate_reports"]),
        patch("app.main.report_delivery_service.deliver_report", mocks["deliver"]),
        patch("app.main.bob_reconciliation_service.reconcile_bob_dates", mocks["reconcile"]),
        patch("app.main.reporting_service.generate_reconciliation_report", mocks["reconcile_report"]),
    ]
    return patches, mocks


def test_reconcile_runs_only_the_reconciliation_and_writes_its_own_report():
    run = rc.BobReconciliationRun(status=rc.STEP_COMPLETED, write_mode=rc.WRITE_MODE_DISABLED)
    patches, mocks = _reconcile_patches(run)
    _start(patches)
    try:
        exit_code = app_main.main(["reconcile"])
    finally:
        _stop(patches)

    assert exit_code == 0
    mocks["reconcile"].assert_called_once()
    run_id = mocks["reconcile"].call_args.args[0]
    assert isinstance(run_id, str) and run_id
    mocks["reconcile_report"].assert_called_once_with(run, run_id)
    for name in ("sync", "classify", "select", "post", "record", "generate_reports", "deliver"):
        mocks[name].assert_not_called()


def test_reconcile_logs_the_summary(caplog):
    run = rc.BobReconciliationRun(status=rc.STEP_COMPLETED, write_mode=rc.WRITE_MODE_ENABLED, write_allowlist="pfKv6zwE")
    patches, _mocks = _reconcile_patches(run)
    _start(patches)
    try:
        with caplog.at_level("INFO"):
            app_main.main(["reconcile"])
    finally:
        _stop(patches)

    summary_lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Reconcile summary:")]
    assert len(summary_lines) == 1
    for key in ("cohort_evaluated", "not_allowlisted", "writes_attempted", "writes_succeeded", "writes_failed", "pfKv6zwE"):
        assert key in summary_lines[0], key


def test_reconcile_disabled_step_writes_no_report_and_exits_zero():
    patches, mocks = _reconcile_patches(rc.BobReconciliationRun(status=rc.STEP_DISABLED))
    _start(patches)
    try:
        exit_code = app_main.main(["reconcile"])
    finally:
        _stop(patches)

    assert exit_code == 0
    mocks["reconcile_report"].assert_not_called()


@pytest.mark.parametrize("status", [rc.STEP_FAILED, rc.STEP_BOB_SOURCE_UNAVAILABLE])
def test_reconcile_exits_nonzero_when_the_step_did_not_complete(status):
    patches, mocks = _reconcile_patches(rc.BobReconciliationRun(status=status, error="x"))
    _start(patches)
    try:
        exit_code = app_main.main(["reconcile"])
    finally:
        _stop(patches)

    assert exit_code == 1
    mocks["reconcile_report"].assert_called_once()  # still leaves a local artifact


def test_reconcile_report_failure_does_not_change_the_outcome():
    patches, _mocks = _reconcile_patches(rc.BobReconciliationRun(status=rc.STEP_COMPLETED), report_error=OSError("disk full"))
    _start(patches)
    try:
        exit_code = app_main.main(["reconcile"])
    finally:
        _stop(patches)

    assert exit_code == 0


def test_reconcile_step_exception_is_contained():
    patches, mocks = _reconcile_patches(None)
    mocks["reconcile"].side_effect = RuntimeError("hibob down")
    _start(patches)
    try:
        exit_code = app_main.main(["reconcile"])
    finally:
        _stop(patches)

    assert exit_code == 1
    assert mocks["reconcile_report"].call_args.args[0].status == rc.STEP_FAILED


def test_reconcile_is_a_registered_command_and_run_is_unchanged():
    assert app_main.COMMANDS["reconcile"] is app_main.cmd_reconcile
    assert app_main.COMMANDS["run"] is app_main.cmd_run
    assert "reconcile" in app_main.build_parser().parse_args(["reconcile"]).command


def test_main_returns_1_and_runs_nothing_when_schema_check_fails():
    with patch("app.main.config.validate"), \
         patch("app.main.verify_active_schema", side_effect=RuntimeError("current_schema() is None")), \
         patch("app.main.synchronization_service.sync_candidates") as mock_sync:
        assert app_main.main(["sync"]) == 1

    mock_sync.assert_not_called()

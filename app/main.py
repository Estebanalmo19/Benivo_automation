"""Benivo Automation entry point.

Usage:
    python -m app.main sync       -- synchronize candidates only
    python -m app.main classify   -- re-classify candidates only
    python -m app.main report     -- generate the operational report only (never posts, regardless of BENIVO_DRY_RUN)
    python -m app.main post       -- select + post eligible candidates (respects BENIVO_DRY_RUN), then report
    python -m app.main post --no-report-delivery
                                   -- same posting behavior; the local Excel report is still generated,
                                      but the Power Automate delivery attempt is skipped for this run only
    python -m app.main run        -- the full scheduled sequence: sync -> classify -> post ->
                                      enrichment retry (disabled unless BENIVO_ENRICHMENT_RETRY_SINCE
                                      and a Recruiter/Agency flag are set) ->
                                      HiBob date reconciliation (disabled unless
                                      HIBOB_RECONCILIATION_GO_LIVE_AT is set; Case date PATCH only
                                      with HIBOB_RECONCILIATION_WRITE_ENABLED=true + BENIVO_DRY_RUN=false
                                      + the case in HIBOB_RECONCILIATION_WRITE_APPLICATION_EIDS)
                                      -> report
    python -m app.main reconcile  -- ONLY the HiBob date reconciliation (no sync, classify or posting),
                                      same gates as in "run"; logs a summary and writes a local
                                      reconciliation report (never delivered to Power Automate)

"run" is what a cron/systemd timer on the VM should call. The last two
steps of "post"/"run" (post_log write + candidate status update) only
execute when BENIVO_DRY_RUN=false. See .env.example for every supported
setting, including the BENIVO_UAT_APPLICATION_EID safety override for a
single explicitly-confirmed candidate and BENIVO_APPROVED_BATCH_FILE for
a one-time explicit approved-batch override.
"""

import argparse
import logging
import sys
import uuid
from typing import Any, Dict, List, Optional

from app import config
from app.clients.database_client import verify_active_schema
from app.logging_config import configure_logging
from app.models.bob_reconciliation import STEP_COMPLETED, STEP_DISABLED, STEP_FAILED, BobReconciliationRun
from app.services import (
    bob_reconciliation_service,
    classification_service,
    enrichment_retry_service,
    posting_service,
    report_delivery_service,
    reporting_service,
    synchronization_service,
)

logger = logging.getLogger(__name__)


def _run_sync() -> Dict[str, Any]:
    metrics = synchronization_service.sync_candidates()
    logger.info("Sync metrics: %s", metrics)
    return metrics


def _run_classify() -> None:
    metrics = classification_service.classify_candidates()
    logger.info("Classification metrics: %s", metrics)


def _select_and_post(run_id: str, force_dry_run: Optional[bool] = None):
    """Returns (candidates, results, dry_run, posting_limit). force_dry_run=True is used by cmd_report() to guarantee it never posts."""
    dry_run = posting_service.is_dry_run() if force_dry_run is None else force_dry_run
    posting_limit = posting_service._get_max_candidates()

    candidates = posting_service.select_postable_candidates(limit=posting_limit)

    logger.info(
        "Selected %d candidate(s) for posting (mode=%s, limit=%d).",
        len(candidates),
        "DRY RUN" if dry_run else "SYNC",
        posting_limit,
    )
    logger.info("Selected application_eids: %s", [c.get("application_eid") for c in candidates])

    results = posting_service.post_candidates(candidates, dry_run=dry_run)

    if dry_run:
        logger.info("DRY RUN: no Benivo API call made, no post_log/candidate writes performed.")
        for preview in results:
            logger.info("Preview: %s", preview)
    else:
        success = already_exists = failed = suppressed = 0

        for candidate, result in zip(candidates, results):
            outcome = result.get("outcome")

            # No Benivo call was made (identical payload already permanently
            # rejected): nothing to audit, candidate status unchanged.
            if outcome == "suppressed":
                suppressed += 1
                continue

            posting_service.record_post_result(candidate, result, run_id=run_id)
            success += outcome == "success"
            already_exists += outcome == "already_exists"
            failed += outcome == "failed"

        logger.info(
            "Posting cycle finished: %d attempt(s) recorded (success=%d, already_exists=%d, failed=%d); "
            "%d suppressed (identical payload permanently rejected before, not resent).",
            len(results) - suppressed,
            success,
            already_exists,
            failed,
            suppressed,
        )

    return candidates, results, dry_run, posting_limit


def _run_enrichment_retry(run_id: str, dry_run: bool) -> Optional[Dict[str, Any]]:
    """
    Retry owed Recruiter/Agency enrichment for cases this automation created
    (see enrichment_retry_service.py). Runs after posting in "post"/"run"
    only -- never in "report". Disabled unless a flag and
    BENIVO_ENRICHMENT_RETRY_SINCE are set. Never raises: a failure here is
    logged and cannot affect posting, reconciliation or the report.
    """
    try:
        return enrichment_retry_service.retry_enrichment(run_id, dry_run)
    except Exception:
        logger.exception("Enrichment retry step failed; continuing.")
        return None


def _run_bob_reconciliation(run_id: str) -> BobReconciliationRun:
    """
    HiBob -> Benivo Start/End Date reconciliation (see
    bob_reconciliation_service.py). Runs after posting so a case created in
    this same run is compared immediately. Opted into by
    HIBOB_RECONCILIATION_GO_LIVE_AT; it only PATCHes Benivo when
    HIBOB_RECONCILIATION_WRITE_ENABLED=true AND BENIVO_DRY_RUN=false, and
    audits each PATCH under this run_id. A failure here -- malformed
    HIBOB_RECONCILIATION_GO_LIVE_AT, cohort query, HiBob source, anything
    unexpected -- is logged and reported as a FAILED step; it never raises,
    so it can never affect what sync/classify/post already did, nor stop
    the report from being generated and delivered.
    """
    try:
        return bob_reconciliation_service.reconcile_bob_dates(run_id)
    except Exception as exc:
        logger.exception("HiBob date reconciliation step failed; continuing to report.")
        return BobReconciliationRun(status=STEP_FAILED, error=f"{type(exc).__name__}: {str(exc)[:150]}")


def _generate_and_deliver_report(
    candidates: List[Dict[str, Any]],
    dry_run: bool,
    posting_limit: int,
    run_id: str,
    sync_metrics: Optional[Dict[str, Any]] = None,
    deliver: bool = True,
    bob_reconciliation: Optional[BobReconciliationRun] = None,
):
    """
    The single orchestration boundary for "generate a report, then attempt
    to deliver it": every command that produces a report (report/post/run)
    calls this once, so a generated report gets at most one Power Automate
    delivery attempt. Report generation and delivery are independent
    concerns -- a delivery failure (see report_delivery_service.py) never
    affects the return value or raises, so it can never roll back or alter
    anything this function's caller already did.

    deliver=False (confirmed 2026-09-08, UAT canary safeguard -- see
    cmd_post()'s --no-report-delivery flag) skips calling
    report_delivery_service.deliver_report() entirely -- the local Excel
    report is still generated exactly as before (Option A: report
    generation has no business side effects of its own, it only reads
    already-committed state, so keeping it gives a local reconciliation
    artifact after a canary even when delivery is suppressed). This is a
    run-scoped override, completely independent of, and never mutating,
    BENIVO_REPORT_DELIVERY_ENABLED -- when deliver=True (the default,
    unchanged from before this flag existed), deliver_report() is called
    exactly as always and still makes its own decision from that setting.
    """
    report_path, report_metrics = reporting_service.generate_reports(
        candidates, dry_run, posting_limit, run_id=run_id, sync_metrics=sync_metrics, bob_reconciliation=bob_reconciliation
    )
    logger.info("Report generated: %s", report_path)

    if not deliver:
        logger.info("REPORT_DELIVERY = DISABLED_FOR_THIS_RUN")
        return report_path

    report_delivery_service.deliver_report(report_path, run_id, report_metrics)

    return report_path


def cmd_sync(_args: argparse.Namespace) -> int:
    _run_sync()
    return 0


def cmd_classify(_args: argparse.Namespace) -> int:
    _run_classify()
    return 0


def cmd_report(_args: argparse.Namespace) -> int:
    """Never posts for real, regardless of BENIVO_DRY_RUN -- this command only ever produces a report."""
    run_id = str(uuid.uuid4())
    candidates, _results, dry_run, posting_limit = _select_and_post(run_id, force_dry_run=True)
    _generate_and_deliver_report(candidates, dry_run, posting_limit, run_id)
    return 0


def cmd_post(args: argparse.Namespace) -> int:
    """
    --no-report-delivery (confirmed 2026-09-08, UAT canary safeguard):
    posting behavior (selection, live safety gates, Create User, Case
    PATCH, post_log writes, candidate status) is completely unaffected --
    only whether the report this command always generates afterward is
    also delivered to Power Automate. See _generate_and_deliver_report()'s
    deliver parameter.
    """
    run_id = str(uuid.uuid4())
    candidates, _results, dry_run, posting_limit = _select_and_post(run_id)
    _run_enrichment_retry(run_id, dry_run)
    _generate_and_deliver_report(
        candidates, dry_run, posting_limit, run_id, deliver=not args.no_report_delivery
    )
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    run_id = str(uuid.uuid4())
    logger.info("Run started: run_id=%s", run_id)

    try:
        sync_metrics = _run_sync()
    except Exception:
        logger.error("Aborting: candidate synchronization failed, downstream steps will not run.")
        return 1

    try:
        _run_classify()
    except Exception:
        logger.error("Aborting: candidate classification failed, downstream steps will not run.")
        return 1

    candidates, _results, dry_run, posting_limit = _select_and_post(run_id)
    _run_enrichment_retry(run_id, dry_run)
    bob_reconciliation = _run_bob_reconciliation(run_id)
    _generate_and_deliver_report(
        candidates, dry_run, posting_limit, run_id, sync_metrics=sync_metrics, bob_reconciliation=bob_reconciliation
    )
    return 0


def cmd_reconcile(_args: argparse.Namespace) -> int:
    """
    Operational entry point for controlled validation (e.g. a one-case
    canary via HIBOB_RECONCILIATION_WRITE_APPLICATION_EIDS): runs ONLY the
    HiBob date reconciliation through the same service and the same five
    write gates as "run". Never syncs, classifies or posts candidates, and
    never delivers a report to Power Automate -- only a local Excel
    reconciliation report. Exit 1 if the step did not complete.
    """
    run_id = str(uuid.uuid4())
    logger.info("Reconcile started: run_id=%s", run_id)
    run = _run_bob_reconciliation(run_id)
    logger.info("Reconcile summary: %s", bob_reconciliation_service.summarize_run(run))

    if run.status != STEP_DISABLED:
        try:
            reporting_service.generate_reconciliation_report(run, run_id)
        except Exception:
            logger.exception("Reconciliation report generation failed (reconciliation result above is unaffected).")

    return 0 if run.status in (STEP_COMPLETED, STEP_DISABLED) else 1


COMMANDS = {
    "sync": cmd_sync,
    "classify": cmd_classify,
    "report": cmd_report,
    "post": cmd_post,
    "run": cmd_run,
    "reconcile": cmd_reconcile,
}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m app.main", description="Benivo Automation")
    parser.add_argument("command", choices=sorted(COMMANDS), help="Which step to run")
    # Only cmd_post() reads this (see its docstring) -- accepted globally
    # rather than via per-command subparsers, the smallest change that
    # supports "python -m app.main post --no-report-delivery" without
    # restructuring the existing flat single-positional-arg parser. Silently
    # unused by every other command.
    parser.add_argument(
        "--no-report-delivery",
        action="store_true",
        help="post only: still generates the local Excel report, but skips the Power Automate delivery attempt for this invocation.",
    )
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    configure_logging()

    try:
        config.validate()
    except RuntimeError as exc:
        logger.error("Configuration error: %s", exc)
        return 1

    args = build_parser().parse_args(argv)

    try:
        logger.info("Database schema: %s", verify_active_schema())
    except Exception as exc:
        logger.error("%s", exc)
        return 1

    try:
        return COMMANDS[args.command](args)
    except Exception:
        logger.exception("Fatal error running command %r.", args.command)
        return 1


if __name__ == "__main__":
    sys.exit(main())

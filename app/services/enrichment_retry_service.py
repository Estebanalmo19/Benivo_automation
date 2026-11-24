"""Idempotent retry of post-create Case enrichment (Recruiter, Recruitment Agency).

Inline enrichment (posting_service.post_single_candidate()) is attempted
once, right after a successful create-user. The candidate is POSTED from
then on and never re-selected for posting, so a transient Recruiter/Agency
failure would otherwise stay unresolved forever. This step, run after the
posting cycle, closes that gap -- per action, per case:

  SUCCESS audit row exists              -> nothing (never repeated)
  no SUCCESS (missing or FAILED before) -> re-evaluate the source data and,
                                           if complete, send it again

It never calls create-user or the user lookup, never touches
benivo.candidates (POSTED status is unchanged), and writes only the
enrichment's own post_log row (one transaction per attempt, so failures stay
isolated per case and action). Gates, all required for a real send: the
action's own feature flag, BENIVO_ENRICHMENT_RETRY_SINCE (cohort boundary),
and BENIVO_DRY_RUN=false. In dry run it only reports what it WOULD send.

ALREADY_EXISTS cases are deliberately never enriched (see
post_log_repository.get_enrichment_retry_cohort()): their caseId comes from
the user lookup's assignments[0], which is not proven to be the case this
automation intended (a returning user can hold several assignments), and
the case was created outside this automation, so Mobility may already
maintain Recruiter/Agency on it manually. Writing there would risk
patching the wrong case or overwriting human-entered data.
"""

import logging
from typing import Any, Callable, Dict, List, Optional, Tuple

from app import config
from app.clients import benivo_client
from app.models.domain import ACTION_UPDATE_CASE_RECRUITER, ACTION_UPDATE_CLIENT_FORM_AGENCY
from app.repositories import post_log_repository
from app.services import case_enrichment_service, posting_service

logger = logging.getLogger(__name__)

STATUS_DISABLED = "DISABLED"
STATUS_COMPLETED = "COMPLETED"


def _recruiter_ready(candidate: Dict[str, Any]) -> bool:
    recruiter, _ = case_enrichment_service.resolve_primary_recruiter(candidate.get("primary_recruiter"))
    return recruiter is not None


def _agency_ready(candidate: Dict[str, Any]) -> bool:
    return case_enrichment_service.resolve_agency_name(candidate.get("agency_name")) is not None


# (action, flag, source-data check for dry run, sender). The senders are the
# exact functions the inline path uses, so a retry builds the same payload.
_ACTIONS: Tuple[Tuple[str, Callable[[], bool], Callable[[Dict[str, Any]], bool], Callable[..., Optional[Dict[str, Any]]]], ...] = (
    (ACTION_UPDATE_CASE_RECRUITER, config.benivo_recruiter_sync_enabled, _recruiter_ready, posting_service.sync_recruiter),
    (ACTION_UPDATE_CLIENT_FORM_AGENCY, config.benivo_agency_sync_enabled, _agency_ready, posting_service.sync_agency),
)


def _empty_counts() -> Dict[str, int]:
    return {"cohort": 0, "succeeded": 0, "failed": 0, "skipped_no_source": 0, "would_send": 0, "audit_write_failed": 0}


def retry_enrichment(run_id: str, dry_run: bool) -> Dict[str, Any]:
    """
    Returns {"status", "reason"?, "actions": {action: counts}}. Raises only
    for a malformed BENIVO_ENRICHMENT_RETRY_SINCE, a cohort query failure or
    a token failure -- app.main isolates the whole step so none of those can
    affect posting or the report.
    """
    enabled = [entry for entry in _ACTIONS if entry[1]()]

    if not enabled:
        return {"status": STATUS_DISABLED, "reason": "no enrichment feature flag enabled", "actions": {}}

    since = config.benivo_enrichment_retry_since()

    if since is None:
        return {"status": STATUS_DISABLED, "reason": "BENIVO_ENRICHMENT_RETRY_SINCE is not set", "actions": {}}

    max_attempts = config.benivo_enrichment_max_attempts()
    access_token: Optional[str] = None
    summary: Dict[str, Dict[str, int]] = {}

    for action, _flag, source_ready, send in enabled:
        counts = summary.setdefault(action, _empty_counts())
        cohort: List[Dict[str, Any]] = post_log_repository.get_enrichment_retry_cohort(action, since, run_id, max_attempts)
        counts["cohort"] = len(cohort)

        for row in cohort:
            case_id = row["case_id"]

            if dry_run:
                key = "would_send" if source_ready(row) else "skipped_no_source"
                counts[key] += 1
                logger.info(
                    "DRY RUN enrichment retry: %s application_eid=%s caseId=%s -> %s (previous failures: %s)",
                    action, row["application_eid"], case_id, key, row.get("failed_attempts"),
                )
                continue

            if access_token is None:
                access_token = benivo_client.get_access_token()

            update = send(access_token, row, case_id)

            if update is None:
                counts["skipped_no_source"] += 1
                continue

            counts["succeeded" if update["success"] else "failed"] += 1

            if not update["success"]:
                logger.error(
                    "Enrichment retry %s failed for application_eid=%s (caseId=%s, http_status_code=%s): %s",
                    action, row["application_eid"], case_id, update["status_code"], update["error_message"],
                )

            try:
                post_log_repository.record_post_log_row(posting_service.build_enrichment_post_log_insert(run_id, row, update))
            except Exception:
                # Benivo may already hold the value; without the audit row the
                # next run re-sends it, which is harmless (same value, per-type
                # merge) -- logged loudly so it is not silent.
                counts["audit_write_failed"] += 1
                logger.exception(
                    "Enrichment retry %s for application_eid=%s was sent but its post_log row could not be written.",
                    action, row["application_eid"],
                )

    logger.info("Enrichment retry summary (dry_run=%s): %s", dry_run, summary)
    return {"status": STATUS_COMPLETED, "actions": summary}

"""Source freshness / extraction health for the operational report. Report-only: never blocks sync, posting or reconciliation.

Rules (see source_health_repository.py for what metadata each source has):
  - Extraction health is only ever HEALTHY when backed by real
    successful-run metadata (HiBob etl_run_history). It is FAILING when runs
    after the last success did not succeed, STALE when the last success is
    older than SOURCE_FRESHNESS_MAX_AGE_HOURS.
  - Jobvite has no run metadata: always UNVERIFIED, with an explicit
    warning. Its newest record change is shown as an indicator only, and a
    long gap is worded as "verify the ETL", never as a failure -- the
    absence of changed records is not proof the ETL stopped.
  - A metadata query that fails is UNAVAILABLE (health cannot be verified),
    never silently treated as healthy.
"""

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

from app import config
from app.repositories import source_health_repository

logger = logging.getLogger(__name__)

HEALTHY = "HEALTHY"
STALE = "STALE"
FAILING = "FAILING"
UNVERIFIED = "UNVERIFIED"
UNAVAILABLE = "UNAVAILABLE"

SOURCE_JOBVITE = "Jobvite"
SOURCE_HIBOB = "HiBob"


@dataclass
class SourceHealth:
    source: str
    table: str
    extraction_health: str
    last_successful_extraction_at: Optional[datetime] = None
    last_run_at: Optional[datetime] = None
    last_run_status: Optional[str] = None
    last_record_change_at: Optional[datetime] = None
    record_count: Optional[int] = None
    warning: Optional[str] = None


def _age_hours(moment: Optional[datetime], now: datetime) -> Optional[float]:
    if moment is None:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return (now - moment).total_seconds() / 3600


def evaluate_hibob(metadata: Dict[str, Any], now: datetime, max_age_hours: int) -> SourceHealth:
    health = SourceHealth(
        source=SOURCE_HIBOB,
        table=source_health_repository.HIBOB_EMPLOYEES_TABLE,
        extraction_health=HEALTHY,
        last_successful_extraction_at=metadata.get("last_success_started_at"),
        last_run_at=metadata.get("last_run_started_at"),
        last_run_status=metadata.get("last_run_status"),
        last_record_change_at=metadata.get("last_record_change_at"),
        record_count=metadata.get("record_count"),
    )

    if health.last_successful_extraction_at is None:
        health.extraction_health = UNVERIFIED
        health.warning = "No successful HiBob extraction is recorded in hibob_etl.etl_run_history -- health cannot be verified."
        return health

    failed_since_success = metadata.get("failed_runs_since_last_success") or 0

    if failed_since_success:
        health.extraction_health = FAILING
        health.warning = (
            f"{failed_since_success} HiBob extraction run(s) after the last success did not succeed "
            f"(latest status: {health.last_run_status}). HiBob data may be outdated."
        )
        return health

    age = _age_hours(health.last_successful_extraction_at, now)

    if age is not None and age > max_age_hours:
        health.extraction_health = STALE
        health.warning = f"Last successful HiBob extraction started {age:.0f}h ago (threshold {max_age_hours}h)."

    return health


def evaluate_jobvite(metadata: Dict[str, Any], now: datetime, max_age_hours: int) -> SourceHealth:
    health = SourceHealth(
        source=SOURCE_JOBVITE,
        table=source_health_repository.JOBVITE_APPLICATIONS_TABLE,
        extraction_health=UNVERIFIED,
        last_record_change_at=metadata.get("last_record_change_at"),
        record_count=metadata.get("record_count"),
    )
    warning = (
        "Jobvite extraction health cannot be verified: the source has no ETL run metadata. "
        "The newest application change is shown as an indicator only."
    )
    age = _age_hours(health.last_record_change_at, now)

    if health.last_record_change_at is None:
        warning += " No application change timestamp could be read."
    elif age is not None and age > max_age_hours:
        warning += (
            f" No Jobvite application change observed for {age:.0f}h (threshold {max_age_hours}h): this can be a "
            "quiet period or a stopped ETL -- verify the Jobvite ETL directly."
        )

    health.warning = warning
    return health


def _collect(
    source: str, table: str, fetch: Callable[[], Dict[str, Any]], evaluate: Callable[..., SourceHealth], now: datetime, max_age: int
) -> SourceHealth:
    try:
        metadata = fetch()
    except Exception as exc:
        logger.exception("Source health metadata for %s could not be read.", source)
        return SourceHealth(
            source=source,
            table=table,
            extraction_health=UNAVAILABLE,
            warning=f"Freshness metadata could not be read ({type(exc).__name__}) -- extraction health cannot be verified.",
        )
    return evaluate(metadata, now, max_age)


def collect_source_health(now: Optional[datetime] = None) -> List[SourceHealth]:
    """Jobvite then HiBob. Never raises."""
    now = now or datetime.now(timezone.utc)

    try:
        max_age = config.source_freshness_max_age_hours()
    except Exception:
        logger.exception("Invalid SOURCE_FRESHNESS_MAX_AGE_HOURS; using 36.")
        max_age = 36

    return [
        _collect(SOURCE_JOBVITE, source_health_repository.JOBVITE_APPLICATIONS_TABLE,
                 source_health_repository.get_jobvite_source_metadata, evaluate_jobvite, now, max_age),
        _collect(SOURCE_HIBOB, source_health_repository.HIBOB_EMPLOYEES_TABLE,
                 source_health_repository.get_hibob_source_metadata, evaluate_hibob, now, max_age),
    ]


def summarize(health: SourceHealth) -> str:
    """One-line Executive Summary value."""
    return health.extraction_health if not health.warning else f"{health.extraction_health} -- {health.warning}"


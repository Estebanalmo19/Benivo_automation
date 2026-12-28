#!/usr/bin/env python
"""
READ-ONLY reconciliation of the pre-go-live READY_TO_POST backlog against
Benivo -- see app/services/historical_reconciliation_service.py and
docs/HISTORICAL_RECONCILIATION.md.

For every backlog candidate (candidate_repository.
get_pre_go_live_backlog_for_lookup(BENIVO_GO_LIVE_AT)) it runs the SAME
fail-closed Production duplicate lookup posting uses
(benivo_client.find_user_by_email(): read-only, creates/changes nothing)
and classifies FOUND / NOT_FOUND / LOOKUP_FAILED.

What it does NOT do: no Create User, no Case PATCH, no database write of
any kind (SELECT only), no report delivery. The apply SQL it writes is a
PROPOSAL ending in ROLLBACK -- it is never executed by this script.

Outputs (in --output-dir, default REPORT_FOLDER or the repo root):
    historical_reconciliation_<ts>.csv          one row per candidate, email masked
    historical_reconciliation_<ts>_summary.json counts + parameters
    historical_reconciliation_<ts>_proposed_apply.sql   FOUND rows only, ROLLBACK

Usage:
    python scripts/reconcile_historical_candidates.py --confirm-read-only-lookups
    python scripts/reconcile_historical_candidates.py --confirm-read-only-lookups --limit 5 --delay-seconds 1
"""

import argparse
import csv
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import config  # noqa: E402
from app.clients import benivo_client  # noqa: E402
from app.clients.database_client import verify_active_schema  # noqa: E402
from app.logging_config import configure_logging  # noqa: E402
from app.repositories import candidate_repository  # noqa: E402
from app.services import historical_reconciliation_service as hr  # noqa: E402

FILENAME_PREFIX = "historical_reconciliation"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Read-only Benivo lookup for the pre-go-live backlog.")
    parser.add_argument(
        "--confirm-read-only-lookups",
        action="store_true",
        help="Required: acknowledges this calls the Benivo user-lookup endpoint (read-only) once per candidate.",
    )
    parser.add_argument("--limit", type=int, default=None, help="Only the first N backlog candidates (for a canary).")
    parser.add_argument("--delay-seconds", type=float, default=0.5, help="Pause between lookups (default 0.5).")
    parser.add_argument("--output-dir", default=None, help="Where to write the outputs.")
    return parser


def _output_dir(explicit: Optional[str]) -> Path:
    target = Path(explicit or config.report_folder() or Path(__file__).resolve().parent.parent)
    target.mkdir(parents=True, exist_ok=True)
    return target


def write_outputs(rows: List[dict], output_dir: Path, schema: str, go_live_at: datetime, timestamp: str) -> List[Path]:
    base = output_dir / f"{FILENAME_PREFIX}_{timestamp}"
    csv_path = base.with_suffix(".csv")
    summary_path = Path(f"{base}_summary.json")
    sql_path = Path(f"{base}_proposed_apply.sql")

    with csv_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=hr.RECONCILIATION_COLUMNS)
        writer.writeheader()
        for row in rows:
            writer.writerow({column: hr.format_value(row.get(column)) for column in hr.RECONCILIATION_COLUMNS})

    summary = {
        **hr.summarize(rows),
        "db_schema": schema,
        "go_live_at": go_live_at.isoformat(),
        "generated_at": timestamp,
        "note": "Read-only. No Benivo user was created or modified and no database row was written.",
    }
    summary_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    sql_path.write_text(
        hr.build_proposed_apply_sql(rows, schema=schema, run_label=f"historical-reconciliation-{timestamp}"),
        encoding="utf-8",
    )
    return [csv_path, summary_path, sql_path]


def main(argv: Optional[List[str]] = None) -> int:
    configure_logging()
    args = build_parser().parse_args(argv)

    if not args.confirm_read_only_lookups:
        print("Refusing to run without --confirm-read-only-lookups (one read-only Benivo lookup per candidate).")
        return 2

    config.validate()
    schema = verify_active_schema()
    environment = benivo_client.assert_environment_isolation()
    go_live_at = config.go_live_at()

    if go_live_at is None:
        print("BENIVO_GO_LIVE_AT is not set -- there is no pre-go-live backlog to reconcile.")
        return 2

    candidates = candidate_repository.get_pre_go_live_backlog_for_lookup(go_live_at)

    if args.limit is not None:
        candidates = candidates[: max(args.limit, 0)]

    print(f"Environment: {environment} | schema: {schema} | go-live: {go_live_at.isoformat()} | candidates: {len(candidates)}")

    rows: List[dict] = []
    if candidates:
        access_token = benivo_client.get_access_token()
        rows = hr.reconcile_candidates(
            candidates,
            lookup=lambda email: benivo_client.find_user_by_email(access_token, email),
            delay_seconds=args.delay_seconds,
        )

    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    paths = write_outputs(rows, _output_dir(args.output_dir), schema, go_live_at, timestamp)

    print(f"Summary: {hr.summarize(rows)}")
    for path in paths:
        print(f"Wrote {path}")

    return 0 if all(row["classification"] != hr.LOOKUP_FAILED for row in rows) else 1


if __name__ == "__main__":
    sys.exit(main())

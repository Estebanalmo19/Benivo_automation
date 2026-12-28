"""Read-only freshness metadata for the two external source tables this app depends on. Nothing here writes.

HiBob (hibob_etl): the ETL records every extraction in
hibob_etl.etl_run_history (target_table, status, started_at) -- real
successful-run metadata, already relied on by hibob_repository for
freshness. This is the only source with extraction health we can verify.

Jobvite (jv_arrise_data_schema.jobvite_applications): no ETL run-history
table is known for this source. What it does carry is each application's
own raw_payload.application.lastUpdatedDate (epoch milliseconds, set by
Jobvite when the application changes). That is a DATA-CHANGE indicator
only -- a quiet period with no changed applications is not an ETL failure,
and a stopped ETL (the 2026-12-21 password incident) looks the same as a
quiet period. source_health_service therefore never reports Jobvite
extraction as healthy; it reports it as unverifiable, with these
indicators attached.
"""

from typing import Any, Dict

from app.clients.database_client import db_cursor

HIBOB_EMPLOYEES_TABLE = "hibob_etl.employees"
JOBVITE_APPLICATIONS_TABLE = "jv_arrise_data_schema.jobvite_applications"

# Full-table aggregates over large jsonb rows: bounded so a slow source can
# never hang report generation (the caller reports UNAVAILABLE instead).
STATEMENT_TIMEOUT = "120s"

# In-progress runs are not failures (a report generated while the ETL is
# running must not flag FAILING). Any other non-SUCCESS status is.
HIBOB_IN_PROGRESS_STATUSES = ("RUNNING", "STARTED", "IN_PROGRESS")

HIBOB_RUNS_SQL = """
    WITH runs AS (
        SELECT status, started_at
        FROM hibob_etl.etl_run_history
        WHERE target_table = %(target_table)s
    ),
    last_success AS (
        SELECT MAX(started_at) AS started_at FROM runs WHERE status = 'SUCCESS'
    ),
    last_run AS (
        SELECT status, started_at FROM runs ORDER BY started_at DESC LIMIT 1
    )
    SELECT
        ls.started_at AS last_success_started_at,
        lr.started_at AS last_run_started_at,
        lr.status AS last_run_status,
        (
            SELECT COUNT(*)
            FROM runs r
            WHERE r.status <> 'SUCCESS'
              AND r.status <> ALL(%(in_progress_statuses)s)
              AND r.started_at > COALESCE(ls.started_at, '-infinity'::timestamptz)
        ) AS failed_runs_since_last_success
    FROM last_success ls
    LEFT JOIN last_run lr ON TRUE
"""

HIBOB_RECORDS_SQL = """
    SELECT COUNT(*) AS record_count, MAX(updated_at) AS last_record_change_at
    FROM hibob_etl.employees
"""

JOBVITE_RECORDS_SQL = """
    SELECT
        COUNT(*) AS record_count,
        to_timestamp(MAX(
            CASE WHEN (j.raw_payload->'application'->>'lastUpdatedDate') ~ '^[0-9]{1,15}$'
                 THEN (j.raw_payload->'application'->>'lastUpdatedDate')::bigint
            END
        ) / 1000.0) AS last_record_change_at
    FROM jv_arrise_data_schema.jobvite_applications j
"""


def get_hibob_source_metadata() -> Dict[str, Any]:
    """Latest run / latest successful run of the HiBob employees extraction, plus table size and newest row write."""
    with db_cursor() as cur:
        cur.execute(f"SET statement_timeout = '{STATEMENT_TIMEOUT}'")
        cur.execute(HIBOB_RUNS_SQL, {"target_table": HIBOB_EMPLOYEES_TABLE, "in_progress_statuses": list(HIBOB_IN_PROGRESS_STATUSES)})
        runs = dict(cur.fetchone() or {})
        cur.execute(HIBOB_RECORDS_SQL)
        records = dict(cur.fetchone() or {})
    return {**runs, **records}


def get_jobvite_source_metadata() -> Dict[str, Any]:
    """Jobvite application count and newest application change (lastUpdatedDate). No run metadata exists."""
    with db_cursor() as cur:
        cur.execute(f"SET statement_timeout = '{STATEMENT_TIMEOUT}'")
        cur.execute(JOBVITE_RECORDS_SQL)
        return dict(cur.fetchone() or {})

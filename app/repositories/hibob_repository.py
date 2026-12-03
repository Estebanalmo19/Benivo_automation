"""Read-only access to hibob_etl.employees (populated by the separate HiBob ETL). Nothing in this app ever writes HiBob data.

Columns confirmed 2026-10-20 against the HiBob field catalogue and real data
(see docs/PHASE1_ARCHITECTURE.md's HiBob Date Reconciliation section):
  raw_root_email             HiBob root.email -- the primary identity key.
  raw_home_privateemail      HiBob home.privateEmail ("Personal email") --
                             the fallback key for people created in
                             Jobvite/Benivo with a personal email whose
                             HiBob root email is corporate. Added by the ETL
                             2026-10-23. NOT unique across profiles.
                             Both keys are matched exactly (trim +
                             case-insensitive), never fuzzily; the identity
                             hierarchy lives in bob_reconciliation_service.
  hibob_root_id              stable HiBob profile id (unique in this table).
  raw_work_startdate         work.startDate ("Start date", type date), ISO
                             'YYYY-MM-DD' text (the hr_* twin is the same
                             date as 'DD/MM/YYYY').
  raw_employee_lastdayofwork employee.lastDayOfWork ("Last day of work" --
                             Mihai's "Last Working Day", type date), ISO
                             'YYYY-MM-DD' text; distinct from
                             internal.terminationDate.
  raw_work_employeeidincompany work.employeeIdInCompany ("Employee ID") --
                             the company's own Employee ID (e.g. '57549'),
                             what Benivo holds as Case employeeId. Text,
                             sent as-is (leading zeros preserved). Distinct
                             from hibob_root_id, HiBob's internal 19-digit
                             profile id, which is never sent to Benivo.

Freshness: the ETL upserts every profile HiBob returns (updated_at = run
time) but never deletes profiles HiBob stopped returning. in_latest_extract
marks rows refreshed by the latest SUCCESSFUL hibob_etl.employees run --
anything older is no longer a current HiBob profile. Derived from the ETL's
own audit table (hibob_etl.etl_run_history), not an arbitrary time window.

Only the columns needed are selected -- no names or other HiBob PII.
"""

from typing import Any, Dict, Iterable, List

from app.clients.database_client import db_cursor

PROFILES_BY_EMAIL_SQL = """
    WITH latest_extract AS (
        SELECT max(started_at) AS started_at
        FROM hibob_etl.etl_run_history
        WHERE target_table = 'hibob_etl.employees'
          AND status = 'SUCCESS'
    )
    SELECT 'ROOT_EMAIL' AS match_key,
           lower(trim(e.raw_root_email)) AS match_email,
           e.hibob_root_id,
           e.raw_work_startdate,
           e.raw_employee_lastdayofwork,
           e.raw_work_employeeidincompany,
           (e.updated_at >= le.started_at) AS in_latest_extract
    FROM hibob_etl.employees e
    CROSS JOIN latest_extract le
    WHERE lower(trim(e.raw_root_email)) = ANY(%(emails)s)
    UNION ALL
    SELECT 'PRIVATE_EMAIL' AS match_key,
           lower(trim(e.raw_home_privateemail)) AS match_email,
           e.hibob_root_id,
           e.raw_work_startdate,
           e.raw_employee_lastdayofwork,
           e.raw_work_employeeidincompany,
           (e.updated_at >= le.started_at) AS in_latest_extract
    FROM hibob_etl.employees e
    CROSS JOIN latest_extract le
    WHERE lower(trim(e.raw_home_privateemail)) = ANY(%(emails)s)
"""


def normalize_email(email: Any) -> str:
    """The single normalization used on BOTH sides of the match (mirrors the SQL's lower(trim(...)))."""
    return email.strip().lower() if isinstance(email, str) else ""


def get_profiles_by_emails(emails: Iterable[str]) -> Dict[str, List[Dict[str, Any]]]:
    """
    One batched query for the whole cohort. Returns normalized email ->
    EVERY matching profile row (current and stale, each carrying
    in_latest_extract and match_key ROOT_EMAIL / PRIVATE_EMAIL), so the
    caller can resolve identity and select deterministically and report
    what it ignored. A profile whose root and private email are both the
    input email appears once per key. Emails with no profile are absent.
    Blank emails are never queried, so a blank/null private email can
    never match.

    Raises RuntimeError when freshness cannot be determined (no successful
    ETL run recorded) -- fail closed rather than trust possibly-stale rows.
    """
    normalized = sorted({normalize_email(email) for email in emails} - {""})

    if not normalized:
        return {}

    with db_cursor() as cur:
        cur.execute(PROFILES_BY_EMAIL_SQL, {"emails": normalized})
        rows = [dict(row) for row in cur.fetchall()]

    if any(row.get("in_latest_extract") is None for row in rows):
        raise RuntimeError("HiBob freshness unknown: no successful hibob_etl.employees ETL run recorded.")

    profiles: Dict[str, List[Dict[str, Any]]] = {}

    for row in rows:
        profiles.setdefault(row["match_email"], []).append(row)

    return profiles

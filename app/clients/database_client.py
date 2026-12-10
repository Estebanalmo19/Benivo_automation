"""PostgreSQL connection primitives. No business queries here -- see app/repositories."""

from contextlib import contextmanager

import psycopg2
import psycopg2.extras

from app import config


def get_connection(autocommit: bool = True):
    # search_path = ONLY the configured schema (no "public", no "$user"):
    # unqualified application SQL resolves to benivo (UAT) or benivo_prod
    # (Production), and a missing schema makes every query fail instead of
    # silently resolving elsewhere. jv_arrise_data_schema/hibob_etl stay
    # explicitly qualified in SQL. pg_catalog is always searched implicitly.
    schema = config.validate_db_schema(config.DB_SCHEMA)
    conn = psycopg2.connect(
        host=config.DB_HOST,
        port=config.DB_PORT,
        dbname=config.DB_NAME,
        user=config.DB_USER,
        password=config.DB_PASSWORD,
        options=f"-c search_path={schema}",
    )
    conn.autocommit = autocommit
    return conn


def verify_active_schema() -> str:
    """
    Startup check: the session's current_schema() must be exactly
    config.DB_SCHEMA. current_schema() is NULL when the search_path schema
    does not exist (e.g. benivo_prod not created yet) -- raised here,
    before any sync/post work starts. Returns the active schema.
    """
    expected = config.validate_db_schema(config.DB_SCHEMA)
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT current_schema()")
            active = cur.fetchone()[0]
    finally:
        conn.close()

    if active != expected:
        raise RuntimeError(
            f"Database schema check failed: DB_SCHEMA={expected!r} but the session's current_schema() is "
            f"{active!r} (does the schema exist, and can DB_USER use it?)."
        )
    return active


@contextmanager
def db_cursor():
    """Single-statement, autocommit access. Not for multi-statement writes needing atomicity -- use transaction()."""
    conn = get_connection()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            yield cur
    finally:
        conn.close()


@contextmanager
def transaction():
    """Multi-statement write access: commits on success, rolls back the whole batch on any exception."""
    conn = get_connection(autocommit=False)
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            yield cur
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

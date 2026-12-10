"""benivo_prod baseline/provisioning artifacts (generated, never executed by tests)."""

import re
from pathlib import Path

import pytest

from scripts import generate_schema_baseline as gen
from scripts import migrate

ROOT = Path(__file__).resolve().parent.parent
BASELINE_DIR = ROOT / "migrations" / "baseline"
BASELINE = (BASELINE_DIR / "benivo_prod_baseline.sql").read_text(encoding="utf-8")
COPY = (BASELINE_DIR / "benivo_prod_copy_scope_history.sql").read_text(encoding="utf-8")
UAT_REF = re.compile(r"(?<![\w.])benivo\.[a-z_]")


@pytest.mark.parametrize(
    "source, expected",
    [
        ("nextval('benivo.candidates_id_seq'::regclass)", "nextval('benivo_prod.candidates_id_seq'::regclass)"),
        ('ON "benivo".post_log', "ON benivo_prod.post_log"),
        ("jv_arrise_data_schema.jobvite_applications", "jv_arrise_data_schema.jobvite_applications"),
        ("benivo_prod.post_log", "benivo_prod.post_log"),
        ("arrise.uat.benivo.com", "arrise.uat.benivo.com"),
    ],
)
def test_retarget_only_rewrites_benivo_schema_references(source, expected):
    assert gen.retarget(source) == expected


def test_baseline_never_references_uat_schema():
    assert UAT_REF.findall(BASELINE) == []


def test_baseline_is_atomic_and_refuses_existing_schema():
    assert BASELINE.count("BEGIN;") == 1 and BASELINE.rstrip().endswith("COMMIT;")
    assert "CREATE SCHEMA benivo_prod;" in BASELINE  # no IF NOT EXISTS: fails if it already exists
    assert "IF NOT EXISTS" not in BASELINE


def test_baseline_has_independent_sequences_owned_by_their_columns():
    for table in ("candidates", "post_log"):
        assert f"CREATE SEQUENCE benivo_prod.{table}_id_seq" in BASELINE
        assert f"nextval('benivo_prod.{table}_id_seq'::regclass)" in BASELINE
        assert f"ALTER SEQUENCE benivo_prod.{table}_id_seq OWNED BY benivo_prod.{table}.id;" in BASELINE
    assert "START WITH 1 " in BASELINE
    assert "setval" not in BASELINE  # never continues UAT's counters


def test_baseline_has_tables_constraints_indexes_trigger_and_function():
    for table in ("_schema_migrations", "candidates", "post_log", "scope_history"):
        assert f"CREATE TABLE benivo_prod.{table} (" in BASELINE
    for constraint in ("candidates_pkey", "candidates_application_eid_key", "post_log_pkey", "scope_history_pkey", "_schema_migrations_pkey"):
        assert f"ADD CONSTRAINT {constraint} " in BASELINE
    assert "CREATE UNIQUE INDEX ux_benivo_post_terminal_application_action ON benivo_prod.post_log" in BASELINE
    assert "'UPDATE_BOB_DATES'" in BASELINE  # migration 0011's predicate
    assert "CREATE INDEX ix_benivo_scope_history_first_seen ON benivo_prod.scope_history" in BASELINE
    assert "CREATE OR REPLACE FUNCTION benivo_prod.reject_scope_history_first_seen_update()" in BASELINE
    assert ("BEFORE UPDATE ON benivo_prod.scope_history FOR EACH ROW "
            "EXECUTE FUNCTION benivo_prod.reject_scope_history_first_seen_update()") in BASELINE


def test_baseline_records_every_migration_production_cannot_execute():
    # Each migration migrate.py refuses for benivo_prod (benivo-qualified)
    # must be pre-recorded, or provisioning could never complete. Fails if
    # a new benivo-qualified migration lands without regenerating.
    recorded = set(re.findall(r"\('(\d{4}_[\w]+\.sql)'\)", BASELINE))
    blocked = set()
    for path in (ROOT / "migrations").glob("*.sql"):
        try:
            migrate.assert_safe_for_schema(path.name, path.read_text(encoding="utf-8"), "benivo_prod")
        except RuntimeError:
            blocked.add(path.name)

    assert blocked
    assert blocked <= recorded


def test_baseline_contains_no_data_statements_besides_migration_history():
    assert re.findall(r"INSERT INTO (\S+)", BASELINE) == ["benivo_prod._schema_migrations"]
    assert "COPY " not in BASELINE


def test_migrate_runner_never_picks_up_baseline_files():
    assert all(path.parent == ROOT / "migrations" for path in migrate._migration_files())
    assert not any("benivo_prod" in path.name for path in migrate._migration_files())


def test_scope_history_copy_is_guarded_and_copies_only_scope_history():
    assert re.findall(r"INSERT INTO (\S+)", COPY) == ["benivo_prod.scope_history"]
    assert "first_seen_in_scope_at" in COPY
    assert "is not empty" in COPY and "copy mismatch" in COPY
    assert not re.search(r"\b(DELETE|UPDATE|TRUNCATE|DROP)\b", COPY)


@pytest.mark.parametrize("name", ["verify_benivo_prod.sql", "fingerprint_benivo.sql"])
def test_verification_scripts_are_read_only(name):
    sql = (BASELINE_DIR / name).read_text(encoding="utf-8")
    code = "\n".join(line for line in sql.splitlines() if not line.lstrip().startswith("--"))

    assert "READ ONLY" in code and code.rstrip().endswith("ROLLBACK;")
    assert not re.search(r"\b(INSERT|UPDATE|DELETE|TRUNCATE|DROP|ALTER|CREATE|COPY|GRANT)\b", code, re.IGNORECASE)


def test_provisioning_scripts_stop_on_first_error():
    for sql in (BASELINE, COPY):
        assert "\set ON_ERROR_STOP on" in sql
        assert sql.index("\set ON_ERROR_STOP on") < sql.index("BEGIN;")

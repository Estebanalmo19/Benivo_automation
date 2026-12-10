"""UAT/Production schema isolation: DB_SCHEMA (benivo | benivo_prod) applied
via the connection search_path; application SQL carries no schema qualifier."""

import pathlib
import re
from unittest.mock import MagicMock, patch

import pytest

from app import config
from app.clients import database_client

ROOT = pathlib.Path(__file__).resolve().parent.parent
UAT_QUALIFIER = re.compile(r"(?<![.\w])benivo\.[a-z_]", re.IGNORECASE)


@pytest.mark.parametrize("schema", ["benivo", "benivo_prod"])
def test_validate_db_schema_accepts_allowlisted(schema):
    assert config.validate_db_schema(schema) == schema


@pytest.mark.parametrize("schema", ["", "public", "BENIVO", "benivo_prod; DROP TABLE x", "benivo,public"])
def test_validate_db_schema_rejects_anything_else(schema):
    with pytest.raises(RuntimeError, match="DB_SCHEMA"):
        config.validate_db_schema(schema)


def test_validate_rejects_invalid_db_schema(monkeypatch):
    monkeypatch.setattr(config, "REQUIRED_SETTINGS", {"DB_HOST": "x"})
    monkeypatch.setattr(config, "BENIVO_GRANT_TYPE", "client_credentials")
    monkeypatch.setattr(config, "DB_SCHEMA", "public")

    with pytest.raises(RuntimeError, match="DB_SCHEMA"):
        config.validate()


def test_default_schema_is_uat():
    assert config.DEFAULT_DB_SCHEMA == "benivo"


@pytest.mark.parametrize("schema", ["benivo", "benivo_prod"])
def test_connection_search_path_is_only_the_configured_schema(monkeypatch, schema):
    monkeypatch.setattr(config, "DB_SCHEMA", schema)

    with patch("psycopg2.connect") as mock_connect:
        database_client.get_connection()

    assert mock_connect.call_args.kwargs["options"] == f"-c search_path={schema}"


def test_connection_refused_for_invalid_schema(monkeypatch):
    monkeypatch.setattr(config, "DB_SCHEMA", "public")

    with patch("psycopg2.connect") as mock_connect, pytest.raises(RuntimeError, match="DB_SCHEMA"):
        database_client.get_connection()

    mock_connect.assert_not_called()


def _connection_returning(current_schema):
    conn = MagicMock()
    conn.cursor.return_value.__enter__.return_value.fetchone.return_value = (current_schema,)
    return conn


def test_verify_active_schema_passes_when_current_schema_matches(monkeypatch):
    monkeypatch.setattr(config, "DB_SCHEMA", "benivo_prod")

    with patch("psycopg2.connect", return_value=_connection_returning("benivo_prod")):
        assert database_client.verify_active_schema() == "benivo_prod"


@pytest.mark.parametrize("active", [None, "benivo"])
def test_verify_active_schema_fails_when_schema_missing_or_different(monkeypatch, active):
    # current_schema() is NULL when the search_path schema does not exist.
    monkeypatch.setattr(config, "DB_SCHEMA", "benivo_prod")

    with patch("psycopg2.connect", return_value=_connection_returning(active)), \
         pytest.raises(RuntimeError, match="schema check failed"):
        database_client.verify_active_schema()


def test_application_code_has_no_hardcoded_uat_schema():
    offenders = []
    for folder in ("app", "scripts"):
        for path in (ROOT / folder).rglob("*.py"):
            if "__pycache__" in path.parts:
                continue
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if UAT_QUALIFIER.search(line) and "UAT_SCHEMA_QUALIFIER" not in line:
                    offenders.append(f"{path.relative_to(ROOT)}:{number}")

    assert offenders == []


def test_other_source_schemas_stay_qualified():
    # search_path holds only the automation schema, so Jobvite/HiBob must
    # always be referenced explicitly.
    sync_sql = (ROOT / "app" / "services" / "synchronization_service.py").read_text(encoding="utf-8")
    assert "jv_arrise_data_schema.jobvite_applications" in sync_sql


def test_migrate_refuses_uat_qualified_file_for_production():
    from scripts import migrate

    with pytest.raises(RuntimeError, match="benivo_prod"):
        migrate.assert_safe_for_schema("0006.sql", "DROP INDEX IF EXISTS benivo.ux_x;", "benivo_prod")


def test_migrate_allows_uat_qualified_file_for_uat_and_unqualified_anywhere():
    from scripts import migrate

    migrate.assert_safe_for_schema("0006.sql", "DROP INDEX IF EXISTS benivo.ux_x;", "benivo")
    migrate.assert_safe_for_schema("0012.sql", "ALTER TABLE post_log ADD COLUMN x TEXT; -- see arrise.uat.benivo.com", "benivo_prod")


def test_every_historical_migration_is_blocked_for_production():
    # 0001-0011 hardcode benivo. -- a fresh benivo_prod must come from the
    # baseline DDL, never from replaying these.
    from scripts import migrate

    historical = sorted((ROOT / "migrations").glob("00*.sql"))
    assert historical
    for path in historical:
        with pytest.raises(RuntimeError):
            migrate.assert_safe_for_schema(path.name, path.read_text(encoding="utf-8"), "benivo_prod")


def test_migrate_apply_stops_before_executing_unsafe_file(monkeypatch, tmp_path):
    from scripts import migrate

    (tmp_path / "0001_old.sql").write_text("ALTER TABLE benivo.post_log ADD COLUMN x TEXT;", encoding="utf-8")
    monkeypatch.setattr(migrate, "MIGRATIONS_DIR", tmp_path)
    monkeypatch.setattr(config, "DB_SCHEMA", "benivo_prod")
    conn = MagicMock()
    cur = conn.cursor.return_value
    cur.fetchall.return_value = []

    with patch.object(migrate, "get_connection", return_value=conn), pytest.raises(RuntimeError):
        migrate.apply_migrations()

    executed = [call.args[0] for call in cur.execute.call_args_list]
    assert not any("benivo.post_log" in sql for sql in executed)
    conn.rollback.assert_not_called()  # nothing was attempted

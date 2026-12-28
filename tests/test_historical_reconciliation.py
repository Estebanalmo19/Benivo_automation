"""Read-only historical (pre-go-live) reconciliation. Synthetic data only; no Benivo or DB call is made."""

import csv
import datetime
import importlib.util
import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from app.repositories import candidate_repository
from app.services import historical_reconciliation_service as hr

GO_LIVE_AT = datetime.datetime(2026, 12, 18, 16, 16, 27, tzinfo=datetime.timezone.utc)
CHECKED_AT = datetime.datetime(2026, 12, 28, 9, tzinfo=datetime.timezone.utc)

_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "reconcile_historical_candidates.py"
_spec = importlib.util.spec_from_file_location("reconcile_historical_candidates", _SCRIPT)
script = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(script)


def _candidate(eid, email):
    return {"application_eid": eid, "candidate_eid": f"C-{eid}", "email": email, "first_seen_in_scope_at": None}


def _lookups():
    return {
        "found@example.com": {"lookup_ok": True, "found": True, "status_code": 200, "benivo_user_id": 605372, "benivo_assignment_id": 1010644},
        "new@example.com": {"lookup_ok": True, "found": False, "status_code": 200},
        "flaky@example.com": {"lookup_ok": False, "found": False, "status_code": 500, "error": "HTTP 500: boom"},
    }


def _reconcile(candidates):
    lookups = _lookups()

    def lookup(email):
        if email == "crash@example.com":
            raise RuntimeError("socket")
        return lookups[email]

    return hr.reconcile_candidates(candidates, lookup=lookup, now=lambda: CHECKED_AT)


def test_classifies_found_not_found_and_lookup_failed():
    rows = _reconcile([
        _candidate("A", "found@example.com"),
        _candidate("B", "new@example.com"),
        _candidate("C", "flaky@example.com"),
        _candidate("D", "crash@example.com"),
        _candidate("E", None),
    ])
    by_eid = {r["application_eid"]: r for r in rows}

    assert by_eid["A"]["classification"] == hr.FOUND
    assert (by_eid["A"]["benivo_user_id"], by_eid["A"]["benivo_assignment_id"]) == (605372, 1010644)
    assert by_eid["B"]["classification"] == hr.NOT_FOUND
    assert by_eid["B"]["benivo_user_id"] is None
    for eid in ("C", "D", "E"):  # fail closed: never NOT_FOUND
        assert by_eid[eid]["classification"] == hr.LOOKUP_FAILED
        assert by_eid[eid]["lookup_error"]
    assert hr.summarize(rows) == {"total": 5, hr.FOUND: 1, hr.NOT_FOUND: 1, hr.LOOKUP_FAILED: 3}


def test_rows_never_contain_the_raw_email():
    rows = _reconcile([_candidate("A", "found@example.com")])
    assert "found@example.com" not in json.dumps(rows, default=str)
    assert rows[0]["email_masked"] != "found@example.com"


def test_proposed_sql_records_already_exists_never_success_and_ends_in_rollback():
    rows = _reconcile([_candidate("A", "found@example.com"), _candidate("B", "new@example.com"), _candidate("C", "flaky@example.com")])
    sql = hr.build_proposed_apply_sql(rows, schema="benivo_prod", run_label="historical-reconciliation-20261228T090000Z")

    assert sql.rstrip().endswith("ROLLBACK;  -- change to COMMIT only after approval")
    assert "COMMIT;" not in sql
    assert "SET LOCAL search_path = benivo_prod;" in sql
    assert "c.email, 'CREATE_USER', 'ALREADY_EXISTS', " in sql  # the inserted action/status
    assert "'CREATE_USER', 'SUCCESS'" not in sql  # SUCCESS only appears inside the terminal-status guard
    assert "-- A" in sql and "-- B" not in sql and "-- C" not in sql
    assert "'605372'" in sql and "1010644" in sql
    assert "@example.com" not in sql  # email copied from candidates inside the DB, never embedded
    assert "c.benivo_status = 'READY_TO_POST'" in sql
    assert "NOT EXISTS (SELECT 1 FROM post_log pl" in sql


def test_proposed_sql_rejects_unsafe_identifiers():
    rows = [{"application_eid": "x'; DROP TABLE post_log; --", "classification": hr.FOUND, "benivo_user_id": 1}]
    sql = hr.build_proposed_apply_sql(rows, schema="benivo_prod", run_label="label-1")
    assert "DROP TABLE" not in sql.split("-- SKIPPED")[0]
    assert "INSERT INTO" not in sql

    with pytest.raises(ValueError):
        hr.build_proposed_apply_sql([], schema="benivo_prod; DROP", run_label="x")
    with pytest.raises(ValueError):
        hr.build_proposed_apply_sql([], schema="benivo_prod", run_label="bad label")


def test_backlog_query_is_read_only_and_matches_backlog_rule():
    cursor = MagicMock()
    cursor.fetchall.return_value = []
    db = MagicMock()
    db.__enter__.return_value = cursor

    with patch.object(candidate_repository, "db_cursor", return_value=db):
        candidate_repository.get_pre_go_live_backlog_for_lookup(GO_LIVE_AT)

    sql, params = cursor.execute.call_args.args
    assert sql.strip().upper().startswith("SELECT")
    for keyword in ("INSERT", "UPDATE ", "DELETE", "ALTER"):
        assert keyword not in sql.upper()
    assert "LEFT JOIN scope_history" in sql
    assert "sh.first_seen_in_scope_at IS NULL OR sh.first_seen_in_scope_at < %(go_live_at)s" in sql
    assert "c.benivo_status = 'READY_TO_POST'" in sql
    assert params["go_live_at"] == GO_LIVE_AT


def test_script_refuses_without_confirmation(capsys):
    assert script.main([]) == 2
    assert "Refusing" in capsys.readouterr().out


def test_script_end_to_end_makes_no_writes(tmp_path, monkeypatch):
    monkeypatch.setattr(script.config, "validate", lambda: None)
    monkeypatch.setattr(script, "verify_active_schema", lambda: "benivo_prod")
    monkeypatch.setattr(script.benivo_client, "assert_environment_isolation", lambda: "production")
    monkeypatch.setattr(script.config, "go_live_at", lambda: GO_LIVE_AT)
    monkeypatch.setattr(
        script.candidate_repository,
        "get_pre_go_live_backlog_for_lookup",
        lambda go_live_at: [_candidate("A", "found@example.com"), _candidate("B", "new@example.com")],
    )
    monkeypatch.setattr(script.benivo_client, "get_access_token", lambda: "fake-token")
    lookups = _lookups()
    monkeypatch.setattr(script.benivo_client, "find_user_by_email", lambda token, email: lookups[email])

    forbidden = MagicMock(side_effect=AssertionError("write attempted"))
    monkeypatch.setattr(script.benivo_client, "create_user", forbidden)
    monkeypatch.setattr(script.benivo_client, "update_case", forbidden)

    exit_code = script.main(["--confirm-read-only-lookups", "--delay-seconds", "0", "--output-dir", str(tmp_path)])

    assert exit_code == 0
    csv_file = next(tmp_path.glob("*.csv"))
    rows = list(csv.DictReader(csv_file.open(encoding="utf-8")))
    assert {r["application_eid"]: r["classification"] for r in rows} == {"A": hr.FOUND, "B": hr.NOT_FOUND}
    assert "found@example.com" not in csv_file.read_text(encoding="utf-8")
    summary = json.loads(next(tmp_path.glob("*_summary.json")).read_text(encoding="utf-8"))
    assert summary["FOUND"] == 1 and summary["NOT_FOUND"] == 1
    assert next(tmp_path.glob("*_proposed_apply.sql")).read_text(encoding="utf-8").rstrip().endswith(
        "ROLLBACK;  -- change to COMMIT only after approval"
    )

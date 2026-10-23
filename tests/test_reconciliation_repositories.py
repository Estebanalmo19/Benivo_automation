"""Read-only cohort + HiBob repositories for the HiBob date reconciliation. db_cursor is always mocked."""

from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

from app.repositories import hibob_repository, reconciliation_repository

GO_LIVE = datetime(2026, 11, 1, tzinfo=timezone.utc)


def _fake_db_cursor(rows=None):
    cursor = MagicMock()
    cursor.fetchall.return_value = rows or []
    context_manager = MagicMock()
    context_manager.__enter__.return_value = cursor
    context_manager.__exit__.return_value = False
    return context_manager, cursor


def test_cohort_is_prospective_create_user_success_only():
    context_manager, cursor = _fake_db_cursor([{"application_eid": "A"}])

    with patch("app.repositories.reconciliation_repository.db_cursor", return_value=context_manager):
        rows = reconciliation_repository.get_reconciliation_cohort(GO_LIVE)

    sql, params = cursor.execute.call_args[0]
    assert rows == [{"application_eid": "A"}]
    assert params == {"action": "CREATE_USER", "status": "SUCCESS", "go_live_at": GO_LIVE, "posted_status": "POSTED"}
    assert "pl.action = %(action)s" in sql
    assert "pl.status = %(status)s" in sql
    assert "pl.posted_at >= %(go_live_at)s" in sql
    assert "c.benivo_status = %(posted_status)s" in sql
    assert "pl.benivo_assignment_id IS NOT NULL" in sql


def test_cohort_uses_create_user_row_identifiers_and_never_workflow_state():
    sql = reconciliation_repository.COHORT_SQL
    assert "pl.email" in sql and "pl.benivo_assignment_id" in sql and "pl.posted_at AS case_created_at" in sql
    assert "workflow_state" not in sql  # a Jobvite workflow move must never drop a case
    assert "ALREADY_EXISTS" not in sql  # cases we didn't create are never reconciled
    assert "sentDate" not in sql and "jobvite_applications" not in sql  # no unused Jobvite data carried
    assert "LIMIT" not in sql  # one CREATE_USER/SUCCESS row per application is guaranteed by the unique index


def test_cohort_ordering_is_deterministic():
    assert "ORDER BY pl.posted_at, pl.application_eid" in reconciliation_repository.COHORT_SQL


def test_hibob_query_skipped_for_empty_or_blank_emails():
    with patch("app.repositories.hibob_repository.db_cursor") as mock_cursor:
        assert hibob_repository.get_profiles_by_emails([]) == {}
        assert hibob_repository.get_profiles_by_emails([None, "", "  "]) == {}

    mock_cursor.assert_not_called()


def test_hibob_query_normalizes_dedupes_and_groups_all_matches():
    rows = [
        {"match_key": "ROOT_EMAIL", "match_email": "jane@example.com", "hibob_root_id": "1", "in_latest_extract": True},
        {"match_key": "PRIVATE_EMAIL", "match_email": "jane@example.com", "hibob_root_id": "2", "in_latest_extract": False},
        {"match_key": "PRIVATE_EMAIL", "match_email": "bob@example.com", "hibob_root_id": "3", "in_latest_extract": True},
    ]
    context_manager, cursor = _fake_db_cursor(rows)

    with patch("app.repositories.hibob_repository.db_cursor", return_value=context_manager):
        profiles = hibob_repository.get_profiles_by_emails([" Jane@Example.com", "jane@example.com", "bob@example.com"])

    _sql, params = cursor.execute.call_args[0]
    assert params == {"emails": ["bob@example.com", "jane@example.com"]}
    assert [r["hibob_root_id"] for r in profiles["jane@example.com"]] == ["1", "2"]  # every row returned; the service selects
    assert [r["match_key"] for r in profiles["jane@example.com"]] == ["ROOT_EMAIL", "PRIVATE_EMAIL"]  # key kept per row
    assert len(profiles["bob@example.com"]) == 1


def test_hibob_query_selects_only_needed_columns_and_exact_email_match():
    sql = hibob_repository.PROFILES_BY_EMAIL_SQL
    assert "FROM hibob_etl.employees" in sql
    assert "lower(trim(e.raw_root_email)) = ANY(%(emails)s)" in sql
    assert "lower(trim(e.raw_home_privateemail)) = ANY(%(emails)s)" in sql
    assert "'ROOT_EMAIL' AS match_key" in sql and "'PRIVATE_EMAIL' AS match_key" in sql
    assert "UNION ALL" in sql and sql.count("e.updated_at >= le.started_at") == 2  # freshness on both keys
    for column in ("e.hibob_root_id", "e.raw_work_startdate", "e.raw_employee_lastdayofwork", "in_latest_extract"):
        assert column in sql
    for unused in ("firstname", "surname", "fullname", "displayname", "ILIKE", "LIKE", "similarity", "originalstartdate",
                   "creationdatetime", "lifecyclestatus", "terminationdate", "hr_employee_lastdayofwork", "hr_home_privateemail"):
        assert unused not in sql


def test_hibob_freshness_comes_from_latest_successful_etl_run():
    sql = hibob_repository.PROFILES_BY_EMAIL_SQL
    assert "FROM hibob_etl.etl_run_history" in sql
    assert "target_table = 'hibob_etl.employees'" in sql
    assert "status = 'SUCCESS'" in sql
    assert "max(started_at)" in sql
    assert "e.updated_at >= le.started_at" in sql


def test_hibob_unknown_freshness_fails_closed():
    context_manager, _cursor = _fake_db_cursor([{"match_email": "jane@example.com", "hibob_root_id": "1", "in_latest_extract": None}])

    with patch("app.repositories.hibob_repository.db_cursor", return_value=context_manager):
        try:
            hibob_repository.get_profiles_by_emails(["jane@example.com"])
        except RuntimeError as exc:
            assert "no successful" in str(exc)
        else:
            raise AssertionError("expected RuntimeError")


def test_normalize_email():
    assert hibob_repository.normalize_email("  Jane@Example.COM ") == "jane@example.com"
    assert hibob_repository.normalize_email(None) == ""

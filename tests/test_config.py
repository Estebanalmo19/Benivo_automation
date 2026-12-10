import pytest

from app import config


def test_missing_required_settings_lists_only_unset_ones(monkeypatch):
    monkeypatch.setattr(config, "REQUIRED_SETTINGS", {"A": "value", "B": None, "C": ""})
    assert config.missing_required_settings() == ["B", "C"]


def test_validate_raises_naming_exact_missing_settings(monkeypatch):
    monkeypatch.setattr(config, "REQUIRED_SETTINGS", {"DB_HOST": None, "DB_PORT": "5432"})
    monkeypatch.setattr(config, "BENIVO_GRANT_TYPE", "client_credentials")

    with pytest.raises(RuntimeError, match="DB_HOST"):
        config.validate()


def test_validate_rejects_wrong_grant_type(monkeypatch):
    monkeypatch.setattr(config, "REQUIRED_SETTINGS", {"DB_HOST": "x", **{n: "https://externalapi.uat.benivo.com/x" for n in config.BENIVO_URL_SETTING_NAMES}})
    monkeypatch.setattr(config, "DB_SCHEMA", "benivo")
    monkeypatch.setattr(config, "BENIVO_GRANT_TYPE", "password")

    with pytest.raises(RuntimeError, match="client_credentials"):
        config.validate()


def test_validate_passes_when_everything_present(monkeypatch):
    monkeypatch.setattr(config, "REQUIRED_SETTINGS", {"DB_HOST": "x", **{n: "https://externalapi.uat.benivo.com/x" for n in config.BENIVO_URL_SETTING_NAMES}})
    monkeypatch.setattr(config, "DB_SCHEMA", "benivo")
    monkeypatch.setattr(config, "BENIVO_GRANT_TYPE", "client_credentials")

    config.validate()  # must not raise


def test_is_dry_run_defaults_true(monkeypatch):
    monkeypatch.delenv("BENIVO_DRY_RUN", raising=False)
    assert config.is_dry_run() is True


def test_is_dry_run_reads_fresh_each_call(monkeypatch):
    monkeypatch.setenv("BENIVO_DRY_RUN", "false")
    assert config.is_dry_run() is False
    monkeypatch.setenv("BENIVO_DRY_RUN", "true")
    assert config.is_dry_run() is True


def test_uat_application_eid_none_when_unset(monkeypatch):
    monkeypatch.delenv("BENIVO_UAT_APPLICATION_EID", raising=False)
    assert config.uat_application_eid() is None


def test_uat_application_eid_strips_whitespace(monkeypatch):
    monkeypatch.setenv("BENIVO_UAT_APPLICATION_EID", "  pCu0IxwQ  ")
    assert config.uat_application_eid() == "pCu0IxwQ"


def test_max_candidates_falls_back_on_invalid(monkeypatch):
    monkeypatch.setenv("BENIVO_MAX_CANDIDATES", "-3")
    assert config.max_candidates() == 1


def test_approved_batch_file_none_when_unset(monkeypatch):
    monkeypatch.delenv("BENIVO_APPROVED_BATCH_FILE", raising=False)
    assert config.approved_batch_file() is None


def test_approved_batch_file_strips_whitespace(monkeypatch):
    monkeypatch.setenv("BENIVO_APPROVED_BATCH_FILE", "  config/approved_batches/x.json  ")
    assert config.approved_batch_file() == "config/approved_batches/x.json"


def test_go_live_at_none_when_unset(monkeypatch):
    monkeypatch.delenv("BENIVO_GO_LIVE_AT", raising=False)
    assert config.go_live_at() is None


def test_go_live_at_parses_iso8601_z_suffix(monkeypatch):
    monkeypatch.setenv("BENIVO_GO_LIVE_AT", "2026-09-01T00:00:00Z")
    result = config.go_live_at()
    assert result.year == 2026 and result.month == 9 and result.day == 1
    assert result.tzinfo is not None


def test_go_live_at_raises_on_malformed_value(monkeypatch):
    monkeypatch.setenv("BENIVO_GO_LIVE_AT", "not-a-date")
    with pytest.raises(ValueError):
        config.go_live_at()




# --- HIBOB_RECONCILIATION_GO_LIVE_AT ------------------------------------------

@pytest.mark.parametrize("value", [None, "", "   "])
def test_hibob_reconciliation_go_live_at_unset_or_blank_is_disabled(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("HIBOB_RECONCILIATION_GO_LIVE_AT", raising=False)
    else:
        monkeypatch.setenv("HIBOB_RECONCILIATION_GO_LIVE_AT", value)
    assert config.hibob_reconciliation_go_live_at() is None


def test_hibob_reconciliation_go_live_at_parses_z_and_offset(monkeypatch):
    monkeypatch.setenv("HIBOB_RECONCILIATION_GO_LIVE_AT", "2026-11-01T00:00:00Z")
    result = config.hibob_reconciliation_go_live_at()
    assert (result.year, result.month, result.day) == (2026, 11, 1) and result.utcoffset().total_seconds() == 0

    monkeypatch.setenv("HIBOB_RECONCILIATION_GO_LIVE_AT", "2026-11-01T00:00:00+01:00")
    assert config.hibob_reconciliation_go_live_at().utcoffset().total_seconds() == 3600


@pytest.mark.parametrize("value", ["not-a-date", "2026-11-01T00:00:00"])
def test_hibob_reconciliation_go_live_at_rejects_malformed_or_naive(monkeypatch, value):
    monkeypatch.setenv("HIBOB_RECONCILIATION_GO_LIVE_AT", value)
    with pytest.raises(ValueError):
        config.hibob_reconciliation_go_live_at()


def test_hibob_reconciliation_go_live_is_independent_of_posting_go_live(monkeypatch):
    monkeypatch.setenv("BENIVO_GO_LIVE_AT", "2026-09-01T00:00:00Z")
    monkeypatch.delenv("HIBOB_RECONCILIATION_GO_LIVE_AT", raising=False)
    assert config.hibob_reconciliation_go_live_at() is None
    assert config.go_live_at() is not None

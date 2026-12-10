"""Benivo API environment <-> DB_SCHEMA cross-validation: UAT endpoints only
with benivo, Production endpoints only with benivo_prod, never mixed, and
unverified hosts rejected."""

from unittest.mock import MagicMock, patch

import pytest

from app import config
from app.clients import benivo_client

UAT = {
    "BENIVO_TOKEN_URL": "https://externalapi.uat.benivo.com/idm/v1/Token/OAuth2",
    "BENIVO_REFDATA_URL": "https://hubapi.uat.benivo.com/v3/api/user/refdata",
    "BENIVO_CREATE_USER_URL": "https://hubapi.uat.benivo.com/v3/api/user/create",
    "BENIVO_USER_LOOKUP_URL": "https://hubapi.uat.benivo.com/v3/api/user/userassignment",
    "BENIVO_CASE_URL": "https://externalapi.uat.benivo.com/clients/v1/Case",
}
# Illustrative only -- Production hosts are NOT verified, so tests that need
# them register these explicitly (see verified_production_hosts).
PROD = {name: url.replace(".uat.benivo.com", ".benivo.com") for name, url in UAT.items()}

CLIENT_ATTRS = {
    "BENIVO_TOKEN_URL": "TOKEN_URL",
    "BENIVO_REFDATA_URL": "REFDATA_URL",
    "BENIVO_CREATE_USER_URL": "CREATE_USER_URL",
    "BENIVO_USER_LOOKUP_URL": "USER_ASSIGNMENT_URL",
    "BENIVO_CASE_URL": "CASE_URL",
}


@pytest.fixture
def verified_production_hosts(monkeypatch):
    monkeypatch.setitem(
        config.BENIVO_ENVIRONMENT_HOSTS, config.ENV_PRODUCTION, frozenset({"externalapi.benivo.com", "hubapi.benivo.com"})
    )


# --- backward compatibility ---------------------------------------------------

def test_current_uat_configuration_is_valid_with_default_schema():
    assert config.validate_environment_isolation(UAT, "benivo") == "uat"
    assert config.DEFAULT_DB_SCHEMA == "benivo"


def test_uat_hosts_match_case_insensitively_and_explicit_443():
    urls = dict(UAT, BENIVO_CASE_URL="https://EXTERNALAPI.UAT.BENIVO.COM:443/clients/v1/Case")
    assert config.validate_environment_isolation(urls, "benivo") == "uat"


# --- environment <-> schema -------------------------------------------------------

def test_uat_endpoints_rejected_with_production_schema():
    with pytest.raises(RuntimeError, match="uat endpoints require DB_SCHEMA='benivo'"):
        config.validate_environment_isolation(UAT, "benivo_prod")


def test_production_endpoints_rejected_with_uat_schema(verified_production_hosts):
    # Never Production API writes against UAT operational tables.
    with pytest.raises(RuntimeError, match="production endpoints require DB_SCHEMA='benivo_prod'"):
        config.validate_environment_isolation(PROD, "benivo")


def test_production_endpoints_accepted_with_production_schema(verified_production_hosts):
    assert config.validate_environment_isolation(PROD, "benivo_prod") == "production"


# --- mixing / unverified hosts -------------------------------------------------------

@pytest.mark.parametrize("prod_setting", sorted(UAT))
def test_mixed_uat_and_production_endpoints_rejected(verified_production_hosts, prod_setting):
    urls = dict(UAT, **{prod_setting: PROD[prod_setting]})

    for schema in ("benivo", "benivo_prod"):
        with pytest.raises(RuntimeError, match="mix environments"):
            config.validate_environment_isolation(urls, schema)


def test_production_hosts_fail_until_verified():
    # Default code: no Production host is verified yet.
    assert config.BENIVO_ENVIRONMENT_HOSTS[config.ENV_PRODUCTION] == frozenset()

    with pytest.raises(RuntimeError, match="not a supported/verified Benivo host"):
        config.validate_environment_isolation(PROD, "benivo_prod")


@pytest.mark.parametrize(
    "url",
    [
        "https://externalapi.benivo.com.evil.example/clients/v1/Case",  # lookalike suffix
        "https://evil.example/?h=externalapi.uat.benivo.com",
        "https://uat.benivo.com/clients/v1/Case",  # not an allowlisted host
        "http://externalapi.uat.benivo.com/clients/v1/Case",  # not https
        "https://externalapi.uat.benivo.com:8443/clients/v1/Case",  # non-default port
        "https://user:pw@externalapi.uat.benivo.com/clients/v1/Case",  # credentials in URL
        "",
        None,
    ],
)
def test_unsupported_or_malformed_hosts_rejected(url):
    with pytest.raises(RuntimeError, match="BENIVO_CASE_URL"):
        config.validate_environment_isolation(dict(UAT, BENIVO_CASE_URL=url), "benivo")


def test_error_never_echoes_full_url_or_query():
    with pytest.raises(RuntimeError) as exc:
        config.validate_environment_isolation(dict(UAT, BENIVO_CASE_URL="https://evil.example/x?token=SECRET"), "benivo")

    assert "SECRET" not in str(exc.value)


def test_invalid_schema_still_rejected_first():
    with pytest.raises(RuntimeError, match="DB_SCHEMA must be one of"):
        config.validate_environment_isolation(UAT, "public")


# --- wiring: startup + every Benivo call -------------------------------------------

def test_validate_runs_environment_isolation(monkeypatch):
    monkeypatch.setattr(config, "REQUIRED_SETTINGS", dict(UAT, DB_HOST="x"))
    monkeypatch.setattr(config, "BENIVO_GRANT_TYPE", "client_credentials")
    monkeypatch.setattr(config, "DB_SCHEMA", "benivo_prod")

    with pytest.raises(RuntimeError, match="DB_SCHEMA='benivo'"):
        config.validate()


def test_validate_passes_for_current_uat_configuration(monkeypatch):
    monkeypatch.setattr(config, "REQUIRED_SETTINGS", dict(UAT, DB_HOST="x"))
    monkeypatch.setattr(config, "BENIVO_GRANT_TYPE", "client_credentials")
    monkeypatch.setattr(config, "DB_SCHEMA", "benivo")

    config.validate()


def _set_client_urls(monkeypatch, urls):
    for name, attr in CLIENT_ATTRS.items():
        monkeypatch.setattr(benivo_client, attr, urls[name])


def test_token_request_blocked_before_any_network_io_on_mismatch(monkeypatch, verified_production_hosts):
    _set_client_urls(monkeypatch, PROD)
    monkeypatch.setattr(config, "DB_SCHEMA", "benivo")  # UAT tables

    with patch("app.clients.benivo_client.requests.post") as mock_post, pytest.raises(RuntimeError, match="benivo_prod"):
        benivo_client.get_access_token()

    mock_post.assert_not_called()


def test_token_request_blocked_for_mixed_client_urls(monkeypatch, verified_production_hosts):
    _set_client_urls(monkeypatch, dict(UAT, BENIVO_CASE_URL=PROD["BENIVO_CASE_URL"]))
    monkeypatch.setattr(config, "DB_SCHEMA", "benivo")

    with patch("app.clients.benivo_client.requests.post") as mock_post, pytest.raises(RuntimeError, match="mix environments"):
        benivo_client.get_access_token()

    mock_post.assert_not_called()


def test_token_request_allowed_for_matching_uat_configuration(monkeypatch):
    _set_client_urls(monkeypatch, UAT)
    monkeypatch.setattr(config, "DB_SCHEMA", "benivo")
    response = MagicMock(status_code=200)
    response.json.return_value = {"access_token": "tok"}

    with patch("app.clients.benivo_client.requests.post", return_value=response):
        assert benivo_client.get_access_token() == "tok"

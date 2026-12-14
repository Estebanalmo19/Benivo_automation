from unittest.mock import patch

import pytest

import scripts.validate_environment_refdata as validator

PROD_ENV = {
    "DB_SCHEMA": "benivo_prod",
    "BENIVO_CLIENT_ID": "prod-client",
    "BENIVO_CLIENT_SECRET": "prod-secret-value",
    "BENIVO_GRANT_TYPE": "client_credentials",
    "BENIVO_TOKEN_URL": "https://externalapi.benivo.com/idm/v1/Token/OAuth2",
    "BENIVO_REFDATA_URL": "https://hubapi.benivo.com/v3/api/user/refdata",
    "BENIVO_CREATE_USER_URL": "https://hubapi.benivo.com/v3/api/user/create",
    "BENIVO_USER_LOOKUP_URL": "https://hubapi.benivo.com/v3/api/user/userassignment",
    "BENIVO_CASE_URL": "https://externalapi.benivo.com/clients/v1/Case",
}


def _write_env(tmp_path, values):
    path = tmp_path / "production.env"
    path.write_text("".join(f"{k}={v}\n" for k, v in values.items()), encoding="utf-8")
    return str(path)


def _full_refdata():
    return {
        "offices": [{"id": f"id-{i}", "officeName": name} for i, name in enumerate(validator.required_office_names())],
        "policies": [{"policy": name} for name in validator.required_policies()],
    }


# --- env file ---------------------------------------------------------------

def test_load_env_file_returns_only_required_settings(tmp_path):
    path = _write_env(tmp_path, {**PROD_ENV, "DB_PASSWORD": "x", "UNRELATED": "y"})
    assert validator.load_env_file(path) == PROD_ENV


def test_load_env_file_rejects_missing_keys_without_printing_values(tmp_path):
    values = dict(PROD_ENV)
    del values["BENIVO_CLIENT_ID"]
    values["BENIVO_CASE_URL"] = "  "
    path = _write_env(tmp_path, values)

    with pytest.raises(RuntimeError) as exc:
        validator.load_env_file(path)

    assert "BENIVO_CLIENT_ID" in str(exc.value) and "BENIVO_CASE_URL" in str(exc.value)
    assert "prod-secret-value" not in str(exc.value)


def test_load_env_file_rejects_missing_file(tmp_path):
    with pytest.raises(RuntimeError):
        validator.load_env_file(str(tmp_path / "nope.env"))


# --- catalog evaluation -------------------------------------------------------

def test_required_catalog_covers_every_rule_and_population():
    assert "UAE, RAK (ARRISE Live)" in validator.required_office_names()
    assert len(validator.required_office_names()) == len({r.office_name for r in validator.WORKPLACE_RULES})
    assert validator.required_policies() == sorted(
        ["Game Presenters and Shufflers", "RAK Operational Staff", "Tier 1", "Tier 3"]
    )


def test_all_found():
    refdata = _full_refdata()
    assert all(r["status"] == "FOUND" for r in validator.evaluate_offices(refdata))
    assert all(r["status"] == "FOUND" for r in validator.evaluate_policies(refdata))


def test_office_missing_ambiguous_without_id_and_case_variant():
    refdata = _full_refdata()
    offices = [o for o in refdata["offices"] if o["officeName"] not in ("Malta (ARRISE)", "Poland (ARRISE)", "Latvia (ARRISE)")]
    offices += [
        {"id": "a", "officeName": "Poland (ARRISE)"},
        {"id": "b", "officeName": "Poland (ARRISE)"},
        {"id": None, "officeName": "Latvia (ARRISE)"},
        {"id": "c", "officeName": "malta  (arrise)"},
    ]
    rows = {r["office_name"]: r for r in validator.evaluate_offices({"offices": offices})}

    assert rows["Poland (ARRISE)"]["status"] == "AMBIGUOUS"
    assert rows["Poland (ARRISE)"]["office_ids"] == ["a", "b"]
    assert rows["Latvia (ARRISE)"]["status"] == "MISSING"
    assert rows["Malta (ARRISE)"]["status"] == "MISSING"
    assert rows["Malta (ARRISE)"]["case_or_space_variants"] == ["malta  (arrise)"]


def test_policy_missing_and_malformed_refdata():
    rows = {r["policy"]: r["status"] for r in validator.evaluate_policies({"policies": [{"policy": "Tier 1"}, "Tier 3"]})}
    assert rows["Tier 1"] == "FOUND"
    assert rows["Tier 3"] == "MISSING"
    assert all(r["status"] == "MISSING" for r in validator.evaluate_offices({}))


# --- main ---------------------------------------------------------------------

def test_main_stops_before_any_http_on_invalid_env_file(tmp_path, capsys):
    values = dict(PROD_ENV)
    del values["DB_SCHEMA"]
    path = _write_env(tmp_path, values)

    with patch("app.clients.benivo_client.get_access_token") as token, patch.dict("os.environ", {}, clear=False):
        assert validator.main(["--env-file", path]) == 1

    token.assert_not_called()
    assert "no Benivo call made" in capsys.readouterr().out


def test_main_uses_only_token_and_refdata_and_never_prints_secrets(tmp_path, capsys):
    path = _write_env(tmp_path, PROD_ENV)

    with patch.dict("os.environ", {}, clear=False), \
         patch("app.clients.benivo_client.assert_environment_isolation", return_value="production"), \
         patch("app.clients.benivo_client.get_access_token", return_value="tok-123") as token, \
         patch("app.clients.benivo_client.get_refdata", return_value=_full_refdata()) as refdata, \
         patch("app.clients.benivo_client.create_user") as create_user, \
         patch("app.clients.benivo_client.update_case") as update_case, \
         patch("app.clients.benivo_client.find_user_by_email") as find_user:
        assert validator.main(["--env-file", path]) == 0

    token.assert_called_once()
    refdata.assert_called_once_with("tok-123")
    create_user.assert_not_called()
    update_case.assert_not_called()
    find_user.assert_not_called()

    out = capsys.readouterr().out
    assert "ENVIRONMENT = production" in out
    assert "WORKPLACES_FOUND = 16/16" in out
    assert "POPULATIONS_FOUND = 4/4" in out
    assert "prod-secret-value" not in out and "tok-123" not in out


def test_main_fails_closed_on_auth_error(tmp_path, capsys):
    path = _write_env(tmp_path, PROD_ENV)

    with patch.dict("os.environ", {}, clear=False), \
         patch("app.clients.benivo_client.assert_environment_isolation", return_value="production"), \
         patch("app.clients.benivo_client.get_access_token", side_effect=RuntimeError("Failed to obtain Benivo token: 401")), \
         patch("app.clients.benivo_client.get_refdata") as refdata:
        assert validator.main(["--env-file", path]) == 1

    refdata.assert_not_called()
    assert "Authentication/RefData failed" in capsys.readouterr().out


def test_main_returns_1_when_anything_missing(tmp_path):
    path = _write_env(tmp_path, PROD_ENV)
    refdata = _full_refdata()
    refdata["policies"] = refdata["policies"][1:]

    with patch.dict("os.environ", {}, clear=False), \
         patch("app.clients.benivo_client.assert_environment_isolation", return_value="production"), \
         patch("app.clients.benivo_client.get_access_token", return_value="t"), \
         patch("app.clients.benivo_client.get_refdata", return_value=refdata):
        assert validator.main(["--env-file", path]) == 1

"""Centralized environment-variable parsing and validation.

Reading env vars here is safe at import time (never raises) so unit tests
can import service modules freely without a configured environment. Actual
validation only happens when validate() is called explicitly -- main.py
calls it once at startup and exits clearly if required configuration is
missing. Never log the values of secret settings.

Required settings (DB_*, BENIVO_CLIENT_*) are read once as module-level
constants -- they should never change during a run. Execution-behavior
settings (BENIVO_DRY_RUN, BENIVO_MAX_CANDIDATES, etc.) are exposed as
functions that re-read the environment on every call, matching how they
always worked: this is what lets ops flip BENIVO_DRY_RUN for a single
invocation without restarting anything, and it's also what tests rely on
via monkeypatch.setenv() + calling the function again.
"""

import os
from datetime import datetime
from typing import Dict, FrozenSet, List, Mapping, Optional
from urllib.parse import urlsplit

from dotenv import load_dotenv

from app.utils.helpers import env_flag, env_positive_int

load_dotenv()

# --- Database (required, static) ---------------------------------------------
DB_HOST = os.getenv("DB_HOST")
DB_PORT = os.getenv("DB_PORT")
DB_NAME = os.getenv("DB_NAME")
DB_USER = os.getenv("DB_USER")
DB_PASSWORD = os.getenv("DB_PASSWORD")

# --- Database schema (optional, static) ---------------------------------------
# UAT and Production share one PostgreSQL database (cross-schema joins to
# jv_arrise_data_schema/hibob_etl require it) but never share automation
# state: UAT uses schema "benivo", Production "benivo_prod". Every
# connection's search_path is set to ONLY this schema (database_client),
# so application SQL is unqualified and a missing schema fails loudly
# instead of falling back to another one. Allowlisted -- it is interpolated
# into the connection options.
DEFAULT_DB_SCHEMA = "benivo"
ALLOWED_DB_SCHEMAS: FrozenSet[str] = frozenset({"benivo", "benivo_prod"})
DB_SCHEMA = (os.getenv("DB_SCHEMA") or DEFAULT_DB_SCHEMA).strip()

# --- Benivo API (required, static) --------------------------------------------
BENIVO_CLIENT_ID = os.getenv("BENIVO_CLIENT_ID")
BENIVO_CLIENT_SECRET = os.getenv("BENIVO_CLIENT_SECRET")
BENIVO_GRANT_TYPE = os.getenv("BENIVO_GRANT_TYPE")

# --- Benivo API endpoints (required, static) -----------------------------------
# Every Benivo HTTP endpoint the app calls is environment-driven -- see
# app/clients/benivo_client.py, which references these exclusively and never
# hardcodes a URL. Switching the whole app from UAT to Production is
# intended to be ONLY a matter of setting these five values (plus
# BENIVO_CLIENT_ID/SECRET) in .env; no Python source code should need to
# change. Production values are not yet confirmed as of 2026-08-21 -- see
# .env.example, which documents the current confirmed UAT values only.
BENIVO_TOKEN_URL = os.getenv("BENIVO_TOKEN_URL")
BENIVO_REFDATA_URL = os.getenv("BENIVO_REFDATA_URL")
BENIVO_CREATE_USER_URL = os.getenv("BENIVO_CREATE_USER_URL")
BENIVO_USER_LOOKUP_URL = os.getenv("BENIVO_USER_LOOKUP_URL")
BENIVO_CASE_URL = os.getenv("BENIVO_CASE_URL")

# --- Benivo environment <-> DB schema isolation --------------------------------
# Every Benivo endpoint must belong to ONE known environment, and that
# environment dictates DB_SCHEMA: UAT endpoints only with "benivo",
# Production endpoints only with "benivo_prod". Hosts are matched exactly
# (https, default port); any other host fails validation. Production hosts
# confirmed by Benivo (Andrew Spencer, 2026-12): the UAT hosts without ".uat".
ENV_UAT = "uat"
ENV_PRODUCTION = "production"
BENIVO_ENVIRONMENT_HOSTS: Dict[str, FrozenSet[str]] = {
    ENV_UAT: frozenset({"externalapi.uat.benivo.com", "hubapi.uat.benivo.com"}),
    ENV_PRODUCTION: frozenset({"externalapi.benivo.com", "hubapi.benivo.com"}),
}
ENVIRONMENT_DB_SCHEMA: Dict[str, str] = {ENV_UAT: "benivo", ENV_PRODUCTION: "benivo_prod"}
BENIVO_URL_SETTING_NAMES = (
    "BENIVO_TOKEN_URL",
    "BENIVO_REFDATA_URL",
    "BENIVO_CREATE_USER_URL",
    "BENIVO_USER_LOOKUP_URL",
    "BENIVO_CASE_URL",
)

REQUIRED_SETTINGS = {
    "DB_HOST": DB_HOST,
    "DB_PORT": DB_PORT,
    "DB_NAME": DB_NAME,
    "DB_USER": DB_USER,
    "DB_PASSWORD": DB_PASSWORD,
    "BENIVO_CLIENT_ID": BENIVO_CLIENT_ID,
    "BENIVO_CLIENT_SECRET": BENIVO_CLIENT_SECRET,
    "BENIVO_GRANT_TYPE": BENIVO_GRANT_TYPE,
    "BENIVO_TOKEN_URL": BENIVO_TOKEN_URL,
    "BENIVO_REFDATA_URL": BENIVO_REFDATA_URL,
    "BENIVO_CREATE_USER_URL": BENIVO_CREATE_USER_URL,
    "BENIVO_USER_LOOKUP_URL": BENIVO_USER_LOOKUP_URL,
    "BENIVO_CASE_URL": BENIVO_CASE_URL,
}


def missing_required_settings() -> List[str]:
    return [name for name, value in REQUIRED_SETTINGS.items() if not value]


def validate() -> None:
    """Call once at process startup. Raises RuntimeError naming exactly which settings are missing."""
    missing = missing_required_settings()

    if missing:
        raise RuntimeError(
            "Missing required configuration: " + ", ".join(missing) + ". "
            "Set these in your .env file (see .env.example) before running."
        )

    if BENIVO_GRANT_TYPE != "client_credentials":
        raise RuntimeError("BENIVO_GRANT_TYPE must be exactly 'client_credentials'.")

    validate_db_schema(DB_SCHEMA)
    validate_environment_isolation()


def benivo_url_settings() -> Dict[str, Optional[str]]:
    return {name: REQUIRED_SETTINGS.get(name) for name in BENIVO_URL_SETTING_NAMES}


def _benivo_url_environment(name: str, url: Optional[str]) -> str:
    """The environment a single Benivo URL belongs to; raises otherwise."""
    parts = urlsplit((url or "").strip())
    host = (parts.hostname or "").lower()

    if parts.scheme != "https" or parts.username or parts.password or parts.port not in (None, 443):
        raise RuntimeError(f"{name} must be a plain https:// Benivo URL.")

    for environment, hosts in BENIVO_ENVIRONMENT_HOSTS.items():
        if host in hosts:
            return environment

    raise RuntimeError(
        f"{name} host {host!r} is not a supported/verified Benivo host "
        f"(UAT: {sorted(BENIVO_ENVIRONMENT_HOSTS[ENV_UAT])}; "
        f"Production: {sorted(BENIVO_ENVIRONMENT_HOSTS[ENV_PRODUCTION])})."
    )


def validate_environment_isolation(
    urls: Optional[Mapping[str, Optional[str]]] = None, schema: Optional[str] = None
) -> str:
    """
    Cross-checks the Benivo endpoints against DB_SCHEMA and returns the
    environment ("uat"/"production"). Raises when any URL is unknown, the
    URLs mix environments, or DB_SCHEMA is not the environment's schema.
    Called by validate() at startup AND by benivo_client.get_access_token()
    before every token request, so no entry point can call Benivo with a
    mismatched configuration. Hosts only are reported, never full URLs.
    """
    urls = benivo_url_settings() if urls is None else urls
    schema = validate_db_schema(DB_SCHEMA if schema is None else schema)

    environments = {name: _benivo_url_environment(name, url) for name, url in urls.items()}
    distinct = set(environments.values())

    if len(distinct) != 1:
        raise RuntimeError(
            "Benivo endpoints mix environments: "
            + ", ".join(f"{name}={env}" for name, env in sorted(environments.items()))
            + "."
        )

    environment = distinct.pop()
    expected_schema = ENVIRONMENT_DB_SCHEMA[environment]

    if schema != expected_schema:
        raise RuntimeError(
            f"Benivo {environment} endpoints require DB_SCHEMA={expected_schema!r} (got {schema!r})."
        )

    return environment


def validate_db_schema(schema: str) -> str:
    if schema not in ALLOWED_DB_SCHEMAS:
        raise RuntimeError(
            f"DB_SCHEMA must be one of {sorted(ALLOWED_DB_SCHEMAS)} (got {schema!r})."
        )
    return schema


# --- Execution behavior (optional, dynamic -- read fresh every call) ---------

def is_dry_run() -> bool:
    return env_flag("BENIVO_DRY_RUN", default=True)


def max_candidates(default: int = 1) -> int:
    return env_positive_int("BENIVO_MAX_CANDIDATES", default=default)


def allow_reference_data_calls() -> bool:
    return env_flag("BENIVO_ALLOW_REFERENCE_DATA_CALLS", default=False)


def uat_application_eid() -> Optional[str]:
    raw = os.getenv("BENIVO_UAT_APPLICATION_EID")
    return raw.strip() if raw and raw.strip() else None


def approved_batch_file() -> Optional[str]:
    """
    Path to a one-time, version-controlled approved-application_eid batch
    artifact (see app.services.approved_batch_service) -- confirmed
    2026-09-08: a deliberate, separate mechanism from both
    BENIVO_UAT_APPLICATION_EID (a single explicit candidate) and
    BENIVO_GO_LIVE_AT (a time-based cutover). Unset by default -- while
    unset, posting_service.select_postable_candidates() applies no batch
    restriction at all (today's exact normal/UAT behavior, unchanged).
    """
    raw = os.getenv("BENIVO_APPROVED_BATCH_FILE")
    return raw.strip() if raw and raw.strip() else None


def go_live_at() -> Optional[datetime]:
    """
    Production go-live cutover, ISO 8601 (e.g. "2026-09-01T00:00:00Z").
    Unset by default -- while unset, candidate_repository.get_ready_candidates()
    applies no go-live filtering at all (today's exact behavior, nothing
    changes until this is deliberately set).

    Set this ONCE, at the actual go-live moment, and only AFTER the
    scope_history baseline backfill (see
    scripts/backfill_scope_history.py) has already been run -- otherwise
    every pre-existing backlog candidate would have no scope_history row
    yet and would be excluded from auto-posting forever, never becoming
    "Automatically Eligible" even after go-live, since a candidate is only
    ever inserted into scope_history once (see synchronization_service.py).
    A malformed value raises immediately rather than silently disabling the
    gate -- see app.config's own "fail clearly, never guess" convention.
    """
    raw = os.getenv("BENIVO_GO_LIVE_AT")

    if not raw or not raw.strip():
        return None

    return datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))


def hibob_reconciliation_go_live_at() -> Optional[datetime]:
    """
    HiBob -> Benivo date-reconciliation activation boundary, ISO 8601 (e.g.
    "2026-11-01T00:00:00Z"). Unset by default -- while unset, the
    reconciliation step does not run at all (no cohort query, no HiBob
    read, no Benivo lookup): today's exact behavior. Once set, ONLY cases
    whose CREATE_USER/SUCCESS post_log row has posted_at >= this timestamp
    are ever considered -- historical cases are never reconciled. See
    app/services/bob_reconciliation_service.py.

    Deliberately independent of BENIVO_GO_LIVE_AT (posting cutover): the
    two features activate at different moments. A timezone-less value is
    rejected rather than guessed. A malformed value raises ValueError,
    which app.main's reconciliation boundary reports as a failed
    reconciliation step -- it never disables the gate silently and never
    affects sync/classify/post/report.
    """
    raw = os.getenv("HIBOB_RECONCILIATION_GO_LIVE_AT")

    if not raw or not raw.strip():
        return None

    value = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))

    if value.tzinfo is None:
        raise ValueError("HIBOB_RECONCILIATION_GO_LIVE_AT must include a timezone (e.g. a trailing 'Z').")

    return value


def hibob_reconciliation_write_enabled() -> bool:
    """
    Reconciliation-specific Benivo write switch, default False. A real
    HiBob-driven Case date PATCH needs ALL of: HIBOB_RECONCILIATION_GO_LIVE_AT
    set, the case inside the prospective cohort, this flag true,
    BENIVO_DRY_RUN false, AND the application_eid authorized by
    HIBOB_RECONCILIATION_WRITE_APPLICATION_EIDS. BENIVO_DRY_RUN alone is deliberately not enough:
    candidate posting already runs with it false, so it cannot be the only
    guard on this separate write path. Only "true"/"1"/"yes" enable it.
    """
    return env_flag("HIBOB_RECONCILIATION_WRITE_ENABLED", default=False)


# The only token that authorizes reconciliation writes for EVERY eligible
# case (exact, case-sensitive). Blank/unset never means "all".
RECONCILIATION_WRITE_ALL = "ALL"


def hibob_reconciliation_write_application_eids() -> FrozenSet[str]:
    """
    Reconciliation write allowlist -- the 5th write gate. Comma-separated
    exact application_eids (each trimmed, case-sensitive, blanks dropped).
    Unset / empty / whitespace -> frozenset(): NO case may be written.
    The exact token "ALL" anywhere in the list -> frozenset({"ALL"}): every
    otherwise-eligible case may be written (explicit full rollout only).
    It only ever NARROWS writes: it never adds a case to the cohort.
    """
    raw = os.getenv("HIBOB_RECONCILIATION_WRITE_APPLICATION_EIDS") or ""
    tokens = frozenset(token.strip() for token in raw.split(",") if token.strip())

    if RECONCILIATION_WRITE_ALL in tokens:
        return frozenset({RECONCILIATION_WRITE_ALL})

    return tokens


def benivo_recruiter_sync_enabled() -> bool:
    """
    Default False. When true, a successful create-user is followed by a
    Case PATCH setting contactRolesByType.Recruiter from the candidate's
    assigned Jobvite recruiter -- see app/services/case_enrichment_service.py. Still
    gated by BENIVO_DRY_RUN (dry run never calls Benivo).
    """
    return env_flag("BENIVO_RECRUITER_SYNC_ENABLED", default=False)


def benivo_agency_sync_enabled() -> bool:
    """
    Default False. When true, a successful create-user is followed by a
    Case PATCH setting data.recruitmentAgency from candidates.agency_name
    (agency-sourced candidates only), verified by read-back -- see
    app/services/case_enrichment_service.py. Uses BENIVO_CASE_URL only.
    """
    return env_flag("BENIVO_AGENCY_SYNC_ENABLED", default=False)


def benivo_enrichment_retry_since() -> Optional[datetime]:
    """
    Enrichment retry cohort boundary, ISO 8601 WITH a timezone (e.g.
    "2026-12-01T00:00:00Z"). Unset by default -- while unset the retry step
    does not run at all (inline enrichment right after create-user is
    unaffected). Once set, only cases whose CREATE_USER/SUCCESS row has
    posted_at >= this value are retried: without a boundary, enabling a
    flag would back-fill every historical case (146 as of 2026-11-24) and
    could overwrite values Mobility set manually in Benivo. A malformed or
    timezone-less value raises ValueError (fails the retry step only).
    """
    raw = os.getenv("BENIVO_ENRICHMENT_RETRY_SINCE")

    if not raw or not raw.strip():
        return None

    value = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))

    if value.tzinfo is None:
        raise ValueError("BENIVO_ENRICHMENT_RETRY_SINCE must include a timezone (e.g. a trailing 'Z').")

    return value


def benivo_enrichment_max_attempts(default: int = 5) -> int:
    """
    Default 5. A case/action with this many FAILED audit rows is no longer
    retried automatically (a permanent 4xx would otherwise be re-sent every
    run forever); it stays visible in post_log for manual follow-up.
    """
    return env_positive_int("BENIVO_ENRICHMENT_MAX_ATTEMPTS", default=default)


def benivo_suppress_repeated_permanent_failures() -> bool:
    """
    Default True. A Create User whose most recent attempt failed ONLY with
    a permanent Benivo validation rejection (HTTP 400/422) is not resent
    while the payload is byte-for-byte identical -- see
    posting_failure_service.should_suppress_attempt(). A corrected payload,
    or any transient/ambiguous failure, always re-enables the attempt.
    Set false to resend identical payloads (e.g. after a Benivo-side fix).
    """
    return env_flag("BENIVO_SUPPRESS_REPEATED_PERMANENT_FAILURES", default=True)


def source_freshness_max_age_hours(default: int = 36) -> int:
    """
    Default 36. A source whose latest SUCCESSFUL extraction (or, for a
    source with no run metadata, latest observed record change) is older
    than this is flagged in the report's Source Health section. Report-only
    -- never blocks sync, posting or reconciliation.
    """
    return env_positive_int("SOURCE_FRESHNESS_MAX_AGE_HOURS", default=default)


def legacy_max_candidates(default: int = 1) -> int:
    """Fallback default for candidate_repository.get_ready_candidates() when no explicit limit is passed."""
    return env_positive_int("MAX_CANDIDATES", default=default)


def report_folder() -> Optional[str]:
    return os.getenv("REPORT_FOLDER") or None


def report_delivery_enabled() -> bool:
    return env_flag("BENIVO_REPORT_DELIVERY_ENABLED", default=False)


def report_webhook_url() -> Optional[str]:
    """The signed Power Automate trigger URL. Never log or return this value -- see report_delivery_service.py."""
    raw = os.getenv("BENIVO_REPORT_WEBHOOK_URL")
    return raw.strip() if raw and raw.strip() else None


def log_level() -> str:
    return os.getenv("LOG_LEVEL", "INFO").strip().upper() or "INFO"

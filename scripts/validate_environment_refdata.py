#!/usr/bin/env python
"""
READ-ONLY catalog validation of a Benivo environment's RefData: every
Workplace the automation can resolve to (office_resolution_service
.WORKPLACE_RULES) must exist as an exact officeName with an id, exactly
once, and every Population the automation can send (population_service)
must exist verbatim in refdata['policies'].

Unlike validate_ready_candidates_refdata.py this needs no candidates and
makes NO database call, so it works against an empty benivo_prod.

Configuration is process-local: --env-file is loaded into THIS process only
(never written anywhere), before app.config is imported. Every Benivo
credential/URL setting and DB_SCHEMA must be defined in that file itself,
so a missing key can never be silently filled from the UAT .env (which
app.config's load_dotenv() would otherwise do).

Allowed Benivo HTTP, and nothing else:
    POST BENIVO_TOKEN_URL   -- benivo_client.get_access_token()
    GET  BENIVO_REFDATA_URL -- benivo_client.get_refdata()

Prints hosts, office names/ids and policy names only -- never a secret,
token or full URL.

Usage:
    python scripts/validate_environment_refdata.py --env-file /path/to/production.env

Exit code 0 when every Workplace and Population is present; 1 otherwise or
on a configuration/authentication/RefData failure (fail closed).
"""

import argparse
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dotenv import dotenv_values  # noqa: E402

from app.services.office_resolution_service import WORKPLACE_RULES  # noqa: E402
from app.services.population_service import _VALID_POPULATION_VALUES  # noqa: E402

# Must come from --env-file itself (see module docstring).
REQUIRED_ENV_FILE_SETTINGS = (
    "DB_SCHEMA",
    "BENIVO_CLIENT_ID",
    "BENIVO_CLIENT_SECRET",
    "BENIVO_GRANT_TYPE",
    "BENIVO_TOKEN_URL",
    "BENIVO_REFDATA_URL",
    "BENIVO_CREATE_USER_URL",
    "BENIVO_USER_LOOKUP_URL",
    "BENIVO_CASE_URL",
)

BANNER = """\
================================================================
READ-ONLY REFDATA CATALOG VALIDATION
Allowed HTTP:
  POST BENIVO_TOKEN_URL   (authentication)
  GET  BENIVO_REFDATA_URL (reference data)
Benivo business writes: DISABLED
Database access:        NONE
================================================================\
"""


def required_office_names() -> List[str]:
    return sorted({rule.office_name for rule in WORKPLACE_RULES})


def required_policies() -> List[str]:
    return sorted(_VALID_POPULATION_VALUES)


def load_env_file(path: str) -> Dict[str, str]:
    """Values for REQUIRED_ENV_FILE_SETTINGS from the file; raises naming (never printing) missing keys."""
    if not Path(path).is_file():
        raise RuntimeError(f"Env file not found: {path}")

    values = dotenv_values(path)
    missing = [name for name in REQUIRED_ENV_FILE_SETTINGS if not (values.get(name) or "").strip()]

    if missing:
        raise RuntimeError("Env file does not define: " + ", ".join(missing) + ".")

    return {name: values[name].strip() for name in REQUIRED_ENV_FILE_SETTINGS}


def evaluate_offices(refdata: Dict[str, Any]) -> List[Dict[str, Any]]:
    """One row per required officeName: FOUND (exactly one entry with an id), MISSING or AMBIGUOUS."""
    offices = [o for o in refdata.get("offices") or [] if isinstance(o, dict)]
    results = []

    for name in required_office_names():
        matches = [o for o in offices if o.get("officeName") == name and o.get("id")]
        near = sorted(
            {
                o.get("officeName")
                for o in offices
                if isinstance(o.get("officeName"), str)
                and o.get("officeName") != name
                and " ".join(o["officeName"].split()).lower() == " ".join(name.split()).lower()
            }
        )
        status = "FOUND" if len(matches) == 1 else ("AMBIGUOUS" if matches else "MISSING")
        results.append(
            {
                "office_name": name,
                "status": status,
                "office_ids": [m["id"] for m in matches],
                "case_or_space_variants": near,
            }
        )

    return results


def evaluate_policies(refdata: Dict[str, Any]) -> List[Dict[str, Any]]:
    present = {p.get("policy") for p in refdata.get("policies") or [] if isinstance(p, dict)}
    return [{"policy": name, "status": "FOUND" if name in present else "MISSING"} for name in required_policies()]


def print_results(environment: str, hosts: List[str], offices: List[Dict[str, Any]], policies: List[Dict[str, Any]]) -> None:
    print(f"ENVIRONMENT = {environment}")
    print(f"HOSTS = {', '.join(hosts)}")

    print("\nWorkplaces (officeName -> id):")
    for row in offices:
        ids = ", ".join(row["office_ids"]) or "-"
        variants = f"  (case/space variant in refdata: {row['case_or_space_variants']})" if row["case_or_space_variants"] else ""
        print(f"  {row['status']:9s} {row['office_name']:28s} {ids}{variants}")

    print("\nPopulations (refdata policies):")
    for row in policies:
        print(f"  {row['status']:9s} {row['policy']}")

    office_ok = sum(1 for r in offices if r["status"] == "FOUND")
    policy_ok = sum(1 for r in policies if r["status"] == "FOUND")
    print(f"\nWORKPLACES_FOUND = {office_ok}/{len(offices)}")
    print(f"POPULATIONS_FOUND = {policy_ok}/{len(policies)}")


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--env-file", required=True, help="Environment file to validate (loaded into this process only).")
    args = parser.parse_args(argv)

    print(BANNER)

    try:
        os.environ.update(load_env_file(args.env_file))

        # Imported only now: app.config captures settings at import time.
        from app import config
        from app.clients import benivo_client

        environment = benivo_client.assert_environment_isolation()
    except RuntimeError as exc:
        print(f"Configuration error -- stopping, no Benivo call made: {exc}")
        return 1

    hosts = sorted({(urlsplit(url).hostname or "") for url in config.benivo_url_settings().values()})

    try:
        refdata = benivo_client.get_refdata(benivo_client.get_access_token())
    except Exception as exc:  # noqa: BLE001 -- report and stop; never retry elsewhere
        print(f"ENVIRONMENT = {environment}\nAuthentication/RefData failed -- stopping: {exc}")
        return 1

    offices = evaluate_offices(refdata)
    policies = evaluate_policies(refdata)
    print_results(environment, hosts, offices, policies)

    all_found = all(r["status"] == "FOUND" for r in offices + policies)
    return 0 if all_found else 1


if __name__ == "__main__":
    sys.exit(main())

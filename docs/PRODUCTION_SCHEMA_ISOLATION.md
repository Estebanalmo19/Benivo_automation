# UAT / Production schema isolation

UAT and Production share one PostgreSQL database (the sync and HiBob steps
join `jv_arrise_data_schema` and `hibob_etl` directly) but never share
automation state:

| Environment | `DB_SCHEMA`   | Tables                                                        |
|-------------|---------------|---------------------------------------------------------------|
| UAT         | `benivo`      | candidates, post_log, scope_history, _schema_migrations       |
| Production  | `benivo_prod` | same structure, own sequences, own data                        |

## How it works

- `DB_SCHEMA` (default `benivo`) is allowlisted in `app/config.py`.
- `database_client.get_connection()` sets `search_path` to **only** that
  schema. Application SQL is unqualified; `jv_arrise_data_schema` and
  `hibob_etl` stay explicitly qualified.
- `app.main` and `scripts/migrate.py` check `current_schema()` at startup.
  It is NULL when the schema does not exist, so a missing `benivo_prod`
  stops the run before any sync or post.
- Migrations 0001–0011 hardcode `benivo.` and are kept as the historical
  record of the UAT schema. `migrate.py` refuses to apply any file containing
  `benivo.` to another schema. New migrations (0012+) must be unqualified.
- Benivo endpoints and `DB_SCHEMA` are cross-checked (`config.validate_environment_isolation`)
  at startup and before every Benivo token request: UAT hosts only with
  `benivo`, Production hosts only with `benivo_prod`, no mixing, and only
  allowlisted hosts (`BENIVO_ENVIRONMENT_HOSTS` in `app/config.py`, exact
  match, https, default port).

## Benivo endpoints per environment

Production hosts confirmed by Benivo (Andrew Spencer, 2026-12): same API
paths as UAT, without `.uat`. Allowlisted hosts — UAT:
`externalapi.uat.benivo.com`, `hubapi.uat.benivo.com`; Production:
`externalapi.benivo.com`, `hubapi.benivo.com`. All five URLs must belong to
the same environment.

| Setting                  | UAT (`DB_SCHEMA=benivo`)                                     | Production (`DB_SCHEMA=benivo_prod`)                    |
|--------------------------|--------------------------------------------------------------|---------------------------------------------------------|
| `BENIVO_TOKEN_URL`       | `https://externalapi.uat.benivo.com/idm/v1/Token/OAuth2`     | `https://externalapi.benivo.com/idm/v1/Token/OAuth2`    |
| `BENIVO_REFDATA_URL`     | `https://hubapi.uat.benivo.com/v3/api/user/refdata`          | `https://hubapi.benivo.com/v3/api/user/refdata`         |
| `BENIVO_CREATE_USER_URL` | `https://hubapi.uat.benivo.com/v3/api/user/create`           | `https://hubapi.benivo.com/v3/api/user/create`          |
| `BENIVO_USER_LOOKUP_URL` | `https://hubapi.uat.benivo.com/v3/api/user/userassignment`   | `https://hubapi.benivo.com/v3/api/user/userassignment`  |
| `BENIVO_CASE_URL`        | `https://externalapi.uat.benivo.com/clients/v1/Case`         | `https://externalapi.benivo.com/clients/v1/Case`        |

## Provisioning artifacts (`migrations/baseline/`, not run by `migrate.py`)

| File | Purpose | Writes? |
|------|---------|---------|
| `benivo_prod_baseline.sql` | Schema, tables, new sequences (start 1, owned by their columns), constraints, indexes, trigger function, trigger; records 0001–0011 in `benivo_prod._schema_migrations` without executing them. One transaction, `ON_ERROR_STOP`; fails and rolls back if the schema exists. | DDL |
| `verify_benivo_prod.sql` | Structural diff `benivo` vs `benivo_prod`, independence checks, migration/empty-data summary. Read-only transaction. | None |
| `fingerprint_benivo.sql` | Row counts + content hashes + sequence positions + structure hash of `benivo` (hashes only, no row contents). Read-only. | None |
| `benivo_prod_copy_scope_history.sql` | Copies `scope_history` only. **Run only at the actual cutover**, so candidates entering scope until go-live are included. | Data |

`benivo_prod_baseline.sql` is generated read-only from the catalog:
`python scripts/generate_schema_baseline.py`. Regenerate it if any migration
is applied to `benivo` before provisioning (`tests/test_schema_baseline.py`
fails if a benivo-qualified migration is not recorded in it).

## Phase 2 — provisioning `benivo_prod` (Ubuntu VM, explicit approval)

**Status: done on VM1** — `benivo_prod` exists with 11 migration records and
no candidates, post_log or scope_history rows.

Creates the empty `benivo_prod` schema only. No data is copied;
`candidates`, `post_log` and `scope_history` stay empty. Nothing switches to
Production: no `.env`, credential or flag changes.

The VM's working tree stays on `master` (the running UAT automation). The
files are read from the feature branch with `git show`, never checked out.
psql/pg_dump prompt for the password (or use `~/.pgpass`); never export it.

```bash
# --- 0. Session setup (no secrets) ------------------------------------------
export PGHOST=127.0.0.1 PGPORT=5432 PGUSER="<DB_USER>" PGDATABASE="<DB_NAME>"   # same values as the VM .env
REPO=~/Benivo                                   # adjust to the VM checkout path
BRANCH=origin/feature/benivo-production-readiness
WORK=~/benivo_prod_provisioning_$(date +%Y%m%d_%H%M%S)
mkdir -p "$WORK" && chmod 700 "$WORK"
git -C "$REPO" fetch origin feature/benivo-production-readiness
for f in benivo_prod_baseline.sql verify_benivo_prod.sql fingerprint_benivo.sql; do
  git -C "$REPO" show "$BRANCH:migrations/baseline/$f" > "$WORK/$f"
done
sha256sum "$WORK"/*.sql
pg_dump --version; psql -X -At -c "select version()"   # pg_dump must be >= server (16.x)
psql -X -At -c "select count(*) from pg_namespace where nspname='benivo_prod'"   # expect 0

# --- 1. Pause UAT automation (whichever scheduler is in use) ----------------
sudo systemctl stop benivo-automation.timer      # or comment out the cron line
systemctl is-active benivo-automation.service    # repeat until "inactive"

# --- 2. Back up the benivo schema --------------------------------------------
pg_dump --schema=benivo --format=custom --no-owner --no-privileges -f "$WORK/benivo_backup.dump"
pg_dump --schema=benivo --schema-only --no-owner --no-privileges -f "$WORK/benivo_schema_before.sql"
pg_restore --list "$WORK/benivo_backup.dump" | grep -c "TABLE DATA"   # expect 4
chmod 600 "$WORK"/*                               # the dump contains candidate data: keep on the VM only
psql -X -At -f "$WORK/fingerprint_benivo.sql" > "$WORK/benivo_fingerprint_before.txt"

# --- 3. (Recommended) rehearsal on a disposable cluster ---------------------
# Throwaway cluster on port 5499, structure + migration history only (no
# candidate data). Validates the real SQL, including the "already exists" failure.
sudo pg_createcluster 16 provtest --port 5499 --start
sudo -u postgres createdb -p 5499 provtest
P="sudo -u postgres psql -X -p 5499 -d provtest -v ON_ERROR_STOP=1"
$P < "$WORK/benivo_schema_before.sql"
pg_restore --data-only --schema=benivo --table=_schema_migrations -f - "$WORK/benivo_backup.dump" | $P
$P < "$WORK/benivo_prod_baseline.sql"                   # expect ... COMMIT
$P < "$WORK/benivo_prod_baseline.sql"; echo "exit=$?"   # expect ERROR schema "benivo_prod" already exists, exit=3
$P < "$WORK/verify_benivo_prod.sql"                     # sections 1-3: 0 rows; summary 11/11, 0 data rows
sudo pg_dropcluster 16 provtest --stop

# --- 4. Provision benivo_prod (operational) -----------------------------------
psql -X -v ON_ERROR_STOP=1 -f "$WORK/benivo_prod_baseline.sql" 2>&1 | tee "$WORK/provision.log"
#   expect: BEGIN, CREATE SCHEMA, CREATE SEQUENCE x2, CREATE TABLE x4, ALTER ..., CREATE INDEX x2,
#           CREATE FUNCTION, CREATE TRIGGER, INSERT 0 11, COMMIT -- and no ERROR

# --- 5. Verify benivo_prod ------------------------------------------------------
psql -X -f "$WORK/verify_benivo_prod.sql" 2>&1 | tee "$WORK/verify.txt"
#   sections 1-3: "(0 rows)" each
#   summary: uat_migrations=11 prod_migrations=11 migrations_missing_in_prod=0
#            prod_candidates=0 prod_post_log=0 prod_scope_history=0
#            prod_candidates_seq=1 prod_candidates_seq_used=f
psql -X -c '\dt benivo_prod.*' -c '\ds benivo_prod.*' -c '\di benivo_prod.*' \
        -c '\d benivo_prod.scope_history' -c 'select filename from benivo_prod._schema_migrations order by 1'
#   expect 4 tables, 2 sequences (benivo_prod.*_id_seq), 7 indexes, trigger
#   trg_scope_history_first_seen_immutable -> benivo_prod.reject_scope_history_first_seen_update()

# --- 6. Confirm benivo is unchanged ---------------------------------------------
psql -X -At -f "$WORK/fingerprint_benivo.sql" > "$WORK/benivo_fingerprint_after.txt"
diff "$WORK/benivo_fingerprint_before.txt" "$WORK/benivo_fingerprint_after.txt" && echo "benivo data UNCHANGED"
pg_dump --schema=benivo --schema-only --no-owner --no-privileges -f "$WORK/benivo_schema_after.sql"
diff "$WORK/benivo_schema_before.sql" "$WORK/benivo_schema_after.sql" && echo "benivo structure UNCHANGED"

# --- 7. Resume UAT automation ---------------------------------------------------
sudo systemctl start benivo-automation.timer     # or restore the cron line
```

The running UAT code (master) schema-qualifies `benivo.` and is unaffected
by the new schema. Rollback, if needed and approved:
`psql -X -c 'DROP SCHEMA benivo_prod CASCADE'` (touches only `benivo_prod`).

### Known, expected verify difference: `ux_benivo_post_terminal_application_action`

Section 2 of `verify_benivo_prod.sql` reports this index once on each side.
This is a deparse artifact, not a structural difference. `benivo` was
created from `status IN ('SUCCESS', 'ALREADY_EXISTS')` (migration 0011),
which PostgreSQL stores as `= ANY ((ARRAY['SUCCESS'::varchar, ...])::text[])`.
`benivo_prod` was created from that deparsed text, which re-parses to
`= ANY (ARRAY[('SUCCESS'::varchar)::text, ...])`. Columns, uniqueness,
validity and the `action <> 'UPDATE_BOB_DATES'` clause are identical.
Checked read-only on 2026-12-14: both predicates evaluated over all 876
`benivo.post_log` rows plus NULL, case and whitespace edge cases gave
0 disagreements. No `ON CONFLICT` targets `post_log`. No change to
`benivo_prod` is needed.

## Cutover procedure

See [PRODUCTION_DEPLOYMENT.md](PRODUCTION_DEPLOYMENT.md): separate
checkout, env file and systemd units, read-only pre-flight
(`scripts/validate_environment_refdata.py`), the `scope_history` copy, and
dry run / canary / enable.

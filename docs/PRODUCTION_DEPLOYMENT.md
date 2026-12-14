# Production deployment (VM1)

Production runs **next to** the UAT automation on VM1, fully separate from it:

| | UAT (unchanged) | Production |
|---|---|---|
| Checkout | `/opt/benivo-automation` (`master`) | `/opt/benivo-automation-prod` (pinned commit of `feature/benivo-production-readiness`) |
| Env file | `/opt/benivo-automation/.env` | `/opt/benivo-automation-prod/.env` (mode 600) |
| DB schema | `benivo` | `benivo_prod` |
| Benivo hosts | `*.uat.benivo.com` | `externalapi.benivo.com`, `hubapi.benivo.com` |
| Units | `benivo-automation.{service,timer}` | `benivo-automation-prod.{service,timer}` |
| Reports | `<uat>/reports` | `/opt/benivo-automation-prod/reports` |

Nothing in this procedure touches the UAT checkout, its `.env`, its units or
the `benivo` schema (except the read-only `SHARE` lock taken by the
`scope_history` copy). Steps marked **[approval]** write to Benivo
Production or the database and need explicit approval at execution time.

Adjust paths if the VM's UAT checkout lives elsewhere. The Production
checkout must **not** be inside the UAT checkout: `app.config` calls
`load_dotenv()`, which searches parent directories for a `.env`.

## 0. Preconditions

- Production Benivo `client_id` / `client_secret` received through a secure channel.
- `benivo_prod` provisioned and verified (done; see
  [PRODUCTION_SCHEMA_ISOLATION.md](PRODUCTION_SCHEMA_ISOLATION.md)).
- Mobility decisions still open: Gibraltar workplace rule (unmapped, so
  Gibraltar candidates stay `PENDING_OFFICE_MAPPING`), Serbia + "ARRISE".
- A Production report webhook (Power Automate), if reports are delivered.
- Decide whether UAT keeps running after go-live. It posts to UAT Benivo
  only and is isolated by schema, so leaving it running is safe.

## 1. Production checkout (no effect on UAT)

```bash
PROD=/opt/benivo-automation-prod
SHA=<commit to deploy>                 # pin; never deploy a moving branch head
sudo mkdir -p "$PROD" && sudo chown "$USER": "$PROD"
git clone --branch feature/benivo-production-readiness <repo-url> "$PROD"
git -C "$PROD" checkout --detach "$SHA"
python3 -m venv "$PROD/venv"
"$PROD/venv/bin/pip" install -r "$PROD/requirements.txt"
"$PROD/venv/bin/python" -m pytest -q "$PROD/tests"   # DB-backed tests need the DB reachable
```

## 2. Production env file

Write it from scratch. Do not copy the UAT `.env`: a forgotten key would
silently keep a UAT value.

```bash
install -m 600 /dev/null "$PROD/.env"
"${EDITOR:-nano}" "$PROD/.env"
```

```dotenv
DB_HOST=127.0.0.1
DB_PORT=5432
DB_NAME=<same DB as UAT>
DB_USER=<db user>
DB_PASSWORD=<db password>
DB_SCHEMA=benivo_prod

BENIVO_CLIENT_ID=<production client id>
BENIVO_CLIENT_SECRET=<production client secret>
BENIVO_GRANT_TYPE=client_credentials
BENIVO_TOKEN_URL=https://externalapi.benivo.com/idm/v1/Token/OAuth2
BENIVO_REFDATA_URL=https://hubapi.benivo.com/v3/api/user/refdata
BENIVO_CREATE_USER_URL=https://hubapi.benivo.com/v3/api/user/create
BENIVO_USER_LOOKUP_URL=https://hubapi.benivo.com/v3/api/user/userassignment
BENIVO_CASE_URL=https://externalapi.benivo.com/clients/v1/Case

# Safe start: nothing is posted until explicitly switched.
BENIVO_DRY_RUN=true
BENIVO_MAX_CANDIDATES=1
BENIVO_ALLOW_REFERENCE_DATA_CALLS=false
BENIVO_UAT_APPLICATION_EID=
BENIVO_APPROVED_BATCH_FILE=
MAX_CANDIDATES=1

# Go-live gates: set to the cutover timestamp (UTC, ISO 8601) in step 5.
BENIVO_GO_LIVE_AT=
BENIVO_ENRICHMENT_RETRY_SINCE=
BENIVO_ENRICHMENT_MAX_ATTEMPTS=5
HIBOB_RECONCILIATION_GO_LIVE_AT=
HIBOB_RECONCILIATION_WRITE_ENABLED=false
HIBOB_RECONCILIATION_WRITE_APPLICATION_EIDS=

BENIVO_RECRUITER_SYNC_ENABLED=<same decision as UAT>
BENIVO_AGENCY_SYNC_ENABLED=false

REPORT_FOLDER=/opt/benivo-automation-prod/reports
BENIVO_REPORT_DELIVERY_ENABLED=false
BENIVO_REPORT_WEBHOOK_URL=<production webhook, not the UAT one>
LOG_LEVEL=INFO
```

## 3. Read-only pre-flight

Run each from `$PROD`. None of these writes to Benivo or to the database.

```bash
cd "$PROD"
venv/bin/python scripts/check_cutover_status.py
#   all five *_ENDPOINT_ENV = PROD, BENIVO_DRY_RUN = true
venv/bin/python scripts/migrate.py --check
#   "Database schema: benivo_prod", 0 pending
venv/bin/python scripts/validate_environment_refdata.py --env-file "$PROD/.env"
#   token + RefData GET only, no DB. Expect ENVIRONMENT = production,
#   WORKPLACES_FOUND = 16/16, POPULATIONS_FOUND = 4/4, exit 0.
```

Any `MISSING` or `AMBIGUOUS` row in RefData is a blocker for candidates
mapped to that Workplace. Send it to Benivo/Mobility. Do not change the
mapping to work around it.

## 4. Install the units (disabled)

`/etc/systemd/system/benivo-automation-prod.service`:
```ini
[Unit]
Description=Benivo Automation run (Production)

[Service]
Type=oneshot
WorkingDirectory=/opt/benivo-automation-prod
EnvironmentFile=/opt/benivo-automation-prod/.env
ExecStart=/opt/benivo-automation-prod/venv/bin/python -m app.main run
```

`/etc/systemd/system/benivo-automation-prod.timer`:
```ini
[Unit]
Description=Run Benivo Automation (Production) every 3 hours

[Timer]
# Offset from the UAT timer (0/3:00) so the two runs do not overlap.
OnCalendar=*-*-* 0/3:30:00
Persistent=true

[Install]
WantedBy=timers.target
```

```bash
sudo systemctl daemon-reload
systemctl list-timers 'benivo-automation*'      # UAT timer unchanged, prod not listed yet
```

## 5. Cutover

1. **[approval]** Copy `scope_history`. Without this step, the whole
   in-scope backlog is auto-posted:
   ```bash
   psql -X -v ON_ERROR_STOP=1 -f migrations/baseline/benivo_prod_copy_scope_history.sql
   #   NOTICE: scope_history copied: <n> rows; COMMIT
   ```
   Run it from the Production checkout (same file as the provisioning
   artifacts). It takes a brief `SHARE` lock on `benivo.scope_history`, so
   run it outside a UAT timer window.
2. Set `BENIVO_GO_LIVE_AT`, `BENIVO_ENRICHMENT_RETRY_SINCE` and
   `HIBOB_RECONCILIATION_GO_LIVE_AT` to the cutover time, immediately after the copy.
3. Dry run: `sudo systemctl start benivo-automation-prod.service`, then
   `journalctl -u benivo-automation-prod.service -n 200 --no-pager`. Review
   the report in `$PROD/reports` (Ready To Post, Payload Preview, office IDs).
4. **[approval]** Canary: set `BENIVO_DRY_RUN=false` with `BENIVO_MAX_CANDIDATES=1`,
   start the service once, and verify the user and Case in Benivo Production.
5. **[approval]** Enable the schedule:
   `sudo systemctl enable --now benivo-automation-prod.timer`. Raise
   `BENIVO_MAX_CANDIDATES` once canary results are confirmed.

## Stop / rollback

- Stop Production only: `sudo systemctl disable --now benivo-automation-prod.timer`.
  UAT is unaffected.
- Pause posting but keep sync/report: `BENIVO_DRY_RUN=true` in `$PROD/.env`.
- Code rollback: `git -C "$PROD" checkout --detach <previous SHA>`.
- Benivo Production users/cases already created are not rolled back by
  any of the above; `benivo_prod.post_log` is the audit record.

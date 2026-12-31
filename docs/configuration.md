# Configuration Reference

## Table of Contents

- [1. config.yaml Structure](#1-configyaml-structure)
- [2. Environment Variables](#2-environment-variables)
- [3. Security Credentials](#3-security-credentials)
- [4. State Management & Persistence](#4-state-management--persistence)
- [5. Backup Files](#5-backup-files)
- [6. Config Migrations](#6-config-migrations)
- [7. Slack Notifications](#7-slack-notifications-optional)
- [8. Webhook & Email notifications](#8-webhook--email-notifications-optional)

---

## 1. config.yaml Structure

Full structure with defaults and descriptions:

```yaml
# ── Service definitions ───────────────────────────────────────
# Each entry becomes a monitored service card on the dashboard.
items:
  - Slack                    # Display name shown to users
  - Glean                    # Supports any string value
  - Azure
  - ServiceNow

# Optional page title (heading + <title> on the live and exported pages).
title: Application Status

# ── Admin credentials ─────────────────────────────────────────
_base:
  admin:
    user: admin                # Admin username (overridable via STATUS_ADMIN_USER env)
    # NOTE: Never store plaintext passwords here. 
    # The STATUS_ADMIN_PASS_HASH environment variable is REQUIRED (no fallback).
  server:
    host: "127.0.0.1"          # Shipped default is loopback; "0.0.0.0" only behind a proxy/firewall
    port: 8920                 # Listening port
    secret_key_env: STATUS_SECRET_KEY  # Env var name containing Flask session signing key

# ── Page settings ─────────────────────────────────────────────
# Optional. History is OFF by default — opt in per-deployment.
settings:
  history_enabled: false     # Show per-service 🕙 history button + /api/history
  healthchecks_enabled: false # Run background healthchecks (code default is true; the repo's bundled config.yaml ships it disabled)
```

> **About the `_base:` section.** Newer revisions of the file nest `admin`
> and `server` under `_base` (as shown above); both shapes are equivalent.
> The parser reads either (`statuspage/config.py::_read_section` searches top
> level first, then `_base`), and every runtime write by the admin API migrates
> the file to the `_base` form automatically. Do not duplicate the sections —
> migration keeps them in `_base` only.

### Field Details

#### `items` (required)
- **Type:** Array of strings
- **Purpose:** Read-only user input defining services to monitor and add to the configuration.
- **Constraints:** Each name must be unique.
- **Lifecycle:** On startup / `init_db()`, newly added items from `config.yaml` are seeded into SQLite without deleting or overriding existing items in the database. The database serves as the single source of truth for items and their state.

#### `title` (optional, default: `"Application Status"`)
- **Type:** String (max 200 chars; control characters stripped)
- **Purpose:** Page title used for the live heading/`<title>` and the exported static page
- **Note:** `_base.title` is accepted for the migrated layout. The static export is rendered from a viewer allowlist: a note on a green service is internal and is omitted from the HTML source, not just hidden by CSS.

#### `admin.user` (required)
- **Type:** String
- **Purpose:** Admin username for authentication
- **Override:** Can be overridden at runtime via `STATUS_ADMIN_USER` environment variable (takes precedence over the config value)
- **Default:** `"admin"`

#### `server.host` (optional; code default `"0.0.0.0"`, shipped config.yaml `"127.0.0.1"`)
- **Type:** String (IP address)
- **Purpose:** Network interface to bind Flask server to
- **Recommendations:**
  - `0.0.0.0` — Accept connections from all interfaces (for production behind reverse proxy)
  - `127.0.0.1` — Localhost only (for development or direct access)
  - Specific IP — Restrict to a particular network interface

#### `server.port` (optional, default: `8920`)
- **Type:** Integer
- **Purpose:** Port number for the Flask server
- **Constraints:** Must be an available port ≥1024 if privileged; typically 1024–65535
- **Override:** Can be overridden by any server configuration passed to `install.sh`

#### `server.secret_key_env` (optional, default: `"STATUS_SECRET_KEY"`)
- **Type:** String
- **Purpose:** Environment variable name whose value is used as the Flask session signing key (via `app.config['SECRET_KEY']`). If unset, Flask generates a random key on startup (keys don't survive restarts — not recommended).
- **Recommendation:** Always set `STATUS_SECRET_KEY` to a cryptographically random string of ≥32 characters.

#### `settings.*` (optional)
- **Type:** Boolean flags
- **Purpose:** Page-level feature toggles. Edited at runtime via the admin UI
  (Page Settings), which persists back to this section
  atomically (backup rotation).
- Currently exposed flags:

| Key | Purpose | Default |
|---|---|---|
| `history_enabled` | Show the per-service history button + make `GET /api/history/<id>` available | `false` |
| `healthchecks_enabled` | Enable background execution of automated healthchecks | `true` |
| `admin_only` | Require admin login for `/`, `/api/status`, history and other anonymous reads (new installs default `true`; existing installs opt in) | `false` |

#### `publishing` (optional)

Background publisher configuration (Phase 1). Defaults to disabled; when
`enabled: true` with a destination configured, the publisher thread renders
the static page and pushes it on change (debounced) and on a heartbeat, and
the admin **Publishing** panel shows status, Preview, Publish now and Pause.

```yaml
publishing:
  enabled: false
  paused: false
  destination:
    type: directory          # directory | ssh
    directory: /var/www/status   # type=directory: target directory (mounted share / local web root)
    filename: index.html
    host: status.example.com     # type=ssh fields
    user: deploy
    port: 22
    path: /var/www/status/index.html
    key_path: instance/publish_key
    known_hosts: instance/known_hosts
  interval_seconds: 30       # publisher tick
  debounce_seconds: 5        # settle time before pushing a change
  heartbeat_seconds: 300     # republish even when unchanged (keeps page age fresh)
  retry_max_seconds: 300     # cap for exponential retry backoff
  stale_after_seconds: 900   # P6 banner threshold (embedded in the published page)
  reload_seconds: 60         # published page self-reload interval
```

- **Directory target** writes `<directory>/.<filename>.tmp*`, fsyncs and
  `os.replace`s it over `<directory>/<filename>` — atomic, so viewers never
  see a partial page and a failed write leaves the previous file intact.
- **SSH target** runs `rsync` over `ssh` with `-i <key_path>`,
  `StrictHostKeyChecking=yes`, `BatchMode=yes`, `IdentitiesOnly=yes` and
  `UserKnownHostsFile=<known_hosts>`, uploads to `<path>.tmp-<pid>` and
  `mv`s it over `<path>` remotely. An unknown host key is refused; the key is
  expected to write only to that directory (restrict it server-side).
- State (last success/hash, last error, consecutive failures, alert state,
  pending change) is stored in the `publish_state` table (DB migration v2), so
  pending work and failure status survive restarts. Only one process
  publishes — the holder of `instance/.publisher.lock`.
- Failure alerts go through the existing webhook/email outbox: one alert on
  the first failure and one recovery notice when publishing succeeds again.
- `STATUS_DISABLE_PUBLISHER=1` disables the background loop (dev/tests).

#### `announcements` (optional)

Distribution list/channel for incident and maintenance announcements (Phase 2
C5). One message per update is queued in the existing `notification_outbox`
(`announce_webhook` / `announce_email`) and delivered by the same drainer.

```yaml
announcements:
  enabled: false
  page_url: "https://status.example.com/"   # linked from every announcement
  webhook_url: ""                           # http(s) endpoint for announcement JSON
  email_recipients: []                      # distribution list (uses notifications.email.relay SMTP settings)
```

- Email announcements reuse the `notifications.email.relay` host/port/security/
  credentials/from address; only the recipient list is separate here.
- The event payload includes `event: incident_update|maintenance_update`,
  title, status/verb, affected services, update text, next-update/window times,
  `page_url`, `occurred`. Mentioned in `GET/POST /api/announcements` (admin).
- Disabled by default; nothing is queued while `enabled: false`.

#### Reliability storage (Phase 3)

No new config keys are required:

- **Daily rollups** live in SQLite `daily_rollups` (DB migration v4), keyed
  `(service, day)` for the UTC day, and are kept for 365 days
  (`DAILY_ROLLUP_RETENTION_DAYS`). They are updated as each probe sample is
  recorded and survive the per-check 24h `healthcheck_samples` pruning;
  `statuspage.rollups.rebuild_day(conn, day)` recomputes a day from present
  samples.
- **Per-service latency publishing** is a column on `status_items`
  (`publish_latency`, default 0), toggled from the dashboard Reliability
  panel or `POST /api/items/<item_id>/publish-latency`; the dashboard/admin
  always shows sparklines, the published page only for opted-in services.
- Uptime windows are 30 and 90 days (`UPTIME_HISTORY_DAYS`), sparkline window
  30 days (`SPARKLINE_DAYS`). Maintenance days are excluded from uptime
  percentages and missing days are reported as `unknown`.


#### `healthchecks` (optional)
- **Type:** Dictionary keyed by **check name** (not by service — see below)
- **Purpose:** Automated background health checking via HTTP (`curl`), ICMP (`ping`), TCP, and SOAP endpoints.
- **Supported types:**
  - `curl` (default): Performs an HTTP/HTTPS GET request using `curl`.
  - `ping` / `icmp`: Performs ICMP ping check using `ping -c 1`.
  - `tcp`: TCP port connectivity check (`host` + `port`).
  - `soap`: POSTs a SOAP XML payload via `curl` and optionally validates the response body against an expected string.

**Example:**
```yaml
healthchecks:
  Web Server:
    type: curl
    url: http://localhost:8920/
    interval: 30
    timeout: 5
    healthy_codes: [200, 204]
    retries: 2
  Gateway Router:
    type: ping
    host: 192.168.10.1
    interval: 15
    timeout: 2
    retries: 2
  Legacy API:
    type: soap
    url: https://api.example.com/webservice.asmx
    soap_action: "http://tempuri.org/GetStatus"
    body: "<ns:GetStatus xmlns:ns='http://tempuri.org/'/>"
    expected_string: "<return>OK</return>"
    healthy_codes: [200]
    interval: 60
    timeout: 15
    retries: 3
```

#### Several checks per service

A check is keyed by its own name and points at a service through the optional
`service` field, so **one service may have any number of checks** — typically a
different kind per check:

```yaml
healthchecks:
  api-http:            # reachability
    type: curl
    url: https://api.example.com/health
    service: API Gateway
    interval: 30
  api-tcp:             # port liveness, independent of the HTTP stack
    type: tcp
    host: api.example.com
    port: 443
    service: API Gateway
    interval: 30
  api-icmp:            # network path
    type: ping
    host: api.example.com
    service: API Gateway
    interval: 60
```

**Aggregation — the service takes the worst of its checks:**

| Check states | Service status |
|---|---|
| any `red` | **red** |
| any `degraded`, no red | **degraded** |
| every check `green` | **green** |
| no check has reported yet | *unchanged* (a new check never asserts health) |

Each check keeps its own retry ladder (`retries` → degraded, `3 × retries` →
red), and each check's last known result persists across cycles — so a check on
a 300 s interval still constrains a service whose other check runs every 30 s.
History and notifications record **one** transition per service, not one per
check. Deleting a check removes its opinion, so a service can recover once its
remaining checks are healthy.

> Before this behaviour, each check wrote the service status itself and the last
> writer won, so a passing check could silently mask a failing one.

**HTTP (curl) options:**
| Key | Description | Default |
|---|---|---|
| `url` | REQUIRED; the HTTP/HTTPS endpoint URL (http/https only) | — |
| `healthy_codes` | List of HTTP status codes considered healthy | `[200]` |
| `failure_keyword` | String that flags OUTAGE/RED if present in the response body (case-insensitive) | *(none)* |
| `degraded_keyword` | String that flags DEGRADED/YELLOW if present in the response body (case-insensitive) | *(none)* |
| `service` | Optional target dashboard service to update (defaults to check name if omitted) | *(check name)* |

**SOAP options:**
| Key | Description | Default |
|---|---|---|
| `url` | REQUIRED; the SOAP endpoint URL (http/https only) | — |
| `soap_action` | The `SOAPAction` header value | *(optional)* |
| `body` | Custom XML payload to POST | Minimal SOAP envelope with empty `<Body/>` |
| `expected_string` | String that must appear in the response body for healthy status | *(none)* |
| `failure_keyword` | String that flags OUTAGE/RED if present in the response body (case-insensitive) | *(none)* |
| `degraded_keyword` | String that flags DEGRADED/YELLOW if present in the response body (case-insensitive) | *(none)* |
| `service` | Optional target dashboard service to update (defaults to check name if omitted) | *(check name)* |

---

## 2. Environment Variables

| Variable | Purpose | Required | Example | Notes |
|----------|---------|----------|---------|-------|
| `STATUS_ADMIN_USER` | Override admin username from config.yaml (`_base.admin.user`) | No | `john` | Takes precedence over the config value; read at every config load |
| `STATUS_ADMIN_PASS_HASH` | Password hash for Flask auth (REQUIRED — app refuses to start without it) | Yes | `scrypt:32768:8:1$<salt>$<hex>` | **Never** store plaintext passwords |
| `STATUS_SECRET_KEY` | Flask session signing key | Recommended | `a1b2c3d4e5f6...` | If unset, one is auto-generated **persisted at `instance/.secret_key`** (mode 600), so multi-worker deployments share a key and sessions survive restarts |
| `STATUS_CONFIG_PATH` | Path to `config.yaml` (relative to the app dir or absolute) | No | `<app>/config.yaml` | Docker sets it to `/app/instance/config.yaml` so the config sits in the persistent data volume |
| `STATUS_NO_ARCHIVE=1` | Disable DB archival on server restart | No | (any value) | Use only for development/testing |
| `STATUS_TRUST_PROXY` | Trusted reverse-proxy peer(s) whose `X-Forwarded-For` is honoured for client IP (logs + login/mutation rate limits) | No | `127.0.0.1` or `10.0.0.5,10.0.0.0/24` | Comma-separated IPs/CIDRs of the reverse proxy. Chain is walked right-to-left skipping trusted hops, so an appending proxy's real client wins over a spoofed leftmost entry. `1`/`true`/`yes` is legacy "trust any peer, leftmost entry" — only when the proxy overwrites the header. Default off: direct clients cannot spoof IPs or dodge per-IP rate limits |
| `STATUS_SECURE_COOKIES=1` | Set the `Secure` flag on session cookies | No | — | Enable on HTTPS deployments |
| `STATUS_LOG_LEVEL` | Minimum level written to `access.log` / `app.log` | No | `INFO` | One of `DEBUG`/`INFO`/`WARNING`/`ERROR`; anything else falls back to `INFO` |
| `STATUS_LOG_MAX_BYTES` | Rotate a log file once it reaches this size | No | `5242880` (5 MiB) | Values below 1024 are ignored (treated as unset) |
| `STATUS_LOG_BACKUPS` | Rotated files kept per log | No | `3` | `0` keeps only the live file |
| `STATUS_DISABLE_HEALTHCHECKS=1` | Don't start the background healthcheck worker | No | — | Development/testing only |
| `STATUS_SLACK_WEBHOOK_URL` | Slack incoming webhook fallback | No | `https://hooks.slack.com/...` | Used when `slack.webhook_url` is unset in config.yaml (config wins if both set) |
| `STATUS_METRICS_TOKEN` | Bearer token for `GET /metrics` (Prometheus) | No | a long random string | When unset the endpoint returns 404 (disabled). Send `Authorization: Bearer <token>`; compared timing-safely |
| `STATUS_DISABLE_NOTIFICATIONS=1` | Don't start the webhook/email outbox drainer | No | — | Development/testing only |
| `STATUS_DISABLE_PUBLISHER=1` | Don't start the Phase 1 static-page publisher loop | No | — | Development/testing only |

> **Behind a reverse proxy?** Set `STATUS_TRUST_PROXY` to the proxy's address
> (e.g. `127.0.0.1`) in the env file (`<install_dir>/.env.local` for install.sh
> deployments, or your systemd `EnvironmentFile=`), or a comma-separated
> IP/CIDR list. The app then resolves each real client IP for access logs **and**
> login/mutation rate-limit keying, so one abusive client locks out only
> itself. Without it, every visitor appears as the proxy's IP (`127.0.0.1`)
> and a single abusive client could lock out all users sharing that address.

### Archives retention

Archive snapshots in `archives/` are pruned automatically: the oldest
snapshots beyond **50** (`MAX_ARCHIVES` in `statuspage/db.py`) are deleted
each time a new snapshot is written, so frequent restarts cannot grow the
directory unboundedly. `./cleanup.sh prune` still works for manual control
with a custom `--keep` count.

### Generating Values

**Password hash:**
```bash
python3 -c "from werkzeug.security import generate_password_hash; print(generate_password_hash('your-secure-password'))"
# Output: scrypt:32768:8:1$<salt>$<hex-hash> (copy this entire string, including the $ characters)
```

**Secret key:**
```bash
python3 -c "import secrets; print(secrets.token_hex(32))"
# Output: a1b2c3d4e5f6... (64 hex characters)
```

### Setting Environment Variables

For production deployments via `install.sh`, credentials are stored in
`<install_dir>/.env.local` (mode `0600`), which the systemd unit references via
`EnvironmentFile=`. It is created for you during install — a hand-written
equivalent looks like:
```bash
cat > /path/to/install-dir/.env.local <<EOF
STATUS_ADMIN_PASS_HASH=scrypt:32768:8:1\$<salt>\$<hex>
STATUS_ADMIN_USER=admin
STATUS_SECRET_KEY=a1b2c3d4e5f6...
PYTHONUNBUFFERED=1
EOF
chmod 0600 /path/to/install-dir/.env.local
```

For manual systemd setups, write a similar env file and reference it in the
service definition via `EnvironmentFile=`. For development, the app auto-loads
`.env.local` / `.env` via python-dotenv — no export needed:
```bash
./dev-setup.sh        # writes .env.local, or write it by hand
./start.sh
```

---

## 3. Security Credentials

### Password Storage Format

Passwords are stored exclusively as werkzeug password hashes (scrypt with the
defaults of the current werkzeug in requirements.txt):
```
scrypt:32768:8:1$<salt>$<hex-hash>
```

> On very old builds without OpenSSL scrypt (e.g. some LibreSSL environments),
> `install.sh` falls back to a PBKDF2-SHA256 hash; `check_password_hash()`
> accepts either format.

- **Algorithm:** scrypt (default) — memory-hard KDF (RFC 7914), resistant to brute-force hardware
- **Parameters:** werkzeug defaults (n=32768, r=8, p=1); adjust via `generate_password_hash(method='scrypt:32768:8:1', ...)` if needed
- **Comparison:** `werkzeug.security.check_password_hash()` — constant-time verification against the stored salt

### Secret Key Requirements

The Flask `SECRET_KEY` signs session cookies cryptographically. Requirements:
- Minimum 32 bytes (256 bits) of entropy when you generate one manually
- Should **never** be hardcoded in config.yaml or committed to git
- Use `python3 -c "import secrets; print(secrets.token_hex(32))"` to generate

When `STATUS_SECRET_KEY` is unset, the app auto-generates a key **once** and
persists it to `instance/.secret_key` (mode `600`, created with `O_EXCL` so
concurrent gunicorn workers can't each generate a different one). Sessions
therefore survive restarts and multi-worker deployments share a single key.
If that file is ever deleted/regenerated, all existing sessions become invalid
immediately.

---

## 4. State Management & Persistence

State (items, statuses, notes, positions, history) is maintained exclusively within SQLite (`instance/status.db`). `config.yaml` is the provisioning input for service items, server settings, and initial healthcheck definitions. Its `healthchecks:` and `settings:` sections are also maintained at runtime by the admin API — each write is atomic (temp file + `os.replace`) with automatic backup rotation (`.bak1`–`.bak5`), and reads always happen from disk so changes take effect without a restart.

### How State Works

1. **Database as Single Source of Truth:** All service items, current statuses (`green`, `degraded`, `red`), notes, positions, and mutation history live directly in SQLite.
2. **Seeding:** On startup, `init_db()` reads `items` from `config.yaml` and adds any services that do not yet exist in the database. Existing items in SQLite and their state are preserved.
3. **Admin Mutations:** All UI mutations (status toggles, notes, reordering, adding, deleting items) perform direct ACID operations against SQLite.

---

## 5. Backup Files

The application maintains a rotation of previous `config.yaml` versions when healthcheck definitions are modified through the admin API:

| File | Purpose | Retention |
|------|---------|-----------|
| `config.yaml` | Current configuration | Always newest |
| `config.yaml.bak1` | Most recent backup | Auto-created before each healthcheck save |
| `config.yaml.bak2` | Second most recent | Shifted up from `.bak1` on next save |
| `config.yaml.bak3` | Third-most recent | Shifted up from `.bak2` |
| `config.yaml.bak4` | Fourth-most recent | — |
| `config.yaml.bak5` | Oldest preserved backup | Deleted when `.bak6` would be created |

### Rotation Logic

```
Before each mutation:
1. config.yaml → config.yaml.bak1 (overwrites old .bak1)
2. Old .bak1 → .bak2 (if exists)
3. ... up to .bak5
4. If .bak6 would exist → delete it (keep max 5 backups)
```

### Recovery Example

```bash
# Restore from most recent backup
cp config.yaml.bak1 config.yaml
./restart.sh

# View available archives and restore specific one
python3 -m json.tool archives/20260813_091523.json | head -40
```

Backup files are excluded from git via `.gitignore` to prevent credential/history leakage.

---

## 6. Config Migrations

### Adding a New Feature Flag

When extending `config.yaml` with new top-level sections or feature toggles, the
load side lives in `statuspage/config.py`:
1. `_load_config_uncached()` — read the section (respecting the `_base`
   dual-search for `admin`/`server`-style sections) and cache runtime getters
2. Provide a public accessor with a sensible fallback when the key is missing
   (see `_load_settings()` / `history_enabled()` as the pattern)
3. If the section must be editable at runtime, add a `_save_<section>()`
   function that calls `_migrate_config_section()` +
   `_write_config_atomic()` (backup rotation included), and wire it to an admin
   API route in `statuspage/routes_notifications.py` (webhook/email/announcements) or `statuspage/routes_admin.py` (Slack/settings).
4. Filter secrets from any config data that is ever exposed publicly
   (`_base.admin`, webhook URLs — see the redaction helpers in `routes_admin.py`/`routes_notifications.py`).

### Changing DB Schema

Schema changes are versioned with SQLite's `PRAGMA user_version` and applied on
every startup (`statuspage/db.py`):

- `app.py` calls `migrate_db()` when the DB file already exists; a brand-new DB
  goes through `init_db()`, which runs the same migrations before seeding.
- Steps live in `MIGRATIONS` as `(version, label, apply_fn)`; `SCHEMA_VERSION`
  is the last entry. The migration runs under the cross-process lock
  `db_write_lock()` (`instance/.db.lock`), so two workers booting at once do
  not race.
- Every step must be idempotent (`CREATE TABLE IF NOT EXISTS`, guarded
  `ALTER TABLE ... ADD COLUMN`): an existing database sits at `user_version` 0
  with its tables already present, and a crash between a step and its version
  bump re-runs that step on the next start. Never edit a shipped step — append
  a new one.
- `init_db()` still takes an automatic archive snapshot of the DB before
  seeding on fresh deploys.

Example:

```python
def _migration_v2(db):
    db.execute("CREATE TABLE IF NOT EXISTS incidents (...)")
    db.commit()

MIGRATIONS.append((len(MIGRATIONS) + 1, "label", _migration_fn))
```

Tests live in `tests/test_db_migrations.py` (old-schema DB, idempotency,
concurrent migrators, and an `app.py` boot against an old database).

### Breaking Changes Checklist

Before modifying config.yaml structure:
1. Run `pytest tests/ -v` to verify existing tests still pass
2. Update `statuspage/config.py` parsing/migration logic if adding/changing
   top-level sections
3. Document migration path in release notes
4. Version any schema change via `MIGRATIONS` in `statuspage/db.py`
5. Remember legacy files with top-level `admin:`/`server:` sections: the
   `_migrate_config_section()` one-directional migration must keep accepting
   them

---

## 7. Slack notifications (optional)

```yaml
slack:
  enabled: true
  webhook_url: "https://hooks.slack.com/services/T000/B000/XXXX"
  channel: "#ops"            # optional override; empty = webhook default channel
  max_queue: 500             # outbox size cap (default 500; clamped 1–5000)
```

| Key | Default | Purpose |
|-----|---------|---------|
| `enabled` | `false` | Master switch. When true, every status change is queued to the outbox |
| `webhook_url` | *(empty)* | Slack incoming-webhook URL. Falls back to `STATUS_SLACK_WEBHOOK_URL` env var when unset in config |
| `channel` | *(empty)* | Optional `#channel` or `@user` override sent with each message |
| `max_queue` | `500` | Outbox size cap when the key is absent (clamped 1–5000 if set) |

**How it works:** status changes are appended to a persistent SQLite outbox
(`slack_outbox` table) as they happen — manual toggles via the admin panel and
automatic flips from the healthcheck worker both queue. When the admin logs
out, one digest message is posted summarizing everything queued since the
last logout. Failed deliveries are retried on the next logout; the outbox is
only cleared after Slack confirms receipt.

The admin panel (Slack Notifications section) can toggle the integration,
set the webhook URL and channel, and show the queued count. The full webhook
token is never returned to the browser — only a masked form.

---

## 8. Webhook & Email notifications (optional)

Stored under the `notifications:` key (written by the admin "Webhook & Email
Alerts" panel, or editable by hand). Both channels deliver **per status change**
— unlike Slack's logout digest — through the durable `notification_outbox`
table.

```yaml
notifications:
  webhook:
    enabled: false
    url: ""                 # http:// or https:// only
    secret: ""              # optional HMAC key; adds X-SMP-Signature: sha256=<hex>
  email:
    enabled: false
    relay:
      host: ""
      port: 587             # 1–65535, default 587
      security: starttls    # starttls | ssl | none
      username: ""
      password: ""          # write-only through the API; stored here (config mode 0600)
      from_addr: ""
    recipients: []          # up to 20 addresses; a comma/newline string is accepted
```

| Key | Default | Purpose |
|-----|---------|---------|
| `webhook.enabled` | `false` | Send a signed POST for every status change |
| `webhook.url` | *(empty)* | Only `http://` or `https://`; other schemes are rejected |
| `webhook.secret` | *(empty)* | When set, every POST carries `X-SMP-Signature: sha256=<hex>` over the raw body |
| `email.enabled` | `false` | Send a plain-text mail for every status change |
| `email.relay.host` / `from_addr` | *(empty)* | SMTP relay host and envelope sender (both required when email is enabled) |
| `email.relay.security` | `starttls` | `starttls`, `ssl`, or `none` |
| `email.recipients` | `[]` | Up to 20 validated addresses |

The relay password is never returned by the API (`has_password` is reported
instead) and a blank password on save keeps the stored value. Failed deliveries
retry up to `NOTIFY_MAX_ATTEMPTS` (5) and keep `last_error` in the outbox.
Payload shapes and the test endpoint: [api-reference.md](./api-reference.md#webhook--email-alerts).

---

*Document version: 1.4 | Last updated: 2026-12-31 | Author: Simar Sahni*


# API Reference — Status My Page

## Overview

The Status My Page application exposes a RESTful JSON API alongside its rendered HTML interface. All CRUD operations for service management go through authenticated POST endpoints, while status display and history are publicly readable **unless `settings.admin_only` is enabled**.

**Base URL:** `http://localhost:8920` (or your deployment host)
**Content-Type:** `application/json` for all POST requests
**Authentication:** HTTP session cookie + CSRF token header

> **Admin-only dashboard (`settings.admin_only: true`)** — new installs ship
> this on. Anonymous `GET /` returns only the login page
> (`templates/login.html`, with `/static/css/style.css`, `theme-init.js`,
> `login.js`), and every other anonymous read listed below (`/api/status`,
> `/api/history/<id>`, `/api/healthchecks`, `/api/settings`, `/api/publish`)
> returns **`401 {"error": "Not authenticated", "status": 401,
> "request_id": "..."}`**. `/login`, `/auth-check`, `/api/csrf-token`,
> `/logout` and `/metrics` (own bearer-token auth) remain reachable; static
> assets are always served. Existing installs default to `false` (the open
> behaviour) and opt in via Page Settings or config.yaml.

---

## Public Endpoints (No Auth Required Unless `admin_only`)

### GET `/` — Render Status Dashboard

Renders the full status page with service list, current states, and embedded CSRF token.

**Response:** `text/html; charset=utf-8`
**Status Codes:** `200 OK` (with `admin_only: true` and no admin session, the same `200` is the login page with no status data)

```html
<!-- Response contains: -->
- Jinja2-rendered HTML template
- Embedded <meta name="csrf-token" content="...">
- Inline CSS/JS bundles from /static/
- Service list with status icons (green/yellow/red)
```

### GET `/api/status` — Lightweight Public Status List

Public read of current statuses for auto-refresh polling. Returns
`id`/`name`/`status`/`notes` only — no history, no admin detail. Notes are
included so open note panes stay in sync for visitors.

**Response Body:**
```json
[
  { "id": 1, "name": "Primary Internet", "status": "green", "notes": "" },
  { "id": 2, "name": "Primary NAS",      "status": "yellow", "notes": "Investigating latency" }
]
```

**Status Codes:** `200 OK` | `401 Unauthorized` (when `settings.admin_only` is true)

### GET `/api/csrf-token` — Fetch CSRF Token

Returns the per-session CSRF token. Required for all mutation endpoints after login.

**Request:** None
**Response Body:**
```json
{
  "token": "a1b2c3d4e5f6..."
}
```

**Status Codes:** `200 OK` | `403 Forbidden` (`X-Auth-Error: not-logged-in` — must be logged in)

### GET `/api/history/<item_id>` — View Change Timeline

Returns the complete mutation history for a specific service, ordered newest-first.

**Note:** Requires the history feature to be enabled (admin UI → Page Settings → 🕙 History button, or `settings.history_enabled: true` in `config.yaml`). Returns `404` while disabled and `401` anonymously when `settings.admin_only` is true.

**Request Parameters:**
- `item_id` (path): Integer ID of the service item

**Response Body:**
```json
{
  "service": "Primary NAS",
  "entries": [
    {
      "event_type": "status",
      "old_value": "green",
      "new_value": "yellow",
      "occurred": "2026-08-13T14:30:22.123456Z"
    },
    {
      "event_type": "notes",
      "old_value": "",
      "new_value": "Investigating latency spikes on us-east",
      "occurred": "2026-08-13T14:25:10.987654Z"
    }
  ]
}
```

**event_type values:** `status` | `notes` — status changes (admin toggles *and*
healthcheck flips) and note updates only; renames/adds/deletes are not recorded.
`occurred` is ISO-8601 UTC with microseconds. Each item keeps at most 100 rows
(`MAX_HISTORY_PER_ITEM`).

**Status Codes:** `200 OK` | `404 Not Found` (history disabled, or item_id doesn't exist)

### POST `/api/history/<item_id>/clear` — Clear a Service's History Timeline

🔒 Admin + CSRF. Deletes all `status_history` rows for one service and returns the count.

**Note:** Not gated by the history feature setting — an admin can wipe the timeline even while the public view is disabled (the 🧹 button only renders when it's enabled).

**Request:** No body.

**Response Body:**
```json
{ "ok": true, "removed": 42 }
```

**Status Codes:** `200 OK` | `404 Not Found` (item_id doesn't exist)

### GET `/api/healthchecks` — List Configured Healthchecks

Public read, but **redacted** for non-admins: probe targets (url, host, port,
soap_action) and keyword lists reveal internal network topology, so visitors
see only `name`, `type`, `interval`, `timeout`, `retries`, and optional
`service`/`healthy_codes`. Logged-in admins get the full configuration.

**Request:** None
**Response Body (non-admin):**
```json
{
  "Web Server": {
    "type": "curl",
    "interval": 60,
    "timeout": 5
  }
}
```

**Status Codes:** `200 OK` (empty object `{}` when healthchecks are disabled via `STATUS_DISABLE_HEALTHCHECKS`) | `401 Unauthorized` (when `settings.admin_only` is true)

### GET `/auth-check` — Session Validation

Checks if the current session is authenticated as admin. Useful for UI to show/hide admin controls.

**Request:** None
**Response Body:**
```json
{
  "admin": true,
  "user": "admin"
}
```

or:

```json
{
  "reason": "not_logged_in"
}
```

**Status Codes:** `200 OK` (always succeeds, value depends on auth state)

---

## Authenticated Endpoints (Admin + CSRF Required)

All mutation endpoints enforce a **three-layer security gate** (applied by the
`require_admin()` decorator in `statuspage/auth.py`):
1. `session.get("admin")` — Must be authenticated as admin
2. `check_csrf()` — Valid X-CSRF-Token header matching session token
3. `check_mutation_rate(ip)` — Max **60** mutations per IP in a 60-second window (`MUTATION_MAX`/`MUTATION_WINDOW`). Reads (`GET`/`HEAD`/`OPTIONS`) are **not** counted, so polling an admin read endpoint can never lock the operator out of mutations.

All three failure modes return **`403 Forbidden`** — deliberately uniform so the
server never reveals which guard tripped. The failed guard is distinguished for
the frontend via the **`X-Auth-Error` response header**:

| `X-Auth-Error` | Meaning | Recommended client behavior |
|---|---|---|
| `not-logged-in` | Session expired/missing | Log out + reload the page |
| `csrf` | Token mismatch or malformed | Show inline error; refetch the page for a fresh token |
| `rate-limited` | Mutation rate limit exceeded | Back off and retry |

(3 failed CSRF attempts also wipe the entire session.)

### POST `/login` — Authenticate User

Establishes a signed Flask session cookie on successful authentication.

**Request Body:**
```json
{
  "user": "admin",
  "pass": "your-plaintext-password"
}
```

> **Note:** Send the **plaintext password** — the server verifies it against the
> stored scrypt hash with `werkzeug.security.check_password_hash()`. The hash
> itself lives only in `.env.local` / the env file (`STATUS_ADMIN_PASS_HASH`);
> it is never sent by the client. Username check is timing-safe (no user
> enumeration).

**Response on Success:** `{ "ok": true }` + session cookie in `Set-Cookie` header
(session is regenerated clean; a 5-minute sliding idle clock starts).

**Status Codes:** `200 OK` (session created) | `401 Unauthorized` (bad credentials) | `429 Too Many Requests` (login rate-limited, includes `retry_after` seconds)

### POST `/logout` — Clear Session

Invalidates the current session cookie.

**Request:** None
**Response:** Empty body with `Set-Cookie` clearing the session

**Status Codes:** `200 OK`

### POST `/api/toggle/<item_id>` — Cycle Status Status

Cycles a service's status: green → yellow → red → green on each call.

**Request Parameters:**
- `item_id` (path): Integer ID of the service

**Request Body:** Empty or `{}`

**Response Body:**
```json
{
  "status": "yellow"
}
```

Where status values: `green` | `yellow` | `red`

**Status Codes:** `200 OK` | `403 Forbidden` (uniform for all guard failures — see [Error Responses](#error-responses)) | `429 Too Many Requests`

### POST `/api/notes/<item_id>` — Update Notes Text

Saves or updates freeform note text for a specific service. The change is recorded in `status_history` and appears in the per-service history timeline.

**Request Parameters:**
- `item_id` (path): Integer ID of the service

**Request Body:**
```json
{
  "notes": "Investigating latency spikes on us-east region"
}
```

`notes` is **required**. Send `{"notes": ""}` to clear the text; a body without
the key is rejected so a client that forgets the field cannot silently erase an
existing note.

**Response Body:**
```json
{
  "ok": true
}
```

**Status Codes:** `200 OK` | `400 Bad Request` (`notes` missing or invalid) | `403 Forbidden` (uniform for all guard failures — see [Error Responses](#error-responses)) | `404 Not Found` | `429 Too Many Requests`

### POST `/api/add` — Create New Service Item

Adds a new service to the dashboard.

**Request Body:**
```json
{
  "name": "NewService"
}
```

**Response Body:**
```json
{
  "item": {
    "id": 7,
    "name": "NewService",
    "status": "green",
    "notes": "",
    "position": 6
  }
}
```

The new item is inserted at the next available position and history entry recorded.

**Status Codes:** `200 OK` | `403 Forbidden` (uniform for all guard failures — see [Error Responses](#error-responses)) | `429 Too Many Requests` | `400 Bad Request` (missing name)

### POST `/api/delete/<item_id>` — Remove Service Item

Permanently deletes a service item and its associated history entries. Compacts positions of remaining items. Every healthcheck that targets the deleted item — whether through its `service` field or by carrying the item's name as an unlinked check — is removed from `config.yaml` in the same operation; checks that merely share the name but target another service are left alone.

**Request Parameters:**
- `item_id` (path): Integer ID of the service to delete

**Request Body:** Empty or `{}`

**Response Body:**
```json
{
  "ok": true
}
```

**Status Codes:** `200 OK` | `403 Forbidden` (uniform for all guard failures — see [Error Responses](#error-responses)) | `429 Too Many Requests` | `404 Not Found`

### POST `/api/rename/<item_id>` — Update Service Name

Renames an existing service item in the database and records the event in status history.

**Request Parameters:**
- `item_id` (path): Integer ID of the service to rename

**Request Body:**
```json
{
  "name": "Slack"
}
```

**Response Body:**
```json
{
  "ok": true
}
```

**Status Codes:** `200 OK` | `403 Forbidden` (uniform for all guard failures — see [Error Responses](#error-responses)) | `429 Too Many Requests` | `400 Bad Request` (missing name)

### POST `/api/reorder` — Apply Drag-Drop Position Map

Reorders service items based on the frontend drag-and-drop state. Accepts a JSON map of item_id to position.

**Request Body:**
```json
{
  "reorder": {
    "1": 0,
    "2": 1,
    "3": 2
  }
}
```

Where keys are item IDs (strings) and values are zero-based integer positions.

**Response Body:**
```json
{
  "ok": true
}
```

**Status Codes:** `200 OK` | `403 Forbidden` (uniform for all guard failures — see [Error Responses](#error-responses)) | `429 Too Many Requests`

### POST `/api/healthchecks` — Create Healthcheck

Registers a background healthcheck for a service. `type` is one of `curl` (default), `ping`, `tcp`, `soap`; when omitted it is auto-detected from the payload (`host`+`port`→`tcp`, `host`→`ping`, `url`→`curl` or `soap`). Numeric fields are bound-checked (`interval` 1–3600, `timeout` 1–300, `retries` 1–10) and must be whole numbers — `2.9` is rejected rather than truncated. `name` is the check's key in the URL, so `/` is rejected (a name the `DELETE`/`PUT` routes cannot address would be unmanageable).

**Request Body:**
```json
{
  "name": "Web Server",
  "type": "curl",
  "url": "https://example.com/healthz",
  "healthy_codes": [200],
  "interval": 60,
  "timeout": 10,
  "retries": 2
}
```
Other types: `soap` takes `url` (+ `soap_action`/`body`/`expected_string`/`healthy_codes`); `ping`/`tcp` take `host` (+ `port` for tcp).

**`service` (optional):** the status item this check updates; when blank the
check name is used. It is validated as a display name (letters, digits, space,
`-`, `_`, `.`, `/`, `@`, `()`, `'`; max 128 characters), though it does not have
to exist: a check whose target item is missing simply reports nowhere. It is *not* a unique key — **several checks may target one
service**, typically one per kind:

```json
{ "name": "api-http", "type": "curl", "url": "https://api.example.com/health", "service": "API Gateway" }
{ "name": "api-tcp",  "type": "tcp",  "host": "api.example.com", "port": 443, "service": "API Gateway" }
```

The service status is the **aggregate** of its checks — worst wins (any `red` →
red, else any `degraded` → degraded, else green). Each check keeps its own retry
ladder and last known result, so a check on a long interval still constrains the
service. History and notifications therefore record one transition per service,
not one per check; deleting a check removes its opinion. Only the check **name**
must be unique, so a duplicate `service` is valid and returns `200`.

**Response Body:**
```json
{ "ok": true, "name": "Web Server", "config": { "...": "full stored config" } }
```
**Status Codes:** `200 OK` | `400 Bad Request` (invalid type/url/host/empty target) | `409 Conflict` (name already exists) | `403`/`429`

### PUT `/api/healthchecks/<name>` — Update Healthcheck

Partial-field merge by service name. **A `type` change is a full-replace** — old-type fields are dropped and only `interval`/`timeout`/`retries` survive the swap. Absent fields keep their current value.

**Request Body:** any subset of create fields (e.g. `{"failure_keyword": "Slow"}`, `{"timeout": 20}`).
**Response Body:** `{ "ok": true, "name": "...", "config": { "...": "merged config" } }`
**Status Codes:** `200 OK` | `400 Bad Request` | `404 Not Found` (name unknown) | `403`/`429`

### DELETE `/api/healthchecks/<name>` — Remove Healthcheck
**Response Body:** `{ "ok": true }`
**Status Codes:** `200 OK` | `404 Not Found` | `403`/`429`

### POST `/api/healthcheck/run` — One-Shot Healthcheck Run

Runs every configured check **once** immediately (no worker, no persistence side-effects) and returns the live result. Useful for verifying a new config without waiting a full interval.

**Request:** None
**Response Body:**
```json
{
  "Web Server": {
    "type": "curl",
    "url": "...",
    "status_code": 200,
    "result": "green",
    "healthy": true
  }
}
```
**Status Codes:** `200 OK` | `403`/`429`

### GET `/api/export/static` — Export Standalone Static Page

Generates and downloads the self-contained static HTML file from the deterministic
Jinja renderer (`statuspage/render.py`): inlined CSS and logo (correct MIME type
from the file suffix), configurable page `title:`, all dynamic values
auto-escaped, no external requests. Only the viewer allowlist leaves the
dashboard — notes on green services are internal and absent from the source.

**Query Parameters:**
- `download` (optional, default `true`): If `true`, adds `Content-Disposition: attachment; filename="status.html"`.

**Response Body:** Full standalone HTML document (`text/html; charset=utf-8`), with an embedded ISO timestamp, stale threshold and reload timer used by the page-age banner.
**Status Codes:** `200 OK` | `403 Forbidden` (admin gate; `X-Auth-Error` distinguishes `not-logged-in` from CSRF)

---

## Error Responses

The shape depends on who is asking — decided by the path, not by content
negotiation, so the bundled JS and `curl` always get something they can parse:

- **API paths** (`/api/...` and `/metrics`) always answer with JSON, including
  errors Flask raises itself (unknown endpoint, wrong method, oversized body):

```json
{
  "error": "human-readable message",
  "status": 404,
  "request_id": "9f2c1d7e5a4b4c8f9e0d1a2b3c4d5e6f"
}
```

- **Browser paths** render a small styled page with the same status, message and
  request id, plus a link back to the dashboard.

Every response — success or error — carries an **`X-Request-ID`** header. Send
your own (`X-Request-ID: trace-1234`) and it is echoed and written to
`access.log`, provided it matches `[A-Za-z0-9._-]{8,64}`; anything else is
replaced with a generated id so a caller cannot forge log lines.

Unhandled exceptions return a generic `500`: the traceback and the exception
text go to `logs/app.log` under the same request id and are never sent to the
client.

| Status Code             | Meaning                    | Typical Cause                              |
|-------------------------|----------------------------|--------------------------------------------|
| `400 Bad Request`       | Malformed incoming request | Missing required field, bad JSON, rejected by input validation (`input_filter`) |
| `401 Unauthorized`      | Anonymous read blocked by `settings.admin_only` | JSON `{error, status, request_id}` on `/api/*` reads; `/` serves the login page |
| `401 Unauthorized`      | Not authenticated          | Bad credentials on `POST /login` |
| `403 Forbidden`         | Authenticated but denied / admin gate failed | Admin + CSRF mutations: `X-Auth-Error` header says which guard (`not-logged-in` / `csrf` / `rate-limited`) |
| `404 Not Found`         | Resource does not exist    | Invalid item_id, history disabled, endpoint disabled |
| `405 Method Not Allowed`| Wrong HTTP method          | `GET` on a `POST`-only endpoint |
| `409 Conflict`          | Duplicate resource         | Healthcheck name already exists |
| `413 Payload Too Large` | Body exceeded the cap      | Request body over `MAX_REQUEST_BYTES` (1 MiB); payload carries `limit_bytes` |
| `429 Too Many Requests` | Rate limit exceeded        | Login lockout (5 failed logins in 30s window) |
| `500 Internal Server Error` | Unhandled exception    | Bug or unexpected state; the body stays generic, the traceback is in `logs/app.log` under the same request id |
| `503 Service Unavailable` | Database contended       | Another writer holds SQLite's write lock; includes `Retry-After: 2` |

---

## Quick Start Examples

### View Status Page
```bash
curl http://localhost:8920/ | head -50
```

### Login and Toggle Service
```bash
# 1. Login to get session cookie (send the plain password — the server checks it against the stored hash)
curl -c cookies.txt -b cookies.txt -s -X POST http://localhost:8920/login \
  -H "Content-Type: application/json" \
  -d '{"user":"admin","pass":"your-plaintext-password"}'

# 2. Get CSRF token from /api/csrf-token (note the field is "token")
TOKEN=$(curl -c cookies.txt -b cookies.txt -s http://localhost:8920/api/csrf-token | python3 -c "import sys,json; print(json.load(sys.stdin)['token'])")

# 3. Toggle service #1 with CSRF header
curl -b cookies.txt -s -X POST http://localhost:8920/api/toggle/1 \
  -H "X-CSRF-Token: $TOKEN" \
  -H "Content-Type: application/json"
```

### Check History
```bash
# Returns 404 while history is disabled (default)
curl http://localhost:8920/api/history/1 | python3 -m json.tool
```

---

## Page Settings

### GET `/api/settings` — Read Page Settings

Public read of the current page-level settings.

**Response Body:**
```json
{
  "history_enabled": false,
  "healthchecks_enabled": true,
  "admin_only": false
}
```

**Status Codes:** `200 OK` | `401 Unauthorized` (when `settings.admin_only` is true; the setting itself is managed while logged in)

### POST `/api/settings` — Update Page Settings

🔒 Admin + CSRF. Update a page-level setting. Persists to `config.yaml` `settings:`.

**Request Body:**
```json
{
  "history_enabled": true,
  "healthchecks_enabled": false,
  "admin_only": true
}
```
*(Accepts any one or more of the three fields in a single payload)*

**Response Body:**
```json
{
  "ok": true,
  "history_enabled": true,
  "healthchecks_enabled": false,
  "admin_only": true
}
```

**Status Codes:** `200 OK` | `400 Bad Request` (no recognised field present, or value not a boolean)


---

## Slack Notifications

### `GET /api/slack` (admin only)

Returns the current Slack integration state.

```json
{
  "enabled": true,
  "configured": true,
  "webhook_masked": "https://hooks.slack.com/services/…",
  "queued": 3,
  "channel": "#ops"
}
```

The webhook token is never returned — only a masked form ending in `…`.

### `POST /api/slack` (admin + CSRF)

Body fields (all optional):

| Field | Type | Effect |
|-------|------|--------|
| `enabled` | bool | Toggle the integration |
| `webhook_url` | string | Set the incoming-webhook URL (`https://` required) |
| `channel` | string | Optional `#channel`/`@user` override |
| `clear_queue` | true | Drop all queued changes without sending |

Response: same shape as GET plus `"ok": true`. Validation errors return
400 with a message; the full webhook token is never echoed back.

**Delivery model:** status changes queue to a persistent outbox as they
happen. When the admin logs out, ONE digest message posts via the
incoming webhook. Failed deliveries keep the queue for the next logout.

---

## Per-Check Golden-Signal Metrics

Every healthcheck probe attempt is recorded as one row in
`healthcheck_samples` (latency, outcome, error class, HTTP code, response
bytes, timeout-budget ratio, probe-pool saturation). This is separate from
`status_history`, which only records state *transitions* and therefore cannot
express percentiles or error rates.

Retention is per check: `MAX_SAMPLES_PER_CHECK` (default 1440) newest rows,
enforced on write. One-shot runs (`POST /api/healthcheck/run`) deliberately do
**not** record samples, so manual "test now" clicks never pollute the series.

### GET `/api/metrics` — Golden Signals (JSON, admin)

| Param | Type | Default | Notes |
|-------|------|---------|-------|
| `window` | int (minutes) | 60 | Must be ≥ 1; capped at 10080 (7d) |
| `check` | string | — | Narrow to one check name |

```json
{
  "window_minutes": 60,
  "generated_at": "2026-12-20T03:54:38.667479Z",
  "checks": [{
    "check": "api-good", "service": "API", "type": "curl", "samples": 4,
    "latency_ms": {"p50": 6.44, "p95": 7.062, "p99": 7.062,
                    "min": 5.761, "max": 7.062, "mean": 6.455},
    "traffic":   {"checks": 4, "checks_per_min": 0.0667, "bytes_total": 60},
    "errors":    {"count": 0, "rate_pct": 0.0, "by_class": {}},
    "saturation": {"budget_ratio_mean": 0.0013, "budget_ratio_max": 0.0014,
                    "pool_saturation_mean": 0.1562, "pool_saturation_max": 0.25}
  }]
}
```

Checks with no samples in the window are omitted rather than reported as zero.

**Error classes:** `timeout`, `dns`, `refused`, `tls`, `http_5xx`, `http_4xx`,
`body_mismatch`, `keyword_failure`, `no_response`, `probe_error`. curl exit
codes supply the precise cause (6→dns, 7→refused, 28→timeout, 35/51/60→tls).

### GET `/metrics` — Golden Signals (Prometheus text)

Prometheus scrapers cannot carry an admin session plus CSRF token, so this
endpoint uses a static bearer token:

```bash
export STATUS_METRICS_TOKEN=<token>       # required; endpoint 404s when unset
curl -H "Authorization: Bearer $STATUS_METRICS_TOKEN" http://localhost:8920/metrics
```

Exposes `smp_check_latency_ms{check,service,type,quantile}`,
`smp_check_traffic_checks`, `smp_check_traffic_bytes`, `smp_check_errors`,
`smp_check_error_ratio`, `smp_check_saturation_budget_ratio`,
`smp_check_saturation_pool`, `smp_check_samples`. Token comparison is
timing-safe; a missing/wrong token returns 403, and an unconfigured endpoint
returns 404 so it stays invisible unless opted in.

---

## Webhook & Email Alerts

Two channels beyond Slack, both delivered **per status change** (no digest
batching). Unlike Slack's logout digest, these are for machines and on-call
humans, so a background drainer sends them promptly.

Delivery is durable: the status change and its alert are written to
`notification_outbox` in the same request, so a dead webhook or unreachable
relay can never block or roll back a status mutation. Failed rows retry up to
`NOTIFY_MAX_ATTEMPTS` (5) and keep `last_error` for inspection.

### GET `/api/notifications` — Current Configuration (admin)

Returns `{webhook, email, queued}`. Secrets are never echoed: the webhook URL
is masked to `scheme://host/…` (tokens live in the path), and the relay reports
`has_password: true|false` instead of the value.

### POST `/api/notifications` — Update Configuration (admin + CSRF)

```json
{
  "webhook": {"enabled": true, "url": "https://example.com/hooks/status",
              "secret": "hmac-key", "clear_secret": false},
  "email": {
    "enabled": true,
    "relay": {"host": "smtp.example.com", "port": 587, "security": "starttls",
              "username": "status", "password": "•••", "from_addr": "status@example.com",
              "clear_password": false},
    "recipients": "ops@example.com, oncall@example.com"
  },
  "clear_queue": false
}
```

| Field | Notes |
|---|---|
| `webhook.url` | `http://` or `https://` only; anything else is a 400 |
| `webhook.secret` | optional; when set, every POST carries `X-SMP-Signature: sha256=<hex>` over the raw body |
| `relay.security` | `starttls` (default), `ssl`, or `none` |
| `relay.password` | **write-only** — omit or send `""` to keep the stored value; `clear_password: true` removes it |
| `recipients` | comma/newline separated; validated; max 20 |

The section persists to `config.yaml` (mode 0600, atomic write with backup
rotation), which is where the relay password lives.

### POST `/api/notifications/test` — Send a Test Event (admin + CSRF)

Sends one synthetic `{"event": "test", ...}` to every enabled channel and
returns per-channel results synchronously:

```json
{"ok": true, "results": {"webhook": {"ok": true, "error": ""},
                          "email":   {"ok": true, "error": ""}}}
```

### Webhook payload

```json
{"event": "status_change", "service": "API",
 "old_status": "green", "new_status": "degraded",
 "old_label": "Operational", "new_label": "Degraded",
 "occurred": "2026-12-20T04:05:27.373895Z", "source": "status-my-page"}
```

### Email format

Subject `[Status] <service>: <new label>`; plain-text body with service,
`old -> new`, timestamp, and an optional page URL.

## Incidents, Maintenance, Templates, Groups & Announcements (Phase 2)

Public reads below (`GET /api/incidents`, `GET /api/incidents/<id>`,
`GET /api/maintenance`, `GET /api/templates`, `GET /api/groups`) behave like
other anonymous reads: they return `401` when `settings.admin_only` is on and
the caller has no admin session. Mutations need an admin session + CSRF token;
`GET/POST /api/announcements` are admin-only.

### Incidents (C1)

- `GET /api/incidents` → `{"incidents": [...]}` — active first (newest update
  first), resolved after; each includes `title`, `status`, `status_label`,
  `affected_services`, `next_update_at`, `created_at`, `updated_at`,
  `resolved_at` and the `updates` timeline.
- `GET /api/incidents/<id>` → one incident (`404` if missing).
- `POST /api/incidents` (admin + CSRF) — `{"title": "...", "status":
  "investigating|identified|monitoring|resolved", "affected_services":
  ["SvcA", ...], "next_update_at": "ISO", "body": "initial update"}`
  → `{"incident": {...}}`. Creates the first timestamped update and queues one
  announcement.
- `POST /api/incidents/<id>/updates` (admin + CSRF) — `{"body": "...",
  "status": "<optional new status>", "next_update_at": "<optional>"}` → appends
  a timestamped update, transitions status (sets `resolved_at` on resolve),
  queues one announcement.
- `DELETE /api/incidents/<id>` (admin + CSRF) → `{"ok": true}`.

**Status Codes:** `200 OK` | `400 Bad Request` (validation) | `403 Forbidden`
(admin/CSRF) | `404 Not Found`.

### Maintenance windows (C2)

- `GET /api/maintenance` → `{"windows": [...]}` with `state`
  (`upcoming`/`active`/`ended`, derived from the clock on read).
- `POST /api/maintenance` (admin + CSRF) — `{"title", "description",
  "starts_at", "ends_at", "affected_services"}`; `ends_at` must be after
  `starts_at`. Queues one announcement.
- `PUT /api/maintenance/<id>` (admin + CSRF) — partial update; queues one
  announcement.
- `DELETE /api/maintenance/<id>` (admin + CSRF) → `{"ok": true}`; queues a
  cancellation announcement.

While a window is `active`, affected services render in the `Maintenance`
state on the dashboard and published page, and status-change alerts for those
services are suppressed.

### Update templates (C3)

- `GET /api/templates` → `{"templates": [{"id","name","body",...}]}`
- `POST /api/templates` (admin + CSRF) — `{"name", "body"}`
- `PUT /api/templates/<id>` (admin + CSRF) — partial `name`/`body`
- `DELETE /api/templates/<id>` (admin + CSRF) → `{"ok": true}`

Templates are text only: storing or selecting one never publishes or announces.

### Service groups (C4)

- `GET /api/groups` → `{"groups": [...], "items": [{"id","name","group_name"}]}`
- `POST /api/groups` (admin + CSRF) — `{"name", "owner", "contact_url",
  "position"(optional)}`; `contact_url` must be http(s).
- `PUT /api/groups/<id>` (admin + CSRF) — partial update (renaming carries
  items along).
- `DELETE /api/groups/<id>` (admin + CSRF) → clears item assignments.
- `POST /api/groups/assign` (admin + CSRF) — `{"item_id": int,
  "group_name": "Platform" | ""}`; empty clears the assignment.

The same grouped sections (name, owner, contact link, items) appear on the
dashboard and the published static page.

### Announcement distribution list (C5)

- `GET /api/announcements` (admin) → `{"enabled", "page_url",
  "webhook_url_masked", "has_webhook", "email_recipients",
  "relay_configured"}`.
- `POST /api/announcements` (admin + CSRF) — `{"enabled": bool, "page_url":
  "http(s) URL", "webhook_url": "http(s) URL", "email_recipients":
  "a@x,b@y" | [..]}`. Email uses the existing `notifications.email.relay`
  SMTP settings with this recipient list. Each incident/maintenance update
  queues exactly one `announce_webhook` and/or `announce_email` row in
  `notification_outbox`, carrying title, status/verb, affected services,
  update body, next-update/window times and `page_url`.

**Status Codes:** `200 OK` | `400 Bad Request` (invalid URL/email/field) |
`403 Forbidden` (admin/CSRF).

---

## Reliability: Uptime & Latency (Phase 3)

### GET `/api/uptime` (admin)

Returns `{"services": {<name>: {"id", "publish_latency", "uptime_30",
"uptime_90", "latency_series", "latency_svg"}}}`. Each uptime history has
`days`, `entries` (one per UTC day with `state` = `up|degraded|down|unknown|maintenance`,
`uptime_pct`, `avg_latency_ms`, `max_latency_ms`, `total`), plus summary
`uptime_pct` (None when no known days), `known_days`, `unknown_days`,
`maintenance_days`. Missing days are `unknown` and never counted as up;
maintenance days are excluded from the percentage. `latency_series` is the
30-day daily average series (None for gaps) used to build the inline SVG
`latency_svg` (no external assets).

**Status Codes:** `200 OK` | `403 Forbidden` (admin)

### POST `/api/items/<item_id>/publish-latency` (admin + CSRF)

`{"enabled": true|false}` — opt one service's latency sparkline onto the
published static page (R3: admin view first, published per service by choice).
Also exposed as a per-row toggle in the dashboard Reliability panel.

**Status Codes:** `200 OK` (`{"ok": true, "item_id", "publish_latency"}`) |
`400 Bad Request` (non-boolean) | `403 Forbidden` | `404 Not Found`.

---

## Static Page Publishing (Phase 1)

The background publisher (one process, guarded by `instance/.publisher.lock`)
renders the page and pushes it on change (debounced), retries failures with
backoff, and republishes on a heartbeat. State lives in the `publish_state`
table. Configuration lives under `publishing:` in `config.yaml` — see
[configuration.md](configuration.md#publishing-optional).

### GET `/api/publish` — Publishing Status (admin)

```json
{
  "enabled": true,
  "paused": false,
  "configured": true,
  "destination": {"type": "directory", "target": "/var/www/status/index.html"},
  "last_success": "2026-12-31 04:00:00 UTC",
  "last_attempt": "2026-12-31 04:00:00 UTC",
  "last_error": "",
  "consecutive_failures": 0,
  "alert_state": "ok",
  "pending": false,
  "heartbeat_seconds": 300,
  "stale_after_seconds": 900
}
```

**Status Codes:** `200 OK` | `403 Forbidden` (admin; `401` if `admin_only` blocks an anonymous caller first)

### POST `/api/publish/now` — Publish Immediately (admin + CSRF)

Renders the current state and pushes it now. Works while paused; requires a
configured destination. A push failure is reported in `result.error` and still
returns `200` with `ok: false`; repeated failures send one alert and a
subsequent success sends one recovery notice through the webhook/email outbox.

```json
{"ok": true, "result": {"published": true, "reason": "published",
                        "fingerprint": "…", "bytes": 12345,
                        "destination": {"type": "directory", "path": "…"}}}
```

**Status Codes:** `200 OK` (published or push error in result) | `400 Bad Request` (destination not configured) | `403 Forbidden`

### POST `/api/publish/pause` — Pause/Resume Automatic Publishing (admin + CSRF)

```json
{"paused": true}
```

Persists `publishing.paused` in `config.yaml`.

**Status Codes:** `200 OK` (`{"ok": true, "paused": true}`) | `400 Bad Request` (`paused` must be a boolean) | `403 Forbidden`

### GET `/api/publish/preview` — Preview Published Page (admin)

Renders the current state with the same deterministic renderer and serves it
standalone (`text/html; charset=utf-8`) with its own preview CSP
(`script-src 'unsafe-inline'`, `style-src 'unsafe-inline'`, `img-src data:`) so
the export's inline theme/age scripts run in the preview. `Cache-Control: no-store`.

**Status Codes:** `200 OK` | `403 Forbidden`

---

*Document version: 1.9 | Last updated: 2026-12-31 | Author: Simar Sahni*


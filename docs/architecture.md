# Status My Page — Architecture Overview

## Table of Contents

- [1. System Design](#1-system-design)
- [2. Data Flow](#2-data-flow)
- [3. Technology Stack](#3-technology-stack)
- [4. Component Diagrams](#4-component-diagrams)
- [5. Healthcheck Worker](#5-healthcheck-worker)
- [6. Security Architecture](#6-security-architecture)

---

## 1. System Design

### 1.1 Architecture Model

```
┌─────────────────────────────────────────────────────────┐
│                    Client Browser                       │
│  ┌──────────────┐  ┌──────────────────────────────────┐ │
│  │   HTML UI    │  │ Vanilla JS (app.js,             │ │
│  │ (Jinja2      │  │  healthchecks.js, slack.js)     │ │
│  │  templates)  │  │ DOM-manip, drag-drop, admin UI   │ │
│  └──────────────┘  └──────────────────────────────────┘ │
└─────────────────────────┬───────────────────────────────┘
                          │ HTTP over TCP
                          ▼
┌─────────────────────────────────────────────────────────┐
│                  Flask Application Server               │
│                                                         │
│  ┌─────────────────────────────────────────────────┐    │
│  │              URL Router (Flask, app.py)         │    │
│  │  GET    /               → render index.html     │    │
│  │  GET/POST /api/*   → status CRUD, healthchecks  │    │
│  └────────────────────────┬────────────────────────┘    │
│                           │                             │
│  ┌────────────────────────▼────────────────────────┐    │
│  │      Request Validation Layer (statuspage/auth) │    │
│  │  • CSRF token verification (timing-safe)        │    │
│  │  • Authentication check (session admin flag)    │    │
│  │  • Rate-limiting (check_mutation_rate)          │    │
│  │  • Login lockout (failed-attempt window)        │    │
│  └────────────────────┬────────────────────────────┘    │
│                           │                             │
│  ┌────────────────────────▼────────────────────────┐    │
│  │     Business Logic Layer (statuspage/services)  │    │
│  │  • toggle_item()       → cycles status          │    │
│  │  • rename_item()       → updates name           │    │
│  │  • delete_item()       → removes + compacts     │    │
│  │  • set_notes()         → writes notes to DB     │    │
│  │  • reorder_items()     → applies position map   │    │
│  │  • record_mutation()   → inserts history row    │    │
│  └────────────────────────┬────────────────────────┘    │
│                           │                             │
│  ┌────────────────────────▼────────────────────────┐    │
│  │        Persistence Layer (statuspage/db)        │    │
│  │  • SQLite (WAL mode, instance/status.db)        │    │
│  │  • Read-only YAML config.yaml (seeding input)   │    │
│  │  • archives/ JSON snapshots                     │    │
│  └─────────────────────────────────────────────────┘    │
│                                                         │
│  ┌─────────────────────────────────────────────────┐    │
│  │  Healthcheck worker (statuspage/_healthcheck_   │    │
│  │  impl.py; facade in statuspage/healthcheck.py)  │    │
│  │   daemon, fcntl single-instance lock            │    │
│  │   curl / ping / tcp / soap dispatch             │    │
│  │   due probes run in a bounded thread pool       │    │
│  │   → writes status + status_history via db.py    │    │
│  └─────────────────────────────────────────────────┘    │
└─────────────────────────────────────────────────────────┘
```

### 1.2 Tier Breakdown

| Tier                   | Component                                                                                         | Responsibility                                                                                  |
|------------------------|---------------------------------------------------------------------------------------------------|-------------------------------------------------------------------------------------------------|
| **Presentation**       | `templates/index.html` + `static/css/style.css` + `static/js/app.js`, `healthchecks.js`, `slack.js` | Client-side rendering, DOM manipulation, event binding, drag-drop reorder, healthcheck admin UI |
| **Web Server**         | Flask app with gunicorn or werkzeug dev server                                                    | HTTP routing, session management, response generation                                           |
| **Validation Gate**    | `require_admin()` guard chain (in `statuspage/auth.py`: session check, `check_csrf`, `check_mutation_rate`) | Security guards applied before any mutation; uniform 403 + `X-Auth-Error` header |
| **Domain Logic**       | `toggle_item()`, `set_notes()`, `reorder_items()` etc. (in `statuspage/services.py`)              | Core business operations, state transitions             |
| **Background Workers** | healthcheck worker (`statuspage/_healthcheck_impl.py`), alert outbox drainer (`statuspage/notify.py`), static-page publisher (`statuspage/publish.py`) — each single-instance via an fcntl lock | Polling of healthcheck endpoints (curl/ping/tcp/soap), durable alert delivery, and change-driven static-page publishing |
| **Static Renderer**    | `statuspage/render.py` + `templates/static_page.html` / `static_fragment.html`                    | Pure snapshot → HTML rendering, viewer allowlist, page-age metadata                              |
| **Persistence**        | SQLite (WAL) — `status_items`, `status_history`, `healthcheck_samples`, `daily_rollups`, `notification_outbox`, `slack_outbox`, `publish_state`, `incidents`, `incident_updates`, `maintenance_windows`, `update_templates`, `service_groups`, `rate_limits` — YAML config, JSON archive snapshots | Data storage, versioned migrations (`PRAGMA user_version`), backup |

### 1.3 Design Decisions

1. **No ORM (raw SQL)** — SQLite is simple enough that SQLAlchemy adds complexity without benefit. Raw SQL via `sqlite3.Row` gives explicit control over every query.
2. **WAL-mode SQLite** — Enables concurrent reads during writes, so the healthcheck worker thread (which writes status on each poll) never blocks UI reads.
3. **Session-based auth (no JWT)** — Flask signed sessions store state server-side; no token expiration complexity needed for a personal dashboard. A 5-minute sliding idle timeout logs out inactive admin sessions.
4. **Config-driven seed data** — Service names in `config.yaml` act as read-only provisioning input; new items are inserted into SQLite on startup.
5. **Database as Single Source of Truth** — Runtime mutations (status, notes, reorder, items, history) are maintained directly in SQLite.
6. **Polling-free UI** — A prior SSE broadcast layer was removed; the client updates the DOM in response to each successful mutation (no long-lived connections holding gunicorn prefork slots). External consumers (uptime monitors, IFTTT, other dashboards) poll the public `GET /api/status` JSON endpoint.
7. **Package layout (`app.py` + `statuspage/`)** — `app.py` is a thin composition root (Flask app factory, route registration, security headers, bootstrap); each concern lives in `statuspage/`: `config.py` (parsing + migration + runtime state), `db.py` (schema + history), `services.py` (domain ops), `routes_*.py` (HTTP handlers, one cohesive module each exposing `register(app)`: public, admin, healthcheck, metrics, notifications, static, publish, incidents, maintenance, templates, groups, uptime — the old 900-line `routes.py` was split in C0), `incidents.py`/`maintenance.py`/`update_templates.py`/`groups.py`/`announcements.py` (Phase 2 content), `rollups.py` (Phase 3 daily rollups, uptime history, sparklines), `healthcheck_probes.py` (pure healthcheck parser/probes split out of `_healthcheck_impl.py`),
`statuspage/render.py` (deterministic static-page renderer: pure snapshot →
HTML, plus viewer content allowlist), `publish.py` (background publisher,
atomic directory/rsync push targets, publish state), `auth.py` (session/CSRF/rate-limit/lockout), `healthcheck.py` (integration facade; implementation in `statuspage/_healthcheck_impl.py`), `slack.py` (notification outbox), `logging_setup.py` (structured logs). `constants.py` holds shared tunables. The repo-root `healthcheck.py` is a compatibility alias so `import healthcheck` keeps working for tests and tooling.
   - *History:* an unfinished modular split (`routes_public.py`, `_healthcheck_{parsing,probing,worker}.py`) once sat in this package; nothing imported it, so it was **deleted** (2026-09-01, commit `9a98f46`). `ROUTES_REFACTOR_APPROACH.md` remains the tracking doc should the split ever be revisited.
8. **Healthchecks are validated at registration** — `type` must be one of `curl|ping|tcp|soap`; URLs/hosts go through `_safe_url`/`_safe_host` guards and numeric fields are bound-checked before the config is rewritten.
9. **Deterministic static renderer** — `render_static_page(snapshot)` is pure (no I/O, no clock; the timestamp is part of the snapshot) over Jinja templates with autoescaping, so the same state renders identical bytes apart from the timestamp. Only `VIEWER_ITEM_FIELDS` can leave the dashboard; notes on green services are internal and omitted from the source. CSS is the only `| safe` block.
10. **State-compare publisher** — a background loop fingerprints the rendered state (excluding the timestamp) against the last successful publish, debounces changes, retries failures with backoff, and heartbeats on schedule. Pushing is atomic per destination: temp file + `os.replace` for a directory target; rsync to a remote temp name + `mv` for SSH with `StrictHostKeyChecking=yes`, a pinned known-hosts file, a dedicated key and `IdentitiesOnly=yes`. Only the holder of `instance/.publisher.lock` publishes. State lives in `publish_state`.
11. **Private by default for new installs** — `settings.admin_only` gates anonymous reads behind the login page (shipped `true` with a loopback bind; existing installs opt in). `STATUS_TRUST_PROXY` accepts a trusted proxy IP/CIDR allowlist and feeds one `client_ip()` resolver to logs, login lockout and mutation limits (XFF walked right-to-left, skipping trusted hops).

---

## 2. Data Flow

### 2.1 Application Bootstrap

```
1. Parse config.yaml via yaml.safe_load() (path overridable with STATUS_CONFIG_PATH)
2. Validate `items` array — list of configured strings
3. migrate_db() — apply versioned schema migrations on an existing DB
   (init_db() on a brand-new DB: migrate + sync items from config into DB)
4. init_rate_limit_db() — rehydrate persisted lockout/mutation state
5. Healthcheck worker: _parse_healthchecks() → start_healthchecks()
   spawns the daemon worker thread if any healthcheck is configured
6. Alert drainer: start_notifier() (single process via instance/.notify.lock)
7. Publisher: start_publisher() (single process via instance/.publisher.lock;
   the loop is idle while publishing.enabled is false)
```

### 2.2 Request Lifecycle

#### Read Requests (Status Page Render)

```
GET /
  → _enforce_admin_only(): if settings.admin_only and no admin session
      → render templates/login.html only (no status data)
  → ensure live config is loaded
  → db.execute('SELECT * FROM status_items ORDER BY position')
  → Merge SQL rows with runtime notes/state
  → Jinja2 render templates/index.html with merged data
  → Inject CSRF token into <meta> tag (CSP-safe)
```

#### Mutation Requests

```
POST /api/toggle/<id> / POST /api/rename/<id> / etc.
  │
  ├── require_admin() guard chain (statuspage/auth.py), all failures → 403:
  │     • not admin → 403 + X-Auth-Error: not-logged-in
  │     • X-CSRF-Token mismatch → 403 + X-Auth-Error: csrf
  │     •   (3 failed CSRFs = full session wipe)
  │     • mutation rate limit (60 mutations/IP/60s) → 403 + X-Auth-Error: rate-limited
  │
  └── Domain function (toggle_item / set_notes / rename_item / delete_item / reorder_items)
       │
       ├── Validate input parameter (not empty, present, correct type)
       │
       ├── Execute single SQL statement within a transaction
       │
       └── Record history entry → status_history table
             (event_type "status" or "notes", old_value, new_value,
              occurred UTC, per-item prune to last 100 rows)
```

#### Healthcheck Admin Requests

```
POST/GET /api/healthchecks, PUT/DELETE /api/healthchecks/<name>
  → same auth+CSRF+rate guard chain
  → validate type (curl|ping|tcp|soap), _safe_url/_safe_host,
    numeric bounds
  → rewrite config.yaml healthchecks section (config.py)
  → worker picks it up on its next poll cycle (config re-read from disk each loop)
```

### 2.3 State Management

All state transitions and service entries are committed directly to SQLite (`instance/status.db`). `config.yaml` is used strictly on startup to seed any new services defined by the user without overwriting existing database state. Snapshots before DB initialization are automatically saved under `archives/`.

---

## 3. Technology Stack

| Layer            | Technology                       | Version Constraint           | Justification                                                           |
|------------------|----------------------------------|------------------------------|-------------------------------------------------------------------------|
| Runtime          | Python                           | CPython 3.10–3.14            | stdlib sqlite3, yaml via pyyaml                                         |
| Web Framework    | Flask                            | Latest from requirements.txt | Lightweight WSGI, built-in sessions                                     |
| Database         | SQLite                           | Bundled with Python 3        | Zero-config file-based DB, WAL mode                                     |
| Config Format    | YAML (PyYAML)                    | —                            | Human-editable, standard for config files                               |
| Password Hashing | Werkzeug scrypt                  | Bundled with Flask           | FIPS-compliant cryptographic hash                                       |
| WSGI Server      | Gunicorn                         | 20+ (production only)        | Pre-fork worker model, signal handling                                  |
| External Checks  | curl (CLI) / ping (CLI)          | System packages              | `--proto-redir` (http/https), `--max-time` and `--max-redirs` caps; zero Python HTTP deps |
| Frontend         | Vanilla JS                       | ES6+                         | Zero dependencies, fast load times                                      |
| Styling          | CSS3                             | Modern browsers              | CSS custom properties, flexbox, media queries                           |

### Runtime Dependency Graph

```
app.py                      # composition root: app factory, route table, headers, bootstrap
├── flask                    # HTTP routing, sessions, Jinja2 templates
├── pyyaml (PyYAML)          # YAML config parsing + runtime persistence
├── python-dotenv            # .env.local / .env auto-loading at startup
├── werkzeug.security        # scrypt password hashing, secure cookie handling
│   └── flask                # indirect, via werkzeug
└── statuspage/              # application package
    ├── config.py            # config loading/migration, path getters, settings/slack loaders
    ├── db.py                # schema, seeding, history, archive prune
    ├── services.py          # domain operations (toggle/notes/rename/add/delete/reorder)
    ├── routes_*.py          # HTTP handlers by cluster, each with register(app)
    ├── incidents.py         # incidents + timestamped updates (C1)
    ├── maintenance.py       # maintenance windows, clock-derived state, suppression (C2)
    ├── update_templates.py  # reusable update text (C3)
    ├── groups.py            # service groups + grouped_items() (C4)
    ├── announcements.py     # announcement distribution list/channel (C5)
    ├── auth.py              # session, CSRF, rate limit, login lockout, idle expiry
    ├── healthcheck.py       # integration facade; loads implementation from _healthcheck_impl.py
    ├── _healthcheck_impl.py # worker thread, bounded probe pool, status writes, one-shot run
    ├── healthcheck_probes.py # pure parser/validators, ping/tcp/curl/soap probes, aggregation
    ├── slack.py             # persistent Slack outbox + digest flush on logout
    └── logging_setup.py     # structured access.log / app.log (rotating, per-request ids)
constants.py                 # shared tunables (timeouts, caps, ports)
(healthcheck.py at repo root = top-level compatibility alias for statuspage.healthcheck)
```

---

## 4. Component Diagrams

### 4.1 Session Authentication Flow

```
Client                          Server
  │                               │
  │ POST /login {user, pass}      │
  │──────────────────────────────>│
  │                               │ is_locked(ip)? (5 fail within 30s window)
  │                               │   yes → 429 + retry_after
  │                               │ werkzeug.security check_password_hash()
  │                               │   (timed against stored scrypt hash;
  │                               │    username compared timing-safely —
  │                               │    no user enumeration)
  │                               │ Failed? → record_attempt(ip) + 401
  │                               │ Success? → regenerate session (fixation
  │                               │   defense), start 5-min sliding idle
  │                               │   expiry clock, clear IP's fail list
  │ <─────────────────────────────│ {ok:true} + Set-Cookie
```

### 4.2 CSRF Token Lifecycle

```
Login Success ─────────────────► First Page Load ──────────────────► Mutation
       │                            │                                    │
       ├─ Generate new token         ├─ Inject into <meta> tag            ├─ Extract from header X-CSRF-Token
       ├─ Store in session           └─ Client reads:                     ├─ hmac.compare_digest() (timing-safe)
    Session: {                      document.querySelector(...)           ├─ On mismatch → per-IP failure counter++
         _csrf: "..."}                    .value                            3 failures = full session wipe
                                                          └─ On success → token rotated, failure counter cleared
```

### 4.3 Mutation Endpoint Guard Chain

Every mutation endpoint (`/api/toggle/*`, `/api/rename/*`, `/api/delete/*`, `/api/add`, `/api/notes/*`, `/api/reorder`, healthcheck CRUD, feed toggle) applies the `require_admin()` guard chain before executing the domain function. All three failure modes return **403** with an `X-Auth-Error` header so the client can tell them apart without the server leaking which guard tripped:

```
Incoming POST/PUT/DELETE /api/*
        │
  ┌─────▼──────────────┐  not logged in  ┌────────────────────────────┐
  │ session[admin]?    ├────────────────>│ 403 X-Auth-Error:          │
  └──────┬─────────────┘                 │      not-logged-in         │
         │ True
  ┌──────▼──────────┐  mismatch ┌────────────────────────────┐
  │ check_csrf()    ├──────────>│ 403 X-Auth-Error: csrf     │
  └──────┬──────────┘           │ (3 fails = session wipe)   │
         │ Match                └────────────────────────────┘
  ┌──────▼───────────────────────────┐ rate exceeded (60/60s)  ┌─────────────┐
  │ check_mutation_rate(ip)          ├────────────────────────>│ 403         │
  │ Within rate limit?               │                         │ X-Auth-Error:│
  └──────┬───────────────────────────┘                         │ rate-limited│
         │ Pass                                                └─────────────┘
  ┌──────▼──────────────────────┐
  │ Execute Domain Function     │
  │ toggle_item / set_notes etc │
  └──────┬──────────────────────┘
         │ Success
  ┌──────▼──────────────────────┐
  │ record_history()            │  INSERT INTO status_history
  │ (event_type "status"/       │  + per-item prune (outer item_id filter,
  │  "notes", old_value,        │      keeps last 100 rows per item)
  │  new_value, occurred UTC)   │  + Slack outbox enqueue (best-effort)
  └──────┬──────────────────────┘
         │ DB Committed
  ┌──────▼──────────────────────┐
  │ Return JSON {ok: True}      │
  └─────────────────────────────┘
```

---

## 5. Healthcheck Worker

A daemon thread (`statuspage/_healthcheck_impl.py`) polls each configured check at its own `interval` and drives the item's DB status automatically. Due probes run concurrently in a bounded thread pool (8 workers) so one slow endpoint cannot delay other services' intervals; result handling (fail counters, status flips, scheduling) is applied serially afterwards. It is the only writer of healthcheck-driven status rows, and it shares the same history table the admin mutations write.

Checks are keyed by **check name** and linked to a service through their `service` field, so one service may own several checks of different kinds (ICMP + HTTP + TCP). Each check tracks its own last known status in memory across cycles; after a cycle the service's status is computed once from all of its checks, worst-first (`aggregate_service_status`, `_apply_service_status`): any `red` → red, else any `degraded` → degraded, else green, and a check that has never reported contributes no opinion. This is deliberate — when each check wrote the service row directly, the last writer won and a passing check could mask a failing one. Aggregating also means N checks cause one status write (and therefore at most one history row) per cycle rather than N. The top-level `healthcheck.py` is a compatibility alias that loads the implementation under the historical module name — both import paths resolve to the same module object.

```
worker loop (one thread, fcntl-locked to a single instance)
  │
  for each healthcheck entry (name, type, ...):
  │
  ├── type == curl   → curl -s -o - -w "\n%{http_code}" → code in healthy_codes?
  │                    (+ optional expected_string substring match)
  ├── type == ping   → ping -c1 -W timeout host → exit code 0?
  ├── type == tcp    → socket.create_connection((host, port), timeout) → connected?
  └── type == soap   → curl POST soap body → code in healthy_codes AND
                       (expected_string absent OR in body)
  │
  └── on change → db.set_status + history row (per-item prune)
     healthy→unhealthy and unhealthy→healthy both recorded (event_type="status")
```

**Safety caps** (statuspage/healthcheck_probes.py): `HEALTHCHECK_INTERVAL_DEFAULT` 60s, `HEALTHCHECK_TIMEOUT_DEFAULT` 10s, `HEALTHCHECK_RETRIES_DEFAULT` 2 (retries are clamped to a minimum of 1 at parse time — see the retry ladder above). Redirect depth 5, curl max-time = timeout + 5.

> Note: the running healthcheck implementation is `_healthcheck_impl.py`
> (loaded as top-level `healthcheck` via the repo-root alias) plus its pure
> helper module `healthcheck_probes.py` (split in Phase 3/R1 to stay under the
> size budget; the worker re-imports those names so the single-module shim and
> monkeypatch contract are unchanged). An earlier unfinished modular split
> (`_healthcheck_parsing.py`, `_healthcheck_probing.py`,
> `_healthcheck_worker.py`) was never imported and was deleted
> (commit `9a98f46`); test docstrings reference the historical function names
> and resolve against the current modules.

**Restart semantics:** `PUT /api/healthchecks/<name>` (or delete/create) changes take effect on the worker's *next poll cycle* — it re-reads config from disk every loop rather than restarting. No process restart is needed. The per-item history prune carries an outer `item_id = ?` filter so one item flipping can never wipe another item's history (regression-tested).

---

## 5.1 Static Page Rendering & Publishing (Phase 1)

```
DB + config + CSS + logo + title
        │  build_snapshot_from_live()
        ▼
snapshot  ── content_fingerprint() ──► compare with publish_state.last_hash
        │                                      │
        │                                      ├─ equal & heartbeat due → react?
        │                                      ├─ different → debounce → publish
        ▼                                      ▼
render_static_page(snapshot)  ──►  push_html(html, destination)
  (pure Jinja, 2 templates)          ├─ directory: temp + fsync + os.replace
                                     └─ ssh: rsync to temp name + ssh mv
```

- **Snapshot & allowlist:** `viewer_item()` projects each row onto `id, name,
  status, label, notes, show_notes`; green-service notes are dropped.
  `statuspage/render.py` renders `templates/static_page.html` (which includes
  `static_fragment.html`) with autoescaping. `generated_at`/`generated_iso`,
  `stale_after_seconds` and `reload_seconds` travel in the snapshot.
- **Publisher (`statuspage/publish.py`):** `maybe_publish()` debounces a changed
  fingerprint (`pending_hash`/`pending_since` in DB state), retries failures with
  exponential backoff up to `retry_max_seconds`, publishes immediately on first
  run, and forces a heartbeat republish after `heartbeat_seconds`. Manual
  `publish_once(force=True, manual=True)` bypasses pause. One failure transition
  enqueues one alert to the webhook/email outbox; the next success enqueues one
  recovery notice (`alert_state` in state).
- **Push targets:** directory writes into the destination directory and
  `os.replace`s over `<filename>`; SSH runs `rsync -az --chmod=F0644` over
  `ssh` with the dedicated key and pinned `UserKnownHostsFile`, uploading to
  `<path>.tmp-<pid>` and finalising with a remote `mv -f` (cleanup `rm -f` on
  failure). Host/user/path/filename are validated against option injection.
- **Admin API (`statuspage/routes_publish.py`):** `GET /api/publish`,
  `POST /api/publish/now`, `POST /api/publish/pause`,
  `GET /api/publish/preview`. Preview sets its own permissive CSP so the
  export's inline scripts run; `app.security_headers` only sets the strict
  dashboard CSP when a response has not already set one.
- **Page age (P6):** the published page embeds the generation timestamp and
  stale threshold; its inline script shows a local "as of" time, unhides the
  stale banner once `Date.now() - generated` exceeds the threshold (no server
  involvement, so it works with the dashboard down), and reloads itself every
  `reload_seconds`.

---

## 5.2 Content: Incidents, Maintenance, Templates, Groups, Announcements (Phase 2)

- **Incidents (C1, DB migration v3):** `incidents` + `incident_updates`.
  Statuses are `investigating → identified → monitoring → resolved`; every
  create or update appends a timestamped `incident_updates` row, updates
  `updated_at` (and `resolved_at`), and queues one announcement. The snapshot
  includes the 10 most recent incidents with their update timeline via the
  viewer projection (`VIEWER_INCIDENT_FIELDS`), and the publish fingerprint
  includes them, so opening/updating/resolving changes what gets published.
- **Planned maintenance (C2):** `maintenance_windows` stores start/end/
  affected services; state (`upcoming`/`active`/`ended`) is derived from the
  clock on read — no scheduler, restarts just read the table. Active windows
  mark affected services with the `Maintenance` state/title in both the
  dashboard and static snapshot, and `notify.enqueue_status_change` +
  `slack.enqueue_status_change` consult `maintenance.is_service_suppressed()`
  so status flips during a window do not alert.
- **Update templates (C3):** `update_templates` CRUD; selecting one only fills
  the incident update form text on the client — no server mutation, no publish,
  no announcement.
- **Service groups (C4):** `service_groups` (name, position, owner,
  contact_url) plus `status_items.group_name`. `groups.grouped_items()` feeds
  both the dashboard template and the static snapshot/renderer, giving the
  same sections, owner labels and contact links in both.
- **Announcements (C5):** `announcements.py` config (`announcements:` block,
  `/api/announcements` admin API) queues `announce_webhook` / `announce_email`
  rows into `notification_outbox` — one per update per enabled channel — with
  the configured `page_url`. `notify.flush()` delivers them with the same
  retry/outbox semantics; email reuses the `notifications.email.relay` relay.

---

## 5.3 Reliability: Rollups, Uptime History and Sparklines (Phase 3)

- **R1 daily rollups:** `daily_rollups` (migration v4), keyed `(service, day)`
  with `total`, `ok`, `latency_sum`, `latency_count`, `latency_max`.
  `metrics.record_sample()` folds each probe sample into the rollup before the
  24h sample window can prune it; `rollups.rebuild_day()` recomputes a day
  from present samples. Rows older than 365 days are pruned on write.
  `_healthcheck_impl.py` was split so the worker stays under the size budget:
  pure parsing/validation/probe helpers + `aggregate_service_status` live in
  `healthcheck_probes.py`, re-imported into the worker namespace to preserve
  the single-module `healthcheck` shim contract.
- **R2 uptime history:** `rollups.uptime_history(conn, service, days=30|90)`
  emits one entry per UTC day: `up` (100%), `degraded` (partial), `down`
  (0 ok), `unknown` (no rollup row/zero samples) or `maintenance` (day overlaps
  a maintenance window affecting the service — excluded from the percentage).
  Unknown days are never treated as up; the summary reports `uptime_pct` over
  known days plus `known_days`/`unknown_days`/`maintenance_days`. The dashboard
  and static snapshot carry `uptime_30`/`uptime_90` and render bars in
  `templates/_reliability.html`; `GET /api/uptime` exposes the same to admins.
- **R3 latency sparklines:** `rollups.latency_series()` + pure
  `sparkline_svg()` produce an inline SVG polyline (gaps skipped, no external
  assets; only internally generated numeric coordinates are marked `| safe`
  in the template). The dashboard/admin panel shows it for every service; the
  published page shows it only when the service's `publish_latency` flag is
  enabled (`POST /api/items/<id>/publish-latency`), so the admin view comes
  first and publishing is a per-service choice.

---

## 6. Security Architecture

### 6.1 Threat Model

| Attack Vector                     | Mitigation                                                                                                                          | Location in Codea                                   |
|-----------------------------------|-------------------------------------------------------------------------------------------------------------------------------------|-----------------------------------------------------|
| Brute-force credential guessing   | 5 failed attempts per IP within a 30s sliding window → IP locked for 30s (`LOCKOUT_SECONDS`); lockout state persisted to DB so worker restarts can't reset it; timing-safe username check prevents account enumeration                        | `auth.py` (lockout helpers) + login route           |
| Session hijacking                 | Signed session cookies with `secure`, `httponly`, `samesite` flags; auto-rotated CSRF token; 5-min idle expiry                      | `auth.py`, `app.py` session-cookie config           |
| Session fixation                  | Session regenerated on login                                                                                                        | `auth.py` `login` route                             |
| Cross-Site Request Forgery (CSRF) | Per-session secret token accepted ONLY via the `X-CSRF-Token` header (never query/form — query strings are logged); token rotated after every successful mutation; 3 failures (per IP) wipe the entire session | `auth.py` `check_csrf()`;                             |
|                                   |                                                                                                                                         |  token injected into the page via `<meta>` tag for CSP compliance |
| Query-string CSRF bypass          | Token read ONLY from the request header, never from `request.args` (query strings are logged)                                             | `auth.py` `check_csrf()`                             |
| XSS                               | Zero `innerHTML` of user data; all sensitive content via `textContent`; DOM built with `createElement()`                            | `static/js/*.js`                                    |
| SQL Injection                     | Parameterized queries (`?` placeholders); no string interpolation into SQL                                                          | `statuspage/db.py`, `services.py`                   |
| Plaintext password disclosure     | Only scrypt hashes in `.env` / config; never logged or returned                                                                     | `auth.py`, `config.py` `_base` filtering            |
| Configuration exposure            | `_base.admin` (hash + secret) filtered from exposed config; `.env` is 0600                                                          | `config.py` `load_config()`                          |
| Internal detail leaking to viewers | Static export and published page are built from the `VIEWER_ITEM_FIELDS` allowlist; green-service notes never enter the snapshot or HTML | `statuspage/render.py` `viewer_item()`               |
| Anonymous read of dashboard data  | `settings.admin_only` before-request gate returns only `templates/login.html` + static assets; other reads are `401` JSON             | `app.py` `_enforce_admin_only()`, route modules        |
| Spoofed client IP behind proxy    | `STATUS_TRUST_PROXY` is an explicit proxy IP/CIDR allowlist; XFF is walked right-to-left skipping trusted hops and validated as an IP; one `client_ip()` feeds logs and rate limits | `logging_setup.py` `client_ip()`                     |
| Malicious publish destination     | Destination host/user/path/filename validated (no option injection/whitespace); SSH uses `StrictHostKeyChecking=yes`, pinned known-hosts, `IdentitiesOnly=yes`, `BatchMode=yes`, argv lists (no shell) | `statuspage/publish.py`                              |
| SSRF via healthcheck URLs         | `_safe_url` (http/https only, no userinfo, host allowlist of TLDs) + curl `--proto-redir` pinned to http/https; `_safe_host` for ping/tcp | `config.py` validation, `healthcheck.py` dispatch   |
| Healthcheck DoS                   | per-check timeout + worker-thread cap + curl `--max-time` / `--max-redirs`                                                            | `healthcheck.py`, `constants.py`                    |

### 6.2 Defense-in-Depth Layers

```
Layer 1: Network Level (Reverse Proxy)
   ├── HTTPS termination (Nginx/Caddy)
   └── X-Forwarded-Proto → Flask secure cookie handling

Layer 2: Transport Level (Flask Headers)
   ├── Content-Security-Policy: default-src 'self'
   ├── X-Content-Type-Options: nosniff
   ├── X-Frame-Options: DENY
   ├── Referrer-Policy: strict-origin-when-cross-origin
   └── Permissions-Policy

Layer 3: Application Level (Auth + CSRF + Rate Limit)
   ├── Request authentication (require_admin guard)
   ├── CSRF validation (check_csrf) with timing-safe comparison
   ├── Mutation rate limiting (check_mutation_rate: 60 muts/IP/60s)
   └── Login lockout (failed-attempt sliding window per IP)

Layer 4: Data Level (SQL Parameterization)
   └── All queries use ? placeholders; no string formatting

Layer 5: Persistence Level (Cryptographic Hashes)
   └── werkzeug scrypt hashing with salt; raw password never stored or logged
```

### 6.3 Lockout Mechanism Details (MC/DC D6)

The lockout uses a **timestamp sliding window** per IP: each failed login
appends a timestamp; on the next login attempt, entries older than
`LOCKOUT_SECONDS` (30s) are pruned, and the IP is locked while ≥
`MAX_LOGIN_ATTEMPTS` (5) fresh failures remain. The lockout expiry is tracked
in `_lockout_until` so the API can return a real `retry_after` count.

```python
def is_locked(ip: str) -> bool:
    now = time.time()
    ts = _failed_logins.get(ip, [])
    if not ts:
        return False
    ts = [t for t in ts if now - t < LOCKOUT_SECONDS]   # prune stale entries
    if ts:
        _failed_logins[ip] = ts
    else:
        _failed_logins.pop(ip, None)
    if len(ts) >= MAX_LOGIN_ATTEMPTS:                    # 5 fresh failures
        _lockout_until[ip] = max(_lockout_until.get(ip, 0), ts[-1] + LOCKOUT_SECONDS)
        return True
    return False
```

**Key insight**: the pruning step is what makes the lockout always expire —
including lockouts rehydrated from the persisted rate-limits table after a gunicorn
worker restart (stale persisted entries must never re-lock an IP permanently).
The `not ts` guard handles the edge case where an IP has a (now-empty) list
record without raising.

---

*Document version: 2.4 | Last updated: 2026-12-31 | Author: Simar Sahni*


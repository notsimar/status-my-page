# Functional System Test Specification — status-my-page

| | |
|---|---|
| **Document ID** | SMP-STS-001 |
| **Version** | 1.0 |
| **Date** | 2026-12-20 |
| **Author** | Simar Sahni |
| **System under test** | status-my-page (`main` @ `359feb6` + feature work in progress) |
| **Test level** | Functional system test (black-box, end-to-end over HTTP) |
| **Executable harness** | `scripts/system_test_walk.py` |
| **Last execution** | 2026-12-20 — **33/33 PASS**, plus restart-persistence PASS |

---

## 1. Purpose

This document specifies the functional system tests for status-my-page: a
self-hosted status dashboard (Flask + SQLite/WAL + YAML config) that exposes a
public status page, an authenticated admin surface, background health
probing, SRE metrics, and outbound alerting (webhook, email, Slack).

It is written to be **executable by someone who has never seen the codebase**.
Every test case states its preconditions, the exact request sequence, the
expected observable result, and — for the recorded run — the actual result.

## 2. Scope

**In scope (functional behaviour at the system boundary):**

- Public dashboard rendering and static asset delivery
- Public JSON APIs and their redaction rules
- Authentication, session lifecycle, CSRF, rate limiting and lockout
- Status mutations: toggle, notes, rename, add, delete, reorder
- History timeline and its opt-in gate
- Healthcheck configuration CRUD, one-shot execution, background worker
- Golden-signal metrics (JSON + Prometheus exposition)
- Alerting: generic webhook, SMTP email relay, Slack digest
- Static HTML export
- Persistence of state across a process restart
- Input validation and injection resistance
- Security response headers

**Out of scope (covered elsewhere — see §11):**

- Structural/MC/DC proofs of boolean guards → `docs/testing.md`, 930 automated tests
- Installation, systemd, Docker, and backup scripts → `docs/deployment-guide.md`
- Load/performance/soak testing (no baseline exists yet)
- Browser-rendered UI interaction (covered by `tests/test_ux_features.py` and manual walkthrough `docs/walkthrough-2026-08-21.md`)

## 3. References

| Ref | Document |
|---|---|
| R1 | `docs/api-reference.md` — endpoint contracts |
| R2 | `docs/configuration.md` — config.yaml schema |
| R3 | `docs/architecture.md` — internal design |
| R4 | `docs/testing.md` — automated suite, MC/DC decision table |
| R5 | `ROADMAP.md` — open work and known debt |
| R6 | `scripts/system_test_walk.py` — this spec, executable |

## 4. Test approach

Three complementary levels, deliberately kept separate so a failure is
attributable:

| Level | Mechanism | Scope | Evidence |
|---|---|---|---|
| **L1 Unit / structural** | `pytest` (930 tests) | Functions, guards, MC/DC truth tables | `pytest -q` → exit 0 |
| **L2 Component** | `pytest` with Flask `test_client` | Routes with seeded temp DB | per-module results |
| **L3 Functional system** | `scripts/system_test_walk.py` over real HTTP against a running instance | End-to-end flows, real sockets, real SMTP, real subprocesses | this document, §9 |

L3 exists because L1/L2 run in-process with a patched config: they cannot prove
that a *deployed* instance serves the right headers, that a webhook actually
leaves the process, or that state survives a restart.

**Level assignment for multi-check aggregation** (several checks per service,
worst-of): proven at **L1** by `test_healthcheck_multi.py` (18 tests, stubbed
probes, real cycle path) and `D_hc13` (5 MC/DC tests), and verified once by hand
against a live instance (two checks: HTTP passing + TCP refused → `degraded` →
`red`, staying red while the passing check kept succeeding; recovering to
`green` after the target was fixed). It has **no L3 walker case yet** — adding
one would mean running the worker against the sink on two ports and asserting
the aggregate, which is worth doing before this behaviour is depended on in
production.

### Test design rules

1. **Black-box.** Assertions use only HTTP status, headers, and response bodies.
2. **Independent.** Each case sets its own precondition; the harness re-reads
   the CSRF token per mutation (tokens are single-use by design).
3. **Order-constrained where the system is.** Lockout and logout cases run last
   because a tripped lockout blocks subsequent logins for 30 s.
4. **No exotic tooling.** Stdlib only (`urllib`, `cookiejar`, `sqlite3`) so the
   harness runs anywhere the app runs.

## 5. Test environment

### 5.1 Prerequisites

| Item | Value |
|---|---|
| Host | Linux x86_64, Python 3.14 |
| Runtime deps | `pip install --no-index --find-links vendor -r requirements.txt` |
| Admin credential | `STATUS_ADMIN_PASS_HASH` (werkzeug scrypt hash) |
| Session secret | `STATUS_SECRET_KEY` |
| Metrics token (TC-24) | `STATUS_METRICS_TOKEN` |
| Ports used | app `8933`, healthcheck/webhook sink `8099`, SMTP sink `2526` |

### 5.2 Setup procedure (verified working)

```bash
# 1. Isolated instance (never test against the production config)
cp -a ~/Developer/status-my-page /tmp/sut && cd /tmp/sut
cat > config.yaml <<'YAML'
items:
- Web Frontend
- API Gateway
_base:
  admin: {user: admin}
  server: {host: 127.0.0.1, port: 8933}
healthchecks: {}
settings: {healthchecks_enabled: true, history_enabled: false}
slack: {enabled: false}
YAML

# 2. Start the sinks the healthcheck/alerting cases need
python3 scripts/system_test_sink.py &        # HTTP 8099 + SMTP 2526

# 3. Start the system under test
STATUS_ADMIN_PASS_HASH="$(python -c 'from werkzeug.security import generate_password_hash as g; print(g("e2epass"))')" \
STATUS_SECRET_KEY="systest-secret-0123456789abcdef" \
STATUS_METRICS_TOKEN="sys-token" \
python app.py &

# 4. Execute the suite
python scripts/system_test_walk.py http://127.0.0.1:8933
```

> **State reset between runs.** `history_enabled` and other settings **persist
> into `config.yaml`** when a test enables them. Resetting only `instance/`
> leaves a previous run's config in place and makes TC-12 fail for the wrong
> reason. Always recreate both `config.yaml` and `instance/`.

### 5.3 Timing tolerances

| Situation | Bound | Why |
|---|---|---|
| Alert delivery (TC-27) | ≤ 5 s | drainer wakes on enqueue; poll interval is 15 s |
| First probe after adding a healthcheck | ≤ 60 s | with zero checks configured the worker idles in a 60 s poll |
| Lockout expiry (TC-29 → later cases) | 30 s (`LOCKOUT_SECONDS`) | lockout state is persisted and rehydrated on restart |
| Session idle expiry (TC-08b) | 300 s (`ADMIN_SESSION_IDLE_TIMEOUT`) | sliding |

## 6. Entry and exit criteria

**Entry:** L1 suite green (930 passed); instance starts and answers `GET /`
with 200; sinks reachable.

**Exit:** all TC-01…TC-33 PASS; no open Severity-1/2 defects; restart
persistence verified; results recorded in §10.

**Suspension:** instance fails to start, or > 20% of cases fail (indicates an
environment fault, not a product fault).

## 7. Requirements inventory

Requirement IDs are used by the traceability matrix in §11.

| ID | Requirement |
|---|---|
| FR-01 | The public dashboard renders for anonymous visitors with current service states. |
| FR-02 | Static CSS/JS assets are served with correct content. |
| FR-03 | All responses carry the security header set (CSP, nosniff, frame-deny, referrer, permissions). |
| FR-04 | `GET /api/status` returns id/name/status/notes for all services, unauthenticated. |
| FR-05 | `GET /api/settings` exposes UI settings publicly. |
| FR-06 | `GET /api/healthchecks` is publicly readable but **redacts probe targets** (url/host/port). |
| FR-07 | Admin endpoints reject anonymous callers with 403 + `X-Auth-Error: not-logged-in`. |
| FR-08 | Valid admin credentials create a session; invalid ones do not. |
| FR-09 | Idle sessions expire after 300 s (sliding). |
| FR-10 | All mutations require the per-session CSRF token; tokens rotate on success. |
| FR-11 | Failed logins are rate-limited per IP: 5 failures → 429 lockout (30 s). |
| FR-12 | Status cycles green → degraded → red → green and reorders items into status groups. |
| FR-13 | Notes persist, are visible publicly, and are length-validated. |
| FR-14 | History records status/notes changes; the timeline is opt-in and 404 when disabled. |
| FR-15 | Rename rejects duplicates (409) and applies unique names. |
| FR-16 | Add creates a service; duplicate/empty names are rejected. |
| FR-17 | Delete removes the item and its history. |
| FR-18 | Reorder applies a position map and is reflected in display order. |
| FR-19 | Healthchecks support create/update/list/delete with validation. |
| FR-20 | One-shot healthcheck run returns per-check results without mutating status. |
| FR-21 | The background worker probes each due check on its own interval. |
| FR-22 | `GET /api/metrics` returns per-check latency/traffic/errors/saturation (admin). |
| FR-23 | `GET /metrics` serves Prometheus text, gated by a bearer token (404 when unconfigured). |
| FR-24 | Webhook alerts POST a signed JSON event per status change. |
| FR-25 | Email alerts are delivered through a user-configured SMTP relay. |
| FR-26 | Slack queues a digest and posts it on logout. |
| FR-27 | `GET /api/export/static` produces standalone HTML with inlined CSS. |
| FR-28 | All state (statuses, notes, order, history, samples, settings) survives restart. |
| FR-29 | Inputs are validated; oversized, empty, and script-bearing input is rejected. |
| FR-30 | Unknown item ids return 404, never a silent success. |
| FR-31 | Config writes are atomic with backup rotation and 0600 permissions. |
| FR-32 | Access and app logs record requests and warnings. |

## 8. Test cases

Format: **ID — title**, *requirement*, preconditions, steps, expected result.

### 8.1 Public surface

**TC-01 — Dashboard renders**
FR-01. Pre: instance running, no session.
Steps: `GET /`. Expected: 200; HTML contains `<title>`; seeded service names present.

**TC-02 — Static assets served**
FR-02. Steps: `GET /static/css/style.css`. Expected: 200; body non-empty CSS (contains custom-property definitions).

**TC-03 — Security headers present**
FR-03. Steps: `GET /`, inspect headers. Expected: all of `Content-Security-Policy`, `X-Content-Type-Options`, `X-Frame-Options`, `Referrer-Policy`, `Permissions-Policy` present.

**TC-04 — Public status API**
FR-04. Steps: `GET /api/status`. Expected: 200; JSON array; each element has `id`, `name`, `status`, `notes`; length equals configured items.

**TC-05 — Public healthchecks are redacted**
FR-06. Pre: at least one healthcheck configured. Steps: `GET /api/healthchecks` **without** a session. Expected: 200; JSON contains **no** `url`, `host`, or `port` keys (targets are internal-network detail).

**TC-05b — Admin endpoints deny anonymous callers**
FR-07. Steps: `GET /api/notifications`, then `GET /api/metrics`, no session. Expected: both 403; header `X-Auth-Error: not-logged-in`.

> **Design note:** `/api/status`, `/api/settings` and `/api/healthchecks` are
> intentionally public. Test cases must not assume every `/api/*` path is
> admin-only — that assumption produced 4 false failures in the first run.

### 8.2 Authentication and session

**TC-06 — Invalid credentials rejected**
FR-08. Steps: `POST /login {"user":"admin","pass":"wrong"}`. Expected: 401 (or 403 when rate-limited); no session created.

**TC-07 — Valid credentials create a session**
FR-08. Steps: `POST /login` with the correct password. Expected: 200; body `{"ok": true}`; session cookie set.

**TC-08 — Session probe reflects authentication**
FR-08. Steps: `GET /auth-check` with the session. Expected: 200; `{"admin": true}`.

**TC-08b — Idle session expiry** *(manual; 300 s)*
FR-09. Steps: log in; wait > 300 s without requests; `GET /api/notifications`. Expected: 403 `not-logged-in`. Automated equivalent: `tests/test_routes_and_features.py`.

**TC-09 — CSRF enforced on mutations**
FR-10. Steps: `POST /api/toggle/1` with a valid session but **no** `X-CSRF-Token`. Expected: 403; `X-Auth-Error: csrf`.

> Tokens rotate on every successful mutation. Clients must re-read
> `/api/csrf-token` (or the `csrf-token` meta tag) before each write.

### 8.3 Service management

**TC-10 — Status cycle**
FR-12. Steps: `POST /api/toggle/1` twice (with token, re-read between calls). Expected: 200 each; `status` differs between the two calls; sequence follows green→degraded→red.

**TC-11 — Notes persist and are public**
FR-13. Steps: `POST /api/notes/1 {"notes":"Investigating latency"}`; `GET /api/status`. Expected: 200; the item's `notes` equals the submitted text.

**TC-12 — History gate and recording**
FR-14. Pre: `settings.history_enabled: false`.
Steps: `GET /api/history/1` → expect **404** (timeline unreachable when disabled, not merely hidden). Then `POST /api/settings {"history_enabled": true}`; re-issue `GET /api/history/1`. Expected: 200 with `{"service", "entries":[…]}` and ≥ 1 entry reflecting earlier changes.

**TC-13 — Rename**
FR-15. Steps: `POST /api/rename/2 {"name":"API Gateway"}`; `GET /api/status`. Expected: 200; new name present.

**TC-14 — Duplicate name rejected**
FR-15. Steps: `POST /api/rename/1 {"name":"API Gateway"}` (already taken). Expected: 409.

**TC-15 — Add service**
FR-16. Steps: `POST /api/add {"name":"Cache Layer"}`; `GET /api/status`. Expected: 200; item count +1; new name present.

**TC-16 — Reorder**
FR-18. Steps: `POST /api/reorder {"order":{<idB>:0,<idA>:1}}`; `GET /api/status`. Expected: 200; first returned item is the one given position 0.

**TC-17 — Delete removes item**
FR-17. Steps: `POST /api/delete/<id>`; `GET /api/status`. Expected: 200; id absent from the listing.

### 8.4 Healthchecks

**TC-18 — Create healthcheck**
FR-19. Steps: `POST /api/healthchecks` with a curl check targeting a reachable URL; then `GET /api/healthchecks` as admin. Expected: 200; the new name appears in the full (unredacted) listing.

**TC-19 — One-shot run**
FR-20. Steps: `POST /api/healthcheck/run`. Expected: 200; body contains a `results` map with one entry per configured check; service status is **not** changed by a one-shot run.

**TC-20 — Delete healthcheck**
FR-19. Steps: `DELETE /api/healthchecks/<name>`. Expected: 200; absent from subsequent listings.

**TC-21 — Settings round-trip**
FR-05. Steps: `POST /api/settings {"history_enabled": true}`; `GET /api/settings`. Expected: `history_enabled` is `true`.

**TC-21b — Background worker produces samples** *(timing: ≤ 60 s)*
FR-21. Pre: check configured with `interval: 5`.
Steps: wait for a worker cycle; inspect `healthcheck_samples`. Expected: rows appear with `ok=1`, `latency_ms > 0`, and per-check `pool_saturation` set.

### 8.5 Metrics

**TC-22 — Static export**
FR-27. Steps: `GET /api/export/static`. Expected: 200; HTML containing `<html` and rendered `status-row` markup; CSS inlined.

**TC-23 — Golden signals JSON**
FR-22. Steps: `GET /api/metrics?window=60` as admin. Expected: 200; top-level keys exactly `window_minutes`, `generated_at`, `checks`.

**TC-24 — Prometheus token gate**
FR-23. Pre: `STATUS_METRICS_TOKEN` set.
Steps: `GET /metrics` with no header → **403**; with the correct `Authorization: Bearer <token>` → 200 and body containing `smp_check_*` series; with a wrong token → 403.
When the env var is unset the endpoint must return **404** (feature invisible).

### 8.6 Alerting

**TC-25 — Notification config redaction**
FR-24/25. Steps: `GET /api/notifications` as admin. Expected: 200; keys `webhook`, `email`, `queued`; **no** `password` field (only `has_password`).

**TC-26 — Notification save and validation**
FR-24/25. Steps: `POST /api/notifications {"webhook":{"url":"ftp://x"}}` → expect 400. Then save a valid webhook + relay + recipient → expect 200 and echoing masked values.

**TC-27 — Live alert delivery (webhook + email)**
FR-24/25. Pre: webhook receiver and SMTP sink running; both channels enabled and pointed at the sinks.
Steps: trigger a real status change (`POST /api/toggle/<id>`); wait ≤ 5 s.
Expected: webhook sink received a POST whose JSON body has `event: status_change`, the new status, and a `sha256=` HMAC signature when a secret is configured; SMTP sink received one message with `Subject: [Status] <service>: <label>` and the configured recipients.

**TC-28 — Logout clears the session**
FR-08. Steps: `POST /logout`; then `GET /api/notifications` → 403; `GET /api/settings` → 200 (public). Expected exactly that split.

> This split is the assertion: logging out must revoke admin access without
> breaking the public page.

**TC-29 — Login rate limiting**
FR-11. Steps: 7 consecutive bad logins from one IP. Expected: first five 401; then 429. The lockout persists across a restart (state is rehydrated from the DB).

### 8.7 Validation and robustness

**TC-30 — Input limits**
FR-29. Steps: `POST /api/notes/1` with 5000 chars → 400; `POST /api/add {"name":""}` → 400.

**TC-31 — Unknown ids**
FR-30. Steps: `POST /api/toggle/999999` → 404; `POST /api/notes/999999` → 404.

**TC-32 — Script injection in a name**
FR-29. Steps: `POST /api/add {"name":"<script>alert(1)</script>"}`. Expected: 400, **or** the stored value must not appear unescaped in the rendered page. Assert on the rendered page, not only on the API.

**TC-33 — Restart persistence**
FR-28. Steps: capture `GET /api/status`; stop and restart the process; compare.
Expected: byte-identical JSON (statuses, notes, ordering). Additionally, `healthcheck_samples` and settings persist.

### 8.8 Manual procedures (not in the harness)

| Case | Requirement | Procedure | Expected |
|---|---|---|---|
| MT-01 Slack digest | FR-26 | Configure Slack webhook; toggle a status; `POST /logout` | One digest message posted at logout; queue drained |
| MT-02 Config backup rotation | FR-31 | Save a config section twice; list `config.yaml.bak*` | Newest backup holds the previous content; files are `0600` |
| MT-03 Log quality | FR-32 | Issue requests including a malformed `User-Agent` | `logs/access.log` has one line per request with IP, method, path, status, duration, size; control characters stripped |
| MT-04 Static export hosting | FR-27 | Save `GET /api/export/static` to a file, open in a browser | Standalone page, no admin controls, correct colours, notes shown only for non-green services |
| MT-05 Deployment scripts | FR-31/32 | `install.sh` into a scratch prefix; `restart.sh`; `stop.sh` | Service starts, restarts, stops cleanly; `.env.local` is `0600` |

## 9. Execution record — 2026-12-20

Environment: Linux x86_64, Python 3.14.4, single-process Flask dev server on
`127.0.0.1:8933`, sinks on `8099`/`2526`, fresh `config.yaml` + empty `instance/`.

```
TC-01  PASS  GET / -> 200
TC-02  PASS  style.css -> 200, 26059b
TC-03  PASS  5/5 security headers
TC-04  PASS  2 items
TC-05  PASS  anon status=200, probe-target leaks=False
TC-05b PASS  notifications=403, metrics=403, err=not-logged-in
TC-06  PASS  bad login -> 401
TC-07  PASS  login -> 200
TC-08  PASS  auth-check -> {'admin': True}
TC-09  PASS  toggle w/o token -> 403 csrf
TC-10  PASS  green->degraded->red
TC-11  PASS  notes='Investigating latency'
TC-12  PASS  disabled=404, enabled=200, 3 entries
TC-13  PASS  renamed -> ['Web Frontend', 'API Gateway']
TC-14  PASS  duplicate rename -> 409
TC-15  PASS  add -> 200, 3 items
TC-16  PASS  reorder -> 200, head=Web Frontend
TC-17  PASS  delete -> 200
TC-18  PASS  create healthcheck -> 200
TC-19  PASS  run -> 200, ['sys-curl']
TC-20  PASS  delete healthcheck -> 200
TC-21  PASS  settings round-trip -> True
TC-22  PASS  export -> 200, 30137b
TC-23  PASS  keys=['checks','generated_at','window_minutes']
TC-24  PASS  no-token=403, valid=200, wrong=403
TC-25  PASS  password field absent, has_password present
TC-26  PASS  bad-url=400, save=200
TC-27  PASS  webhook=True, email=True, hmac_signed=True
TC-28  PASS  logout=200, admin-ep=403, public-ep=200
TC-29  PASS  codes=[401,401,401,401,401,429,429]
TC-30  PASS  oversized_notes=400, empty_name=400
TC-31  PASS  toggle=404, notes=404
TC-32  PASS  add_script_name=400, unsafe_names=[]
TC-33  PASS  /api/status identical before/after restart

SUMMARY: 33/33 passed
```

Additional observed evidence:

- TC-21b: 3 samples recorded, `ok=1`, `latency_ms` 6.38–6.63 ms.
- TC-33: `healthcheck_samples` retained across process exit (3 rows).
- TC-27: webhook body carried `X-SMP-Signature: sha256=…` which was recomputed
  independently and matched.

**Defects raised by this pass: none (product).** The first execution reported
4 failures; all were specification errors in the harness, later corrected:

| Symptom | Root cause | Resolution |
|---|---|---|
| "403 expected" on `/api/healthchecks` | Assumed admin-only; it is public and redacted | TC-05 rewritten to assert redaction, TC-05b added for admin-only paths |
| History returned no entries | `history_enabled` defaults to **false** | TC-12 now asserts 404-when-disabled, then enables and re-checks |
| Redaction "leak" | Substring `password` matched `has_password` | Assert on the `"password"` field name instead |
| Webhook "not received" | Event JSON is stored as an escaped string in the sink log | Match on `status_change` text, not a quoted key |

## 10. Defect reporting

Record each defect as:

```
ID:            DEF-<yyyymmdd>-<nn>
Title:         one-line summary
Severity:      1 Blocker | 2 Critical | 3 Major | 4 Minor | 5 Cosmetic
Requirement:   FR-nn
Test case:     TC-nn
Environment:   commit, Python version, config
Steps:         numbered reproduction
Expected:      observable expectation
Actual:        what happened (include status code / log excerpt)
Evidence:      response body, log lines, screenshot path
Suspected area:module
```

**Severity 1** = data loss, auth bypass, or the service cannot start.
**Severity 2** = a documented requirement is unusable (e.g. alerts never deliver).
**Severity 3** = requirement partially wrong, workaround exists.

## 11. Traceability matrix

| Requirement | Test case(s) | Automated equivalent |
|---|---|---|
| FR-01 | TC-01 | `test_routes_and_features.py`, `test_ux_features.py` |
| FR-02 | TC-02 | `test_routes_and_features.py` |
| FR-03 | TC-03 | `test_routes_and_features.py` |
| FR-04 | TC-04 | `test_routes_and_features.py` |
| FR-05 | TC-21 | `test_routes_and_features.py` |
| FR-06 | TC-05 | `test_healthcheck_admin.py` |
| FR-07 | TC-05b | `test_mc_dc.py::Test_D3_SecurityGuard` |
| FR-08 | TC-06, TC-07, TC-08, TC-28 | `test_routes_and_features.py` |
| FR-09 | TC-08b | `test_routes_and_features.py` (idle expiry) |
| FR-10 | TC-09 | `test_mc_dc.py::Test_D6/D9`, `test_metrics_mc_dc.py::Test_Dmx4` |
| FR-11 | TC-29 | `test_routes_and_features.py` (lockout) |
| FR-12 | TC-10 | `test_mc_dc.py`, `test_ux_features.py` |
| FR-13 | TC-11 | `test_structural.py::TestSetNotesPersistenceRegression` |
| FR-14 | TC-12 | `test_history.py` |
| FR-15 | TC-13, TC-14 | `test_routes_and_features.py` |
| FR-16 | TC-15 | `test_routes_and_features.py` |
| FR-17 | TC-17 | `test_mc_dc.py::Test_D7_PruneTargetGate` |
| FR-18 | TC-16 | `test_structural.py::TestReorderPersistenceRegression` |
| FR-19 | TC-18, TC-20 | `test_healthcheck_admin.py` |
| FR-20 | TC-19 | `test_healthcheck.py` |
| FR-21 | TC-21b | `test_healthcheck_mc_dc.py`, `test_metrics.py` |
| FR-22 | TC-23 | `test_metrics.py`, `test_metrics_mc_dc.py` |
| FR-23 | TC-24 | `test_metrics_mc_dc.py::Test_Dmx4_TokenGate` |
| FR-24 | TC-25, TC-26, TC-27 | `test_notifications.py`, `test_notify_mc_dc.py::Test_Dnt5` |
| FR-25 | TC-25, TC-26, TC-27 | `test_notifications.py` (real SMTP) |
| FR-26 | MT-01 | `test_slack.py`, `test_mc_dc.py::Test_D8/D10` |
| FR-27 | TC-22, MT-04 | `test_routes_and_features.py` |
| FR-28 | TC-33 | `test_restart_persistence.py` |
| FR-29 | TC-30, TC-32 | `test_input_filter.py` (100% coverage) |
| FR-30 | TC-31 | `test_routes_and_features.py` |
| FR-31 | MT-02, MT-05 | `test_install_robustness.py`, `test_mc_dc.py::Test_D11/D12` |
| FR-32 | MT-03 | `test_logging.py` |

## 12. Known limitations of this suite

1. **No non-functional coverage.** Latency under load, memory ceilings, and
   long-run stability are unmeasured.
2. **Single-region, loopback only.** Multi-host networking, proxies, and
   `STATUS_TRUST_PROXY` behaviour are untested here.
3. **No browser automation.** Render-time regressions (drag reorder, modals,
   theme toggle) rely on `test_ux_features.py` and manual checks.
4. **Alerting sinks are local.** Real webhook endpoints and production SMTP
   relays (auth, STARTTLS, rate limits) are exercised only by manual MT-01.
5. **Timing-sensitive cases.** TC-21b and TC-27 depend on a ≤ 60 s / ≤ 5 s
   bound; on a heavily loaded host, increase the wait rather than lowering the
   assertion.

## 13. Sign-off

| Role | Name | Result | Date |
|---|---|---|---|
| Test author / executor | Simar Sahni | 33/33 PASS | 2026-12-20 |
| Reviewer | _pending_ | | |
| Release approval | _pending_ | | |

---

*Document version: 1.1 | Last updated: 2026-12-31 | Author: Simar Sahni*

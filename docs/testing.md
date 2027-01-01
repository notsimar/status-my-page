# Testing & Quality Assurance Guide

## Table of Contents

- [1. Test Categories](#1-test-categories)
- [2. Running Tests](#2-running-tests)
- [3. Unit Tests (Structural / MC/DC)](#3-unit-tests-structural--mcdc)
- [4. Functional Tests](#4-functional-tests)
- [5. Healthcheck Tests](#5-healthcheck-tests)
- [6. Regression & Integration](#6-regression--integration)
- [7. Adding New Tests](#7-adding-new-tests)

---

## 1. Test Categories

This project organizes tests into four categories:

### Unit (Structural / MC/DC) — Multiple test files

Prove that every guard condition in compound boolean expressions **independently** controls the outcome. These are not "happy-path" tests — they are designed to fail at a specific gate.

| Decision | Location | Expression | Test File | Coverage |
|----------|----------|------------|-----------|----------|
| D3: SecurityGate | statuspage/auth.py (`require_admin`) | `_not_admin() or not _check_csrf() or not _check_mutation_rate(ip)` | Test_D3_SecurityGuard (16 tests across 5 endpoints) | Full MC/DC |
| D6: CsrfInternalGuard | statuspage/auth.py (`check_csrf`) | `not expected or not hmac.compare_digest(sent, expected)` | Test_D6_CsrfInternalGuard (4 tests) | Full MC/DC |
| D7: PruneTargetGate | statuspage/db.py L681 (`delete_item`) | `(cfg.get("service") or check_name) == name` | Test_D7_PruneTargetGate (3 tests) | Full MC/DC |
| D8: SlackEnqueueGate | statuspage/slack.py | `not enabled or not webhook_url` | Test_D8_SlackEnqueueGate (3 tests) | Full MC/DC |
| D9: CsrfMethodGate | statuspage/auth.py | `require_csrf and method not in (GET,HEAD,OPTIONS)` | Test_D9_CsrfMethodGate (4 tests) | Full MC/DC |
| D10: SlackFlushGate | statuspage/slack.py | `enabled` / `webhook_url` / delivery-ok | Test_D10_SlackFlushGate (4 tests) | Full MC/DC |
| D11: LogoPathEmptyTraversalGate | statuspage/config.py | `not _LOGO_PATH` / whitespace / `..` parts | Test_D11_LogoPathEmptyTraversalGate (5 tests) | Full MC/DC |
| D12: LogoLocalPathGate | statuspage/config.py | containment / is_file / size>0 | Test_D12_LogoLocalPathGate (5 tests) | Full MC/DC |
| D13: LogoDualModeGate | scripts/install_logo.sh | `LOGO_DARK or LOGO_LIGHT` | Test_D13_LogoDualModeGate (3 tests) | Full MC/DC |
| D_hc1: HealthResultGate | statuspage/_healthcheck_impl.py L241 (`_probe_result`) | `code is not None and code in healthy_codes` | Test_Dhc1_HealthResultGate (4 tests) | Full MC/DC |
| D_hc2: UrlSanitisation | statuspage/healthcheck_probes.py L220 | `not url or not isinstance(url, str) or not url.strip()` | Test_Dhc2_UrlSanitisation (5 tests) | Full MC/DC |
| D_hc3: TypeAutoDetection | statuspage/healthcheck_probes.py L163 | soap→tcp→ping→curl inference chain | Test_Dhc3_TypeAutoDetection (6 tests) | Full MC/DC |
| D_hc5: TcpValidation | statuspage/healthcheck_probes.py L203 | host type + `_safe_host` + port range | Test_Dhc5_TcpValidation (8 tests) | Full MC/DC |
| D_hc7: SoapResultGate | statuspage/healthcheck_probes.py L337 (`_run_soap_check`) | `code in healthy_codes and expected in body` | Test_Dhc7_SoapResultGate (4 tests) | Full MC/DC |
| D_hc12: HealthchecksEnabledSwitch | statuspage/_healthcheck_impl.py L461 (worker loop) | `isinstance(sec, dict) and not sec.get("healthchecks_enabled", True)` | Test_Dhc12_HealthchecksEnabledSwitch (3 tests) | Full MC/DC |
| D_hc13: MultiCheckAggregate | statuspage/healthcheck_probes.py L429 (`aggregate_service_status`) | `known` gate + max over `_STATUS_RANK` (red > degraded > green) | Test_Dhc13_MultiCheckAggregate (5 tests) | Full MC/DC |
| D_hc14: TypeChangePortGate | statuspage/routes_healthcheck.py L428 (`_apply_healthchecks_update`) | `new_type == "tcp" and hc_config.get("port") is None` | Test_Dhc14_TypeChangePortGate (3 tests) | Full MC/DC |
| D_idle1: SessionIdleGate | statuspage/auth.py L317 (`enforce_session_idle_expiry`) | `session.get("admin") and last is not None` | Test_D_idle1_SessionIdleGate (4 tests) | Full MC/DC |
| D_mx1: ErrorClassChain | statuspage/_healthcheck_impl.py L260 | `ok` / `detail.error_class or (classify_http(code) if code is not None else "") or "probe_error"` | Test_Dmx1_ErrorClassChain (4 tests) | Full MC/DC |
| D_mx2: PercentileBoundary | statuspage/metrics.py (`percentile`) | empty / `q <= 0` / `q >= 1` / rank clamp | Test_Dmx2_PercentileGate (5 tests) | Full MC/DC |
| D_mx3: MetricsSelection | statuspage/metrics.py (`golden_signals`) | `started_at >= cutoff` AND optional `check_name = ?` | Test_Dmx3_SelectionGate (4 tests) | Full MC/DC |
| D_mx4: MetricsTokenGate | statuspage/routes_metrics.py L58 (`metrics_prometheus`) | `not expected` (404) / `not compare_digest` (403) | Test_Dmx4_TokenGate (4 tests) | Full MC/DC |
| D_mx5: MetricsWindowGate | statuspage/routes_metrics.py L18 (`_metrics_window`) | `not raw` → default / `window < 1` → 400 | Test_Dmx5_WindowGate (4 tests) | Full MC/DC |
| D_nt1: NotifyFanout | statuspage/notify.py (`enqueue_status_change`) | `old != new` + (webhook.enabled ∧ url) + (email.enabled ∧ relay.host ∧ recipients) | Test_Dnt1_EnqueueFanout (8 tests) | Full MC/DC |
| D_nt2: WebhookUrlGate | statuspage/notify.py (`normalize_webhook_url`) | `not url` / scheme ∉ {http,https} / `not netloc` | Test_Dnt2_WebhookUrlGate (4 tests) | Full MC/DC |
| D_nt3: RecipientFilter | statuspage/notify.py (`normalize_recipients`) | blank → skip / `not EMAIL_RE` → raise / duplicate (ci) → drop | Test_Dnt3_RecipientFilter (4 tests) | Full MC/DC |
| D_nt4: RelayGate | statuspage/notify.py (`normalize_relay`) | security ∈ modes / 1≤port≤65535 / from valid / host⇒from | Test_Dnt4_RelayGate (7 tests) | Full MC/DC |
| D_nt5: FlushDispatch | statuspage/notify.py (`flush`) | channel routing + per-channel enabled + `attempts < max` | Test_Dnt5_FlushDispatch (6 tests) | Full MC/DC |
| D_nt6: EmailPrereqGate | statuspage/notify.py (`send_email`) | `not host` / `not recipients` / `not from_addr` | Test_Dnt6_EmailPrereqGate (3 tests) | Full MC/DC |
| D_seed1: SeedItemFilter | statuspage/db.py L408 (`compute_seed_items`) | `isinstance(n, str) and n.strip()` | Test_D_seed1_SeedItemFilter (4 tests) | Full MC/DC |
| D_inc_status: IncidentStatus | statuspage/incidents.py L59 (`_validate_status`) | `not isinstance(status, str) or status not in INCIDENT_STATUSES` | Test_D_inc_status (3 tests) | Full MC/DC |
| D_mnt_state: MaintenanceState | statuspage/maintenance.py L75 (`_state`) | `if now < start: 'upcoming'; if now <= end: 'active'` | Test_D_mnt_state (4 tests) | Full MC/DC |
| D_ann_enqueue: AnnounceChannels | statuspage/announcements.py L121 (`_enqueue`) | `if not conf["enabled"]: return; if conf["webhook_url"]; if conf["email_recipients"]` | Test_D_ann_enqueue (4 tests) | Full MC/DC |
| D_maint_item: MaintenanceItemState | statuspage/render.py L104 (`viewer_item`) | `window.get("state") == "active" and item["name"] in window.get("affected_services", [])` | Test_D_maint_item (4 tests) | Full MC/DC |
| D_up1: UptimeDayState | statuspage/rollups.py L204 (`uptime_history`) | `uptime_pct >= 100 → up; elif ok == 0 → down; else degraded` | Test_D_up1 (3 tests) | Full MC/DC |
| D_spark1: SparklineValuesGate | statuspage/rollups.py L248 (`sparkline_svg`) | `if present: ... if val is None: continue` | Test_D_spark1 (3 tests) | Full MC/DC |

**Total: 36 decisions, every one with condition-level proofs (counts are the
tests pytest collects per decision class, measured 2026-12-31).
`test_healthcheck_mc_dc.py` holds 40 tests (38 decision tests + 2 worker-lock
tests). D3, D6–D13, D_idle1 and D_seed1 live in `test_mc_dc.py`; the Phase 2
classes (D_inc_status, D_mnt_state, D_ann_enqueue, D_maint_item) live in
`test_phase2_mc_dc.py`; D_hc* in
`test_healthcheck_mc_dc.py`; D_nt* in `test_notify_mc_dc.py`; D_mx* in
`test_metrics_mc_dc.py`; Phase 3 D_up1/D_spark1 in `test_phase3_mc_dc.py`. Retired 2026-12-31: D1, D2, D4, D5 — their expressions
were deleted with the YAML runtime-state code; the behaviour they covered is
pinned by `TestRestartPersistenceRegression` (`test_mc_dc.py`) and
`TestReorderPersistenceRegression` / `TestSetNotesPersistenceRegression`
(`test_structural.py`).**

> D_mx1 is the reason this suite exists: writing the truth table exposed that
> `classify_http(None)` returns `"no_response"` (truthy), so the `"probe_error"`
> fallback was unreachable dead code and failed ping/tcp probes were labelled as
> response problems. The `http_code is not None` guard was added to fix it.

### Functional — `tests/test_history.py` + `tests/test_routes_and_features.py`

End-to-end HTTP tests that verify the API behavior against a running server with a seeded database.

**test_history.py (19 scenarios, T0–T18):**
- **T0–T2**: Server reachable, admin login, adding a service creates an item
- **T3–T8**: Fresh item starts with empty history; status toggle and notes update each record an entry; entries carry `event_type`/`old_value`/`new_value`/`occurred` (ISO-8601 UTC); newest-first ordering; full green→degraded→red→green cycle captured
- **T9–T11**: Non-existent item_id → 404; duplicate notes don't re-record; endpoint readable without authentication
- **T12–T13**: Item deletion cascades to `status_history`; pruning caps entries at `MAX_HISTORY_PER_ITEM`
- **T14–T18**: Admin history clear (`POST /api/history/<id>/clear`) — rows removed with count returned, other items untouched, 404 for missing item, admin+CSRF required, no-op on empty history

Note: the module enables the (default-off) history feature via the `_history_on` fixture before the suite and restores the default afterwards.

**test_routes_and_features.py:**
- Auth: login, logout, rate limiting, auth-check, CSRF token endpoints
- Mutations: add (409 conflict), rename, delete (404), reorder, toggle
- **Page Settings (11 tests):** `GET /api/settings` public read; `POST /api/settings` admin+CSRF toggle (non-admin 403, missing key 400, non-bool 400); `/api/history/<id>` 404-while-disabled vs 200-when-enabled (proven by round-trip on the same item); 🕙 button present/absent in rendered HTML by state; writes persist to `settings:` in config.yaml without clobbering sibling sections
- Security: headers, DB archive snapshots, backup rotation
- Admin credential validation (missing STATUS_ADMIN_PASS_HASH)

### Healthcheck — `tests/test_healthcheck.py` + `tests/test_healthcheck_mc_dc.py`

**test_healthcheck.py (101 tests):**
- URL scheme validation (http/https only)
- Host/IP validation for ping (rejects options, command injection)
- Config parsing: defaults, custom intervals, healthy_codes, SOAP auto-detection
- Real subprocess tests: ping localhost, curl connection refused, curl binary present
- Healthcheck endpoints: GET /api/healthchecks, POST /api/healthcheck/run (admin+CSRF)
- Worker thread: no-op when unconfigured, _set_health_status DB mutations
- **Exception paths (17 tests):** TimeoutExpired, FileNotFoundError, OSError for ping/curl/soap; empty stdout, no newline, non-digit status codes, out-of-range codes, non-whitelisted codes, expected_string missing/found

**test_healthcheck_mc_dc.py (40 tests):**
- MC/DC for D_hc1 (health result gate) — 4 tests
- MC/DC for D_hc2 (URL sanitisation) — 5 tests
- MC/DC for D_hc3 (type auto-detection chain) — 6 tests
- MC/DC for D_hc5 (TCP host/port validation) — 8 tests
- MC/DC for D_hc7 (SOAP result gate) — 4 tests
- MC/DC for D_hc12 (healthchecks_enabled worker-pause switch) — 3 tests
- MC/DC for D_hc13 (multi-check worst-of aggregation) — 5 tests
- MC/DC for D_hc14 (tcp type change requires a port) — 3 tests
- Worker file lock tests (fcntl) — 2 tests

### Smoke — `tests/test_health.sh`

Manual post-deploy smoke tool — run against a deployed URL; **not executed by
CI or `scripts/validate.sh`**. Shell-based suite of 8 live-server checks (H0–H7:
page render + status rows,
overall badge, static assets, `/auth-check`, login, unauthenticated mutation
→ 403, full green→degraded→red→green toggle cycle, notes API). Needs a
running server plus `HEALTH_PASS` set (in the environment or `.env`).

### Healthcheck Admin CRUD — `tests/test_healthcheck_admin.py`

- **test_healthcheck_admin.py**: Full admin CRUD for the healthchecks map — `POST /api/healthchecks` (create, all 4 types: `curl`, `ping`, `tcp`, `soap`), `GET /api/healthchecks` (list, redacted for non-admins), `PUT /api/healthchecks/<name>` (update: partial field merge or full type migration), `DELETE /api/healthchecks/<name>`; validation rejects (unknown type, missing/bad url, bad numeric fields, duplicate name 409, 404 for missing name). Runs against a fully isolated temp app (temp DB, temp config.yaml, patched `CONFIG_PATH`/`DB_PATH`) so it never touches the live server.

### Slack — `tests/test_slack.py` (24 tests)

Slack config resolution (defaults, env fallback, malformed-section tolerance,
public listing masks the webhook URL), outbox enqueue/count, queue pruned to
`max_queue` (oldest dropped), queue clearing, and chronological digest
building with status labels. Uses the shared `_FakeSlack` webhook from
`conftest.py`.

### Observability & UX — `tests/test_logging.py` + `tests/test_ux_features.py` + `tests/test_env_shell_safety.py`

- **test_logging.py (25 tests)**: request logging — client IP + user agent recorded, `X-Forwarded-For` honoured only with `STATUS_TRUST_PROXY` (legacy flag or proxy IP/CIDR allowlist, right-to-left walk over appended chains), status code/duration in log line
- **test_ux_features.py (6 tests)**: public `/api/status` list shape (no admin detail leaked), reflects toggles, delete 404 JSON / compaction, `429` includes `retry_after`
- **test_env_shell_safety.py (4 tests)**: env-file values containing spaces/quotes/$ survive `bash source` — install.sh and change_password.py must write single-quoted values

### Install & Scripts — `tests/test_install_robustness.py` + `tests/test_install_logo.py` + `tests/test_scripts_productionized.py` + `tests/test_dev_setup.py` + `tests/test_dogfood_fixes.py`

- **test_install_robustness.py (22 tests)**: install.sh shell helpers — die/warn/step/ok output routing, `require_cmd` hints, failure captured to err log, pass-hash with `$` chars accepted / truncated hash rejected, deploy never overwrites an existing `config.yaml`, default one worker + threads, root mode uses `/opt/status-page` and the `statuspage` user
- **test_install_logo.py (14 tests)**: `scripts/install_logo.sh` — copies logo + wires config, preserves other sections + non-png extensions, dark/light pair, missing-file and relative-install-dir failures
- **test_scripts_productionized.py (14 tests)**: deploy-script productionization — dotenv key quoting, upgrade preserves credentials and `config.yaml` / `--force-env` replaces credentials, `--help` exit 0, ci-mode env credentials, installed app boots and logs in
- **test_db_migrations.py (5 tests)**: versioned schema migrations (D2) — old-schema DB gains missing tables/columns without losing rows, idempotent re-run, empty new file, two concurrent migrators, `app.py` boots against an old DB
- **test_proxy_trust.py (3 tests)**: proxy-aware rate-limit keying (D4) — trusted-proxy allowlist isolates lockouts per forwarded client, appended chains key on the real client, untrusted peers cannot spoof XFF
- **test_docker_persistence.py (9 tests)**: Docker config persistence (D5) — `STATUS_CONFIG_PATH` resolution, entrypoint seeds config into the volume once at 0600 without overwriting, execs the command, Dockerfile wiring
- **test_backup_restore.py (4 tests)**: backup/restore round trip (D7) — DB + paired config both 0600, restore reproduces identical state, prune removes both
- **test_viewer_content.py (5 tests)**: viewer content allowlist (P2) — snapshot rows carry only allowlisted fields; a marker planted in green-service notes, extra row fields or config internals (admin, Slack, SMTP, healthcheck host) never reaches the output
- **test_publish.py (18 tests)**: publisher loop + push targets + page age (P3/P4/P6) — first publish, unchanged/heartbeat, debounce, pending survives restart, backoff, failure keeps previous page and alerts once then recovery, atomic directory write/failure, stub ssh/rsync success, unknown host key refused, remote finalise failure keeps previous page, injection validation, page-age metadata/banner
- **test_publish_api.py (9 tests)**: publishing API (P5) — status, preview with preview CSP, pause persistence/validation, publish-now configured/unconfigured/failure
- **test_admin_only.py (9 tests)**: admin-only gate (P7) — anonymous sees only login page/assets, APIs 401, admin bypass, login flow, settings toggle, new-install loopback/admin_only defaults
- **test_phase2.py (11 tests)**: Phase 2 — C0 route-module sizes/register + 56-rule contract; C1 incident lifecycle/timestamps/page/fingerprint/validation; C2 upcoming/active/ended windows, maintenance state and alert suppression; C3 template CRUD with no publish/announce and client-only picker; C4 group sections identical in dashboard + static page; C5 one outbox message per update with page link, delivery and config validation
- **test_phase2_mc_dc.py (15 tests)**: Phase 2 MC/DC decision classes D_inc_status, D_mnt_state, D_ann_enqueue, D_maint_item
- **test_phase3.py (8 tests)**: Phase 3 — R1 hand-computed daily rollup, sample-pruning survival, incremental recording, retention prune, metrics hook; R2 unknown-not-up + maintenance exclusion + `/api/uptime`; R3 inline SVG without external assets, per-service publish flag controlling the static page, admin dashboard sparkline
- **test_phase3_mc_dc.py (6 tests)**: Phase 3 MC/DC decision classes D_up1 (uptime day state) and D_spark1 (sparkline values/gaps)
- **test_static_render.py (19 tests)**: deterministic static renderer (P1) — same snapshot renders identical bytes (only timestamp may differ), configurable/sanitised title, logo MIME by suffix, HTML escaping, no external requests, live page CSP-safe scripts
- **test_ci_release.py (6 tests)**: CI and release identity (D8) — workflow runs validate on 3.10–3.14, build refuses untagged HEAD, tagged build names tarball from tag
- **test_dev_setup.py (8 tests)**: dev-setup.sh prompts — defaults on blank input, password-mismatch re-prompt, password kept when declined, hash single-quoted, `.env.local` 0600, values survive `bash source`
- **test_dogfood_fixes.py (13 tests)**: regressions found by dogfooding — healthchecks-disabled endpoints return JSON (not 500/409-HTML), notes 2000-char limit enforced + constants agree, missing-id JSON errors, lockout messages carry real remaining time and client IP

### Restart Persistence — `tests/test_restart_persistence.py`

2 critical restart-simulation tests:
- Add item via API → init_db() re-seeds → item survives
- Add then delete item → init_db() → item stays gone (no re-addition)

### Bug-scrub regressions — `tests/test_bug_scrub_fixes.py` (18 tests)

Pins the defects found by the 2026-12-21 scrub — each one passed every other
test in the suite:

- **D_cfg1** — config read-modify-save is serialised across *processes*
  (`config_write_lock`): two forked children must not hold the lock at once,
  and six concurrent read-modify-saves must leave all six keys on disk. With
  only the in-process `threading.Lock`, 7 of 30 creates that returned `200`
  never reached `config.yaml` under `gunicorn --workers 2`.
- **D_cfg2** — deleting a status item prunes healthchecks by *effective
  target*: checks linked through `service` are removed, while a check that
  merely shares the item's name but targets another service survives.
- **D_rl1** — authenticated reads do not consume the mutation budget (70
  `GET /api/metrics` followed by a mutation still succeeds), while writes are
  still capped.
- **D_hc1** — a healthcheck name containing `/` is rejected; it used to be
  creatable and then permanently unaddressable by `PUT`/`DELETE`.
- **D_id1** — ids above 2^63 return a JSON 404 rather than an `OverflowError`
  500 HTML page.
- **D_n1** — `POST /api/notes` without a `notes` key is a 400 and leaves the
  stored note untouched (`{"notes": ""}` still clears it).
- **D_val1** — fractional `port`/`timeout` are rejected instead of truncated;
  `service` is validated as a display name.
- **D_auth1** — anonymous `POST /logout` does not flush the Slack outbox;
  an authenticated logout still does.

Order-independent, but it forks, so it needs the `fork` start method (POSIX).

### Observability — `tests/test_observability.py` (27 tests)

Pins the logging/error-handling contract:

- **O1 request ids** — generated when absent (32-hex), caller-supplied ids
  echoed and written to the access line, hostile ids (`"><script>`) replaced
  rather than logged.
- **O2 5xx severity** — a 500 is logged at `ERROR` in `access.log`, so
  `grep ERROR logs/access.log` finds incidents without reading every line.
- **O3 exception persistence** — unhandled exceptions are written to
  `app.log` with traceback and request id, and the client body contains
  neither the exception text nor a stack trace.
- **O4/O5 envelopes** — API paths answer JSON for 404/405/500/503 (including
  `/metrics`, which a scraper cannot parse as HTML); browsers get
  `templates/error.html`; SQLite contention is `503` + `Retry-After`.
- **O6 rotation** — backup count honoured, a handler reopens a file rotated by
  another process, and two spawned writers can share one file without the
  rollover race that makes the stock handler raise `FileNotFoundError`.
- **O7 configuration** — `STATUS_LOG_LEVEL` / `STATUS_LOG_MAX_BYTES` /
  `STATUS_LOG_BACKUPS` parsing (with fallbacks) and handler re-pointing when
  `init_logging()` runs again.

### Input Filter — `tests/test_input_filter.py` (100% coverage)

80+ assertions covering:
- Control character stripping (null bytes, DEL, preserves tab/newline)
- XSS detection (script tags, event handlers, javascript: protocol, encoded brackets)
- SQLi detection (compound patterns: UNION SELECT, OR 1=1, comments, stacked queries)
- Path traversal (../, %2e%2e/)
- Shell injection (backticks, $(), &&, ||, ;)
- validate_name: strict/relaxed charsets, length, XSS/SQLi/path/shell rejection
- validate_notes: empty allowed, XSS/SQLi rejection, max length
- validate_user_input: XSS/SQLi/path/shell in username/password
- validate_json_data: dict required, rejects list/string/number/None
- validate_int_param: int, string numeric, rejects negative/float/bool/non-numeric

---

## 2. Running Tests

### Full Run

```bash
cd ~/Developer/status-my-page

# All tests (no server needed for structural/unit)
.venv/bin/pytest tests/ -v

# Specific test categories
.venv/bin/pytest tests/test_input_filter.py -v              # Input sanitization (100%)
.venv/bin/pytest tests/test_mc_dc.py -v                      # MC/DC structural proofs (D3, D6-D13, D_idle1, D_seed1)
.venv/bin/pytest tests/test_structural.py -v                 # Reorder / set-notes persistence regressions
.venv/bin/pytest tests/test_healthcheck.py -v                # Healthcheck functional + exception paths
.venv/bin/pytest tests/test_healthcheck_mc_dc.py -v          # Healthcheck MC/DC + worker lock
.venv/bin/pytest tests/test_slack.py -v                      # Slack outbox, digest, flush
.venv/bin/pytest tests/test_history.py -v                    # Status history feature
.venv/bin/pytest tests/test_routes_and_features.py -v        # Auth, mutations, headers
.venv/bin/pytest tests/test_restart_persistence.py -v        # Restart simulation
.venv/bin/pytest tests/test_metrics.py -v                    # Golden-signal metrics
.venv/bin/pytest tests/test_notifications.py -v              # Webhook / email alerts
.venv/bin/pytest tests/test_metrics_mc_dc.py -v              # MC/DC: D_mx1-D_mx5
.venv/bin/pytest tests/test_notify_mc_dc.py -v               # MC/DC: D_nt1-D_nt6
.venv/bin/pytest tests/test_bug_scrub_fixes.py -v            # Regressions: D_cfg*, D_rl1, D_hc1, D_id1, D_n1, D_val1, D_auth1
.venv/bin/pytest tests/test_observability.py -v               # Request ids, log rotation, error envelopes

# With coverage report (pytest-cov is NOT in requirements.txt — install separately)
.venv/bin/pip install pytest-cov
.venv/bin/pytest tests/ --cov=app --cov=statuspage --cov=input_filter --cov=healthcheck --cov-report=term-missing
```

### Individual Test Class

```bash
# Only run the D_idle1 session-idle MC/DC proofs
pytest tests/test_mc_dc.py::Test_D_idle1_SessionIdleGate -v

# Only the security gate on /api/delete
pytest tests/test_mc_dc.py::Test_D3_SecurityGuard::test_C1_not_admin__delete -v

# Only healthcheck exception paths
pytest tests/test_healthcheck.py::TestHealthcheckExceptionPaths -v
```

### Smoke Check

Manual post-deploy smoke tool (not run by CI or `scripts/validate.sh`); point
it at a running server:

```bash
bash tests/test_health.sh                    # Default: http://localhost:8920
bash tests/test_health.sh http://myserver:9920  # Custom URL
```

---

## 3. Unit Tests (Structural / MC/DC)

### How It Works

Each structural test class targets **one compound decision** in `statuspage/*` (implementation modules). The methodology:

1. **Baseline**: Set all conditions to pass so the function proceeds normally
2. **Individual Failure**: Flip exactly one condition to the opposite truth value while holding other constants at values that would allow the guard to pass — if the guard now blocks/skips, that condition is proven independent
3. **Independence**: If the flip alone changes the outcome (from proceed to skip or vice versa), that condition is independently proven

### Fixture Scope

All structural tests use the `A` fixture (session-scoped) which sets up:

- A temporary SQLite database in `/tmp/tmpXXXXXX/status.db`
- Fresh `config.yaml` pointing to the temp directory
- Two seeded items: **SvcA** and **SvcB**
- Environment variable `STATUS_ADMIN_PASS_HASH=scrypt$...` for "testpass"
- Flask app with patched paths (CONFIG_PATH, DB_PATH, etc.)

The fixture is **shared across the whole session**, so state does leak between
classes: a delete test removes seeded rows and shifts `AUTOINCREMENT` ids. Tests
must resolve ids at runtime and create any row they depend on (see the autouse
`_ensure_seed_items` fixture in `tests/test_structural.py`) rather than
hardcoding ids or assuming a seeded row survived an earlier file.

### Security Gate Testing Strategy (D3)

D3 is the most critical guard because it protects all mutation endpoints. It uses a **combinatorial approach** across 5 endpoints:

For each endpoint (`/api/toggle`, `/api/add`, `/api/delete`, `/api/reorder`, `/api/healthcheck/run`):
1. Baseline test: Admin + Valid CSRF + Under Rate Limit expects `200`
2. C1 failure: Non-admin request expects `403`
3. C2 failure: Invalid CSRF token expects `403`
4. C3 failure: Over rate limit (pre-seeded `_mutation_rates`) expects `403`

**Total D3 tests: 16** (1 baseline + 15 conditional failures across 5 endpoints)

The key insight is that **any bypass of ANY gate grants unauthenticated write access**, so the proof must show all three gates independently block even when the other two pass.

---

## 4. Functional Tests

### Architecture

```
pytest (client) --HTTP--> Running Flask server --SQLite--> status.db
       |                       |                          |
       |-- client.post(...)     |-- receives request         |-- executes SQL
       `-- assert response      `-- returns JSON             `-- returns row data
```

The pytest tests drive the Flask app **in-process** through the `client` / `admin`
fixtures (Flask's `test_client` over the session temp DB), so no running server is
needed for the suite. `tests/test_history.py` also has a standalone `__main__` mode
that repeats its checks against a live server, and `scripts/system_test_walk.py` is
the full 33-case live HTTP walker (see `docs/functional-system-test-plan.md`).

### Test Data Lifecycle

Each functional test manages its own fixture data:
1. Create items via API (`POST /api/add`)
2. Perform mutations (toggle, rename, notes)
3. Assert database state via `SELECT` queries
4. Clean up test artifacts to avoid polluting the DB for subsequent tests

---

## 5. Healthcheck Tests

### Unit Tests (`test_healthcheck.py`)

Covers the full healthcheck subsystem:
- **Parsing & Validation**: URL scheme allowlist, host validation, numeric sanitization, SOAP auto-detection
- **Real subprocess calls**: ping, curl, soap (testing against localhost/unreachable addresses)
- **Endpoints**: GET /api/healthchecks (public), POST /api/healthcheck/run (admin+CSRF, dry-run)
- **Worker internals**: _set_health_status DB writes, history recording, no-op guards
- **History retention**: per-item pruning regression tests — updating item A must never delete item B's status_history rows (both the `record_history` and `_set_health_status` writers)

### Exception Path Tests (17 tests in `TestHealthcheckExceptionPaths`)

Each subprocess call (`ping`, `curl`, `soap`) tested for:
- `subprocess.TimeoutExpired` → returns False/None
- `FileNotFoundError` (binary missing) → returns False/None
- `OSError` (network unreachable) → returns False/None
- **SOAP-specific**: empty stdout, missing newline, non-digit status code, code=0, code>599, non-whitelisted code, expected_string missing/found

These tests use `monkeypatch` to mock `subprocess.run` and verify graceful degradation.

### Multiple Checks Per Service (`test_healthcheck_multi.py`, 18 tests)

One service may own several checks (e.g. ICMP + HTTP + TCP), so the service
status is the aggregate of its checks rather than whichever check ran last.

- `aggregate_service_status` pure logic: worst-of, order-independence, unknown
  values ignored, empty → no opinion
- Through the real cycle path (`_run_due_checks` with stubbed probes): red is
  never masked by green **in either order**, degraded downgrades, a check that
  has never reported contributes nothing, a previous cycle's red still dominates
  when a different check runs, and a deleted check stops pinning the service
- One status write per service per cycle (N checks must not mean N writes)
- Single-check services behave exactly as before

The tests stub `_probe_result` rather than spawning subprocesses, and record
`_set_health_status` calls directly, so they assert the aggregation decision
without a live network.

### MC/DC Tests (`test_healthcheck_mc_dc.py`)

- **D_hc1** (L241): `code is not None and code in healthy_codes and body_ok` — 4 tests (baseline, C1=F, C2=F, plus a custom whitelisted code)
- **D_hc2** (healthcheck_probes.py L220): `not url or not isinstance(url, str) or not url.strip()` — 5 tests (C1, C2, C3 each independently, baseline)
- **D_hc3** (healthcheck_probes.py L163), **D_hc5** (healthcheck_probes.py L203), **D_hc7** (healthcheck_probes.py L337), **D_hc12** (_healthcheck_impl.py L461), **D_hc13** (healthcheck_probes.py L429), **D_hc14** (routes_healthcheck.py L428) — the remaining healthcheck decision classes in the table above
- **Worker Lock**: fcntl-based file lock proves single-worker guarantee across gunicorn processes

---

## 6. Regression Prevention

After any code change, always run:

```bash
python -m pytest tests/ -v
```

The structural suite is deliberately **brittle** because it should fail if a guard's logic changes — the condition truth table will no longer match expected outputs. This is intentional: any regression in security guards or restoration logic must surface as a test failure.

**Test suite size: 935 tests** (measured 2027-01-01, Python 3.14.4). Per-module
coverage below was measured the same day with `pytest-cov` over source only
(`--cov=app --cov=constants --cov=input_filter --cov=healthcheck --cov=statuspage`);
total statement coverage is **85%**:

| Module | Coverage (2026-12-31) |
|--------|----------|
| `input_filter.py` | 100% |
| `constants.py` | 100% |
| `healthcheck.py` | 100% |
| `statuspage/routes_common.py` | 100% |
| `statuspage/routes_metrics.py` | 100% |
| `statuspage/routes_static.py` | 100% |
| `statuspage/routes_uptime.py` | 100% |
| `statuspage/services.py` | 99% |
| `statuspage/metrics.py` | 99% |
| `statuspage/errors.py` | 96% |
| `statuspage/healthcheck_probes.py` | 95% |
| `statuspage/routes_admin.py` | 95% |
| `statuspage/slack.py` | 94% |
| `statuspage/routes_public.py` | 94% |
| `statuspage/render.py` | 93% |
| `statuspage/auth.py` | 92% |
| `statuspage/routes_healthcheck.py` | 92% |
| `statuspage/routes_notifications.py` | 91% |
| `statuspage/rollups.py` | 91% |
| `statuspage/routes_incidents.py` | 89% |
| `statuspage/routes_templates.py` | 88% |
| `statuspage/routes_publish.py` | 87% |
| `statuspage/db.py` | 86% |
| `statuspage/incidents.py` | 86% |
| `statuspage/announcements.py` | 85% |
| `statuspage/_healthcheck_impl.py` | 85% |
| `statuspage/config.py` | 84% |
| `statuspage/logging_setup.py` | 84% |
| `statuspage/routes_groups.py` | 81% |
| `statuspage/update_templates.py` | 78% |
| `statuspage/notify.py` | 78% |
| `statuspage/groups.py` | 73% |
| `app.py` | 73% |
| `statuspage/publish.py` | 71% |
| `statuspage/routes_maintenance.py` | 70% |
| `statuspage/healthcheck.py` | 67% |
| `statuspage/maintenance.py` | 63% |

`app.py` (73%) is a composition root: the uncovered lines are the dotenv /
secret-key branches, the fresh-DB init/migration failure path, the background-start
switches and the `__main__` block; its factory path is covered by the
functional and live suites rather than unit tests.

`statuspage/notify.py`'s uncovered lines are almost all transport error
branches (SMTP auth rejection, `URLError` variants) that require a
misbehaving relay to reach; the decision logic itself is fully MC/DC-proven
under D_nt1–D_nt6.

---

## 7. Adding New Tests

### For Structural/MC/DC Tests

1. **Identify a compound expression** in `statuspage/*` (implementation modules): Search for lines containing `or` or `and` with 2+ conditions
2. **Extract the conditions**: Break the boolean expression into atomic predicates (C1, C2, etc.)
3. **Write baseline test**: All conditions pass so function succeeds
4. **Write individual failure tests**: For each condition Ci:
   - Set all other conditions to values that allow the guard to pass
   - Force Ci to its opposite truth value
   - Assert the guard now blocks or skips
5. **Map line refs**: Record the source line numbers where each condition lives in app.py

### For Functional Tests

1. Add a `test_*` method to `tests/test_history.py` or `tests/test_routes_and_features.py`
2. Use `requests.Session()` or `requests.post()` with a running server URL
3. Seed any required test data before assertions
4. Verify HTTP status code AND response JSON body
5. Clean up test artifacts after assertions

### For Healthcheck Tests

1. Add to `tests/test_healthcheck.py` for functional tests
2. Add to `tests/test_healthcheck_mc_dc.py` for MC/DC proofs
3. Use `monkeypatch.setattr(subprocess, "run", mock_fn)` for exception-path tests
4. Mock `fcntl.flock` behavior for worker lock tests

---

*Document version: 2.5 | Last updated: 2026-12-31 | Author: Simar Sahni*

# Changelog

All notable changes to status-my-page are recorded here. Releases are tagged
(`vX.Y.Z`) on `main`; `scripts/build_release.sh` refuses to build an untagged
HEAD.

## [Unreleased]

### Removed
- `input_filter.sanitize_text()` / `sanitize_xss()` — no production callers;
  every field path uses the rejection-only `validate_*` checks plus Jinja
  auto-escaping.
- Zero-caller helpers: `slack.is_slack_enabled`, `db.get_item_name`,
  `maintenance.upcoming_windows`, `groups.get_group`,
  `update_templates.get_template`, `config.get_item_names`,
  `config.get_static_dir`, `metrics.ERROR_CLASSES`, and the
  `db.restore_runtime_overrides` / `db.restore_history_from_yaml` no-ops
  (with their `init_db` call sites).
- `db.sync_db_to_config` now returns the inserted count alone; its always-zero
  `deleted_count` and the unreachable "removed" branch in `init_db` are gone.
- Dead `constants.py` keys: `HISTORY_RUNTIME_CAP`, `DEFAULT_HOST`,
  `DEFAULT_PORT`, `DEFAULT_SECRET_KEY_ENV`, `STATUS_SORT_ORDER`,
  `MAX_TEXT_LENGTH` / `MAX_NAME_LENGTH` / `MAX_USERNAME_LENGTH` (the live
  copies live in `input_filter.py`), and the `HEALTHCHECK_*` /
  `CURL_MAX_REDIRS` defaults (the copies in `healthcheck_probes.py` are the
  single source production reads).
- Seven unreachable `isinstance(data, dict)` "Invalid JSON" guards sitting
  after `validate_json_data()` (which already raises `InputRejected`):
  `routes_admin` slack + settings, `routes_notifications`,
  `routes_incidents`, `routes_maintenance`, `routes_templates`,
  `routes_groups`. Array bodies still return 400 JSON via the
  `InputRejected` handler (verified live). The lookalike guards in
  `routes_publish` / `routes_uptime` are reachable (raw `get_json`) and were
  kept.
- Orphan scripts with no callers: `scripts/export_db.py` (docs promised a
  "nightly" export, but no cron/scheduler exists anywhere — `install.sh` has
  zero cron references; `scripts/backup_db.py` covers backups),
  `scripts/fake_slack.py` (superseded by the `fake_slack_url` fixture in
  `tests/conftest.py`), and top-level `init_db.py` (hard-coded dev paths;
  real callers use `statuspage.db.init_db` directly). README and
  `docs/scripts-and-maintenance.md` rows removed with them.
- `vendor/` pruned 73 → 29 wheels (13 MB → 8.6 MB): all 37 `*macosx*` builds
  and the unreachable `importlib_metadata` (×2), `zipp` (×2),
  `typing_extensions` 4.16.0, `click` 8.1.8 and `python_dotenv` 1.1.1 copies
  are gone; every linux x86_64/aarch64 manylinux wheel, `packaging`
  (unconditional gunicorn dep) and the modern pure-PyPI copies are kept.
  Offline install verified on CPython 3.14:
  `pip install --no-index --find-links vendor -r requirements.txt` → exit 0
  (3.10–3.13 wheel coverage is exercised by the CI matrix).
- Dead CSS in `static/css/style.css` (zero references in templates, JS,
  `render.py` and the static page): `.subtitle`, `.drag-over-top` /
  `.drag-over-bottom` (nothing ever added those classes — the matching
  vestigial `classList.remove` in `app.js` went too), the
  `[data-event="red"]` / `.red-change` block, and the five compound
  `.modal.hidden` / `.error.hidden` / `.healthcheck-table.hidden` /
  `.empty-state.hidden` / `.hc-type-field.hidden` rules — each was plain
  `display: none`, fully dominated by the surviving global
  `.hidden { display: none !important }`.
- Front-end: `templates/index.html` no longer ships the six admin-only
  scripts (`healthchecks`, `slack`, `notifications`, `publish`, `phase2`,
  `phase3`) or the healthcheck-modal markup to anonymous visitors — both
  are wrapped in `{% if session_admin %}` like the panels they drive
  (anonymous pages now load only `theme-init`/`csrf`/`ux`/`app`; the
  admin script set is byte-identical to before). Anonymous visitors never
  fetched them but did execute `healthchecks.js`, whose top-level Escape
  handler already dereferenced the modal unguarded.

### Fixed
- Unused imports in `statuspage/_healthcheck_impl.py` (`ipaddress`, `re`,
  `urlparse`); `import subprocess` is retained because the healthcheck shim
  re-exports it and the suite patches `hc.subprocess.run`.
- `errors.wants_json()`: the `path == "/metrics"` special case was redundant
  with `_API_PREFIXES`.
- `render.viewer_item()`: dropped the unused `now` parameter; dropped the
  unused top-level `items=` template kwarg in `render_static_page` and
  `routes_public` (both templates read rows only via `group['items']`).
- `auth.get_admin_user()` pass-through wrapper removed; `login_route` calls
  the `statuspage.config` getter directly.
- Duplicated tcp-port validation in `routes_healthcheck` extracted to one
  `_clean_port()` helper used by create and update (error strings and
  required-vs-optional semantics unchanged).
- Test dedup: the `_write` yaml-config helper copied in six classes across
  `test_healthcheck.py` / `test_healthcheck_mc_dc.py` now lives once in
  `tests/conftest.py` (`write_config`).
- Stale provenance comments in `test_healthcheck_mc_dc.py` (D_hc1/D_hc2)
  now cite the real sources: `_healthcheck_impl._probe_result` and
  `healthcheck_probes.parse_healthchecks`.
- CI: `scripts/validate.sh` now supplies a throwaway `STATUS_ADMIN_PASS_HASH`
  and `STATUS_SECRET_KEY` to its import-time checks (A2, C1, C2). On a fresh
  checkout with no `.env` — as in GitHub Actions — `import app` raised
  "STATUS_ADMIN_PASS_HASH must be set" and made all three fail. The values are
  per-command, not exported, so the pytest suite keeps setting its own hash.
  Pinned by `test_ci_release.py::TestCiWorkflow::test_gate_supplies_import_env_for_fresh_checkout`.
- `tests/test_health.sh` is honestly labelled a manual post-deploy smoke tool
  to run against a deployed URL — it is executed by neither CI nor
  `scripts/validate.sh` (its header claimed "fast enough for CI pipelines";
  `docs/testing.md` and `docs/scripts-and-maintenance.md` aligned).
- Docs overclaims corrected to the CI-tested reality (matrix: CPython
  3.10–3.14 on ubuntu-latest): README prerequisites row (was "3.9+", incl. a
  macOS 3.9.6 claim) and OS-support line (Linux distros only), `install.sh`
  preflight guard and message (>= 3.9 → >= 3.10), README/docs test-count
  baseline 945 → 935, `docs/architecture.md` runtime row and
  `HEALTHCHECK_*_DEFAULT` attribution (`constants.py` →
  `statuspage/healthcheck_probes.py`, its actual home), and
  `docs/deployment-guide.md` prerequisites (3.9+ → 3.10+; macOS support row
  removed).
- Flaky test fixed: `test_static_render.py`'s export-determinism test now
  normalizes all three clock-embedded fields (the `Generated:` label, the
  `#staleAsOf` span and `data-generated-iso`) — it normalized only one, so
  two GETs straddling a second boundary could fail it spuriously. The old B3
  masked this with `2>/dev/null` and no pass/fail gate; after the B3→B1
  merge the flake became gate-visible. All other rendered bytes are still
  compared verbatim (verified adversarially: added, removed and edited
  content still fails the test).
- Test isolation: `test_structural.py`'s reorder-persistence pin now pins
  `SvcA`/`SvcB` to `green` in its fixture. It silently relied on an
  all-green session DB; if `test_ux_features.py` ran first (shared
  session DB), its toggle test left `SvcA` cycled non-green and
  `reorder_items()`'s documented group normalization (red > degraded >
  green) legitimately overrode the requested order — file-order-dependent
  failure, reproducible at `1ab6df9`, product behavior was correct
  throughout.

### Changed
- Packaging: `.dockerignore` now excludes `vendor/` — the image pip-installs
  from PyPI (`Dockerfile` has no `--find-links`), so `COPY . .` was baking
  13 MB of unreachable wheels into every image. Also dropped the redundant
  trailing `python-dotenv` arg from the Dockerfile pip install (line 4 of
  `requirements.txt` already pins it).
- `scripts/validate.sh`: B3 no longer re-runs the entire pytest suite solely
  to grep a coverage TOTAL row. B1's run now carries B3's `--cov` flags and
  B3 greps the TOTAL row from B1's log — one suite pass serves both checks,
  same 22-check table, no assertion weakened.
- JS dedup: `csrf.js` gains a shared `window.postJson()` built on
  `csrfFetch` (same `X-CSRF-Token` injection, 403 triage and token
  rotation as before) replacing the three copy-pasted JSON-POST wrappers
  in `slack.js`, `notifications.js` and `phase2.js` — each caller keeps
  its own toast/state handling and error text (`err.message` shapes
  compared call-site by call-site, unchanged). In `app.js`, two FLIP
  animation copies became one `playFlipShift(el, dy, durationMs)` (300 ms
  and 150 ms variants, `duration+50` cleanup preserved) and two reorder
  POST blocks became one `postReorder(onError)` (per-caller toast vs
  reload retained); the duplicate login-field focus `setTimeout` is gone.

## [1.5.0] - 2026-12-31

Phase 3 of the v3.1 roadmap — the page shows reliability over time.

### Added
- **R1** Daily reliability rollups (`statuspage/rollups.py`, DB migration v4
  `daily_rollups`): per-service UTC-day attempt/ok counts plus latency sum,
  count and max, updated incrementally by `metrics.record_sample()` and
  rebuildable via `rebuild_day()`. Retained for 365 days and therefore
  survives the 24h `healthcheck_samples` pruning. `_healthcheck_impl.py`
  split (952 → 586 lines) with pure parsing/probe helpers moved to
  `healthcheck_probes.py` (432 lines).
- **R2** 30/90-day uptime history: `rollups.uptime_history()` returns
  per-day states (`up`/`degraded`/`down`/`maintenance`/`unknown`) plus
  summary; maintenance days are excluded from the percentage and missing
  days are `unknown` (never counted as up). `GET /api/uptime` (admin) and
  30-day bars + 30d/90d percentages on the dashboard and published page
  (`templates/_reliability.html`).
- **R3** Latency sparklines: inline SVG polyline generated by
  `rollups.sparkline_svg()` (no external assets) with gaps skipped; shown on
  the dashboard/admin reliability panel for every service and published on
  the static page only for services opted in with
  `POST /api/items/<item_id>/publish-latency` (`status_items.publish_latency`).
- Tests: `tests/test_phase3.py` (8), `tests/test_phase3_mc_dc.py` (6;
  D_up1, D_spark1); suite 930 → 944 tests.

### Changed
- DB schema v4 (append-only): `daily_rollups` table and
  `status_items.publish_latency`; URL map 54 → 56 rules
  (`/api/uptime`, `/api/items/<id>/publish-latency`).
- Dashboard rows and static page show uptime bars (published page shows
  latency only when opted in); `docs/` re-baselined (architecture 5.3,
  api-reference 1.9, configuration, deployment guide, testing).

## [1.4.0] - 2026-12-31

Phase 2 of the v3.1 roadmap — the page explains what is happening.

### Added
- **C0** `routes.py` split into cohesive modules exposing `register(app)`
  (`routes_public`, `routes_admin`, `routes_healthcheck`, `routes_metrics`,
  `routes_notifications`, `routes_static`, `routes_publish`, plus Phase 2
  route modules); no route file over 500 lines; URL map identical at the cut
  (34 rules then, 54 after Phase 2).
- **C1** Incidents (`incidents.py`, `routes_incidents.py`, DB migration v3):
  Investigating → Identified → Monitoring → Resolved, timestamped updates,
  affected services, next-update time; recent incidents stay on the live page
  and the published static page; every create/update changes the publish
  fingerprint.
- **C2** Planned maintenance (`maintenance.py`, `routes_maintenance.py`):
  scheduled windows with clock-derived upcoming/active/ended state (no timer,
  survives restarts), a Maintenance state on affected services in dashboard
  and published page, and status-change alert suppression for affected
  services (webhook/email + Slack outboxes).
- **C3** Reusable incident update templates (`update_templates.py`,
  `routes_templates.py`): CRUD and a picker in the admin form that fills the
  update text without publishing or announcing anything.
- **C4** Service groups (`groups.py`, `routes_groups.py`): sections by team,
  site or system with owner and contact link, using `status_items.group_name`;
  the same grouped sections render on the dashboard and the static page.
- **C5** Announcements (`announcements.py`, `/api/announcements`): incident
  and maintenance updates queued once per update through the existing
  `notification_outbox` (`announce_webhook` / `announce_email`), linking to the
  configured published page URL; email uses the existing SMTP relay settings
  with its own distribution list.
- Tests: `tests/test_phase2.py` (11), `tests/test_phase2_mc_dc.py` (15);
  suite 904 → 930 tests.

### Changed
- DB schema v3 (append-only migrations): `incidents`, `incident_updates`,
  `maintenance_windows`, `update_templates`, `service_groups`, and
  `status_items.group_name`.
- `config.yaml` gains the `announcements:` section; `publish` fingerprint now
  covers groups, incidents and maintenance.
- Viewer allowlist extended with group/maintenance fields plus
  incident/maintenance projections; notes on green services stay internal.

## [1.3.0] - 2026-12-31

Phase 1 of the v3.1 roadmap — the page pushes itself.

### Added
- **P1** Static page rendering moved to a pure snapshot → HTML renderer
  (`statuspage/render.py`, Jinja templates `templates/static_page.html` +
  `templates/static_fragment.html`), replacing the f-string shell. Configurable
  `title:` in config.yaml (live page and export), correct logo MIME type
  (JPEG/GIF/WebP/SVG inlined with the right `data:` type), HTML autoescaping
  and no external requests. Same state renders identical bytes apart from the
  timestamp.
- **P2** Explicit viewer content allowlist (`VIEWER_ITEM_FIELDS` /
  `viewer_item()`): notes on green services are internal and no longer reach
  the exported HTML source; markers planted in internal fields do not appear.
- **P3** Background publisher (`statuspage/publish.py`): content-fingerprint
  comparison against the last successful publish, debounce, retry with
  exponential backoff, periodic heartbeat, persisted state (`publish_state`
  table, DB migration v2) so pending work survives restarts, and a
  cross-process `instance/.publisher.lock` so only one process publishes.
- **P4** Push targets: atomic **directory** target (temp file + `os.replace`)
  and **rsync over SSH** with a dedicated key, pinned known-hosts file and
  `StrictHostKeyChecking=yes`, writing to a remote temp name and `mv`-ing it
  into place so viewers never see a partial page.
- **P5** Publishing panel + admin API (`GET /api/publish`,
  `POST /api/publish/now`, `POST /api/publish/pause`,
  `GET /api/publish/preview`) with one failure alert and one recovery notice
  through the existing webhook/email outbox.
- **P6** Honest page age: local "as of" time, periodic reload, and a stale
  banner driven only by the embedded timestamp and the viewer's clock.
- **P7** `settings.admin_only` gate: anonymous visitors get only the login
  page and its assets. New-install defaults ship `admin_only: true` and bind
  loopback (`127.0.0.1`); existing installs opt in via Page Settings or
  config.yaml. `/metrics` keeps its bearer-token auth.
- Tests: `tests/test_static_render.py`, `tests/test_viewer_content.py`,
  `tests/test_publish.py`, `tests/test_publish_api.py`,
  `tests/test_admin_only.py` (suite 868 → 904 tests).

### Changed
- `config.yaml` gains the `publishing:` section and `settings.admin_only`;
  `STATUS_DISABLE_PUBLISHER=1` disables the background loop (tests/dev).
- Live page now loads its theme pre-paint from `static/js/theme-init.js` so it
  runs under `script-src 'self'`, and the dead inline drag handler was removed.
- URL map grows from 30 to 34 rules; validation gate C1 and the contract test
  updated. Docs re-baselined for Phase 0 and Phase 1.

## [1.2.0] - 2026-12-31

Phase 0 of the v3.1 roadmap — safe to deploy and upgrade.

### Fixed
- **D1** `install.sh` upgrades no longer overwrite `config.yaml`; live
  healthchecks, alerting, settings and the admin username survive an upgrade.
- **D2** Existing databases are migrated on every startup via versioned,
  idempotent migrations (`PRAGMA user_version`) under a cross-process lock,
  so new tables (e.g. `notification_outbox`, `healthcheck_samples`,
  `slack_outbox`, `rate_limits`) exist after `git pull` + restart, not only on
  a fresh install.
- **D3** Duplicate alerts with multiple workers: one gunicorn worker with 4
  threads is the default, and only the process holding `instance/.notify.lock`
  drains the alert outbox.
- **D4** Behind a reverse proxy, login and mutation rate limits key on the real
  client from an explicit `STATUS_TRUST_PROXY` IP/CIDR allowlist (walked
  right-to-left, skipping trusted proxy hops), so one person's bad logins no
  longer lock out everyone; logs use the same resolver.
- **D5** Docker keeps `config.yaml` in the mounted `instance/` volume
  (`STATUS_CONFIG_PATH`), seeded on first run by `scripts/docker-entrypoint.sh`.
- **D6** Root installs default to `/opt/status-page` and run as a dedicated
  `statuspage` system user instead of root under `ProtectHome=true`.
- **D7** `scripts/backup_db.py` archives the database and `config.yaml`
  together (both `0600`) and restores both; retention prunes the pair.
- **D8** CI runs `scripts/validate.sh` on Python 3.10–3.14; release builds
  require a tag on HEAD.

### Added
- `tests/test_db_migrations.py`, `tests/test_proxy_trust.py`,
  `tests/test_docker_persistence.py`, `tests/test_backup_restore.py`,
  `tests/test_ci_release.py`; upgrade, drainer-lock and default-worker
  regressions pinned in the existing install/notification suites.
- `.github/workflows/ci.yml` — validation gate matrix on push and pull request.

## [1.1.0]

Previous tagged release. See `git log v1.0.1..v1.1.0` and the documentation
under `docs/`.

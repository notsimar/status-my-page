# Changelog

All notable changes to status-my-page are recorded here. Releases are tagged
(`vX.Y.Z`) on `main`; `scripts/build_release.sh` refuses to build an untagged
HEAD.

## [Unreleased]

_None._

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

# status-my-page — Project Roadmap

**Date:** 2026-10-05 · **Commit reviewed:** `5886ffe` (main, clean tree)
**Codebase:** ~6,650 LOC tracked (excluding `vendor/`), 20 test modules, 527 tests passing in 102s

---

## Where the project stands

A mature, security-conscious self-hosted status dashboard. Feature surface is
wide — 3-state dashboard, background healthchecks (ping/tcp/curl/soap), SQLite
WAL persistence, Slack digest outbox, static HTML export, install/deploy
tooling, MC/DC structural test suite. Auth, CSRF, rate limiting, input
filtering, and atomic config writes are all present and consistent; the last
security review (`e20cea5`) closed the open findings.

The dominant risk is **not** correctness or security — it's **structural debt
and documentation drift**. The two largest files (`routes.py` 852 lines,
`_healthcheck_impl.py` 749 lines) carry most of the coupling, and the docs
have fallen behind the code in several places.

Verified this review: full suite green (`527 passed`), working tree clean,
no CI configuration in the repo.

---

## Phase 0 — Ground truth (~1 day)

Do this before any feature work; every later estimate assumes it.

| # | Item | Why |
|---|------|-----|
| 0.1 | **Add CI** — GitHub Actions running `pytest` on push/PR, matrix over Python 3.9–3.14 | 527 tests with no CI is the largest single risk in the repo. `dev-setup.sh` already installs from `vendor/` wheels, so CI can be fully offline-deterministic. |
| 0.2 | **Add `pytest-cov` to a `requirements-dev.txt`** | `docs/testing.md` says coverage must be installed separately and the numbers are from 2026-08-18. Make measurement a one-command operation. |
| 0.3 | **Refresh `docs/testing.md`** — test count says 614, actual is 527 | Doc drift misleads planning. |
| 0.4 | **Update `ARCHITECTURE_REVIEW.md`** — `routes.py` is 852 lines, not 984; the P0/P1 line references are stale | The review is otherwise high quality; keep it, re-baseline it. |

---

## Phase 1 — Structural debt (~1 week)

Directly from `ARCHITECTURE_REVIEW.md` §5, still open.

| # | Item | Detail |
|---|------|--------|
| 1.1 | **Split `statuspage/routes.py`** (P0) | 852 lines / 27 route handlers mixing public, admin, healthcheck-admin, validation helpers, and `generate_static_html`. Split into `routes_public.py` / `routes_admin.py` / `routes_static.py`. |
| 1.2 | **Write the split plan before touching code** | The previous attempt (`ROUTES_REFACTOR_APPROACH.md`) was written, never wired in, then deleted as dead code (`9a98f46`). This time: plan doc in-repo, each extraction landed as its own commit with the suite green at every step. |
| 1.3 | **Unify static export with the template** (P1) | `generate_static_html()` builds HTML by f-string while `index.html` mirrors the same markup. `1d65ab1` consolidated `static_fragment.html` — finish the job by rendering through Jinja so the two can't diverge again. |
| 1.4 | **Split `_healthcheck_impl.py`** (749 lines) | Parsing / probing / worker-loop concerns in one file. The 2026-08 attempt failed to wire up; this time land parse → probe → worker as separate, actually-imported modules. |
| 1.5 | **Hash-gate the startup archive** (P2) | `archive_db_snapshot()` writes JSON unconditionally on restart. Skip when the snapshot is byte-identical to the last one. |

**Exit criterion:** no file over ~500 lines; static export and live page render
from one source; suite still green.

---

## Phase 2 — Documentation truth (~2 days)

| # | Item | Detail |
|---|------|--------|
| 2.1 | **Purge removed RSS/feed references** | Commit `5886ffe` removed `/feed.xml` and the `rss` probe type. `docs/walkthrough-2026-08-21.md` still documents `feed_treats_as_unfetchable()` as live behavior. Historical walkthroughs should carry a "superseded" banner rather than read as current. |
| 2.2 | **Audit all 6 docs against the code** | `docs/{architecture,api-reference,configuration,deployment-guide,scripts-and-maintenance,testing}.md` were last rebased 2026-08-27; the codebase has moved since. |
| 2.3 | **Document the `healthcheck.py` / `_healthcheck_impl.py` shim** | The `sys.modules` aliasing (P3 in the review) is load-bearing for tests and unexplained in the README. |
| 2.4 | **Decide the fate of `ARCHITECTURE_REVIEW.md`** | It's a point-in-time review that's now drifting. Either archive it under `docs/archive/` with a date stamp, or convert P0–P3 into tracked Phase 1 items. |

---

## Phase 3 — Operational hardening (~3 days)

| # | Item | Detail |
|---|------|--------|
| 3.1 | **Release tagging + `CHANGELOG.md`** | `scripts/build_release.sh` builds `dist/status-my-page-<version>.tar.gz` but there's no version file or changelog. Wire a single `VERSION` source into the build script and the README. |
| 3.2 | **Trim `vendor/`** | 13 MB of wheels committed for 9 dependencies, including macOS wheels for platforms the app doesn't target. Keep the linux/py3.11+ set; document how to regenerate. |
| 3.3 | **Docker image verification in CI** | A `Dockerfile` exists and has never been built automatically. Add a build step to the CI matrix. |
| 3.4 | **Backup/restore smoke test** | `scripts/backup.sh` + `backup_db.py` have no end-to-end test. A restore test is cheap insurance on the one thing that protects all user state. |

---

## Phase 4 — Feature backlog (only after Phase 1 lands)

The review's own advice: don't add admin endpoints while `routes.py` is a
monolith. Once it's split, candidates in rough value order:

1. **Maintenance windows** — a scheduled "expect disruption" state so planned
   work doesn't page anyone. The history table already has `event_type`.
2. **Subscriber notifications beyond Slack** — email/webhook digests reusing the
   existing persistent outbox in `statuspage/slack.py`.
3. **Uptime / response-time history** — healthchecks record state but not
   latency; a sparkline per service is a natural extension.
4. **Per-item status-page grouping** — for larger estates, group services into
   sections instead of one flat list.
5. **Bulk admin operations** — the review explicitly gates this on the Phase 1
   split.

---

## Explicitly not planned

- **Reintroducing RSS/Atom** — deliberately removed in `5886ffe`.
- **Database migration to Postgres** — SQLite in WAL mode is the right size for
  this problem; `db.py` is 415 lines and well covered.
- **A frontend framework** — 735 lines of vanilla JS with no build step is a
  feature, not a limitation, for a self-hosted single-page dashboard.

---

## Success metrics

| Metric | Now | Target |
|--------|------|--------|
| Tests in CI | 0 | 527, every push |
| Largest source file | 852 lines (`routes.py`) | < 500 |
| Test count in docs | 614 (actual 527) | exact |
| Modules with measured coverage | 0 automated | all, via CI artifact |
| Docs last rebased | 2026-08-27 | current with code |
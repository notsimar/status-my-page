# status-my-page — Roadmap

**Date:** 2026-12-31 · **Baseline commit:** `9f49706` (main) · **Current:** docs `df8e85a` (release `v1.5.0` at `71fa2eb`) · **Version:** 3.5

> Supersedes v2.1. That version planned a public, Statuspage-style product.
> This one plans the product actually wanted: **a standalone admin dashboard
> that pushes a static status page to internal users.** Item IDs from v2.1
> (E1, F1, …) are kept in brackets so older references still resolve.

---

## 1. What this product is

```
 PRIVATE (operators)                          INTERNAL (everyone else)
┌──────────────────────────────┐   push     ┌─────────────────────────┐
│ Admin dashboard              │ ─────────▶ │ Static status page      │
│ status, notes, healthchecks, │  on change │ one HTML file on a host │
│ alerts, publishing           │            │ viewers can reach       │
└──────────────────────────────┘            └─────────────────────────┘
```

**Confirmed setup (2026-12-31):** the dashboard pushes to an internal web server,
one person runs the dashboard, and every user sees the same status page.

Three rules follow from that, and every item below is judged against them:

1. **Viewers never need the admin app.** If it is down, restarting or
   firewalled off, the last published page still loads.
2. **Publishing is automatic and visible.** An operator changes a status and the
   page follows. If it does not, the dashboard says so.
3. **The page never misleads.** It contains only what was meant for viewers, and
   it says when it is out of date.

## 2. Where it stands

**All four phases are shipped and released; the roadmap is complete.** The
dashboard now self-publishes the static page (Phase 1, `v1.3.0`), explains
incidents and planned maintenance with groups, templates and announcements
(Phase 2, `v1.4.0`), and shows yearly-backed uptime history and per-service
latency trends (Phase 3, `v1.5.0`). Phase 0 (`v1.2.0`) closed the deploy and
upgrade defects. What remains is the housekeeping and real-environment
verification listed in §4 — no roadmap feature is open. Publishing stays
opt-in until `publishing.enabled: true` with a configured destination; new
installs are private (`admin_only: true`, loopback bind).

| Area | State |
|---|---|
| Admin dashboard: status, notes, history, reorder | Shipped |
| Healthchecks (ping/tcp/curl/soap, worst-of per service) | Shipped |
| Operator alerts (Slack, signed webhook, SMTP) on an outbox | Shipped; see D2, D3 |
| Static page rendering (single file, CSS and logo inlined) | Shipped: deterministic Jinja renderer (`statuspage/render.py`), manual download + Preview |
| **Automatic publishing to a destination** | Shipped (Phase 1 P3/P4): change-driven with debounce/heartbeat, directory and rsync-over-SSH targets, single publisher process |
| **Publish status, failure alerts, staleness warning** | Shipped (P5/P6): Publishing panel, one failure + one recovery alert, local "as of" time and stale banner |
| Running the admin app without a public page | Shipped (P7): `settings.admin_only` (default true for new installs, loopback bind); existing installs opt in |
| Incidents, maintenance windows, templates, groups, announcements | Shipped (Phase 2 C1–C5, `v1.4.0`): status lifecycle with timestamped updates, clock-derived maintenance state with alert suppression, shared group sections, reusable templates, distribution-list announcements on the outbox |
| Reliability history and latency trends | Shipped (Phase 3 R1–R3, `v1.5.0`): 365-day daily rollups surviving sample pruning, 30/90-day uptime bars (maintenance excluded, gaps unknown), inline-SVG sparklines (admin view, published per service opt-in) |

Measured at the baseline (`9f49706`): `scripts/validate.sh` 22/22, 808 tests,
89% coverage, 30 routes, no CI. **The gate passed with every Phase 0 defect
present**: it tests a fresh checkout, not upgrades, multiple workers or a
proxied deployment.

Measured after Phase 1 (`363976f`, tag `v1.3.0`): `scripts/validate.sh` 22/22,
904 tests, 87% coverage, 34 routes, CI workflow on Python 3.10–3.14.

Measured after Phase 2 (`c29b767`, tag `v1.4.0`): 930 tests, 85% coverage,
54 routes across route modules (none over 500 lines), DB schema v3.

Measured after Phase 3 (`71fa2eb`, tag `v1.5.0`): 944 tests, 85% coverage,
56 routes, DB schema v4; `_healthcheck_impl.py` split (586 lines +
`healthcheck_probes.py` 432 lines).

## 3. At a glance

| Phase | Outcome | Items | Released |
|---|---|---|---|
| **0** | Safe to deploy and upgrade | D1–D8 | `v1.2.0` (`3dae037`) |
| **1** | **The page pushes itself** | P1–P7 | `v1.3.0` (`259af9e`) |
| **2** | The page explains what is happening | C0–C5 | `v1.4.0` (`c29b767`) |
| **3** | The page shows reliability over time | R1–R3 | `v1.5.0` (`71fa2eb`) |

Order was **0 → 1 → 2 → 3**; all four shipped on 2026-12-31.

Sizes describe scope, not duration: **S** one module · **M** several modules plus
tests · **L** schema, API, UI and tests.

---

## Phase 0 — Safe to deploy and upgrade

Defects found in this review. "Reproduced" means run on a throwaway copy of the
baseline; "By reading" means visible in the source but not executed.

| # | Defect | Evidence | Fix and acceptance | Size |
|---|---|---|---|---|
| **D1** | ~~**`install.sh` upgrades overwrite `config.yaml`.**~~ **Fixed 2026-12-31** (pinned by `TestInstallUpgrade::test_upgrade_does_not_overwrite_config_yaml`). Healthchecks, SMTP relay, Slack and settings were lost, and a custom admin username reverted to the default. The installer reported success. | Reproduced: healthchecks went to `{}`; login as `ops` returned 401 after upgrade, `admin` returned 200. `install.sh` "Deploying files" | Never copy `config.yaml` over an existing one. Test: install, configure, upgrade, config unchanged and same login works | S |
| **D2** | ~~**New tables are not created when an existing database is started on newer code.**~~ **Fixed 2026-12-31** (pinned by `tests/test_db_migrations.py`). `app.py` called `init_db()` only if the DB file was absent, so `git pull` + restart, `rebuild.sh` and a new image on an old volume all skipped it. Alerts were then dropped with only a printed warning. | Reproduced with a `359feb6` database: `no such table: notification_outbox`, 0 queued | Versioned, idempotent migrations (`PRAGMA user_version`) on every start, under a cross-process lock. Test: boot against an old-schema DB | M |
| **D3** | ~~**Every alert can be sent once per gunicorn worker.**~~ **Fixed 2026-12-31** (default one worker; `instance/.notify.lock` flock lets only one drainer run; pinned by `TestSingleDrainer` + `test_defaults_to_one_worker_with_threads`). Each worker started a drainer and `flush()` did not claim rows. The default was 2 workers. | Reproduced: 20 events, 2 concurrent drainers, 40 deliveries | Default to **one worker with 4 threads**, which is ample for one operator and no viewer traffic, and allow only one drainer via `flock` in case `--workers` is raised. Test forks two processes | S |
| **D4** | ~~**Behind a proxy, one person's bad logins lock out everyone.**~~ **Fixed 2026-12-31** (pinned by `tests/test_proxy_trust.py` + `TestClientIpExtraction`). Limits keyed on `request.remote_addr`; `STATUS_TRUST_PROXY` affected logs only, although the deployment guide said it covered login limits. | Reproduced: 5 failures from one forwarded IP, then the correct password from another returned 429 | Resolve the client IP once, from an explicit trusted-proxy list, for both limits and logs. Correct the guide. **Do last:** it only matters if the dashboard sits behind a proxy others can reach, and P7 makes that unnecessary | S |
| **D5** | ~~**Docker loses dashboard settings when the container is replaced.**~~ **Fixed 2026-12-31** (pinned by `tests/test_docker_persistence.py`). `config.yaml` lives in `/app`; the documented volumes covered `instance/` and `logs/` only. | By reading: `Dockerfile`, deployment guide §5 | Make the config path configurable and default it into the data volume | S |
| **D6** | ~~**The default root install probably cannot start.**~~ **Fixed 2026-12-31** (static pin `test_root_mode_uses_opt_and_dedicated_service_user`; **not yet verified in a systemd VM**). It installed under root's home while the unit sets `ProtectHome=true`, and it ran the service as root. | By reading: `install.sh` | Default to `/opt/status-page` with a dedicated service user; verify in a systemd VM | S |
| **D7** | ~~**Backups omit `config.yaml`,**~~ **Fixed 2026-12-31** (pinned by `tests/test_backup_restore.py`). It holds healthchecks, relay credentials and settings; neither backup nor restore had an end-to-end test. [E7] | By reading: `scripts/backup_db.py` | Back up DB and config together (0600). Test: backup, wipe, restore, identical state | S |
| **D8** | ~~**Nothing runs the tests on push, and releases are mislabelled.**~~ **Fixed 2026-12-31** (`.github/workflows/ci.yml`, `CHANGELOG.md`, `v1.2.0` tag; pinned by `tests/test_ci_release.py`). Tags stopped at `v1.1.0`, 34 commits back; `build_release.sh` would name today's code `v1.1.0`. [E5, E8] | Checked: `git describe` | CI runs `validate.sh` plus the new upgrade, two-worker and proxy tests. Build refuses an untagged HEAD. Add `CHANGELOG.md`, tag the release | M |

**Exit:** all eight closed, each reproduced defect pinned by a test in CI, release
tagged. **Met** — `v1.2.0` (D6's systemd VM run remains unverified; see §4).

---

## Phase 1 — The page pushes itself

Replaces "export and copy" with a pipeline. Was F14, "exploratory".

| # | Item | Scope | Acceptance | Size |
|---|---|---|---|---|
| **P1** | ~~**One deterministic renderer**~~ **Done 2026-12-31** (`statuspage/render.py` + `templates/static_page.html`; pinned by `tests/test_static_render.py`) [E3, part of F10] | A pure function from a snapshot to HTML using Jinja, replacing the f-string shell. Configurable title. Correct logo MIME type (currently always `image/png`) | Same state gives identical bytes apart from the timestamp; the file loads with no external requests | M |
| **P2** | ~~**Explicit viewer content**~~ **Done 2026-12-31** (`viewer_item()` allowlist; pinned by `tests/test_viewer_content.py`) | An allowlist of what may leave the dashboard. Today a note on a green service is hidden by CSS but **still in the page source**. Separate internal notes from published ones | A test plants a marker in every internal field and finds none in the output | S |
| **P3** | ~~**Publisher**~~ **Done 2026-12-31** (`statuspage/publish.py`, `publish_state` migration v2, `instance/.publisher.lock`) | A background loop: render, compare a content hash with the last success, push if different. Short debounce, retry with backoff, periodic heartbeat. Only one publisher runs, using the same lock as D3 | A manual change and a healthcheck change both publish without a click; no change means no push except the heartbeat; pending work survives a restart | L |
| **P4** | ~~**Push to the internal web server**~~ **Done 2026-12-31** (`push_directory` atomic temp+`os.replace`; `push_ssh` rsync + remote `mv` with `StrictHostKeyChecking=yes` and pinned known_hosts). Directory target tested end-to-end; SSH verified with stub ssh/rsync (flags, unknown-host-key refusal, atomic move), not a live sshd | **rsync over SSH** into the server's document root, with a dedicated key and pinned host key. A **directory** target (temp file + `os.replace`) covers a mounted share or a web server on the same machine, and is what the tests use | A viewer never sees a partial file; a failed push leaves the previous page intact; an unknown host key is refused; the key can write to that one directory only | M |
| **P5** | ~~**Publishing panel**~~ **Done 2026-12-31** (`/api/publish`, `/now`, `/pause`, `/preview`; `static/js/publish.js`) | Last success, pending or failing state with the reason, **Preview**, **Publish now**, **Pause**. Repeated failure alerts operators through existing channels | Breaking the destination shows an error and sends one alert, then one recovery notice | M |
| **P6** | ~~**Honest page age**~~ **Done 2026-12-31** (embedded ISO timestamp + stale threshold, local "as of" time, periodic reload, banner script in `templates/static_page.html`) | Local "as of" time, periodic reload, and a clear banner when the page is older than a set number of heartbeats | Stop the publisher: an already-open page shows the banner with no server involved | S |
| **P7** | ~~**Admin-only dashboard**~~ **Done 2026-12-31** (`settings.admin_only` gate + login page; new-install defaults `admin_only: true` and loopback bind; existing installs opt in via Page Settings) | Put `/`, `/api/status`, history and other anonymous reads behind login. **On by default for new installs**, bound to loopback (reach it remotely by SSH tunnel, or set the bind address); existing installs opt in once publishing works | Anonymous requests get only the login page and its assets | S |

**Design decisions**

- **Compare state; do not hook each change.** Status changes arrive through two
  separate paths (`services.toggle_item` and the healthcheck worker's
  `_set_health_status`), and notes, renames, reorders and config edits are
  further ones. A loop that compares rendered output cannot miss one.
- **A new module, not `routes.py`.** The publisher and its endpoints get their
  own files, so the file splits do not block this phase.
- **No new Python dependencies.** SSH and rsync run as subprocesses, as `curl`
  and `ping` already do, with the same argument hardening. The Docker image needs
  `openssh-client` and `rsync` added.
- **The SSH key lives in the app's data directory, not `~/.ssh`.** The systemd
  unit's `ProtectHome=true` hides home directories from the service.
- **One operator means nobody else notices a failure.** Publishing must work with
  no one logged in, and P5's alert must reach the operator away from the
  dashboard.
- **The heartbeat is what makes P6 work.** Without it a quiet week and a dead
  publisher look the same to a viewer.
- **Inline scripts need care.** The app's CSP (`script-src 'self'`) already blocks
  the two inline scripts in `index.html`, and would block the export's when
  previewed in the app. Preview must account for this, and the dead inline drag
  handler should go.

**Exit:** with the admin app unreachable by viewers and nobody logged in, a
failing healthcheck appears on the internal web server unaided, and killing the
app leaves a readable page that declares itself stale. **Met in `v1.3.0`** —
directory target verified end-to-end; SSH target and the live sshd/stale-page
combination still need a real-environment pass (§4).

---

## Phase 2 — The page explains what is happening

A red dot tells colleagues something is wrong. They come to find out what, who is
on it, and when to look again.

| # | Item | Scope | Acceptance | Size |
|---|---|---|---|---|
| **C0** | ~~**Split `routes.py`**~~ **Done 2026-12-31** (`routes_public.py`, `routes_admin.py`, `routes_healthcheck.py`, `routes_metrics.py`, `routes_notifications.py`, `routes_static.py`, `routes_publish.py` + Phase 2 modules; per-module `register(app)`; `routes.py` deleted; pinned by `test_phase2.py::TestC0RouteSplit`) | 890 lines; this phase adds the most endpoints. Per-module `register(app)`. A module lands only in the commit that wires it | Identical URL map before and after; no route file over 500 lines | M |
| **C1** | ~~**Incidents**~~ **Done 2026-12-31** (`incidents.py`, `routes_incidents.py`, DB migration v3; pinned by `test_phase2.py::TestC1Incidents` + `test_phase2_mc_dc.py::Test_D_inc_status`) | Investigating → Identified → Monitoring → Resolved, timestamped updates, affected services, next-update time | Opening, updating and resolving each publish; recent incidents stay on the page | L |
| **C2** | ~~**Planned maintenance**~~ **Done 2026-12-31** (`maintenance.py`, `routes_maintenance.py`; state derived from clock; alert suppression in `notify.py` + `slack.py`; pinned by `test_phase2.py::TestC2Maintenance` + `Test_D_mnt_state`/`Test_D_maint_item`) | Scheduled windows, a maintenance state, alerts suppressed for affected services | Announced ahead, starts and ends itself, survives a restart | M |
| **C3** | ~~**Templates**~~ **Done 2026-12-31** (`update_templates.py`, `routes_templates.py`, admin form + template picker in `phase2.js`; pinned by `test_phase2.py::TestC3Templates`) | Reusable update text, editable before posting | Selecting one fills the form and publishes nothing | S |
| **C4** | ~~**Service groups**~~ **Done 2026-12-31** (`groups.py`, `routes_groups.py`, `status_items.group_name`, shared `grouped_items()` used by dashboard and static page; pinned by `test_phase2.py::TestC4ServiceGroups`) | Sections by team, site or system, with owner and contact link | Same grouping in dashboard and page | M |
| **C5** | ~~**Announce to a list**~~ **Done 2026-12-31** (`announcements.py`, `/api/announcements`, outbox channels `announce_webhook`/`announce_email`, SMTP relay shared with notifications; pinned by `test_phase2.py::TestC5Announcements` + `Test_D_ann_enqueue`) | Send incident and maintenance updates to a configured distribution list or channel, linking to the published page | One message per update, through the existing outbox | S |

C5 replaces self-service subscribers [F7]: an internal audience already has
distribution lists, so double opt-in and unsubscribe handling are unnecessary.

**Status:** complete — all six items shipped in `v1.4.0` (`c29b767`).

## Phase 3 — The page shows reliability over time

| # | Item | Scope | Acceptance | Size |
|---|---|---|---|---|
| **R1** | ~~**Daily rollups**~~ **Done 2026-12-31** (`rollups.py`, DB migration v4 `daily_rollups`; fed incrementally by `metrics.record_sample` and `rebuild_day`; `_healthcheck_impl.py` split into 586 + `healthcheck_probes.py` 432; pinned by `test_phase3.py::TestR1DailyRollups`) | Per-service daily uptime and latency aggregates kept for a year. Split `_healthcheck_impl.py` (952 lines) [E2] first | Rollups match a hand-computed seeded day and survive sample pruning | M |
| **R2** | ~~**Uptime history**~~ **Done 2026-12-31** (`rollups.uptime_history` + `/api/uptime`; 30/90-day bars in `_reliability.html` on dashboard and published page; pinned by `test_phase3.py::TestR2UptimeHistory` + `D_up1`) | 30/90-day bars and percentages; maintenance excluded; missing data shown as unknown, not as up | Matches rollups; gaps are visible | M |
| **R3** | ~~**Latency trends**~~ **Done 2026-12-31** (`rollups.sparkline_svg` + `latency_series`; dashboard/admin panel always, published page only when the per-service `publish_latency` flag is enabled via `POST /api/items/<id>/publish-latency`; pinned by `test_phase3.py::TestR3Latency` + `D_spark1`) | Inline SVG sparklines; admin view first, published per service by choice | No external assets | S |

**R1 is a correction to v2.1,** which planned 90-day uptime from
`healthcheck_samples`. That table keeps 1,440 samples per check: **24 hours** at
the default 60-second interval. The longer history does not exist, so R1 should
start collecting early if 90-day figures matter.

**Status:** complete — all three items shipped in `v1.5.0` (`71fa2eb`). Rollups
accrue from the first post-upgrade sample; existing 24h samples are not
auto-backfilled (see §4).

---

## 4. Housekeeping & remaining work

No roadmap feature is open. These are the leftovers and the verification passes
that a green unit/live gate does not cover.

**Housekeeping**

- **Vendored wheels** [E6]: pruned to the Linux cp310–cp314 matrix — 29 files,
  8.6 MB (was 73 files / 13 MB incl. 37 macOS builds and unreachable legacy
  copies); aarch64 manylinux kept pending an ARM-target decision. Offline
  `pip install --no-index --find-links vendor -r requirements.txt` verified on
  3.14; 3.10–3.13 coverage is CI's job.
- **Startup archive** [E4]: skip writing a snapshot identical to the last one.
- **Test speed and isolation:** use the declared `slow` marker; stop sharing one
  database across the whole session (suite ≈103 s).
- **`config.yaml` permissions:** include it (it holds the SMTP password) and
  `instance/publish_key` in the gate's 0600 check.
- **Rollup backfill / retention knob:** optionally fold the existing 24h
  `healthcheck_samples` into `daily_rollups` on upgrade with `rebuild_day`, and
  expose `DAILY_ROLLUP_RETENTION_DAYS` / rebuild as a maintenance task.
- **Admin UI polish (Phase 2/3):** template update/delete, maintenance
  update/delete, incident delete and group rename/delete exist only via API;
  reliability panel/sparklines have not been driven in a browser.

**Real-environment verification still owed**

- **D6:** root install/systemd path has static tests only; needs a systemd VM.
- **P4:** SSH publishing tested with stub `ssh`/`rsync`, not a live sshd; the
  server-side one-directory key restriction is documented but unproven. The
  Docker image still needs `openssh-client` and `rsync` for SSH publishing.
- **C5:** announcement webhook/email delivery tested through the outbox with a
  stubbed sender, not a live webhook/SMTP relay.
- **CI:** GitHub Actions results are not visible from the dev host; check the
  latest run on GitHub.
- **Existing installs:** stay publicly readable until `settings.admin_only` is
  opted in (new installs are private on loopback).

## 5. Not planned

| Item | Reason |
|---|---|
| Public subscribers, double opt-in, unsubscribe [F7] | Internal distribution lists do this; see C5 |
| Embeddable badges, public uptime showcase [F6] | Marketing features for external customers |
| `partial_outage` state [rest of F13] | Three states plus maintenance is enough for a colleague to act on |
| Named accounts, roles, audit log [F9] | One operator; per-service history already records status and note changes |
| Several pages or per-audience content [F12] | Every user sees the same status |
| S3 or CDN publishing [part of F14] | The destination is an internal web server |
| Company sign-in, 2FA [F15] | The dashboard is private to one person once P7 lands; revisit if it must be reachable more widely |
| Scoped API tokens [F8] | No automation needs one yet; healthchecks cover automatic changes |
| Paging, on-call, escalation, alert routing and quiet hours [F16] | Other tools own this; signed webhooks integrate with them |
| More probe types or notification providers | Probes exist to drive the page, not to be a monitoring suite |
| RSS/Atom | Removed deliberately in `5886ffe` |
| Postgres, a frontend framework | SQLite and plain JS fit one admin app with static readers |

## 6. Risks

| Risk | Mitigation |
|---|---|
| The page silently stops updating: the worst failure for this product | P5 alerts operators; P6 tells viewers |
| Operator-only detail reaches all users | P2 allowlist with a marker test; preview before enabling |
| A flapping check causes constant publishing | Debounce and a minimum publish interval in P3 |
| Publishing key leaks | 0600 on disk, never returned by the API, restricted on the web server to one directory |
| The web server shares a failure with the services it reports | Pick a server that does not depend on them; document this in the deployment guide |
| Incidents grow into incident management | Communication only; see section 5 |

## 7. Measures of success

| Measure | Baseline (v1.1.x) | Target | Now (v1.5.0) |
|---|---|---|---|
| Manual steps from status change to updated page | Log in, export, copy | 0 | 0 (publisher loop) |
| Time from status change to published page | Unbounded | Under 30 s | Next publisher tick (interval 30 s, debounce 5 s) |
| Page readable while the admin app is down | Only if copied by hand | Always | Always |
| Publish failures noticed by an operator | None | 100% | One failure alert + recovery notice, panel state |
| Settings lost on upgrade | All of `config.yaml` | None | None (D1) |
| Duplicate alerts with 2 workers | Up to 2× | None | None (1 worker default + drainer flock) |
| Tests run on push | 0 | Full gate | Full gate in CI (3.10–3.14) |

## 8. Decisions

| Decision | Answer | Effect |
|---|---|---|
| Where do users open the page? | An internal web server | P4 is rsync over SSH, plus a directory target; no cloud storage |
| Who runs the dashboard? | One person | One worker by default; no accounts, roles or audit log |
| Does everyone see the same page? | Yes | One page, one content allowlist, one destination |
| Does anyone need the live page at `/`? | No, as a consequence of the above | P7 is the default for new installs |

**Resolved:** the web server is assumed reachable over SSH; the directory target
covers a mounted share and is what CI exercises. A live sshd publish and the
one-directory key restriction remain in the verification list (§4).

---

*Document version: 3.5 | Last updated: 2026-12-31 | Author: Simar Sahni*

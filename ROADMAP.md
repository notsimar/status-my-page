# status-my-page — Feature Roadmap

**Date:** 2026-12-31 · **Commit:** `537148b` (main, clean tree)
**Codebase:** ~20,100 LOC tracked (excluding `vendor/` and docs), 30 HTTP routes, 26 test
modules (27 files incl. `conftest.py`), **808 tests** passing in ~87 s, 30
MC/DC-covered decisions, 89% statement coverage.

> Supersedes the 2026-10-05 roadmap. The Phase 0 items there are resolved or
> reverted, the metrics/alerting backlog items shipped, and the files have grown
> — the structural section is re-measured below, not assumed.

---

## Where the project stands

A self-hosted status dashboard whose differentiators are **communication
honesty** and **zero-dependency delivery**: 3-state dashboard, background
healthchecks (ping/tcp/curl/soap), SQLite/WAL persistence, per-check SRE
metrics, webhook + email + Slack alerting, static HTML export, hardened auth
(scrypt, rotating CSRF, per-IP lockout, mutation limits), atomic config writes,
and a structural suite that proves security guards condition-by-condition.

Nothing on the correctness or security axis is open. The work remaining is
**feature completeness against commercial status pages**, plus the structural
debt that will slow every future feature.

### Shipped since the October review

| Area | What landed | Evidence |
|---|---|---|
| Observability | Per-check golden signals — latency, traffic, classified errors, saturation — in `healthcheck_samples`; `/api/metrics` (JSON) + `/metrics` (Prometheus, bearer-token) | `statuspage/metrics.py`, 71 tests |
| Alerting | Generic webhook (HMAC-signed) + email via user-configured SMTP relay, durable outbox with bounded retries | `statuspage/notify.py`, 62 functional + 32 MC/DC tests + live SMTP/HTTP verification |
| Healthchecks | Several checks of mixed kinds per service (ICMP + HTTP + TCP …), aggregated worst-of so a passing check cannot mask a failing one; per-check state persists across differing intervals | `statuspage/_healthcheck_impl.py`, 18 tests + D_hc13, live red/recover verification |
| Test rigour | MC/DC covers 30 decisions, each with condition-level proofs — including new D_seed1 (seed filter), D_idle1 (session idle gate) and D_hc14 (tcp type change needs a port), with D7 re-pointed at the current prune-target gate; D1/D2/D4/D5 retired when their YAML-restore expressions were deleted; the work found and fixed an unreachable error-classification branch | `docs/testing.md` |
| Delivery assurance | Executable functional system-test spec: 32 requirements, 33 cases, traceability matrix, recorded 33/33 pass | `docs/functional-system-test-plan.md` |
| Docs re-baseline | All baseline figures re-measured and corrected to `537148b` (then 794 tests, 88% coverage, 31 decisions, file sizes); stale behaviour claims fixed (`/metrics`, logging, notifications config, MC/DC table); historical docs marked superseded | `docs/`, `ROADMAP.md`, `ARCHITECTURE_REVIEW.md` |

### Competitive position

Two competitor classes — and we should not chase both:

- **Monitoring-first self-hosted** (Uptime Kuma, Gatus): ~40 probe types, 100+
  notification providers, multi-region probes. They have won that market;
  matching them makes this a worse Kuma.
- **Communication-first hosted** (Atlassian Statuspage $29–$1,499/mo, Instatus):
  incidents as objects, scheduled maintenance, subscribers, components/groups,
  custom domain, uptime showcase, embeds.

The gap matching this project's strengths is the **communication** axis: we
already have the durable outbox, static export and hardened auth that Kuma and
Gatus lack, and we are missing exactly what Statuspage charges for.

---

## Roadmap at a glance

| Phase | Theme | Items | Effort |
|---|---|---|---|
| **E** | Enablers & sustaining | E1 routes split, E2 probe split, E3–E8 hygiene | ~1.5 weeks |
| **1** | Incident communication | F1 incidents, F2 maintenance, F3 templates | ~2–3 weeks |
| **2** | Reliability evidence | F4 uptime/SLA, F5 latency charts, F6 badges/embed | ~1–2 weeks |
| **3** | Reach & trust | F7 subscribers, F8 API tokens, F9 audit log, F10 branding | ~3–4 weeks |
| **4** | Structure & scale | F11 groups, F12 multi-page, F13 5-state model | ~3 weeks |
| **5** | Exploratory | F14 export publishing, F15 2FA, F16 routing/quiet hours | TBD |

Recommended order: **E → 1 → 2 → 3 → 4**.

---

## E — Enablers & sustaining work

Not features, but every later item lands in these files.

| # | Item | Why it blocks | Effort |
|---|---|---|---|
| E1 | **Split `routes.py` (890 lines)** into public / admin / healthcheck modules | Every new endpoint lands in a file already over budget — it grew 828 → 890 since the last re-baseline. The static-export cluster is out (`routes_static.py`, 199 lines); the 4-way plan in `backup/phase0-a28e961` covers the rest | M |
| E2 | **Split `_healthcheck_impl.py` (952 lines)** | Phase 2 charts and Phase 4's state model both extend probe/worker code; multi-check aggregation (D_hc13) added another 100 | M |
| E3 | **Unify static export with the template** | `generate_static_html()` still builds the page shell by f-string while `index.html` mirrors it; row markup and CSS are already unified, the shell can still diverge | S |
| E4 | **Hash-gate the startup archive** | `archive_db_snapshot()` writes JSON on every restart; skip byte-identical snapshots | S |
| E5 | **Release tagging + `CHANGELOG.md`** | `scripts/build_release.sh` builds a tarball but there is no `VERSION` source or changelog | S |
| E6 | **Trim `vendor/`** | 13 MB, 73 wheels for 14 packages — several duplicated versions, plus cp38/cp39 and macOS wheels for untargeted platforms | S |
| E7 | **Backup/restore smoke test** | `scripts/backup.sh` + `backup_db.py` have no end-to-end test — cheap insurance on the one thing protecting all state | S |
| E8 | **Restore CI** | A GitHub Actions workflow was written then reverted; the 808-test suite currently runs only when someone remembers | S |
| E9 | ~~**Doc re-audit**~~ **Done 2026-12-31** | Re-baselined to `537148b`: numbers/coverage/decision table, ARCHITECTURE_REVIEW, deployment-guide §7 (logs + `/metrics`), configuration env table + new notifications section, scripts-and-maintenance install.sh section and script inventory, superseded banners for the walkthrough and README_MCDC | — |

**Rule that must not be broken again:** a module lands only in the commit that
imports it. The previous splits were written, never wired, drifted, and were
deleted as dead code (`9a98f46`).

---

## Phase 1 — Incident communication

The core of what Statuspage sells, and what our outbox already supports.

| # | Feature | Description | Effort | Acceptance |
|---|---|---|---|---|
| F1 | **Incidents as first-class objects** | Lifecycle (Investigating → Identified → Monitoring → Resolved), timeline of markdown updates, affected services, public incident history. Replaces "a status plus a free-text note" | L | Operator opens/updates/resolves an incident; public page shows the timeline; resolved incidents move to a Past Incidents list; service status changes are recorded on the incident |
| F2 | **Maintenance windows** | One-off or recurring windows; services show "Under maintenance"; alerts suppressed for affected services | M | A window suppresses alerts, shows on the page, auto-clears at end time; recurring windows survive restart |
| F3 | **Incident templates** | Pre-written update bodies per incident type, selectable when posting | S | Template selectable in admin UI; populated text editable before publish |

Depends on: nothing structurally. Extends alerting (alerts should reference the
incident, not just the service).

## Phase 2 — Reliability evidence

The data is already collected; this phase turns it into proof.

| # | Feature | Description | Effort | Acceptance |
|---|---|---|---|---|
| F4 | **Uptime % + SLA reporting** | 7d / 30d / 90d uptime per service from `healthcheck_samples`; optional public "Uptime Showcase" | M | Percentages match a hand-computed value for a seeded window; window selectable |
| F5 | **Latency charts** | Per-service sparkline; p50/p95 over the selected window | M | Chart renders from real samples; no second data path beside the metrics API |
| F6 | **Badges + embed widget** | SVG status/uptime/latency badges (shields.io style) and a compact embeddable snippet | S | `/badge/<service>.svg` returns valid SVG; embed snippet reflects current overall state |

Depends on: F4 before F6; F4 and F5 share one aggregation path — build together.

## Phase 3 — Reach & trust

| # | Feature | Description | Effort | Acceptance |
|---|---|---|---|---|
| F7 | **Subscribers** | Self-service email subscribe, double opt-in, per-service subscription, one-click unsubscribe by token | L | Confirmation mail sent; confirmed subscribers receive incident/status mail; unsubscribe works without login |
| F8 | **API tokens** | Scoped tokens so CI/automation can set status or open incidents without an admin session | S | Token can toggle a service but not change config; revocation is immediate |
| F9 | **Audit log** | Who changed what (status, config, notifications), distinct from per-service history | M | Every admin mutation records actor, action, target, timestamp; viewable in admin |
| F10 | **Branding** | Page title, description, favicon; documented reverse-proxy custom domain | S | Configurable; live page and static export both use them |

Depends on: F7 needs F1 (subscribers follow incidents, not just status flips) and
reuses the notification outbox.

## Phase 4 — Structure & scale

| # | Feature | Description | Effort | Acceptance |
|---|---|---|---|---|
| F11 | **Groups / sections** | Named sections (per product, per region) | M | Services render under their group; ordering respected; export matches |
| F12 | **Multiple status pages** | One instance, several pages (internal/public) with their own service subsets | L | Each page has its own services, branding and URL |
| F13 | **5-state model** | Add `maintenance` and `partial_outage` to green/degraded/red | M | Cycle and API accept 5 states; migration maps old values; export/notes logic updated |

Depends on: F13 is cheaper after F2 (which introduces the maintenance state);
F12 needs F11.

## Phase 5 — Exploratory (not committed)

| # | Idea | Value | Blocker |
|---|---|---|---|
| F14 | Scheduled static-export publishing (S3 / GitHub Pages) | Turns the unique export into a CDN delivery path | Needs a credential story (F8) |
| F15 | Admin 2FA | Closes the last auth gap vs Uptime Kuma | Better after F9 |
| F16 | Per-severity channel routing + quiet hours | Reduces alert noise | Needs F7's subscriber model |

---

## Explicitly not planned

| Item | Reason |
|---|---|
| **Reintroducing RSS/Atom** | Removed deliberately in `5886ffe`; static export covers the machine-readable-feed need better |
| **40 probe types** (DNS, keyword-JSON, Docker, game servers) | That is Uptime Kuma's market; our probes exist to drive status, not to be a monitoring suite |
| **100+ notification providers** | Webhook + email + Slack cover integration through one generic webhook |
| **Postgres migration** | SQLite/WAL is correctly sized and well covered |
| **A frontend framework** | ~1,900 lines of vanilla JS with no build step (no npm, no bundler, no lockfile) is a feature for a single-binary self-hosted deployment |
| **SSO / RBAC / i18n** | Single-operator tool; configuration surface without a requester |

---

## Sequencing rationale

1. **E before 1.** `routes.py` is 890 lines and every Phase 1 endpoint lands in
   it. A week here saves rework on every later item.
2. **1 before 2.** Incidents and maintenance define *what counts as downtime* and
   which windows to exclude. Computing SLA before those rules exist yields
   numbers we must recompute.
3. **2 before 3.** Badges and charts are the cheapest visible payoff and reuse
   existing aggregates; subscribers (F7) is the largest single feature and
   benefits from a settled incident model.
4. **4 last.** Groups, multi-page and the 5-state model reshape schema and UI
   broadly; doing them once the admin surfaces are stable avoids a third rewrite.

## Risks

| Risk | Impact | Mitigation |
|---|---|---|
| F1 widens into full incident management | Phase 1 slips | Cap at communication: no paging, no on-call, no escalation — Statuspage's own model |
| F7 makes us an email sender | Deliverability, abuse, compliance | Double opt-in, unsubscribe tokens, per-instance rate cap; document SPF/DNS expectations |
| F13 touches every status comparison | Regression across UI/export/tests | Land `maintenance` first (F2), migrate in one commit, keep `STATUS_SORT_ORDER` the single mapping point |
| Enablers skipped under feature pressure | Debt compounds | Treat E1/E2 as release-blocking for Phase 2 |

---

## Success metrics

| Metric | Baseline (2026-12-31) | Target |
|---|---|---|
| Requirements with a functional system test | 32 / 32 | maintained |
| Tests in CI | 808 local, **0 in CI** | 808 on every push (E8) |
| Largest source file | 952 (`_healthcheck_impl.py`) | < 500 (E1, E2) |
| MC/DC-covered decisions | 30, all with condition-level proofs | grows with every guard |
| Statement coverage | 89% | ≥ 90% |
| Statuspage-core gaps (incidents, maintenance, subscribers, components, custom domain) | 5 of 5 missing | 0 of 5 |

> **Highest-leverage small item:** CI (E8). The suite is thorough but nothing
> runs it on push — an afternoon of work to close the largest gap in the
> project's assurance story.

---

*Document version: 2.1 | Last updated: 2026-12-31 | Author: Simar Sahni*

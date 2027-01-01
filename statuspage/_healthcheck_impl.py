#!/usr/bin/env python3
"""Optional per-service healthcheck system for status-my-page.

Supports automated background and on-demand health checking via:
  - HTTP/HTTPS curl probing (type: curl)
  - ICMP ping reachability probing (type: ping)
"""
from __future__ import annotations

import datetime as dt
import sqlite3
import subprocess  # noqa: F401  — re-exported via the healthcheck shim; tests/test_healthcheck.py patches hc.subprocess.run
import threading
import time
from pathlib import Path

from statuspage import metrics as metrics_mod
from statuspage.healthcheck_probes import (
    CURL_MAX_REDIRS,
    DEFAULT_SOAP_ENVELOPE,
    HEALTHCHECK_INTERVAL_DEFAULT,
    HEALTHCHECK_RETRIES_DEFAULT,
    HEALTHCHECK_TIMEOUT_DEFAULT,
    _STATUS_RANK,
    _codes_or_default,
    _common_fields,
    _first_key,
    _run_curl_check,
    _run_ping_check,
    _run_soap_check,
    _run_tcp_check,
    _safe_host,
    _safe_port,
    _safe_url,
    aggregate_service_status,
    parse_healthchecks,
    severity_from_failures,
)

# Default healthcheck settings



# Mutex for DB writes from the healthcheck thread
_HEALTH_LOCK = threading.Lock()
_HEALTHCHECK_THREAD = None
_HEALTHCHECK_START_LOCK = threading.Lock()

# ── Configuration (set by app.configure_healthcheck()) ─────────────
_BASE_DIR: Path | None = None
_DB_PATH: Path | None = None
_CONFIG_PATH: Path | None = None
_LOAD_CONFIG = None
_MAX_HISTORY_PER_ITEM = 100


def configure_healthcheck(
    base_dir: Path,
    db_path: Path,
    config_path: Path,
    load_config_fn,
    max_history_per_item: int = 100,
) -> None:
    """Initialize healthcheck module with paths from app. Call once at startup."""
    global _BASE_DIR, _DB_PATH, _CONFIG_PATH, _LOAD_CONFIG, _MAX_HISTORY_PER_ITEM
    _BASE_DIR = base_dir
    _DB_PATH = db_path
    _CONFIG_PATH = config_path
    _LOAD_CONFIG = load_config_fn
    _MAX_HISTORY_PER_ITEM = max_history_per_item


def _parse_healthchecks() -> dict[str, dict]:
    """Reload and validate healthcheck config via the probes module."""
    if _LOAD_CONFIG is None or _CONFIG_PATH is None:
        raise RuntimeError("Healthcheck not configured. Call configure_healthcheck() first.")
    return parse_healthchecks(_LOAD_CONFIG, _CONFIG_PATH)


def _health_db():
    """Open a standalone SQLite connection for the healthcheck worker thread.

    Does NOT use Flask ``g`` — safe to call outside any request context.
    """
    if _DB_PATH is None:
        raise RuntimeError("Healthcheck not configured. Call configure_healthcheck() first.")
    conn = sqlite3.connect(str(_DB_PATH))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def _get_max_history_per_item() -> int:
    return _MAX_HISTORY_PER_ITEM

























def _set_health_status(name: str, desired_status: str):
    """Set a DB item's status to match the healthcheck result (green/degraded/red).

    Uses its own DB connection (_health_db) — safe outside Flask request context.
    Writes are serialized via _HEALTH_LOCK to avoid conflicting with Flask threads.
    """
    with _HEALTH_LOCK:
        queue_slack = False
        conn = _health_db()
        try:
            row = conn.execute(
                "SELECT id, status FROM status_items WHERE name = ?", [name]
            ).fetchone()
            if not row:
                return

            current = row["status"]
            if current == desired_status:
                return  # no-op

            ts = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            conn.execute(
                "UPDATE status_items SET status = ? WHERE id = ?", [desired_status, row["id"]]
            )

            # Record history (actor omitted — healthcheck entries have no user source)
            try:
                conn.execute(
                    "INSERT INTO status_history (item_id, event_type, old_value, new_value, occurred) "
                    "VALUES (?, 'status', ?, ?, ?)",
                    (row["id"], current, desired_status, ts),
                )
                # Queue Slack notification (best-effort; never blocks the flip).
                # Deferred until AFTER conn.commit() below — enqueuing inside
                # this open transaction would self-deadlock on the DB write lock.
                queue_slack = True
                # Prune to the last N rows FOR THIS ITEM only. (Without the
                # outer item_id filter the subquery only contains this item's
                # ids, so NOT IN would wipe every other item's history the
                # moment this item flips — breaking multi-service feeds.)
                conn.execute(
                    "DELETE FROM status_history WHERE item_id = ? AND id NOT IN ("
                    "  SELECT id FROM status_history WHERE item_id = ? ORDER BY id DESC LIMIT ?"
                    ")",
                    (row["id"], row["id"], _get_max_history_per_item()),
                )
            except Exception:
                # Non-fatal: a history write/prune hiccup must not drop the
                # status flip (main UPDATE already applied). Log so a
                # persistent failure (e.g. schema drift) is visible.
                print(f"Healthcheck warning: could not record history for "
                      f"{name!r} -> {desired_status!r} (status update still applied)")

            conn.commit()
        finally:
            conn.close()

    # Slack enqueue AFTER the transaction is committed and the connection
    # released, so the outbox write never contends with the flip's own lock.
    if queue_slack:
        try:
            from statuspage.slack import enqueue_status_change
            enqueue_status_change(name, current, desired_status, ts)
        except Exception as exc:
            print(f"Slack warning: queue failed for {name!r} ({exc})")
        # Per-transition webhook/email alerts (no digest batching).
        try:
            from statuspage.notify import enqueue_status_change as notify_change
            notify_change(name, current, desired_status, ts)
        except Exception as exc:
            print(f"Notify warning: queue failed for {name!r} ({exc})")


# Max probes executed concurrently per worker cycle. Each probe is a short-
# lived subprocess/socket; a small pool decouples check intervals without
# unbounded thread growth.
_HC_PROBE_POOL_SIZE = 8


def _probe_result(name: str, hc: dict) -> dict:
    """Run ONE healthcheck probe (no DB writes, no shared-state mutation).

    Returns ``{"name", "svc_name", "is_healthy", "check_info",
    "immediate_status", "sample"}``. ``immediate_status`` is set when the probe
    result maps directly to a status (curl degraded keyword) instead of going
    through the retry counter. ``sample`` is the golden-signal observation for
    this attempt (latency, error class, HTTP code, bytes, timeout-budget
    ratio); the caller persists it, keeping probes side-effect free.
    """
    svc_name = hc.get("service") or name
    check_type = hc.get("type") or "curl"
    immediate = None

    metrics_mod.reset_probe_context()
    started_at = metrics_mod.utc_now_iso()
    started_mono = time.monotonic()

    if hc.get("type") == "ping":
        is_healthy = _run_ping_check(hc["host"], hc["timeout"])
        check_info = f"ping {hc['host']}"
    elif hc.get("type") == "tcp":
        is_healthy = _run_tcp_check(hc["host"], hc["port"], hc["timeout"])
        check_info = f"tcp {hc['host']}:{hc['port']}"
    elif hc.get("type") == "soap":
        is_healthy, code = _run_soap_check(
            url=hc["url"], timeout=hc["timeout"],
            soap_action=hc.get("soap_action", ""),
            body=hc.get("body", ""),
            healthy_codes=hc.get("healthy_codes"),
            expected_string=hc.get("expected_string", ""),
        )
        check_info = f"soap code={code}"
    else:
        body_ok, code, res_status = _run_curl_check(
            hc["url"], hc["timeout"],
            failure_keyword=hc.get("failure_keyword", ""),
            degraded_keyword=hc.get("degraded_keyword", "")
        )
        is_healthy = (code is not None and code in hc.get("healthy_codes", {200}) and body_ok)
        check_info = f"code={code}"
        if not is_healthy and res_status == "degraded":
            immediate = "degraded"

    # ── Golden-signal observation for this attempt ──
    latency_ms = round((time.monotonic() - started_mono) * 1000.0, 3)
    detail = metrics_mod.take_probe_context()
    http_code = detail.get("http_code")
    ok = bool(is_healthy)
    if ok:
        error_class = ""
    else:
        # Probes note the precise cause (curl rc, socket error, body mismatch);
        # fall back to the HTTP status class when a code actually came back.
        # classify_http(None) yields "no_response", so it must NOT be consulted
        # for non-HTTP probes (ping/tcp) — that made the final fallback dead
        # code and labelled a dead ping as a response problem.
        http_class = metrics_mod.classify_http(http_code) if http_code is not None else ""
        error_class = detail.get("error_class") or http_class or "probe_error"
    timeout_s = hc.get("timeout") or HEALTHCHECK_TIMEOUT_DEFAULT
    # Saturation proxy: share of this check's own Timeout budget consumed.
    budget_ratio = (round(min(latency_ms / (timeout_s * 1000.0), 1.0), 4)
                    if timeout_s else None)

    sample = {
        "check_type": check_type,
        "started_at": started_at,
        "latency_ms": latency_ms,
        "ok": ok,
        "error_class": error_class,
        "http_code": http_code,
        "nbytes": detail.get("nbytes"),
        "budget_ratio": budget_ratio,
    }

    return {"name": name, "svc_name": svc_name, "is_healthy": is_healthy,
            "check_info": check_info, "immediate_status": immediate,
            "sample": sample}




def _run_due_checks(healthchecks: dict, due: list[str],
                    fail_count: dict[str, int], next_fire: dict[str, float],
                    check_state: dict[str, str] | None = None) -> None:
    """Probe all due services concurrently, then apply results serially.

    Probes run in a bounded ThreadPoolExecutor (each is a subprocess or
    socket with its own timeout) so one slow endpoint cannot delay every
    other service's interval. State mutations (fail counters, status flips,
    next-fire scheduling) happen back on the caller's thread after all
    probes finish — same semantics as the previous serial loop.

    ``check_state`` holds each check's last known status across cycles, and is
    what lets several checks share one service: probes update their own entry,
    and the service status is then the aggregate of every check pointing at it
    (see ``aggregate_service_status``). A check that has never run is absent
    from the dict and therefore contributes no opinion.
    """
    from concurrent.futures import ThreadPoolExecutor

    if check_state is None:
        check_state = {}

    targets = [(name, healthchecks[name]) for name in due if name in healthchecks]
    if not targets:
        return

    with ThreadPoolExecutor(max_workers=min(_HC_PROBE_POOL_SIZE, max(1, len(targets)))) as pool:
        results = list(pool.map(lambda t: _probe_result(t[0], t[1]), targets))

    for res in results:
        name = res["name"]
        hc = healthchecks[name]
        svc_name = res["svc_name"]
        check_info = res["check_info"]

        # Direct-mapped statuses bypass the retry counter entirely.
        if res["immediate_status"]:
            fail_count[name] = 0
            check_state[name] = res["immediate_status"]
            next_fire[name] = time.time() + hc["interval"]
            continue

        if res["is_healthy"]:
            # Healthy — reset fail counter
            if fail_count.get(name, 0) > 0:
                print(f"Healthcheck OK [{name} -> {svc_name}] {check_info} (recovered)")
            fail_count[name] = 0
            check_state[name] = "green"
        else:
            # Unhealthy — increment counter. Severity per
            # severity_from_failures(): >=retries failures -> degraded,
            # >=3*retries -> red (below the threshold it stays as-is).
            fail_count[name] = fail_count.get(name, 0) + 1
            attempts = fail_count[name]
            threshold = hc["retries"]

            if attempts >= threshold:
                status = severity_from_failures(attempts, threshold)
                check_state[name] = status
                print(f"Healthcheck FAIL [{name} -> {svc_name}] "
                      f"consecutive_failures={attempts} threshold={threshold} "
                      f"(red at {threshold * 3}) {check_info} -> {status}")

        # Schedule next check for this service on its own interval
        next_fire[name] = time.time() + hc["interval"]

    _apply_service_status(healthchecks, check_state)
    _persist_samples(results, len(targets))


def _apply_service_status(healthchecks: dict, check_state: dict[str, str]) -> None:
    """Write one aggregated status per service, after all probes in a cycle.

    Services are only touched when at least one of their checks has reported at
    least once, so adding a new check never resets an unrelated manual status.
    """
    per_service: dict[str, list[str]] = {}
    for check_name, hc in healthchecks.items():
        if check_name not in check_state:
            continue                       # never probed -> no opinion
        service = hc.get("service") or check_name
        per_service.setdefault(service, []).append(check_state[check_name])

    for service, states in per_service.items():
        aggregate = aggregate_service_status(states)
        if aggregate is not None:
            _set_health_status(service, aggregate)


def _persist_samples(results: list[dict], concurrency: int) -> None:
    """Write one golden-signal sample per probe attempt.

    Deliberately best-effort: a metrics write must never cost a status flip,
    so failures log and return instead of raising. ``concurrency`` is how many
    probes this cycle ran at once, which (against the pool size) is the
    pool-saturation proxy: 1.0 means the cycle saturated the probe pool.
    """
    if not results:
        return
    pool_sat = round(min(concurrency, _HC_PROBE_POOL_SIZE) / _HC_PROBE_POOL_SIZE, 4)
    try:
        with _HEALTH_LOCK:
            conn = _health_db()
            try:
                for res in results:
                    s = res.get("sample") or {}
                    metrics_mod.record_sample(
                        conn,
                        check_name=res["name"],
                        service=res.get("svc_name", ""),
                        check_type=s.get("check_type", ""),
                        started_at=s.get("started_at") or metrics_mod.utc_now_iso(),
                        latency_ms=s.get("latency_ms"),
                        ok=s.get("ok", False),
                        error_class=s.get("error_class", ""),
                        http_code=s.get("http_code"),
                        nbytes=s.get("nbytes"),
                        budget_ratio=s.get("budget_ratio"),
                        pool_saturation=pool_sat,
                    )
                conn.commit()
            finally:
                conn.close()
    except Exception as exc:
        print(f"Healthcheck warning: could not record metrics samples ({exc})")


def _healthcheck_worker(stop_event: threading.Event | None = None):
    """Background thread that polls each service on its own interval.

    A file-based advisory lock (instance/.healthcheck.lock, fcntl) ensures only
    one worker process runs the loop at a time. The worker holds NO persistent
    DB connection: it opens a WAL connection only briefly when flipping a
    status, so it never contends with admin writes or DB rebuilds.

    An optional ``stop_event`` lets callers (tests) halt the loop cleanly; the
    app's own worker runs without one and lives for the process lifetime.
    """
    _shutdown = stop_event if stop_event is not None else threading.Event()

    if _DB_PATH is None:
        raise RuntimeError("Healthcheck not configured. Call configure_healthcheck() first.")

    # Acquire file lock - only one worker process runs the loop at a time
    lock_file_path = _BASE_DIR / "instance" / ".healthcheck.lock"
    lock_file_path.parent.mkdir(parents=True, exist_ok=True)
    lock_file = None
    try:
        lock_file = open(lock_file_path, "a+")
        try:
            import fcntl
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (IOError, OSError, ImportError):
            # Another worker process is already running the healthcheck worker
            lock_file.close()
            return
    except Exception as e:
        # Couldn't even open the lock file — proceeding unlocked means two
        # worker processes could briefly race; log it so it's diagnosable.
        print(f"Healthcheck warning: could not open lock file at "
              f"{lock_file_path} ({e!r}); proceeding unlocked")
        lock_file = None  # couldn't even open the lock file; proceed unlocked

    # Track consecutive failures per check (for retry/backoff)
    fail_count: dict[str, int] = {}
    next_fire: dict[str, float] = {}
    # Last known status per CHECK (not per service). Several checks can target
    # one service, so the service status is aggregated from these — see
    # aggregate_service_status(). Persisting it across cycles is what lets
    # checks on different intervals still contribute to the aggregate.
    check_state: dict[str, str] = {}

    try:
        while not _shutdown.is_set():
            # ── Reload config every cycle so changes without restart work ──
            cfg = _LOAD_CONFIG() if callable(_LOAD_CONFIG) else {}
            sec = cfg.get("settings") if isinstance(cfg, dict) else {}
            if isinstance(sec, dict) and not sec.get("healthchecks_enabled", True):
                # Healthchecks toggled off via settings
                _shutdown.wait(timeout=HEALTHCHECK_INTERVAL_DEFAULT)
                continue

            healthchecks = _parse_healthchecks()
            now = time.time()

            # Synchronize dynamic additions/removals
            for name in list(next_fire):
                if name not in healthchecks:
                    del next_fire[name]
                    fail_count.pop(name, None)
                    # Drop the removed check's opinion so it stops pinning the
                    # service aggregate (e.g. a deleted red check must let the
                    # service recover on the next cycle).
                    check_state.pop(name, None)

            for name in healthchecks:
                if name not in next_fire:
                    next_fire[name] = now
                    fail_count.setdefault(name, 0)

            if not healthchecks:
                # No healthchecks configured — sleep and retry
                _shutdown.wait(timeout=HEALTHCHECK_INTERVAL_DEFAULT)
                continue

            # Only check services whose next-fire has passed. Each due check
            # runs in a worker thread (bounded pool) so one slow endpoint's
            # full timeout can't stall every other service's interval. The
            # per-name state dicts are only touched after all probes finish,
            # from this thread, so no extra locking is needed.
            due = [name for name, nf in next_fire.items() if now >= nf]
            _run_due_checks(healthchecks, due, fail_count, next_fire, check_state)

            # Sleep until the next service is due
            if next_fire:
                min_next = min(next_fire.values())
                sleep_dt = max(0.1, min_next - time.time())
                _shutdown.wait(timeout=sleep_dt)
            else:
                _shutdown.wait(timeout=HEALTHCHECK_INTERVAL_DEFAULT)

    finally:
        # Release the lock; the stop event (if any) stays caller-owned.
        try:
            lock_file.close()
        except Exception as e:
            # Cleanup-only failure (worker loop has already exited); log so
            # persistent close errors (disk health, permissions) are visible.
            print(f"Healthcheck warning: could not close lock file: {e!r}")


def run_healthchecks_once() -> dict[str, dict]:
    """Public entry-point: runs all healthchecks once (no DB mutation).

    Bounded by design (this is the one-shot ``POST /api/healthcheck/run``
    path, which blocks an HTTP request):
      * per-check timeout is capped at HEALTHCHECK_ONE_SHOT_TIMEOUT_CAP
        (the background worker deliberately keeps its own, larger, config
        values — they are passed by reference and never mutated here)
      * a hard overall wall-clock budget of HEALTHCHECK_RUN_HARD_TIMEOUT
        seconds: checks that would not finish in time are reported as
        ``"timed_out": true`` rather than stalling the request.
    """
    from constants import (
        HEALTHCHECK_RUN_HARD_TIMEOUT,
        HEALTHCHECK_ONE_SHOT_TIMEOUT_CAP,
    )

    healthchecks = _parse_healthchecks()
    results: dict[str, dict] = {}

    deadline = time.monotonic() + HEALTHCHECK_RUN_HARD_TIMEOUT
    for name, hc in healthchecks.items():
        if time.monotonic() >= deadline:
            # Budget exhausted — skip the remainder rather than stall.
            results[name] = {
                "type": hc.get("type", ""),
                "healthy": False,
                "timed_out": True,
                "detail": "one-shot run time budget exhausted",
            }
            continue

        remaining = max(1, int(deadline - time.monotonic()))
        timeout = min(int(hc.get("timeout", HEALTHCHECK_TIMEOUT_DEFAULT)),
                      HEALTHCHECK_ONE_SHOT_TIMEOUT_CAP, remaining)

        if hc.get("type") == "ping":
            healthy = _run_ping_check(hc["host"], timeout)
            results[name] = {"type": "ping", "host": hc["host"], "healthy": healthy}
        elif hc.get("type") == "tcp":
            healthy = _run_tcp_check(hc["host"], hc["port"], timeout)
            results[name] = {"type": "tcp", "host": hc["host"], "port": hc["port"], "healthy": healthy}
        elif hc.get("type") == "soap":
            is_healthy, code = _run_soap_check(
                url=hc["url"], timeout=timeout,
                soap_action=hc.get("soap_action", ""),
                body=hc.get("body", ""),
                healthy_codes=hc.get("healthy_codes"),
                expected_string=hc.get("expected_string", ""),
            )
            results[name] = {"type": "soap", "status_code": code, "healthy": is_healthy}
        else:
            body_ok, code, res_status = _run_curl_check(
                hc["url"], timeout,
                failure_keyword=hc.get("failure_keyword", ""),
                degraded_keyword=hc.get("degraded_keyword", "")
            )
            healthy = (code is not None and code in hc.get("healthy_codes", {200}) and body_ok)
            results[name] = {"type": "curl", "status_code": code, "result": res_status, "healthy": healthy}

    return results


def start_healthchecks():
    """Start the healthcheck background daemon thread if not already running."""
    global _HEALTHCHECK_THREAD
    with _HEALTHCHECK_START_LOCK:
        if _HEALTHCHECK_THREAD is not None and _HEALTHCHECK_THREAD.is_alive():
            return
        t = threading.Thread(target=_healthcheck_worker, daemon=True, name="healthcheck")
        t.start()
        _HEALTHCHECK_THREAD = t

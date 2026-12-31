"""Per-check SRE golden-signal metrics for healthchecks.

The four golden signals (Google SRE book) map onto a probe as:

  latency     ``latency_ms`` — wall-clock of one probe attempt
  traffic     number of attempts in the window, plus response ``bytes``
  errors      failed attempts, classified by cause (timeout/DNS/refused/TLS/
              HTTP status/body mismatch) rather than collapsed to a boolean
  saturation  two probes of headroom: ``budget_ratio`` (how much of the check's
              own Timeout was consumed) and ``pool_saturation`` (fraction of
              the probe thread pool in use when the attempt started)

``status_history`` intentionally records *state transitions* only, so it cannot
answer "what is p95 latency" or "what fraction of checks failed". This module
stores one row per attempt (``healthcheck_samples``) and aggregates it on read.

Retention is per check at write time, mirroring how status history is pruned
per item: a 10s-interval check cannot evict a 300s-interval check's samples.
"""
from __future__ import annotations

import datetime as dt
import threading

from constants import (
    MAX_SAMPLES_PER_CHECK,
    METRICS_MAX_WINDOW_MIN,
    METRICS_WINDOW_DEFAULT_MIN,
)

# ── Error classification ────────────────────────────────────────────

# curl exit codes are the precise failure classifier; the probe functions
# discard them for their boolean return value, so they are captured via the
# thread-local context below instead of changing those signatures.
_CURL_RC_CLASSES = {
    6: "dns",          # could not resolve host
    7: "refused",      # failed to connect to host/port
    28: "timeout",     # operation timed out
    35: "tls",         # TLS handshake failed
    51: "tls",         # peer certificate or fingerprint rejected
    52: "no_response",  # server returned nothing
    56: "no_response",  # recv() failed / connection reset
    60: "tls",         # certificate verification failed
}

# Ordered worst-first for display; also the documented enum for error_class.
ERROR_CLASSES = (
    "timeout",
    "dns",
    "refused",
    "tls",
    "http_5xx",
    "http_4xx",
    "body_mismatch",
    "keyword_failure",
    "no_response",
    "probe_error",
)

_ctx = threading.local()


def reset_probe_context() -> None:
    """Clear per-attempt detail. Call at the start of every probe attempt."""
    _ctx.detail = {}


def note_probe(**fields) -> None:
    """Attach detail (http_code, bytes, error_class, curl_rc) to this attempt.

    Probes call this on their failure paths instead of returning extra values,
    so their public signatures (asserted by tests) stay unchanged.
    """
    detail = getattr(_ctx, "detail", None)
    if detail is None:
        detail = _ctx.detail = {}
    for key, value in fields.items():
        if value is not None:
            detail[key] = value


def take_probe_context() -> dict:
    """Return and clear the current attempt's detail dict."""
    detail = dict(getattr(_ctx, "detail", {}) or {})
    _ctx.detail = {}
    return detail


def classify_curl_rc(rc: int | None) -> str:
    """Map a curl exit code to an error class ('' when rc is 0/None)."""
    if not rc:
        return ""
    return _CURL_RC_CLASSES.get(int(rc), "probe_error")


def classify_exception(exc: BaseException) -> str:
    """Map an exception raised while probing to an error class."""
    import socket
    import subprocess

    if isinstance(exc, subprocess.TimeoutExpired):
        return "timeout"
    if isinstance(exc, socket.gaierror):
        return "dns"
    if isinstance(exc, ConnectionRefusedError):
        return "refused"
    if isinstance(exc, socket.timeout):
        return "timeout"
    if isinstance(exc, FileNotFoundError):
        return "probe_error"      # missing ping/curl binary
    return "probe_error"


def classify_http(code: int | None) -> str:
    """Classify a completed HTTP response by status code."""
    if code is None:
        return "no_response"
    if code >= 500:
        return "http_5xx"
    if code >= 400:
        return "http_4xx"
    return ""


# ── Sample storage ──────────────────────────────────────────────────

def record_sample(conn, *, check_name: str, service: str, check_type: str,
                  started_at: str, latency_ms: float | None, ok: bool,
                  error_class: str = "", http_code: int | None = None,
                  nbytes: int | None = None, budget_ratio: float | None = None,
                  attempt: int = 1, pool_saturation: float | None = None,
                  keep: int = MAX_SAMPLES_PER_CHECK) -> None:
    """Insert one probe sample and prune this check's oldest rows beyond ``keep``."""
    conn.execute(
        "INSERT INTO healthcheck_samples "
        "(check_name, service, check_type, started_at, latency_ms, ok, "
        " error_class, http_code, bytes, budget_ratio, attempt, pool_saturation) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            check_name, service, check_type, started_at,
            latency_ms, 1 if ok else 0, "" if ok else (error_class or "probe_error"),
            http_code, nbytes, budget_ratio, attempt, pool_saturation,
        ),
    )
    # Per-check retention. The outer check_name filter matters: without it the
    # subquery would span every check and this write would evict other checks'
    # rows (the same bug class that status_history pruning guards against).
    conn.execute(
        "DELETE FROM healthcheck_samples WHERE check_name = ? AND id NOT IN ("
        "  SELECT id FROM healthcheck_samples WHERE check_name = ? "
        "  ORDER BY id DESC LIMIT ?"
        ")",
        (check_name, check_name, keep),
    )
    # Phase 3 R1: fold this attempt into the daily per-service rollup before
    # the sample can age out of the 24h raw-sample window.
    from statuspage import rollups
    rollups.record_sample(conn, service, started_at, ok, latency_ms)


# ── Aggregation ─────────────────────────────────────────────────────

def percentile(sorted_values: list[float], q: float) -> float | None:
    """Nearest-rank percentile on an already-sorted list (q in 0..1)."""
    if not sorted_values:
        return None
    if q <= 0:
        return sorted_values[0]
    if q >= 1:
        return sorted_values[-1]
    # Nearest-rank: ceil(q*n) with 1-based rank, clamped to the list bounds.
    import math
    rank = max(1, math.ceil(q * len(sorted_values)))
    return sorted_values[min(rank, len(sorted_values)) - 1]


def utc_now_iso() -> str:
    """Current UTC time in the fixed-width format used for sample ordering."""
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _cutoff_iso(window_minutes: int) -> str:
    delta = dt.timedelta(minutes=window_minutes)
    return (dt.datetime.now(dt.timezone.utc) - delta).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def golden_signals(conn, window_minutes: int = METRICS_WINDOW_DEFAULT_MIN,
                   check_name: str | None = None) -> dict:
    """Aggregate stored samples into the four golden signals, per check.

    Returns ``{"window_minutes", "generated_at", "checks": [...]}`` where each
    entry carries latency percentiles, traffic counts, error rate + breakdown,
    and both saturation proxies. Checks with no samples in the window are
    omitted (absence is not health).
    """
    window_minutes = max(1, min(int(window_minutes), METRICS_MAX_WINDOW_MIN))
    cutoff = _cutoff_iso(window_minutes)

    params: list = [cutoff]
    where = "started_at >= ?"
    if check_name:
        where += " AND check_name = ?"
        params.append(check_name)

    rows = conn.execute(
        "SELECT check_name, service, check_type, started_at, latency_ms, ok, "
        "       error_class, http_code, bytes, budget_ratio, pool_saturation "
        f"FROM healthcheck_samples WHERE {where} ORDER BY check_name, id",
        params,
    ).fetchall()

    grouped: dict[str, list] = {}
    for r in rows:
        grouped.setdefault(r["check_name"], []).append(r)

    checks = []
    for name in sorted(grouped):
        samples = grouped[name]
        latencies = sorted([s["latency_ms"] for s in samples if s["latency_ms"] is not None])
        failures = [s for s in samples if not s["ok"]]
        classes: dict[str, int] = {}
        for s in failures:
            key = s["error_class"] or "probe_error"
            classes[key] = classes.get(key, 0) + 1

        n_total = len(samples)
        n_fail = len(failures)
        budget = [s["budget_ratio"] for s in samples if s["budget_ratio"] is not None]
        pool = [s["pool_saturation"] for s in samples if s["pool_saturation"] is not None]
        byte_vals = [s["bytes"] for s in samples if s["bytes"] is not None]

        checks.append({
            "check": name,
            "service": samples[-1]["service"],
            "type": samples[-1]["check_type"],
            "samples": n_total,
            "latency_ms": {
                "p50": percentile(latencies, 0.50),
                "p95": percentile(latencies, 0.95),
                "p99": percentile(latencies, 0.99),
                "min": latencies[0] if latencies else None,
                "max": latencies[-1] if latencies else None,
                "mean": (sum(latencies) / len(latencies)) if latencies else None,
            },
            "traffic": {
                "checks": n_total,
                "checks_per_min": round(n_total / window_minutes, 4),
                "bytes_total": sum(byte_vals) if byte_vals else 0,
            },
            "errors": {
                "count": n_fail,
                "rate_pct": round(100.0 * n_fail / n_total, 2) if n_total else 0.0,
                "by_class": dict(sorted(classes.items(), key=lambda kv: -kv[1])),
            },
            "saturation": {
                "budget_ratio_mean": round(sum(budget) / len(budget), 4) if budget else None,
                "budget_ratio_max": max(budget) if budget else None,
                "pool_saturation_mean": round(sum(pool) / len(pool), 4) if pool else None,
                "pool_saturation_max": max(pool) if pool else None,
            },
        })

    return {
        "window_minutes": window_minutes,
        "generated_at": utc_now_iso(),
        "checks": checks,
    }


# ── Prometheus exposition ───────────────────────────────────────────

def _label_value(value) -> str:
    """Escape a Prometheus label value."""
    return (str(value).replace("\\", "\\\\").replace('"', '\\"')
            .replace("\n", "\\n"))


def _labels(check: dict) -> str:
    return (f'check="{_label_value(check["check"])}",'
            f'service="{_label_value(check["service"])}",'
            f'type="{_label_value(check["type"])}"')


def prometheus_text(signals: dict) -> str:
    """Render golden_signals() output in Prometheus text exposition format."""
    lines: list[str] = []
    meta = [
        ("smp_check_latency_ms", "gauge",
         "Probe latency in milliseconds (p50/p95/p99/min/max/mean)."),
        ("smp_check_traffic_checks", "gauge",
         "Probe attempts observed in the aggregation window."),
        ("smp_check_traffic_bytes", "gauge",
         "Response bytes transferred in the aggregation window."),
        ("smp_check_errors", "gauge",
         "Failed probe attempts in the aggregation window."),
        ("smp_check_error_ratio", "gauge",
         "Fraction of probe attempts that failed in the window (0-1)."),
        ("smp_check_saturation_budget_ratio", "gauge",
         "Share of the check's timeout budget consumed by the probe (0-1)."),
        ("smp_check_saturation_pool", "gauge",
         "Fraction of the probe thread pool in use when the attempt started (0-1)."),
        ("smp_check_samples", "gauge",
         "Samples retained for this check."),
    ]
    for name, typ, help_text in meta:
        lines.append(f"# HELP {name} {help_text}")
        lines.append(f"# TYPE {name} {typ}")

    for chk in signals["checks"]:
        labels = _labels(chk)
        for q_name, key in (("0.5", "p50"), ("0.95", "p95"), ("0.99", "p99"),
                            ("min", "min"), ("max", "max"), ("mean", "mean")):
            value = chk["latency_ms"][key]
            if value is None:
                continue
            lines.append(f'smp_check_latency_ms{{{labels},quantile="{q_name}"}} {value}')
        lines.append(f'smp_check_traffic_checks{{{labels}}} {chk["traffic"]["checks"]}')
        lines.append(f'smp_check_traffic_bytes{{{labels}}} {chk["traffic"]["bytes_total"]}')
        lines.append(f'smp_check_errors{{{labels}}} {chk["errors"]["count"]}')
        ratio = (chk["errors"]["count"] / chk["samples"]) if chk["samples"] else 0.0
        lines.append(f'smp_check_error_ratio{{{labels}}} {round(ratio, 6)}')
        if chk["saturation"]["budget_ratio_mean"] is not None:
            lines.append(
                f'smp_check_saturation_budget_ratio{{{labels}}} '
                f'{chk["saturation"]["budget_ratio_mean"]}')
        if chk["saturation"]["pool_saturation_mean"] is not None:
            lines.append(
                f'smp_check_saturation_pool{{{labels}}} '
                f'{chk["saturation"]["pool_saturation_mean"]}')
        lines.append(f'smp_check_samples{{{labels}}} {chk["samples"]}')

    return "\n".join(lines) + "\n"

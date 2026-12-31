"""Per-check golden-signal metrics routes (admin JSON + Prometheus text)."""
from __future__ import annotations

from flask import Response, abort, jsonify, request

from input_filter import InputRejected, validate_int_param, validate_name
from statuspage.auth import require_admin
from statuspage.db import get_connection


# ── Per-check golden-signal metrics ─────────────────────────────────

def _metrics_window() -> int:
    """Parse the ?window=<minutes> parameter (upper bound applied in metrics)."""
    from constants import METRICS_WINDOW_DEFAULT_MIN

    raw = str(request.args.get("window", "")).strip()
    if not raw:
        return METRICS_WINDOW_DEFAULT_MIN
    window = validate_int_param(raw, "window")
    if window < 1:
        raise InputRejected("window must be at least 1 minute", "window")
    return window


@require_admin()
def api_metrics():
    """Per-check SRE golden signals as JSON (latency, traffic, errors, saturation).

    Admin-only: check names and service targets are internal topology, which
    the public /api/healthchecks view already redacts. ``window`` is minutes
    (default 60, capped in metrics.golden_signals); ``check`` narrows to one.
    """
    from statuspage.metrics import golden_signals

    window = _metrics_window()
    raw_check = request.args.get("check", "")
    check_name = validate_name(raw_check, "check") if str(raw_check).strip() else None

    return jsonify(golden_signals(get_connection(), window_minutes=window,
                                  check_name=check_name))


def metrics_prometheus():
    """Prometheus text exposition of the golden signals.

    Scrapers cannot carry an admin session + CSRF token, so this endpoint is
    gated by a static bearer token in ``STATUS_METRICS_TOKEN`` and is disabled
    (404, not 403) when that variable is unset — it stays invisible unless the
    operator opts in. Token comparison is timing-safe.
    """
    import hmac
    import os

    from statuspage.metrics import golden_signals, prometheus_text

    expected = (os.environ.get("STATUS_METRICS_TOKEN") or "").strip()
    if not expected:
        abort(404)

    sent = request.headers.get("Authorization", "") or ""
    if sent.lower().startswith("bearer "):
        sent = sent[7:].strip()
    if not hmac.compare_digest(sent, expected):
        abort(403)

    body = prometheus_text(golden_signals(get_connection(),
                                          window_minutes=_metrics_window()))
    return Response(body, mimetype="text/plain; version=0.0.4; charset=utf-8")

def register(app):
    app.add_url_rule("/api/metrics", "api_metrics", api_metrics)
    app.add_url_rule("/metrics", "metrics_prometheus", metrics_prometheus)

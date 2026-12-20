#!/usr/bin/env python3
"""Tests for per-check SRE golden-signal metrics.

Covers:
  schema          — healthcheck_samples table + index creation, idempotent
  classification  — curl exit codes, HTTP statuses, exceptions -> error classes
  percentile      — nearest-rank math, including edges
  retention       — per-check pruning (a chatty check must not evict others)
  aggregation     — latency/traffic/errors/saturation over a window
  prometheus      — text exposition format and label escaping
  routes          — /api/metrics auth + validation, /metrics token gating
  probe wiring    — a real curl probe produces a sample with real latency

Uses the shared A fixture (temp config + DB) from conftest.py.
"""

import os
import socket
import sqlite3
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

import healthcheck as _hc
import statuspage.config as _cfg
import statuspage.db as _dbmod
import statuspage.metrics as M
from statuspage.metrics import (
    classify_curl_rc,
    classify_exception,
    classify_http,
    golden_signals,
    percentile,
    prometheus_text,
)


def _mem_db():
    """Fresh in-memory DB carrying only the metrics schema."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    _dbmod.create_metrics_table(conn)
    return conn


def _add(conn, name="api", lat=10.0, ok=True, cls="", bytes_=100,
         budget=0.1, pool=0.25, service="API", ctype="curl", when=None):
    M.record_sample(
        conn, check_name=name, service=service, check_type=ctype,
        started_at=when or M.utc_now_iso(), latency_ms=lat, ok=ok,
        error_class=cls, http_code=(200 if ok else 503), nbytes=bytes_,
        budget_ratio=budget, pool_saturation=pool,
    )


# ─── Schema ────────────────────────────────────────────────────────

class TestSchema:

    def test_table_created(self):
        conn = _mem_db()
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(healthcheck_samples)")}
        assert {"check_name", "service", "check_type", "started_at", "latency_ms",
                "ok", "error_class", "http_code", "bytes", "budget_ratio",
                "attempt", "pool_saturation"} <= cols

    def test_columns_cover_four_golden_signals(self):
        """Guard the mapping: each signal has a column to land in."""
        conn = _mem_db()
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(healthcheck_samples)")}
        assert "latency_ms" in cols                 # latency
        assert {"started_at", "bytes"} <= cols      # traffic
        assert {"ok", "error_class", "http_code"} <= cols   # errors
        assert {"budget_ratio", "pool_saturation"} <= cols  # saturation

    def test_index_created(self):
        conn = _mem_db()
        names = {r["name"] for r in conn.execute("PRAGMA index_list(healthcheck_samples)")}
        assert "idx_hc_samples_check_time" in names

    def test_create_is_idempotent(self):
        conn = _mem_db()
        _dbmod.create_metrics_table(conn)   # second call must not raise
        assert conn.execute("SELECT COUNT(*) FROM healthcheck_samples").fetchone()[0] == 0


# ─── Error classification ─────────────────────────────────────────

class TestClassification:

    @pytest.mark.parametrize("rc,expected", [
        (0, ""), (None, ""),
        (6, "dns"), (7, "refused"), (28, "timeout"),
        (35, "tls"), (51, "tls"), (60, "tls"),
        (52, "no_response"), (56, "no_response"),
        (2, "probe_error"), (99, "probe_error"),
    ])
    def test_curl_exit_codes(self, rc, expected):
        assert classify_curl_rc(rc) == expected

    @pytest.mark.parametrize("code,expected", [
        (500, "http_5xx"), (503, "http_5xx"),
        (404, "http_4xx"), (401, "http_4xx"),
        (200, ""), (301, ""),
        (None, "no_response"),
    ])
    def test_http_status(self, code, expected):
        assert classify_http(code) == expected

    def test_exceptions(self):
        assert classify_exception(socket.gaierror()) == "dns"
        assert classify_exception(ConnectionRefusedError()) == "refused"
        assert classify_exception(socket.timeout()) == "timeout"
        assert classify_exception(subprocess.TimeoutExpired(cmd="curl", timeout=1)) == "timeout"
        assert classify_exception(FileNotFoundError()) == "probe_error"
        assert classify_exception(ValueError()) == "probe_error"

    def test_context_is_per_thread_and_clearable(self):
        """The probe context must not leak between attempts."""
        M.reset_probe_context()
        M.note_probe(error_class="timeout", http_code=504)
        first = M.take_probe_context()
        assert first == {"error_class": "timeout", "http_code": 504}
        assert M.take_probe_context() == {}          # consumed

        seen = {}

        def other_thread():
            M.reset_probe_context()
            seen["detail"] = M.take_probe_context()

        t = threading.Thread(target=other_thread)
        t.start()
        t.join()
        assert seen["detail"] == {}                  # no bleed across threads

    def test_note_probe_ignores_none(self):
        M.reset_probe_context()
        M.note_probe(error_class="dns", http_code=None)
        assert M.take_probe_context() == {"error_class": "dns"}


# ─── Percentiles ──────────────────────────────────────────────────

class TestPercentile:

    def test_empty(self):
        assert percentile([], 0.95) is None

    def test_single(self):
        assert percentile([42.0], 0.5) == 42.0
        assert percentile([42.0], 0.99) == 42.0

    def test_nearest_rank(self):
        vals = [float(i) for i in range(1, 101)]     # 1..100
        assert percentile(vals, 0.50) == 50.0
        assert percentile(vals, 0.95) == 95.0
        assert percentile(vals, 0.99) == 99.0

    def test_edges(self):
        vals = [1.0, 2.0, 3.0]
        assert percentile(vals, 0.0) == 1.0
        assert percentile(vals, 1.0) == 3.0
        assert percentile(vals, -1) == 1.0

    def test_small_sample_stays_in_bounds(self):
        """p99 of 5 samples must return max, never index past the list."""
        vals = [1.0, 2.0, 3.0, 4.0, 5.0]
        assert percentile(vals, 0.99) == 5.0


# ─── Storage + retention ──────────────────────────────────────────

class TestRecordAndRetention:

    def test_sample_roundtrip(self):
        conn = _mem_db()
        _add(conn, lat=12.5, bytes_=321, budget=0.05)
        row = conn.execute("SELECT * FROM healthcheck_samples").fetchone()
        assert row["check_name"] == "api"
        assert row["latency_ms"] == 12.5
        assert row["ok"] == 1
        assert row["error_class"] == ""
        assert row["bytes"] == 321
        assert row["budget_ratio"] == 0.05

    def test_failure_gets_error_class(self):
        conn = _mem_db()
        _add(conn, ok=False, cls="timeout")
        row = conn.execute("SELECT * FROM healthcheck_samples").fetchone()
        assert row["ok"] == 0
        assert row["error_class"] == "timeout"

    def test_failure_without_class_defaults(self):
        """An unclassified failure must never be stored as 'ok' with blank cause."""
        conn = _mem_db()
        _add(conn, ok=False, cls="")
        row = conn.execute("SELECT * FROM healthcheck_samples").fetchone()
        assert row["ok"] == 0
        assert row["error_class"] == "probe_error"

    def test_prune_keeps_newest(self):
        conn = _mem_db()
        for i in range(10):
            _add(conn, lat=float(i), when=M.utc_now_iso())
        M.record_sample(conn, check_name="api", service="API", check_type="curl",
                        started_at=M.utc_now_iso(), latency_ms=999.0, ok=True, keep=5)
        rows = conn.execute(
            "SELECT latency_ms FROM healthcheck_samples ORDER BY id").fetchall()
        assert len(rows) == 5
        assert rows[-1]["latency_ms"] == 999.0        # newest survives

    def test_prune_is_per_check(self):
        """Regression guard: pruning one check must not evict another's rows.

        This is the same bug class that status_history's item_id filter fixes —
        a global NOT IN subquery would wipe every other check's samples.
        """
        conn = _mem_db()
        for i in range(4):
            _add(conn, name="noisy", lat=float(i))
        for i in range(4):
            _add(conn, name="quiet", lat=float(i))
        # Prune "noisy" down to 1 sample.
        M.record_sample(conn, check_name="noisy", service="S", check_type="curl",
                        started_at=M.utc_now_iso(), latency_ms=1.0, ok=True, keep=1)
        counts = {r["check_name"]: r["n"] for r in conn.execute(
            "SELECT check_name, COUNT(*) AS n FROM healthcheck_samples GROUP BY check_name")}
        assert counts["noisy"] == 1
        assert counts["quiet"] == 4                  # untouched


# ─── Aggregation ──────────────────────────────────────────────────

class TestGoldenSignals:

    def _five(self):
        conn = _mem_db()
        for lat in (10.0, 20.0, 30.0, 40.0, 100.0):
            _add(conn, lat=lat, bytes_=100)
        return conn

    def test_latency_percentiles(self):
        sig = golden_signals(self._five(), window_minutes=60)
        lat = sig["checks"][0]["latency_ms"]
        assert lat["p50"] == 30.0
        assert lat["p95"] == 100.0
        assert lat["min"] == 10.0
        assert lat["max"] == 100.0
        assert lat["mean"] == 40.0

    def test_traffic(self):
        sig = golden_signals(self._five(), window_minutes=60)
        tr = sig["checks"][0]["traffic"]
        assert tr["checks"] == 5
        assert tr["bytes_total"] == 500
        assert tr["checks_per_min"] == pytest.approx(5 / 60, rel=1e-3)

    def test_errors_and_rate(self):
        conn = self._five()
        _add(conn, lat=5.0, ok=False, cls="timeout")
        sig = golden_signals(conn, window_minutes=60)
        err = sig["checks"][0]["errors"]
        assert err["count"] == 1
        assert err["rate_pct"] == pytest.approx(100 / 6, rel=1e-3)
        assert err["by_class"] == {"timeout": 1}

    def test_window_excludes_old_samples(self):
        conn = _mem_db()
        _add(conn, lat=10.0, when="2020-01-01T00:00:00.000000Z")   # ancient
        _add(conn, lat=20.0)                                        # now
        sig = golden_signals(conn, window_minutes=60)
        assert sig["checks"][0]["samples"] == 1
        assert sig["checks"][0]["latency_ms"]["p50"] == 20.0

    def test_window_is_capped(self):
        sig = golden_signals(_mem_db(), window_minutes=10 ** 9)
        from constants import METRICS_MAX_WINDOW_MIN
        assert sig["window_minutes"] == METRICS_MAX_WINDOW_MIN

    def test_window_minimum(self):
        sig = golden_signals(_mem_db(), window_minutes=0)
        assert sig["window_minutes"] == 1

    def test_check_filter(self):
        conn = _mem_db()
        _add(conn, name="api")
        _add(conn, name="db")
        sig = golden_signals(conn, window_minutes=60, check_name="db")
        assert [c["check"] for c in sig["checks"]] == ["db"]

    def test_saturation_reported(self):
        sig = golden_signals(self._five(), window_minutes=60)
        sat = sig["checks"][0]["saturation"]
        assert sat["budget_ratio_mean"] == pytest.approx(0.1, rel=1e-6)
        assert sat["budget_ratio_max"] == pytest.approx(0.1, rel=1e-6)
        assert sat["pool_saturation_mean"] == pytest.approx(0.25, rel=1e-6)

    def test_empty_db_yields_no_checks(self):
        """Absence of samples is not health: no fabricated zero rows."""
        sig = golden_signals(_mem_db(), window_minutes=60)
        assert sig["checks"] == []
        assert sig["window_minutes"] == 60

    def test_checks_sorted_by_name(self):
        conn = _mem_db()
        for name in ("zeta", "alpha", "mid"):
            _add(conn, name=name)
        sig = golden_signals(conn, window_minutes=60)
        assert [c["check"] for c in sig["checks"]] == ["alpha", "mid", "zeta"]


# ─── Prometheus exposition ────────────────────────────────────────

class TestPrometheus:

    def test_format_and_metadata(self):
        conn = _mem_db()
        _add(conn, lat=12.5)
        text = prometheus_text(golden_signals(conn, window_minutes=60))
        assert "# TYPE smp_check_latency_ms gauge" in text
        assert "# HELP smp_check_latency_ms" in text

    def test_sample_lines_carry_labels(self):
        conn = _mem_db()
        _add(conn, lat=12.5)
        text = prometheus_text(golden_signals(conn, window_minutes=60))
        assert 'smp_check_latency_ms{check="api",service="API",type="curl",quantile="0.5"} 12.5' in text
        assert 'smp_check_traffic_checks{check="api",service="API",type="curl"} 1' in text
        assert 'smp_check_errors{check="api",service="API",type="curl"} 0' in text

    def test_quantiles_rendered(self):
        conn = _mem_db()
        for lat in (10.0, 20.0, 30.0):
            _add(conn, lat=lat)
        text = prometheus_text(golden_signals(conn, window_minutes=60))
        for q in ("0.5", "0.95", "0.99", "min", "max", "mean"):
            assert f'quantile="{q}"' in text

    def test_label_escaping(self):
        conn = _mem_db()
        _add(conn, name='we"ird\\name', service="svc")
        text = prometheus_text(golden_signals(conn, window_minutes=60))
        assert 'check="we\\"ird\\\\name"' in text

    def test_trailing_newline(self):
        text = prometheus_text(golden_signals(_mem_db(), window_minutes=60))
        assert text.endswith("\n")


# ─── Routes ───────────────────────────────────────────────────────

class TestMetricsRoute:

    def test_requires_admin(self, client):
        assert client.get("/api/metrics").status_code == 403

    def test_returns_json_for_admin(self, admin):
        r = admin.get("/api/metrics")
        assert r.status_code == 200
        body = r.get_json()
        assert set(body) == {"window_minutes", "generated_at", "checks"}
        assert isinstance(body["checks"], list)

    def test_default_window(self, admin):
        assert admin.get("/api/metrics").get_json()["window_minutes"] == 60

    def test_custom_window(self, admin):
        assert admin.get("/api/metrics?window=5").get_json()["window_minutes"] == 5

    @pytest.mark.parametrize("bad", ["abc", "-5", "1.5", ""])
    def test_bad_window_rejected(self, admin, bad):
        r = admin.get(f"/api/metrics?window={bad}")
        assert r.status_code in (200, 400)      # '' falls back to default
        if bad:
            assert r.status_code == 400

    def test_zero_window_rejected(self, admin):
        assert admin.get("/api/metrics?window=0").status_code == 400

    def test_check_filter_route(self, admin):
        r = admin.get("/api/metrics?check=nope")
        assert r.status_code == 200
        assert r.get_json()["checks"] == []


class TestPrometheusRoute:

    def test_404_when_token_unset(self, client, monkeypatch):
        monkeypatch.delenv("STATUS_METRICS_TOKEN", raising=False)
        assert client.get("/metrics").status_code == 404

    def test_403_without_bearer(self, client, monkeypatch):
        monkeypatch.setenv("STATUS_METRICS_TOKEN", "s3cret")
        assert client.get("/metrics").status_code == 403

    def test_403_with_wrong_token(self, client, monkeypatch):
        monkeypatch.setenv("STATUS_METRICS_TOKEN", "s3cret")
        r = client.get("/metrics", headers={"Authorization": "Bearer nope"})
        assert r.status_code == 403

    def test_200_with_token(self, client, monkeypatch):
        monkeypatch.setenv("STATUS_METRICS_TOKEN", "s3cret")
        r = client.get("/metrics", headers={"Authorization": "Bearer s3cret"})
        assert r.status_code == 200
        assert "text/plain" in r.headers["Content-Type"]
        assert "# TYPE smp_check_latency_ms gauge" in r.get_data(as_text=True)

    def test_no_csrf_needed_for_scrape(self, client, monkeypatch):
        """GET with a valid token must not demand CSRF — scrapers have no session."""
        monkeypatch.setenv("STATUS_METRICS_TOKEN", "s3cret")
        r = client.get("/metrics", headers={"Authorization": "Bearer s3cret"})
        assert r.status_code == 200
        assert "X-Auth-Error" not in r.headers


# ─── Probe wiring ─────────────────────────────────────────────────

class _OkHandler(BaseHTTPRequestHandler):
    body = b"OK-HEALTHY"

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(self.body)))
        self.end_headers()
        self.wfile.write(self.body)

    def log_message(self, format, *args):      # noqa: A002 - stdlib signature
        pass


@pytest.fixture()
def http_ok():
    server = HTTPServer(("127.0.0.1", 0), _OkHandler)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{server.server_address[1]}/health"
    server.shutdown()


class TestProbeWiring:

    def test_successful_probe_records_real_latency(self, A, http_ok):
        res = _hc._probe_result("api", {
            "type": "curl", "url": http_ok, "timeout": 5,
            "healthy_codes": {200}, "failure_keyword": "", "degraded_keyword": "",
        })
        s = res["sample"]
        assert s["ok"] is True
        assert s["latency_ms"] > 0
        assert s["latency_ms"] < 5000
        assert s["error_class"] == ""
        assert s["http_code"] == 200
        assert s["nbytes"] == len(_OkHandler.body)
        assert s["check_type"] == "curl"
        assert 0 < s["budget_ratio"] <= 1.0

    def test_refused_probe_classified(self, A):
        res = _hc._probe_result("api", {
            "type": "curl", "url": "http://127.0.0.1:9/health", "timeout": 2,
            "healthy_codes": {200}, "failure_keyword": "", "degraded_keyword": "",
        })
        s = res["sample"]
        assert s["ok"] is False
        assert s["error_class"] in ("refused", "no_response", "probe_error")

    def test_tcp_probe_sample(self, A):
        """A closed port yields a classified TCP failure sample."""
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        res = _hc._probe_result("db", {"type": "tcp", "host": "127.0.0.1",
                                      "port": port, "timeout": 1})
        assert res["sample"]["ok"] is False
        assert res["sample"]["error_class"] == "refused"

    def test_samples_persisted_to_db(self, A):
        """_persist_samples writes through to the configured DB with pool saturation."""
        results = [{
            "name": "api", "svc_name": "API Service", "is_healthy": True,
            "check_info": "code=200", "immediate_status": None,
            "sample": {"check_type": "curl", "started_at": M.utc_now_iso(),
                       "latency_ms": 12.5, "ok": True, "error_class": "",
                       "http_code": 200, "nbytes": 42, "budget_ratio": 0.02},
        }]
        _hc._persist_samples(results, concurrency=2)

        conn = sqlite3.connect(str(_cfg.get_db_path()))
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute(
                "SELECT * FROM healthcheck_samples WHERE check_name='api' "
                "ORDER BY id DESC LIMIT 1").fetchone()
        finally:
            conn.close()
        assert row is not None
        assert row["service"] == "API Service"
        assert row["latency_ms"] == 12.5
        assert row["bytes"] == 42
        # 2 probes against a pool of 8 -> 0.25 saturation
        assert row["pool_saturation"] == 0.25

    def test_persist_failure_does_not_raise(self, A, monkeypatch):
        """Metrics must never cost a status flip: a broken DB write only logs."""
        def boom(*a, **k):
            raise RuntimeError("db gone")

        monkeypatch.setattr(_hc.metrics_mod, "record_sample", boom)
        _hc._persist_samples([{"name": "api", "svc_name": "S", "sample": {}}], 1)

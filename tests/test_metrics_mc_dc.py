"""MC/DC structural tests for per-check golden-signal metrics.

Proves condition independence for the boolean expressions that decide what an
error is classified as, which samples enter an aggregation, and whether the
Prometheus endpoint answers at all.

Decisions covered:
  D_mx1  _probe_result error classification chain (ok / detail / HTTP / fallback)
  D_mx2  percentile() boundary gate
  D_mx3  golden_signals() window + check filters
  D_mx4  /metrics token gate (configured / matches)
  D_mx5  /api/metrics window parsing gate
"""

import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

import healthcheck as _hc
import statuspage.db as _dbmod
import statuspage.metrics as M


def _mem_db():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    _dbmod.create_metrics_table(conn)
    return conn


def _add(conn, name="api", lat=10.0, ok=True, cls="", when=None, bytes_=10):
    M.record_sample(conn, check_name=name, service="S", check_type="curl",
                    started_at=when or M.utc_now_iso(), latency_ms=lat, ok=ok,
                    error_class=cls, nbytes=bytes_)


class _StatusHandler(BaseHTTPRequestHandler):
    """Echoes a configurable status code so http_5xx classification is real."""

    status = 500
    body = b"boom"

    def do_GET(self):
        self.send_response(_StatusHandler.status)
        self.send_header("Content-Length", str(len(_StatusHandler.body)))
        self.end_headers()
        self.wfile.write(_StatusHandler.body)

    def log_message(self, format, *args):      # noqa: A002
        pass


@pytest.fixture()
def status_server():
    server = HTTPServer(("127.0.0.1", 0), _StatusHandler)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{server.server_address[1]}/health"
    server.shutdown()


# D_mx1: _probe_result() error-class chain
#   if ok:                                     error_class = ""
#   else: error_class = detail.error_class
#                       or (classify_http(http_code) if http_code is not None else "")
#                       or "probe_error"
#   C0 = probe succeeded            (T => no error class at all)
#   C1 = probe noted a precise cause (T => that cause wins over the HTTP code)
#   C2 = an HTTP code exists         (T => 4xx/5xx class)
#   (both F => the "probe_error" fallback must fire)
#   Note: the http_code guard is load-bearing. Without it classify_http(None)
#   returns "no_response" (truthy), which both made the fallback unreachable
#   and mislabelled failed ping/tcp probes as response problems.
class Test_Dmx1_ErrorClassChain:

    def test_C0_success__empty_class(self, A, status_server):
        """C0=T (200 + healthy_codes) -> no error class recorded."""
        _StatusHandler.status = 200
        res = _hc._probe_result("api", {
            "type": "curl", "url": status_server, "timeout": 5,
            "healthy_codes": {200}, "failure_keyword": "", "degraded_keyword": ""})
        assert res["sample"]["ok"] is True
        assert res["sample"]["error_class"] == ""

    def test_C1_precise_cause_wins(self, A):
        """C1=T (connection refused) -> 'refused', not an HTTP class."""
        res = _hc._probe_result("api", {
            "type": "curl", "url": "http://127.0.0.1:9/x", "timeout": 2,
            "healthy_codes": {200}, "failure_keyword": "", "degraded_keyword": ""})
        assert res["sample"]["ok"] is False
        assert res["sample"]["error_class"] == "refused"

    def test_C2_http_status_used_when_no_cause(self, A, status_server):
        """C1=F, C2=T (clean 500 response) -> 'http_5xx'."""
        _StatusHandler.status = 500
        res = _hc._probe_result("api", {
            "type": "curl", "url": status_server, "timeout": 5,
            "healthy_codes": {200}, "failure_keyword": "", "degraded_keyword": ""})
        assert res["sample"]["error_class"] == "http_5xx"

    def test_C1_C2_false__fallback(self, A, monkeypatch):
        """C1=F and C2=F (ping-style failure, no cause, no HTTP) -> 'probe_error'."""
        monkeypatch.setattr(_hc, "_run_ping_check", lambda *a, **k: False)
        res = _hc._probe_result("host", {"type": "ping", "host": "example.com",
                                        "timeout": 1})
        assert res["sample"]["ok"] is False
        assert res["sample"]["error_class"] == "probe_error"


# D_mx2: percentile() boundary gate
#   C1 = values non-empty   (F => None)
#   C2 = q <= 0             (T => first element, no rank math)
#   C3 = q >= 1             (T => last element, no rank math)
#   Otherwise nearest-rank with the rank clamped to len(values).
class Test_Dmx2_PercentileGate:

    def test_C1_empty__none(self):
        """C1=F -> None (no value can be reported)."""
        assert M.percentile([], 0.5) is None

    def test_C2_low_q__min(self):
        """C2=T -> min, independent of the rank computation."""
        assert M.percentile([1.0, 2.0, 3.0], 0.0) == 1.0
        assert M.percentile([1.0, 2.0, 3.0], -0.5) == 1.0

    def test_C3_high_q__max(self):
        """C3=T -> max, independent of the rank computation."""
        assert M.percentile([1.0, 2.0, 3.0], 1.0) == 3.0
        assert M.percentile([1.0, 2.0, 3.0], 2.0) == 3.0

    def test_baseline_mid_q__nearest_rank(self):
        """C1=T, C2=F, C3=F -> nearest-rank over the sorted list."""
        vals = [float(i) for i in range(1, 101)]
        assert M.percentile(vals, 0.5) == 50.0
        assert M.percentile(vals, 0.95) == 95.0

    def test_rank_clamped_for_small_samples(self):
        """q just below 1 on a tiny list must not index past the end."""
        assert M.percentile([5.0, 9.0], 0.999) == 9.0


# D_mx3: golden_signals() selection gate
#   WHERE started_at >= cutoff                  (C1: inside the window)
#   AND check_name = ? (only when provided)     (C2: check filter applied)
#   Each condition independently changes which rows reach the aggregation.
class Test_Dmx3_SelectionGate:

    def test_baseline_in_window_no_filter__aggregated(self):
        """C1=T, C2=F -> the sample is aggregated."""
        conn = _mem_db()
        _add(conn, lat=10.0)
        assert golden_len(conn) == 1

    def test_C1_outside_window__excluded(self):
        """C1=F (old timestamp) -> sample excluded even without a filter."""
        conn = _mem_db()
        _add(conn, lat=10.0, when="2020-01-01T00:00:00.000000Z")
        assert golden_len(conn) == 0

    def test_C2_filter_matching__included(self):
        """C2=T with a matching name -> included."""
        conn = _mem_db()
        _add(conn, name="api")
        assert golden_len(conn, check="api") == 1

    def test_C2_filter_non_matching__excluded(self):
        """C2=T with a non-matching name -> excluded although in window."""
        conn = _mem_db()
        _add(conn, name="api")
        assert golden_len(conn, check="db") == 0


def golden_len(conn, check=None) -> int:
    sig = M.golden_signals(conn, window_minutes=60, check_name=check)
    return sum(c["samples"] for c in sig["checks"])


# D_mx4: /metrics token gate
#   C1 = STATUS_METRICS_TOKEN configured   (F => 404, endpoint invisible)
#   C2 = bearer token matches              (F => 403)
#   Both must hold before any metric text is produced.
class Test_Dmx4_TokenGate:

    def test_C1_unset__404(self, client, monkeypatch):
        """C1=F -> 404 (not 403): an unconfigured scrape endpoint is invisible."""
        monkeypatch.delenv("STATUS_METRICS_TOKEN", raising=False)
        assert client.get("/metrics").status_code == 404

    def test_C2_mismatch__403(self, client, monkeypatch):
        """C1=T, C2=F -> 403 with no body leak."""
        monkeypatch.setenv("STATUS_METRICS_TOKEN", "tok")
        r = client.get("/metrics", headers={"Authorization": "Bearer wrong"})
        assert r.status_code == 403

    def test_baseline_both_true__200(self, client, monkeypatch):
        """C1=T, C2=T -> exposition served."""
        monkeypatch.setenv("STATUS_METRICS_TOKEN", "tok")
        r = client.get("/metrics", headers={"Authorization": "Bearer tok"})
        assert r.status_code == 200
        assert "# TYPE smp_check_latency_ms gauge" in r.get_data(as_text=True)

    def test_C2_missing_header__403(self, client, monkeypatch):
        """C2=F when the header is absent entirely."""
        monkeypatch.setenv("STATUS_METRICS_TOKEN", "tok")
        assert client.get("/metrics").status_code == 403


# D_mx5: /api/metrics window parsing gate
#   C1 = raw param non-empty   (F => default window, no validation applied)
#   C2 = window >= 1           (F => 400)
class Test_Dmx5_WindowGate:

    def test_C1_empty__default_window(self, admin):
        """C1=F -> default window returned."""
        assert admin.get("/api/metrics").get_json()["window_minutes"] == 60

    def test_C2_zero__rejected(self, admin):
        """C2=F (0) -> 400."""
        assert admin.get("/api/metrics?window=0").status_code == 400

    def test_C2_negative__rejected(self, admin):
        """C2=F (negative) -> 400."""
        assert admin.get("/api/metrics?window=-5").status_code == 400

    def test_baseline_both_true__honored(self, admin):
        """C1=T, C2=T -> requested window used."""
        assert admin.get("/api/metrics?window=5").get_json()["window_minutes"] == 5

"""MC/DC decision classes for Phase 3 reliability rollups/sparklines."""
import datetime as dt
import sqlite3

import statuspage.rollups as rollups


def _mem():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        """CREATE TABLE daily_rollups (
            service TEXT NOT NULL, day TEXT NOT NULL,
            total INTEGER NOT NULL DEFAULT 0, ok INTEGER NOT NULL DEFAULT 0,
            latency_sum REAL NOT NULL DEFAULT 0, latency_count INTEGER NOT NULL DEFAULT 0,
            latency_max REAL NOT NULL DEFAULT 0, PRIMARY KEY (service, day))"""
    )
    conn.execute(
        """CREATE TABLE maintenance_windows (
            starts_at TEXT, ends_at TEXT, affected_services TEXT)"""
    )
    return conn


class Test_D_up1:
    """Expression (rollups.py uptime_history state classifier):

    ``if row["uptime_pct"] >= 100.0: state = "up"
       elif row["ok"] == 0: state = "down"
       else: state = "degraded"``

    C1 uptime_pct < 100 and ok == 0 -> down.
    C2 uptime_pct < 100 and ok > 0 -> degraded.
    """

    DAY = "2026-12-30"
    NOW = dt.datetime(2026, 12, 31, 12, tzinfo=dt.timezone.utc)

    def _state(self, total, ok):
        conn = _mem()
        conn.execute(
            "INSERT INTO daily_rollups (service, day, total, ok) VALUES ('S', ?, ?, ?)",
            (self.DAY, total, ok))
        hist = rollups.uptime_history(conn, "S", days=2, now=self.NOW)
        conn.close()
        return next(e for e in hist["entries"] if e["day"] == self.DAY)["state"]

    def test_baseline_uptime_100__up(self):
        assert self._state(total=4, ok=4) == "up"

    def test_C1_zero_ok_below_100__down(self):
        assert self._state(total=4, ok=0) == "down"

    def test_C2_partial_ok__degraded(self):
        assert self._state(total=4, ok=2) == "degraded"


class Test_D_spark1:
    """Expression (rollups.py sparkline_svg):

    ``if present: ... for idx, val ...: if val is None: continue``

    C1 no numeric values -> present is empty -> empty svg, no polyline.
    C2 a gap (None) is skipped -> points count equals numeric values count.
    """

    def test_baseline_all_values__polyline_with_all_points(self):
        svg = rollups.sparkline_svg(
            [{"avg_latency_ms": 10}, {"avg_latency_ms": 20},
             {"avg_latency_ms": 30}])
        assert "<polyline" in svg
        pts = svg.split('points="')[1].split('"')[0].split()
        assert len(pts) == 3

    def test_C1_no_values__empty_svg(self):
        svg = rollups.sparkline_svg(
            [{"avg_latency_ms": None}, {"state": "unknown"}])
        assert svg.startswith("<svg")
        assert "<polyline" not in svg

    def test_C2_gap_skipped__points_match_numeric_count(self):
        svg = rollups.sparkline_svg(
            [{"avg_latency_ms": 10}, {"avg_latency_ms": None},
             {"avg_latency_ms": 30}])
        assert "<polyline" in svg
        pts = svg.split('points="')[1].split('"')[0].split()
        assert len(pts) == 2

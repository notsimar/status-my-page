"""Phase 3: R1 daily rollups, R2 uptime history, R3 latency sparklines."""
import datetime as dt
import json
import sqlite3

import pytest

import app as app_obj
import statuspage.config as _cfg
import statuspage.maintenance as maintenance_mod
import statuspage.metrics as metrics_mod
import statuspage.publish as P
import statuspage.render as R
import statuspage.rollups as rollups


@pytest.fixture(autouse=True)
def clean_phase3(A):
    def _clear():
        conn = sqlite3.connect(str(_cfg.get_db_path()))
        try:
            conn.execute("DELETE FROM daily_rollups")
            conn.execute("DELETE FROM healthcheck_samples WHERE service LIKE 'R3%'")
            conn.execute("UPDATE status_items SET publish_latency = 0")
            conn.commit()
        except sqlite3.OperationalError:
            pass
        finally:
            conn.close()
    _clear()
    yield
    _clear()


def _db():
    conn = sqlite3.connect(str(_cfg.get_db_path()))
    conn.row_factory = sqlite3.Row
    return conn


def _seed_samples(conn, service, day, latencies, oks, check="R3check"):
    for i, (lat, ok) in enumerate(zip(latencies, oks)):
        conn.execute(
            "INSERT INTO healthcheck_samples (check_name, service, check_type, "
            "started_at, latency_ms, ok, error_class) VALUES (?, ?, 'curl', ?, ?, ?, '')",
            (check, service, f"{day}T12:00:{i:02d}Z", lat, 1 if ok else 0),
        )
    conn.commit()


class TestR1DailyRollups:
    def test_hand_computed_day_and_survives_sample_pruning(self):
        day = "2026-12-30"
        conn = _db()
        _seed_samples(conn, "R1Svc", day,
                      [100.0, 200.0, 300.0, 400.0, 500.0],
                      [True, True, True, True, False])
        rows = rollups.rebuild_day(conn, day)
        assert len(rows) == 1 and rows[0]["service"] == "R1Svc"

        hist = rollups.uptime_history(
            conn, "R1Svc", days=30,
            now=dt.datetime(2026, 12, 31, 12, tzinfo=dt.timezone.utc))
        entry = next(e for e in hist["entries"] if e["day"] == day)
        assert entry["state"] == "degraded"
        assert entry["uptime_pct"] == 80.0
        assert entry["avg_latency_ms"] == 300.0
        assert entry["max_latency_ms"] == 500.0
        assert entry["total"] == 5

        # Prune every raw sample; the daily rollup survives.
        conn.execute("DELETE FROM healthcheck_samples WHERE check_name = 'R3check'")
        conn.commit()
        hist2 = rollups.uptime_history(
            conn, "R1Svc", days=30,
            now=dt.datetime(2026, 12, 31, 12, tzinfo=dt.timezone.utc))
        entry2 = next(e for e in hist2["entries"] if e["day"] == day)
        assert entry2["uptime_pct"] == 80.0
        assert entry2["avg_latency_ms"] == 300.0
        conn.close()

    def test_incremental_record_sample_and_retention_prune(self):
        conn = _db()
        rollups.record_sample(conn, "R1Svc", "2026-12-31T01:00:00Z", True, 42.0)
        rollups.record_sample(conn, "R1Svc", "2026-12-31T02:00:00Z", False, 58.0)
        conn.commit()
        row = conn.execute(
            "SELECT total, ok, latency_sum, latency_count, latency_max "
            "FROM daily_rollups WHERE service='R1Svc' AND day='2026-12-31'"
        ).fetchone()
        assert (row["total"], row["ok"]) == (2, 1)
        assert row["latency_sum"] == 100.0 and row["latency_max"] == 58.0
        # Older than the 365-day retention is pruned on the next record.
        conn.execute(
            "INSERT INTO daily_rollups (service, day, total, ok) "
            "VALUES ('R1Svc', '2024-01-01', 1, 1)")
        rollups.record_sample(conn, "R1Svc", "2026-12-31T03:00:00Z", True, 10.0)
        conn.commit()
        assert conn.execute(
            "SELECT COUNT(*) FROM daily_rollups WHERE day='2024-01-01'"
        ).fetchone()[0] == 0
        conn.close()

    def test_metrics_record_sample_feeds_rollup(self):
        conn = _db()
        metrics_mod.record_sample(
            conn, check_name="R3api", service="R3Svc", check_type="curl",
            started_at="2026-12-31T05:00:00Z", latency_ms=75.0, ok=True,
            keep=1440)
        conn.commit()
        row = conn.execute(
            "SELECT total, ok, latency_sum FROM daily_rollups "
            "WHERE service='R3Svc' AND day='2026-12-31'"
        ).fetchone()
        assert row is not None and row["total"] == 1 and row["ok"] == 1
        assert row["latency_sum"] == 75.0
        conn.close()


class TestR2UptimeHistory:
    def test_unknown_days_are_unknown_not_up_and_maintenance_excluded(self):
        conn = _db()
        now = dt.datetime(2026, 12, 31, 12, tzinfo=dt.timezone.utc)
        # 2 known days: one 100% up, one 50%.
        rollups.record_sample(conn, "R2Svc", "2026-12-30T01:00:00Z", True, 100.0)
        rollups.record_sample(conn, "R2Svc", "2026-12-29T01:00:00Z", True, 100.0)
        rollups.record_sample(conn, "R2Svc", "2026-12-29T02:00:00Z", False, 100.0)
        conn.commit()
        # 7-day window has 5 unknown days (including today).
        hist = rollups.uptime_history(conn, "R2Svc", days=7, now=now)
        assert hist["known_days"] == 2
        assert hist["unknown_days"] == 5
        unknown = [e for e in hist["entries"] if e["state"] == "unknown"]
        assert len(unknown) == 5
        assert all(e["uptime_pct"] is None for e in unknown)
        # 2 ok of 3 samples = 66.67%, not inflated by missing days being "up".
        assert hist["uptime_pct"] == 66.67
        assert next(e for e in hist["entries"] if e["day"] == "2026-12-29")["state"] == "degraded"
        assert next(e for e in hist["entries"] if e["day"] == "2026-12-30")["state"] == "up"

        # A maintenance window covering 2026-12-30 excludes that day.
        maintenance_mod.create_window(
            "Patch", "planned", "2026-12-30T00:00:00Z", "2026-12-30T23:59:00Z",
            affected_services=["R2Svc"])
        hist2 = rollups.uptime_history(conn, "R2Svc", days=7, now=now)
        maint = next(e for e in hist2["entries"] if e["day"] == "2026-12-30")
        assert maint["state"] == "maintenance"
        assert maint["uptime_pct"] is None
        assert hist2["maintenance_days"] == 1
        # Only 12-29 (1 ok / 2 total = 50%) counts now.
        assert hist2["uptime_pct"] == 50.0
        conn.close()

    def test_uptime_api_admin_only_and_shapes(self, admin, A):
        anonymous = A.app.test_client()
        assert anonymous.get("/api/uptime").status_code == 403
        r = admin.get("/api/uptime")
        assert r.status_code == 200
        services = r.get_json()["services"]
        assert services
        sample = next(iter(services.values()))
        assert "uptime_30" in sample and "uptime_90" in sample
        assert len(sample["uptime_30"]["entries"]) == 30
        assert len(sample["uptime_90"]["entries"]) == 90
        assert sample["uptime_30"]["entries"][0]["state"] in (
            "up", "down", "degraded", "unknown", "maintenance")
        assert "latency_svg" in sample


class TestR3Latency:
    def test_sparkline_inline_svg_no_external_assets(self):
        svg = rollups.sparkline_svg([
            {"avg_latency_ms": 10.0}, {"avg_latency_ms": None},
            {"avg_latency_ms": 30.0}, {"avg_latency_ms": 20.0}])
        assert svg.startswith("<svg")
        assert "<polyline" in svg
        assert "points=\"" in svg
        for bad in ("src=", "href=", "<img", "url(", "<script"):
            assert bad not in svg
        empty = rollups.sparkline_svg([{"avg_latency_ms": None}])
        assert empty.startswith("<svg") and "<polyline" not in empty

    def test_publish_latency_flag_controls_published_page(self, admin, A):
        anonymous = A.app.test_client()
        items = admin.get("/api/status").get_json()
        item = items[0]

        # Seed some latency data for today.
        conn = _db()
        rollups.record_sample(conn, item["name"],
                              dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT01:00:00Z"),
                              True, 42.0)
        conn.commit()
        conn.close()

        assert anonymous.post(
            f"/api/items/{item['id']}/publish-latency",
            json={"enabled": True}).status_code == 403
        r = admin.open(f"/api/items/{item['id']}/publish-latency", method="POST",
                       json={"enabled": True},
                       headers={"X-CSRF-Token": _tok(admin)})
        assert r.status_code == 200
        assert r.get_json()["publish_latency"] is True

        with app_obj.app.test_request_context("/"):
            snap = R.build_snapshot_from_live(
                generated_at="2026-12-31 00:00:00 UTC",
                generated_iso="2026-12-31T00:00:00Z")
        row = next(i for i in snap["items"] if i["id"] == item["id"])
        assert row["publish_latency"] is True
        assert "<svg" in row["latency_svg"]
        html = R.render_static_page(snap)
        assert '<svg class="latency-sparkline"' in html
        assert "uptime-bar state-" in html

        # Opt back out: published snapshot/page carries no sparkline.
        r = admin.open(f"/api/items/{item['id']}/publish-latency", method="POST",
                       json={"enabled": False},
                       headers={"X-CSRF-Token": _tok(admin)})
        assert r.status_code == 200
        with app_obj.app.test_request_context("/"):
            snap2 = R.build_snapshot_from_live(
                generated_at="2026-12-31 00:00:00 UTC",
                generated_iso="2026-12-31T00:00:00Z")
        row2 = next(i for i in snap2["items"] if i["id"] == item["id"])
        assert row2["latency_svg"] == ""
        assert '<svg class="latency-sparkline"' not in R.render_static_page(snap2)

        bad = admin.open(f"/api/items/{item['id']}/publish-latency", method="POST",
                         json={"enabled": "yes"},
                         headers={"X-CSRF-Token": _tok(admin)})
        assert bad.status_code == 400
        missing = admin.open("/api/items/999999/publish-latency", method="POST",
                             json={"enabled": True},
                             headers={"X-CSRF-Token": _tok(admin)})
        assert missing.status_code == 404

    def test_dashboard_shows_latency_for_admin_only(self, admin, client):
        items = admin.get("/api/status").get_json()
        item = items[0]
        conn = _db()
        rollups.record_sample(conn, item["name"],
                              dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT01:00:00Z"),
                              True, 42.0)
        conn.commit()
        conn.close()
        admin_html = admin.get("/").get_data(as_text=True)
        assert "reliability" in admin_html
        assert "uptime-bars" in admin_html
        assert "latency-sparkline" in admin_html


def _tok(client):
    return client.get("/api/csrf-token").get_json()["token"]

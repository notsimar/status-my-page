"""Phase 2: C0 route split, C1 incidents, C2 maintenance, C3 templates,
C4 service groups, C5 announcement list.

Tests resolve item ids from /api/status rather than hardcoding the shared
temp DB seed (the suite shares one database; MC/DC tests delete rows).
"""
import copy
import datetime as dt
import json
import sqlite3
from pathlib import Path

import pytest

import app as app_obj
import statuspage.announcements as ann_mod
import statuspage.config as _cfg
import statuspage.incidents as incidents_mod
import statuspage.maintenance as maintenance_mod
import statuspage.notify as notify_mod
import statuspage.publish as P
import statuspage.render as R
import statuspage.update_templates as templates_mod

REPO = Path(__file__).resolve().parent.parent


def _tok(client):
    return client.get("/api/csrf-token").get_json()["token"]


def _post(admin, method, url, body=None):
    kwargs = {"headers": {"X-CSRF-Token": _tok(admin)}}
    if body is not None:
        kwargs["json"] = body
    return admin.open(url, method=method, **kwargs)


def _first_item_id(client):
    status = client.get("/api/status")
    assert status.status_code == 200
    rows = status.get_json()
    if not rows:
        pytest.skip("no status items in shared test DB")
    return rows[0]["id"], rows[0]["name"]


def _clear_phase2_tables():
    conn = sqlite3.connect(str(_cfg.get_db_path()))
    try:
        for table in ("incident_updates", "incidents", "maintenance_windows",
                      "update_templates", "service_groups"):
            conn.execute(f"DELETE FROM {table}")
        conn.execute("UPDATE status_items SET group_name = ''")
        conn.execute("DELETE FROM notification_outbox WHERE channel LIKE 'announce_%'")
        conn.commit()
    except sqlite3.OperationalError:
        pass
    finally:
        conn.close()


@pytest.fixture(autouse=True)
def clean_phase2(A):
    _clear_phase2_tables()
    yield
    _clear_phase2_tables()


def _fingerprint():
    with app_obj.app.test_request_context("/"):
        snap = R.build_snapshot_from_live(
            generated_at="2026-12-31 00:00:00 UTC",
            generated_iso="2026-12-31T00:00:00Z")
    return P.content_fingerprint(snap), snap


class TestC0RouteSplit:
    def test_routes_monolith_removed_and_modules_are_small(self):
        assert not (REPO / "statuspage" / "routes.py").exists()
        modules = [p for p in sorted((REPO / "statuspage").glob("routes_*.py"))
                   if p.name != "routes_common.py"]
        assert modules
        for path in modules:
            lines = len(path.read_text().splitlines())
            assert lines <= 500, f"{path.name} is {lines} lines (>500)"
            tree = path.read_text()
            assert "def register(app)" in tree, f"{path.name} has no register(app)"

    def test_url_map_contract_and_unique_endpoints(self, A):
        rules = list(A.app.url_map.iter_rules())
        assert len(rules) == 54
        endpoints = [r.endpoint for r in rules]
        assert len(endpoints) == len(set(endpoints))


class TestC1Incidents:
    def test_open_update_resolve_with_timestamps_and_page(self, admin, client):
        _fp0, _ = _fingerprint()
        r = _post(admin, "POST", "/api/incidents", {
            "title": "API latency spike",
            "status": "investigating",
            "affected_services": "SvcA, SvcB",
            "next_update_at": "2026-12-31T12:00:00Z",
            "body": "We are looking into elevated latency.",
        })
        assert r.status_code == 200, r.get_data(as_text=True)
        inc = r.get_json()["incident"]
        assert inc["status"] == "investigating"
        assert inc["affected_services"] == ["SvcA", "SvcB"]
        assert inc["next_update_at"] == "2026-12-31T12:00:00Z"
        assert len(inc["updates"]) == 1
        assert inc["updates"][0]["created_at"]
        assert inc["updates"][0]["status"] == "investigating"
        fp1, snap1 = _fingerprint()
        assert fp1 != _fp0
        assert snap1["incidents"][0]["title"] == "API latency spike"

        r = _post(admin, "POST", f"/api/incidents/{inc['id']}/updates", {
            "status": "identified",
            "body": "Root cause found; rolling back.",
        })
        assert r.status_code == 200
        inc2 = r.get_json()["incident"]
        assert inc2["status"] == "identified"
        assert [u["status"] for u in inc2["updates"]] == ["investigating", "identified"]
        fp2, _ = _fingerprint()
        assert fp2 != fp1

        r = _post(admin, "POST", f"/api/incidents/{inc['id']}/updates", {
            "status": "monitoring", "body": "Rollback complete, watching metrics."})
        assert r.status_code == 200
        fp3, _ = _fingerprint()
        assert fp3 != fp2

        r = _post(admin, "POST", f"/api/incidents/{inc['id']}/updates", {
            "status": "resolved", "body": "Latency back to normal."})
        assert r.status_code == 200
        inc4 = r.get_json()["incident"]
        assert inc4["status"] == "resolved"
        assert inc4["resolved_at"]
        assert len(inc4["updates"]) == 4
        fp4, snap4 = _fingerprint()
        assert fp4 != fp3
        assert snap4["incidents"][0]["status"] == "resolved"

        # Recent incidents stay on the dashboard page and the static renderer.
        page = client.get("/").get_data(as_text=True)
        assert "API latency spike" in page
        assert "Latency back to normal." in page
        html = R.render_static_page(snap4)
        assert "API latency spike" in html
        assert "Latency back to normal." in html
        assert "Next update" in html

        # Public read API lists it too.
        listing = client.get("/api/incidents")
        assert listing.status_code == 200
        assert any(i["id"] == inc["id"] for i in listing.get_json()["incidents"])

        # Delete cleans up.
        assert _post(admin, "DELETE", f"/api/incidents/{inc['id']}").status_code == 200
        assert client.get(f"/api/incidents/{inc['id']}").status_code == 404

    def test_incident_validation(self, admin, client):
        assert _post(admin, "POST", "/api/incidents", {"title": ""}).status_code == 400
        assert _post(admin, "POST", "/api/incidents", {
            "title": "X", "status": "bogus"}).status_code == 400
        assert _post(admin, "POST", "/api/incidents/99999/updates",
                     {"body": "hello"}).status_code == 404
        assert client.post("/api/incidents", json={"title": "anon"}).status_code == 403


class TestC2Maintenance:
    def _window(self, admin, start, end, affected="SvcA"):
        return _post(admin, "POST", "/api/maintenance", {
            "title": "Database upgrade",
            "description": "Planned switchover",
            "starts_at": start,
            "ends_at": end,
            "affected_services": affected,
        })

    def test_upcoming_announced_active_shows_maintenance_state_and_ends(self, admin, client):
        now = dt.datetime.now(dt.timezone.utc)
        future_start = now + dt.timedelta(hours=2)
        future_end = now + dt.timedelta(hours=3)
        r = self._window(admin, future_start.isoformat(), future_end.isoformat())
        assert r.status_code == 200, r.get_data(as_text=True)
        upcoming = r.get_json()["window"]
        assert upcoming["state"] == "upcoming"
        page = client.get("/").get_data(as_text=True)
        assert "Database upgrade" in page and "upcoming" in page

        active_start = now - dt.timedelta(minutes=5)
        active_end = now + dt.timedelta(minutes=30)
        r = self._window(admin, active_start.isoformat(), active_end.isoformat(),
                         affected="SvcA")
        assert r.status_code == 200
        active = r.get_json()["window"]
        assert active["state"] == "active"

        _, snap = _fingerprint()
        assert any(w["title"] == "Database upgrade" and w["state"] == "active"
                   for w in snap["maintenance"])
        page = client.get("/").get_data(as_text=True)
        assert ">Maintenance<" in page or "Maintenance" in page
        html = R.render_static_page(snap)
        assert "Planned maintenance" in html
        assert "Database upgrade" in html

        # State is derived from the clock, so it ends itself without a timer.
        assert maintenance_mod._state(
            active["starts_at"], active["ends_at"],
            active_end + dt.timedelta(seconds=1)) == "ended"
        assert maintenance_mod.is_service_suppressed("SvcA",
            active_end + dt.timedelta(seconds=1)) is False
        assert maintenance_mod.is_service_suppressed("SvcA") is True

        # Persists across a "restart": reading from the DB returns it.
        listed = client.get("/api/maintenance").get_json()["windows"]
        assert any(w["id"] == active["id"] for w in listed)

    def test_active_maintenance_suppresses_alerts(self, admin, monkeypatch):
        now = dt.datetime.now(dt.timezone.utc)
        r = self._window(admin,
                         (now - dt.timedelta(minutes=1)).isoformat(),
                         (now + dt.timedelta(minutes=30)).isoformat(),
                         affected="SuppressedSvc")
        assert r.status_code == 200

        cfg = copy.deepcopy(notify_mod.default_config())
        cfg["webhook"].update({"enabled": True, "url": "http://127.0.0.1:9/hook"})
        monkeypatch.setattr(notify_mod, "get_config", lambda: copy.deepcopy(cfg))
        before = notify_mod.count_queued()
        notify_mod.enqueue_status_change("SuppressedSvc", "green", "red")
        assert notify_mod.count_queued() == before
        # A service not covered by the window still queues.
        notify_mod.enqueue_status_change("OtherSvc", "green", "red")
        assert notify_mod.count_queued() == before + 1

    def test_window_validation(self, admin):
        now = dt.datetime.now(dt.timezone.utc)
        assert self._window(admin, now.isoformat(),
                            (now - dt.timedelta(minutes=1)).isoformat()).status_code == 400
        assert _post(admin, "POST", "/api/maintenance", {
            "title": "X", "starts_at": "not-a-date",
            "ends_at": now.isoformat()}).status_code == 400


class TestC3Templates:
    def test_template_crud_and_selection_publishes_nothing(self, admin, client, monkeypatch):
        fp_before, _ = _fingerprint()
        queued_before = notify_mod.count_queued()
        r = _post(admin, "POST", "/api/templates", {
            "name": "Investigating",
            "body": "We are investigating the issue and will update shortly.",
        })
        assert r.status_code == 200, r.get_data(as_text=True)
        template = r.get_json()["template"]
        assert template["name"] == "Investigating"
        fp_after, _ = _fingerprint()
        assert fp_after == fp_before
        assert notify_mod.count_queued() == queued_before

        listing = client.get("/api/templates").get_json()["templates"]
        assert any(t["id"] == template["id"] for t in listing)

        r = _post(admin, "PUT", f"/api/templates/{template['id']}", {
            "body": "We have identified the cause and are applying a fix."})
        assert r.status_code == 200
        assert "identified the cause" in r.get_json()["template"]["body"]
        assert _fingerprint()[0] == fp_before

        # Selecting one fills the form client-side and issues no request.
        js = (REPO / "static" / "js" / "phase2.js").read_text()
        start = js.index("C3: selecting a template")
        end = js.index("async function refreshTemplates")
        selection = js[start:end]
        assert "incidentUpdateBody" in selection
        assert "data-body" in selection
        assert "csrfFetch" not in selection and "fetch(" not in selection

        assert _post(admin, "DELETE", f"/api/templates/{template['id']}").status_code == 200
        assert _post(admin, "POST", "/api/templates",
                     {"name": "Bad", "body": ""}).status_code == 400


class TestC4ServiceGroups:
    def test_group_sections_render_same_in_dashboard_and_page(self, admin, client):
        _id, item_name = _first_item_id(client)
        r = _post(admin, "POST", "/api/groups", {
            "name": "Platform",
            "owner": "Platform team",
            "contact_url": "https://teams.example.com/platform",
        })
        assert r.status_code == 200, r.get_data(as_text=True)
        group = r.get_json()["group"]

        # Resolve the assigned item's id dynamically.
        items = client.get("/api/groups").get_json()["items"]
        target = next(i for i in items if i["name"] == item_name)
        r = _post(admin, "POST", "/api/groups/assign", {
            "item_id": target["id"], "group_name": "Platform"})
        assert r.status_code == 200

        page = client.get("/").get_data(as_text=True)
        assert "Platform" in page
        assert "Platform team" in page
        assert "https://teams.example.com/platform" in page
        assert f'data-group="Platform"' in page

        _, snap = _fingerprint()
        platform = next(g for g in snap["groups"] if g["name"] == "Platform")
        assert platform["owner"] == "Platform team"
        assert any(i["name"] == item_name for i in platform["items"])
        html = R.render_static_page(snap)
        assert "Platform" in html
        assert "Platform team" in html
        assert "https://teams.example.com/platform" in html
        assert f'data-group="Platform"' in html

        # Renaming a group carries its items along.
        r = _post(admin, "PUT", f"/api/groups/{group['id']}", {"name": "Core"})
        assert r.status_code == 200
        items = client.get("/api/groups").get_json()["items"]
        assert next(i for i in items if i["name"] == item_name)["group_name"] == "Core"

        # Clearing the assignment removes it from sections.
        assert _post(admin, "POST", "/api/groups/assign", {
            "item_id": target["id"], "group_name": ""}).status_code == 200
        assert _post(admin, "POST", "/api/groups", {
            "name": "Bad", "contact_url": "javascript:alert(1)"}).status_code == 400


class TestC5Announcements:
    def _announce_cfg(self, monkeypatch, **overrides):
        cfg = ann_mod.default_config()
        cfg.update({
            "enabled": True,
            "page_url": "https://status.example.com/",
            "webhook_url": "http://127.0.0.1:9/announce",
            "email_recipients": [],
        })
        cfg.update(overrides)
        monkeypatch.setattr(ann_mod, "get_config", lambda: copy.deepcopy(cfg))
        return cfg

    def test_one_message_per_update_through_outbox_with_page_link(self, admin, monkeypatch):
        self._announce_cfg(monkeypatch)
        before = notify_mod.count_queued()
        r = _post(admin, "POST", "/api/incidents", {
            "title": "Checkout down", "affected_services": "SvcA",
            "body": "Opened."})
        assert r.status_code == 200
        incident = r.get_json()["incident"]
        assert notify_mod.count_queued() == before + 1
        conn = sqlite3.connect(str(_cfg.get_db_path()))
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT channel, payload FROM notification_outbox "
            "WHERE channel = 'announce_webhook' ORDER BY id DESC LIMIT 1"
        ).fetchall()
        conn.close()
        assert rows and len(rows) == 1
        payload = json.loads(rows[0]["payload"])
        assert payload["event"] == "incident_update"
        assert payload["title"] == "Checkout down"
        assert payload["page_url"] == "https://status.example.com/"

        _post(admin, "POST", f"/api/incidents/{incident['id']}/updates",
              {"status": "resolved", "body": "Fixed."})
        assert notify_mod.count_queued() == before + 2

        # Maintenance events also announce once per event.
        now = dt.datetime.now(dt.timezone.utc)
        r = _post(admin, "POST", "/api/maintenance", {
            "title": "Switchover",
            "starts_at": now.isoformat(),
            "ends_at": (now + dt.timedelta(hours=1)).isoformat(),
            "affected_services": "SvcA"})
        assert r.status_code == 200
        assert notify_mod.count_queued() == before + 3

        # The drainer delivers announce_webhook with the queued event.
        sent = []
        monkeypatch.setattr(notify_mod, "send_webhook",
                            lambda url, event, secret="": (sent.append((url, event)) or (True, "")))
        result = notify_mod.flush(limit=50)
        assert result["sent"] >= 3
        assert any(ev["event"] == "maintenance_update" for _, ev in sent)

    def test_announcement_config_api_and_validation(self, admin, A, monkeypatch):
        anonymous = A.app.test_client()
        saved = {}
        monkeypatch.setattr(ann_mod, "_save_section",
                            lambda section, data: saved.update({"section": section, "data": data}))
        r = _post(admin, "POST", "/api/announcements", {
            "enabled": True,
            "page_url": "https://status.example.com",
            "webhook_url": "https://hooks.example.com/x",
            "email_recipients": "ops@example.com, oncall@example.com",
        })
        assert r.status_code == 200, r.get_data(as_text=True)
        assert saved["section"] == "announcements"
        assert saved["data"]["enabled"] is True
        assert saved["data"]["email_recipients"] == ["ops@example.com", "oncall@example.com"]
        assert _post(admin, "POST", "/api/announcements", {
            "page_url": "javascript:alert(1)"}).status_code == 400
        assert _post(admin, "POST", "/api/announcements", {
            "email_recipients": "not-an-email"}).status_code == 400
        assert anonymous.get("/api/announcements").status_code == 403

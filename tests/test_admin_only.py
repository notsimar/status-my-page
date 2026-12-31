"""Phase 1 P7: admin-only dashboard gate and new-install defaults."""
import json
from pathlib import Path

import yaml

import statuspage.config as _cfg

REPO = Path(__file__).resolve().parent.parent


class TestAdminOnlyGate:
    def test_default_is_open(self, client, A):
        assert _cfg.admin_only() is False
        r = client.get("/")
        assert r.status_code == 200
        html = r.get_data(as_text=True)
        assert "status-list" in html and "loginForm" in html
        assert client.get("/api/status").status_code == 200

    def test_locked_anonymous_gets_only_login_page_and_assets(self, client, monkeypatch):
        monkeypatch.setattr(_cfg, "_load_settings", lambda: {"admin_only": True})
        r = client.get("/")
        assert r.status_code == 200
        html = r.get_data(as_text=True)
        assert "loginForm" in html and "login.js" in html
        assert "status-row" not in html
        assert "publishAdmin" not in html

        for path in ("/api/status", "/api/settings", "/api/history/1",
                     "/api/healthchecks", "/api/publish"):
            assert client.get(path).status_code == 401, path
        assert client.get("/static/js/login.js").status_code == 200
        # /metrics keeps its own bearer-token gate (404 when unconfigured).
        assert client.get("/metrics").status_code != 401

    def test_admin_session_bypasses_gate(self, admin, monkeypatch):
        monkeypatch.setattr(_cfg, "_load_settings", lambda: {"admin_only": True})
        r = admin.get("/")
        assert r.status_code == 200
        html = r.get_data(as_text=True)
        assert "publishAdmin" in html and "adminOnlyEnabled" in html
        assert admin.get("/api/status").status_code == 200
        assert admin.get("/api/publish").status_code == 200

    def test_login_from_locked_page_restores_dashboard(self, client, monkeypatch):
        monkeypatch.setattr(_cfg, "_load_settings", lambda: {"admin_only": True})
        assert "loginForm" in client.get("/").get_data(as_text=True)
        r = client.post("/login", json={"user": "admin", "pass": "testpass"})
        assert r.status_code == 200
        assert "publishAdmin" in client.get("/").get_data(as_text=True)


class TestAdminOnlySetting:
    def test_settings_status_includes_admin_only(self, client, A):
        body = client.get("/api/settings").get_json()
        assert body["admin_only"] is False

    def test_settings_post_accepts_admin_only(self, admin, monkeypatch):
        import statuspage.routes_admin as routes_mod
        saved = {}
        monkeypatch.setattr(routes_mod, "_save_settings",
                            lambda settings: saved.update(settings))
        tok = admin.get("/api/csrf-token").get_json()["token"]
        r = admin.post("/api/settings", data=json.dumps({"admin_only": True}),
                       content_type="application/json",
                       headers={"X-CSRF-Token": tok})
        assert r.status_code == 200
        assert r.get_json()["admin_only"] is True
        assert saved["admin_only"] is True

    def test_settings_post_rejects_non_bool_admin_only(self, admin):
        tok = admin.get("/api/csrf-token").get_json()["token"]
        r = admin.post("/api/settings", data=json.dumps({"admin_only": "yes"}),
                       content_type="application/json",
                       headers={"X-CSRF-Token": tok})
        assert r.status_code == 400


class TestNewInstallDefaults:
    def test_default_config_is_admin_only_and_loopback(self):
        cfg = yaml.safe_load((REPO / "config.yaml").read_text())
        assert cfg["settings"]["admin_only"] is True
        assert cfg["_base"]["server"]["host"] == "127.0.0.1"
        pub = cfg["publishing"]
        assert pub["enabled"] is False
        assert pub["destination"]["type"] == "directory"
        assert pub["stale_after_seconds"] > 0

    def test_install_and_start_default_to_loopback(self):
        install = (REPO / "install.sh").read_text()
        assert 'BIND_HOST="${STATUS_BIND:-127.0.0.1}"' in install
        start = (REPO / "start.sh").read_text()
        assert "--bind 127.0.0.1:8920" in start

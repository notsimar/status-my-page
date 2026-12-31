"""Phase 1 P5: publishing API (status, preview, publish now, pause)."""
import copy

import pytest

import statuspage.publish as P


@pytest.fixture
def cfg(monkeypatch):
    c = copy.deepcopy(P.DEFAULT_PUBLISHING)
    c.update({"enabled": True, "paused": False})
    c["destination"]["type"] = "directory"
    c["destination"]["directory"] = "/tmp/unused-publish-dir"
    monkeypatch.setattr(P, "get_config", lambda: copy.deepcopy(c))
    return c


def _token(client):
    return client.get("/api/csrf-token").get_json()["token"]


class TestPublishStatus:
    def test_requires_admin(self, client, cfg):
        assert client.get("/api/publish").status_code == 403

    def test_status_reports_state(self, admin, token, cfg):
        r = admin.get("/api/publish")
        assert r.status_code == 200
        body = r.get_json()
        for key in ("enabled", "paused", "configured", "destination",
                    "last_success", "last_error", "consecutive_failures",
                    "pending", "heartbeat_seconds", "stale_after_seconds"):
            assert key in body
        assert body["enabled"] is True
        assert body["destination"]["type"] == "directory"
        assert "/tmp/unused-publish-dir/index.html" in body["destination"]["target"]


class TestPreview:
    def test_requires_admin(self, client, cfg):
        assert client.get("/api/publish/preview").status_code == 403

    def test_preview_is_standalone_with_preview_csp(self, admin, cfg):
        r = admin.get("/api/publish/preview")
        assert r.status_code == 200
        assert "<h1>" in r.text and "<style>" in r.text
        csp = r.headers.get("Content-Security-Policy", "")
        assert "script-src 'unsafe-inline'" in csp
        # The normal dashboard CSP still applies to other responses.
        home = admin.get("/")
        assert "script-src 'self'" in home.headers.get("Content-Security-Policy", "")


class TestPause:
    def test_pause_persists_via_save_config(self, admin, monkeypatch, cfg):
        saved = {}

        def fake_save(data):
            norm = P.normalize_publishing(data, strict=True)
            saved.update(norm)
            return norm

        monkeypatch.setattr(P, "save_config", fake_save)
        r = admin.post("/api/publish/pause", json={"paused": True},
                       headers={"X-CSRF-Token": _token(admin)})
        assert r.status_code == 200
        assert r.get_json() == {"ok": True, "paused": True}
        assert saved["paused"] is True

    def test_pause_requires_bool_and_admin(self, client, admin, cfg):
        assert client.post("/api/publish/pause", json={"paused": True}).status_code == 403
        r = admin.post("/api/publish/pause", json={"paused": "yes"},
                       headers={"X-CSRF-Token": _token(admin)})
        assert r.status_code == 400


class TestPublishNow:
    def test_unconfigured_returns_400(self, admin, monkeypatch, cfg):
        monkeypatch.setattr(P, "is_configured", lambda *a, **k: False)
        r = admin.post("/api/publish/now", headers={"X-CSRF-Token": _token(admin)})
        assert r.status_code == 400
        assert "not configured" in r.get_json()["error"]

    def test_publish_now_calls_publisher(self, admin, monkeypatch, cfg):
        monkeypatch.setattr(P, "is_configured", lambda *a, **k: True)
        monkeypatch.setattr(P, "publish_once",
                            lambda force=False, manual=False, now=None: {
                                "published": True, "bytes": 42,
                                "destination": {"type": "directory"}})
        r = admin.post("/api/publish/now", headers={"X-CSRF-Token": _token(admin)})
        assert r.status_code == 200
        body = r.get_json()
        assert body["ok"] is True
        assert body["result"]["bytes"] == 42

    def test_publish_now_reports_failure_in_result(self, admin, monkeypatch, cfg):
        monkeypatch.setattr(P, "is_configured", lambda *a, **k: True)
        monkeypatch.setattr(P, "publish_once",
                            lambda force=False, manual=False, now=None: {
                                "published": False, "reason": "error",
                                "error": "permission denied"})
        r = admin.post("/api/publish/now", headers={"X-CSRF-Token": _token(admin)})
        assert r.status_code == 200
        assert r.get_json()["ok"] is False
        assert "permission denied" in r.get_json()["result"]["error"]

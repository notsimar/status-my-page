"""Phase 1 P3/P4/P6: publisher loop, push targets, honest page age."""
import copy
import json
import os
import sqlite3
import stat
from pathlib import Path

import pytest

import app as app_obj
import statuspage.config as _cfg
import statuspage.publish as P
import statuspage.render as R
import statuspage.services as _services

REPO = Path(__file__).resolve().parent.parent


def _snapshot(title="Acme", generated_at="2026-12-31 00:00:00 UTC",
              generated_iso="2026-12-31T00:00:00Z",
              stale_after_seconds=900, reload_seconds=60):
    return {
        "title": title,
        "items": [{"id": 1, "name": "API", "status": "green",
                   "label": "Operational", "notes": "", "show_notes": False}],
        "overall": R._overall_badge([{"status": "green"}]),
        "css": "body { color: #fff; }",
        "logo_b64": "",
        "logo_mime": "",
        "generated_at": generated_at,
        "generated_iso": generated_iso,
        "stale_after_seconds": stale_after_seconds,
        "reload_seconds": reload_seconds,
    }


def _clear_state():
    conn = sqlite3.connect(str(_cfg.get_db_path()))
    try:
        conn.execute("DELETE FROM publish_state")
        conn.commit()
    except sqlite3.OperationalError:
        pass
    finally:
        conn.close()


@pytest.fixture
def publisher(A, tmp_path, monkeypatch):
    """Enabled publisher writing to a temp directory, with stateful snapshot."""
    _clear_state()
    dest = tmp_path / "www"
    cfg = copy.deepcopy(P.DEFAULT_PUBLISHING)
    cfg.update({
        "enabled": True, "paused": False,
        "interval_seconds": 10, "debounce_seconds": 5,
        "heartbeat_seconds": 100, "retry_max_seconds": 100,
    })
    cfg["destination"]["type"] = "directory"
    cfg["destination"]["directory"] = str(dest)
    cfg["destination"]["filename"] = "index.html"

    mutable = {"title": "Acme v1"}
    alerts = []

    def fake_build(**kwargs):
        return _snapshot(
            title=mutable["title"],
            generated_at=kwargs.get("generated_at") or "2026-12-31 00:00:00 UTC",
            generated_iso=kwargs.get("generated_iso") or "2026-12-31T00:00:00Z",
            stale_after_seconds=kwargs.get("stale_after_seconds", 900),
            reload_seconds=kwargs.get("reload_seconds", 60),
        )

    monkeypatch.setattr(P, "get_config", lambda: copy.deepcopy(cfg))
    monkeypatch.setattr(R, "build_snapshot_from_live", fake_build)
    monkeypatch.setattr(P, "_send_publish_alert",
                        lambda ok, detail: alerts.append((ok, detail)))
    yield {"cfg": cfg, "dest": dest, "mutable": mutable, "alerts": alerts}
    _clear_state()


class TestPublisherLoop:
    def test_first_tick_publishes_without_debounce(self, publisher):
        r = P.maybe_publish(now=1000)
        assert r["published"] is True
        out = (publisher["dest"] / "index.html").read_text()
        assert "<h1>Acme v1</h1>" in out
        state = P.load_state()
        assert state["last_hash"] == P.content_fingerprint(_snapshot(title="Acme v1"))

    def test_no_change_does_not_push_except_heartbeat(self, publisher):
        P.maybe_publish(now=1000)
        mtime = (publisher["dest"] / "index.html").stat().st_mtime_ns
        r = P.maybe_publish(now=1010)
        assert r["published"] is False and r["reason"] == "unchanged"
        assert (publisher["dest"] / "index.html").stat().st_mtime_ns == mtime
        # Heartbeat forces a republish even with unchanged content.
        r = P.maybe_publish(now=1000 + publisher["cfg"]["heartbeat_seconds"] + 1)
        assert r["published"] is True and r["reason"] == "published"

    def test_change_is_debounced_then_published(self, publisher):
        P.maybe_publish(now=1000)
        publisher["mutable"]["title"] = "Acme v2"
        r1 = P.maybe_publish(now=1001)
        assert r1["reason"] == "debouncing"
        r2 = P.maybe_publish(now=1004)
        assert r2["reason"] == "debouncing"
        r3 = P.maybe_publish(now=1006)
        assert r3["published"] is True
        assert "<h1>Acme v2</h1>" in (publisher["dest"] / "index.html").read_text()

    def test_pending_change_survives_restart(self, publisher):
        P.maybe_publish(now=1000)
        publisher["mutable"]["title"] = "Acme v2"
        P.maybe_publish(now=1001)  # records pending in DB state
        state = P.load_state()
        assert state["pending_hash"]
        # Simulate restart: no in-memory state exists; next tick after the
        # debounce window publishes purely from persisted state.
        r = P.maybe_publish(now=1010)
        assert r["published"] is True

    def test_disabled_and_paused_skip(self, publisher, monkeypatch):
        cfg = publisher["cfg"]
        cfg["enabled"] = False
        assert P.maybe_publish(now=1000)["reason"] == "disabled"
        cfg["enabled"] = True
        cfg["paused"] = True
        assert P.maybe_publish(now=1000)["reason"] == "paused"
        assert not (publisher["dest"] / "index.html").exists()

    def test_failure_keeps_previous_page_alerts_once_then_recovery(self, publisher, monkeypatch):
        P.maybe_publish(now=1000)
        good = (publisher["dest"] / "index.html").read_text()
        real_push = P.push_html

        def boom(html, dest):
            raise P.PublishError("disk full")

        monkeypatch.setattr(P, "push_html", boom)
        r1 = P.publish_once(force=True, now=1100)
        assert r1["published"] is False and "disk full" in r1["error"]
        assert (publisher["dest"] / "index.html").read_text() == good
        assert len(publisher["alerts"]) == 1 and publisher["alerts"][0][0] is False
        # A second failure must not spam another alert.
        r2 = P.publish_once(force=True, now=1110)
        assert r2["published"] is False and r2["failures"] == 2
        assert len(publisher["alerts"]) == 1
        # Recovery pushes and sends exactly one recovery notice.
        monkeypatch.setattr(P, "push_html", real_push)
        r3 = P.publish_once(force=True, now=1120)
        assert r3["published"] is True
        assert len(publisher["alerts"]) == 2 and publisher["alerts"][1][0] is True
        assert P.load_state()["consecutive_failures"] == "0"

    def test_retry_uses_backoff(self, publisher, monkeypatch):
        P.maybe_publish(now=1000)
        monkeypatch.setattr(P, "push_html",
                            lambda html, dest: (_ for _ in ()).throw(P.PublishError("x")))
        assert P.maybe_publish(now=1100)["reason"] == "error"
        # interval 10s -> backoff after 1 failure is 10s; immediate tick skips.
        assert P.maybe_publish(now=1105)["reason"] == "backoff"

    def test_manual_publish_bypasses_pause_and_disabled(self, publisher):
        publisher["cfg"]["enabled"] = False
        publisher["cfg"]["paused"] = True
        r = P.publish_once(force=True, manual=True, now=1000)
        assert r["published"] is True


class TestDirectoryTarget:
    def test_push_replaces_file_with_0644(self, tmp_path):
        dest = tmp_path / "www"
        res = P.push_directory("<p>v1</p>", {"directory": str(dest),
                                             "filename": "index.html"})
        out = dest / "index.html"
        assert out.read_text() == "<p>v1</p>"
        assert stat.S_IMODE(out.stat().st_mode) == 0o644
        assert res["bytes"] == len("<p>v1</p>".encode())

    def test_failed_replace_leaves_previous_file_intact(self, tmp_path, monkeypatch):
        dest = tmp_path / "www"
        dest.mkdir()
        final = dest / "index.html"
        final.write_text("OLD PAGE")
        monkeypatch.setattr(P.os, "replace", lambda a, b: (_ for _ in ()).throw(OSError("boom")))
        with pytest.raises(P.PublishError):
            P.push_directory("<p>NEW</p>", {"directory": str(dest),
                                            "filename": "index.html"})
        assert final.read_text() == "OLD PAGE"
        assert [p.name for p in dest.iterdir()] == ["index.html"]  # temp cleaned

    def test_rejects_bad_filename(self, tmp_path):
        with pytest.raises(P.PublishError):
            P.push_directory("x", {"directory": str(tmp_path), "filename": "../x"})


class TestSshTarget:
    def _fake_bin(self, tmp_path):
        bindir = tmp_path / "bin"
        bindir.mkdir()
        log = tmp_path / "cmds.log"
        remote_root = tmp_path / "remote"
        remote_root.mkdir()
        rsync = bindir / "rsync"
        rsync.write_text(f"""#!/usr/bin/env bash
echo "rsync $*" >> "{log}"
if [ -n "${{FAKE_HOST_KEY_FAIL:-}}" ]; then
  echo "Host key verification failed." >&2; exit 255
fi
src="${{@: -2:1}}"; dest="${{@: -1}}"; remote_path="${{dest#*:}}"
target="{remote_root}$remote_path"
mkdir -p "$(dirname "$target")"
cp "$src" "$target"
""")
        ssh = bindir / "ssh"
        ssh.write_text(f"""#!/usr/bin/env bash
echo "ssh $*" >> "{log}"
if [ -n "${{FAKE_HOST_KEY_FAIL:-}}" ]; then
  echo "Host key verification failed." >&2; exit 255
fi
cmd="${{@: -1}}"
set -- $cmd
if [ "$1" = "mv" ]; then
  if [ -n "${{FAKE_SSH_RC:-}}" ]; then echo "mv failed" >&2; exit "$FAKE_SSH_RC"; fi
  shift 3
  mv -f -- "{remote_root}$1" "{remote_root}$2"
elif [ "$1" = "rm" ]; then
  shift 3
  rm -f -- "{remote_root}$1"
fi
""")
        rsync.chmod(0o755)
        ssh.chmod(0o755)
        return bindir, log, remote_root

    def _dest(self, tmp_path):
        key = tmp_path / "publish_key"
        key.write_text("fake-key")
        key.chmod(0o600)
        kh = tmp_path / "known_hosts"
        kh.write_text("web.example.com ssh-ed25519 AAAA\n")
        return {
            "type": "ssh", "host": "web.example.com", "user": "deploy",
            "port": 22, "path": "/www/status/index.html",
            "key_path": str(key), "known_hosts": str(kh),
            "directory": "", "filename": "index.html",
        }

    def test_rsync_then_atomic_remote_move(self, tmp_path, monkeypatch):
        bindir, log, remote_root = self._fake_bin(tmp_path)
        monkeypatch.setenv("PATH", f"{bindir}:{os.environ.get('PATH', '')}")
        dest = self._dest(tmp_path)
        res = P.push_ssh("<p>ssh</p>", dest)
        final = remote_root / "www" / "status" / "index.html"
        assert final.read_text() == "<p>ssh</p>"
        assert res["target"] == "deploy@web.example.com:/www/status/index.html"
        calls = log.read_text()
        assert "StrictHostKeyChecking=yes" in calls
        assert f"UserKnownHostsFile={dest['known_hosts']}" in calls
        assert f"-i {dest['key_path']}" in calls
        assert "IdentitiesOnly=yes" in calls
        assert not list(final.parent.glob("*.tmp-*"))

    def test_unknown_host_key_is_refused(self, tmp_path, monkeypatch):
        bindir, log, remote_root = self._fake_bin(tmp_path)
        monkeypatch.setenv("PATH", f"{bindir}:{os.environ.get('PATH', '')}")
        monkeypatch.setenv("FAKE_HOST_KEY_FAIL", "1")
        with pytest.raises(P.PublishError) as exc:
            P.push_ssh("<p>x</p>", self._dest(tmp_path))
        assert "Host key verification failed" in str(exc.value)
        assert "StrictHostKeyChecking=yes" in log.read_text()
        assert not (remote_root / "www").exists()

    def test_failed_finalise_keeps_previous_remote_page(self, tmp_path, monkeypatch):
        bindir, log, remote_root = self._fake_bin(tmp_path)
        monkeypatch.setenv("PATH", f"{bindir}:{os.environ.get('PATH', '')}")
        dest = self._dest(tmp_path)
        P.push_ssh("<p>v1</p>", dest)
        final = remote_root / "www" / "status" / "index.html"
        monkeypatch.setenv("FAKE_SSH_RC", "1")
        with pytest.raises(P.PublishError):
            P.push_ssh("<p>v2</p>", dest)
        assert final.read_text() == "<p>v1</p>"   # previous page intact
        assert not list(final.parent.glob("*.tmp-*"))  # temp cleaned via rm

    def test_missing_key_is_reported(self, tmp_path, monkeypatch):
        dest = self._dest(tmp_path)
        dest["key_path"] = str(tmp_path / "nope")
        with pytest.raises(P.PublishError) as exc:
            P.push_ssh("x", dest)
        assert "ssh key not found" in str(exc.value)

    def test_config_validation_rejects_injection(self):
        with pytest.raises(P.PublishError):
            P.normalize_publishing({"destination": {
                "type": "ssh", "host": "-oProxyCommand=evil", "user": "u",
                "path": "/www/x"}}, strict=True)
        with pytest.raises(P.PublishError):
            P.normalize_publishing({"destination": {
                "type": "ssh", "host": "h", "user": "u",
                "path": "/www/x y"}}, strict=True)
        with pytest.raises(P.PublishError):
            P.normalize_publishing({"destination": {
                "type": "directory", "directory": "/tmp", "filename": "../x"}},
                strict=True)


class TestPageAge:
    def test_rendered_page_embeds_age_metadata_and_banner(self):
        html = R.render_static_page(_snapshot(
            generated_iso="2026-12-31T04:00:00Z", stale_after_seconds=120,
            reload_seconds=30))
        assert 'data-generated-iso="2026-12-31T04:00:00Z"' in html
        assert 'data-stale-after="120"' in html
        assert 'data-reload-after="30"' in html
        assert 'id="staleBanner"' in html and "hidden" in html
        assert "may be out of date" in html
        assert "Date.now()" in html and "window.location.reload()" in html
        assert "toLocaleString" in html

    def test_snapshot_uses_publishing_age_settings(self, A, monkeypatch):
        monkeypatch.setattr(_services, "get_all_status_items", lambda *a, **k: [])
        monkeypatch.setattr(P, "get_config", lambda: {
            **copy.deepcopy(P.DEFAULT_PUBLISHING),
            "stale_after_seconds": 120, "reload_seconds": 30})
        with app_obj.app.test_request_context("/"):
            snap = R.build_snapshot_from_live()
        assert snap["stale_after_seconds"] == 120
        assert snap["reload_seconds"] == 30
        assert snap["generated_iso"].endswith("Z")

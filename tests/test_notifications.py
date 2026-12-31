#!/usr/bin/env python3
"""Tests for webhook + email (SMTP relay) notifications.

Covers:
  config          — defaults, normalization, redaction (password never leaves)
  validation      — webhook URL scheme, recipients, relay fields
  enqueue         — per-channel fan-out, disabled = no rows, same-status = no-op
  webhook send    — real HTTP POST to a local capture server, HMAC signature
  email send      — real SMTP conversation against a local fake relay
  flush           — delivery marks, retry accounting, exhaustion, disabled channel
  routes          — auth, redaction, persistence, validation errors, test send

Uses the shared A fixture (temp config + DB) from conftest.py, plus a local
HTTP capture server and a minimal SMTP server so nothing is mocked at the
transport layer.
"""

import hashlib
import hmac
import json
import os
import re
import socket
import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

import statuspage.config as _cfg
import statuspage.notify as N


# ── Local servers ─────────────────────────────────────────────────

class _CaptureHandler(BaseHTTPRequestHandler):
    received = []
    status = 200

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length)
        _CaptureHandler.received.append(
            {"body": body, "headers": dict(self.headers), "path": self.path})
        self.send_response(_CaptureHandler.status)
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, format, *args):      # noqa: A002
        pass


@pytest.fixture()
def hook_server():
    _CaptureHandler.received = []
    _CaptureHandler.status = 200
    server = HTTPServer(("127.0.0.1", 0), _CaptureHandler)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{server.server_address[1]}/hook"
    server.shutdown()


class _FakeSMTPServer(threading.Thread):
    """Minimal unauthenticated SMTP server: records DATA blocks verbatim."""

    def __init__(self):
        super().__init__(daemon=True)
        self.sock = socket.socket()
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(1)
        self.port = self.sock.getsockname()[1]
        self.messages = []
        self.saw_starttls = False

    def run(self):
        try:
            conn, _ = self.sock.accept()
        except OSError:
            return
        with conn:
            f = conn.makefile("rwb")
            f.write(b"220 fake ESMTP\r\n")
            f.flush()
            in_data = False
            buf = []
            try:
                while True:
                    line = f.readline()
                    if not line:
                        break
                    if in_data:
                        if line.strip() == b".":
                            in_data = False
                            self.messages.append(b"".join(buf))
                            f.write(b"250 queued\r\n")
                        else:
                            buf.append(line)
                        f.flush()
                        continue
                    cmd = line.strip().upper()
                    if cmd.startswith((b"EHLO", b"HELO")):
                        f.write(b"250-fake\r\n250 OK\r\n")
                    elif cmd.startswith(b"STARTTLS"):
                        self.saw_starttls = True
                        f.write(b"454 TLS not available\r\n")
                    elif cmd.startswith(b"DATA"):
                        in_data = True
                        buf = []
                        f.write(b"354 go ahead\r\n")
                    elif cmd.startswith(b"QUIT"):
                        f.write(b"221 bye\r\n")
                        f.flush()
                        break
                    else:
                        f.write(b"250 OK\r\n")
                    f.flush()
            except OSError:
                pass

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


@pytest.fixture()
def smtp_server():
    srv = _FakeSMTPServer()
    srv.start()
    yield srv
    srv.close()


# ── Helpers ───────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _isolate(A):
    """Each test starts with an empty outbox and default notifications config.

    The suite shares one temp DB and one temp config.yaml per session, so
    without this a queued row (or a saved webhook) from an earlier test would
    leak into the next one and make assertions order-dependent.
    """
    conn = sqlite3.connect(str(_cfg.get_db_path()))
    try:
        conn.execute("DELETE FROM notification_outbox")
        conn.commit()
    finally:
        conn.close()
    N.save_config(N.default_config())
    yield


def _configure(conf: dict) -> None:
    """Persist a notifications section through the real save path."""
    N.save_config(conf)


def _post(client, _token, payload, path="/api/notifications"):
    """POST as admin using a FRESH CSRF token.

    ``require_admin`` rotates the token after every successful mutation (by
    design, so a leaked token is single-use), so a test that POSTs twice must
    re-read the token from the page rather than reuse the fixture's.
    """
    html = client.get("/").get_data(as_text=True)
    m = re.search(r'<meta name="csrf-token" content="([a-f0-9]+)">', html)
    headers = {"X-CSRF-Token": m.group(1)} if m else {}
    return client.post(path, json=payload, headers=headers)


def _webhook_conf(url: str, enabled=True, secret="") -> dict:
    conf = N.default_config()
    conf["webhook"] = {"enabled": enabled, "url": url, "secret": secret}
    return conf


def _email_conf(port: int, enabled=True, recipients=None) -> dict:
    conf = N.default_config()
    conf["email"] = {
        "enabled": enabled,
        "relay": {"host": "127.0.0.1", "port": port, "security": "none",
                  "username": "", "password": "", "from_addr": "status@example.com"},
        "recipients": recipients or ["ops@example.com"],
    }
    return conf


def _rows(channel=None):
    conn = sqlite3.connect(str(_cfg.get_db_path()))
    conn.row_factory = sqlite3.Row
    try:
        q = "SELECT * FROM notification_outbox"
        args = ()
        if channel:
            q += " WHERE channel = ?"
            args = (channel,)
        return [dict(r) for r in conn.execute(q + " ORDER BY id", args)]
    finally:
        conn.close()


# ── Config ────────────────────────────────────────────────────────

class TestConfig:

    def test_defaults_when_section_absent(self, A):
        conf = N.get_config()
        assert conf["webhook"]["enabled"] is False
        assert conf["email"]["relay"]["port"] == 587
        assert conf["email"]["relay"]["security"] == "starttls"
        assert conf["email"]["recipients"] == []

    def test_reads_saved_values(self, A):
        _configure(_webhook_conf("https://example.com/hook", secret="s3cret"))
        conf = N.get_config()
        assert conf["webhook"]["url"] == "https://example.com/hook"
        assert conf["webhook"]["enabled"] is True
        assert conf["webhook"]["secret"] == "s3cret"

    def test_port_and_security_normalized(self, A):
        conf = N.default_config()
        conf["email"]["relay"].update({"port": "not-a-port", "security": "bogus"})
        _configure(conf)
        got = N.get_config()["email"]["relay"]
        assert got["port"] == 587              # invalid falls back
        assert got["security"] == "starttls"   # invalid falls back

    def test_public_config_never_leaks_password(self, A):
        conf = _email_conf(2525)
        conf["email"]["relay"]["password"] = "hunter2"
        _configure(conf)
        public = N.public_config()
        blob = json.dumps(public)
        assert "hunter2" not in blob
        assert public["email"]["relay"]["has_password"] is True

    def test_public_config_masks_webhook_path(self, A):
        _configure(_webhook_conf("https://hooks.example.com/services/T000/B000/secret"))
        public = N.public_config()
        assert "secret" not in public["webhook"]["url_masked"]
        assert public["webhook"]["url_masked"] == "https://hooks.example.com/…"

    def test_public_config_reports_secret_presence_only(self, A):
        _configure(_webhook_conf("https://example.com/h", secret="topsecret"))
        public = N.public_config()
        assert public["webhook"]["has_secret"] is True
        assert "topsecret" not in json.dumps(public)


# ── Validation ────────────────────────────────────────────────────

class TestValidation:

    @pytest.mark.parametrize("url", ["https://example.com/hook", "http://10.0.0.5:8080/h"])
    def test_valid_webhook_urls(self, url):
        assert N.normalize_webhook_url(url) == url

    def test_empty_webhook_url_allowed(self):
        assert N.normalize_webhook_url("") == ""

    @pytest.mark.parametrize("url", ["ftp://example.com/h", "file:///etc/passwd",
                                     "javascript:alert(1)", "example.com/hook"])
    def test_bad_webhook_schemes_rejected(self, url):
        with pytest.raises(N.NotifyError):
            N.normalize_webhook_url(url)

    def test_recipients_parsed_and_deduped(self):
        got = N.normalize_recipients("a@x.com, b@y.com\nA@X.com; c@z.org")
        assert got == ["a@x.com", "b@y.com", "c@z.org"]

    def test_recipients_from_list(self):
        assert N.normalize_recipients(["a@x.com", " b@y.com "]) == ["a@x.com", "b@y.com"]

    @pytest.mark.parametrize("bad", ["not-an-email", "a@b", "a@@b.com", "a b@c.com"])
    def test_bad_recipients_rejected(self, bad):
        with pytest.raises(N.NotifyError):
            N.normalize_recipients(bad)

    def test_recipient_cap(self):
        with pytest.raises(N.NotifyError):
            N.normalize_recipients(",".join(f"u{i}@x.com" for i in range(50)))

    def test_header_injection_stripped(self):
        """CRLF in an address must not survive into a mail header."""
        got = N.normalize_recipients("a@x.com")
        assert got == ["a@x.com"]
        with pytest.raises(N.NotifyError):
            N.normalize_recipients("a@x.com\r\nBcc: evil@x.com")

    def test_relay_defaults(self):
        got = N.normalize_relay({"host": "smtp.x.com", "from_addr": "s@x.com"})
        assert got["port"] == 587
        assert got["security"] == "starttls"

    @pytest.mark.parametrize("relay", [
        {"host": "h", "port": 0, "from_addr": "s@x.com"},
        {"host": "h", "port": 99999, "from_addr": "s@x.com"},
        {"host": "h", "security": "plaintext", "from_addr": "s@x.com"},
        {"host": "h", "from_addr": "not-an-email"},
        {"host": "h"},                      # host without from_addr
    ])
    def test_invalid_relay_rejected(self, relay):
        with pytest.raises(N.NotifyError):
            N.normalize_relay(relay)


# ── Enqueue ───────────────────────────────────────────────────────

class TestEnqueue:

    def test_disabled_channels_queue_nothing(self, A):
        _configure(N.default_config())
        N.enqueue_status_change("API", "green", "red")
        assert _rows() == []

    def test_webhook_channel_queued(self, A):
        _configure(_webhook_conf("http://127.0.0.1:9/hook"))
        N.enqueue_status_change("API", "green", "red")
        rows = _rows("webhook")
        assert len(rows) == 1
        payload = json.loads(rows[0]["payload"])
        assert payload["service"] == "API"
        assert payload["old_status"] == "green"
        assert payload["new_status"] == "red"
        assert payload["event"] == "status_change"

    def test_email_channel_queued(self, A):
        _configure(_email_conf(2525))
        N.enqueue_status_change("API", "green", "degraded")
        assert len(_rows("email")) == 1

    def test_both_channels_queue_separately(self, A):
        conf = _email_conf(2525)
        conf["webhook"] = {"enabled": True, "url": "http://127.0.0.1:9/h", "secret": ""}
        _configure(conf)
        N.enqueue_status_change("API", "green", "red")
        assert len(_rows("webhook")) == 1
        assert len(_rows("email")) == 1

    def test_same_status_is_noop(self, A):
        _configure(_webhook_conf("http://127.0.0.1:9/h"))
        N.enqueue_status_change("API", "green", "green")
        assert _rows() == []

    def test_queue_is_bounded(self, A, monkeypatch):
        monkeypatch.setattr(N, "NOTIFY_MAX_QUEUE", 3)
        _configure(_webhook_conf("http://127.0.0.1:9/h"))
        for _ in range(6):
            N.enqueue("webhook", N.build_event("API", "green", "red"))
        assert len(_rows()) == 3

    def test_count_and_clear(self, A):
        _configure(_webhook_conf("http://127.0.0.1:9/h"))
        N.enqueue_status_change("API", "green", "red")
        assert N.count_queued() == 1
        assert N.clear_queue() == 1
        assert N.count_queued() == 0


# ── Webhook delivery ──────────────────────────────────────────────

class TestWebhookSend:

    def test_posts_json_event(self, hook_server):
        event = N.build_event("API", "green", "red")
        ok, err = N.send_webhook(hook_server, event)
        assert ok and err == ""
        body = _CaptureHandler.received[-1]["body"]
        payload = json.loads(body)
        assert payload["service"] == "API"
        assert payload["new_label"] == "Outage"
        assert _CaptureHandler.received[-1]["headers"]["Content-Type"] == "application/json"

    def test_hmac_signature(self, hook_server):
        event = N.build_event("API", "green", "red")
        ok, _ = N.send_webhook(hook_server, event, secret="k3y")
        assert ok
        # urllib may normalize header casing, so compare case-insensitively.
        headers = {k.lower(): v for k, v in
                   _CaptureHandler.received[-1]["headers"].items()}
        body = _CaptureHandler.received[-1]["body"]
        expected = hmac.new(b"k3y", body, hashlib.sha256).hexdigest()
        assert headers.get("x-smp-signature") == f"sha256={expected}"

    def test_no_signature_without_secret(self, hook_server):
        N.send_webhook(hook_server, N.build_event("API", "green", "red"))
        headers = {k.lower() for k in _CaptureHandler.received[-1]["headers"]}
        assert "x-smp-signature" not in headers

    def test_connection_failure_reported(self):
        ok, err = N.send_webhook("http://127.0.0.1:9/none", N.build_event("A", "green", "red"))
        assert ok is False
        assert err

    def test_http_error_reported(self, hook_server):
        _CaptureHandler.status = 500
        ok, err = N.send_webhook(hook_server, N.build_event("A", "green", "red"))
        _CaptureHandler.status = 200
        assert ok is False
        assert "500" in err


# ── Email delivery ────────────────────────────────────────────────

class TestEmailSend:

    def test_delivers_through_relay(self, smtp_server):
        relay = {"host": "127.0.0.1", "port": smtp_server.port, "security": "none",
                 "username": "", "password": "", "from_addr": "status@example.com"}
        event = N.build_event("API", "green", "red")
        ok, err = N.send_email(relay, ["ops@example.com"], event)
        assert ok, err
        assert len(smtp_server.messages) == 1
        msg = smtp_server.messages[0].decode("utf-8", "replace")
        assert "Subject: [Status] API: Outage" in msg
        assert "To: ops@example.com" in msg
        assert "From: status@example.com" in msg
        assert "green -> red" in msg.replace("Operational -> Outage", "green -> red")

    def test_multiple_recipients(self, smtp_server):
        relay = {"host": "127.0.0.1", "port": smtp_server.port, "security": "none",
                 "username": "", "password": "", "from_addr": "s@x.com"}
        ok, _ = N.send_email(relay, ["a@x.com", "b@y.com"],
                             N.build_event("API", "green", "red"))
        assert ok
        assert "To: a@x.com, b@y.com" in smtp_server.messages[0].decode()

    def test_missing_host_reported(self):
        ok, err = N.send_email({"host": "", "port": 25}, ["a@x.com"],
                               N.build_event("A", "green", "red"))
        assert ok is False
        assert "host" in err

    def test_missing_recipients_reported(self):
        ok, err = N.send_email({"host": "127.0.0.1", "port": 25,
                                "from_addr": "s@x.com"}, [],
                               N.build_event("A", "green", "red"))
        assert ok is False
        assert "recipients" in err

    def test_connection_failure_reported(self):
        ok, err = N.send_email({"host": "127.0.0.1", "port": 9, "security": "none",
                                "from_addr": "s@x.com"}, ["a@x.com"],
                               N.build_event("A", "green", "red"))
        assert ok is False
        assert err

    def test_subject_is_sanitized(self, smtp_server):
        relay = {"host": "127.0.0.1", "port": smtp_server.port, "security": "none",
                 "from_addr": "s@x.com"}
        event = N.build_event("API\r\nBcc: evil@x.com", "green", "red")
        ok, _ = N.send_email(relay, ["a@x.com"], event)
        assert ok
        msg = smtp_server.messages[0].decode()
        # CRLF is stripped, so the injected text can never begin a new header
        # line (it may still appear inline in the Subject, which is harmless).
        assert "\nBcc:" not in msg and "\r\nBcc:" not in msg


# ── Flush / retry accounting ──────────────────────────────────────

class TestFlush:

    def test_successful_flush_marks_delivered(self, A, hook_server):
        _configure(_webhook_conf(hook_server))
        N.enqueue_status_change("API", "green", "red")
        result = N.flush()
        assert result["sent"] == 1
        assert result["remaining"] == 0
        assert _rows()[0]["delivered"] == 1

    def test_failed_flush_records_error_and_attempt(self, A):
        _configure(_webhook_conf("http://127.0.0.1:9/nope"))
        N.enqueue_status_change("API", "green", "red")
        result = N.flush()
        assert result["failed"] == 1
        row = _rows()[0]
        assert row["delivered"] == 0
        assert row["attempts"] == 1
        assert row["last_error"]

    def test_retries_stop_after_max_attempts(self, A, monkeypatch):
        monkeypatch.setattr(N, "NOTIFY_MAX_ATTEMPTS", 2)
        _configure(_webhook_conf("http://127.0.0.1:9/nope"))
        N.enqueue_status_change("API", "green", "red")
        N.flush()
        N.flush()
        assert _rows()[0]["attempts"] == 2
        # Exhausted rows are no longer selected.
        assert N.flush()["failed"] == 0

    def test_disabled_channel_does_not_deliver(self, A):
        _configure(_webhook_conf("http://127.0.0.1:9/nope", enabled=True))
        N.enqueue_status_change("API", "green", "red")
        _configure(_webhook_conf("http://127.0.0.1:9/nope", enabled=False))
        result = N.flush()
        assert result["failed"] == 1
        assert "disabled" in _rows()[0]["last_error"]

    def test_unparseable_payload_is_dropped_not_retried(self, A):
        """A corrupt outbox row must not block the queue forever.

        It is marked delivered with an explicit cause, so the drainer moves on
        instead of retrying garbage NOTIFY_MAX_ATTEMPTS times.
        """
        import datetime as dt
        now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        conn = sqlite3.connect(str(_cfg.get_db_path()))
        try:
            conn.execute(
                "INSERT INTO notification_outbox (channel, payload, occurred, created_at)"
                " VALUES ('webhook', '{not json', ?, ?)", (now, now))
            conn.commit()
        finally:
            conn.close()

        result = N.flush()
        assert result["failed"] == 1
        row = _rows()[0]
        assert row["delivered"] == 1
        assert "unparseable" in row["last_error"]
        assert N.count_queued() == 0

    def test_email_flush_end_to_end(self, A, smtp_server):
        _configure(_email_conf(smtp_server.port))
        N.enqueue_status_change("Database", "green", "degraded")
        result = N.flush()
        assert result["sent"] == 1
        msg = smtp_server.messages[0].decode()
        assert "[Status] Database: Degraded" in msg


# ── Routes ────────────────────────────────────────────────────────

class TestRoutes:

    def test_get_requires_admin(self, client):
        assert client.get("/api/notifications").status_code == 403

    def test_post_requires_csrf(self, admin):
        """Admin session alone is not enough: mutations need the CSRF token."""
        r = admin.post("/api/notifications", json={"webhook": {"enabled": True}})
        assert r.status_code == 403

    def test_get_returns_redacted_state(self, admin):
        r = admin.get("/api/notifications")
        assert r.status_code == 200
        body = r.get_json()
        assert set(body) == {"webhook", "email", "queued"}
        assert "password" not in body["email"]["relay"]

    def test_post_saves_webhook(self, admin, token, A):
        r = _post(admin, token,
                  {"webhook": {"enabled": True, "url": "https://example.com/hook"}})
        assert r.status_code == 200
        conf = N.get_config()
        assert conf["webhook"]["url"] == "https://example.com/hook"
        assert conf["webhook"]["enabled"] is True

    def test_post_rejects_bad_url(self, admin, token):
        r = _post(admin, token, {"webhook": {"url": "ftp://example.com/h"}})
        assert r.status_code == 400
        assert "http" in r.get_json()["error"].lower()

    def test_post_saves_relay_and_password_is_write_only(self, admin, token, A):
        relay = {"host": "smtp.example.com", "port": 587, "security": "starttls",
                 "username": "u", "from_addr": "status@example.com"}
        r = _post(admin, token, {"email": {
            "enabled": True, "relay": dict(relay, password="sekret"),
            "recipients": "ops@example.com"}})
        assert r.status_code == 200
        assert "sekret" not in json.dumps(r.get_json())
        assert N.get_config()["email"]["relay"]["password"] == "sekret"

        # Omitting the password on a later save must keep it.
        _post(admin, token, {"email": {"relay": relay}})
        assert N.get_config()["email"]["relay"]["password"] == "sekret"

    def test_clear_password(self, admin, token, A):
        base = {"host": "h.example.com", "from_addr": "s@example.com"}
        _post(admin, token, {"email": {"relay": dict(base, password="sekret")}})
        _post(admin, token, {"email": {"relay": dict(base, clear_password=True)}})
        assert N.get_config()["email"]["relay"]["password"] == ""

    def test_post_rejects_bad_recipients(self, admin, token):
        r = _post(admin, token, {"email": {"recipients": "not-an-email"}})
        assert r.status_code == 400

    def test_post_rejects_non_bool_enabled(self, admin, token):
        r = _post(admin, token, {"webhook": {"enabled": "yes"}})
        assert r.status_code == 400

    def test_test_endpoint_delivers(self, admin, token, A, hook_server):
        _post(admin, token, {"webhook": {"enabled": True, "url": hook_server}})
        r = _post(admin, token, {}, path="/api/notifications/test")
        assert r.status_code == 200
        results = r.get_json()["results"]
        assert results["webhook"]["ok"] is True
        assert json.loads(_CaptureHandler.received[-1]["body"])["event"] == "test"

    def test_test_endpoint_with_no_channels(self, admin, token, A):
        r = _post(admin, token, {}, path="/api/notifications/test")
        assert r.get_json()["results"]["skipped"] == "no channel enabled"


class TestSingleDrainer:
    """D3: only one process may drain the outbox (no duplicate alerts)."""

    def test_only_one_process_holds_the_drainer_lock(self, A):
        assert N._drainer_lock is None
        to_parent_r, to_parent_w = os.pipe()
        to_child_r, to_child_w = os.pipe()
        pid = os.fork()
        if pid == 0:
            os.close(to_parent_r)
            os.close(to_child_w)
            fh = N._acquire_drainer_lock()
            os.write(to_parent_w, b"1" if fh is not None else b"0")
            os.read(to_child_r, 1)   # hold the lock until parent is done
            if fh is not None:
                fh.close()
            os._exit(0)
        os.close(to_parent_w)
        os.close(to_child_r)
        assert os.read(to_parent_r, 1) == b"1", "first process should get the lock"

        # A second process (this one) must not become a drainer.
        assert N._acquire_drainer_lock() is None
        assert N.start_notifier() is None
        assert N._thread is None

        os.write(to_child_w, b"x")
        _, st = os.waitpid(pid, 0)
        assert os.WIFEXITED(st) and os.WEXITSTATUS(st) == 0

        # Once the holder exits the lock is free again.
        fh = N._acquire_drainer_lock()
        assert fh is not None
        fh.close()

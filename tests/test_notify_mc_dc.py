"""MC/DC structural tests for the webhook / email notification layer.

Every compound boolean expression that decides *whether* an alert is queued or
delivered is proven condition-by-condition: each condition is flipped alone,
with all others held constant, and the outcome must change. This mirrors the
convention in ``tests/test_mc_dc.py`` (D1-D13) and
``tests/test_healthcheck_mc_dc.py`` (D_hc*).

Decisions covered:
  D_nt1  enqueue_status_change channel fan-out
  D_nt2  normalize_webhook_url scheme/host gate
  D_nt3  normalize_recipients skip/reject/dedupe filter
  D_nt4  normalize_relay field gate
  D_nt5  flush() per-row channel dispatch
  D_nt6  send_email prerequisite gate
"""

import sqlite3

import pytest

import statuspage.config as _cfg
import statuspage.notify as N


# ── Shared fixtures ───────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _isolate(A):
    """Empty outbox + default config per test (suite shares one temp DB)."""
    conn = sqlite3.connect(str(_cfg.get_db_path()))
    try:
        conn.execute("DELETE FROM notification_outbox")
        conn.commit()
    finally:
        conn.close()
    N.save_config(N.default_config())
    yield


def _conf(webhook=(False, "", ""), email=(False, "", [])):
    """Build a config dict: webhook=(enabled, url, secret), email=(enabled, host, recipients)."""
    conf = N.default_config()
    conf["webhook"] = {"enabled": webhook[0], "url": webhook[1], "secret": webhook[2]}
    conf["email"] = {
        "enabled": email[0],
        "relay": {"host": email[1], "port": 587, "security": "starttls",
                  "username": "", "password": "",
                  "from_addr": "status@example.com"},
        "recipients": list(email[2]),
    }
    return conf


def _channels() -> list[str]:
    conn = sqlite3.connect(str(_cfg.get_db_path()))
    try:
        return [r[0] for r in conn.execute(
            "SELECT channel FROM notification_outbox ORDER BY id")]
    finally:
        conn.close()


def _single_row():
    conn = sqlite3.connect(str(_cfg.get_db_path()))
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute("SELECT * FROM notification_outbox").fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


# D_nt1: enqueue_status_change() fan-out
#   C0 = old_status != new_status                 (F => no alert at all)
#   C1 = webhook.enabled                          (F => webhook row suppressed)
#   C2 = webhook.url non-empty                    (F => webhook row suppressed)
#   C3 = email.enabled                            (F => email row suppressed)
#   C4 = email.relay.host non-empty               (F => email row suppressed)
#   C5 = email.recipients non-empty               (F => email row suppressed)
#   Each condition independently controls its own channel's row; the
#   notification must never be queued on a no-op transition.
class Test_Dnt1_EnqueueFanout:

    def test_baseline_both_channels__both_rows(self, monkeypatch):
        """C0=T, C1..C5=T -> one webhook row and one email row."""
        monkeypatch.setattr(N, "get_config", lambda: _conf(
            (True, "https://example.com/h", ""), (True, "smtp.x.com", ["a@x.com"])))
        N.enqueue_status_change("API", "green", "red")
        assert sorted(_channels()) == ["email", "webhook"]

    def test_C0_same_status__no_rows(self, monkeypatch):
        """C0=F (no actual transition) -> nothing queued."""
        monkeypatch.setattr(N, "get_config", lambda: _conf(
            (True, "https://example.com/h", ""), (True, "smtp.x.com", ["a@x.com"])))
        N.enqueue_status_change("API", "green", "green")
        assert _channels() == []

    def test_C1_webhook_disabled__email_only(self, monkeypatch):
        """C1=F -> webhook suppressed, email still queued (independence)."""
        monkeypatch.setattr(N, "get_config", lambda: _conf(
            (False, "https://example.com/h", ""), (True, "smtp.x.com", ["a@x.com"])))
        N.enqueue_status_change("API", "green", "red")
        assert _channels() == ["email"]

    def test_C2_webhook_enabled_but_no_url__email_only(self, monkeypatch):
        """C2=F (enabled flag set, URL empty) -> webhook suppressed."""
        monkeypatch.setattr(N, "get_config", lambda: _conf(
            (True, "", ""), (True, "smtp.x.com", ["a@x.com"])))
        N.enqueue_status_change("API", "green", "red")
        assert _channels() == ["email"]

    def test_C3_email_disabled__webhook_only(self, monkeypatch):
        """C3=F -> email suppressed, webhook still queued."""
        monkeypatch.setattr(N, "get_config", lambda: _conf(
            (True, "https://example.com/h", ""), (False, "smtp.x.com", ["a@x.com"])))
        N.enqueue_status_change("API", "green", "red")
        assert _channels() == ["webhook"]

    def test_C4_email_enabled_but_no_host__webhook_only(self, monkeypatch):
        """C4=F (enabled but no relay host) -> email suppressed."""
        monkeypatch.setattr(N, "get_config", lambda: _conf(
            (True, "https://example.com/h", ""), (True, "", ["a@x.com"])))
        N.enqueue_status_change("API", "green", "red")
        assert _channels() == ["webhook"]

    def test_C5_email_enabled_host_but_no_recipients__webhook_only(self, monkeypatch):
        """C5=F (no recipients) -> email suppressed."""
        monkeypatch.setattr(N, "get_config", lambda: _conf(
            (True, "https://example.com/h", ""), (True, "smtp.x.com", [])))
        N.enqueue_status_change("API", "green", "red")
        assert _channels() == ["webhook"]

    def test_all_channel_conditions_false__no_rows(self, monkeypatch):
        """C1..C5 all F -> the early return fires, nothing queued."""
        monkeypatch.setattr(N, "get_config", lambda: _conf())
        N.enqueue_status_change("API", "green", "red")
        assert _channels() == []


# D_nt2: normalize_webhook_url() gate
#   C1 = url non-empty            (F => returns "" i.e. feature simply off)
#   C2 = scheme in (http, https)  (F => raises NotifyError)
#   C3 = netloc (host) present    (F => raises NotifyError)
class Test_Dnt2_WebhookUrlGate:

    def test_baseline_all_true__url_returned(self):
        """C1=T, C2=T, C3=T -> normalized URL returned."""
        assert N.normalize_webhook_url("https://example.com/hook") == \
            "https://example.com/hook"

    def test_C1_empty__returns_blank_not_error(self):
        """C1=F -> empty string (disables), and C2/C3 are never evaluated."""
        assert N.normalize_webhook_url("") == ""

    def test_C2_bad_scheme__raises(self):
        """C2=F (ftp) -> raise even though a host is present."""
        with pytest.raises(N.NotifyError):
            N.normalize_webhook_url("ftp://example.com/hook")

    def test_C3_no_host__raises(self):
        """C3=F (https but no netloc) -> raise; C2 is satisfied."""
        with pytest.raises(N.NotifyError):
            N.normalize_webhook_url("https:///hook")


# D_nt3: normalize_recipients() filter
#   C1 = entry non-empty after clean   (F => skipped silently)
#   C2 = entry matches EMAIL_RE        (F => raises NotifyError)
#   C3 = not already collected (ci)    (F => duplicate dropped, not an error)
#   Each condition has a distinct, independent outcome.
class Test_Dnt3_RecipientFilter:

    def test_baseline_all_true__kept(self):
        """C1..C3=T -> single address kept."""
        assert N.normalize_recipients("a@x.com") == ["a@x.com"]

    def test_C1_blank_entries__skipped_not_error(self):
        """C1=F -> blanks skipped without raising."""
        assert N.normalize_recipients("a@x.com, ,\n") == ["a@x.com"]

    def test_C2_invalid__raises(self):
        """C2=F -> invalid address raises (not silently dropped)."""
        with pytest.raises(N.NotifyError):
            N.normalize_recipients("a@x.com, nope")

    def test_C3_duplicate_case_insensitive__deduped(self):
        """C3=F -> case-differing duplicate collapses to one."""
        assert N.normalize_recipients("a@x.com,A@X.com") == ["a@x.com"]


# D_nt4: normalize_relay() field gate
#   C1 = security in SECURITY_MODES        (F => raise)
#   C2 = 1 <= port <= 65535                (F => raise)
#   C3 = from_addr valid when provided     (F => raise)
#   C4 = host implies from_addr present    (F => raise)
class Test_Dnt4_RelayGate:

    def _ok(self):
        return {"host": "smtp.x.com", "port": 587,
                "security": "starttls", "from_addr": "s@x.com"}

    def test_baseline_all_true__normalized(self):
        """C1..C4=T -> relay accepted."""
        assert N.normalize_relay(self._ok())["port"] == 587

    def test_C1_bad_security__raises(self):
        """C1=F -> unknown security mode rejected."""
        relay = self._ok()
        relay["security"] = "plaintext"
        with pytest.raises(N.NotifyError):
            N.normalize_relay(relay)

    @pytest.mark.parametrize("port", [0, 65536, -1])
    def test_C2_port_out_of_range__raises(self, port):
        """C2=F -> out-of-range port rejected."""
        relay = self._ok()
        relay["port"] = port
        with pytest.raises(N.NotifyError):
            N.normalize_relay(relay)

    def test_C3_malformed_from__raises(self):
        """C3=F -> invalid from_addr rejected (host present)."""
        relay = self._ok()
        relay["from_addr"] = "not-an-email"
        with pytest.raises(N.NotifyError):
            N.normalize_relay(relay)

    def test_C4_host_without_from__raises(self):
        """C4=F -> host set but no from_addr rejected (C3 is vacuously T)."""
        relay = self._ok()
        relay["from_addr"] = ""
        with pytest.raises(N.NotifyError):
            N.normalize_relay(relay)


# D_nt5: flush() per-row dispatch
#   C1 = row.channel == "webhook"                    (routing)
#   C2 = webhook enabled AND url at flush time       (F => row fails, retained)
#   C3 = row.channel == "email"                      (routing)
#   C4 = email enabled at flush time                 (F => row fails, retained)
#   C5 = attempts < NOTIFY_MAX_ATTEMPTS              (F => row not selected)
#   Unknown channels must fail closed rather than silently vanish.
class Test_Dnt5_FlushDispatch:

    @staticmethod
    def _queue(channel, payload=None):
        N.enqueue(channel, payload or N.build_event("API", "green", "red"))

    def test_baseline_webhook_enabled__delivered(self, monkeypatch):
        """C1=T, C2=T -> delivered, attempts=1."""
        monkeypatch.setattr(N, "get_config", lambda: _conf(
            (True, "https://example.com/h", "")))
        monkeypatch.setattr(N, "send_webhook", lambda *a, **k: (True, ""))
        self._queue("webhook")
        result = N.flush()
        assert result["sent"] == 1
        assert _single_row()["delivered"] == 1

    def test_C2_webhook_disabled_at_flush__fails_retained(self, monkeypatch):
        """C2=F -> delivery refused, row kept with 'disabled' cause."""
        monkeypatch.setattr(N, "get_config", lambda: _conf((False, "", "")))
        self._queue("webhook")
        result = N.flush()
        assert result["failed"] == 1
        row = _single_row()
        assert row["delivered"] == 0
        assert "disabled" in row["last_error"]

    def test_C3_email_routed_to_smtp(self, monkeypatch):
        """C3=T, C4=T -> email path used, not the webhook path."""
        monkeypatch.setattr(N, "get_config", lambda: _conf(
            email=(True, "smtp.x.com", ["a@x.com"])))
        calls = {"webhook": 0, "email": 0}
        monkeypatch.setattr(N, "send_webhook",
                            lambda *a, **k: calls.__setitem__("webhook", calls["webhook"] + 1) or (True, ""))
        monkeypatch.setattr(N, "send_email",
                            lambda *a, **k: calls.__setitem__("email", calls["email"] + 1) or (True, ""))
        self._queue("email")
        assert N.flush()["sent"] == 1
        assert calls == {"webhook": 0, "email": 1}

    def test_C4_email_disabled_at_flush__fails_retained(self, monkeypatch):
        """C4=F -> email row fails with 'disabled', stays queued."""
        monkeypatch.setattr(N, "get_config", lambda: _conf())
        self._queue("email")
        result = N.flush()
        assert result["failed"] == 1
        assert "disabled" in _single_row()["last_error"]

    def test_C5_attempts_exhausted__not_selected(self, monkeypatch):
        """C5=F (attempts >= max) -> row skipped, no further delivery attempts."""
        monkeypatch.setattr(N, "get_config", lambda: _conf(
            (True, "https://example.com/h", "")))
        monkeypatch.setattr(N, "NOTIFY_MAX_ATTEMPTS", 1)
        monkeypatch.setattr(N, "send_webhook", lambda *a, **k: (False, "boom"))
        self._queue("webhook")
        N.flush()                                    # attempts -> 1
        assert N.flush()["failed"] == 0              # no longer selected
        assert _single_row()["attempts"] == 1

    def test_unknown_channel_fails_closed(self, monkeypatch):
        """Neither C1 nor C3 -> unknown channel is recorded as a failure."""
        monkeypatch.setattr(N, "get_config", lambda: _conf(
            (True, "https://example.com/h", "")))
        self._queue("carrier-pigeon")
        result = N.flush()
        assert result["failed"] == 1
        assert "unknown channel" in _single_row()["last_error"]


# D_nt6: send_email() prerequisite gate
#   C1 = relay host present        (F => "no relay host configured")
#   C2 = recipients non-empty      (F => "no recipients configured")
#   C3 = from_addr present         (F => "no from_addr configured")
#   Probed in order, so each condition independently produces its own message.
class Test_Dnt6_EmailPrereqGate:

    def test_C1_missing_host__reported(self):
        """C1=F -> host error before anything else is considered."""
        ok, err = N.send_email({"host": ""}, ["a@x.com"], N.build_event("A", "green", "red"))
        assert ok is False and "host" in err

    def test_C2_missing_recipients__reported(self):
        """C2=F (host present) -> recipients error."""
        ok, err = N.send_email({"host": "127.0.0.1", "port": 25,
                                "from_addr": "s@x.com"}, [],
                               N.build_event("A", "green", "red"))
        assert ok is False and "recipients" in err

    def test_C3_missing_from__reported(self):
        """C3=F (host + recipients present) -> from_addr error."""
        ok, err = N.send_email({"host": "127.0.0.1", "port": 25,
                                "from_addr": ""}, ["a@x.com"],
                               N.build_event("A", "green", "red"))
        assert ok is False and "from_addr" in err

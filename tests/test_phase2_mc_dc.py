"""MC/DC decision classes for Phase 2 (incidents, maintenance, announcements).

Each class names the exact source expression and proves each condition
independently forces the outcome.
"""
import copy

import pytest

import statuspage.announcements as ann_mod
import statuspage.incidents as incidents_mod
import statuspage.maintenance as maintenance_mod
import statuspage.notify as notify_mod
import statuspage.render as render_mod


class Test_D_inc_status:
    """Expression (incidents.py _validate_status):

    ``not isinstance(status, str) or status not in INCIDENT_STATUSES``

    C1 (isinstance False) -> rejected regardless of membership.
    C2 (isinstance True, membership False) -> rejected.
    """

    def test_baseline_all_true__accepted(self):
        assert incidents_mod._validate_status("investigating") == "investigating"
        for s in incidents_mod.INCIDENT_STATUSES:
            assert incidents_mod._validate_status(s) == s

    def test_C1_not_a_string__rejected(self):
        with pytest.raises(incidents_mod.IncidentError):
            incidents_mod._validate_status(123)

    def test_C2_valid_string_not_in_set__rejected(self):
        with pytest.raises(incidents_mod.IncidentError):
            incidents_mod._validate_status("paused")


class Test_D_mnt_state:
    """Expression (maintenance.py _state) boundary classifier.

    ``if now < start: return 'upcoming'; if now <= end: return 'active'``

    C1 now before start -> upcoming (and would not reach the active branch).
    C2 start <= now <= end -> active (not upcoming, <= end).
    C3 now after end -> ended (neither condition true).
    """

    START = "2026-12-31T10:00:00Z"
    END = "2026-12-31T12:00:00Z"

    def test_baseline_active__start_and_end_bounds(self):
        import datetime as dt
        now = dt.datetime(2026, 12, 31, 11, tzinfo=dt.timezone.utc)
        assert maintenance_mod._state(self.START, self.END, now) == "active"

    def test_C1_before_start__upcoming(self):
        import datetime as dt
        now = dt.datetime(2026, 12, 31, 9, 59, tzinfo=dt.timezone.utc)
        assert maintenance_mod._state(self.START, self.END, now) == "upcoming"

    def test_C2_exact_bounds__active(self):
        import datetime as dt
        assert maintenance_mod._state(
            self.START, self.END,
            dt.datetime(2026, 12, 31, 10, 0, tzinfo=dt.timezone.utc)) == "active"
        assert maintenance_mod._state(
            self.START, self.END,
            dt.datetime(2026, 12, 31, 12, 0, tzinfo=dt.timezone.utc)) == "active"

    def test_C3_after_end__ended(self):
        import datetime as dt
        now = dt.datetime(2026, 12, 31, 12, 0, 1, tzinfo=dt.timezone.utc)
        assert maintenance_mod._state(self.START, self.END, now) == "ended"


class Test_D_ann_enqueue:
    """Expression (announcements.py _enqueue):

    ``if not conf["enabled"]: return``
    ``if conf["webhook_url"]: enqueue('announce_webhook')``
    ``if conf["email_recipients"]: enqueue('announce_email')``

    C1 enabled False -> nothing queued even with both channels set.
    C2 enabled True, webhook only -> exactly one queue call.
    C3 enabled True, email only -> exactly one queue call.
    C4 enabled True, both -> two queue calls.
    """

    def _run(self, monkeypatch, enabled, webhook, emails):
        cfg = ann_mod.default_config()
        cfg.update({"enabled": enabled, "webhook_url": webhook,
                    "email_recipients": emails,
                    "page_url": "https://status.example.com"})
        monkeypatch.setattr(ann_mod, "get_config", lambda: copy.deepcopy(cfg))
        calls = []
        monkeypatch.setattr(notify_mod, "enqueue",
                            lambda channel, event, occurred=None: calls.append(channel))
        ann_mod.enqueue_incident_update({"id": 1, "title": "T", "status": "investigating"}, "body")
        return calls

    def test_baseline_both_channels__two_messages(self, monkeypatch):
        calls = self._run(monkeypatch, True, "https://hook.example.com/x",
                          ["ops@example.com"])
        assert calls == ["announce_webhook", "announce_email"]

    def test_C1_disabled__zero(self, monkeypatch):
        assert self._run(monkeypatch, False, "https://hook.example.com/x",
                         ["ops@example.com"]) == []

    def test_C2_webhook_only__one(self, monkeypatch):
        assert self._run(monkeypatch, True, "https://hook.example.com/x",
                         []) == ["announce_webhook"]

    def test_C3_email_only__one(self, monkeypatch):
        assert self._run(monkeypatch, True, "",
                         ["ops@example.com"]) == ["announce_email"]


class Test_D_maint_item:
    """Expression (render.py viewer_item):

    ``window.get("state") == "active" and item["name"] in window.get("affected_services", [])``

    C1 state active, name affected -> maintenance True.
    C2 state not active (upcoming), name affected -> maintenance False.
    C3 state active, name not affected -> maintenance False.
    C4 no windows (empty list) -> maintenance False.
    """

    ITEM = {"id": 1, "name": "SvcA", "status": "green", "notes": ""}

    def _item(self, windows):
        return render_mod.viewer_item(self.ITEM, windows)

    def test_baseline_active_and_affected__maintenance(self):
        w = [{"state": "active", "title": "Upgrade", "affected_services": ["SvcA"]}]
        row = self._item(w)
        assert row["maintenance"] is True
        assert row["label"] == "Maintenance"
        assert row["maintenance_title"] == "Upgrade"

    def test_C1_upcoming_state__not_maintenance(self):
        w = [{"state": "upcoming", "title": "Upgrade", "affected_services": ["SvcA"]}]
        assert self._item(w)["maintenance"] is False

    def test_C2_other_service__not_maintenance(self):
        w = [{"state": "active", "title": "Upgrade", "affected_services": ["SvcB"]}]
        assert self._item(w)["maintenance"] is False

    def test_C3_no_windows__not_maintenance(self):
        assert self._item([])["maintenance"] is False

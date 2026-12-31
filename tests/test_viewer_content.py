"""Phase 1 / P2: explicit viewer content allowlist.

Plan a unique marker in every internal field (green-service notes, healthcheck
targets, webhook/relay secrets, admin identity, settings, history) and prove
none of them appears in the snapshot or the static HTML. Published content
(non-green notes, title) must still appear.
"""
import statuspage.config as _cfg
import statuspage.render as R
import statuspage.services as _services


class _Row(dict):
    """Mimic a sqlite3.Row's ``keys()``/``__getitem__`` surface."""


def _rows():
    return [
        _Row(id=1, name="API", status="green",
             notes="INTERNAL-GREEN-NOTE-MARKER",
             internal_notes="INTERNAL-NOTE-FIELD-MARKER",
             healthcheck_target="https://hc.internal/MARKER",
             webhook_url="https://hook.internal/SECRET-MARKER",
             position=0),
        _Row(id=2, name="Web", status="red",
             notes="PUBLISHED-RED-NOTE-MARKER",
             internal_notes="INTERNAL-NOTE-FIELD-MARKER-2",
             position=1),
    ]


def _render_with(monkeypatch, rows=None, config=None):
    import app as app_obj

    monkeypatch.setattr(_services, "get_all_status_items",
                        lambda *a, **k: list(rows if rows is not None else _rows()))
    if config is not None:
        monkeypatch.setattr(_cfg, "load_config", lambda: config)
    with app_obj.app.test_request_context("/"):
        snapshot = R.build_snapshot_from_live()
        html = R.render_static_page(snapshot)
    return snapshot, html


class TestViewerAllowlist:
    def test_snapshot_rows_only_carry_allowlisted_fields(self, monkeypatch):
        snapshot, _ = _render_with(monkeypatch)
        for row in snapshot["items"]:
            assert set(row) == set(R.VIEWER_ITEM_FIELDS)

    def test_green_service_notes_never_reach_the_source(self, monkeypatch):
        _, html = _render_with(monkeypatch)
        assert "INTERNAL-GREEN-NOTE-MARKER" not in html
        assert "PUBLISHED-RED-NOTE-MARKER" in html

    def test_internal_fields_are_absent_from_output(self, monkeypatch):
        snapshot, html = _render_with(monkeypatch)
        for marker in (
            "INTERNAL-GREEN-NOTE-MARKER",
            "INTERNAL-NOTE-FIELD-MARKER",
            "INTERNAL-NOTE-FIELD-MARKER-2",
            "hc.internal/MARKER",
            "SECRET-MARKER",
        ):
            assert marker not in html
            assert marker not in repr(snapshot)

    def test_config_internals_never_reach_output(self, monkeypatch):
        config = {
            "title": "Public Title",
            "admin": {"user": "root-ADMIN-MARKER"},
            "_base": {"admin": {"user": "root-ADMIN-MARKER"}},
            "slack": {"webhook_url": "https://slack/SLACK-SECRET-MARKER"},
            "notifications": {
                "email": {"relay": {"password": "SMTP-PASSWORD-MARKER"}},
                "webhook": {"url": "https://notify/NOTIFY-SECRET-MARKER"},
            },
            "healthchecks": {"API": {"type": "tcp", "host": "DB-HOST-MARKER"}},
            "settings": {"history_enabled": True},
            "logo": {"path": "logos/missing.png"},
        }
        snapshot, html = _render_with(monkeypatch, config=config)
        assert "Public Title" in html
        for marker in ("ADMIN-MARKER", "SLACK-SECRET-MARKER",
                       "SMTP-PASSWORD-MARKER", "NOTIFY-SECRET-MARKER",
                       "DB-HOST-MARKER"):
            assert marker not in html
            assert marker not in repr(snapshot)

    def test_green_note_is_dropped_from_snapshot_and_show_flag(self, monkeypatch):
        snapshot, _ = _render_with(monkeypatch)
        green = next(r for r in snapshot["items"] if r["status"] == "green")
        red = next(r for r in snapshot["items"] if r["status"] == "red")
        assert green["notes"] == "" and green["show_notes"] is False
        assert red["notes"] == "PUBLISHED-RED-NOTE-MARKER"
        assert red["show_notes"] is True

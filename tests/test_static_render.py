"""Phase 1 / P1: one deterministic static-page renderer.

Covers: pure snapshot -> HTML determinism (only the timestamp may differ),
configurable title, correct logo MIME type, Jinja autoescaping, no external
requests, and the CSP-safe live page (external theme-init script, no dead
inline drag handler).
"""
import re

import pytest

import statuspage.config as _cfg
import statuspage.render as R

REPO_TITLE = "Application Status"


def _snapshot(**overrides):
    items = [
        {"id": 1, "name": "API", "status": "green", "label": "Operational",
         "notes": "", "show_notes": False},
        {"id": 2, "name": "Web", "status": "red", "label": "Outage",
         "notes": "Investigating", "show_notes": True},
    ]
    snap = {
        "title": "Acme Status",
        "items": items,
        "overall": R._overall_badge([{"status": "green"}, {"status": "red"}]),
        "css": "body { color: #fff; } .x > .y { margin: 0; }",
        "logo_b64": "",
        "logo_mime": "",
        "generated_at": "2026-12-31 00:00:00 UTC",
    }
    snap.update(overrides)
    return snap


class TestDeterministicRendering:
    def test_same_snapshot_renders_identical_bytes(self):
        snap = _snapshot()
        assert R.render_static_page(snap) == R.render_static_page(snap)

    def test_only_timestamp_differs_between_runs(self):
        a = R.render_static_page(_snapshot(generated_at="2026-12-31 00:00:00 UTC"))
        b = R.render_static_page(_snapshot(generated_at="2026-12-31 00:05:00 UTC"))
        assert a != b
        assert a.replace("2026-12-31 00:00:00 UTC", "<TS>") == \
               b.replace("2026-12-31 00:05:00 UTC", "<TS>")

    def test_export_endpoint_is_deterministic_apart_from_timestamp(self, admin):
        r1 = admin.get("/api/export/static")
        r2 = admin.get("/api/export/static")
        assert r1.status_code == r2.status_code == 200
        # The page embeds the clock in three fields (Generated: label, the
        # staleAsOf span, data-generated-iso); two GETs can straddle a
        # second boundary, so normalize ALL of them before diffing.
        norm = [re.sub(r"Generated: [^<]+", "Generated: <TS>", x)
                for x in (r1.text, r2.text)]
        norm = [re.sub(r'(<span id="staleAsOf">)[^<]*', r"\g<1><TS>", x)
                for x in norm]
        norm = [re.sub(r'data-generated-iso="[^"]*"', 'data-generated-iso="<TS>"', x)
                for x in norm]
        assert norm[0] == norm[1]


class TestTitle:
    def test_configured_title_in_title_tag_and_heading(self):
        html = R.render_static_page(_snapshot(title="Corp Service Status"))
        assert "<title>Corp Service Status</title>" in html
        assert "<h1>Corp Service Status</h1>" in html

    def test_title_defaults_and_sanitises(self, monkeypatch):
        monkeypatch.setattr(_cfg, "load_config", lambda: {})
        assert _cfg.get_page_title() == REPO_TITLE
        monkeypatch.setattr(_cfg, "load_config", lambda: {"title": "  Acme  "})
        assert _cfg.get_page_title() == "Acme"
        monkeypatch.setattr(_cfg, "load_config", lambda: {"title": "a\nb\x00c"})
        assert _cfg.get_page_title() == "abc"
        monkeypatch.setattr(_cfg, "load_config", lambda: {"title": 123})
        assert _cfg.get_page_title() == REPO_TITLE
        monkeypatch.setattr(_cfg, "load_config", lambda: {"_base": {"title": "Base Title"}})
        assert _cfg.get_page_title() == "Base Title"
        monkeypatch.setattr(_cfg, "load_config", lambda: {"title": "x" * 300})
        assert len(_cfg.get_page_title()) == 200


class TestLogoMime:
    @pytest.mark.parametrize("suffix,mime", [
        (".png", "image/png"),
        (".jpg", "image/jpeg"),
        (".jpeg", "image/jpeg"),
        (".gif", "image/gif"),
        (".webp", "image/webp"),
        (".svg", "image/svg+xml"),
        (".bin", "image/png"),
    ])
    def test_mime_by_suffix(self, tmp_path, suffix, mime):
        from pathlib import Path
        assert R.logo_mime_type(Path("logo" + suffix)) == mime

    def test_inlined_logo_uses_detected_mime(self):
        html = R.render_static_page(_snapshot(
            logo_b64="QUJD", logo_mime="image/jpeg"))
        assert 'src="data:image/jpeg;base64,QUJD"' in html


class TestContentAndSafety:
    def test_dynamic_values_are_html_escaped(self):
        items = [{
            "id": 7, "name": "<script>alert(1)</script>", "status": "red",
            "label": "Outage", "notes": 'Broke "<b>badly</b>"',
            "show_notes": True,
        }]
        html = R.render_static_page(_snapshot(items=items, title="<b>T</b>"))
        assert "<script>alert(1)</script>" not in html
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
        assert "<b>T</b>" not in html
        assert "&lt;b&gt;T&lt;/b&gt;" in html
        assert "&lt;b&gt;badly&lt;/b&gt;" in html

    def test_css_selector_combinators_survive(self):
        html = R.render_static_page(_snapshot(css=".x > .y { margin: 0; }"))
        assert ".x > .y { margin: 0; }" in html

    def test_no_external_requests(self):
        html = R.render_static_page(_snapshot(
            logo_b64="QUJD", logo_mime="image/png"))
        assert "http://" not in html and "https://" not in html
        assert "<link" not in html
        assert "@import" not in html
        assert "url(" not in html
        # Only inline data: for images
        for src in re.findall(r'src="([^"]+)"', html):
            assert src.startswith("data:image/"), src

    def test_overall_badge_worst_state_wins(self):
        assert R._overall_badge([])["text"] == "All Systems Operational"
        assert R._overall_badge(
            [{"status": "green"}, {"status": "degraded"}])["css_class"] == "degraded"
        assert R._overall_badge(
            [{"status": "degraded"}, {"status": "red"}])["css_class"] == "red"


class TestLivePageIntegration:
    def test_export_uses_configured_title_and_logo_mime(self, admin, monkeypatch, tmp_path):
        logo = tmp_path / "brand.jpg"
        logo.write_bytes(b"\xff\xd8\xff\xe0fakejpeg")
        monkeypatch.setattr(_cfg, "get_page_title", lambda: "Ops Status")
        monkeypatch.setattr(_cfg, "get_logo_local_path", lambda: logo)
        r = admin.get("/api/export/static")
        assert r.status_code == 200
        assert "<h1>Ops Status</h1>" in r.text
        assert 'src="data:image/jpeg;base64,' in r.text

    def test_live_page_uses_title_and_csp_safe_scripts(self, client, monkeypatch):
        monkeypatch.setattr(_cfg, "get_page_title", lambda: "Ops Status")
        html = client.get("/").get_data(as_text=True)
        assert "<h1>Ops Status</h1>" in html
        assert "<title>Ops Status</title>" in html
        assert "theme-init.js" in html
        # Dead inline drag handler (blocked by CSP, duplicated by app.js) is gone,
        # and no inline <script> blocks remain in the live template.
        assert "dragSrc" not in html
        inline = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>", html)
        assert inline == [], f"inline scripts break script-src 'self': {inline}"

"""Static HTML export routes for status-my-page.

The rendering itself lives in ``statuspage/render.py`` (roadmap P1): a pure
``render_static_page(snapshot)`` plus ``build_snapshot_from_live()`` to gather
the snapshot. This module only exposes the export endpoint.
"""
from __future__ import annotations

from flask import request

from statuspage.auth import require_admin


def generate_static_html() -> str:
    """Generate the standalone static HTML page for the current state.

    Thin composition wrapper kept as the patch/entry point: gather a snapshot
    from live state, then render it through the deterministic Jinja renderer.
    """
    from statuspage.render import build_snapshot_from_live, render_static_page
    return render_static_page(build_snapshot_from_live())


@require_admin(require_csrf=False, require_rate_limit=False)
def api_export_static():
    """Admin endpoint to download or export the current page as standalone static HTML."""
    from flask import Response
    html_content = generate_static_html()
    as_attachment = request.args.get("download", "true").lower() == "true"
    resp = Response(html_content, mimetype="text/html; charset=utf-8")
    if as_attachment:
        resp.headers["Content-Disposition"] = 'attachment; filename="status.html"'
    resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    return resp


def register(app):
    app.add_url_rule("/api/export/static", "api_export_static",
                     api_export_static, methods=["GET", "POST"])

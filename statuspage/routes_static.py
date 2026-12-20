"""Static HTML export routes for status-my-page.

Split out of ``routes.py`` because ``generate_static_html()`` is the single
largest function in the codebase (166 lines) and has no inbound coupling: the
only caller is ``api_export_static()`` in this module. Keeping it separate also
makes the "export must match the live page" concern easy to review on its own.

The template path resolution below is deliberately unchanged: ``Path(__file__).
parent.parent`` still resolves to the repository root, so
``templates/static_fragment.html`` and ``static/css/style.css`` are found
exactly as before.
"""
from __future__ import annotations

from flask import request

from statuspage.auth import require_admin
from statuspage.services import get_all_status_items


def generate_static_html() -> str:
    """Generate standalone static HTML containing the current status page state.

    Inlines CSS and embeds the complete static markup without login or admin elements,
    suitable for hosting on mass-delivery static web servers, S3/CloudFront, GitHub Pages, etc.
    """
    import datetime as dt
    import base64
    import html as _html
    from pathlib import Path
    from flask import current_app

    items = get_all_status_items()

    # Determine overall status badge
    has_red = any(it["status"] == "red" for it in items)
    has_degraded = any(it["status"] == "degraded" for it in items)

    if has_red:
        badge_class = "red"
        badge_text = "System Outage"
    elif has_degraded:
        badge_class = "degraded"
        badge_text = "Degraded Performance"
    else:
        badge_class = "green"
        badge_text = "All Systems Operational"

    static_dir = Path(current_app.root_path) / "static"
    css_path = static_dir / "css" / "style.css"
    css_content = ""
    if css_path.exists():
        css_content = css_path.read_text(encoding="utf-8")

    # Inline the logo as a base64 data URI so the static HTML is standalone,
    # honoring the same resolution + traversal guard as the live page
    # (``logo.path`` from config.yaml, via get_logo_local_path()). No configured
    # logo, or file missing/empty/traversal -> an empty <div class="logo-wrap">.
    from statuspage.config import get_logo_local_path
    logo_path = get_logo_local_path()
    if logo_path is not None:
        b64 = base64.b64encode(logo_path.read_bytes()).decode("ascii")
        logo_html = f"""
            <div class="logo-wrap">
                <img src="data:image/png;base64,{b64}" alt="Logo" class="logo-img">
            </div>"""
    else:
        logo_html = """
            <div class="logo-wrap">
            </div>"""

    generated_time = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

    status_rows_html = []
    # Load the shared row fragment ONCE per export: per-item read_text()
    # would re-stat the template N times for no reason (export endpoint).
    row_fragment = (Path(__file__).parent.parent / "templates" / "static_fragment.html").read_text()
    for item in items:
        status = item["status"]
        status_label = "Operational" if status == "green" else ("Degraded" if status == "degraded" else "Outage")
        # Values pre-escaped for the string-interpolated fragment
        notes = _html.escape((item["notes"] or "").strip()) if "notes" in item.keys() else ""
        show_notes_class = " show-notes" if status != "green" and notes else ""
        notes_div = f'<div class="static-notes">{notes}</div>' if notes else ""
        row_html = row_fragment.format(
            id=item["id"], status=status, name=_html.escape(item["name"]),
            label=status_label, show_class=show_notes_class, notes_div=notes_div
        )
        status_rows_html.append(row_html)

    status_list_html = "\n".join(status_rows_html)

    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Application Status</title>
    <script>
        /* Apply the saved theme before first paint (same behaviour as the live page). */
        (function () {{
            try {{
                if (localStorage.getItem('theme') === 'light') {{
                    document.documentElement.setAttribute('data-theme', 'light');
                }}
            }} catch (e) {{ /* localStorage unavailable — stay dark */ }}
        }})();
    </script>
    <style>
{css_content}
        /* Standalone static additions */
        .static-notes {{
            flex: 1;
            padding: 0.8rem 1rem;
            color: var(--text-muted);
            font-size: 0.875rem;
            line-height: 1.4;
            display: flex;
            align-items: center;
        }}
        .status-row.show-notes .static-notes {{
            display: flex;
        }}
        .status-row:not(.show-notes) .static-notes {{
            display: none;
        }}
        .top-bar-placeholder {{
            width: 95px;
            flex-shrink: 0;
        }}
        .static-footer {{
            margin-top: 2rem;
            text-align: center;
            font-size: 0.75rem;
            color: var(--text-muted);
        }}
    </style>
</head>
<body>
    <div class="container">
        <div class="top-bar">
            <button id="themeToggle" class="theme-btn" type="button" aria-label="Switch to light mode">☀️ Light mode</button>{logo_html}
            <div class="top-bar-placeholder" aria-hidden="true"></div>
        </div>
        <header>
            <h1>Application Status</h1>
            <div class="overall-badge {badge_class}">{badge_text}</div>
        </header>

        <div class="status-list">
{status_list_html}
        </div>

        <div class="static-footer">
            Generated: {generated_time}
        </div>
    </div>
    <script>
        /* Theme toggle — mirrors the live page's behaviour. */
        (function () {{
            var btn = document.getElementById('themeToggle');
            if (!btn) return;
            function current() {{
                return document.documentElement.getAttribute('data-theme') === 'light' ? 'light' : 'dark';
            }}
            function sync() {{
                var isLight = current() === 'light';
                btn.textContent = isLight ? '🌙 Dark mode' : '☀️ Light mode';
                btn.setAttribute('aria-label', isLight ? 'Switch to dark mode' : 'Switch to light mode');
            }}
            btn.addEventListener('click', function () {{
                var next = current() === 'light' ? 'dark' : 'light';
                if (next === 'light') document.documentElement.setAttribute('data-theme', 'light');
                else document.documentElement.removeAttribute('data-theme');
                try {{
                    if (next === 'light') localStorage.setItem('theme', 'light');
                    else localStorage.removeItem('theme');
                }} catch (e) {{}}
                sync();
            }});
            sync();
        }})();
    </script>
</body>
</html>"""
    return html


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

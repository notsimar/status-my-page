"""Deterministic static-page renderer (roadmap Phase 1, item P1).

``render_static_page(snapshot)`` is a **pure function** from a snapshot dict to
a standalone HTML document. It reads nothing from disk, the database, config or
the clock: the caller puts ``generated_at`` in the snapshot, so the same
snapshot always renders to identical bytes (the only thing that may differ
between two exports of the same state is that timestamp string).

``build_snapshot_from_live()`` is the gathering half: it reads the configured
title, current items, stylesheet, logo bytes and current time, and returns the
snapshot. All dynamic values are rendered through Jinja2's autoescaping.
"""
from __future__ import annotations

import base64
import datetime as dt
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape

TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"

STATUS_LABELS = {"green": "Operational", "degraded": "Degraded", "red": "Outage"}

# Explicit MIME map for inlined logos — the export previously hardcoded
# image/png, which broke JPEG/GIF/WebP/SVG logos in the data URI.
_LOGO_MIME_BY_SUFFIX = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".svg": "image/svg+xml",
}


def logo_mime_type(path: Path) -> str:
    """MIME type for an inlined logo, from its file extension (png fallback)."""
    return _LOGO_MIME_BY_SUFFIX.get(path.suffix.lower(), "image/png")


def _environment() -> Environment:
    return Environment(
        loader=FileSystemLoader(str(TEMPLATES_DIR)),
        autoescape=select_autoescape(enabled_extensions=("html", "xml")),
        keep_trailing_newline=True,
    )


def _overall_badge(items: list[dict]) -> dict:
    """Overall status badge: worst known state wins (red > degraded > green)."""
    statuses = {item.get("status") for item in items}
    if "red" in statuses:
        return {"css_class": "red", "text": "System Outage"}
    if "degraded" in statuses:
        return {"css_class": "degraded", "text": "Degraded Performance"}
    return {"css_class": "green", "text": "All Systems Operational"}


# The only row fields allowed to leave the dashboard for viewers (P2
# allowlist, extended by Phase 2 for groups/maintenance). Anything not listed
# here — internal notes, healthcheck targets, webhook URLs, history — can
# never reach the snapshot or the static HTML.
VIEWER_ITEM_FIELDS = (
    "id", "name", "status", "label", "notes", "show_notes",
    "group_name", "maintenance", "maintenance_title",
    "publish_latency", "uptime_30", "uptime_90", "latency_svg",
)

# Viewer-facing incident fields (C1). Updates expose only body + timestamp.
VIEWER_INCIDENT_FIELDS = (
    "id", "title", "status", "status_label", "affected_services",
    "next_update_at", "created_at", "updated_at", "resolved_at",
)
# Viewer-facing maintenance fields (C2).
VIEWER_MAINTENANCE_FIELDS = (
    "id", "title", "description", "starts_at", "ends_at",
    "affected_services", "state",
)


def viewer_item(item, active_maintenance=None, now=None, reliability=None) -> dict:
    """Project one status row onto the viewer allowlist.

    A note on a green service is internal: the page hides it with CSS but it
    must not be in the HTML source either, so its notes are dropped here and
    ``show_notes`` is False. Notes on degraded/red services are the published
    ones. No other column or extra key is copied.

    During an active maintenance window covering the service, the row is
    shown in the maintenance state with the window title.
    """
    status = item["status"]
    has_notes_key = hasattr(item, "keys") and "notes" in item.keys()
    notes = ((item["notes"] or "").strip() if has_notes_key else "")
    published = status != "green" and bool(notes)
    group_name = ""
    if has_notes_key and "group_name" in item.keys():
        group_name = item["group_name"] or ""
    win = None
    if active_maintenance:
        try:
            for window in active_maintenance:
                if (window.get("state") == "active"
                        and item["name"] in window.get("affected_services", [])):
                    win = window
                    break
        except Exception:
            win = None
    publish_latency = False
    if has_notes_key and "publish_latency" in item.keys():
        publish_latency = bool(item["publish_latency"])
    rel = reliability or {}
    row = {
        "id": item["id"],
        "name": item["name"],
        "status": status,
        "label": "Maintenance" if win else STATUS_LABELS.get(status, "Outage"),
        "notes": notes if published else "",
        "show_notes": published,
        "group_name": group_name,
        "maintenance": bool(win),
        "maintenance_title": win["title"] if win else "",
        "publish_latency": publish_latency,
        "uptime_30": rel.get("uptime_30"),
        "uptime_90": rel.get("uptime_90"),
        "latency_svg": (rel.get("latency_svg", "") if publish_latency else ""),
    }
    return {k: row[k] for k in VIEWER_ITEM_FIELDS}


def viewer_incident(incident: dict) -> dict:
    """Project an incident (with updates) onto the viewer allowlist."""
    out = {k: incident.get(k) for k in VIEWER_INCIDENT_FIELDS}
    out["affected_services"] = list(incident.get("affected_services") or [])
    out["updates"] = [
        {"body": str(u.get("body") or ""), "created_at": u.get("created_at") or ""}
        for u in (incident.get("updates") or [])
    ]
    return out


def viewer_maintenance(window: dict) -> dict:
    out = {k: window.get(k) for k in VIEWER_MAINTENANCE_FIELDS}
    out["affected_services"] = list(window.get("affected_services") or [])
    return out


def build_snapshot_from_live(generated_at: str | None = None,
                             generated_iso: str | None = None,
                             stale_after_seconds: int | None = None,
                             reload_seconds: int | None = None) -> dict:
    """Gather the static-page snapshot from current app state (I/O lives here)."""
    from flask import current_app

    from statuspage.config import get_logo_local_path, get_page_title
    from statuspage.services import get_all_status_items

    if stale_after_seconds is None or reload_seconds is None:
        try:
            from statuspage.publish import get_config as _publish_config
            pcfg = _publish_config()
        except Exception:
            pcfg = {}
        if stale_after_seconds is None:
            stale_after_seconds = pcfg.get("stale_after_seconds", 900)
        if reload_seconds is None:
            reload_seconds = pcfg.get("reload_seconds", 60)

    from statuspage import groups as groups_mod
    from statuspage import incidents as incidents_mod
    from statuspage import maintenance as maintenance_mod

    now_dt = dt.datetime.now(dt.timezone.utc)
    windows = [viewer_maintenance(w) for w in
               maintenance_mod.active_and_upcoming(now_dt)]
    from statuspage.db import get_connection
    from statuspage import rollups as rollups_mod
    conn = get_connection()
    try:
        items = [
            viewer_item(it, windows, now_dt,
                        rollups_mod.reliability_for_service(conn, it["name"], now_dt))
            for it in get_all_status_items()
        ]
    finally:
        try:
            from flask import has_request_context
            if not has_request_context():
                conn.close()
        except Exception:
            pass
    incident_rows = [viewer_incident(i) for i in
                     incidents_mod.list_recent_incidents(limit=10)]
    groups = groups_mod.grouped_items(items)

    static_dir = Path(current_app.root_path) / "static"
    css_path = static_dir / "css" / "style.css"
    css_content = css_path.read_text(encoding="utf-8") if css_path.exists() else ""

    logo_b64 = ""
    logo_mime = ""
    logo_path = get_logo_local_path()
    if logo_path is not None:
        logo_b64 = base64.b64encode(logo_path.read_bytes()).decode("ascii")
        logo_mime = logo_mime_type(logo_path)

    now = dt.datetime.now(dt.timezone.utc)
    return {
        "title": get_page_title(),
        "items": items,
        "groups": groups,
        "incidents": incident_rows,
        "maintenance": windows,
        "overall": _overall_badge(items),
        "css": css_content,
        "logo_b64": logo_b64,
        "logo_mime": logo_mime,
        "generated_at": generated_at or now.strftime("%Y-%m-%d %H:%M:%S UTC"),
        "generated_iso": generated_iso or now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "stale_after_seconds": int(stale_after_seconds),
        "reload_seconds": int(reload_seconds),
    }


def render_static_page(snapshot: dict) -> str:
    """Render ``snapshot`` to standalone HTML. Pure: no I/O, no clock."""
    template = _environment().get_template("static_page.html")
    items = snapshot["items"]
    groups = snapshot.get("groups")
    if not groups:
        groups = [{"name": "", "owner": "", "contact_url": "", "items": items}]
    return template.render(
        title=snapshot["title"],
        items=items,
        groups=groups,
        incidents=snapshot.get("incidents") or [],
        maintenance=snapshot.get("maintenance") or [],
        overall=snapshot["overall"],
        css=snapshot["css"],
        logo_b64=snapshot.get("logo_b64", ""),
        logo_mime=snapshot.get("logo_mime", ""),
        generated_at=snapshot["generated_at"],
        generated_iso=snapshot.get("generated_iso", ""),
        stale_after_seconds=snapshot.get("stale_after_seconds", 900),
        reload_seconds=snapshot.get("reload_seconds", 60),
   )

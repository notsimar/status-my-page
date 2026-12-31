"""Public read routes (no admin decorator; admin_only gates them in app.py)."""
from __future__ import annotations

from flask import abort, jsonify, render_template, session

from statuspage.auth import get_csrf
from statuspage.config import (
    admin_only, healthchecks_enabled, history_enabled,
)
from statuspage.routes_common import _valid_item_id
from statuspage.services import get_all_status_items, get_item_history


def status_page():
    from statuspage import groups as groups_mod
    from statuspage import incidents as incidents_mod
    from statuspage import maintenance as maintenance_mod
    import datetime as _dt

    from statuspage import rollups as rollups_mod
    from statuspage.db import get_connection

    raw_items = get_all_status_items()
    now = _dt.datetime.now(_dt.timezone.utc)
    db_conn = get_connection()
    windows = maintenance_mod.active_and_upcoming(now)
    items = []
    for row in raw_items:
        item = dict(row) if not isinstance(row, dict) else dict(row)
        win = None
        for window in windows:
            if window["state"] == "active" and item["name"] in window["affected_services"]:
                win = window
                break
        item["maintenance"] = bool(win)
        item["maintenance_title"] = win["title"] if win else ""
        item.setdefault("group_name", "")
        item.setdefault("publish_latency", 0)
        try:
            rel = rollups_mod.reliability_for_service(db_conn, item["name"], now)
        except Exception:
            rel = {}
        item["uptime_30"] = rel.get("uptime_30")
        item["uptime_90"] = rel.get("uptime_90")
        item["latency_svg"] = rel.get("latency_svg", "")
        items.append(item)
    grouped = groups_mod.grouped_items(items)
    incidents = incidents_mod.list_recent_incidents(limit=10)

    is_admin = session.get("admin", False)
    csrf = get_csrf() if is_admin else ""
    from statuspage.config import get_logo_url, get_page_title
    if admin_only() and not is_admin:
        # P7: anonymous visitors get only the login page (no status data).
        return render_template("login.html", page_title=get_page_title())
    return render_template(
        "index.html", items=items, groups=grouped, incidents=incidents,
        maintenance=windows,
        session_admin=is_admin, csrf_token=csrf,
        history_enabled=history_enabled(), healthchecks_enabled=healthchecks_enabled(),
        admin_only=admin_only(), logo_url=get_logo_url(), page_title=get_page_title()
    )


def api_history(item_id: int):
    """Return history for a service. Public read — anyone can see status timeline.

    Respect the admin-configurable history_enabled setting; when disabled
    the endpoint 404s so the timeline is unreachable, not just hidden.
    """
    if not _valid_item_id(item_id):
        abort(404)
    if not history_enabled():
        abort(404)
    result = get_item_history(item_id)
    if result is None:
        abort(404)
    return jsonify(result)


def api_status_public():
    """Lightweight public status list for auto-refresh polling.

    Returns id/name/status/notes only — no history, no admin detail.
    Notes are included so open note panes stay in sync for visitors.
    """
    items = get_all_status_items()
    return jsonify([
        {"id": it["id"], "name": it["name"],
         "status": it["status"],
         "notes": it["notes"] if "notes" in it.keys() else ""}
        for it in items
    ])


def api_settings_status():
    """Public: current UI settings so the template/JS render the right state.

    ``history_enabled`` controls the per-service history timeline (public
    read visibility + API reachability).
    ``healthchecks_enabled`` controls background healthcheck execution.
    """
    return jsonify({
        "history_enabled": history_enabled(),
        "healthchecks_enabled": healthchecks_enabled(),
        "admin_only": admin_only(),
    })


def register(app):
    app.add_url_rule("/", "status_page", status_page)
    app.add_url_rule("/api/history/<int:item_id>", "api_history", api_history)
    app.add_url_rule("/api/status", "api_status_public", api_status_public, methods=["GET"])
    app.add_url_rule("/api/settings", "api_settings_status", api_settings_status, methods=["GET"])

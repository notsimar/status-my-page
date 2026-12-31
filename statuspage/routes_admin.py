"""Admin mutation and settings routes (all behind require_admin)."""
from __future__ import annotations

import re
import sqlite3

from flask import jsonify, request

from input_filter import (
    InputRejected, validate_int_param, validate_json_data, validate_name,
    validate_notes,
)
from statuspage import slack as slack_mod
from statuspage.auth import require_admin
from statuspage.config import _load_settings, _save_settings, _save_slack
from statuspage.routes_common import _valid_item_id
from statuspage.services import (
    add_item, clear_item_history, delete_item, rename_item, reorder_items,
    toggle_item, update_notes,
)


@require_admin()
def api_history_clear(item_id: int):
    """Clear all history entries for a service. Admin + CSRF only.

    The history feature setting does NOT gate this (an admin may want to wipe
    the timeline while the public view is disabled); the button simply only
    renders when it's enabled. Returns how many rows were removed.
    """
    if not _valid_item_id(item_id):
        return jsonify(error="Not found"), 404
    removed = clear_item_history(item_id)
    if removed is None:
        return jsonify(error="Not found"), 404
    return jsonify(ok=True, removed=removed)


@require_admin()
def api_toggle(item_id: int):
    if not _valid_item_id(item_id):
        return jsonify(error="Service not found"), 404
    result = toggle_item(item_id)
    if result is None:
        return jsonify(error="Service not found"), 404
    return jsonify(result)


@require_admin()
def api_rename(item_id: int):
    data = validate_json_data(request.get_json(silent=True))
    name = validate_name(data.get("name", ""), "name")
    if not _valid_item_id(item_id):
        return jsonify(error="Not found"), 404
    ok, msg = rename_item(item_id, name)
    if not ok:
        status_code = 404 if msg == "Not found" else 409
        return jsonify(error=msg), status_code
    return jsonify(ok=True)


@require_admin()
def api_notes(item_id: int):
    data = validate_json_data(request.get_json(silent=True))
    # A missing key used to mean "clear the note": any client that forgot the
    # field silently erased it. Emptying is still possible with {"notes": ""}.
    if "notes" not in data:
        return jsonify(error="notes is required"), 400
    notes = validate_notes(data.get("notes", ""), "notes")
    if not _valid_item_id(item_id):
        return jsonify(error="Service not found"), 404
    if not update_notes(item_id, notes):
        return jsonify(error="Service not found"), 404
    return jsonify(ok=True)


@require_admin()
def api_add():
    data = validate_json_data(request.get_json(silent=True))
    name = validate_name(data.get("name", ""), "name")
    try:
        item = add_item(name)
        return jsonify(item=item)
    except sqlite3.IntegrityError:
        return jsonify(error="Item already exists"), 409


@require_admin()
def api_delete(item_id: int):
    if not _valid_item_id(item_id):
        return jsonify(error="Not found"), 404
    name = delete_item(item_id)
    if name is None:
        return jsonify(error="Not found"), 404
    return jsonify(ok=True, name=name)


@require_admin()
def api_reorder():
    data = validate_json_data(request.get_json(silent=True))
    raw_order = data.get("order", {})
    if not isinstance(raw_order, dict):
        raise InputRejected("order must be an object", "order")
    order_map = {validate_int_param(k, "key"): validate_int_param(v, "value") for k, v in raw_order.items()}
    reorder_items(order_map)
    return jsonify(ok=True)


@require_admin()
def api_slack_status():
    """Admin: current Slack integration state (webhook masked)."""
    return jsonify(slack_mod.public_config())


@require_admin()
def api_slack_update():
    """Toggle Slack notifications and/or set the webhook URL.

    ``POST /api/slack`` with JSON ``{"enabled": bool}`` and optionally
    ``{"webhook_url": "https://hooks.slack.com/services/..."}``,
    ``{"channel": "#ops"}``. Persists to config.yaml ``slack: ...``.
    The full webhook token is never returned to the client.
    """
    data = validate_json_data(request.get_json(silent=True))
    if not isinstance(data, dict):
        return jsonify(error="Invalid JSON"), 400

    conf = slack_mod.get_slack_config()
    changed = False

    if "webhook_url" in data:
        wh = str(data.get("webhook_url") or "").strip()
        if wh and not (wh.startswith("https://hooks.slack.com/")
                       or wh.startswith("https://")):
            return jsonify(error="webhook_url must be an https URL"), 400
        conf["webhook_url"] = wh[:512]
        changed = True
    if "channel" in data:
        ch = str(data.get("channel") or "").strip()
        if ch and not INPUT_CHANNEL_RE.match(ch):
            return jsonify(error="channel must match name, #name or @user"), 400
        conf["channel"] = ch[:80]
        changed = True
    if "clear_queue" in data and data.get("clear_queue") is True:
        removed = slack_mod.clear_queue()
    else:
        removed = 0
    if "enabled" in data:
        if not isinstance(data.get("enabled"), bool):
            return jsonify(error="enabled must be a boolean"), 400
        conf["enabled"] = data["enabled"]
        changed = True

    if changed:
        _save_slack({"enabled": conf["enabled"],
                     "webhook_url": conf["webhook_url"],
                     "channel": conf["channel"],
                     "max_queue": conf["max_queue"]})

    out = slack_mod.public_config()
    if removed:
        out["cleared"] = removed
    return jsonify(ok=True, **out)


# Matches optional # or @ prefix then a valid Slack channel/user name.
INPUT_CHANNEL_RE = re.compile(r"^[#@]?[a-z0-9][a-z0-9._-]{0,78}$", re.IGNORECASE)


@require_admin()
def api_settings_update():
    """Update UI settings. Admin only.

    ``POST /api/settings`` with JSON ``{"history_enabled": bool}`` and/or
    ``{"healthchecks_enabled": bool}``.
    Persists to config.yaml ``settings: ...``.
    """
    data = validate_json_data(request.get_json(silent=True))
    if not isinstance(data, dict):
        return jsonify(error="Invalid JSON"), 400

    if ("history_enabled" not in data and "healthchecks_enabled" not in data
            and "admin_only" not in data):
        return jsonify(error="history_enabled, healthchecks_enabled or admin_only is required"), 400

    settings = _load_settings()
    res = {"ok": True}

    if "history_enabled" in data:
        enabled = data.get("history_enabled")
        if not isinstance(enabled, bool):
            return jsonify(error="history_enabled must be a boolean"), 400
        settings["history_enabled"] = enabled
        res["history_enabled"] = enabled

    if "healthchecks_enabled" in data:
        hc_enabled = data.get("healthchecks_enabled")
        if not isinstance(hc_enabled, bool):
            return jsonify(error="healthchecks_enabled must be a boolean"), 400
        settings["healthchecks_enabled"] = hc_enabled
        res["healthchecks_enabled"] = hc_enabled

    if "admin_only" in data:
        locked = data.get("admin_only")
        if not isinstance(locked, bool):
            return jsonify(error="admin_only must be a boolean"), 400
        settings["admin_only"] = locked
        res["admin_only"] = locked

    _save_settings(settings)
    return jsonify(res)


def register(app):
    app.add_url_rule("/api/history/<int:item_id>/clear", "api_history_clear",
                     api_history_clear, methods=["POST"])
    app.add_url_rule("/api/toggle/<int:item_id>", "api_toggle", api_toggle, methods=["POST"])
    app.add_url_rule("/api/rename/<int:item_id>", "api_rename", api_rename, methods=["POST"])
    app.add_url_rule("/api/notes/<int:item_id>", "api_notes", api_notes, methods=["POST"])
    app.add_url_rule("/api/add", "api_add", api_add, methods=["POST"])
    app.add_url_rule("/api/delete/<int:item_id>", "api_delete", api_delete, methods=["POST"])
    app.add_url_rule("/api/reorder", "api_reorder", api_reorder, methods=["POST"])
    app.add_url_rule("/api/slack", "api_slack_status", api_slack_status, methods=["GET"])
    app.add_url_rule("/api/slack", "api_slack_update", api_slack_update, methods=["POST"])
    app.add_url_rule("/api/settings", "api_settings_update", api_settings_update, methods=["POST"])

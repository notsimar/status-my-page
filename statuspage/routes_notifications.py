"""Webhook / email notification settings routes."""
from __future__ import annotations

from flask import jsonify, request

from input_filter import validate_json_data
from statuspage.auth import require_admin


# ── Webhook / email notifications ───────────────────────────────────

@require_admin()
def api_notifications_status():
    """Admin: webhook + email configuration with secrets redacted."""
    from statuspage import notify as notify_mod

    return jsonify(notify_mod.public_config())


@require_admin()
def api_notifications_update():
    """Admin: update webhook and/or SMTP relay settings.

    ``POST /api/notifications`` accepting::

        {"webhook": {"enabled": bool, "url": str, "secret": str,
                     "clear_secret": true},
         "email":   {"enabled": bool,
                     "relay": {"host","port","security","username",
                               "password","from_addr","clear_password": true},
                     "recipients": "a@x,b@y"},
         "clear_queue": true}

    The relay password is write-only: omitting it keeps the stored value, and
    it is never echoed back. Validation failures return 400 with a reason.
    """
    from statuspage import notify as notify_mod

    data = validate_json_data(request.get_json(silent=True))
    if not isinstance(data, dict):
        return jsonify(error="Invalid JSON"), 400

    conf = notify_mod.get_config()
    try:
        wh = data.get("webhook")
        if isinstance(wh, dict):
            if "url" in wh:
                conf["webhook"]["url"] = notify_mod.normalize_webhook_url(wh["url"])
            if "secret" in wh:
                conf["webhook"]["secret"] = str(wh["secret"] or "")[:256]
            if wh.get("clear_secret") is True:
                conf["webhook"]["secret"] = ""
            if "enabled" in wh:
                if not isinstance(wh["enabled"], bool):
                    return jsonify(error="webhook.enabled must be a boolean"), 400
                conf["webhook"]["enabled"] = wh["enabled"]

        em = data.get("email")
        if isinstance(em, dict):
            relay_in = em.get("relay")
            if isinstance(relay_in, dict):
                norm = notify_mod.normalize_relay(relay_in)
                password = relay_in.get("password")
                for key, value in norm.items():
                    conf["email"]["relay"][key] = value
                # Write-only field: absent/empty keeps the stored password.
                if isinstance(password, str) and password != "":
                    conf["email"]["relay"]["password"] = password[:256]
                if relay_in.get("clear_password") is True:
                    conf["email"]["relay"]["password"] = ""
            if "recipients" in em:
                conf["email"]["recipients"] = notify_mod.normalize_recipients(
                    em["recipients"])
            if "enabled" in em:
                if not isinstance(em["enabled"], bool):
                    return jsonify(error="email.enabled must be a boolean"), 400
                conf["email"]["enabled"] = em["enabled"]

        notify_mod.save_config(conf)
    except notify_mod.NotifyError as exc:
        return jsonify(error=str(exc)), 400

    removed = notify_mod.clear_queue() if data.get("clear_queue") is True else 0
    out = notify_mod.public_config()
    if removed:
        out["cleared"] = removed
    return jsonify(ok=True, **out)


@require_admin()
def api_notifications_test():
    """Admin: send one synthetic event to every enabled channel, synchronously.

    Blocking on purpose — the operator is waiting for the verdict, and both
    transports carry their own short timeouts.
    """
    from statuspage import notify as notify_mod

    return jsonify(ok=True, results=notify_mod.send_test())


# ── Announcement distribution list (C5) ────────────────────────────

@require_admin()
def api_announcements_status():
    from statuspage import announcements as ann_mod

    return jsonify(ann_mod.public_config())


@require_admin()
def api_announcements_update():
    from statuspage import announcements as ann_mod

    data = request.get_json(silent=True)
    try:
        ann_mod.save_config(data if isinstance(data, dict) else {})
    except ann_mod.AnnouncementError as exc:
        return jsonify(error=str(exc)), 400
    return jsonify(ok=True, **ann_mod.public_config())


def register(app):
    app.add_url_rule("/api/notifications", "api_notifications_status",
                     api_notifications_status, methods=["GET"])
    app.add_url_rule("/api/notifications", "api_notifications_update",
                     api_notifications_update, methods=["POST"])
    app.add_url_rule("/api/notifications/test", "api_notifications_test",
                     api_notifications_test, methods=["POST"])
    app.add_url_rule("/api/announcements", "api_announcements_status",
                     api_announcements_status, methods=["GET"])
    app.add_url_rule("/api/announcements", "api_announcements_update",
                     api_announcements_update, methods=["POST"])

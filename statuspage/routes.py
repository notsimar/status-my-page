#!/usr/bin/env python3
"""HTTP routes for status-my-page."""
from __future__ import annotations
import sqlite3
from flask import jsonify, render_template, session, request, abort, Response

import healthcheck as hc_module  # shared validation helpers
from statuspage.auth import (
    login_route,
    logout_route,
    auth_check_route,
    csrf_token_route,
    require_admin,
    get_csrf,
)
from statuspage.healthcheck import (
    get_configured_healthchecks,
    run_healthchecks_once,
    is_configured as get_configured_healthchecks_module_state,
)
from statuspage.services import (
    get_all_status_items,
    toggle_item,
    rename_item,
    reorder_items,
    update_notes,
    add_item,
    delete_item,
    get_item_history,
    clear_item_history,
)
from statuspage.config import (
    HEALTHCHECKS_CFG_LOCK,
    _load_healthchecks, _save_healthchecks,
    _load_settings, _save_settings, history_enabled, healthchecks_enabled,
    admin_only, config_write_lock,
)
from statuspage import slack as slack_mod
from statuspage.config import _save_slack
from statuspage.db import get_connection
import re
from input_filter import InputRejected, validate_json_data, validate_name, validate_notes, validate_int_param


# ── Public routes ───────────────────────────────────────────────────

# Route converters (``<int:item_id>``) accept arbitrary-precision integers, but
# SQLite binds 64-bit ints only: anything larger raises OverflowError inside the
# query and Flask turns it into an HTML 500, which no API client can parse.
# Reject out-of-range ids before they reach the database.
_SQLITE_INT_MAX = 2 ** 63 - 1


def _valid_item_id(item_id: int) -> bool:
    return 0 <= item_id <= _SQLITE_INT_MAX


def status_page():
    items = get_all_status_items()
    is_admin = session.get("admin", False)
    csrf = get_csrf() if is_admin else ""
    from statuspage.config import get_logo_url, get_page_title
    if admin_only() and not is_admin:
        # P7: anonymous visitors get only the login page (no status data).
        return render_template("login.html", page_title=get_page_title())
    return render_template(
        "index.html", items=items, session_admin=is_admin, csrf_token=csrf,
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


def _redact_healthcheck(d: dict) -> dict:
    """Strip internal targets from a healthcheck for public display.

    A public visitor sees the check name, type, and tuning numbers —
    never the url/host/port/soap_action (internal network topology), nor
    the keyword lists that would expose how this page interprets vendor
    feeds. Admins get the full object via the gated view.
    """
    safe = {
        "type": d.get("type", ""),
        "interval": d.get("interval"),
        "timeout": d.get("timeout"),
        "retries": d.get("retries"),
    }
    if d.get("service"):
        safe["service"] = d["service"]
    # healthy_codes are public: they are HTTP status codes, not topology
    if d.get("healthy_codes"):
        safe["healthy_codes"] = sorted(d["healthy_codes"])
    return safe


def api_healthchecks():
    """List configured healthchecks.

    Admins get the full config (the admin panel needs url/host/port to render
    and edit). Everyone else gets a redacted summary — the endpoint is
    reachable without auth, and probe targets are internal-network detail.

    Returns an empty payload (not 500) when healthchecking is disabled via
    STATUS_DISABLE_HEALTHCHECKS — the admin panel renders its empty state.
    """
    if not get_configured_healthchecks_module_state():
        return jsonify({})
    hc = get_configured_healthchecks()
    if session.get("admin"):
        return jsonify(hc)
    return jsonify({name: _redact_healthcheck(d) for name, d in hc.items()})


# Static HTML export moved to statuspage/routes_static.py

# These are just re-exports
login = login_route
logout = logout_route
auth_check = auth_check_route
api_csrf = csrf_token_route


# ── Admin routes ────────────────────────────────────────────────────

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
def api_healthcheck_run():
    """Trigger a one-shot healthcheck run for all services. Admin only.

    Returns 409 with a clear message when the healthcheck module is disabled
    (STATUS_DISABLE_HEALTHCHECKS=1) instead of an unhandled 500.
    """
    if not get_configured_healthchecks_module_state():
        return jsonify(error="Healthchecks are disabled on this deployment "
                             "(STATUS_DISABLE_HEALTHCHECKS is set)."), 409
    results = run_healthchecks_once()
    return jsonify(results)


@require_admin()
def api_reorder():
    data = validate_json_data(request.get_json(silent=True))
    raw_order = data.get("order", {})
    if not isinstance(raw_order, dict):
        raise InputRejected("order must be an object", "order")
    order_map = {validate_int_param(k, "key"): validate_int_param(v, "value") for k, v in raw_order.items()}
    reorder_items(order_map)
    return jsonify(ok=True)


# ── Healthcheck Admin Routes ────────────────────────────────────────

VALID_HC_TYPES = ["curl", "ping", "tcp", "soap"]

# Probe fields owned by each check type. On a type change, every field not in
# the new type's set is dropped, so a tcp -> curl switch cannot leave host/port
# behind. Fields absent from every set here (type, service, interval, timeout,
# retries, name) are universal and always survive.
PROBE_FIELDS_BY_TYPE = {
    "curl": {"url", "healthy_codes", "failure_keyword", "degraded_keyword"},
    "soap": {"url", "healthy_codes", "failure_keyword", "degraded_keyword",
             "soap_action", "body", "expected_string"},
    "ping": {"host"},
    "tcp": {"host", "port"},
}
ALL_PROBE_FIELDS = set().union(*PROBE_FIELDS_BY_TYPE.values())
# Numeric bounds: (field, min, max) for admin-supplied tuning values
HC_NUMERIC_BOUNDS = [
    ("interval", 1, 3600),
    ("timeout", 1, 300),
    ("retries", 1, 10),
]


def _clean_healthy_codes(raw) -> tuple[list[int] | None, str | None]:
    """Sanitize healthy_codes input.

    Returns (codes, error). codes is None when the input was absent; an
    empty list means "clear existing". Out-of-range or non-numeric entries
    are dropped (mirrors _parse_healthchecks, which falls back to {200}
    when the set ends up empty).
    """
    if raw is None:
        return None, None
    if not isinstance(raw, list):
        return None, "healthy_codes must be an array"
    codes = []
    for c in raw:
        try:
            code = int(c)
        except (TypeError, ValueError):
            continue
        if 100 <= code <= 599:
            codes.append(code)
    return codes, None


def _validate_host(raw) -> tuple[str | None, str | None]:
    """Validate a ping/tcp host. Returns (host, error)."""
    if not isinstance(raw, str) or not raw.strip():
        return None, "host is required"
    host = raw.strip()
    if not hc_module._safe_host(host):
        return None, "invalid host"
    return host, None


def _validate_url(raw) -> tuple[str | None, str | None]:
    """Validate a curl/soap URL. Returns (url, error)."""
    if not isinstance(raw, str) or not raw.strip():
        return None, "url is required for curl/soap type"
    url = raw.strip()
    if not hc_module._safe_url(url):
        return None, "url must be http:// or https:// with a valid hostname"
    return url, None


def _validate_numeric_fields(data: dict) -> tuple[dict[str, int], str | None]:
    """Extract and bound-check interval/timeout/retries. Returns (fields, error)."""
    fields: dict[str, int] = {}
    for field, min_val, max_val in HC_NUMERIC_BOUNDS:
        val = data.get(field)
        if val is None:
            continue
        if isinstance(val, bool):
            return fields, f"{field} must be an integer"
        # int(2.9) silently truncates to 2; a typo must not quietly change the
        # probe interval or timeout budget.
        if isinstance(val, float) and not val.is_integer():
            return fields, f"{field} must be an integer"
        try:
            val = int(val)
        except (TypeError, ValueError):
            return fields, f"{field} must be an integer"
        if not (min_val <= val <= max_val):
            return fields, f"{field} must be between {min_val} and {max_val}"
        fields[field] = val
    return fields, None


@require_admin()
def api_healthchecks_create():
    """Create a new healthcheck configuration."""
    data = validate_json_data(request.get_json(silent=True))

    # Validate required fields
    name = validate_name(data.get("name", ""), "name")
    # Healthchecks are addressed by name in the URL; the ``<string:name>``
    # converter cannot match a slash (even percent-encoded), so a name
    # containing one could be created and then never updated or deleted.
    if "/" in name:
        return jsonify(error="name must not contain '/' (healthchecks are addressed by name in the URL)"), 400
    raw_type = data.get("type") or ""
    if not isinstance(raw_type, str):
        raw_type = ""
    check_type = raw_type.strip().lower()

    # Validate type
    if check_type and check_type not in VALID_HC_TYPES:
        return jsonify(error=f"invalid type, must be one of: {', '.join(VALID_HC_TYPES)}"), 400

    # Auto-detect type from payload when omitted (mirrors _parse_healthchecks).
    # A healthcheck with no probe target at all is dead config — reject it.
    if not check_type:
        has_url = isinstance(data.get("url"), str) and data["url"].strip()
        has_host = isinstance(data.get("host"), str) and data["host"].strip()
        has_soap = bool(
            (isinstance(data.get("soap_action"), str) and data["soap_action"].strip())
            or (isinstance(data.get("body"), str) and data["body"].strip())
        )
        if has_soap:
            check_type = "soap"
        elif has_host and data.get("port") is not None:
            check_type = "tcp"
        elif has_host:
            check_type = "ping"
        elif has_url:
            check_type = "curl"
        else:
            return jsonify(error="missing probe target (url or host, or soap_action/body)"), 400

    # Build healthcheck config based on type
    hc_config: dict = {}
    if check_type:
        hc_config["type"] = check_type

    if check_type in ("curl", "soap"):
        url, err = _validate_url(data.get("url", ""))
        if err:
            return jsonify(error=err), 400
        hc_config["url"] = url

        if check_type == "soap":
            soap_action = data.get("soap_action", "").strip()
            if soap_action:
                hc_config["soap_action"] = soap_action
            body = data.get("body", "").strip()
            if body:
                hc_config["body"] = body
            expected_string = data.get("expected_string", "").strip()
            if expected_string:
                hc_config["expected_string"] = expected_string

        failure_keyword = data.get("failure_keyword", "").strip()
        if failure_keyword:
            hc_config["failure_keyword"] = failure_keyword
        degraded_keyword = data.get("degraded_keyword", "").strip()
        if degraded_keyword:
            hc_config["degraded_keyword"] = degraded_keyword

        codes, err = _clean_healthy_codes(data.get("healthy_codes"))
        if err:
            return jsonify(error=err), 400
        if codes:
            hc_config["healthy_codes"] = codes

    elif check_type == "ping":
        host, err = _validate_host(data.get("host", ""))
        if err:
            return jsonify(error=err), 400
        hc_config["host"] = host

    elif check_type == "tcp":
        host, err = _validate_host(data.get("host", ""))
        if err:
            return jsonify(error=err), 400
        hc_config["host"] = host

        port = data.get("port")
        if port is None:
            return jsonify(error="port is required for tcp type"), 400
        if isinstance(port, bool):
            return jsonify(error="port must be an integer"), 400
        if isinstance(port, float) and not port.is_integer():
            return jsonify(error="port must be an integer"), 400
        try:
            port = int(port)
        except (TypeError, ValueError):
            return jsonify(error="port must be an integer"), 400
        if not (1 <= port <= 65535):
            return jsonify(error="port must be between 1 and 65535"), 400
        hc_config["port"] = port

    # Optional target service linking (defaults to check name if omitted).
    # Validated like any display name: it is written into config.yaml and
    # rendered in the admin table, and it was previously an unbounded string.
    service = str(data.get("service", "")).strip()
    if service:
        hc_config["service"] = validate_name(service, "service")

    numeric, err = _validate_numeric_fields(data)
    if err:
        return jsonify(error=err), 400
    hc_config.update(numeric)

    # Check for duplicate name (load-modify-save under lock so concurrent
    # admin requests can't lose updates)
    with HEALTHCHECKS_CFG_LOCK, config_write_lock():
        existing = _load_healthchecks()
        if name in existing:
            return jsonify(error="healthcheck with this name already exists"), 409

        # Save
        existing[name] = hc_config
        _save_healthchecks(existing)

    return jsonify(ok=True, name=name, config=hc_config)


@require_admin()
def api_healthchecks_update(name: str):
    """Update an existing healthcheck configuration.

    Partial semantics: only fields present in the payload are changed.
    Type change is full-replace — switching type discards old-type fields.
    """
    data = validate_json_data(request.get_json(silent=True))

    # Hold the lock across the entire load-validate-modify-save sequence
    with HEALTHCHECKS_CFG_LOCK, config_write_lock():
        return _apply_healthchecks_update(name, data)


def _apply_healthchecks_update(name: str, data: dict):
    """Apply an update payload to an existing healthcheck config.

    Caller MUST hold HEALTHCHECKS_CFG_LOCK.
    """
    existing = _load_healthchecks()
    if name not in existing:
        return jsonify(error="healthcheck not found"), 404

    hc_config = dict(existing[name])  # copy existing

    # Allow type change
    raw_type = data.get("type") or ""
    if not isinstance(raw_type, str):
        raw_type = ""
    check_type = raw_type.strip().lower()
    if check_type:
        if check_type not in VALID_HC_TYPES:
            return jsonify(error=f"invalid type, must be one of: {', '.join(VALID_HC_TYPES)}"), 400
        new_type = check_type
    else:
        new_type = hc_config.get("type", "")

    changed_type = bool(check_type) and new_type != hc_config.get("type")
    if changed_type:
        # Full replace: keep only name + tuning numbers (which are universal)
        hc_config = {k: vc for k, vc in hc_config.items() if k in ("interval", "timeout", "retries")}
    hc_config["type"] = new_type

    if new_type in ("curl", "soap"):
        url = data.get("url")
        if url is not None:
            url, err = _validate_url(url)
            if err:
                return jsonify(error=err), 400
            hc_config["url"] = url

        service = data.get("service")
        if service is not None:
            service = str(service).strip()
            if service:
                hc_config["service"] = validate_name(service, "service")
            elif "service" in hc_config:
                del hc_config["service"]

        for key in ("failure_keyword", "degraded_keyword"):
            val = data.get(key)
            if val is not None:
                val = str(val).strip()
                if val:
                    hc_config[key] = val
                elif key in hc_config:
                    del hc_config[key]

        if new_type == "soap":
            for key in ("soap_action", "body", "expected_string"):
                val = data.get(key)
                if val is not None:
                    val = str(val).strip()
                    if val:
                        hc_config[key] = val
                    elif key in hc_config:
                        del hc_config[key]

        codes, err = _clean_healthy_codes(data.get("healthy_codes"))
        if err:
            return jsonify(error=err), 400
        if codes is not None:
            if codes:
                hc_config["healthy_codes"] = codes
            elif "healthy_codes" in hc_config:
                del hc_config["healthy_codes"]

    elif new_type == "ping":
        host = data.get("host")
        if host is not None:
            host, err = _validate_host(host)
            if err:
                return jsonify(error=err), 400
            hc_config["host"] = host

    elif new_type == "tcp":
        host = data.get("host")
        if host is not None:
            host, err = _validate_host(host)
            if err:
                return jsonify(error=err), 400
            hc_config["host"] = host

        port = data.get("port")
        if port is not None:
            if isinstance(port, bool) or (isinstance(port, float) and not port.is_integer()):
                return jsonify(error="port must be an integer"), 400
            try:
                port = int(port)
            except (TypeError, ValueError):
                return jsonify(error="port must be an integer"), 400
            if not (1 <= port <= 65535):
                return jsonify(error="port must be between 1 and 65535"), 400
            hc_config["port"] = port

    numeric, err = _validate_numeric_fields(data)
    if err:
        return jsonify(error=err), 400
    hc_config.update(numeric)

    # Drop every probe field the new type does not own. Without this, a
    # tcp -> curl switch keeps host/port (or curl -> ping keeps url), leaving a
    # config that contradicts itself and a parser that reads whichever field it
    # looks for first. One ownership table replaces four overlapping pops.
    owned = PROBE_FIELDS_BY_TYPE.get(new_type, set())
    for field in ALL_PROBE_FIELDS - owned:
        hc_config.pop(field, None)

    # A type change wipes the old target, so the payload must supply a new one.
    # Without this check the endpoint stored a targetless entry, which
    # _parse_healthchecks then skips — the check would vanish from the worker
    # with no error anywhere. The create endpoint already rejects that shape;
    # update used to accept it silently.
    required_target = {"curl": "url", "soap": "url", "ping": "host", "tcp": "host"}[new_type]
    if not hc_config.get(required_target):
        return jsonify(error=f"changing type to '{new_type}' requires '{required_target}'"), 400
    if new_type == "tcp" and hc_config.get("port") is None:
        return jsonify(error="changing type to 'tcp' requires 'port'"), 400

    # Save
    existing[name] = hc_config
    _save_healthchecks(existing)

    return jsonify(ok=True, name=name, config=hc_config)


@require_admin()
def api_healthchecks_delete(name: str):
    """Delete a healthcheck configuration."""
    # Load-modify-save under lock so concurrent admin requests can't lose updates
    with HEALTHCHECKS_CFG_LOCK, config_write_lock():
        existing = _load_healthchecks()
        if name not in existing:
            return jsonify(error="healthcheck not found"), 404

        del existing[name]
        _save_healthchecks(existing)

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


# ── Per-check golden-signal metrics ─────────────────────────────────

def _metrics_window() -> int:
    """Parse the ?window=<minutes> parameter (upper bound applied in metrics)."""
    from constants import METRICS_WINDOW_DEFAULT_MIN

    raw = str(request.args.get("window", "")).strip()
    if not raw:
        return METRICS_WINDOW_DEFAULT_MIN
    window = validate_int_param(raw, "window")
    if window < 1:
        raise InputRejected("window must be at least 1 minute", "window")
    return window


@require_admin()
def api_metrics():
    """Per-check SRE golden signals as JSON (latency, traffic, errors, saturation).

    Admin-only: check names and service targets are internal topology, which
    the public /api/healthchecks view already redacts. ``window`` is minutes
    (default 60, capped in metrics.golden_signals); ``check`` narrows to one.
    """
    from statuspage.metrics import golden_signals

    window = _metrics_window()
    raw_check = request.args.get("check", "")
    check_name = validate_name(raw_check, "check") if str(raw_check).strip() else None

    return jsonify(golden_signals(get_connection(), window_minutes=window,
                                  check_name=check_name))


def metrics_prometheus():
    """Prometheus text exposition of the golden signals.

    Scrapers cannot carry an admin session + CSRF token, so this endpoint is
    gated by a static bearer token in ``STATUS_METRICS_TOKEN`` and is disabled
    (404, not 403) when that variable is unset — it stays invisible unless the
    operator opts in. Token comparison is timing-safe.
    """
    import hmac
    import os

    from statuspage.metrics import golden_signals, prometheus_text

    expected = (os.environ.get("STATUS_METRICS_TOKEN") or "").strip()
    if not expected:
        abort(404)

    sent = request.headers.get("Authorization", "") or ""
    if sent.lower().startswith("bearer "):
        sent = sent[7:].strip()
    if not hmac.compare_digest(sent, expected):
        abort(403)

    body = prometheus_text(golden_signals(get_connection(),
                                          window_minutes=_metrics_window()))
    return Response(body, mimetype="text/plain; version=0.0.4; charset=utf-8")
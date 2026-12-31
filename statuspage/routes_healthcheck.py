"""Healthcheck admin routes (list/redact, run, CRUD, validators)."""
from __future__ import annotations

from flask import jsonify, request, session

import healthcheck as hc_module  # shared validation helpers
from input_filter import validate_json_data, validate_name
from statuspage.auth import require_admin
from statuspage.config import (
    HEALTHCHECKS_CFG_LOCK, _load_healthchecks, _save_healthchecks,
    config_write_lock,
)
from statuspage.healthcheck import (
    get_configured_healthchecks, run_healthchecks_once,
    is_configured as get_configured_healthchecks_module_state,
)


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


def register(app):
    app.add_url_rule("/api/healthchecks", "api_healthchecks", api_healthchecks)
    app.add_url_rule("/api/healthchecks", "api_healthchecks_create",
                     api_healthchecks_create, methods=["POST"])
    app.add_url_rule("/api/healthchecks/<string:name>", "api_healthchecks_update",
                     api_healthchecks_update, methods=["PUT"])
    app.add_url_rule("/api/healthchecks/<string:name>", "api_healthchecks_delete",
                     api_healthchecks_delete, methods=["DELETE"])
    app.add_url_rule("/api/healthcheck/run", "api_healthcheck_run",
                     api_healthcheck_run, methods=["POST"])

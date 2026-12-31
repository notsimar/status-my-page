"""Publishing API routes (Phase 1 P5).

Admin-only endpoints behind the Publishing panel:
  GET  /api/publish          — status (last success/error/pending, pause, dest)
  POST /api/publish/now      — render and push immediately
  POST /api/publish/pause    — pause/resume automatic publishing
  GET  /api/publish/preview  — render current state as standalone HTML
                               (preview CSP allows the inline page scripts)
"""
from __future__ import annotations

import datetime as dt

from flask import Response, jsonify, request

from statuspage import publish as publish_mod
from statuspage.auth import require_admin


def _iso(ts) -> str | None:
    try:
        value = float(ts)
    except (TypeError, ValueError):
        return None
    if value <= 0:
        return None
    return dt.datetime.fromtimestamp(value, tz=dt.timezone.utc).strftime(
        "%Y-%m-%d %H:%M:%S UTC")


@require_admin(require_csrf=False, require_rate_limit=False)
def api_publish_status():
    cfg = publish_mod.get_config()
    state = publish_mod.load_state()
    try:
        _snap, fp = publish_mod.current_fingerprint()
        pending = fp != state.get("last_hash", "")
    except Exception:
        pending = True
    return jsonify(
        enabled=cfg["enabled"],
        paused=cfg["paused"],
        configured=publish_mod.is_configured(cfg),
        destination=publish_mod.describe_destination(cfg["destination"]),
        last_success=_iso(state.get("last_success")),
        last_attempt=_iso(state.get("last_attempt")),
        last_error=state.get("last_error", ""),
        consecutive_failures=int(state.get("consecutive_failures") or 0),
        alert_state=state.get("alert_state", "ok"),
        pending=pending,
        heartbeat_seconds=cfg["heartbeat_seconds"],
        stale_after_seconds=cfg["stale_after_seconds"],
    )


@require_admin()
def api_publish_now():
    cfg = publish_mod.get_config()
    if not publish_mod.is_configured(cfg):
        return jsonify(ok=False, error="publishing destination is not configured"), 400
    result = publish_mod.publish_once(force=True, manual=True)
    return jsonify(ok=bool(result.get("published")), result=result)


@require_admin()
def api_publish_pause():
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not isinstance(data.get("paused"), bool):
        return jsonify(error="paused must be true or false"), 400
    cfg = publish_mod.get_config()
    cfg["paused"] = data["paused"]
    try:
        saved = publish_mod.save_config(cfg)
    except publish_mod.PublishError as exc:
        return jsonify(error=str(exc)), 400
    return jsonify(ok=True, paused=saved["paused"])


@require_admin(require_csrf=False, require_rate_limit=False)
def api_publish_preview():
    from statuspage.render import build_snapshot_from_live, render_static_page
    html = render_static_page(build_snapshot_from_live())
    resp = Response(html, mimetype="text/html; charset=utf-8")
    # Preview is the one place the exported inline scripts must run inside
    # the app: give it a standalone CSP instead of the dashboard's
    # `script-src 'self'` (which would block them). app.security_headers
    # leaves this header untouched when already set.
    resp.headers["Content-Security-Policy"] = (
        "default-src 'none'; style-src 'unsafe-inline'; "
        "script-src 'unsafe-inline'; img-src data:"
    )
    resp.headers["Cache-Control"] = "no-store"
    return resp


def register(app):
    app.add_url_rule("/api/publish", "api_publish_status",
                     api_publish_status, methods=["GET"])
    app.add_url_rule("/api/publish/now", "api_publish_now",
                     api_publish_now, methods=["POST"])
    app.add_url_rule("/api/publish/pause", "api_publish_pause",
                     api_publish_pause, methods=["POST"])
    app.add_url_rule("/api/publish/preview", "api_publish_preview",
                     api_publish_preview, methods=["GET"])

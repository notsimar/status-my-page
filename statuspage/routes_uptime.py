"""Reliability API (Phase 3): uptime histories and per-service latency opt-in."""
from __future__ import annotations

from flask import jsonify, request

from statuspage import rollups as rollups_mod
from statuspage.auth import require_admin
from statuspage.db import get_connection


@require_admin()
def api_uptime():
    """Admin JSON: per-service 30/90-day uptime histories + latency sparkline."""
    conn = get_connection()
    rows = conn.execute(
        "SELECT id, name, publish_latency FROM status_items ORDER BY position"
    ).fetchall()
    out = {}
    for row in rows:
        rel = rollups_mod.reliability_for_service(conn, row["name"])
        rel["id"] = row["id"]
        rel["publish_latency"] = bool(row["publish_latency"])
        out[row["name"]] = rel
    return jsonify(services=out)


@require_admin()
def api_publish_latency(item_id: int):
    """Admin: opt one service's latency sparkline onto the published page (R3)."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not isinstance(data.get("enabled"), bool):
        return jsonify(error="enabled must be true or false"), 400
    conn = get_connection()
    ok = rollups_mod.set_publish_latency(conn, item_id, data["enabled"])
    if ok is None:
        return jsonify(error="Service not found"), 404
    return jsonify(ok=True, item_id=item_id, publish_latency=data["enabled"])


def register(app):
    app.add_url_rule("/api/uptime", "api_uptime", api_uptime, methods=["GET"])
    app.add_url_rule("/api/items/<int:item_id>/publish-latency",
                     "api_publish_latency", api_publish_latency, methods=["POST"])

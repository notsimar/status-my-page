"""Planned maintenance routes (roadmap C2)."""
from __future__ import annotations

from flask import jsonify, request

from input_filter import validate_json_data
from statuspage.auth import require_admin
from statuspage.maintenance import (
    MaintenanceError, create_window, delete_window, list_windows, update_window,
)


def _data() -> dict:
    data = validate_json_data(request.get_json(silent=True))
    if not isinstance(data, dict):
        raise MaintenanceError("Invalid JSON")
    return data


def api_maintenance():
    return jsonify(windows=list_windows())


@require_admin()
def api_maintenance_create():
    data = _data()
    try:
        window = create_window(
            title=data.get("title", ""),
            description=data.get("description", ""),
            starts_at=data.get("starts_at", ""),
            ends_at=data.get("ends_at", ""),
            affected_services=data.get("affected_services"),
        )
    except MaintenanceError as exc:
        return jsonify(error=str(exc)), 400
    return jsonify(window=window)


@require_admin()
def api_maintenance_update(window_id: int):
    data = _data()
    try:
        window = update_window(window_id, data)
    except MaintenanceError as exc:
        return jsonify(error=str(exc)), 400
    if window is None:
        return jsonify(error="Maintenance window not found"), 404
    return jsonify(window=window)


@require_admin()
def api_maintenance_delete(window_id: int):
    if not delete_window(window_id):
        return jsonify(error="Maintenance window not found"), 404
    return jsonify(ok=True)


def register(app):
    app.add_url_rule("/api/maintenance", "api_maintenance",
                     api_maintenance, methods=["GET"])
    app.add_url_rule("/api/maintenance", "api_maintenance_create",
                     api_maintenance_create, methods=["POST"])
    app.add_url_rule("/api/maintenance/<int:window_id>", "api_maintenance_update",
                     api_maintenance_update, methods=["PUT"])
    app.add_url_rule("/api/maintenance/<int:window_id>", "api_maintenance_delete",
                     api_maintenance_delete, methods=["DELETE"])

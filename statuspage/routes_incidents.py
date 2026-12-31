"""Incident routes (roadmap C1): open, update, resolve, list, delete."""
from __future__ import annotations

from flask import jsonify, request

from input_filter import validate_json_data
from statuspage.auth import require_admin
from statuspage.incidents import (
    IncidentError, add_incident_update, create_incident, delete_incident,
    get_incident, list_incidents,
)


def _data() -> dict:
    data = validate_json_data(request.get_json(silent=True))
    if not isinstance(data, dict):
        raise IncidentError("Invalid JSON")
    return data


def api_incidents():
    return jsonify(incidents=list_incidents())


def api_incident_detail(incident_id: int):
    incident = get_incident(incident_id)
    if incident is None:
        return jsonify(error="Incident not found"), 404
    return jsonify(incident)


@require_admin()
def api_incidents_create():
    data = _data()
    try:
        incident = create_incident(
            title=data.get("title", ""),
            status=data.get("status") or "investigating",
            affected_services=data.get("affected_services"),
            next_update_at=data.get("next_update_at") or "",
            body=data.get("body"),
        )
    except IncidentError as exc:
        return jsonify(error=str(exc)), 400
    return jsonify(incident=incident)


@require_admin()
def api_incidents_add_update(incident_id: int):
    data = _data()
    try:
        incident = add_incident_update(
            incident_id,
            body=data.get("body", ""),
            status=data.get("status"),
            next_update_at=(data.get("next_update_at")
                            if "next_update_at" in data else None),
        )
    except IncidentError as exc:
        return jsonify(error=str(exc)), 400
    if incident is None:
        return jsonify(error="Incident not found"), 404
    return jsonify(incident=incident)


@require_admin()
def api_incidents_delete(incident_id: int):
    if not delete_incident(incident_id):
        return jsonify(error="Incident not found"), 404
    return jsonify(ok=True)


def register(app):
    app.add_url_rule("/api/incidents", "api_incidents", api_incidents, methods=["GET"])
    app.add_url_rule("/api/incidents", "api_incidents_create",
                     api_incidents_create, methods=["POST"])
    app.add_url_rule("/api/incidents/<int:incident_id>", "api_incident_detail",
                     api_incident_detail, methods=["GET"])
    app.add_url_rule("/api/incidents/<int:incident_id>/updates",
                     "api_incidents_add_update", api_incidents_add_update,
                     methods=["POST"])
    app.add_url_rule("/api/incidents/<int:incident_id>", "api_incidents_delete",
                     api_incidents_delete, methods=["DELETE"])

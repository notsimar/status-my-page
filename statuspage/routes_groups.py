"""Service group routes (roadmap C4)."""
from __future__ import annotations

from flask import jsonify, request

from input_filter import validate_json_data
from statuspage.auth import require_admin
from statuspage.db import get_connection
from statuspage.groups import (
    GroupError, assign_item, create_group, delete_group, list_groups,
    update_group,
)


def _data() -> dict:
    data = validate_json_data(request.get_json(silent=True))
    if not isinstance(data, dict):
        raise GroupError("Invalid JSON")
    return data


def api_groups():
    with get_connection() as db:
        rows = db.execute(
            "SELECT id, name, group_name FROM status_items ORDER BY position"
        ).fetchall()
    return jsonify(groups=list_groups(),
                   items=[{"id": r["id"], "name": r["name"],
                           "group_name": r["group_name"] or ""} for r in rows])


@require_admin()
def api_groups_create():
    data = _data()
    try:
        group = create_group(
            name=data.get("name", ""), owner=data.get("owner", ""),
            contact_url=data.get("contact_url", ""),
            position=data.get("position"),
        )
    except GroupError as exc:
        return jsonify(error=str(exc)), 400
    return jsonify(group=group)


@require_admin()
def api_groups_update(group_id: int):
    data = _data()
    try:
        group = update_group(group_id, data)
    except GroupError as exc:
        return jsonify(error=str(exc)), 400
    if group is None:
        return jsonify(error="Group not found"), 404
    return jsonify(group=group)


@require_admin()
def api_groups_delete(group_id: int):
    if not delete_group(group_id):
        return jsonify(error="Group not found"), 404
    return jsonify(ok=True)


@require_admin()
def api_groups_assign():
    data = _data()
    item_id = data.get("item_id")
    if isinstance(item_id, bool) or not isinstance(item_id, int) or item_id < 0:
        return jsonify(error="item_id must be a non-negative integer"), 400
    try:
        ok = assign_item(item_id, data.get("group_name", ""))
    except GroupError as exc:
        return jsonify(error=str(exc)), 400
    if not ok:
        return jsonify(error="Service not found"), 404
    return jsonify(ok=True)


def register(app):
    app.add_url_rule("/api/groups", "api_groups", api_groups, methods=["GET"])
    app.add_url_rule("/api/groups", "api_groups_create",
                     api_groups_create, methods=["POST"])
    app.add_url_rule("/api/groups/<int:group_id>", "api_groups_update",
                     api_groups_update, methods=["PUT"])
    app.add_url_rule("/api/groups/<int:group_id>", "api_groups_delete",
                     api_groups_delete, methods=["DELETE"])
    app.add_url_rule("/api/groups/assign", "api_groups_assign",
                     api_groups_assign, methods=["POST"])

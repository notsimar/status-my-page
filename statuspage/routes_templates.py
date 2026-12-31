"""Reusable update template routes (roadmap C3)."""
from __future__ import annotations

from flask import jsonify, request

from input_filter import validate_json_data
from statuspage.auth import require_admin
from statuspage.update_templates import (
    TemplateError, create_template, delete_template, list_templates,
    update_template,
)


def _data() -> dict:
    data = validate_json_data(request.get_json(silent=True))
    if not isinstance(data, dict):
        raise TemplateError("Invalid JSON")
    return data


def api_templates():
    return jsonify(templates=list_templates())


@require_admin()
def api_templates_create():
    data = _data()
    try:
        template = create_template(data.get("name", ""), data.get("body", ""))
    except TemplateError as exc:
        return jsonify(error=str(exc)), 400
    return jsonify(template=template)


@require_admin()
def api_templates_update(template_id: int):
    data = _data()
    try:
        template = update_template(template_id, data)
    except TemplateError as exc:
        return jsonify(error=str(exc)), 400
    if template is None:
        return jsonify(error="Template not found"), 404
    return jsonify(template=template)


@require_admin()
def api_templates_delete(template_id: int):
    if not delete_template(template_id):
        return jsonify(error="Template not found"), 404
    return jsonify(ok=True)


def register(app):
    app.add_url_rule("/api/templates", "api_templates", api_templates, methods=["GET"])
    app.add_url_rule("/api/templates", "api_templates_create",
                     api_templates_create, methods=["POST"])
    app.add_url_rule("/api/templates/<int:template_id>", "api_templates_update",
                     api_templates_update, methods=["PUT"])
    app.add_url_rule("/api/templates/<int:template_id>", "api_templates_delete",
                     api_templates_delete, methods=["DELETE"])

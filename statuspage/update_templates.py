"""Reusable incident update templates (roadmap C3).

Storing or selecting a template only changes text in the form; it never
publishes or announces anything by itself.
"""
from __future__ import annotations

import datetime as dt

from statuspage.db import get_connection

MAX_NAME = 120
MAX_BODY = 4000


class TemplateError(ValueError):
    """Invalid template input; routes map this to HTTP 400."""


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _clean_name(name) -> str:
    if not isinstance(name, str) or not name.strip():
        raise TemplateError("name is required")
    name = name.strip()
    if len(name) > MAX_NAME:
        raise TemplateError(f"name must be at most {MAX_NAME} characters")
    if any(c in name for c in "\r\n<>"):
        raise TemplateError("invalid template name")
    return name


def _clean_body(body) -> str:
    if not isinstance(body, str) or not body.strip():
        raise TemplateError("body is required")
    body = body.strip()
    if len(body) > MAX_BODY:
        raise TemplateError(f"body must be at most {MAX_BODY} characters")
    return body


def _row(row) -> dict:
    return {"id": row["id"], "name": row["name"], "body": row["body"],
            "created_at": row["created_at"], "updated_at": row["updated_at"]}


def list_templates() -> list[dict]:
    with get_connection() as db:
        rows = db.execute(
            "SELECT * FROM update_templates ORDER BY name COLLATE NOCASE"
        ).fetchall()
    return [_row(r) for r in rows]


def get_template(template_id: int) -> dict | None:
    with get_connection() as db:
        row = db.execute("SELECT * FROM update_templates WHERE id = ?",
                         (template_id,)).fetchone()
    return _row(row) if row else None


def create_template(name: str, body: str) -> dict:
    name = _clean_name(name)
    body = _clean_body(body)
    now = _now()
    with get_connection() as db:
        try:
            cur = db.execute(
                "INSERT INTO update_templates (name, body, created_at, updated_at) "
                "VALUES (?, ?, ?, ?)", (name, body, now, now),
            )
        except Exception as exc:
            if "UNIQUE" in str(exc).upper():
                raise TemplateError("a template with this name already exists")
            raise
        db.commit()
        template_id = cur.lastrowid
        row = db.execute("SELECT * FROM update_templates WHERE id = ?",
                         (template_id,)).fetchone()
    return _row(row)


def update_template(template_id: int, data: dict) -> dict | None:
    with get_connection() as db:
        row = db.execute("SELECT * FROM update_templates WHERE id = ?",
                         (template_id,)).fetchone()
    if row is None:
        return None
    name = _clean_name(data.get("name", row["name"]))
    body = _clean_body(data.get("body", row["body"]))
    now = _now()
    with get_connection() as db:
        try:
            db.execute(
                "UPDATE update_templates SET name = ?, body = ?, updated_at = ? "
                "WHERE id = ?", (name, body, now, template_id),
            )
        except Exception as exc:
            if "UNIQUE" in str(exc).upper():
                raise TemplateError("a template with this name already exists")
            raise
        db.commit()
        row = db.execute("SELECT * FROM update_templates WHERE id = ?",
                         (template_id,)).fetchone()
    return _row(row)


def delete_template(template_id: int) -> bool:
    with get_connection() as db:
        cur = db.execute("DELETE FROM update_templates WHERE id = ?",
                         (template_id,))
        db.commit()
        return cur.rowcount > 0

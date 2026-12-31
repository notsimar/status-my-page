"""Incidents (roadmap C1): states, timestamped updates, affected services.

Tables live in DB migration v3. Every create or update records a timestamped
``incident_updates`` row and queues exactly one announcement (C5).
"""
from __future__ import annotations

import datetime as dt
import json

from statuspage.db import get_connection

INCIDENT_STATUSES = ("investigating", "identified", "monitoring", "resolved")
STATUS_LABELS = {
    "investigating": "Investigating",
    "identified": "Identified",
    "monitoring": "Monitoring",
    "resolved": "Resolved",
}
MAX_TITLE = 200
MAX_BODY = 4000
MAX_AFFECTED = 50


class IncidentError(ValueError):
    """Invalid incident input; routes map this to HTTP 400."""


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _norm_services(raw) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        parts = raw.split(",")
    elif isinstance(raw, (list, tuple)):
        parts = list(raw)
    else:
        raise IncidentError("affected_services must be a list of service names")
    out: list[str] = []
    for value in parts:
        if not isinstance(value, str):
            raise IncidentError("affected_services entries must be strings")
        name = value.strip()
        if not name:
            continue
        if len(name) > 128 or any(c in name for c in "\r\n<>"):
            raise IncidentError("invalid affected service name")
        if name not in out:
            out.append(name)
    if len(out) > MAX_AFFECTED:
        raise IncidentError(f"at most {MAX_AFFECTED} affected services")
    return out


def _validate_status(status) -> str:
    if not isinstance(status, str) or status not in INCIDENT_STATUSES:
        raise IncidentError(
            "status must be one of: " + ", ".join(INCIDENT_STATUSES))
    return status


def _validate_title(title) -> str:
    if not isinstance(title, str) or not title.strip():
        raise IncidentError("title is required")
    title = title.strip()
    if len(title) > MAX_TITLE:
        raise IncidentError(f"title must be at most {MAX_TITLE} characters")
    return title


def _validate_body(body, field="body") -> str:
    if not isinstance(body, str) or not body.strip():
        raise IncidentError(f"{field} is required")
    body = body.strip()
    if len(body) > MAX_BODY:
        raise IncidentError(f"{field} must be at most {MAX_BODY} characters")
    return body


def _validate_next_update(value) -> str:
    if value in (None, ""):
        return ""
    if not isinstance(value, str):
        raise IncidentError("next_update_at must be an ISO timestamp")
    raw = value.strip()
    if not raw:
        return ""
    try:
        dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        raise IncidentError("next_update_at must be an ISO timestamp")
    return raw[:64]


def _row_to_dict(row, updates=None) -> dict:
    try:
        affected = json.loads(row["affected_services"] or "[]")
    except (TypeError, ValueError):
        affected = []
    out = {
        "id": row["id"],
        "title": row["title"],
        "status": row["status"],
        "status_label": STATUS_LABELS.get(row["status"], row["status"]),
        "affected_services": affected,
        "next_update_at": row["next_update_at"] or "",
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "resolved_at": row["resolved_at"] or "",
    }
    if updates is not None:
        out["updates"] = updates
    return out


def _updates_for(db, incident_id: int) -> list[dict]:
    rows = db.execute(
        "SELECT id, body, status, created_at FROM incident_updates "
        "WHERE incident_id = ? ORDER BY id ASC", (incident_id,)
    ).fetchall()
    return [{"id": r["id"], "body": r["body"], "status": r["status"],
             "created_at": r["created_at"]} for r in rows]


def get_incident(incident_id: int) -> dict | None:
    with get_connection() as db:
        row = db.execute("SELECT * FROM incidents WHERE id = ?",
                         (incident_id,)).fetchone()
        if row is None:
            return None
        return _row_to_dict(row, _updates_for(db, incident_id))


def list_incidents(limit: int = 50) -> list[dict]:
    """Active incidents first (newest update first), resolved after; each with updates."""
    with get_connection() as db:
        rows = db.execute(
            "SELECT * FROM incidents ORDER BY "
            "CASE WHEN status = 'resolved' THEN 1 ELSE 0 END, updated_at DESC, id DESC "
            "LIMIT ?", (limit,)
        ).fetchall()
        return [_row_to_dict(r, _updates_for(db, r["id"])) for r in rows]


def list_recent_incidents(limit: int = 10) -> list[dict]:
    """Recent incidents for the page: active plus recently resolved."""
    return list_incidents(limit=limit)


def create_incident(title: str, status: str = "investigating",
                    affected_services=None, next_update_at="",
                    body: str | None = None) -> dict:
    title = _validate_title(title)
    status = _validate_status(status or "investigating")
    services = _norm_services(affected_services)
    next_at = _validate_next_update(next_update_at)
    initial = (body.strip() if isinstance(body, str) and body.strip()
               else f"Incident opened — {STATUS_LABELS[status]}")
    if len(initial) > MAX_BODY:
        raise IncidentError(f"body must be at most {MAX_BODY} characters")

    now = _now()
    resolved_at = now if status == "resolved" else ""
    with get_connection() as db:
        cur = db.execute(
            "INSERT INTO incidents (title, status, affected_services, "
            "next_update_at, created_at, updated_at, resolved_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (title, status, json.dumps(services), next_at, now, now, resolved_at),
        )
        incident_id = cur.lastrowid
        db.execute(
            "INSERT INTO incident_updates (incident_id, body, status, created_at) "
            "VALUES (?, ?, ?, ?)", (incident_id, initial, status, now),
        )
        db.commit()
    incident = get_incident(int(incident_id))
    from statuspage import announcements
    announcements.enqueue_incident_update(incident, initial, status)
    return incident


def add_incident_update(incident_id: int, body: str, status: str | None = None,
                        next_update_at: str | None = None) -> dict | None:
    """Append a timestamped update and optionally transition status / next update."""
    body = _validate_body(body)
    with get_connection() as db:
        row = db.execute("SELECT * FROM incidents WHERE id = ?",
                         (incident_id,)).fetchone()
        if row is None:
            return None
        current_status = row["status"]
        new_status = _validate_status(status) if status is not None else current_status
        next_at = (row["next_update_at"] if next_update_at is None
                   else _validate_next_update(next_update_at))
        now = _now()
        resolved_at = row["resolved_at"] or ""
        if new_status == "resolved" and current_status != "resolved":
            resolved_at = now
        elif new_status != "resolved":
            resolved_at = ""
        db.execute(
            "INSERT INTO incident_updates (incident_id, body, status, created_at) "
            "VALUES (?, ?, ?, ?)", (incident_id, body, new_status, now),
        )
        db.execute(
            "UPDATE incidents SET status = ?, next_update_at = ?, updated_at = ?, "
            "resolved_at = ? WHERE id = ?",
            (new_status, next_at, now, resolved_at, incident_id),
        )
        db.commit()
    incident = get_incident(incident_id)
    from statuspage import announcements
    announcements.enqueue_incident_update(incident, body, new_status)
    return incident


def delete_incident(incident_id: int) -> bool:
    with get_connection() as db:
        row = db.execute("SELECT id FROM incidents WHERE id = ?",
                         (incident_id,)).fetchone()
        if row is None:
            return False
        db.execute("DELETE FROM incident_updates WHERE incident_id = ?", (incident_id,))
        db.execute("DELETE FROM incidents WHERE id = ?", (incident_id,))
        db.commit()
    return True

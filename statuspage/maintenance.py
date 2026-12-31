"""Planned maintenance windows (roadmap C2).

Windows are stored in SQLite and their state is derived from the clock on every
read (upcoming / active / ended), so a window "starts and ends itself" without
a scheduler and survives restarts. While a window is active, alerts for its
affected services are suppressed (notify.enqueue_status_change and
slack.enqueue_status_change consult ``is_service_suppressed``).
"""
from __future__ import annotations

import datetime as dt
import json

from statuspage.db import get_connection

MAX_TITLE = 200
MAX_DESCRIPTION = 2000
MAX_AFFECTED = 50


class MaintenanceError(ValueError):
    """Invalid maintenance input; routes map this to HTTP 400."""


def _parse_iso(value, field: str) -> dt.datetime:
    if not isinstance(value, str) or not value.strip():
        raise MaintenanceError(f"{field} is required")
    raw = value.strip().replace("Z", "+00:00")
    try:
        parsed = dt.datetime.fromisoformat(raw)
    except ValueError:
        raise MaintenanceError(f"{field} must be an ISO timestamp")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def _fmt(when: dt.datetime) -> str:
    return when.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _norm_services(raw) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        parts = raw.split(",")
    elif isinstance(raw, (list, tuple)):
        parts = list(raw)
    else:
        raise MaintenanceError("affected_services must be a list of service names")
    out: list[str] = []
    for value in parts:
        if not isinstance(value, str):
            raise MaintenanceError("affected_services entries must be strings")
        name = value.strip()
        if not name:
            continue
        if len(name) > 128 or any(c in name for c in "\r\n<>"):
            raise MaintenanceError("invalid affected service name")
        if name not in out:
            out.append(name)
    if len(out) > MAX_AFFECTED:
        raise MaintenanceError(f"at most {MAX_AFFECTED} affected services")
    return out


def _state(starts: str, ends: str, now: dt.datetime | None = None) -> str:
    now = now or _now()
    start = _parse_iso(starts, "starts_at")
    end = _parse_iso(ends, "ends_at")
    if now < start:
        return "upcoming"
    if now <= end:
        return "active"
    return "ended"


def _row_to_dict(row, now: dt.datetime | None = None) -> dict:
    try:
        affected = json.loads(row["affected_services"] or "[]")
    except (TypeError, ValueError):
        affected = []
    return {
        "id": row["id"],
        "title": row["title"],
        "description": row["description"] or "",
        "starts_at": row["starts_at"],
        "ends_at": row["ends_at"],
        "affected_services": affected,
        "state": _state(row["starts_at"], row["ends_at"], now),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def list_windows(include_ended: bool = True, now: dt.datetime | None = None) -> list[dict]:
    now = now or _now()
    with get_connection() as db:
        rows = db.execute(
            "SELECT * FROM maintenance_windows ORDER BY starts_at ASC, id ASC"
        ).fetchall()
    out = [_row_to_dict(r, now) for r in rows]
    if not include_ended:
        out = [w for w in out if w["state"] != "ended"]
    return out


def active_windows(now: dt.datetime | None = None) -> list[dict]:
    return [w for w in list_windows(True, now) if w["state"] == "active"]


def upcoming_windows(now: dt.datetime | None = None) -> list[dict]:
    return [w for w in list_windows(True, now) if w["state"] == "upcoming"]


def active_and_upcoming(now: dt.datetime | None = None) -> list[dict]:
    return [w for w in list_windows(True, now) if w["state"] in ("active", "upcoming")]


def active_for_service(service_name: str, now: dt.datetime | None = None) -> dict | None:
    for window in active_windows(now):
        if service_name in window["affected_services"]:
            return window
    return None


def is_service_suppressed(service_name: str, now: dt.datetime | None = None) -> bool:
    """True while an active maintenance window includes this service."""
    try:
        return active_for_service(service_name, now) is not None
    except Exception:
        return False


def create_window(title: str, description: str, starts_at: str, ends_at: str,
                  affected_services=None) -> dict:
    if not isinstance(title, str) or not title.strip():
        raise MaintenanceError("title is required")
    title = title.strip()
    if len(title) > MAX_TITLE:
        raise MaintenanceError(f"title must be at most {MAX_TITLE} characters")
    description = description.strip() if isinstance(description, str) else ""
    if len(description) > MAX_DESCRIPTION:
        raise MaintenanceError(
            f"description must be at most {MAX_DESCRIPTION} characters")
    start = _parse_iso(starts_at, "starts_at")
    end = _parse_iso(ends_at, "ends_at")
    if end <= start:
        raise MaintenanceError("ends_at must be after starts_at")
    services = _norm_services(affected_services)
    now = _now()
    stamp = _fmt(now)
    with get_connection() as db:
        cur = db.execute(
            "INSERT INTO maintenance_windows (title, description, starts_at, "
            "ends_at, affected_services, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (title, description, _fmt(start), _fmt(end),
             json.dumps(services), stamp, stamp),
        )
        window_id = cur.lastrowid
        db.commit()
        row = db.execute("SELECT * FROM maintenance_windows WHERE id = ?",
                         (window_id,)).fetchone()
        window = _row_to_dict(row, now)
    from statuspage import announcements
    announcements.enqueue_maintenance_update(window, "scheduled")
    return window


def update_window(window_id: int, data: dict) -> dict | None:
    with get_connection() as db:
        row = db.execute("SELECT * FROM maintenance_windows WHERE id = ?",
                         (window_id,)).fetchone()
    if row is None:
        return None
    cur = _row_to_dict(row)
    title = data.get("title", cur["title"])
    description = data.get("description", cur["description"])
    starts_at = data.get("starts_at", cur["starts_at"])
    ends_at = data.get("ends_at", cur["ends_at"])
    affected = data.get("affected_services", cur["affected_services"])
    if not isinstance(title, str) or not title.strip():
        raise MaintenanceError("title is required")
    if len(title.strip()) > MAX_TITLE:
        raise MaintenanceError(f"title must be at most {MAX_TITLE} characters")
    start = _parse_iso(starts_at, "starts_at")
    end = _parse_iso(ends_at, "ends_at")
    if end <= start:
        raise MaintenanceError("ends_at must be after starts_at")
    services = _norm_services(affected)
    stamp = _fmt(_now())
    with get_connection() as db:
        db.execute(
            "UPDATE maintenance_windows SET title = ?, description = ?, "
            "starts_at = ?, ends_at = ?, affected_services = ?, updated_at = ? "
            "WHERE id = ?",
            (title.strip(), str(description or "").strip()[:MAX_DESCRIPTION],
             _fmt(start), _fmt(end), json.dumps(services), stamp, window_id),
        )
        db.commit()
        row = db.execute("SELECT * FROM maintenance_windows WHERE id = ?",
                         (window_id,)).fetchone()
        window = _row_to_dict(row)
    from statuspage import announcements
    announcements.enqueue_maintenance_update(window, "updated")
    return window


def delete_window(window_id: int) -> bool:
    with get_connection() as db:
        row = db.execute("SELECT * FROM maintenance_windows WHERE id = ?",
                         (window_id,)).fetchone()
        if row is None:
            return False
        window = _row_to_dict(row)
        db.execute("DELETE FROM maintenance_windows WHERE id = ?", (window_id,))
        db.commit()
    from statuspage import announcements
    announcements.enqueue_maintenance_update(window, "cancelled")
    return True

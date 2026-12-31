"""Service groups (roadmap C4): sections by team, site or system.

Groups are stored in ``service_groups``; items carry a ``group_name`` column
(DB migration v3). The same grouping feeds the live dashboard and the static
page, so both render identical sections with owner and contact link.
"""
from __future__ import annotations

from urllib.parse import urlparse

from statuspage.db import get_connection

MAX_NAME = 128
MAX_OWNER = 128
MAX_URL = 512


class GroupError(ValueError):
    """Invalid group input; routes map this to HTTP 400."""


def _clean_name(name, field="name") -> str:
    if not isinstance(name, str) or not name.strip():
        raise GroupError(f"{field} is required")
    name = name.strip()
    if len(name) > MAX_NAME:
        raise GroupError(f"{field} must be at most {MAX_NAME} characters")
    if any(c in name for c in "\r\n<>"):
        raise GroupError(f"invalid {field}")
    return name


def _clean_owner(owner) -> str:
    if owner is None:
        return ""
    owner = str(owner).strip()
    if len(owner) > MAX_OWNER:
        raise GroupError(f"owner must be at most {MAX_OWNER} characters")
    if any(c in owner for c in "\r\n<>"):
        raise GroupError("invalid owner")
    return owner


def _clean_url(url) -> str:
    if url is None:
        return ""
    url = str(url).strip()
    if not url:
        return ""
    if len(url) > MAX_URL:
        raise GroupError(f"contact_url must be at most {MAX_URL} characters")
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise GroupError("contact_url must be an http(s) URL")
    return url


def _row(row) -> dict:
    return {"id": row["id"], "name": row["name"], "position": row["position"],
            "owner": row["owner"] or "", "contact_url": row["contact_url"] or ""}


def list_groups() -> list[dict]:
    with get_connection() as db:
        rows = db.execute(
            "SELECT * FROM service_groups ORDER BY position ASC, name COLLATE NOCASE"
        ).fetchall()
    return [_row(r) for r in rows]


def get_group(group_id: int) -> dict | None:
    with get_connection() as db:
        row = db.execute("SELECT * FROM service_groups WHERE id = ?",
                         (group_id,)).fetchone()
    return _row(row) if row else None


def create_group(name: str, owner: str = "", contact_url: str = "",
                 position: int | None = None) -> dict:
    name = _clean_name(name)
    owner = _clean_owner(owner)
    contact_url = _clean_url(contact_url)
    with get_connection() as db:
        if position is None:
            position = db.execute(
                "SELECT COALESCE(MAX(position), -1) + 1 FROM service_groups"
            ).fetchone()[0]
        if isinstance(position, bool) or not isinstance(position, int):
            raise GroupError("position must be an integer")
        try:
            cur = db.execute(
                "INSERT INTO service_groups (name, position, owner, contact_url) "
                "VALUES (?, ?, ?, ?)", (name, position, owner, contact_url),
            )
        except Exception as exc:
            if "UNIQUE" in str(exc).upper():
                raise GroupError("a group with this name already exists")
            raise
        db.commit()
        row = db.execute("SELECT * FROM service_groups WHERE id = ?",
                         (cur.lastrowid,)).fetchone()
    return _row(row)


def update_group(group_id: int, data: dict) -> dict | None:
    with get_connection() as db:
        row = db.execute("SELECT * FROM service_groups WHERE id = ?",
                         (group_id,)).fetchone()
    if row is None:
        return None
    cur = _row(row)
    name = _clean_name(data.get("name", cur["name"]))
    owner = _clean_owner(data.get("owner", cur["owner"]))
    contact_url = _clean_url(data.get("contact_url", cur["contact_url"]))
    position = data.get("position", cur["position"])
    if isinstance(position, bool) or not isinstance(position, int):
        raise GroupError("position must be an integer")
    old_name = cur["name"]
    with get_connection() as db:
        try:
            db.execute(
                "UPDATE service_groups SET name = ?, position = ?, owner = ?, "
                "contact_url = ? WHERE id = ?",
                (name, position, owner, contact_url, group_id),
            )
            if name != old_name:
                db.execute(
                    "UPDATE status_items SET group_name = ? WHERE group_name = ?",
                    (name, old_name),
                )
        except Exception as exc:
            if "UNIQUE" in str(exc).upper():
                raise GroupError("a group with this name already exists")
            raise
        db.commit()
        row = db.execute("SELECT * FROM service_groups WHERE id = ?",
                         (group_id,)).fetchone()
    return _row(row)


def delete_group(group_id: int) -> bool:
    with get_connection() as db:
        row = db.execute("SELECT name FROM service_groups WHERE id = ?",
                         (group_id,)).fetchone()
        if row is None:
            return False
        db.execute("UPDATE status_items SET group_name = '' WHERE group_name = ?",
                   (row["name"],))
        db.execute("DELETE FROM service_groups WHERE id = ?", (group_id,))
        db.commit()
    return True


def assign_item(item_id: int, group_name: str) -> bool:
    """Assign a status item to a group (empty string clears the assignment)."""
    group_name = "" if group_name in (None, "") else _clean_name(group_name, "group_name")
    with get_connection() as db:
        row = db.execute("SELECT id FROM status_items WHERE id = ?",
                         (item_id,)).fetchone()
        if row is None:
            return False
        if group_name:
            exists = db.execute("SELECT 1 FROM service_groups WHERE name = ?",
                                (group_name,)).fetchone()
            if not exists:
                raise GroupError("group does not exist")
        db.execute("UPDATE status_items SET group_name = ? WHERE id = ?",
                   (group_name, item_id))
        db.commit()
    return True


def grouped_items(items: list, groups: list[dict] | None = None) -> list[dict]:
    """Partition items into group sections for rendering (dashboard + page)."""
    if groups is None:
        groups = list_groups()
    by_name: dict[str, list] = {}
    for item in items:
        try:
            name = item["group_name"] or ""
        except (KeyError, TypeError, IndexError):
            name = ""
        by_name.setdefault(name, []).append(item)
    sections: list[dict] = []
    known = set()
    for group in groups:
        known.add(group["name"])
        sections.append({
            "name": group["name"],
            "owner": group["owner"] or "",
            "contact_url": group["contact_url"] or "",
            "items": by_name.get(group["name"], []),
        })
    for name, section_items in by_name.items():
        if name and name not in known:
            sections.append({"name": name, "owner": "", "contact_url": "",
                             "items": section_items})
    if "" in by_name:
        sections.append({"name": "", "owner": "", "contact_url": "",
                         "items": by_name[""]})
    return sections

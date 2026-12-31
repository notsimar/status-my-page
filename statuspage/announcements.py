"""Announce incident and maintenance updates to a configured distribution list.

C5: one message per update, through the existing ``notification_outbox``.
Configuration lives in config.yaml under ``announcements:``:

    announcements:
      enabled: false
      page_url: "https://status.example.com/"
      webhook_url: ""
      email_recipients: []

The SMTP relay settings (host/port/security/credentials/from) are shared with
``notifications.email.relay``; only the recipient list is separate here.
"""
from __future__ import annotations

import datetime as dt

from statuspage.config import _save_section, load_config
from statuspage import notify

MAX_RECIPIENTS = 50


class AnnouncementError(ValueError):
    """Invalid announcements setting; routes map this to HTTP 400."""


def default_config() -> dict:
    return {"enabled": False, "page_url": "", "webhook_url": "",
            "email_recipients": []}


def get_config() -> dict:
    cfg = default_config()
    try:
        raw = load_config().get("announcements") or {}
    except Exception:
        return cfg
    if not isinstance(raw, dict):
        return cfg
    cfg["enabled"] = bool(raw.get("enabled"))
    cfg["page_url"] = _clean(raw.get("page_url"), 512)
    cfg["webhook_url"] = _clean(raw.get("webhook_url"), 512)
    rec = raw.get("email_recipients")
    if isinstance(rec, list):
        cfg["email_recipients"] = [x for x in (_clean(v, 255) for v in rec) if x]
    elif isinstance(rec, str):
        try:
            cfg["email_recipients"] = notify.normalize_recipients(rec)
        except notify.NotifyError:
            cfg["email_recipients"] = []
    return cfg


def _clean(value, limit: int) -> str:
    if value is None:
        return ""
    return str(value).replace("\r", "").replace("\n", "").strip()[:limit]


def normalize(data: dict) -> dict:
    """Validate an update payload; raise AnnouncementError on bad input."""
    if not isinstance(data, dict):
        raise AnnouncementError("announcements must be an object")
    cur = get_config()
    out = dict(cur)
    if "enabled" in data:
        if not isinstance(data["enabled"], bool):
            raise AnnouncementError("enabled must be a boolean")
        out["enabled"] = data["enabled"]
    if "page_url" in data:
        url = _clean(data["page_url"], 512)
        if url:
            from urllib.parse import urlparse
            p = urlparse(url)
            if p.scheme not in ("http", "https") or not p.netloc:
                raise AnnouncementError("page_url must be an http(s) URL")
        out["page_url"] = url
    if "webhook_url" in data:
        try:
            out["webhook_url"] = notify.normalize_webhook_url(data["webhook_url"])
        except notify.NotifyError as exc:
            raise AnnouncementError(str(exc))
    if "email_recipients" in data:
        try:
            rec = notify.normalize_recipients(data["email_recipients"])
        except notify.NotifyError as exc:
            raise AnnouncementError(str(exc))
        if len(rec) > MAX_RECIPIENTS:
            raise AnnouncementError(f"at most {MAX_RECIPIENTS} recipients")
        out["email_recipients"] = rec
    return out


def save_config(data: dict) -> dict:
    conf = normalize(data)
    _save_section("announcements", conf)
    return conf


def public_config() -> dict:
    conf = get_config()
    relay = notify.get_config()["email"]["relay"]
    return {
        "enabled": conf["enabled"],
        "page_url": conf["page_url"],
        "webhook_url_masked": notify._mask_url(conf["webhook_url"]) if conf["webhook_url"] else "",
        "has_webhook": bool(conf["webhook_url"]),
        "email_recipients": list(conf["email_recipients"]),
        "relay_configured": bool(relay["host"] and relay["from_addr"]),
    }


def _now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _enqueue(event: dict) -> None:
    conf = get_config()
    if not conf["enabled"]:
        return
    if conf["webhook_url"]:
        notify.enqueue("announce_webhook", event, event["occurred"])
    if conf["email_recipients"]:
        notify.enqueue("announce_email", event, event["occurred"])


def build_incident_event(incident: dict, update_body: str,
                         status_override: str | None = None) -> dict:
    return {
        "event": "incident_update",
        "incident_id": incident.get("id"),
        "title": str(incident.get("title") or "")[:200],
        "status": status_override or incident.get("status") or "",
        "body": str(update_body or "")[:2000],
        "affected_services": list(incident.get("affected_services") or []),
        "next_update_at": incident.get("next_update_at") or "",
        "page_url": get_config()["page_url"],
        "occurred": _now_iso(),
        "source": "status-my-page",
    }


def build_maintenance_event(window: dict, verb: str = "scheduled") -> dict:
    return {
        "event": "maintenance_update",
        "maintenance_id": window.get("id"),
        "verb": verb,
        "title": str(window.get("title") or "")[:200],
        "status": window.get("state") or verb,
        "body": str(window.get("description") or "")[:2000],
        "affected_services": list(window.get("affected_services") or []),
        "starts_at": window.get("starts_at") or "",
        "ends_at": window.get("ends_at") or "",
        "page_url": get_config()["page_url"],
        "occurred": _now_iso(),
        "source": "status-my-page",
    }


def enqueue_incident_update(incident: dict, update_body: str,
                            status_override: str | None = None) -> None:
    """Queue exactly one announcement for one incident update."""
    _enqueue(build_incident_event(incident, update_body, status_override))


def enqueue_maintenance_update(window: dict, verb: str = "scheduled") -> None:
    """Queue exactly one announcement for one maintenance window event."""
    _enqueue(build_maintenance_event(window, verb))

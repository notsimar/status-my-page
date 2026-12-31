"""Generic webhook + email (SMTP relay) notifications for status changes.

Two channels, deliberately separate from Slack:

``webhook``  one HTTP POST per status change, JSON body, optional HMAC-SHA256
             signature header for consumers that need authenticity.
``email``    one message per status change through a user-supplied SMTP relay
             (host/port/security/credentials entered in the admin UI).

Delivery model: a status change is written to ``notification_outbox`` in the
same request that records the change, so an outage in the webhook target or the
mail relay can never roll back (or block) a status mutation. A background
drainer then delivers with bounded retries, and failures are recorded per row
rather than lost.

The relay password is stored in ``config.yaml`` (mode 0600) and is never
returned by the API — ``public_config()`` reports ``has_password`` instead.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import json
import re
import sqlite3
import threading
import urllib.error
import urllib.request
from urllib.parse import urlparse

from constants import (
    NOTIFY_FLUSH_INTERVAL,
    NOTIFY_HTTP_TIMEOUT,
    NOTIFY_MAX_ATTEMPTS,
    NOTIFY_MAX_QUEUE,
    NOTIFY_MAX_RECIPIENTS,
    NOTIFY_MAX_SUBJECT_LEN,
    NOTIFY_MAX_URL_LEN,
    NOTIFY_RETENTION_DAYS,
    NOTIFY_SMTP_TIMEOUT,
)

# Deliberately permissive: one @, a dotted domain, no whitespace or control
# characters. Recipients are also newline-stripped, so header injection has no
# surface even before this check.
EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")

SECURITY_MODES = ("none", "starttls", "ssl")

STATUS_LABEL = {"green": "Operational", "degraded": "Degraded", "red": "Outage"}

_wake = threading.Event()
_thread: threading.Thread | None = None
_start_lock = threading.Lock()
# Open file handle holding the exclusive drainer flock; must stay referenced
# for the process lifetime or GC closing it would release the lock (D3).
_drainer_lock = None


# ── Config ─────────────────────────────────────────────────────────

def default_config() -> dict:
    return {
        "webhook": {"enabled": False, "url": "", "secret": ""},
        "email": {
            "enabled": False,
            "relay": {"host": "", "port": 587, "security": "starttls",
                      "username": "", "password": "", "from_addr": ""},
            "recipients": [],
        },
    }


def _clean_str(value, limit: int = 256) -> str:
    """Strip control characters (header/CRLF injection) and cap length."""
    if value is None:
        return ""
    return str(value).replace("\r", "").replace("\n", "").strip()[:limit]


def get_config() -> dict:
    """Read the ``notifications`` section, normalized and defaulted.

    Read on every call so a config.yaml edit or a save from another tab takes
    effect without a restart (same convention as the other sections).
    """
    from statuspage.config import load_config

    cfg = default_config()
    try:
        raw = load_config().get("notifications") or {}
    except Exception:
        return cfg
    if not isinstance(raw, dict):
        return cfg

    wh = raw.get("webhook")
    if isinstance(wh, dict):
        cfg["webhook"]["enabled"] = bool(wh.get("enabled"))
        cfg["webhook"]["url"] = _clean_str(wh.get("url"), NOTIFY_MAX_URL_LEN)
        cfg["webhook"]["secret"] = _clean_str(wh.get("secret"), 256)

    em = raw.get("email")
    if isinstance(em, dict):
        cfg["email"]["enabled"] = bool(em.get("enabled"))
        relay = em.get("relay") if isinstance(em.get("relay"), dict) else {}
        cfg["email"]["relay"] = {
            "host": _clean_str(relay.get("host"), 255),
            "port": _as_port(relay.get("port")),
            "security": (str(relay.get("security") or "starttls").lower()
                         if str(relay.get("security") or "starttls").lower() in SECURITY_MODES
                         else "starttls"),
            "username": _clean_str(relay.get("username"), 255),
            "password": str(relay.get("password") or "")[:256],
            "from_addr": _clean_str(relay.get("from_addr"), 255),
        }
        rec = em.get("recipients")
        if isinstance(rec, list):
            cfg["email"]["recipients"] = [r for r in
                                          (_clean_str(x, 255) for x in rec) if r]
        elif isinstance(rec, str):
            cfg["email"]["recipients"] = normalize_recipients(rec)
    return cfg


def _as_port(value) -> int:
    try:
        port = int(value)
    except (TypeError, ValueError):
        return 587
    return port if 1 <= port <= 65535 else 587


def save_config(conf: dict) -> None:
    """Persist the notifications section atomically (0600 + backup rotation)."""
    from statuspage.config import _save_notifications

    _save_notifications(conf)


def _mask_url(url: str) -> str:
    """Show scheme+host only, hiding path/query (webhooks put tokens there)."""
    if not url:
        return ""
    try:
        parts = urlparse(url)
        host = parts.netloc or ""
        return f"{parts.scheme}://{host}/…" if host else "…"
    except Exception:
        return "…"


def public_config() -> dict:
    """Admin-facing state with secrets redacted (never echo the password)."""
    conf = get_config()
    wh = conf["webhook"]
    em = conf["email"]
    relay = em["relay"]
    return {
        "webhook": {
            "enabled": wh["enabled"],
            "configured": bool(wh["url"]),
            "url_masked": _mask_url(wh["url"]),
            "has_secret": bool(wh["secret"]),
        },
        "email": {
            "enabled": em["enabled"],
            "configured": bool(relay["host"] and relay["from_addr"] and em["recipients"]),
            "relay": {
                "host": relay["host"],
                "port": relay["port"],
                "security": relay["security"],
                "username": relay["username"],
                "from_addr": relay["from_addr"],
                "has_password": bool(relay["password"]),
            },
            "recipients": list(em["recipients"]),
        },
        "queued": count_queued(),
    }


# ── Validation (shared by the API and by config normalization) ─────

class NotifyError(ValueError):
    """Invalid notification setting; the route maps this to HTTP 400."""


def normalize_webhook_url(value) -> str:
    """Accept http/https only. Empty string disables the target."""
    url = _clean_str(value, NOTIFY_MAX_URL_LEN)
    if not url:
        return ""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise NotifyError("webhook URL must be http:// or https://")
    if not parsed.netloc:
        raise NotifyError("webhook URL needs a host")
    return url


def normalize_recipients(value) -> list[str]:
    """Parse a comma/newline separated recipient list."""
    if isinstance(value, (list, tuple)):
        items = [str(v) for v in value]
    else:
        items = re.split(r"[,\n;]+", str(value or ""))
    out: list[str] = []
    for raw in items:
        addr = _clean_str(raw, 255)
        if not addr:
            continue
        if not EMAIL_RE.match(addr):
            raise NotifyError(f"invalid email address: {addr}")
        if addr.lower() not in [o.lower() for o in out]:
            out.append(addr)
    if len(out) > NOTIFY_MAX_RECIPIENTS:
        raise NotifyError(f"at most {NOTIFY_MAX_RECIPIENTS} recipients")
    return out


def normalize_relay(relay: dict) -> dict:
    """Validate relay fields. Missing password keeps the stored one."""
    if not isinstance(relay, dict):
        raise NotifyError("relay must be an object")
    host = _clean_str(relay.get("host"), 255)
    from_addr = _clean_str(relay.get("from_addr"), 255)
    security = _clean_str(relay.get("security") or "starttls", 16).lower()
    if security not in SECURITY_MODES:
        raise NotifyError(f"security must be one of: {', '.join(SECURITY_MODES)}")
    port = relay.get("port", 587)
    try:
        port = int(port)
    except (TypeError, ValueError):
        raise NotifyError("port must be an integer")
    if not 1 <= port <= 65535:
        raise NotifyError("port must be between 1 and 65535")
    if from_addr and not EMAIL_RE.match(from_addr):
        raise NotifyError("from_addr must be a valid email address")
    if host and not from_addr:
        raise NotifyError("from_addr is required when a relay host is set")
    return {
        "host": host,
        "port": port,
        "security": security,
        "username": _clean_str(relay.get("username"), 255),
        "from_addr": from_addr,
    }


# ── Outbox ─────────────────────────────────────────────────────────

def _outbox_db() -> sqlite3.Connection:
    from statuspage.config import get_db_path

    conn = sqlite3.connect(str(get_db_path()), timeout=5)
    conn.row_factory = sqlite3.Row
    return conn


def _now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def build_event(item_name: str, old_status: str, new_status: str,
                occurred: str | None = None) -> dict:
    """The canonical status-change event both channels serialize."""
    return {
        "event": "status_change",
        "service": str(item_name)[:128],
        "old_status": str(old_status)[:32],
        "new_status": str(new_status)[:32],
        "old_label": STATUS_LABEL.get(old_status, old_status),
        "new_label": STATUS_LABEL.get(new_status, new_status),
        "occurred": occurred or _now_iso(),
        "source": "status-my-page",
    }


def enqueue(channel: str, event: dict, occurred: str | None = None) -> None:
    """Queue one delivery. Never raises: an alert must not break a mutation."""
    try:
        conn = _outbox_db()
        try:
            conn.execute(
                "INSERT INTO notification_outbox (channel, payload, occurred, created_at)"
                " VALUES (?, ?, ?, ?)",
                (channel, json.dumps(event, separators=(",", ":")),
                 occurred or event.get("occurred") or _now_iso(), _now_iso()),
            )
            conn.execute(
                "DELETE FROM notification_outbox WHERE id NOT IN ("
                "  SELECT id FROM notification_outbox ORDER BY id DESC LIMIT ?)",
                (NOTIFY_MAX_QUEUE,),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception as exc:
        print(f"Notify warning: could not queue {channel} event ({exc})")
        return
    _wake.set()   # nudge the drainer so delivery is prompt, not interval-bound


def enqueue_status_change(item_name: str, old_status: str, new_status: str,
                          occurred: str | None = None) -> None:
    """Fan a status change out to every enabled channel.

    Suppressed while an active planned-maintenance window covers the service
    (C2) so maintenance work does not page anyone.
    """
    if old_status == new_status:
        return
    from statuspage.maintenance import is_service_suppressed
    if is_service_suppressed(item_name):
        return
    conf = get_config()
    wh_on = conf["webhook"]["enabled"] and conf["webhook"]["url"]
    em_on = (conf["email"]["enabled"] and conf["email"]["relay"]["host"]
             and conf["email"]["recipients"])
    if not wh_on and not em_on:
        return
    event = build_event(item_name, old_status, new_status, occurred)
    if wh_on:
        enqueue("webhook", event, event["occurred"])
    if em_on:
        enqueue("email", event, event["occurred"])


def count_queued() -> int:
    try:
        conn = _outbox_db()
        try:
            return conn.execute(
                "SELECT COUNT(*) FROM notification_outbox WHERE delivered = 0"
            ).fetchone()[0]
        finally:
            conn.close()
    except Exception:
        return 0


def clear_queue() -> int:
    try:
        conn = _outbox_db()
        try:
            n = conn.execute(
                "SELECT COUNT(*) FROM notification_outbox WHERE delivered = 0"
            ).fetchone()[0]
            conn.execute("DELETE FROM notification_outbox WHERE delivered = 0")
            conn.commit()
            return n
        finally:
            conn.close()
    except Exception:
        return 0


# ── Delivery ───────────────────────────────────────────────────────

def send_webhook(url: str, event: dict, secret: str = "") -> tuple[bool, str]:
    """POST the event as JSON. Returns (ok, error_message)."""
    body = json.dumps(event, separators=(",", ":")).encode("utf-8")
    headers = {"Content-Type": "application/json",
               "User-Agent": "status-my-page/notifier"}
    if secret:
        digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
        headers["X-SMP-Signature"] = f"sha256={digest}"
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=NOTIFY_HTTP_TIMEOUT) as resp:
            if 200 <= resp.status < 300:
                return True, ""
            return False, f"HTTP {resp.status}"
    except urllib.error.HTTPError as exc:
        return False, f"HTTP {exc.code}"
    except urllib.error.URLError as exc:
        return False, f"connection failed: {exc.reason}"
    except Exception as exc:
        return False, str(exc)[:200]


def render_email(event: dict, page_url: str = "") -> tuple[str, str]:
    """Build (subject, plain-text body) for a status or announcement event."""
    kind = event.get("event")
    if kind in ("incident_update", "maintenance_update"):
        title = _clean_str(event.get("title"), 128)
        status = _clean_str(
            event.get("status") or event.get("verb"), 64)
        subject = _clean_str(
            f"[Status] {title}: {status}", NOTIFY_MAX_SUBJECT_LEN)
        lines = [
            f"Title:    {title}",
            f"Status:   {status}",
        ]
        affected = event.get("affected_services") or []
        if affected:
            lines.append("Affected: " + ", ".join(
                _clean_str(a, 128) for a in affected[:20]))
        body = event.get("body")
        if body:
            lines.append("")
            lines.append(_clean_str(body, 1000))
        if event.get("next_update_at"):
            lines.append("")
            lines.append("Next update: " + _clean_str(
                event.get("next_update_at"), 64))
        if event.get("starts_at") or event.get("ends_at"):
            lines.append("Window:   " + _clean_str(
                f"{event.get('starts_at', '')} -> {event.get('ends_at', '')}",
                128))
        link = event.get("page_url") or page_url
        if link:
            lines.append(f"Page:     {_clean_str(link, 512)}")
        lines.append("")
        lines.append("Sent by status-my-page.")
        return subject, "\n".join(lines)

    service = _clean_str(event.get("service"), 128)
    new_label = _clean_str(event.get("new_label") or event.get("new_status"), 64)
    old_label = _clean_str(event.get("old_label") or event.get("old_status"), 64)
    subject = _clean_str(f"[Status] {service}: {new_label}", NOTIFY_MAX_SUBJECT_LEN)

    lines = [
        f"Service:  {service}",
        f"Change:   {old_label} -> {new_label}",
        f"Time:     {event.get('occurred', '')}",
    ]
    note = event.get("notes")
    if note:
        lines.append(f"Notes:    {_clean_str(note, 500)}")
    if page_url:
        lines.append(f"Page:     {page_url}")
    lines.append("")
    lines.append("Sent by status-my-page.")
    return subject, "\n".join(lines)


def send_email(relay: dict, recipients: list[str], event: dict,
               page_url: str = "") -> tuple[bool, str]:
    """Deliver one message through the configured SMTP relay."""
    import smtplib
    from email.message import EmailMessage

    host = relay.get("host") or ""
    if not host:
        return False, "no relay host configured"
    if not recipients:
        return False, "no recipients configured"
    from_addr = relay.get("from_addr") or relay.get("username") or ""
    if not from_addr:
        return False, "no from_addr configured"

    subject, body = render_email(event, page_url)
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = from_addr
    msg["To"] = ", ".join(recipients)
    msg.set_content(body)

    port = _as_port(relay.get("port"))
    security = (relay.get("security") or "starttls").lower()
    server = None
    try:
        if security == "ssl":
            server = smtplib.SMTP_SSL(host, port, timeout=NOTIFY_SMTP_TIMEOUT)
        else:
            server = smtplib.SMTP(host, port, timeout=NOTIFY_SMTP_TIMEOUT)
        if security == "starttls":
            server.starttls()
        username = relay.get("username") or ""
        if username:
            server.login(username, relay.get("password") or "")
        server.send_message(msg)
        return True, ""
    except smtplib.SMTPAuthenticationError as exc:
        return False, f"auth rejected ({exc.smtp_code})"
    except smtplib.SMTPException as exc:
        return False, f"smtp error: {exc}"[:200]
    except OSError as exc:
        return False, f"connection failed: {exc}"[:200]
    except Exception as exc:
        return False, str(exc)[:200]
    finally:
        if server is not None:
            try:
                server.quit()
            except Exception:
                pass


def flush(limit: int = 50, page_url: str = "") -> dict:
    """Attempt delivery for pending rows. Returns counters.

    Each row is retried up to NOTIFY_MAX_ATTEMPTS; after that it stays in the
    table with its last_error so an operator can see why (and clear it).
    """
    conf = get_config()
    sent = failed = 0
    try:
        conn = _outbox_db()
        try:
            rows = conn.execute(
                "SELECT id, channel, payload, occurred, attempts FROM notification_outbox "
                "WHERE delivered = 0 AND attempts < ? ORDER BY id LIMIT ?",
                (NOTIFY_MAX_ATTEMPTS, limit),
            ).fetchall()

            for row in rows:
                try:
                    event = json.loads(row["payload"])
                except Exception:
                    conn.execute(
                        "UPDATE notification_outbox SET delivered = 1, "
                        "last_error = 'unparseable payload' WHERE id = ?", (row["id"],))
                    failed += 1
                    continue

                if row["channel"] == "webhook":
                    if not (conf["webhook"]["enabled"] and conf["webhook"]["url"]):
                        ok, err = False, "webhook disabled"
                    else:
                        ok, err = send_webhook(conf["webhook"]["url"], event,
                                               conf["webhook"]["secret"])
                elif row["channel"] == "email":
                    if not conf["email"]["enabled"]:
                        ok, err = False, "email disabled"
                    else:
                        ok, err = send_email(conf["email"]["relay"],
                                             conf["email"]["recipients"], event,
                                             page_url)
                elif row["channel"] == "announce_webhook":
                    from statuspage import announcements as ann_mod
                    aconf = ann_mod.get_config()
                    if not (aconf["enabled"] and aconf["webhook_url"]):
                        ok, err = False, "announcements webhook disabled"
                    else:
                        ok, err = send_webhook(aconf["webhook_url"], event)
                elif row["channel"] == "announce_email":
                    from statuspage import announcements as ann_mod
                    aconf = ann_mod.get_config()
                    relay = conf["email"]["relay"]
                    if not aconf["enabled"]:
                        ok, err = False, "announcements disabled"
                    elif not (relay["host"] and relay["from_addr"]):
                        ok, err = False, "SMTP relay not configured"
                    elif not aconf["email_recipients"]:
                        ok, err = False, "no announcement recipients"
                    else:
                        ok, err = send_email(relay, aconf["email_recipients"],
                                             event, aconf["page_url"])
                else:
                    ok, err = False, f"unknown channel {row['channel']!r}"

                if ok:
                    sent += 1
                    conn.execute(
                        "UPDATE notification_outbox SET delivered = 1, attempts = attempts + 1, "
                        "last_error = '' WHERE id = ?", (row["id"],))
                else:
                    failed += 1
                    conn.execute(
                        "UPDATE notification_outbox SET attempts = attempts + 1, "
                        "last_error = ? WHERE id = ?", (str(err)[:300], row["id"]))

            # Age out old rows (delivered or exhausted) so the table is bounded.
            cutoff = (dt.datetime.now(dt.timezone.utc)
                      - dt.timedelta(days=NOTIFY_RETENTION_DAYS)).strftime(
                          "%Y-%m-%dT%H:%M:%S")
            conn.execute(
                "DELETE FROM notification_outbox WHERE created_at < ? AND "
                "(delivered = 1 OR attempts >= ?)",
                (cutoff, NOTIFY_MAX_ATTEMPTS),
            )
            conn.commit()
            remaining = conn.execute(
                "SELECT COUNT(*) FROM notification_outbox WHERE delivered = 0"
            ).fetchone()[0]
        finally:
            conn.close()
    except Exception as exc:
        return {"sent": sent, "failed": failed, "remaining": count_queued(),
                "error": str(exc)[:200]}
    return {"sent": sent, "failed": failed, "remaining": remaining}


def send_test() -> dict:
    """Queue + immediately attempt a synthetic event (admin 'Send test')."""
    event = build_event("Test service", "green", "red")
    event["event"] = "test"
    conf = get_config()
    results = {}
    if conf["webhook"]["enabled"] and conf["webhook"]["url"]:
        results["webhook"] = dict(zip(("ok", "error"),
                                      send_webhook(conf["webhook"]["url"], event,
                                                   conf["webhook"]["secret"])))
    if conf["email"]["enabled"] and conf["email"]["relay"]["host"]:
        results["email"] = dict(zip(("ok", "error"),
                                    send_email(conf["email"]["relay"],
                                               conf["email"]["recipients"], event)))
    if not results:
        results["skipped"] = "no channel enabled"
    return results


# ── Background drainer ────────────────────────────────────────────

def _acquire_drainer_lock():
    """Try to become the single alert drainer for this database.

    Returns an open lock file handle on success, or None when another process
    already holds the lock (or the lock file cannot be opened). Every gunicorn
    worker imports app.py and would otherwise start its own drainer thread —
    and flush() does not claim rows, so two workers deliver every alert twice.
    One worker is the default now, but raising ``--workers`` must not
    duplicate alerts: only the process holding ``instance/.notify.lock`` drains.
    """
    try:
        from statuspage.config import get_db_path
        path = get_db_path().parent / ".notify.lock"
        path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(path, "a+")
    except Exception as exc:
        print(f"Notify warning: could not open drainer lock ({exc}); not draining")
        return None
    try:
        import fcntl
    except ImportError:  # non-POSIX: single-process dev only
        return fh
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return None
    return fh


def _loop(stop: threading.Event) -> None:
    while not stop.is_set():
        try:
            flush()
        except Exception as exc:      # the drainer must never die
            print(f"Notify warning: flush failed ({exc})")
        # Wake immediately when something is enqueued, else poll.
        _wake.wait(timeout=NOTIFY_FLUSH_INTERVAL)
        _wake.clear()


def start_notifier() -> threading.Thread | None:
    """Start the single drainer thread (idempotent).

    Returns None when another process already runs the drainer (only one
    process delivers alerts; see ``_acquire_drainer_lock``).
    """
    global _thread, _drainer_lock
    with _start_lock:
        if _thread is not None and _thread.is_alive():
            return _thread
        lock = _acquire_drainer_lock()
        if lock is None:
            return None
        _drainer_lock = lock
        stop = threading.Event()
        _thread = threading.Thread(target=_loop, args=(stop,), daemon=True,
                                   name="notify-flush")
        _thread.start()
        return _thread

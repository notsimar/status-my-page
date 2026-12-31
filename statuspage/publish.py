"""Static-page publisher (roadmap Phase 1: P3, P4, P5, P6).

Renders the deterministic static page (``statuspage.render``) and pushes it to
a configured destination: a local/mounted **directory** (temp file +
``os.replace``, atomic for viewers) or **rsync over SSH** with a dedicated key
and a pinned known-hosts file (remote temp name + ``mv`` so viewers never see
a partial file).

Publishing is state-driven: every tick compares a content fingerprint of the
current snapshot with the last successful publish, waits a short debounce
before pushing a change, retries failures with backoff, and republishes on a
heartbeat so a quiet week and a dead publisher cannot look the same. State
lives in the ``publish_state`` table (DB migration v2), so pending work and
failure status survive restarts. Only one process publishes — the holder of
``instance/.publisher.lock`` (same lock pattern as the alert drainer).
"""
from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import json
import os
import re
import shlex
import sqlite3
import subprocess
import tempfile
import threading
import time
from pathlib import Path

PUSH_TIMEOUT = 60

DEFAULT_PUBLISHING = {
    "enabled": False,
    "paused": False,
    "destination": {
        "type": "directory",
        "directory": "",
        "filename": "index.html",
        "host": "",
        "user": "",
        "port": 22,
        "path": "",
        "key_path": "instance/publish_key",
        "known_hosts": "instance/known_hosts",
    },
    "interval_seconds": 30,
    "debounce_seconds": 5,
    "heartbeat_seconds": 300,
    "retry_max_seconds": 300,
    "stale_after_seconds": 900,
    "reload_seconds": 60,
}

_SECRET_DEST_KEYS = ("key_path",)


class PublishError(RuntimeError):
    """A publish push/configuration failed (message is shown to the operator)."""


# ── Config ──────────────────────────────────────────────────────────

def _clean(value, limit: int = 256) -> str:
    if value is None:
        return ""
    return "".join(ch for ch in str(value) if ch >= " " and ch != "\x7f").strip()[:limit]


def _as_int(value, default: int, lo: int, hi: int) -> int:
    try:
        v = int(value)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, v))


def _as_bool(value, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("1", "true", "yes", "on"):
            return True
        if low in ("0", "false", "no", "off", ""):
            return False
    return default


def normalize_publishing(data: dict, strict: bool = False) -> dict:
    """Merge ``data`` over defaults and normalize/validate fields.

    ``strict=True`` raises :class:`PublishError` on invalid values (used when
    saving from the API); runtime reads (``strict=False``) fall back to safe
    defaults instead of breaking the publisher loop.
    """
    if not isinstance(data, dict):
        if strict:
            raise PublishError("publishing config must be an object")
        data = {}

    out = {
        "enabled": _as_bool(data.get("enabled"), False),
        "paused": _as_bool(data.get("paused"), False),
        "destination": dict(DEFAULT_PUBLISHING["destination"]),
        "interval_seconds": _as_int(data.get("interval_seconds"), 30, 1, 86400),
        "debounce_seconds": _as_int(data.get("debounce_seconds"), 5, 0, 3600),
        "heartbeat_seconds": _as_int(data.get("heartbeat_seconds"), 300, 5, 86400),
        "retry_max_seconds": _as_int(data.get("retry_max_seconds"), 300, 1, 86400),
        "stale_after_seconds": _as_int(data.get("stale_after_seconds"), 900, 30, 604800),
        "reload_seconds": _as_int(data.get("reload_seconds"), 60, 0, 86400),
    }

    dest_raw = data.get("destination")
    if dest_raw is not None and not isinstance(dest_raw, dict):
        if strict:
            raise PublishError("destination must be an object")
        dest_raw = {}
    dest = out["destination"]
    if isinstance(dest_raw, dict):
        for key in dest:
            if key in dest_raw:
                if key == "port":
                    dest["port"] = _as_int(dest_raw.get("port"), 22, 1, 65535)
                else:
                    dest[key] = _clean(dest_raw.get(key), 512)
    dest["type"] = (dest.get("type") or "directory").lower()
    if dest["type"] not in ("directory", "ssh"):
        if strict:
            raise PublishError("destination.type must be 'directory' or 'ssh'")
        dest["type"] = "directory"
    if not dest["filename"]:
        dest["filename"] = "index.html"

    if strict:
        _validate_destination(dest)
    return out


def _validate_destination(dest: dict) -> None:
    filename = dest.get("filename") or ""
    if ("/" in filename or "\\" in filename or ".." in filename
            or filename.startswith(".")):
        raise PublishError("destination.filename must be a plain file name")
    if dest["type"] == "directory":
        if not dest.get("directory"):
            raise PublishError("destination.directory is required for type 'directory'")
    elif dest["type"] == "ssh":
        host = dest.get("host") or ""
        user = dest.get("user") or ""
        path = dest.get("path") or ""
        if not host or not user or not path:
            raise PublishError("ssh destination needs host, user and path")
        if not re.match(r"^[A-Za-z0-9._:\[\]-]+$", host):
            raise PublishError("invalid ssh host")
        if not re.match(r"^[A-Za-z0-9._-]+$", user):
            raise PublishError("invalid ssh user")
        if not path.startswith("/") or any(c.isspace() for c in path):
            raise PublishError("ssh path must be an absolute path without spaces")
        for key in ("key_path", "known_hosts"):
            val = dest.get(key) or ""
            if not val or any(c.isspace() for c in val):
                raise PublishError(f"destination.{key} must be a path without spaces")


def get_config() -> dict:
    from statuspage.config import load_config
    cfg = load_config() or {}
    raw = cfg.get("publishing") if isinstance(cfg, dict) else None
    return normalize_publishing(raw if isinstance(raw, dict) else {}, strict=False)


def save_config(data: dict) -> dict:
    """Validate and persist the publishing section (admin API / pause)."""
    normalized = normalize_publishing(data, strict=True)
    from statuspage.config import _save_publishing
    _save_publishing(normalized)
    return normalized


def is_configured(cfg_or_dest) -> bool:
    dest = cfg_or_dest.get("destination") if "destination" in cfg_or_dest else cfg_or_dest
    if not isinstance(dest, dict):
        return False
    if dest.get("type") == "ssh":
        key = _resolve_path(dest.get("key_path") or "")
        return bool(dest.get("host") and dest.get("user") and dest.get("path")
                    and key and key.is_file())
    return bool(dest.get("directory") and dest.get("filename") or dest.get("directory"))


def describe_destination(dest: dict) -> dict:
    """Non-secret summary for the status API / panel."""
    out = {"type": dest.get("type", "directory")}
    if dest.get("type") == "ssh":
        out["target"] = f"{dest.get('user')}@{dest.get('host')}:{dest.get('path')}"
    else:
        directory = dest.get("directory") or ""
        out["target"] = str(_resolve_path(directory) / (dest.get("filename") or "index.html")) if directory else ""
    return out


def public_config() -> dict:
    cfg = get_config()
    dest = {k: v for k, v in cfg["destination"].items()
            if k not in _SECRET_DEST_KEYS}
    return {
        "enabled": cfg["enabled"],
        "paused": cfg["paused"],
        "destination": dest,
        "destination_summary": describe_destination(cfg["destination"]),
        "configured": is_configured(cfg),
        "interval_seconds": cfg["interval_seconds"],
        "debounce_seconds": cfg["debounce_seconds"],
        "heartbeat_seconds": cfg["heartbeat_seconds"],
        "retry_max_seconds": cfg["retry_max_seconds"],
        "stale_after_seconds": cfg["stale_after_seconds"],
        "reload_seconds": cfg["reload_seconds"],
    }


# ── Publisher state (DB table publish_state) ────────────────────────

def _state_conn() -> sqlite3.Connection:
    from statuspage.config import get_db_path
    conn = sqlite3.connect(str(get_db_path()), timeout=5)
    conn.row_factory = sqlite3.Row
    return conn


def load_state() -> dict:
    try:
        conn = _state_conn()
        try:
            rows = conn.execute("SELECT key, value FROM publish_state").fetchall()
        finally:
            conn.close()
    except Exception:
        return {}
    return {r["key"]: r["value"] for r in rows}


def save_state(**fields) -> None:
    if not fields:
        return
    conn = _state_conn()
    try:
        for key, value in fields.items():
            conn.execute(
                "INSERT INTO publish_state (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, str(value)),
            )
        conn.commit()
    finally:
        conn.close()


# ── Snapshot / fingerprint ──────────────────────────────────────────

_FINGERPRINT_KEYS = ("title", "items", "overall", "css", "logo_b64",
                     "logo_mime", "stale_after_seconds", "reload_seconds",
                     "groups", "incidents", "maintenance")


def content_fingerprint(snapshot: dict) -> str:
    """Hash of everything that affects the published page except its timestamp."""
    payload = {k: snapshot.get(k) for k in _FINGERPRINT_KEYS}
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def snapshot_for_publish(cfg: dict, now: float | None = None) -> tuple[dict, str]:
    from statuspage.render import build_snapshot_from_live
    ts = time.time() if now is None else float(now)
    when = dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc)
    snap = build_snapshot_from_live(
        generated_at=when.strftime("%Y-%m-%d %H:%M:%S UTC"),
        generated_iso=when.strftime("%Y-%m-%dT%H:%M:%SZ"),
        stale_after_seconds=cfg["stale_after_seconds"],
        reload_seconds=cfg["reload_seconds"],
    )
    return snap, content_fingerprint(snap)


def current_fingerprint(now: float | None = None) -> tuple[dict, str]:
    return snapshot_for_publish(get_config(), now=now)


# ── Push targets (P4) ───────────────────────────────────────────────

def _resolve_path(value: str) -> Path:
    from statuspage.config import get_base_dir
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = get_base_dir() / path
    return path


def push_directory(html: str, dest: dict) -> dict:
    """Atomically replace ``<directory>/<filename>`` with ``html``.

    Writes a temp file in the destination directory, fsyncs, then
    ``os.replace``s it over the final name. A viewer never sees a partial
    file, and any failure before the replace leaves the previous page intact.
    """
    directory = (dest.get("directory") or "").strip()
    filename = (dest.get("filename") or "index.html").strip()
    if not directory:
        raise PublishError("directory destination is not configured")
    if ("/" in filename or "\\" in filename or ".." in filename
            or filename.startswith(".")):
        raise PublishError("invalid destination filename")
    target_dir = _resolve_path(directory)
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise PublishError(f"cannot create destination directory: {exc}")
    final = target_dir / filename
    data = html.encode("utf-8")
    try:
        fd, tmp = tempfile.mkstemp(dir=str(target_dir), prefix=f".{filename}.",
                                   suffix=".tmp")
    except OSError as exc:
        raise PublishError(f"cannot write to destination directory: {exc}")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o644)
        os.replace(tmp, str(final))
    except Exception as exc:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise PublishError(f"directory push failed: {exc}")
    return {"type": "directory", "path": str(final), "bytes": len(data)}


def _ssh_options(dest: dict) -> list[str]:
    key = _resolve_path(dest["key_path"])
    known_hosts = _resolve_path(dest["known_hosts"])
    if not key.is_file():
        raise PublishError(f"ssh key not found: {key}")
    return [
        "-i", str(key),
        "-p", str(dest.get("port") or 22),
        "-o", "BatchMode=yes",
        "-o", "IdentitiesOnly=yes",
        "-o", "StrictHostKeyChecking=yes",
        "-o", f"UserKnownHostsFile={known_hosts}",
    ]


def push_ssh(html: str, dest: dict) -> dict:
    """Push ``html`` with rsync over SSH, then atomically move it into place.

    The key and known-hosts file are explicit, ``StrictHostKeyChecking=yes``
    refuses unknown host keys, and all subprocess arguments are passed as a
    list (no shell=True). The remote file is written to a temp name and
    ``mv``-ed over the final path so viewers never see a partial file and a
    failed push leaves the previous page intact.
    """
    host, user, remote_path = dest.get("host"), dest.get("user"), dest.get("path")
    if not (host and user and remote_path):
        raise PublishError("ssh destination is not configured")
    if not remote_path.startswith("/") or any(c.isspace() for c in remote_path):
        raise PublishError("invalid ssh destination path")
    ssh_opts = _ssh_options(dest)
    target = f"{user}@{host}"
    tmp_remote = f"{remote_path}.tmp-{os.getpid()}"
    data = html.encode("utf-8")

    fd, local_tmp = tempfile.mkstemp(prefix=".publish.", suffix=".html")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        ssh_cmd = "ssh " + " ".join(shlex.quote(a) for a in ssh_opts)
        rsync_cmd = ["rsync", "-az", "--chmod=F0644", "--timeout=30",
                     "-e", ssh_cmd, local_tmp, f"{target}:{tmp_remote}"]
        try:
            rs = subprocess.run(rsync_cmd, capture_output=True, text=True,
                                timeout=PUSH_TIMEOUT)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise PublishError(f"rsync failed: {exc}")
        if rs.returncode != 0:
            detail = (rs.stderr or rs.stdout or "").strip()[:200]
            raise PublishError(f"rsync failed: {detail or 'exit ' + str(rs.returncode)}")

        finalize = (f"mv -f -- {shlex.quote(tmp_remote)} "
                    f"{shlex.quote(remote_path)}")
        try:
            mv = subprocess.run(["ssh", *ssh_opts, target, finalize],
                                capture_output=True, text=True, timeout=PUSH_TIMEOUT)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise PublishError(f"remote finalise failed: {exc}")
        if mv.returncode != 0:
            with contextlib.suppress(Exception):
                subprocess.run(["ssh", *ssh_opts, target,
                                f"rm -f -- {shlex.quote(tmp_remote)}"],
                               capture_output=True, timeout=15)
            detail = (mv.stderr or mv.stdout or "").strip()[:200]
            raise PublishError(f"remote finalise failed: {detail or 'exit ' + str(mv.returncode)}")
    finally:
        with contextlib.suppress(OSError):
            os.unlink(local_tmp)
    return {"type": "ssh", "target": f"{target}:{remote_path}", "bytes": len(data)}


def push_html(html: str, dest: dict) -> dict:
    if dest.get("type") == "ssh":
        return push_ssh(html, dest)
    return push_directory(html, dest)


# ── Publish + alerts (P3, P5) ───────────────────────────────────────

def _send_publish_alert(ok: bool, detail: str) -> None:
    """Notify operators via the existing webhook/email outbox (best-effort)."""
    try:
        from statuspage import notify
        conf = notify.get_config()
        old_status, new_status = ("red", "green") if ok else ("green", "red")
        event = notify.build_event("Status page publishing", old_status, new_status)
        event["event"] = "publish_recovered" if ok else "publish_failed"
        event["notes"] = detail[:500]
        if conf["webhook"]["enabled"] and conf["webhook"]["url"]:
            notify.enqueue("webhook", event)
        em = conf["email"]
        if em["enabled"] and em["relay"]["host"] and em["recipients"]:
            notify.enqueue("email", event)
    except Exception as exc:
        print(f"Publish warning: alert failed ({exc})")


def publish_once(force: bool = False, manual: bool = False,
                 now: float | None = None) -> dict:
    """Render and push the current page once; record state and alert transitions."""
    cfg = get_config()
    if not manual and not cfg["enabled"]:
        return {"published": False, "reason": "disabled"}
    if not manual and cfg["paused"]:
        return {"published": False, "reason": "paused"}
    if not is_configured(cfg):
        return {"published": False, "reason": "unconfigured",
                "error": "publishing destination is not configured"}

    ts = time.time() if now is None else float(now)
    snap, fp = snapshot_for_publish(cfg, now=ts)
    state = load_state()
    if not force and fp == state.get("last_hash", ""):
        return {"published": False, "reason": "unchanged", "fingerprint": fp}

    from statuspage.render import render_static_page
    html = render_static_page(snap)
    prev_alert = state.get("alert_state", "ok")
    try:
        result = push_html(html, cfg["destination"])
    except Exception as exc:
        err = str(exc)[:300] or exc.__class__.__name__
        failures = int(state.get("consecutive_failures") or 0) + 1
        save_state(last_attempt=str(ts), last_error=err,
                   consecutive_failures=str(failures))
        if prev_alert != "failing":
            _send_publish_alert(False, err)
            save_state(alert_state="failing")
        return {"published": False, "reason": "error", "error": err,
                "failures": failures}

    save_state(last_hash=fp, last_success=str(ts), last_attempt=str(ts),
               last_error="", consecutive_failures="0",
               pending_hash="", pending_since="", alert_state="ok")
    if prev_alert == "failing":
        _send_publish_alert(True, "publishing recovered")
    return {"published": True, "reason": "published", "fingerprint": fp,
            "bytes": result.get("bytes", len(html)), "destination": result}


def maybe_publish(now: float | None = None) -> dict:
    """One publisher tick: debounce changes, retry with backoff, heartbeat."""
    cfg = get_config()
    if not cfg["enabled"]:
        return {"published": False, "reason": "disabled"}
    if cfg["paused"]:
        return {"published": False, "reason": "paused"}
    if not is_configured(cfg):
        return {"published": False, "reason": "unconfigured"}

    ts = time.time() if now is None else float(now)
    state = load_state()
    failures = int(state.get("consecutive_failures") or 0)
    if failures > 0:
        last_attempt = float(state.get("last_attempt") or 0)
        backoff = min(cfg["retry_max_seconds"],
                      max(1, cfg["interval_seconds"]) * (2 ** min(failures - 1, 10)))
        if last_attempt and ts - last_attempt < backoff:
            return {"published": False, "reason": "backoff"}

    _snap, fp = snapshot_for_publish(cfg, now=ts)
    last_hash = state.get("last_hash", "")
    if fp != last_hash:
        if last_hash == "":
            return publish_once(force=False, now=ts)   # first publish: no debounce
        pending_hash = state.get("pending_hash", "")
        pending_since = float(state.get("pending_since") or 0)
        if pending_hash != fp or not pending_since:
            save_state(pending_hash=fp, pending_since=str(ts))
            if cfg["debounce_seconds"] > 0:
                return {"published": False, "reason": "debouncing"}
        elif ts - pending_since < cfg["debounce_seconds"]:
            return {"published": False, "reason": "debouncing"}
        return publish_once(force=False, now=ts)

    save_state(pending_hash="", pending_since="")
    last_success = float(state.get("last_success") or 0)
    if last_success == 0 or ts - last_success >= cfg["heartbeat_seconds"]:
        return publish_once(force=True, now=ts)
    return {"published": False, "reason": "unchanged"}


# ── Background loop (P3) ────────────────────────────────────────────

_publisher_lock_fh = None
_thread: threading.Thread | None = None
_start_lock = threading.Lock()
_wake = threading.Event()


def _acquire_publisher_lock():
    """Exclusive per-database publisher lock; None when another process holds it."""
    try:
        from statuspage.config import get_db_path
        path = get_db_path().parent / ".publisher.lock"
        path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(path, "a+")
    except Exception as exc:
        print(f"Publisher warning: could not open lock ({exc}); not publishing")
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
            maybe_publish()
        except Exception as exc:      # the publisher must never die
            print(f"Publisher warning: tick failed ({exc})")
        interval = max(1, min(int(get_config().get("interval_seconds", 30) or 30), 60))
        _wake.wait(timeout=interval)
        _wake.clear()


def start_publisher() -> threading.Thread | None:
    """Start the single publisher thread (idempotent, one per database)."""
    global _thread, _publisher_lock_fh
    with _start_lock:
        if _thread is not None and _thread.is_alive():
            return _thread
        lock = _acquire_publisher_lock()
        if lock is None:
            return None
        _publisher_lock_fh = lock
        stop = threading.Event()
        _thread = threading.Thread(target=_loop, args=(stop,), daemon=True,
                                   name="publisher")
        _thread.start()
        return _thread

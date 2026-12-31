"""Database layer for status-my-page.

Handles schema creation, migrations, seeding, queries, and archival.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import json
import os
import sqlite3
import tempfile
import threading
from collections.abc import Callable

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX hosts degrade to in-process locking
    fcntl = None

from statuspage.config import get_db_path, get_archives_dir, load_config
from constants import (
    MAX_HISTORY_PER_ITEM,
    DEFAULT_SEED_ITEMS,
)


# ── Connection management ───────────────────────────────────────────

def get_connection() -> sqlite3.Connection:
    """Return a DB connection.

    Inside a Flask request context this is the SAME connection for the whole
    request (stored in ``g``), matching the original ``get_db()`` semantics —
    callers may call get_connection() several times and rely on one
    transactional scope. Outside a request context a fresh connection is
    returned (close it when done).
    """
    from flask import g, has_request_context

    if has_request_context():
        if "db" not in g:
            g.db = _new_connection()
        return g.db
    return _new_connection()


def _new_connection() -> sqlite3.Connection:
    db_path = get_db_path()
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


# ── Schema & Migrations ─────────────────────────────────────────────
#
# Schema changes are versioned with SQLite's `PRAGMA user_version` and applied
# on EVERY startup by migrate_db(). Previously app.py called init_db() only
# when the DB file was absent, so a database created by an older release never
# received new tables: `git pull` + restart, rebuild.sh or a new image on an
# old volume skipped every CREATE TABLE below and the new feature failed at
# runtime with "no such table".
#
# Every step MUST be idempotent (CREATE TABLE IF NOT EXISTS / guarded ALTER
# TABLE): an existing database sits at user_version 0 with its tables already
# present, and a crash between a step and its version bump re-runs the step on
# the next start.

def create_schema(db: sqlite3.Connection) -> None:
    """Create tables and backfill columns for older databases."""
    db.execute(
        """CREATE TABLE IF NOT EXISTS status_items (
            id   INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            status TEXT NOT NULL DEFAULT 'green',
            notes  TEXT DEFAULT '',
            position INTEGER NOT NULL DEFAULT 0
        )"""
    )
    try:
        db.execute("ALTER TABLE status_items ADD COLUMN notes TEXT DEFAULT ''")
        db.commit()
    except sqlite3.OperationalError:
        pass  # column already exists


def create_history_table(db: sqlite3.Connection) -> None:
    """Create history table and backfill occurred column."""
    db.execute(
        """CREATE TABLE IF NOT EXISTS status_history (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            item_id    INTEGER NOT NULL REFERENCES status_items(id),
            event_type TEXT    NOT NULL DEFAULT 'status',
            old_value  TEXT    DEFAULT '',
            new_value  TEXT    DEFAULT '',
            occurred   TEXT    NOT NULL
        )"""
    )
    # Backfill `occurred` column for pre-existing databases
    try:
        db.execute("ALTER TABLE status_history ADD COLUMN occurred TEXT NOT NULL DEFAULT '1970-01-01T00:00:00Z'")
        db.commit()
    except sqlite3.OperationalError:
        pass  # column already exists


def create_metrics_table(db: sqlite3.Connection) -> None:
    """Create the per-check golden-signal sample table.

    One row per probe *attempt* (not per state change): this is the raw
    material for latency percentiles, error rates and saturation, which the
    transition-only ``status_history`` table cannot express. Retention is
    enforced per check at write time (see ``metrics.record_sample``).
    """
    db.execute(
        """CREATE TABLE IF NOT EXISTS healthcheck_samples (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            check_name      TEXT    NOT NULL,
            service         TEXT    NOT NULL DEFAULT '',
            check_type      TEXT    NOT NULL DEFAULT '',
            started_at      TEXT    NOT NULL,
            latency_ms      REAL,
            ok              INTEGER NOT NULL DEFAULT 0,
            error_class     TEXT    NOT NULL DEFAULT '',
            http_code       INTEGER,
            bytes           INTEGER,
            budget_ratio    REAL,
            attempt         INTEGER NOT NULL DEFAULT 1,
            pool_saturation REAL
        )"""
    )
    # Aggregation queries are always "one check, newest-first, inside a window".
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_hc_samples_check_time "
        "ON healthcheck_samples (check_name, started_at)"
    )
    db.commit()


def create_notification_table(db: sqlite3.Connection) -> None:
    """Create the webhook/email delivery outbox.

    Status changes are written here inside the same transaction that records
    the change (so an alert can never be lost because a webhook was slow), and
    a background drainer delivers them. ``attempts``/``last_error`` make
    failures visible instead of silent.
    """
    db.execute(
        """CREATE TABLE IF NOT EXISTS notification_outbox (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            channel    TEXT    NOT NULL,
            payload    TEXT    NOT NULL,
            occurred   TEXT    NOT NULL,
            attempts   INTEGER NOT NULL DEFAULT 0,
            last_error TEXT    NOT NULL DEFAULT '',
            delivered  INTEGER NOT NULL DEFAULT 0,
            created_at TEXT    NOT NULL
        )"""
    )
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_notify_pending "
        "ON notification_outbox (delivered, id)"
    )
    db.commit()


def create_slack_table(db: sqlite3.Connection) -> None:
    """Create the Slack digest outbox (kept lazily creatable in slack.py too)."""
    db.execute(
        """CREATE TABLE IF NOT EXISTS slack_outbox (
            id        INTEGER PRIMARY KEY AUTOINCREMENT,
            item_name TEXT    NOT NULL,
            old_value TEXT    DEFAULT '',
            new_value TEXT    DEFAULT '',
            occurred  TEXT    NOT NULL
        )"""
    )
    db.commit()


def create_rate_limits_table(db: sqlite3.Connection) -> None:
    """Create the persisted rate-limiter state table (auth.py also creates lazily)."""
    db.execute(
        "CREATE TABLE IF NOT EXISTS rate_limits ("
        " scope TEXT PRIMARY KEY, value TEXT NOT NULL, updated REAL NOT NULL)"
    )
    db.commit()


def _migration_v1(db: sqlite3.Connection) -> None:
    """Baseline schema: every table the app expects."""
    create_schema(db)
    create_history_table(db)
    create_metrics_table(db)
    create_notification_table(db)
    create_slack_table(db)
    create_rate_limits_table(db)


def _migration_v2(db: sqlite3.Connection) -> None:
    """Publisher state (Phase 1 P3): last success hash, errors, alert state."""
    db.execute(
        """CREATE TABLE IF NOT EXISTS publish_state (
            key   TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )"""
    )
    db.commit()


def _migration_v3(db: sqlite3.Connection) -> None:
    """Phase 2 content: incidents, maintenance, update templates, service groups."""
    db.execute(
        """CREATE TABLE IF NOT EXISTS incidents (
            id                INTEGER PRIMARY KEY AUTOINCREMENT,
            title             TEXT NOT NULL,
            status            TEXT NOT NULL DEFAULT 'investigating',
            affected_services TEXT NOT NULL DEFAULT '[]',
            next_update_at    TEXT NOT NULL DEFAULT '',
            created_at        TEXT NOT NULL,
            updated_at        TEXT NOT NULL,
            resolved_at       TEXT NOT NULL DEFAULT ''
        )"""
    )
    db.execute(
        """CREATE TABLE IF NOT EXISTS incident_updates (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            incident_id INTEGER NOT NULL REFERENCES incidents(id),
            body        TEXT NOT NULL,
            status      TEXT NOT NULL DEFAULT '',
            created_at  TEXT NOT NULL
        )"""
    )
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_incident_updates_incident "
        "ON incident_updates (incident_id, id)"
    )
    db.execute(
        """CREATE TABLE IF NOT EXISTS maintenance_windows (
            id                INTEGER PRIMARY KEY AUTOINCREMENT,
            title             TEXT NOT NULL,
            description       TEXT NOT NULL DEFAULT '',
            starts_at         TEXT NOT NULL,
            ends_at           TEXT NOT NULL,
            affected_services TEXT NOT NULL DEFAULT '[]',
            created_at        TEXT NOT NULL,
            updated_at        TEXT NOT NULL
        )"""
    )
    db.execute(
        """CREATE TABLE IF NOT EXISTS update_templates (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            name       TEXT NOT NULL UNIQUE,
            body       TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )"""
    )
    db.execute(
        """CREATE TABLE IF NOT EXISTS service_groups (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            name        TEXT NOT NULL UNIQUE,
            position    INTEGER NOT NULL DEFAULT 0,
            owner       TEXT NOT NULL DEFAULT '',
            contact_url TEXT NOT NULL DEFAULT ''
        )"""
    )
    try:
        db.execute("ALTER TABLE status_items ADD COLUMN group_name TEXT NOT NULL DEFAULT ''")
    except sqlite3.OperationalError:
        pass  # column already exists
    db.commit()


def _migration_v4(db: sqlite3.Connection) -> None:
    """Phase 3: daily per-service rollups (R1) + per-service publish_latency (R3)."""
    db.execute(
        """CREATE TABLE IF NOT EXISTS daily_rollups (
            service       TEXT NOT NULL,
            day           TEXT NOT NULL,
            total         INTEGER NOT NULL DEFAULT 0,
            ok            INTEGER NOT NULL DEFAULT 0,
            latency_sum   REAL NOT NULL DEFAULT 0,
            latency_count INTEGER NOT NULL DEFAULT 0,
            latency_max   REAL NOT NULL DEFAULT 0,
            PRIMARY KEY (service, day)
        )"""
    )
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_daily_rollups_day ON daily_rollups (day)"
    )
    try:
        db.execute(
            "ALTER TABLE status_items ADD COLUMN publish_latency "
            "INTEGER NOT NULL DEFAULT 0")
    except sqlite3.OperationalError:
        pass  # column already exists
    db.commit()


# (version, label, apply). Append new steps; never edit a shipped one.
MIGRATIONS: list[tuple[int, str, Callable[[sqlite3.Connection], None]]] = [
    (1, "baseline schema including outboxes and rate limits", _migration_v1),
    (2, "publisher state table", _migration_v2),
    (3, "incidents, maintenance, templates, service groups", _migration_v3),
    (4, "daily reliability rollups and publish_latency flag", _migration_v4),
]
SCHEMA_VERSION = MIGRATIONS[-1][0]


# ── Cross-process migration lock ────────────────────────────────────

_db_lock_state = threading.local()


@contextlib.contextmanager
def db_write_lock():
    """Cross-process exclusive lock around schema migration.

    Re-entrant per thread: a nested caller reuses the held descriptor because
    a second ``flock`` on a fresh descriptor conflicts even inside one process.
    Degrades to a no-op when ``fcntl`` is unavailable rather than blocking
    startup on platforms without it.
    """
    depth = getattr(_db_lock_state, "depth", 0)
    if depth:
        _db_lock_state.depth = depth + 1
        try:
            yield
        finally:
            _db_lock_state.depth -= 1
        return

    fd = None
    path = get_db_path().parent / ".db.lock"
    if fcntl is not None:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX)
        except OSError:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            fd = None
    _db_lock_state.depth = 1
    try:
        yield
    finally:
        _db_lock_state.depth = 0
        if fd is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(fd)
            except OSError:
                pass


def apply_migrations(db: sqlite3.Connection) -> int:
    """Apply pending schema migrations on an open connection.

    Returns the number of migrations applied. Safe to call repeatedly and from
    multiple processes (callers hold ``db_write_lock``).
    """
    current = db.execute("PRAGMA user_version").fetchone()[0] or 0
    applied = 0
    for version, _label, step in MIGRATIONS:
        if version <= current:
            continue
        step(db)
        # PRAGMA values cannot be bound as parameters; version is our own int.
        db.execute(f"PRAGMA user_version = {int(version)}")
        db.commit()
        applied += 1
    return applied


def migrate_db() -> int:
    """Bring the database schema up to ``SCHEMA_VERSION``.

    Idempotent and safe to call on every startup; takes the cross-process lock
    so concurrently booting workers do not race the migration.
    """
    db_path = get_db_path()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with db_write_lock():
        db = sqlite3.connect(str(db_path), timeout=30)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA journal_mode=WAL")
            return apply_migrations(db)
        finally:
            db.close()


# ── Seeding & Sync ──────────────────────────────────────────────────

def compute_seed_items() -> list[str]:
    """Compute the list of items to seed from config.yaml."""
    items = load_config().get("items", []) or []
    seed_items = list(dict.fromkeys(
        [n.strip() for n in items if isinstance(n, str) and n.strip()]
    )) or DEFAULT_SEED_ITEMS
    return seed_items


def sync_db_to_config(db: sqlite3.Connection, config_items: list[str]) -> tuple[int, int]:
    """Sync DB rows to add any newly defined items from config_items without deleting existing items in DB.
    
    config.yaml is read-only input used to seed/add items.
    The database is the single source of truth for existing items and their state.
    Returns (deleted_count, inserted_count) where deleted_count is 0.
    """
    deleted_count = 0
    inserted_count = 0

    existing_rows = {row[0] for row in
                     db.execute("SELECT name FROM status_items").fetchall()}

    # Insert new items from config not yet in DB
    new_items = [n for n in config_items if n not in existing_rows]
    if new_items:
        max_pos = (db.execute("SELECT COALESCE(MAX(position), 0) FROM status_items").fetchone()[0])
        db.executemany(
            "INSERT INTO status_items (name, status, position) VALUES (?, 'green', ?)",
            [(n, max_pos + i + 1) for i, n in enumerate(new_items)]
        )
        inserted_count = len(new_items)

    return deleted_count, inserted_count


def restore_runtime_overrides(db: sqlite3.Connection, seed_set: set[str]) -> None:
    """No-op: DB maintains its own state."""
    pass


def restore_history_from_yaml(db: sqlite3.Connection) -> None:
    """No-op: DB maintains its own state."""
    pass


def init_db() -> None:
    """Initialize/migrate DB tables and seed items from config.yaml.

    Takes a timestamped JSON snapshot of the live DB state (into archives/)
    before seeding so admin changes survive across restarts. Archive can be
    disabled for testing with STATUS_NO_ARCHIVE=1.
    """
    # ── Pre-reset archival — save current DB state before init_db() wipes it ──
    archive_db_snapshot()

    db_path = get_db_path()
    db_path.parent.mkdir(parents=True, exist_ok=True)

    seed_items = compute_seed_items()
    seed_set = set(seed_items)

    with db_write_lock():
        db = sqlite3.connect(str(db_path), timeout=30)
        db.row_factory = sqlite3.Row
        try:
            apply_migrations(db)
            deleted_count, inserted_count = sync_db_to_config(db, seed_items)
            restore_runtime_overrides(db, seed_set)

            action = f'Rebuilt {len(seed_items)} config items from config.yaml'
            if deleted_count:
                action += f" ({deleted_count} removed)"
            if inserted_count:
                action += f", {inserted_count} added"
            print(action)

            restore_history_from_yaml(db)

            db.commit()
        finally:
            db.close()


# ── Archive snapshot ────────────────────────────────────────────────

# Keep at most this many archive snapshots (oldest deleted first).
MAX_ARCHIVES = 50


def _prune_archives() -> int:
    """Delete oldest archive snapshots beyond MAX_ARCHIVES. Returns removed count.

    Called before writing a new snapshot so archives/ can't grow unboundedly
    on hosts that restart the app frequently (systemd, gunicorn reloads).
    """
    archives_dir = get_archives_dir()
    try:
        snaps = sorted(archives_dir.glob("*.json"))
    except OSError:
        return 0
    excess = len(snaps) - (MAX_ARCHIVES - 1)  # leave room for the new one
    removed = 0
    for old in snaps[:max(0, excess)]:
        try:
            old.unlink()
            removed += 1
        except OSError:
            pass
    return removed


def archive_db_snapshot() -> None:
    """Take a timestamped JSON snapshot of current DB state before init_db() resets it.

    Archives are stored in `archives/YYYYMMDD_HHMMSS.json` and can be restored
    manually or programmatically.  Set env var STATUS_NO_ARCHIVE=1 to skip
    (useful during testing).
    """
    import os
    if os.environ.get("STATUS_NO_ARCHIVE"):
        return
    if not get_db_path().exists():
        return

    try:
        archive_db = sqlite3.connect(str(get_db_path()))
        archive_db.row_factory = sqlite3.Row
    except sqlite3.OperationalError:
        return

    try:
        rows = list(archive_db.execute(
            "SELECT id, name, status, notes, position FROM status_items ORDER BY position"
        ).fetchall())
    except sqlite3.OperationalError:
        archive_db.close()
        return

    if not rows:
        archive_db.close()
        return

    get_archives_dir().mkdir(exist_ok=True)
    _prune_archives()
    ts = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    filename = get_archives_dir() / f"{dt.datetime.now(dt.timezone.utc).strftime('%Y%m%d_%H%M%S')}.json"

    snapshot_data = {
        "timestamp": ts,
        "items": [{"id": r["id"], "name": r["name"], "status": r["status"],
                   "notes": r["notes"], "position": r["position"]} for r in rows],
    }

    archive_db.close()

    # Write atomically so partial restarts don't corrupt archives
    fd, tmp_path = tempfile.mkstemp(dir=str(get_archives_dir()), prefix=".archive_", suffix=".tmp")
    with os.fdopen(fd, "w") as fh:
        json.dump(snapshot_data, fh, indent=2)
    os.replace(tmp_path, str(filename))

    reds = sum(1 for r in snapshot_data["items"] if r["status"] == "red")
    total = len(snapshot_data["items"])
    print(f"Archived {total} items ({reds} red) -> {filename.name}")


# ── Queries ─────────────────────────────────────────────────────────

def get_all_items(db: sqlite3.Connection):
    """Red first, then degraded, then green — each group keeps its config-file position."""
    return db.execute(
        "SELECT * FROM status_items ORDER BY CASE status WHEN 'red' THEN 0 WHEN 'degraded' THEN 1 ELSE 2 END, position"
    ).fetchall()


def get_item_by_id(db: sqlite3.Connection, item_id: int):
    return db.execute("SELECT id, name, status, notes, position FROM status_items WHERE id=?", (item_id,)).fetchone()


def get_item_name(db: sqlite3.Connection, item_id: int) -> str | None:
    row = db.execute("SELECT name FROM status_items WHERE id=?", (item_id,)).fetchone()
    return row["name"] if row else None


# ── Mutations ───────────────────────────────────────────────────────

def toggle_status(db: sqlite3.Connection, item_id: int) -> str:
    """Cycle: green → degraded → red → green (also persists to yaml)."""
    row = db.execute(
        "SELECT id, name, status FROM status_items WHERE id=?", (item_id,)
    ).fetchone()
    if not row:
        return "green"

    current = row["status"]
    # Use STATUS_SORT_ORDER to determine next (green=2, degraded=1, red=0)
    # But the cycle is green → degraded → red → green
    cycle_order = ["green", "degraded", "red"]
    next_idx = (cycle_order.index(current) + 1) % len(cycle_order)
    new_status = cycle_order[next_idx]
    db.execute(
        "UPDATE status_items SET status=? WHERE id=?",
        (new_status, item_id),
    )
    return new_status


def update_name(db: sqlite3.Connection, item_id: int, name: str) -> tuple[bool, str]:
    row = db.execute("SELECT name FROM status_items WHERE id=?", (item_id,)).fetchone()
    if not row:
        return False, "Not found"
    old_name = row["name"]
    if old_name == name:
        return True, "No change"

    # Check for name conflict
    conflict = db.execute("SELECT id FROM status_items WHERE name=? AND id!=?", (name, item_id)).fetchone()
    if conflict:
        return False, "Item already exists"

    db.execute(
        "UPDATE status_items SET name = ? WHERE id = ?", (name, item_id)
    )
    return True, "OK"


def reorder(db: sqlite3.Connection, order_map: dict[int, int]) -> None:
    for item_id, order in order_map.items():
        db.execute(
            "UPDATE status_items SET position = ? WHERE id = ?",
            (order, item_id),
        )


def set_notes(db: sqlite3.Connection, item_id: int, notes: str) -> None:
    db.execute(
        "UPDATE status_items SET notes = ? WHERE id = ?",
        (notes, item_id),
    )


def add_item(db: sqlite3.Connection, name: str) -> int:
    max_pos = db.execute("SELECT COALESCE(MAX(position), 0) FROM status_items").fetchone()[0]
    cursor = db.execute(
        "INSERT INTO status_items (name, status, position) VALUES (?, 'green', ?)",
        (name, max_pos + 1),
    )
    return cursor.lastrowid or 0


def delete_item(db: sqlite3.Connection, item_id: int) -> str | None:
    row = db.execute("SELECT name FROM status_items WHERE id = ?", (item_id,)).fetchone()
    if not row:
        return None
    name = row["name"]
    db.execute("DELETE FROM status_history WHERE item_id = ?", (item_id,))
    db.execute("DELETE FROM status_items WHERE id = ?", (item_id,))
    # Re-index positions to fill the gap (batch: single statement per id)
    remaining = db.execute("SELECT id, position FROM status_items ORDER BY position").fetchall()
    for i, r in enumerate(remaining):
        db.execute("UPDATE status_items SET position = ? WHERE id = ?", (i, r["id"]))

    # Prune healthcheck config for the deleted item.
    #
    # Healthchecks are keyed by *check* name and linked to an item through the
    # optional `service` field, so the item name is NOT the key that identifies
    # a dependent check. Matching on the name alone left every check that links
    # via `service` behind as an orphan (probing forever, reporting nowhere,
    # showing a link badge to a service that no longer exists) while deleting a
    # check that merely shared the name but targeted another service. Prune by
    # the effective target instead: `service` when set, the check name otherwise.
    from statuspage.config import (
        _load_healthchecks, _save_healthchecks, config_write_lock,
    )
    with config_write_lock():
        hcs = _load_healthchecks()
        doomed = [check_name for check_name, cfg in hcs.items()
                  if (cfg.get("service") or check_name) == name]
        if doomed:
            for check_name in doomed:
                del hcs[check_name]
            _save_healthchecks(hcs)

    return name


# ── History ─────────────────────────────────────────────────────────

def record_history(db: sqlite3.Connection, item_id: int, event_type: str, old_value: str, new_value: str) -> None:
    """Insert a history row and prune old entries. Called inside same transaction as mutation."""
    ts = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    db.execute(
        "INSERT INTO status_history (item_id, event_type, old_value, new_value, occurred) VALUES (?, ?, ?, ?, ?)",
        (item_id, event_type, old_value, new_value, ts),
    )
    # Prune oldest entries beyond retention limit FOR THIS ITEM only.
    # (The outer item_id filter is required: the subquery only lists this
    # item's kept ids, so without it every OTHER item's history would be
    # wiped the moment this item records an event.)
    db.execute(
        "DELETE FROM status_history WHERE item_id = ? AND id NOT IN ("
        "  SELECT id FROM status_history WHERE item_id = ? ORDER BY id DESC LIMIT ?"
        ")",
        (item_id, item_id, MAX_HISTORY_PER_ITEM),
    )


def get_history(db: sqlite3.Connection, item_id: int):
    """Return history for a service. Public read — anyone can see status timeline."""
    row = db.execute(
        "SELECT id, name FROM status_items WHERE id=?", (item_id,)
    ).fetchone()
    if not row:
        return None

    entries = db.execute(
        "SELECT event_type, old_value, new_value, occurred "
        "FROM status_history WHERE item_id = ? ORDER BY id DESC",
        (item_id,),
    ).fetchall()

    return {
        "service": row["name"],
        "entries": [
            {
                "event_type": e["event_type"],
                "old_value": e["old_value"] or "",
                "new_value": e["new_value"] or "",
                "occurred": e["occurred"],
            }
            for e in entries
        ],
    }


def clear_history(db: sqlite3.Connection, item_id: int) -> int | None:
    """Delete all history rows for an item. Returns row count, or None if item missing."""
    row = db.execute(
        "SELECT id FROM status_items WHERE id=?", (item_id,)
    ).fetchone()
    if not row:
        return None
    cur = db.execute("DELETE FROM status_history WHERE item_id = ?", (item_id,))
    return cur.rowcount
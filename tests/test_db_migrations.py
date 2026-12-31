"""Tests for versioned, idempotent schema migrations (roadmap D2).

An existing database created by an older release must gain new tables and
columns on startup, without losing rows, without re-seeding, and without two
workers racing each other.
"""
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

import statuspage.db as dbmod

REPO = Path(__file__).resolve().parent.parent

EXPECTED_TABLES = {
    "status_items",
    "status_history",
    "healthcheck_samples",
    "notification_outbox",
    "slack_outbox",
    "rate_limits",
}

# Pre-metrics / pre-alerts schema: no notes, no occurred, none of the newer
# tables — the shape a database from an older commit has (user_version 0).
OLD_SCHEMA = """
CREATE TABLE status_items (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    name     TEXT NOT NULL UNIQUE,
    status   TEXT NOT NULL DEFAULT 'green',
    position INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE status_history (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id    INTEGER NOT NULL REFERENCES status_items(id),
    event_type TEXT    NOT NULL DEFAULT 'status',
    old_value  TEXT    DEFAULT '',
    new_value  TEXT    DEFAULT ''
);
INSERT INTO status_items (name, status, position) VALUES ('Legacy', 'degraded', 3);
INSERT INTO status_history (item_id, event_type, old_value, new_value)
    VALUES (1, 'status', 'green', 'degraded');
"""


def _make_old_db(path: Path) -> None:
    conn = sqlite3.connect(str(path))
    conn.executescript(OLD_SCHEMA)
    conn.commit()
    conn.close()


@pytest.fixture
def old_db(tmp_path, monkeypatch):
    path = tmp_path / "instance" / "status.db"
    path.parent.mkdir(parents=True)
    _make_old_db(path)
    monkeypatch.setattr(dbmod, "get_db_path", lambda: path)
    return path


def _tables(path: Path) -> set[str]:
    conn = sqlite3.connect(str(path))
    try:
        return {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        conn.close()


def _columns(path: Path, table: str) -> set[str]:
    conn = sqlite3.connect(str(path))
    try:
        return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
    finally:
        conn.close()


class TestMigrationsOnOldDatabase:
    def test_migrate_adds_tables_and_columns_preserving_rows(self, old_db):
        applied = dbmod.migrate_db()
        assert applied == dbmod.SCHEMA_VERSION

        assert EXPECTED_TABLES <= _tables(old_db)
        assert "notes" in _columns(old_db, "status_items")
        assert "occurred" in _columns(old_db, "status_history")

        conn = sqlite3.connect(str(old_db))
        try:
            row = conn.execute(
                "SELECT name, status, position FROM status_items WHERE name='Legacy'"
            ).fetchone()
            assert row == ("Legacy", "degraded", 3)
            hist = conn.execute(
                "SELECT COUNT(*) FROM status_history").fetchone()[0]
            assert hist == 1
            assert conn.execute("PRAGMA user_version").fetchone()[0] == dbmod.SCHEMA_VERSION
        finally:
            conn.close()

    def test_migrate_is_idempotent(self, old_db):
        assert dbmod.migrate_db() == dbmod.SCHEMA_VERSION
        assert dbmod.migrate_db() == 0  # already current: no work, no error

    def test_migrate_also_creates_tables_on_empty_new_file(self, tmp_path, monkeypatch):
        path = tmp_path / "instance" / "status.db"
        monkeypatch.setattr(dbmod, "get_db_path", lambda: path)
        assert dbmod.migrate_db() == dbmod.SCHEMA_VERSION
        assert EXPECTED_TABLES <= _tables(path)

    def test_concurrent_migrators_do_not_race(self, old_db):
        """Two processes booting at once both succeed; the lock serialises them."""
        pids = []
        for _ in range(2):
            pid = os.fork()
            if pid == 0:
                try:
                    dbmod.migrate_db()
                    os._exit(0)
                except BaseException:
                    os._exit(1)
            pids.append(pid)
        statuses = [os.waitpid(p, 0)[1] for p in pids]
        for st in statuses:
            assert os.WIFEXITED(st) and os.WEXITSTATUS(st) == 0, \
                f"child migration failed: status={st}"

        conn = sqlite3.connect(str(old_db))
        try:
            assert conn.execute("PRAGMA user_version").fetchone()[0] == dbmod.SCHEMA_VERSION
        finally:
            conn.close()
        assert EXPECTED_TABLES <= _tables(old_db)


class TestAppStartupMigration:
    def test_app_boots_against_old_schema_database(self, tmp_path):
        """Importing app against an old DB migrates it instead of skipping init."""
        install = tmp_path / "app"
        install.mkdir()
        for name in ("app.py", "constants.py", "input_filter.py", "healthcheck.py"):
            shutil.copy2(REPO / name, install / name)
        shutil.copytree(REPO / "statuspage", install / "statuspage",
                        ignore=shutil.ignore_patterns("__pycache__"))
        (install / "config.yaml").write_text(
            "items:\n- SvcA\n_base:\n  admin:\n    user: admin\n"
            "  server:\n    host: 127.0.0.1\n    port: 8920\n")
        db_path = install / "instance" / "status.db"
        db_path.parent.mkdir()
        _make_old_db(db_path)

        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": "/tmp",
            "STATUS_ADMIN_PASS_HASH": "scrypt:1$x$y",
            "STATUS_DISABLE_HEALTHCHECKS": "1",
            "STATUS_DISABLE_NOTIFICATIONS": "1",
            "STATUS_NO_ARCHIVE": "1",
        }
        r = subprocess.run(
            [sys.executable, "-c", "import app; print('BOOTED')"],
            cwd=str(install), env=env, capture_output=True, text=True, timeout=60)
        assert r.returncode == 0, r.stderr[-800:]
        assert "BOOTED" in r.stdout

        assert EXPECTED_TABLES <= _tables(db_path)
        assert "notes" in _columns(db_path, "status_items")
        conn = sqlite3.connect(str(db_path))
        try:
            assert conn.execute("PRAGMA user_version").fetchone()[0] == dbmod.SCHEMA_VERSION
            # Startup migrated, it did not re-seed or wipe the existing row.
            assert conn.execute(
                "SELECT name FROM status_items WHERE name='Legacy'").fetchone()
        finally:
            conn.close()

#!/usr/bin/env python3
"""
Database backup script for status-my-page.

Creates a timestamped copy of the SQLite database file using SQLite's backup API
for a consistent snapshot. Supports manual execution and cron scheduling with
configurable retention.

Usage:
    python3 scripts/backup_db.py              # Create backup with default retention (30 days)
    python3 scripts/backup_db.py --retention 7  # Keep only 7 days
    python3 scripts/backup_db.py --list        # List existing backups
    python3 scripts/backup_db.py --prune       # Prune old backups only (no new backup)
"""

import argparse
import os
import shutil
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path


# Project paths
BASE_DIR = Path(__file__).resolve().parent.parent
DB_PATH = BASE_DIR / "instance" / "status.db"
BACKUPS_DIR = BASE_DIR / "backups"
DEFAULT_RETENTION_DAYS = 30


def config_path() -> Path:
    """Resolve config.yaml (honours STATUS_CONFIG_PATH, same as the app)."""
    override = os.environ.get("STATUS_CONFIG_PATH", "").strip()
    if override:
        p = Path(override).expanduser()
        return p if p.is_absolute() else BASE_DIR / p
    return BASE_DIR / "config.yaml"


def _secure_mode(path: Path) -> None:
    """Backups hold the SMTP password/healthchecks; keep them owner-only."""
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _paired_config_backup(backup_path: Path) -> Path:
    """Backup file name pairing the config copy for a status_<ts>.db file."""
    ts = backup_path.stem.replace("status_", "")
    return BACKUPS_DIR / f"config_{ts}.yaml"


def get_connection():
    """Return a DB connection."""
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def create_backup(retention_days: int = DEFAULT_RETENTION_DAYS) -> Path:
    """Create a consistent backup of the database AND config.yaml.

    The DB snapshot uses SQLite's backup API (WAL-safe). config.yaml holds
    healthchecks, alerting credentials and settings, so it is archived
    alongside under the same timestamp, both mode 0600 (D7).
    """
    if not DB_PATH.exists():
        print(f"Database not found at {DB_PATH}")
        sys.exit(1)

    BACKUPS_DIR.mkdir(exist_ok=True)

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_filename = f"status_{timestamp}.db"
    backup_path = BACKUPS_DIR / backup_filename

    # Use SQLite's backup API for a consistent snapshot (handles WAL mode correctly)
    src_conn = get_connection()
    dst_conn = sqlite3.connect(str(backup_path))
    try:
        src_conn.backup(dst_conn)
        print(f"Backup created: {backup_filename}")
    finally:
        src_conn.close()
        dst_conn.close()
    _secure_mode(backup_path)

    cfg = config_path()
    if cfg.exists():
        cfg_backup = _paired_config_backup(backup_path)
        shutil.copyfile(cfg, cfg_backup)
        _secure_mode(cfg_backup)
        print(f"Config backup created: {cfg_backup.name}")
    else:
        print(f"Warning: no config.yaml found at {cfg} — DB backed up without config")

    # Prune old backups after successful creation
    prune_backups(retention_days)

    return backup_path


def prune_backups(retention_days: int = DEFAULT_RETENTION_DAYS) -> int:
    """Delete backup files older than retention_days."""
    if not BACKUPS_DIR.exists():
        return 0

    cutoff = datetime.now() - timedelta(days=retention_days)
    deleted = 0

    for pattern in ("status_*.db", "config_*.yaml"):
        for f in BACKUPS_DIR.glob(pattern):
            try:
                ts_str = f.stem.split("_", 1)[1]
                file_dt = datetime.strptime(ts_str, "%Y%m%d_%H%M%S")
                if file_dt < cutoff:
                    f.unlink()
                    deleted += 1
                    print(f"Deleted old backup: {f.name}")
            except ValueError:
                continue

    if deleted:
        print(f"Pruned {deleted} backup(s) older than {retention_days} days")
    return deleted


def list_backups() -> None:
    """List all existing backups with size and age."""
    if not BACKUPS_DIR.exists():
        print("No backups directory found")
        return

    backups = sorted(list(BACKUPS_DIR.glob("status_*.db")) +
                     list(BACKUPS_DIR.glob("config_*.yaml")))
    if not backups:
        print("No backups found")
        return

    print(f"{'Filename':<30} {'Size':>10} {'Age':>12} {'Date'}")
    print("-" * 70)
    now = datetime.now()
    for f in backups:
        try:
            ts_str = f.stem.split("_", 1)[1]
            file_dt = datetime.strptime(ts_str, "%Y%m%d_%H%M%S")
            age = now - file_dt
            age_str = f"{age.days}d {age.seconds//3600}h"
            size = f.stat().st_size
            size_str = f"{size/1024:.1f} KB" if size < 1024*1024 else f"{size/(1024*1024):.1f} MB"
            print(f"{f.name:<30} {size_str:>10} {age_str:>12} {file_dt.strftime('%Y-%m-%d %H:%M')}")
        except ValueError:
            print(f"{f.name:<30} {'?':>10} {'?':>12} ?")


def restore_backup(backup_name: str) -> None:
    """Restore a backup (DB + paired config.yaml) to the live paths.

    Requires stopping the app first. The config copy is restored when the
    matching ``config_<timestamp>.yaml`` exists next to the DB backup.
    """
    backup_path = BACKUPS_DIR / backup_name
    if not backup_path.exists():
        print(f"Backup not found: {backup_name}")
        sys.exit(1)

    cfg_backup = _paired_config_backup(backup_path)
    if DB_PATH.exists() or cfg_backup.exists():
        print(f"WARNING: This will overwrite the live database at {DB_PATH}")
        if cfg_backup.exists():
            print(f"         and the live config at {config_path()}")
        confirm = input("Type 'yes' to confirm: ")
        if confirm != "yes":
            print("Aborted")
            return

    # Use SQLite backup API to restore
    src_conn = sqlite3.connect(str(backup_path))
    dst_conn = sqlite3.connect(str(DB_PATH))
    try:
        src_conn.backup(dst_conn)
        print(f"Restored from {backup_name}")
    finally:
        src_conn.close()
        dst_conn.close()

    if cfg_backup.exists():
        live_cfg = config_path()
        live_cfg.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(cfg_backup, live_cfg)
        _secure_mode(live_cfg)
        print(f"Restored config from {cfg_backup.name}")
    else:
        print(f"No paired config backup ({cfg_backup.name}); config.yaml left unchanged")


def main():
    parser = argparse.ArgumentParser(description="Database backup/restore for status-my-page")
    parser.add_argument("--retention", type=int, default=DEFAULT_RETENTION_DAYS,
                        help=f"Retention period in days (default: {DEFAULT_RETENTION_DAYS})")
    parser.add_argument("--list", action="store_true", help="List existing backups")
    parser.add_argument("--prune", action="store_true", help="Prune old backups only (no new backup)")
    parser.add_argument("--restore", metavar="FILENAME", help="Restore from a backup file")

    args = parser.parse_args()

    if args.list:
        list_backups()
        return

    if args.restore:
        restore_backup(args.restore)
        return

    if args.prune:
        prune_backups(args.retention)
        return

    # Default: create backup
    create_backup(args.retention)


if __name__ == "__main__":
    main()
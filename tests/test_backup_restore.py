"""D7: backup archives DB + config.yaml together, mode 0600, and restores both.

Runs against a temp tree with the backup module's paths repointed — no test
touches the repo's real instance/ or backups/.
"""
import importlib.util
import os
import sqlite3
import stat
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent


def _load_module():
    spec = importlib.util.spec_from_file_location(
        "backup_db_for_test", REPO / "scripts" / "backup_db.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def bmod(tmp_path, monkeypatch):
    mod = _load_module()
    (tmp_path / "instance").mkdir()
    monkeypatch.setattr(mod, "BASE_DIR", tmp_path)
    monkeypatch.setattr(mod, "DB_PATH", tmp_path / "instance" / "status.db")
    monkeypatch.setattr(mod, "BACKUPS_DIR", tmp_path / "backups")
    monkeypatch.delenv("STATUS_CONFIG_PATH", raising=False)
    return mod


def _seed_db(path: Path) -> None:
    conn = sqlite3.connect(str(path))
    conn.executescript("""
        CREATE TABLE status_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT, status TEXT, notes TEXT DEFAULT '',
            position INTEGER DEFAULT 0
        );
        INSERT INTO status_items (name, status, position)
            VALUES ('API', 'degraded', 1), ('Web', 'green', 2);
    """)
    conn.commit()
    conn.close()


class TestBackupIncludesConfig:
    def test_backup_writes_db_and_config_with_0600(self, bmod):
        _seed_db(bmod.DB_PATH)
        cfg = bmod.BASE_DIR / "config.yaml"
        cfg_text = ("items:\n- API\nhealthchecks:\n  c1: {type: tcp, host: h, port: 1}\n")
        cfg.write_text(cfg_text)

        backup = bmod.create_backup()
        cfg_bak = bmod._paired_config_backup(backup)

        assert backup.exists()
        assert cfg_bak.exists()
        assert cfg_bak.read_text() == cfg_text
        assert stat.S_IMODE(backup.stat().st_mode) == 0o600
        assert stat.S_IMODE(cfg_bak.stat().st_mode) == 0o600

    def test_backup_without_config_still_succeeds(self, bmod):
        _seed_db(bmod.DB_PATH)
        backup = bmod.create_backup()
        assert backup.exists()
        assert not bmod._paired_config_backup(backup).exists()


class TestBackupRestoreRoundTrip:
    def test_restore_reproduces_identical_db_and_config(self, bmod, monkeypatch):
        _seed_db(bmod.DB_PATH)
        cfg = bmod.BASE_DIR / "config.yaml"
        cfg_text = ("items:\n- API\n- Web\n"
                    "healthchecks:\n  api: {type: tcp, host: example.com, port: 443}\n")
        cfg.write_text(cfg_text)

        backup = bmod.create_backup()

        # Wipe live state: drop the rows and change the config.
        conn = sqlite3.connect(str(bmod.DB_PATH))
        conn.execute("DELETE FROM status_items")
        conn.commit()
        conn.close()
        cfg.write_text("items: []\n")

        monkeypatch.setattr("builtins.input", lambda *_: "yes")
        bmod.restore_backup(backup.name)

        conn = sqlite3.connect(str(bmod.DB_PATH))
        rows = conn.execute(
            "SELECT name, status, position FROM status_items ORDER BY position"
        ).fetchall()
        conn.close()
        assert rows == [("API", "degraded", 1), ("Web", "green", 2)]
        assert cfg.read_text() == cfg_text
        assert stat.S_IMODE(cfg.stat().st_mode) == 0o600


class TestPrune:
    def test_prune_removes_paired_old_db_and_config(self, bmod):
        bmod.BACKUPS_DIR.mkdir()
        old_db = bmod.BACKUPS_DIR / "status_20200101_000000.db"
        old_cfg = bmod.BACKUPS_DIR / "config_20200101_000000.yaml"
        new_db = bmod.BACKUPS_DIR / "status_29990101_000000.db"
        new_cfg = bmod.BACKUPS_DIR / "config_29990101_000000.yaml"
        old_db.write_bytes(b"")
        old_cfg.write_text("x")
        new_db.write_bytes(b"")
        new_cfg.write_text("x")

        deleted = bmod.prune_backups(30)
        assert deleted == 2
        assert not old_db.exists() and not old_cfg.exists()
        assert new_db.exists() and new_cfg.exists()

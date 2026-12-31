"""D5: Docker config.yaml lives in the persistent data volume.

The container filesystem is replaced on upgrade, so config.yaml (healthchecks,
alerting, settings, admin user) must resolve inside the mounted instance/
volume, and the entrypoint must seed it only on first run.
"""
import os
import stat
import subprocess
from pathlib import Path

import statuspage.config as cfg

REPO = Path(__file__).resolve().parent.parent
ENTRYPOINT = REPO / "scripts" / "docker-entrypoint.sh"
DOCKERFILE = REPO / "Dockerfile"


class TestConfigPathOverride:
    def test_default_is_base_config_yaml(self, tmp_path, monkeypatch):
        monkeypatch.delenv("STATUS_CONFIG_PATH", raising=False)
        assert cfg._resolve_config_path(tmp_path) == tmp_path / "config.yaml"

    def test_absolute_override(self, tmp_path, monkeypatch):
        target = tmp_path / "instance" / "config.yaml"
        monkeypatch.setenv("STATUS_CONFIG_PATH", str(target))
        assert cfg._resolve_config_path(tmp_path) == target

    def test_relative_override_resolves_against_base(self, tmp_path, monkeypatch):
        monkeypatch.setenv("STATUS_CONFIG_PATH", "instance/config.yaml")
        assert cfg._resolve_config_path(tmp_path) == tmp_path / "instance" / "config.yaml"

    def test_init_config_paths_honours_override(self, tmp_path, monkeypatch):
        old_base = cfg.BASE_DIR
        try:
            target = tmp_path / "data" / "config.yaml"
            monkeypatch.setenv("STATUS_CONFIG_PATH", str(target))
            cfg.init_config_paths(tmp_path)
            assert cfg.get_config_path() == target
            # The cross-process lock follows the config file's directory.
            assert cfg._config_file_lock_path() == target.parent / ".config.lock"
        finally:
            monkeypatch.delenv("STATUS_CONFIG_PATH", raising=False)
            if old_base is not None:
                cfg.init_config_paths(old_base)


class TestDockerEntrypoint:
    def _run(self, app_dir: Path, cmd=("true",)):
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "STATUS_APP_DIR": str(app_dir),
            "STATUS_CONFIG_PATH": str(app_dir / "instance" / "config.yaml"),
        }
        return subprocess.run(["bash", str(ENTRYPOINT), *cmd],
                              capture_output=True, text=True, env=env)

    def _app(self, tmp_path: Path) -> Path:
        app = tmp_path / "app"
        app.mkdir()
        (app / "config.yaml").write_text("items:\n- SvcA\n")
        (app / "instance").mkdir()
        return app

    def test_seeds_config_into_volume_on_first_run(self, tmp_path):
        app = self._app(tmp_path)
        target = app / "instance" / "config.yaml"
        r = self._run(app)
        assert r.returncode == 0, r.stderr
        assert target.read_text() == "items:\n- SvcA\n"
        assert stat.S_IMODE(target.stat().st_mode) == 0o600

    def test_does_not_overwrite_existing_volume_config(self, tmp_path):
        app = self._app(tmp_path)
        target = app / "instance" / "config.yaml"
        target.write_text("items:\n- ProdService\n")
        r = self._run(app)
        assert r.returncode == 0, r.stderr
        assert target.read_text() == "items:\n- ProdService\n"

    def test_execs_the_server_command(self, tmp_path):
        app = self._app(tmp_path)
        r = self._run(app, cmd=("bash", "-c", "echo EXEC_OK"))
        assert r.returncode == 0, r.stderr
        assert "EXEC_OK" in r.stdout


class TestDockerfileWiring:
    def test_config_path_points_into_instance_volume(self):
        text = DOCKERFILE.read_text()
        assert "STATUS_CONFIG_PATH=/app/instance/config.yaml" in text

    def test_uses_entrypoint(self):
        text = DOCKERFILE.read_text()
        assert "ENTRYPOINT" in text and "docker-entrypoint.sh" in text

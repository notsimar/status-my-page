"""D8: CI runs the validation gate on a 3.10–3.14 matrix and releases are tagged.

Static checks on the workflow, plus a temp-git-repo test that
scripts/build_release.sh refuses an untagged HEAD and accepts a tagged one.
"""
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
WORKFLOW = REPO / ".github" / "workflows" / "ci.yml"
BUILD = REPO / "scripts" / "build_release.sh"


class TestCiWorkflow:
    def test_workflow_exists_and_runs_validate(self):
        text = WORKFLOW.read_text()
        assert "scripts/validate.sh" in text
        assert "push" in text and "pull_request" in text

    def test_matrix_covers_python_310_to_314(self):
        text = WORKFLOW.read_text()
        for ver in ("3.10", "3.11", "3.12", "3.13", "3.14"):
            assert f'"{ver}"' in text

    def test_installs_from_vendored_wheels_and_test_deps(self):
        text = WORKFLOW.read_text()
        assert "--no-index --find-links vendor" in text
        assert "pytest pytest-cov" in text

    def test_sync_check_skipped_on_pull_requests(self):
        text = WORKFLOW.read_text()
        assert "SMP_SKIP_SYNC" in text

    def test_gate_supplies_import_env_for_fresh_checkout(self):
        """Import checks must not depend on a developer's untracked .env.

        CI checks out a fresh tree with no .env; app.py refuses to import
        without STATUS_ADMIN_PASS_HASH, so A2/C1/C2 need the gate's own
        throwaway values. They must be per-command, not exported, because the
        pytest suite only sets its "testpass" hash when the variable is absent.
        """
        text = (REPO / "scripts" / "validate.sh").read_text()
        assert "E2E_HASH=$(" in text
        assert text.count('STATUS_ADMIN_PASS_HASH="$E2E_HASH"') >= 3
        assert 'export STATUS_ADMIN_PASS_HASH' not in text


class TestBuildReleaseRequiresTag:
    def _repo(self, tmp_path: Path) -> Path:
        repo = tmp_path / "repo"
        (repo / "scripts").mkdir(parents=True)
        (repo / "app.py").write_text("print('hi')\n")
        (repo / "scripts" / "build_release.sh").write_text(BUILD.read_text())
        git = ["git", "-C", str(repo), "-c", "user.email=t@example.com",
               "-c", "user.name=Test"]
        subprocess.run(git[:3] + ["init", "-q"], check=True)
        subprocess.run(git + ["add", "."], check=True)
        subprocess.run(git + ["commit", "-q", "-m", "init"], check=True)
        return repo

    def test_untagged_head_is_refused(self, tmp_path):
        repo = self._repo(tmp_path)
        r = subprocess.run(["bash", str(repo / "scripts" / "build_release.sh")],
                           capture_output=True, text=True, cwd=str(repo))
        assert r.returncode == 1
        assert "not tagged" in r.stderr + r.stdout
        assert not (repo / "dist").exists()

    def test_tagged_head_builds_tarball_with_tag_version(self, tmp_path):
        repo = self._repo(tmp_path)
        git = ["git", "-C", str(repo), "-c", "user.email=t@example.com",
               "-c", "user.name=Test"]
        subprocess.run(git + ["tag", "-a", "v9.9.9", "-m", "test"], check=True)
        r = subprocess.run(["bash", str(repo / "scripts" / "build_release.sh")],
                           capture_output=True, text=True, cwd=str(repo))
        assert r.returncode == 0, r.stderr
        assert (repo / "dist" / "status-my-page-v9.9.9.tar.gz").exists()

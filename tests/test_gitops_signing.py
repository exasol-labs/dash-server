"""The internal GitOps repository never signs, whatever the user's global Git settings say.

The server commits in the background, without a terminal or an SSH agent, so a signing key
with a passphrase makes every ``git commit`` fail.
"""

from __future__ import annotations

import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

from _helpers import base_test_config
from dash_server.app_factory import create_app
from dash_server.gitops.repo_service import GitRepoService
from dash_server.gitops.worktree_service import GitWorktreeService


def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", str(cwd), *args], check=check, capture_output=True, text=True)


@pytest.fixture(params=["throwaway-passphrase", ""], ids=["locked-key", "usable-key"])
def enable_global_signing(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Callable[[], None]:
    """Isolate Git from the machine's settings; the returned function turns on global SSH signing."""

    if shutil.which("ssh-keygen") is None:
        pytest.skip("ssh-keygen is not installed")

    home = tmp_path / "home"
    home.mkdir()
    global_config = home / "gitconfig"
    global_config.touch()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(global_config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.delenv("SSH_AUTH_SOCK", raising=False)
    # Asking for the passphrase fails at once, even when pytest runs in a terminal.
    monkeypatch.setenv("SSH_ASKPASS", "false")
    monkeypatch.setenv("SSH_ASKPASS_REQUIRE", "force")

    def enable() -> None:
        key = home / "signing-key"
        subprocess.run(
            ["ssh-keygen", "-q", "-t", "ed25519", "-N", request.param, "-C", "test", "-f", str(key)],
            check=True,
            capture_output=True,
        )
        for name, value in (
            ("user.name", "Test User"),
            ("user.email", "test@example.invalid"),
            ("user.signingkey", str(key)),
            ("gpg.format", "ssh"),
            ("commit.gpgsign", "true"),
            ("tag.gpgsign", "true"),
        ):
            _git(home, "config", "--file", str(global_config), name, value)

        # Prove the settings bite in an ordinary repository, or the tests would pass for nothing.
        control = tmp_path / "control"
        _git(tmp_path, "init", "-b", "main", str(control))
        committed = _git(control, "commit", "--allow-empty", "-m", "control", check=False)
        if request.param:
            assert committed.returncode != 0
        else:
            assert "gpgsig" in _git(control, "cat-file", "commit", "HEAD").stdout

    return enable


def _assert_nothing_signed(repo_root: Path) -> None:
    commits = _git(repo_root, "rev-list", "--all").stdout.split()
    tags = _git(repo_root, "tag", "--list").stdout.split()
    assert commits
    assert tags
    for commit in commits:
        assert "gpgsig" not in _git(repo_root, "cat-file", "commit", commit).stdout
    for tag in tags:
        assert "SIGNATURE" not in _git(repo_root, "cat-file", "tag", tag).stdout


def test_first_start_with_global_signing(tmp_path: Path, enable_global_signing: Callable[[], None]) -> None:
    enable_global_signing()

    app = create_app(base_test_config(tmp_path))

    repo_root = Path(app.config["GITOPS_REPO_PATH"])
    assert GitRepoService(str(repo_root)).is_bootstrapped()
    _assert_nothing_signed(repo_root)


def test_existing_repository_with_global_signing(tmp_path: Path, enable_global_signing: Callable[[], None]) -> None:
    repo_root = tmp_path / "gitops-repo"
    repo = GitRepoService(str(repo_root))
    repo.ensure_phase0_repository({"app.py": "app = None\n"})
    workspace = GitWorktreeService(repo, str(tmp_path / "workspaces")).ensure_workspace_dir("sales")
    # As a release without the signing settings left it.
    for key in ("commit.gpgsign", "tag.gpgsign"):
        _git(repo_root, "config", "--local", "--unset-all", key, check=False)
    enable_global_signing()

    restarted = GitRepoService(str(repo_root))
    restarted.initialize()
    # Commits in the app's linked worktree and tags the release.
    (workspace / "app.py").write_text("app = 'sales'\n")
    revision = restarted.materialize_revision(
        app_name="sales",
        revision_number=1,
        workspace_path=str(workspace),
        source_hash="source",
        dependency_lock_hash="lock",
        artifact_path=str(tmp_path / "artifacts"),
    )

    assert restarted.tag_exists(revision["git_tag"])
    _assert_nothing_signed(repo_root)

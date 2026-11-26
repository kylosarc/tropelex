"""Tests for tracked git hooks and the hook installer."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
HOOKS = ROOT / ".githooks"
INSTALLER = ROOT / "scripts" / "install_hooks.sh"


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        text=True,
        capture_output=True,
        check=False,
    )


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q")
    return path


def _install_hooks(repo: Path) -> None:
    shutil.copytree(HOOKS, repo / ".githooks", dirs_exist_ok=True)
    result = subprocess.run(
        ["bash", str(INSTALLER)],
        cwd=repo,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def _run_hook(repo: Path, name: str, **env_overrides: str) -> subprocess.CompletedProcess:
    env = {
        **os.environ,
        "TROPELEX_SKIP_HOOKS": "0",
        "PYTHON": "python3",
        **env_overrides,
    }
    return subprocess.run(
        ["bash", str(repo / ".githooks" / name)],
        cwd=repo,
        text=True,
        capture_output=True,
        check=False,
        env=env,
    )


class TestHookFiles:
    @pytest.mark.parametrize("name", ["pre-commit", "post-commit", "pre-push", "post-merge"])
    def test_hook_exists_and_is_executable(self, name):
        hook = HOOKS / name
        assert hook.is_file()
        assert os.access(hook, os.X_OK)


class TestInstaller:
    def test_sets_core_hooks_path(self, tmp_path):
        repo = _init_repo(tmp_path / "repo")

        _install_hooks(repo)

        result = _git(repo, "config", "--get", "core.hooksPath")
        assert result.stdout.strip() == ".githooks"

    def test_is_idempotent(self, tmp_path):
        repo = _init_repo(tmp_path / "repo")
        _install_hooks(repo)

        _install_hooks(repo)

        result = _git(repo, "config", "--get", "core.hooksPath")
        assert result.stdout.strip() == ".githooks"


class TestPreCommit:
    def test_blocks_staged_env_file(self, tmp_path):
        repo = _init_repo(tmp_path / "repo")
        _install_hooks(repo)
        (repo / ".env").write_text("SECRET=value\n")
        _git(repo, "add", ".env")

        result = _run_hook(repo, "pre-commit")

        assert result.returncode != 0
        assert ".env is staged" in result.stderr

    def test_passes_with_no_staged_files(self, tmp_path):
        repo = _init_repo(tmp_path / "repo")
        _install_hooks(repo)

        result = _run_hook(repo, "pre-commit")

        assert result.returncode == 0


class TestPrePush:
    def test_blocks_when_tests_fail(self, tmp_path):
        repo = _init_repo(tmp_path / "repo")
        _install_hooks(repo)

        result = _run_hook(
            repo,
            "pre-push",
            TROPELEX_TEST_CMD="false",
            TROPELEX_TRIGGER_CMD="true",
        )

        assert result.returncode != 0
        assert "Tests failed" in result.stderr

    def test_blocks_when_trigger_checks_fail(self, tmp_path):
        repo = _init_repo(tmp_path / "repo")
        _install_hooks(repo)

        result = _run_hook(
            repo,
            "pre-push",
            TROPELEX_TEST_CMD="true",
            TROPELEX_TRIGGER_CMD="false",
        )

        assert result.returncode != 0
        assert "Trigger checks failed" in result.stderr

    def test_passes_when_tests_and_triggers_pass(self, tmp_path):
        repo = _init_repo(tmp_path / "repo")
        _install_hooks(repo)

        result = _run_hook(
            repo,
            "pre-push",
            TROPELEX_TEST_CMD="true",
            TROPELEX_TRIGGER_CMD="true",
        )

        assert result.returncode == 0
        assert "✅ Pre-push checks passed" in result.stdout


class TestBackgroundHooks:
    def test_post_commit_does_not_block_on_sync_failure(self, tmp_path):
        repo = _init_repo(tmp_path / "repo")
        _install_hooks(repo)

        result = _run_hook(repo, "post-commit", TROPELEX_SYNC_CMD="false")

        assert result.returncode == 0

    def test_post_merge_does_not_block_on_sync_failure(self, tmp_path):
        repo = _init_repo(tmp_path / "repo")
        _install_hooks(repo)

        result = _run_hook(repo, "post-merge", TROPELEX_SYNC_CMD="false")

        assert result.returncode == 0

"""End-to-end automation wiring tests.

These cover the seams that unit tests intentionally stub out: a real plugin
module registering a real hook, a real trigger run persisting through the
MemoryManager, and a real temporary git repository receiving the tracked
hooks.
"""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from core.memory.manager import MemoryManager
from core.plugins.hooks import HookRegistry
from core.plugins.loader import load_plugins
from core.triggers.registry import CheckResult, record_trigger_run

ROOT = Path(__file__).parent.parent
HOOKS = ROOT / ".githooks"
INSTALLER = ROOT / "scripts" / "install_hooks.sh"


def _write_plugin(directory: Path) -> None:
    directory.mkdir(parents=True)
    (directory / "plugin.json").write_text(
        json.dumps(
            {
                "name": "integration",
                "version": "1.0.0",
                "hooks": ["post_save"],
                "entry_point": "plugin:register",
            }
        )
    )
    (directory / "plugin.py").write_text(
        """
def register(registry):
    registry.register_hook(
        "post_save", lambda ctx: {**ctx, "plugin": "integration"}, hook_type="after"
    )
"""
    )


@pytest.mark.asyncio
async def test_real_plugin_registers_and_fires(tmp_path):
    plugins_root = tmp_path / "plugins"
    _write_plugin(plugins_root / "integration")

    registry = HookRegistry()
    results = load_plugins(str(plugins_root), registry)
    fired = await registry.execute_hooks("post_save", {}, hook_type="after")

    assert results[0].loaded is True
    assert fired["plugin"] == "integration"


def test_trigger_run_persists_through_real_memory_manager(tmp_path):
    mm = MemoryManager(str(tmp_path))
    result = CheckResult(name="check", event="pre_push", passed=True, detail="ok")

    record_trigger_run("demo", mm, "pre_push", [result])

    stored = mm.get_project_memory("demo")
    assert stored["trigger_runs"][-1]["event"] == "pre_push"
    assert stored["trigger_runs"][-1]["all_passed"] is True


def test_installer_and_pre_push_hook_work_in_real_repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    shutil.copytree(HOOKS, repo / ".githooks", dirs_exist_ok=True)

    install = subprocess.run(
        ["bash", str(INSTALLER)],
        cwd=repo,
        text=True,
        capture_output=True,
        check=False,
    )
    assert install.returncode == 0, install.stderr

    hooks_path = subprocess.run(
        ["git", "config", "--get", "core.hooksPath"],
        cwd=repo,
        text=True,
        capture_output=True,
        check=False,
    )
    assert hooks_path.stdout.strip() == ".githooks"

    env = {
        **os.environ,
        "TROPELEX_SKIP_HOOKS": "0",
        "TROPELEX_TEST_CMD": "true",
        "TROPELEX_TRIGGER_CMD": "true",
    }
    hook = subprocess.run(
        ["bash", str(repo / ".githooks" / "pre-push")],
        cwd=repo,
        text=True,
        capture_output=True,
        check=False,
        env=env,
    )
    assert hook.returncode == 0
    assert "Pre-push checks passed" in hook.stdout

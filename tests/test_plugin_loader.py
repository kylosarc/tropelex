"""Tests for core.plugins.loader — plugin discovery and manifest validation."""

import json
from pathlib import Path

import pytest

from core.plugins.hooks import HookRegistry
from core.plugins.loader import (
    discover_plugins,
    load_plugin,
    load_plugins,
    validate_manifest,
)

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def plugins_root(tmp_path):
    """Create a temporary plugins directory structure."""
    return tmp_path / "plugins"


def _write_manifest(directory: Path, data: dict) -> None:
    """Write a plugin.json into *directory*, creating it if needed."""
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "plugin.json").write_text(json.dumps(data))


# ---------------------------------------------------------------------------
# discover_plugins
# ---------------------------------------------------------------------------

class TestDiscoverPlugins:
    def test_returns_empty_for_missing_dir(self, tmp_path):
        result = discover_plugins(str(tmp_path / "nope"))
        assert result == []

    def test_returns_empty_for_empty_dir(self, plugins_root):
        plugins_root.mkdir()
        assert discover_plugins(str(plugins_root)) == []

    def test_discovers_valid_plugin(self, plugins_root):
        _write_manifest(plugins_root / "alpha", {
            "name": "alpha",
            "version": "1.0.0",
            "hooks": ["on_start"],
            "entry_point": "alpha:register",
        })
        result = discover_plugins(str(plugins_root))
        assert len(result) == 1
        assert result[0]["name"] == "alpha"
        assert result[0]["version"] == "1.0.0"

    def test_discovers_multiple_plugins(self, plugins_root):
        for name in ("a", "b", "c"):
            _write_manifest(plugins_root / name, {
                "name": name,
                "version": "0.1.0",
                "hooks": [],
                "entry_point": f"{name}:main",
            })
        result = discover_plugins(str(plugins_root))
        names = [p["name"] for p in result]
        assert names == ["a", "b", "c"]

    def test_skips_subdirectory_without_manifest(self, plugins_root):
        (plugins_root / "empty-plugin").mkdir(parents=True)
        assert discover_plugins(str(plugins_root)) == []

    def test_skips_malformed_json(self, plugins_root, caplog):
        bad = plugins_root / "bad"
        bad.mkdir(parents=True)
        (bad / "plugin.json").write_text("{not valid json")
        result = discover_plugins(str(plugins_root))
        assert result == []
        assert "Skipping malformed manifest" in caplog.text

    def test_skips_invalid_schema(self, plugins_root, caplog):
        _write_manifest(plugins_root / "inv", {
            "name": "inv",
            # missing version, hooks, entry_point
        })
        result = discover_plugins(str(plugins_root))
        assert result == []
        assert "Missing required keys" in caplog.text

    def test_ignores_non_directory_entries(self, plugins_root):
        plugins_root.mkdir()
        (plugins_root / "stray-file.txt").write_text("hello")
        assert discover_plugins(str(plugins_root)) == []

    def test_returns_sorted_by_directory_name(self, plugins_root):
        for name in ("zeta", "alpha", "mu"):
            _write_manifest(plugins_root / name, {
                "name": name,
                "version": "1.0.0",
                "hooks": [],
                "entry_point": f"{name}:run",
            })
        result = discover_plugins(str(plugins_root))
        assert [p["name"] for p in result] == ["alpha", "mu", "zeta"]


# ---------------------------------------------------------------------------
# validate_manifest
# ---------------------------------------------------------------------------

class TestValidateManifest:
    VALID = {
        "name": "test",
        "version": "1.0.0",
        "hooks": ["on_start"],
        "entry_point": "test:register",
    }
    PATH = Path("/tmp/plugin.json")

    def test_valid_manifest_passes(self):
        result = validate_manifest(self.VALID, self.PATH)
        assert result is not None
        assert result["name"] == "test"
        assert result["hooks"] == ["on_start"]

    def test_rejects_non_dict(self):
        assert validate_manifest("not a dict", self.PATH) is None

    def test_rejects_missing_keys(self):
        incomplete = {"name": "x"}
        assert validate_manifest(incomplete, self.PATH) is None

    def test_rejects_empty_name(self):
        data = {**self.VALID, "name": ""}
        assert validate_manifest(data, self.PATH) is None

    def test_rejects_non_string_name(self):
        data = {**self.VALID, "name": 123}
        assert validate_manifest(data, self.PATH) is None

    def test_rejects_non_list_hooks(self):
        data = {**self.VALID, "hooks": "on_start"}
        assert validate_manifest(data, self.PATH) is None

    def test_rejects_empty_entry_point(self):
        data = {**self.VALID, "entry_point": ""}
        assert validate_manifest(data, self.PATH) is None

    def test_hooks_list_is_copied(self):
        """Returned hooks should be a new list (immutability)."""
        original = ["hook_a"]
        data = {**self.VALID, "hooks": original}
        result = validate_manifest(data, self.PATH)
        assert result["hooks"] is not original


# ---------------------------------------------------------------------------
# load_plugin / load_plugins
# ---------------------------------------------------------------------------

def _write_plugin_module(directory: Path, source: str) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "plugin.py").write_text(source)


class TestLoadPlugin:
    def test_loads_plugin_from_sibling_module(self, plugins_root):
        plugin_dir = plugins_root / "alpha"
        _write_manifest(plugin_dir, {
            "name": "alpha",
            "version": "1.0.0",
            "hooks": ["post_save"],
            "entry_point": "plugin:register",
        })
        _write_plugin_module(plugin_dir, """
def register(registry):
    registry.register_hook(
        "post_save", lambda ctx: {**ctx, "loaded": True}, hook_type="after"
    )
""")

        registry = HookRegistry()
        result = load_plugin(discover_plugins(str(plugins_root))[0], registry)

        assert result.loaded is True
        assert result.error is None
        assert registry.has_hooks("post_save")

    @pytest.mark.asyncio
    async def test_loaded_hook_actually_fires(self, plugins_root):
        plugin_dir = plugins_root / "alpha"
        _write_manifest(plugin_dir, {
            "name": "alpha",
            "version": "1.0.0",
            "hooks": ["post_save"],
            "entry_point": "plugin:register",
        })
        _write_plugin_module(plugin_dir, """
def register(registry):
    registry.register_hook(
        "post_save", lambda ctx: {**ctx, "loaded": True}, hook_type="after"
    )
""")

        registry = HookRegistry()
        load_plugin(discover_plugins(str(plugins_root))[0], registry)
        result = await registry.execute_hooks("post_save", {}, hook_type="after")

        assert result["loaded"] is True

    def test_missing_module_returns_error_not_raise(self, plugins_root):
        plugin_dir = plugins_root / "broken"
        _write_manifest(plugin_dir, {
            "name": "broken",
            "version": "1.0.0",
            "hooks": [],
            "entry_point": "does_not_exist:register",
        })

        result = load_plugin(discover_plugins(str(plugins_root))[0], HookRegistry())

        assert result.loaded is False
        assert result.error is not None

    def test_non_callable_entry_point_returns_error(self, plugins_root):
        plugin_dir = plugins_root / "bad_entry"
        _write_manifest(plugin_dir, {
            "name": "bad_entry",
            "version": "1.0.0",
            "hooks": [],
            "entry_point": "plugin:not_callable",
        })
        _write_plugin_module(plugin_dir, "not_callable = 42\n")

        result = load_plugin(discover_plugins(str(plugins_root))[0], HookRegistry())

        assert result.loaded is False
        assert "not a callable" in result.error

    def test_load_plugins_loads_every_valid_manifest(self, plugins_root):
        for name in ("alpha", "beta"):
            plugin_dir = plugins_root / name
            _write_manifest(plugin_dir, {
                "name": name,
                "version": "1.0.0",
                "hooks": ["post_save"],
                "entry_point": "plugin:register",
            })
            _write_plugin_module(plugin_dir, """
def register(registry):
    registry.register_hook("post_save", lambda ctx: ctx)
""")

        results = load_plugins(str(plugins_root), HookRegistry())

        assert [r.name for r in results] == ["alpha", "beta"]
        assert all(r.loaded for r in results)

    def test_discovered_manifest_includes_directory(self, plugins_root):
        plugin_dir = plugins_root / "alpha"
        _write_manifest(plugin_dir, {
            "name": "alpha",
            "version": "1.0.0",
            "hooks": [],
            "entry_point": "plugin:register",
        })

        manifest = discover_plugins(str(plugins_root))[0]

        assert manifest["directory"] == str(plugin_dir)

    def test_repository_example_plugin_loads(self):
        plugins_dir = Path(__file__).parent.parent / "plugins"

        results = load_plugins(str(plugins_dir), HookRegistry())

        example = next(r for r in results if r.name == "example")
        assert example.loaded is True

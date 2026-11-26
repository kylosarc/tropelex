"""
Plugin loader for Tropelex.

Discovers plugins via plugin.json manifests in a given directory.
Each manifest must conform to the schema:
    {name: str, version: str, hooks: list[str], entry_point: str}

`discover_plugins` and `validate_manifest` are pure. `load_plugin` and
`load_plugins` are the explicit opt-in step that imports plugin code and
calls its `register(registry)` hook.
"""

import importlib
import importlib.util
import json
import logging
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

REQUIRED_MANIFEST_KEYS = {"name", "version", "hooks", "entry_point"}
MANIFEST_FILENAME = "plugin.json"


@dataclass(frozen=True)
class PluginLoadResult:
    """Outcome of attempting to import and register one discovered plugin."""

    name: str
    loaded: bool
    error: str | None = None


def _read_manifest(manifest_path: Path) -> dict | None:
    """Read and parse a single plugin.json file. Returns None on failure."""
    try:
        with open(manifest_path) as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError) as exc:
        logger.warning("Skipping malformed manifest %s: %s", manifest_path, exc)
        return None


def _validate_manifest(data: dict, manifest_path: Path) -> str | None:
    """Validate manifest schema. Returns error message or None if valid."""
    if not isinstance(data, dict):
        return f"Manifest is not a JSON object: {manifest_path}"

    missing = REQUIRED_MANIFEST_KEYS - data.keys()
    if missing:
        return f"Missing required keys {missing} in {manifest_path}"

    if not isinstance(data["name"], str) or not data["name"]:
        return f"'name' must be a non-empty string in {manifest_path}"

    if not isinstance(data["version"], str) or not data["version"]:
        return f"'version' must be a non-empty string in {manifest_path}"

    if not isinstance(data["hooks"], list):
        return f"'hooks' must be a list in {manifest_path}"

    if not isinstance(data["entry_point"], str) or not data["entry_point"]:
        return f"'entry_point' must be a non-empty string in {manifest_path}"

    return None


def validate_manifest(data: dict, manifest_path: Path) -> dict | None:
    """Validate and normalize a manifest. Returns validated dict or None."""
    error = _validate_manifest(data, manifest_path)
    if error:
        logger.warning("Invalid manifest: %s", error)
        return None
    return {
        "name": data["name"],
        "version": data["version"],
        "hooks": list(data["hooks"]),
        "entry_point": data["entry_point"],
    }


def discover_plugins(plugins_dir: str) -> list[dict]:
    """Discover all valid plugins under *plugins_dir*.

    Walks immediate subdirectories looking for ``plugin.json`` files.
    Malformed or invalid manifests are skipped with a warning.

    Args:
        plugins_dir: Path to the directory containing plugin subdirectories.

    Returns:
        List of validated plugin manifest dicts, each containing
        ``name``, ``version``, ``hooks``, and ``entry_point`` keys.
    """
    base = Path(plugins_dir)
    if not base.is_dir():
        logger.warning("Plugins directory does not exist: %s", plugins_dir)
        return []

    plugins: list[dict] = []
    for child in sorted(base.iterdir()):
        if not child.is_dir():
            continue
        manifest_path = child / MANIFEST_FILENAME
        if not manifest_path.is_file():
            continue

        raw = _read_manifest(manifest_path)
        if raw is None:
            continue

        validated = validate_manifest(raw, manifest_path)
        if validated is not None:
            # Keep the directory so load_plugin can resolve a simple
            # "module:attribute" entry point that is not importable as a
            # top-level package (the common local-plugin case).
            validated["directory"] = str(child)
            plugins.append(validated)

    return plugins


def _load_module(module_name: str, plugin_dir: Path) -> Any:
    """Import *module_name*, falling back to a sibling .py file.

    A manifest's entry point is normally a fully-qualified import path, but
    local plugins frequently use a bare module name such as
    ``plugin:register``. In that case the module is loaded from the plugin's
    own directory instead of requiring the directory to be a package.
    """
    try:
        return importlib.import_module(module_name)
    except ModuleNotFoundError as exc:
        # Only fall back when the requested module itself is missing. If the
        # module exists but one of its own imports is missing, surfacing that
        # error is more useful than silently trying a different file.
        if exc.name != module_name:
            raise

        file_path = plugin_dir / f"{module_name}.py"
        if not file_path.is_file():
            raise

        safe_name = re.sub(r"[^a-zA-Z0-9_]", "_", plugin_dir.name or "plugin")
        spec_name = f"tropelex_plugin_{safe_name}_{module_name}"
        spec = importlib.util.spec_from_file_location(spec_name, file_path)
        if spec is None or spec.loader is None:
            raise ImportError(
                f"Could not load plugin module from {file_path}"
            ) from exc

        module = importlib.util.module_from_spec(spec)
        sys.modules[spec_name] = module
        try:
            spec.loader.exec_module(module)
        except Exception:
            sys.modules.pop(spec_name, None)
            raise
        return module


def load_plugin(manifest: dict, registry: Any) -> PluginLoadResult:
    """Import one discovered plugin and call its ``register(registry)`` hook.

    Loading is deliberately explicit: ``discover_plugins`` only reads
    manifests, and callers opt into executing plugin code by calling this
    function (directly or through ``load_plugins``).
    """
    name = str(manifest.get("name", "unknown"))
    entry_point = str(manifest.get("entry_point", ""))
    if ":" not in entry_point:
        error = "entry_point must be in 'module:attribute' form"
        logger.warning("Invalid plugin %s: %s", name, error)
        return PluginLoadResult(name=name, loaded=False, error=error)

    module_name, attribute = (part.strip() for part in entry_point.split(":", 1))
    plugin_dir = Path(str(manifest.get("directory", ".")))

    try:
        module = _load_module(module_name, plugin_dir)
        register = getattr(module, attribute, None)
        if not callable(register):
            raise AttributeError(
                f"entry point {entry_point!r} is not a callable attribute"
            )
        register(registry)
    except Exception as exc:  # plugin failures must not take down the host
        logger.warning("Failed to load plugin %s: %s", name, exc)
        return PluginLoadResult(name=name, loaded=False, error=str(exc))

    logger.info("Loaded plugin %s from %s", name, entry_point)
    return PluginLoadResult(name=name, loaded=True)


def load_plugins(plugins_dir: str, registry: Any) -> list[PluginLoadResult]:
    """Discover and load every valid plugin under *plugins_dir*.

    Returns one result per manifest, including failures, so callers can show
    which plugins loaded without aborting the whole set when one is broken.
    """
    return [load_plugin(manifest, registry) for manifest in discover_plugins(plugins_dir)]

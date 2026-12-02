"""Canonical project identity.

Project names arrive from cwd basenames, environment variables, API paths,
CLI arguments, and git remotes. Historically each store handled them
differently: some preserved case, some lowercased, and some silently took
``Path(name).name``. That produced real splits (``Tropelex.json`` vs
``tropelex.json``) and basename collisions between different repos.

This module is the single rule:

* canonical storage keys are lowercase ``[a-z0-9][a-z0-9_-]{0,99}``;
* path separators are rejected, never silently stripped;
* display names stay inside the memory JSON, so lowercase storage does not
  rename the project in the UI.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from core.result import Err, Ok, Result

_SAFE_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,99}$")
_INTERNAL_MEMORY_FILES = {"event_dispatcher.json", ".projects.json"}


def canonical_project_name(raw: str) -> Result[str, Err]:
    """Validate and canonicalize a project name for storage."""
    if not isinstance(raw, str):
        return Err(
            error=f"Project name must be a string, got {type(raw).__name__}",
            code="VALIDATION_ERROR",
        )

    name = raw.strip()
    if not name:
        return Err(error="Project name must not be empty", code="VALIDATION_ERROR")
    if name in {".", ".."} or any(sep in name for sep in ("/", "\\", "\x00")):
        return Err(
            error="Project name must not contain path separators",
            code="VALIDATION_ERROR",
        )

    name = name.lower()
    if not _SAFE_NAME.match(name):
        return Err(
            error=(
                "Project name must be 1-100 characters of lowercase letters, "
                "digits, hyphens, or underscores"
            ),
            code="VALIDATION_ERROR",
        )
    return Ok(value=name)


def canonical_or_raise(raw: str) -> str:
    """Canonicalize or raise ValueError at an IO boundary."""
    result = canonical_project_name(raw)
    if isinstance(result, Err):
        raise ValueError(result.error)
    return result.value


def is_project_memory(data: Any) -> bool:
    """Whether parsed JSON looks like project memory rather than internal state."""
    if not isinstance(data, dict):
        return False
    return any(
        key in data
        for key in (
            "project_name",
            "decisions",
            "session_history",
            "tech_stack",
            "preferences",
            "description",
        )
    )


def iter_project_files(memory_dir: Path) -> Iterator[tuple[Path, dict, str]]:
    """Yield ``(path, data, canonical_name)`` for real project memory files."""
    for path in sorted(memory_dir.glob("*.json")):
        if not path.is_file() or path.name in _INTERNAL_MEMORY_FILES:
            continue
        try:
            data = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        if not is_project_memory(data):
            continue
        canonical = canonical_project_name(path.stem)
        if isinstance(canonical, Err):
            continue
        yield path, data, canonical.value


def group_project_files(memory_dir: Path) -> dict[str, list[tuple[Path, dict]]]:
    """Group project memory files by canonical key."""
    groups: dict[str, list[tuple[Path, dict]]] = {}
    for path, data, canonical in iter_project_files(memory_dir):
        groups.setdefault(canonical, []).append((path, data))
    return groups


def case_variants(memory_dir: Path, canonical: str) -> list[tuple[Path, dict]]:
    """Legacy files whose stem maps to *canonical* but whose name differs."""
    return [
        (path, data)
        for path, data, name in iter_project_files(memory_dir)
        if name == canonical and path.stem != canonical
    ]


def display_name(files: list[tuple[Path, dict]], canonical: str) -> str:
    """Pick a human display name from a project's files (largest history first)."""
    if not files:
        return canonical
    _path, data = max(
        files,
        key=lambda item: (
            len(item[1].get("decisions", [])),
            len(item[1].get("session_history", [])),
            len(json.dumps(item[1], default=str)),
        ),
    )
    return str(data.get("project_name") or canonical)

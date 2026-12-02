"""Reversible project-identity migration.

Groups memory files by repo path (preferred) or canonical name, merges them
into one canonical file, registers the project, and moves superseded files to
``memory/.trash``. Sidecars (agent skills, prompt genealogy, prefetch,
RepoSeek) migrate the same way. Nothing is deleted.

Run through ``scripts/migrate_project_identity.py`` with ``--dry-run`` first.
"""

from __future__ import annotations

import json
import os
import shutil
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from core.paths import data_root
from core.project_identity import (
    canonical_project_name,
    display_name,
    iter_project_files,
)
from core.project_merge import merge_project_documents, merge_sidecar_documents
from core.project_registry import (
    normalize_repo_path,
    register_named_project,
    register_project,
    remove_project,
    resolve_project_key,
)
from core.result import Err, Ok

_SIDECAR_DIRS = ("agent_skills", "prompt_genealogy", "prefetch", "reposeek")
_PREFETCH_SUFFIX = "_genealogy"
_TEST_PREFIXES = ("test-", "test_", "friction_smoke_", "intent-check-")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _trash_dir(memory_dir: Path, label: str) -> Path:
    path = (
        memory_dir
        / ".trash"
        / f"{label}-{datetime.now(timezone.utc).strftime('%Y-%m-%d')}"
    )
    path.mkdir(parents=True, exist_ok=True)
    return path


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    with open(temp, "w") as handle:
        json.dump(data, handle, indent=2)
    os.replace(temp, path)


def _move(path: Path, dest_dir: Path) -> str:
    dest = dest_dir / f"{path.name}-{uuid.uuid4().hex[:8]}"
    shutil.move(str(path), str(dest))
    return str(dest)


def _identity_marker(path: Path, data: dict) -> str:
    repo_path = data.get("repo_path")
    if isinstance(repo_path, str) and repo_path.strip():
        try:
            return "path:" + normalize_repo_path(repo_path)
        except (OSError, ValueError):
            pass
    canonical = canonical_project_name(path.stem)
    return "canon:" + (canonical.value if isinstance(canonical, Ok) else path.stem.lower())


def _canonical_for(path: Path) -> str:
    canonical = canonical_project_name(path.stem)
    return canonical.value if isinstance(canonical, Ok) else path.stem.lower()


def _migrate_memory(
    memory_dir: Path, root: Path, dry_run: bool
) -> dict[str, Any]:
    groups: dict[str, list[tuple[Path, dict]]] = {}
    for path, data, _canonical in iter_project_files(memory_dir):
        groups.setdefault(_identity_marker(path, data), []).append((path, data))

    report: dict[str, Any] = {"groups": [], "moved": [], "errors": []}
    for _marker, files in sorted(groups.items()):
        try:
            repo_paths = {
                normalize_repo_path(data["repo_path"])
                for _path, data in files
                if isinstance(data.get("repo_path"), str) and data["repo_path"].strip()
            }
            repo_path = next(iter(repo_paths)) if len(repo_paths) == 1 else None
            canonical_hint = _canonical_for(files[0][0])
            display = display_name(files, canonical_hint)

            if dry_run:
                key = canonical_hint
            elif repo_path:
                registration = register_project(repo_path, display, base_path=str(root))
                if isinstance(registration, Err):
                    report["errors"].append(registration.error)
                    key = canonical_hint
                else:
                    key = registration.value["key"]
                    display = registration.value["display_name"]
            else:
                registration = register_named_project(
                    canonical_hint, display, base_path=str(root)
                )
                key = registration.value["key"] if isinstance(registration, Ok) else canonical_hint
                if isinstance(registration, Ok):
                    display = registration.value["display_name"]

            canonical_path = memory_dir / f"{key}.json"
            documents = [data for _path, data in files]
            merged = merge_project_documents(documents, key)
            merged["project_name"] = display
            merged["merged_from"] = sorted(path.name for path, _data in files)
            before = sum(len(data.get("decisions", [])) for _path, data in files)

            report["groups"].append(
                {
                    "key": key,
                    "display_name": display,
                    "repo_path": repo_path,
                    "sources": sorted(path.name for path, _data in files),
                    "decisions_before": before,
                    "decisions_after": len(merged.get("decisions", [])),
                }
            )

            if dry_run:
                continue
            unchanged = (
                len(files) == 1
                and files[0][0] == canonical_path
                and files[0][1].get("project_name") == display
            )
            if not unchanged:
                _write_json(canonical_path, merged)
            trash = _trash_dir(memory_dir, "project-identity")
            for path, _data in files:
                if path == canonical_path:
                    continue
                report["moved"].append(_move(path, trash))
        except Exception as exc:  # noqa: BLE001 - report and continue migrating
            report["errors"].append(f"{files[0][0].name}: {exc}")
    return report


def _sidecar_base(path: Path) -> str:
    stem = path.stem
    if path.parent.name == "prefetch" and stem.endswith(_PREFETCH_SUFFIX):
        stem = stem[: -len(_PREFETCH_SUFFIX)]
    return stem


def _migrate_sidecars(
    memory_dir: Path, root: Path, dry_run: bool
) -> dict[str, Any]:
    report: dict[str, Any] = {"groups": [], "moved": [], "errors": []}
    for dirname in _SIDECAR_DIRS:
        directory = memory_dir / dirname
        if not directory.is_dir():
            continue
        groups: dict[str, list[Path]] = {}
        for path in sorted(directory.glob("*.json")):
            base = _sidecar_base(path)
            resolved = resolve_project_key(base, base_path=str(root))
            key = resolved.value if isinstance(resolved, Ok) else _canonical_for(path)
            groups.setdefault(key, []).append(path)

        for key, paths in sorted(groups.items()):
            try:
                suffix = (
                    _PREFETCH_SUFFIX
                    if dirname == "prefetch"
                    else ""
                )
                target = directory / f"{key}{suffix}.json"
                report["groups"].append(
                    {
                        "kind": dirname,
                        "key": key,
                        "sources": sorted(path.name for path in paths),
                        "target": target.name,
                    }
                )
                if dry_run:
                    continue
                documents = []
                for path in paths:
                    try:
                        documents.append(json.loads(path.read_text()))
                    except (OSError, json.JSONDecodeError) as exc:
                        report["errors"].append(f"{path.name}: {exc}")
                if not documents:
                    continue
                merged = merge_sidecar_documents(documents, key)
                unchanged = len(paths) == 1 and paths[0] == target
                if not unchanged:
                    _write_json(target, merged)
                trash = _trash_dir(memory_dir, "project-identity")
                for path in paths:
                    if path == target:
                        continue
                    report["moved"].append(_move(path, trash))
            except Exception as exc:  # noqa: BLE001
                report["errors"].append(f"{dirname}/{key}: {exc}")
    return report


def _is_test_artifact(name: str) -> bool:
    return name.lower().startswith(_TEST_PREFIXES)


def prune_test_artifacts(
    memory_dir: Path, root: Path, dry_run: bool
) -> dict[str, Any]:
    """Move obvious test projects/sidecars to trash and unregister them."""
    report: dict[str, Any] = {"moved": [], "dry_run": dry_run}
    trash = _trash_dir(memory_dir, "test-artifacts")

    for path, _data, _canonical in iter_project_files(memory_dir):
        if not _is_test_artifact(path.stem):
            continue
        report["moved"].append(str(path) if dry_run else _move(path, trash))
        for candidate in (path.stem, path.stem.lower()):
            remove_project(candidate, base_path=str(root))

    for dirname in _SIDECAR_DIRS:
        directory = memory_dir / dirname
        if not directory.is_dir():
            continue
        for path in sorted(directory.glob("*.json")):
            if not _is_test_artifact(_sidecar_base(path)):
                continue
            report["moved"].append(str(path) if dry_run else _move(path, trash))
            for candidate in (_sidecar_base(path), _sidecar_base(path).lower()):
                remove_project(candidate, base_path=str(root))
    return report


def migrate(
    base_path: str | None = None,
    dry_run: bool = True,
    prune_tests: bool = False,
) -> dict[str, Any]:
    root = Path(base_path) if base_path else data_root()
    memory_dir = root / "memory"
    memory_dir.mkdir(parents=True, exist_ok=True)
    report: dict[str, Any] = {
        "dry_run": dry_run,
        "base_path": str(root),
        "memory": _migrate_memory(memory_dir, root, dry_run),
        "sidecars": _migrate_sidecars(memory_dir, root, dry_run),
    }
    if prune_tests:
        report["test_artifacts"] = prune_test_artifacts(memory_dir, root, dry_run)
    return report

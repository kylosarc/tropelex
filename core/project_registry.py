"""Repo registry: one stable project key per checkout path.

Basenames are not identities. Two repos can both be named ``backend``, and
the same repo can be opened with different directory casing. The registry
resolves an absolute repo path to a unique key, stores a human display name,
and keeps the git remote/fingerprint as metadata.

Keys are lowercase slugs. On a basename collision, a short path hash is
appended (``backend-7f3a2c``); the display name stays ``backend`` and the API
also returns the repo path so the UI can disambiguate.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from core.paths import data_root
from core.project_identity import canonical_project_name
from core.result import Err, Ok, Result

logger = logging.getLogger("tropelex.project_registry")

REGISTRY_FILENAME = ".projects.json"
REGISTRY_VERSION = 1


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _registry_path(base_path: str | None = None) -> Path:
    root = Path(base_path) if base_path else data_root()
    return root / "memory" / REGISTRY_FILENAME


def _load(base_path: str | None = None) -> dict[str, Any]:
    path = _registry_path(base_path)
    if not path.exists():
        return {"version": REGISTRY_VERSION, "projects": {}}
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        logger.error("Corrupt project registry %s: %s", path, exc)
        return {"version": REGISTRY_VERSION, "projects": {}}
    if not isinstance(data, dict) or not isinstance(data.get("projects"), dict):
        return {"version": REGISTRY_VERSION, "projects": {}}
    return data


def _save(data: dict[str, Any], base_path: str | None = None) -> None:
    path = _registry_path(base_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    data["version"] = REGISTRY_VERSION
    try:
        with open(temp, "w") as handle:
            json.dump(data, handle, indent=2)
        os.replace(temp, path)
    except (OSError, TypeError) as exc:
        logger.error("Failed to write project registry %s: %s", path, exc)
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass


def normalize_repo_path(repo_path: str) -> str:
    return str(Path(repo_path).expanduser().resolve())


def _git_metadata(repo_path: str) -> tuple[str | None, str | None]:
    """Best-effort (remote, fingerprint) without importing at module load."""
    try:
        from core.git_integration import get_repo_fingerprint, is_git_repo

        if not is_git_repo(repo_path):
            return None, None
        from core.git_integration import _run

        remote = _run(["git", "remote", "get-url", "origin"], repo_path)
        return remote, get_repo_fingerprint(repo_path)
    except Exception:
        return None, None


def _key_for_path(
    base_key: str, repo_path: str, projects: dict[str, dict]
) -> str:
    existing = projects.get(base_key)
    if existing is None or existing.get("repo_path") == repo_path:
        return base_key
    digest = hashlib.sha256(repo_path.encode()).hexdigest()[:6]
    key = f"{base_key}-{digest}"
    while key in projects and projects[key].get("repo_path") != repo_path:
        digest = hashlib.sha256((repo_path + key).encode()).hexdigest()[:8]
        key = f"{base_key}-{digest}"
    return key


def register_project(
    repo_path: str,
    display_name: str | None = None,
    base_path: str | None = None,
) -> Result[dict, Err]:
    """Register (or refresh) the project for a checkout path."""
    if not repo_path or not str(repo_path).strip():
        return Err(error="repo_path must not be empty", code="VALIDATION_ERROR")
    try:
        normalized = normalize_repo_path(repo_path)
    except (OSError, ValueError) as exc:
        return Err(error=f"Invalid repo_path: {exc}", code="VALIDATION_ERROR")
    if not Path(normalized).is_dir():
        return Err(
            error=f"Repository path does not exist: {normalized}",
            code="NOT_FOUND",
        )

    name = (display_name or Path(normalized).name).strip() or Path(normalized).name
    canonical = canonical_project_name(name)
    if isinstance(canonical, Err):
        # Fall back to the directory basename if a caller supplied an
        # invalid display name.
        canonical = canonical_project_name(Path(normalized).name)
    if isinstance(canonical, Err):
        return canonical
    base_key = canonical.value

    data = _load(base_path)
    projects: dict[str, dict] = data.setdefault("projects", {})

    for record in projects.values():
        if record.get("repo_path") == normalized:
            record["display_name"] = name
            record["last_seen"] = _now()
            remote, fingerprint = _git_metadata(normalized)
            if remote:
                record["git_remote"] = remote
            if fingerprint:
                record["fingerprint"] = fingerprint
            _save(data, base_path)
            return Ok(value=record)

    key = _key_for_path(base_key, normalized, projects)
    remote, fingerprint = _git_metadata(normalized)
    record = {
        "key": key,
        "display_name": name,
        "repo_path": normalized,
        "git_remote": remote,
        "fingerprint": fingerprint,
        "created": _now(),
        "last_seen": _now(),
    }
    projects[key] = record
    _save(data, base_path)
    return Ok(value=record)


def register_named_project(
    key: str,
    display_name: str | None = None,
    repo_path: str | None = None,
    base_path: str | None = None,
) -> Result[dict, Err]:
    """Register a project that has no checkout path (legacy/imported data)."""
    canonical = canonical_project_name(key)
    if isinstance(canonical, Err):
        return canonical
    key = canonical.value
    data = _load(base_path)
    projects: dict[str, dict] = data.setdefault("projects", {})
    record = projects.get(key)
    if record is None:
        record = {
            "key": key,
            "display_name": display_name or key,
            "repo_path": repo_path,
            "git_remote": None,
            "fingerprint": None,
            "created": _now(),
            "last_seen": _now(),
        }
        projects[key] = record
    else:
        if display_name:
            record["display_name"] = display_name
        if repo_path and not record.get("repo_path"):
            record["repo_path"] = repo_path
        record["last_seen"] = _now()
    _save(data, base_path)
    return Ok(value=record)


def list_projects(base_path: str | None = None) -> list[dict]:
    projects = _load(base_path).get("projects", {})
    return sorted(
        [record for record in projects.values() if isinstance(record, dict)],
        key=lambda record: (record.get("display_name") or "", record.get("key") or ""),
    )


def get_project(key: str, base_path: str | None = None) -> dict | None:
    return _load(base_path).get("projects", {}).get(key)


def resolve_project_key(
    project: str, base_path: str | None = None
) -> Result[str, Err]:
    """Resolve a key, display name, or legacy name to the canonical key."""
    raw = (project or "").strip()
    if not raw:
        return Err(error="Project name must not be empty", code="VALIDATION_ERROR")
    if any(sep in raw for sep in ("/", "\\", "\x00")) or raw in {".", ".."}:
        return Err(
            error="Project name must not contain path separators",
            code="VALIDATION_ERROR",
        )

    data = _load(base_path)
    projects: dict[str, dict] = data.get("projects", {})
    if raw in projects:
        return Ok(value=raw)

    lowered = raw.lower()
    matches = [
        key
        for key, record in projects.items()
        if str(record.get("display_name", "")).lower() == lowered
        or key.lower() == lowered
    ]
    unique = sorted(set(matches))
    if len(unique) == 1:
        return Ok(value=unique[0])
    if len(unique) > 1:
        return Err(
            error=(
                f"Project name '{raw}' is ambiguous; use one of: "
                + ", ".join(unique)
            ),
            code="AMBIGUOUS_PROJECT",
            details={"candidates": unique},
        )

    canonical = canonical_project_name(raw)
    if isinstance(canonical, Err):
        return canonical
    return Ok(value=canonical.value)


def remove_project(key: str, base_path: str | None = None) -> bool:
    data = _load(base_path)
    projects = data.get("projects", {})
    if key not in projects:
        return False
    del projects[key]
    _save(data, base_path)
    return True

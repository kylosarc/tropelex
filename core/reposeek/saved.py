"""Saved RepoSeek searches and their scheduled runs.

A saved search stores the mode (project/seed/describe), its parameters,
filters, and an interval. Running it executes the normal scan pipeline,
annotates the new batch with the saved-search id, and reports which results
were not seen in any previous run of the same saved search.

The scheduler calls ``run_due_saved_searches``; the API calls
``run_saved_search`` directly. Both share one lock so a manual run and a
scheduled run cannot execute the same scan concurrently.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone

from core.reposeek.describe import scan_from_description
from core.reposeek.filters import ResultFilters
from core.reposeek.project import scan_project
from core.reposeek.seed import scan_from_seed
from core.reposeek.storage import RepoSeekStore
from core.reposeek.urls import canonical_url
from core.result import Err, Ok, Result

logger = logging.getLogger("reposeek.saved")

SAVED_MODES = ("project", "seed", "describe")
SAVED_INTERVALS = ("manual", "daily", "weekly")
_INTERVAL_DELTAS = {
    "daily": timedelta(days=1),
    "weekly": timedelta(days=7),
}
_RUN_LOCK = asyncio.Lock()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def compute_next_run(
    interval: str, now: datetime | None = None
) -> datetime | None:
    """Next run time for an interval; None for manual searches."""
    delta = _INTERVAL_DELTAS.get(interval)
    return (now or _now()) + delta if delta else None


def _next_run_iso(interval: str, now: datetime) -> str | None:
    next_run = compute_next_run(interval, now)
    return next_run.isoformat() if next_run else None


def is_due(saved: dict, now: datetime | None = None) -> bool:
    """Whether a saved search is enabled and its next run has arrived."""
    if not saved.get("enabled", True):
        return False
    if saved.get("interval") not in _INTERVAL_DELTAS:
        return False
    next_run = _parse_iso(saved.get("next_run_at"))
    if next_run is None:
        return True
    return next_run <= (now or _now())


def validate_saved_search(
    mode: str, params: dict | None
) -> Result[None, Err]:
    """Validate mode-specific parameters before persisting a saved search."""
    params = params or {}
    if mode not in SAVED_MODES:
        return Err(
            error=f"mode must be one of: {', '.join(SAVED_MODES)}",
            code="VALIDATION_ERROR",
        )
    if mode == "seed" and not (params.get("repo_url") or "").strip():
        return Err(error="seed mode requires repo_url", code="VALIDATION_ERROR")
    if mode == "describe" and len((params.get("description") or "").strip()) < 3:
        return Err(
            error="describe mode requires a description of at least 3 characters",
            code="VALIDATION_ERROR",
        )
    return Ok(value=None)


def _saved_filters(saved: dict) -> ResultFilters:
    return ResultFilters.from_dict(saved.get("filters"))


async def _run_pipeline(
    project: str, saved: dict, refresh: bool
) -> Result[dict, Err]:
    mode = saved.get("mode")
    params = saved.get("params", {})
    filters = _saved_filters(saved)
    enrich = bool(saved.get("enrich", True))

    if mode == "seed":
        return await scan_from_seed(
            project,
            params.get("repo_url", ""),
            enrich=enrich,
            refresh=refresh,
            filters=filters,
        )
    if mode == "describe":
        return await scan_from_description(
            project,
            params.get("description", ""),
            language=params.get("language"),
            topics=params.get("topics", []),
            enrich=enrich,
            refresh=refresh,
            filters=filters,
        )
    return await scan_project(project, filters=filters)


async def run_saved_search(
    project: str, saved_id: str, refresh: bool = False
) -> Result[dict, Err]:
    """Run one saved search now, recording the batch and new-result diff."""
    store = RepoSeekStore()
    saved = store.get_saved(project, saved_id)
    if saved is None:
        return Err(
            error=f"Saved search '{saved_id}' not found for project '{project}'",
            code="NOT_FOUND",
        )

    async with _RUN_LOCK:
        return await _execute(store, project, saved, refresh)


async def _execute(
    store: RepoSeekStore, project: str, saved: dict, refresh: bool
) -> Result[dict, Err]:
    saved_id = saved.get("id", "")
    now = _now()
    result = await _run_pipeline(project, saved, refresh)

    if isinstance(result, Err):
        store.update_saved(
            project,
            saved_id,
            {
                "last_run_at": now.isoformat(),
                "last_status": "error",
                "last_error": result.error,
                "next_run_at": _next_run_iso(saved.get("interval", "manual"), now),
            },
        )
        return result

    payload = result.value
    batch_id = payload.get("batch_id", "")

    seen_urls: set[str] = set()
    for existing in store.saved_batches(project, saved_id):
        if existing.get("id") == batch_id:
            continue
        for repo in existing.get("results", []):
            seen_urls.add(canonical_url(repo.get("url", "")))

    batch = store.get_batch(project, batch_id) or {}
    new_repos = [
        repo
        for repo in batch.get("results", [])
        if canonical_url(repo.get("url", "")) not in seen_urls
    ]

    run_at = now.isoformat()
    batch = store.update_batch(
        project,
        batch_id,
        {
            "saved_search_id": saved_id,
            "saved_search_name": saved.get("name", ""),
            "run_at": run_at,
            "new_count": len(new_repos),
        },
    ) or batch

    updated = store.update_saved(
        project,
        saved_id,
        {
            "last_run_at": run_at,
            "last_batch_id": batch_id,
            "last_new_count": len(new_repos),
            "last_status": "success",
            "last_error": None,
            "next_run_at": _next_run_iso(saved.get("interval", "manual"), now),
        },
    ) or saved

    return Ok(
        value={
            "saved": updated,
            "batch_id": batch_id,
            "batch": batch,
            "new_count": len(new_repos),
            "new_repos": new_repos,
            "repos": batch.get("results", []),
        }
    )


async def run_due_saved_searches(
    base_path: str | None = None,
    now: datetime | None = None,
    project: str | None = None,
) -> list[dict]:
    """Run due saved searches (optionally scoped to one project)."""
    store = RepoSeekStore(base_path)
    due = [
        saved
        for saved in store.all_saved_searches()
        if (project is None or saved["project"] == project)
        and is_due(saved, now)
    ]
    results: list[dict] = []

    for saved in due:
        project = saved["project"]
        saved_id = saved["id"]
        result = await run_saved_search(project, saved_id)
        if isinstance(result, Ok):
            results.append(
                {
                    "project": project,
                    "saved_search_id": saved_id,
                    "status": "success",
                    "batch_id": result.value.get("batch_id"),
                    "new_count": result.value.get("new_count", 0),
                }
            )
        else:
            results.append(
                {
                    "project": project,
                    "saved_search_id": saved_id,
                    "status": "error",
                    "error": result.error,
                }
            )
            logger.warning(
                "Saved search %s/%s failed: %s", project, saved_id, result.error
            )
    return results

"""Project-profile RepoSeek scans.

Extracted from the router so scheduled/saved searches can run a project scan
without importing the API layer. Returns Result values; the router translates
them to HTTP.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from core.reposeek.clustering import cluster_results
from core.reposeek.filters import ResultFilters, apply_filters
from core.reposeek.github_client import search_github
from core.reposeek.models import SeekQuery
from core.reposeek.scoring import score_results
from core.reposeek.storage import RepoSeekStore
from core.reposeek.text import extract_search_terms
from core.result import Err, Ok, Result

logger = logging.getLogger("reposeek.project")

_README_MAX_LINES = 500
MAX_BATCH_RESULTS = 20


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _load_profile_from_memory(project: str) -> dict | None:
    """Read project data from Tropelex MemoryManager."""
    from core.memory.manager import MemoryManager

    mm = MemoryManager()
    memory = mm.get_project_memory(project)
    if memory.get("tech_stack") or memory.get("description"):
        return {
            "tech_stack": memory.get("tech_stack", []),
            "description": memory.get("description", ""),
            "patterns": memory.get("patterns", []),
        }
    return None


async def _fetch_readme_as_profile(project: str) -> dict | None:
    """Fall back to extracting a profile from the repo's README via GitHub."""
    import httpx

    url = f"https://api.github.com/repos/{project}/readme"
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(
                url,
                headers={"Accept": "application/vnd.github.raw+json"},
            )
            if resp.status_code != 200:
                return None
            lines = resp.text.splitlines()[:_README_MAX_LINES]
            text = "\n".join(lines)
            return {
                "tech_stack": [],
                "description": text[:500],
                "patterns": [],
            }
    except (httpx.ConnectError, httpx.TimeoutException):
        return None


def build_project_query(profile: dict) -> SeekQuery:
    """Build a SeekQuery from a project profile (pure)."""
    search_terms = extract_search_terms(profile.get("description", ""))
    tech_stack = profile.get("tech_stack", [])

    if search_terms:
        query_text = search_terms
    elif tech_stack:
        generic = {"python", "javascript", "html", "css", "sql"}
        distinct = [t for t in tech_stack if t.lower() not in generic]
        query_text = " ".join(distinct[:5]) if distinct else " ".join(tech_stack[:3])
    else:
        query_text = "AI tools"

    return SeekQuery(
        query=query_text,
        language=tech_stack[0] if tech_stack else None,
        topics=tech_stack,
    )


async def scan_project(
    project: str, filters: ResultFilters | None = None
) -> Result[dict, Err]:
    """Search GitHub for repos matching a Tropelex project profile."""
    filters = filters or ResultFilters()

    profile = _load_profile_from_memory(project)
    if not profile:
        profile = await _fetch_readme_as_profile(project)
    if not profile:
        return Err(error=f"Project '{project}' not found", code="NOT_FOUND")

    if not profile.get("description") and profile.get("tech_stack"):
        readme_profile = await _fetch_readme_as_profile(project)
        if readme_profile and readme_profile.get("description"):
            profile["description"] = readme_profile["description"]

    query = build_project_query(profile)

    result = await search_github(query)
    if isinstance(result, Err):
        return result

    scored = score_results(result.value, profile)

    store = RepoSeekStore()
    excluded = store.excluded_urls(project)
    allowed = apply_filters(
        [item for item in scored if item.url not in excluded], filters
    )
    filtered = cluster_results(allowed[:MAX_BATCH_RESULTS])

    batch = {
        "id": store.new_batch_id(),
        "created_at": _now_iso(),
        "depth": 0,
        "parent_batch_id": None,
        "source_item": None,
        "filters": filters.to_dict(),
        "query": query.to_dict(),
        "results": [item.to_dict() for item in filtered],
        "item_scans_used": 0,
    }
    store.add_batch(project, batch)
    return Ok(value={"batch_id": batch["id"], "depth": 0, "repos": batch["results"]})

"""
RepoSeek — FastAPI router.

Mount into the main app:
    from core.reposeek.router import router as reposeek_router
    app.include_router(reposeek_router)
"""

import logging
from datetime import datetime, timezone
from typing import Literal

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field

from core.reposeek.clustering import cluster_results
from core.reposeek.describe import scan_from_description
from core.reposeek.filters import ResultFilters, apply_filters
from core.reposeek.github_client import search_github
from core.reposeek.models import RepoResult, SeekQuery
from core.reposeek.project import scan_project
from core.reposeek.saved import (
    compute_next_run,
    run_due_saved_searches,
    run_saved_search,
    validate_saved_search,
)
from core.reposeek.scoring import score_results
from core.reposeek.seed import scan_from_seed
from core.reposeek.storage import RepoSeekStore
from core.reposeek.text import extract_search_terms as _extract_search_terms
from core.result import Err

logger = logging.getLogger("reposeek.router")

router = APIRouter(prefix="/api/reposeek", tags=["reposeek"])

_MAX_PROJECT_NAME_LEN = 64
_MAX_BATCH_RESULTS = 20
_MAX_ITEM_SCANS_PER_BATCH = 3
_MAX_SCAN_DEPTH = 2  # 0=initial, 1=first item-scan round, 2=second and final


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class ItemScanRequest(BaseModel):
    item_url: str


class ExcludeRequest(BaseModel):
    url: str
    title: str = ""


class SeedRequest(BaseModel):
    project: str
    repo_url: str = Field(..., max_length=300)
    enrich: bool = True
    refresh: bool = False
    min_stars: int = Field(0, ge=0)
    pushed_within_days: int | None = Field(None, ge=1)
    license_mode: Literal["any", "permissive", "no_copyleft", "same_as_seed"] = "any"
    include_archived: bool = True
    include_forks: bool = True


class DescribeRequest(BaseModel):
    project: str
    description: str = Field(..., min_length=3, max_length=1000)
    language: str | None = Field(None, max_length=50)
    topics: list[str] = Field(default_factory=list)
    enrich: bool = True
    refresh: bool = False
    min_stars: int = Field(0, ge=0)
    pushed_within_days: int | None = Field(None, ge=1)
    license_mode: Literal["any", "permissive", "no_copyleft"] = "any"
    include_archived: bool = True
    include_forks: bool = True


class SavedSearchRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)
    mode: Literal["project", "seed", "describe"]
    repo_url: str | None = Field(None, max_length=300)
    description: str | None = Field(None, max_length=1000)
    language: str | None = Field(None, max_length=50)
    topics: list[str] = Field(default_factory=list)
    enrich: bool = True
    interval: Literal["manual", "daily", "weekly"] = "manual"
    enabled: bool = True
    min_stars: int = Field(0, ge=0)
    pushed_within_days: int | None = Field(None, ge=1)
    license_mode: Literal["any", "permissive", "no_copyleft", "same_as_seed"] = "any"
    include_archived: bool = True
    include_forks: bool = True


class SavedSearchUpdate(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=100)
    interval: Literal["manual", "daily", "weekly"] | None = None
    enabled: bool | None = None


class SavedRunRequest(BaseModel):
    refresh: bool = False


def _validate_project(name: str) -> str:
    """Validate and return the trimmed project name.

    Raises HTTPException 422 for empty or overly long names.
    """
    name = name.strip()
    if not name:
        raise HTTPException(status_code=422, detail="Project name must not be empty")
    if len(name) > _MAX_PROJECT_NAME_LEN:
        raise HTTPException(
            status_code=422,
            detail=f"Project name must be ≤{_MAX_PROJECT_NAME_LEN} characters",
        )
    return name


def _profile_from_repo_result(repo: RepoResult) -> dict:
    """Build a profile dict (same shape a project profile uses) directly
    from an already-fetched search result -- no README fetch needed, the
    result already carries its own description."""
    return {
        "tech_stack": [repo.language] if repo.language else [],
        "description": repo.description or "",
        "patterns": [],
    }


@router.get("/scan")
async def scan(
    project: str = Query(..., description="Project name to scan for"),
    min_stars: int = Query(0, ge=0),
    pushed_within_days: int | None = Query(None, ge=1),
    license_mode: Literal["any", "permissive", "no_copyleft"] = Query("any"),
    include_archived: bool = Query(True),
    include_forks: bool = Query(True),
):
    """Search GitHub for repos matching a Tropelex project profile.

    Reads project data from memory (tech_stack, description, patterns),
    falls back to README extraction, then scores results by similarity.
    Persists the result as a new depth-0 batch. Result filters are applied
    before clustering and capping.
    """
    project = _validate_project(project)
    filters = ResultFilters(
        min_stars=min_stars,
        pushed_within_days=pushed_within_days,
        license_mode=license_mode,
        include_archived=include_archived,
        include_forks=include_forks,
    )
    result = await scan_project(project, filters)
    if isinstance(result, Err):
        _raise_scan_error(result)
    return result.value


_SEED_STATUS_BY_CODE = {
    "VALIDATION_ERROR": 422,
    "NOT_FOUND": 404,
    "RATE_LIMITED": 503,
    "NETWORK_ERROR": 502,
    "HTTP_ERROR": 502,
}


def _raise_scan_error(result: Err) -> None:
    status = _SEED_STATUS_BY_CODE.get(result.code, 500)
    headers = {"Retry-After": "60"} if result.code == "RATE_LIMITED" else None
    raise HTTPException(status_code=status, detail=result.error, headers=headers)


@router.post("/seed")
async def seed_scan(body: SeedRequest):
    """Find repos similar to a seed repository URL.

    Unlike /scan (which starts from a Tropelex project profile), this builds
    an evidence fingerprint of the seed repo -- languages, topics, README,
    dependency manifests, file-tree shape -- searches from several angles,
    enriches candidates with their own dependency lists, and scores the
    overlap. Persists a depth-0 batch carrying the seed summary.
    """
    project = _validate_project(body.project)
    result = await scan_from_seed(
        project,
        body.repo_url,
        enrich=body.enrich,
        refresh=body.refresh,
        filters=ResultFilters(
            min_stars=body.min_stars,
            pushed_within_days=body.pushed_within_days,
            license_mode=body.license_mode,
            include_archived=body.include_archived,
            include_forks=body.include_forks,
        ),
    )
    if isinstance(result, Err):
        _raise_scan_error(result)
    return result.value


@router.post("/describe")
async def describe_scan(body: DescribeRequest):
    """Find repos matching a free-text description.

    A third input mode: no project memory or seed repo required. Queries are
    built from the description's keywords (plus optional topics), then
    candidates are ranked by language, topics, description overlap, and
    IDF-weighted README coverage of the description's vocabulary.
    """
    project = _validate_project(body.project)
    result = await scan_from_description(
        project,
        body.description,
        language=body.language,
        topics=body.topics,
        enrich=body.enrich,
        refresh=body.refresh,
        filters=ResultFilters(
            min_stars=body.min_stars,
            pushed_within_days=body.pushed_within_days,
            license_mode=body.license_mode,
            include_archived=body.include_archived,
            include_forks=body.include_forks,
        ),
    )
    if isinstance(result, Err):
        _raise_scan_error(result)
    return result.value


def _saved_filters(body: SavedSearchRequest) -> dict:
    return {
        "min_stars": body.min_stars,
        "pushed_within_days": body.pushed_within_days,
        "license_mode": body.license_mode,
        "include_archived": body.include_archived,
        "include_forks": body.include_forks,
    }


@router.get("/{project}/saved")
async def list_saved_searches(project: str):
    """List this project's saved searches and their last-run status."""
    project = _validate_project(project)
    store = RepoSeekStore()
    saved = store.list_saved(project)
    return {"saved": saved, "count": len(saved)}


@router.post("/{project}/saved")
async def create_saved_search(project: str, body: SavedSearchRequest):
    """Save a project/seed/describe search for manual or scheduled runs."""
    project = _validate_project(project)
    mode = body.mode
    params: dict = {}
    if mode == "seed":
        params["repo_url"] = (body.repo_url or "").strip()
    elif mode == "describe":
        params["description"] = (body.description or "").strip()
        params["language"] = (body.language or "").strip() or None
        params["topics"] = [
            topic.strip().lower().replace(" ", "-")
            for topic in body.topics
            if topic.strip()
        ]

    validation = validate_saved_search(mode, params)
    if isinstance(validation, Err):
        raise HTTPException(status_code=422, detail=validation.error)
    if body.license_mode == "same_as_seed" and mode != "seed":
        raise HTTPException(
            status_code=422,
            detail="same_as_seed license mode requires a seed search",
        )

    now = datetime.now(timezone.utc)
    next_run = compute_next_run(body.interval, now)
    store = RepoSeekStore()
    saved = {
        "id": store.new_saved_id(),
        "name": body.name.strip(),
        "mode": mode,
        "params": params,
        "enrich": body.enrich,
        "interval": body.interval,
        "enabled": body.enabled,
        "filters": _saved_filters(body),
        "created_at": now.isoformat(),
        "last_run_at": None,
        "last_batch_id": None,
        "last_new_count": 0,
        "last_status": None,
        "last_error": None,
        "next_run_at": next_run.isoformat() if next_run else None,
    }
    store.add_saved(project, saved)
    return {"saved": saved, "count": len(store.list_saved(project))}


@router.patch("/{project}/saved/{saved_id}")
async def update_saved_search(project: str, saved_id: str, body: SavedSearchUpdate):
    """Rename, enable/disable, or change a saved search's interval."""
    project = _validate_project(project)
    updates: dict = {}
    if body.name is not None:
        updates["name"] = body.name.strip()
    if body.enabled is not None:
        updates["enabled"] = body.enabled
    if body.interval is not None:
        updates["interval"] = body.interval
        next_run = compute_next_run(body.interval)
        updates["next_run_at"] = next_run.isoformat() if next_run else None

    if not updates:
        raise HTTPException(status_code=422, detail="No fields to update")

    store = RepoSeekStore()
    saved = store.update_saved(project, saved_id, updates)
    if saved is None:
        raise HTTPException(
            status_code=404,
            detail=f"Saved search '{saved_id}' not found for project '{project}'",
        )
    return {"saved": saved}


@router.delete("/{project}/saved/{saved_id}")
async def delete_saved_search(project: str, saved_id: str):
    """Delete a saved search. Existing batches are kept."""
    project = _validate_project(project)
    store = RepoSeekStore()
    if not store.delete_saved(project, saved_id):
        raise HTTPException(
            status_code=404,
            detail=f"Saved search '{saved_id}' not found for project '{project}'",
        )
    return {"deleted": saved_id, "count": len(store.list_saved(project))}


@router.post("/{project}/saved/run-due")
async def run_due_for_project(project: str):
    """Run every due saved search for this project (manual trigger)."""
    project = _validate_project(project)
    runs = await run_due_saved_searches(project=project)
    return {"runs": runs, "count": len(runs)}


@router.post("/{project}/saved/{saved_id}/run")
async def run_saved_search_now(
    project: str, saved_id: str, body: SavedRunRequest | None = None
):
    """Run a saved search immediately and report new results vs prior runs."""
    project = _validate_project(project)
    result = await run_saved_search(
        project, saved_id, refresh=bool(body.refresh) if body else False
    )
    if isinstance(result, Err):
        _raise_scan_error(result)
    return result.value


@router.post("/{project}/batches/{batch_id}/items/scan")
async def scan_item(project: str, batch_id: str, body: ItemScanRequest):
    """Profile a single result from an existing batch as if it were its
    own project, search GitHub from that profile, and persist the result
    as a new child batch.

    Bounded on purpose: at most 3 of these per parent batch (width), at
    most 2 rounds deep total (depth 0=initial, 1, 2 — depth 2 is
    terminal). A search that comes back empty after exclude/parent-dedup
    filtering is a normal stopping point, not an error -- the batch is
    still created and returned, just with zero results.
    """
    project = _validate_project(project)
    store = RepoSeekStore()

    batch = store.get_batch(project, batch_id)
    if batch is None:
        raise HTTPException(status_code=404, detail=f"Batch '{batch_id}' not found for project '{project}'")

    if batch.get("depth", 0) >= _MAX_SCAN_DEPTH:
        raise HTTPException(
            status_code=409,
            detail=f"Max scan depth ({_MAX_SCAN_DEPTH}) reached for this batch -- no further item scans allowed.",
        )

    if batch.get("item_scans_used", 0) >= _MAX_ITEM_SCANS_PER_BATCH:
        raise HTTPException(
            status_code=409,
            detail=f"Max item scans ({_MAX_ITEM_SCANS_PER_BATCH}) already used for this batch.",
        )

    item = next((r for r in batch.get("results", []) if r.get("url") == body.item_url), None)
    if item is None:
        raise HTTPException(status_code=404, detail=f"Item '{body.item_url}' not found in batch '{batch_id}'")

    repo = RepoResult.from_dict(item)
    profile = _profile_from_repo_result(repo)

    search_terms = _extract_search_terms(profile.get("description", ""))
    tech_stack = profile.get("tech_stack", [])
    # Unlike _do_scan's "AI tools" catch-all (a project-wide default that
    # makes no sense here), the item itself is always a valid fallback
    # query -- its own owner/repo title.
    query_text = search_terms or (tech_stack[0] if tech_stack else repo.title)

    query = SeekQuery(
        query=query_text,
        language=tech_stack[0] if tech_stack else None,
        topics=tech_stack,
    )

    result = await search_github(query)
    if isinstance(result, Err):
        # Don't burn an item-scan slot on a transient API failure -- only
        # a completed search (even an empty one) counts against the cap.
        if result.code == "RATE_LIMITED":
            raise HTTPException(
                status_code=503,
                detail="GitHub API rate limit exceeded",
                headers={"Retry-After": "60"},
            )
        raise HTTPException(status_code=500, detail=result.error)

    scored = score_results(result.value, profile)

    filters = ResultFilters.from_dict(batch.get("filters"))
    seed_license = (batch.get("seed") or {}).get("license")
    excluded = store.excluded_urls(project)
    parent_urls = {r.get("url") for r in batch.get("results", [])}
    blocked = excluded | parent_urls
    allowed = apply_filters(
        [r for r in scored if r.url not in blocked],
        filters,
        seed_license=seed_license,
    )
    filtered = cluster_results(allowed[:_MAX_BATCH_RESULTS])

    store.bump_item_scans_used(project, batch_id)

    new_batch = {
        "id": store.new_batch_id(),
        "created_at": _now_iso(),
        "depth": batch["depth"] + 1,
        "parent_batch_id": batch_id,
        "source_item": {"title": repo.title, "url": repo.url},
        "filters": filters.to_dict(),
        "query": query.to_dict(),
        "results": [r.to_dict() for r in filtered],
        "item_scans_used": 0,
    }
    store.add_batch(project, new_batch)

    return {
        "batch_id": new_batch["id"],
        "depth": new_batch["depth"],
        "parent_batch_id": batch_id,
        "source_item": new_batch["source_item"],
        "item_scans_used": new_batch["item_scans_used"],
        "repos": new_batch["results"],
    }


@router.post("/{project}/batches/{batch_id}/items/research")
async def research_item(project: str, batch_id: str, body: ItemScanRequest):
    """Run a lightweight Deep Research pass on one item from an existing
    batch and import the findings as citations tagged with that repo
    (wishlist #81) -- distinct from Scan Item (which searches GitHub again
    for more similar repos): this searches the wider web for the repo
    itself, README/discussion/context Repo Seek's own GitHub Search calls
    never surface.

    Not bounded by scan depth/width like Scan Item -- there's no batch
    tree here, this is a one-shot side-effect (citations get written),
    not a new lineage node. max_steps kept low (2) since this is meant to
    stay "lightweight" per the wishlist item, not a full Deep Research run.
    """
    project = _validate_project(project)
    store = RepoSeekStore()

    batch = store.get_batch(project, batch_id)
    if batch is None:
        raise HTTPException(status_code=404, detail=f"Batch '{batch_id}' not found for project '{project}'")

    item = next((r for r in batch.get("results", []) if r.get("url") == body.item_url), None)
    if item is None:
        raise HTTPException(status_code=404, detail=f"Item '{body.item_url}' not found in batch '{batch_id}'")

    repo = RepoResult.from_dict(item)
    topic = f"{repo.title}: {repo.description}" if repo.description else repo.title

    from core.tropebook.deep_research import DeepResearchImporter
    from core.tropebook.tropebook import SourceType
    from core.tropebook.web.server import get_tropebook
    from core.tropebook.web_research_agent import run_web_deep_research
    from core.tropebook.web_researcher_client import WebResearcherError

    try:
        result = await run_web_deep_research(topic, max_steps=2, project=project)
    except WebResearcherError as exc:
        logger.error("research_item deep research failed for %r: %s", topic, exc)
        raise HTTPException(status_code=502, detail=str(exc))

    importer = DeepResearchImporter(get_tropebook())
    sources = importer.parse_markdown_research(result["report_markdown"])
    repo_tag = f"repo:{repo.title}"
    for source in sources:
        if repo_tag not in source.topics:
            source.topics.append(repo_tag)
    imported = importer.import_sources(
        sources, add_relationships=False, source_type=SourceType.WEB_RESEARCHER_MCP
    )

    return {
        "repo": {"title": repo.title, "url": repo.url},
        "topic": topic,
        "sources_found": len(sources),
        "imported": imported,
    }


@router.post("/{project}/exclude")
async def add_exclude(project: str, body: ExcludeRequest):
    """Permanently exclude a repo from future scans for this project."""
    project = _validate_project(project)
    store = RepoSeekStore()
    store.exclude_add(project, body.url, body.title)
    items = store.exclude_list(project)
    return {"excluded_count": len(items)}


@router.delete("/{project}/exclude")
async def remove_exclude(project: str, url: str = Query(..., description="URL to remove from the exclude list")):
    """Undo an exclude -- the repo can appear in scans again."""
    project = _validate_project(project)
    store = RepoSeekStore()
    if not store.exclude_remove(project, url):
        raise HTTPException(status_code=404, detail=f"'{url}' was not on the exclude list")
    items = store.exclude_list(project)
    return {"excluded_count": len(items)}


@router.get("/{project}/exclude")
async def list_exclude(project: str):
    """The project's current exclude list."""
    project = _validate_project(project)
    store = RepoSeekStore()
    items = store.exclude_list(project)
    return {"excluded": items, "count": len(items)}


@router.get("/{project}/batches")
async def list_batches(project: str):
    """Summary of every batch for this project -- powers the lineage
    breadcrumb strip. Full results are fetched per-batch via
    GET /{project}/batches/{batch_id}, not included here."""
    project = _validate_project(project)
    store = RepoSeekStore()
    batches = store.list_batches(project)
    summaries = [
        {
            "id": b.get("id"),
            "depth": b.get("depth", 0),
            "parent_batch_id": b.get("parent_batch_id"),
            "source_item": b.get("source_item"),
            "created_at": b.get("created_at"),
            "result_count": len(b.get("results", [])),
            "item_scans_used": b.get("item_scans_used", 0),
            "mode": "seed" if b.get("seed") else "describe" if b.get("describe") else "project",
        }
        for b in batches
    ]
    return {"batches": summaries, "count": len(summaries)}


@router.get("/{project}/batches/{batch_id}")
async def get_batch_detail(project: str, batch_id: str):
    """Full detail for one batch, including its results -- used to
    navigate back to an ancestor via the lineage breadcrumb without
    re-scanning."""
    project = _validate_project(project)
    store = RepoSeekStore()
    batch = store.get_batch(project, batch_id)
    if batch is None:
        raise HTTPException(status_code=404, detail=f"Batch '{batch_id}' not found for project '{project}'")
    return batch


@router.get("/{project}/export")
async def export_batches(
    project: str,
    format: str = Query("json", pattern="^(json|markdown)$"),
    batch_id: str | None = Query(None, description="Export just this batch; omit for every batch"),
):
    """Export one batch or the project's full scan history."""
    project = _validate_project(project)
    store = RepoSeekStore()

    if batch_id:
        batch = store.get_batch(project, batch_id)
        if batch is None:
            raise HTTPException(status_code=404, detail=f"Batch '{batch_id}' not found for project '{project}'")
        batches = [batch]
    else:
        batches = store.list_batches(project)

    if format == "json":
        return {"project": project, "batches": batches}

    lines = [f"# RepoSeek Export — {project}", ""]
    for b in batches:
        source_item = b.get("source_item")
        seed = b.get("seed")
        describe = b.get("describe")
        if source_item:
            lineage = f"Derived from: {source_item['title']} (round {b.get('depth', 0)})"
        elif seed:
            deps = len(seed.get("dependencies", []))
            lineage = f"Seed: {seed.get('repo')} ({deps} dependenc{'y' if deps == 1 else 'ies'})"
        elif describe:
            text = (describe.get("description") or "").strip()
            lineage = f"Description: {text[:100]}"
        else:
            lineage = "Initial scan"
        lines.append(f"## Batch {b.get('id')} — depth {b.get('depth', 0)}")
        lines.append(lineage)
        lines.append("")
        results = b.get("results", [])
        if not results:
            lines.append("_No results._")
        for r in results:
            if r.get("duplicate_of"):
                cluster_note = f" — duplicate of {r['duplicate_of']}"
            elif r.get("cluster_size", 1) > 1:
                cluster_note = f" — +{r['cluster_size'] - 1} similar"
            else:
                cluster_note = ""
            lines.append(
                f"- [{r.get('title')}]({r.get('url')}) — "
                f"{r.get('language') or 'unknown'}, {r.get('stars', 0)} stars, "
                f"score {r.get('similarity_score', 0):.2f}{cluster_note}"
            )
        lines.append("")

    return PlainTextResponse("\n".join(lines), media_type="text/markdown")

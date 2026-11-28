"""Seed-repository scanning for RepoSeek.

Pipeline: repo URL -> fingerprint -> multi-query GitHub search -> candidate
dependency enrichment -> explainable scoring -> persisted batch.

The seed is stored on the batch so a result set can always be traced back to
the evidence that produced it, even after the GitHub ranking changes.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from core.reposeek.cache import RepoSeekCache
from core.reposeek.clustering import cluster_results
from core.reposeek.filters import ResultFilters, apply_filters
from core.reposeek.fingerprint import (
    build_seed_queries,
    fingerprint_summary,
    fingerprint_to_profile,
    parse_repo_url,
)
from core.reposeek.github_client import search_github_queries
from core.reposeek.repo_fetcher import MAX_ENRICHED_RESULTS, enrich_results, fetch_repo_fingerprint
from core.reposeek.scoring import score_results
from core.reposeek.storage import RepoSeekStore
from core.result import Err, Ok, Result

logger = logging.getLogger("reposeek.seed")

MAX_BATCH_RESULTS = 20


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _canonical_url(url: str) -> str:
    return (url or "").strip().rstrip("/").lower()


async def scan_from_seed(
    project: str,
    repo_url: str,
    enrich: bool = True,
    refresh: bool = False,
    cache: RepoSeekCache | None = None,
    filters: ResultFilters | None = None,
) -> Result[dict, Err]:
    """Find repositories similar to *repo_url* and persist the batch.

    Returns Ok(payload) with batch_id, seed summary, cache stats, filters,
    and scored repos, or Err with codes the router maps to HTTP statuses.
    """
    parsed = parse_repo_url(repo_url)
    if isinstance(parsed, Err):
        return parsed
    repo = parsed.value
    filters = filters or ResultFilters()

    cache = cache or RepoSeekCache()

    fingerprint_r = await fetch_repo_fingerprint(repo, cache=cache, refresh=refresh)
    if isinstance(fingerprint_r, Err):
        return fingerprint_r
    fingerprint = fingerprint_r.value

    profile = fingerprint_to_profile(fingerprint)
    queries = build_seed_queries(fingerprint)

    search_r = await search_github_queries(queries)
    if isinstance(search_r, Err):
        return search_r

    store = RepoSeekStore()
    excluded = store.excluded_urls(project)
    blocked = {_canonical_url(f"https://github.com/{repo}")}
    blocked.update(_canonical_url(url) for url in excluded)
    candidates = [
        result for result in search_r.value if _canonical_url(result.url) not in blocked
    ]

    if enrich:
        candidates = await enrich_results(
            candidates,
            limit=MAX_ENRICHED_RESULTS,
            cache=cache,
            refresh=refresh,
            seed=fingerprint,
        )

    scored = score_results(candidates, profile)
    allowed = apply_filters(
        [result for result in scored if _canonical_url(result.url) not in blocked],
        filters,
        seed_license=fingerprint.license,
    )
    filtered = cluster_results(allowed[:MAX_BATCH_RESULTS])

    seed_summary = fingerprint_summary(fingerprint)
    cache_stats = cache.stats()
    batch = {
        "id": store.new_batch_id(),
        "created_at": _now_iso(),
        "depth": 0,
        "parent_batch_id": None,
        "source_item": None,
        "seed": seed_summary,
        "cache": cache_stats,
        "filters": filters.to_dict(),
        "query": {"mode": "seed", "repo": repo, "queries": queries},
        "results": [result.to_dict() for result in filtered],
        "item_scans_used": 0,
    }
    store.add_batch(project, batch)

    return Ok(
        value={
            "batch_id": batch["id"],
            "depth": 0,
            "seed": seed_summary,
            "cache": cache_stats,
            "filters": filters.to_dict(),
            "repos": batch["results"],
        }
    )

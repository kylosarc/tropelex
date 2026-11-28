"""Description-based RepoSeek scans.

Third input mode alongside project profiles and seed repos: the user
describes what they want to build, and candidates are ranked by language,
topics, description overlap, and IDF-weighted README coverage of the
description's distinctive vocabulary. No fingerprint or manifest fetch is
required; only READMEs, which are cached.
"""

from __future__ import annotations

from datetime import datetime, timezone

from core.reposeek.cache import RepoSeekCache
from core.reposeek.clustering import cluster_results
from core.reposeek.filters import ResultFilters, apply_filters
from core.reposeek.github_client import search_github_queries
from core.reposeek.repo_fetcher import MAX_ENRICHED_RESULTS, enrich_readmes
from core.reposeek.scoring import score_results
from core.reposeek.storage import RepoSeekStore
from core.reposeek.text import extract_search_terms
from core.reposeek.urls import canonical_url
from core.result import Err, Ok, Result

MAX_BATCH_RESULTS = 20
_MAX_DESCRIPTION_CHARS = 1_000


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _normalize_topics(topics: list[str] | None) -> list[str]:
    normalized: list[str] = []
    for topic in topics or []:
        cleaned = (topic or "").strip().lower().replace(" ", "-")
        if cleaned and cleaned not in normalized:
            normalized.append(cleaned)
    return normalized[:8]


def build_describe_queries(
    description: str, topics: list[str] | None = None, max_queries: int = 3
) -> list[str]:
    """Build narrow GitHub queries from a free-text description."""
    terms = extract_search_terms(description, max_words=3)
    queries: list[str] = []
    if terms:
        queries.append(terms)
        queries.append(f"{terms} in:readme")

    normalized_topics = _normalize_topics(topics)
    if normalized_topics:
        queries.append(" ".join(f"topic:{topic}" for topic in normalized_topics[:4]))

    if not queries:
        fallback = (description or "").strip()[:80]
        if fallback:
            queries.append(fallback)

    unique: list[str] = []
    for query in queries:
        if query and query not in unique:
            unique.append(query)
    return unique[:max_queries]


async def scan_from_description(
    project: str,
    description: str,
    language: str | None = None,
    topics: list[str] | None = None,
    enrich: bool = True,
    refresh: bool = False,
    cache: RepoSeekCache | None = None,
    filters: ResultFilters | None = None,
) -> Result[dict, Err]:
    """Find repos matching a free-text description and persist the batch."""
    description = (description or "").strip()
    if len(description) < 3:
        return Err(
            error="Description must be at least 3 characters",
            code="VALIDATION_ERROR",
        )
    if len(description) > _MAX_DESCRIPTION_CHARS:
        return Err(
            error=f"Description must be ≤{_MAX_DESCRIPTION_CHARS} characters",
            code="VALIDATION_ERROR",
        )

    language = (language or "").strip() or None
    normalized_topics = _normalize_topics(topics)
    cache = cache or RepoSeekCache()
    filters = filters or ResultFilters()

    queries = build_describe_queries(description, normalized_topics)
    search_r = await search_github_queries(queries)
    if isinstance(search_r, Err):
        return search_r

    store = RepoSeekStore()
    blocked = {canonical_url(url) for url in store.excluded_urls(project)}
    candidates = [
        result
        for result in search_r.value
        if canonical_url(result.url) not in blocked
    ]

    if enrich:
        candidates = await enrich_readmes(
            candidates,
            description,
            limit=MAX_ENRICHED_RESULTS,
            cache=cache,
            refresh=refresh,
        )

    profile = {
        "tech_stack": [language] if language else [],
        "description": description,
        "patterns": [],
        "topics": normalized_topics,
        "mode": "describe",
    }
    scored = score_results(candidates, profile)
    allowed = apply_filters(
        [result for result in scored if canonical_url(result.url) not in blocked],
        filters,
    )
    filtered = cluster_results(allowed[:MAX_BATCH_RESULTS])

    describe_summary = {
        "description": description,
        "language": language,
        "topics": normalized_topics,
    }
    cache_stats = cache.stats()
    batch = {
        "id": store.new_batch_id(),
        "created_at": _now_iso(),
        "depth": 0,
        "parent_batch_id": None,
        "source_item": None,
        "describe": describe_summary,
        "cache": cache_stats,
        "filters": filters.to_dict(),
        "query": {"mode": "describe", "queries": queries},
        "results": [result.to_dict() for result in filtered],
        "item_scans_used": 0,
    }
    store.add_batch(project, batch)

    return Ok(
        value={
            "batch_id": batch["id"],
            "depth": 0,
            "describe": describe_summary,
            "cache": cache_stats,
            "filters": filters.to_dict(),
            "repos": batch["results"],
        }
    )

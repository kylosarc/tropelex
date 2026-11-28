"""GitHub IO for RepoSeek fingerprints and candidate enrichment.

Kept separate from the pure fingerprint module so parsing stays testable
without HTTP, and separate from the seed pipeline so candidate generation
and IO can be swapped independently.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, replace
from typing import Any
from urllib.parse import quote

import httpx

from core.github.search_client import DEFAULT_TIMEOUT, auth_headers, get_token
from core.reposeek.cache import RepoSeekCache
from core.reposeek.fingerprint import (
    MANIFEST_PARSERS,
    RepoFingerprint,
    build_fingerprint,
    manifest_candidates,
    parse_manifest,
)
from core.reposeek.models import RepoResult
from core.reposeek.similarity import (
    file_tree_similarity,
    query_readme_similarities,
    readme_similarities,
)
from core.result import Err, Ok, Result

logger = logging.getLogger("reposeek.repo_fetcher")

GITHUB_API_URL = "https://api.github.com"
README_MAX_CHARS = 6_000
MAX_ENRICHED_RESULTS = 8


@dataclass(frozen=True)
class CandidateEvidence:
    """Everything one candidate lookup yields, cached as a single unit."""

    dependencies: list[str]
    manifest: str | None
    top_level_dirs: list[str]
    top_level_files: list[str]


def _headers(accept: str | None = None) -> dict[str, str]:
    headers = auth_headers(get_token())
    if accept:
        headers["Accept"] = accept
    return headers


async def _request(
    client: httpx.AsyncClient, path: str, accept: str | None = None
) -> Result[httpx.Response, Err]:
    """GET a GitHub API path, mapping transport/status failures to Err."""
    try:
        response = await client.get(f"{GITHUB_API_URL}{path}", headers=_headers(accept))
    except httpx.ConnectError as exc:
        logger.warning("GitHub connection failed for %s: %s", path, exc)
        return Err(error=f"Connection failed: {exc}", code="NETWORK_ERROR")
    except httpx.TimeoutException as exc:
        logger.warning("GitHub request timed out for %s: %s", path, exc)
        return Err(error=f"Request timed out: {exc}", code="NETWORK_ERROR")

    if response.status_code in (403, 429):
        return Err(error="GitHub API rate limit exceeded", code="RATE_LIMITED")
    if response.status_code == 404:
        return Err(error=f"GitHub resource not found: {path}", code="NOT_FOUND")
    if response.status_code >= 400:
        return Err(
            error=f"GitHub API error {response.status_code} for {path}",
            code="HTTP_ERROR",
            details={"status": response.status_code},
        )
    return Ok(value=response)


async def _get_json(
    client: httpx.AsyncClient, path: str
) -> Result[Any, Err]:
    result = await _request(client, path)
    if isinstance(result, Err):
        return result
    try:
        return Ok(value=result.value.json())
    except ValueError as exc:
        return Err(error=f"Invalid JSON from GitHub: {exc}", code="HTTP_ERROR")


async def _get_text(
    client: httpx.AsyncClient, path: str, accept: str
) -> Result[str, Err]:
    result = await _request(client, path, accept=accept)
    if isinstance(result, Err):
        return result
    return Ok(value=result.value.text)


async def fetch_repo_fingerprint(
    repo: str,
    client: httpx.AsyncClient | None = None,
    cache: RepoSeekCache | None = None,
    refresh: bool = False,
) -> Result[RepoFingerprint, Err]:
    """Fetch metadata, README, languages, file tree, and manifests for *repo*.

    Metadata is required; every other read is best-effort, because a repo
    without a README or manifest is still a valid seed. Fresh fingerprints
    are cached for the cache's TTL; *refresh* bypasses the read.
    """
    if cache is not None and not refresh:
        cached = cache.get("fingerprints", repo)
        if isinstance(cached, dict):
            try:
                return Ok(value=RepoFingerprint.from_dict(cached))
            except TypeError:
                logger.warning("Ignoring malformed cached fingerprint for %s", repo)

    if client is not None:
        result = await _build_fingerprint(client, repo)
    else:
        async with httpx.AsyncClient(timeout=DEFAULT_TIMEOUT) as own_client:
            result = await _build_fingerprint(own_client, repo)

    if cache is not None and isinstance(result, Ok):
        cache.put("fingerprints", repo, result.value.to_dict())
    return result


async def _build_fingerprint(
    client: httpx.AsyncClient, repo: str
) -> Result[RepoFingerprint, Err]:
    metadata_r, readme_r, languages_r, contents_r = await asyncio.gather(
        _get_json(client, f"/repos/{repo}"),
        _get_text(client, f"/repos/{repo}/readme", "application/vnd.github.raw+json"),
        _get_json(client, f"/repos/{repo}/languages"),
        _get_json(client, f"/repos/{repo}/contents"),
    )

    if isinstance(metadata_r, Err):
        return metadata_r

    metadata = metadata_r.value if isinstance(metadata_r.value, dict) else {}
    readme = readme_r.value[:README_MAX_CHARS] if isinstance(readme_r, Ok) else ""
    languages = languages_r.value if isinstance(languages_r, Ok) else {}
    entries = contents_r.value if isinstance(contents_r, Ok) else []
    if not isinstance(entries, list):
        entries = []

    present = {
        entry.get("name")
        for entry in entries
        if entry.get("type") == "file" and entry.get("name") in MANIFEST_PARSERS
    }
    manifest_texts: dict[str, str] = {}
    if present:
        names = sorted(present)
        fetched = await asyncio.gather(
            *[
                _get_text(
                    client,
                    f"/repos/{repo}/contents/{quote(name, safe='')}",
                    "application/vnd.github.raw+json",
                )
                for name in names
            ]
        )
        for name, text_r in zip(names, fetched):
            if isinstance(text_r, Ok):
                manifest_texts[name] = text_r.value

    fingerprint = build_fingerprint(
        repo=repo,
        metadata=metadata,
        languages=languages if isinstance(languages, dict) else {},
        readme=readme,
        root_entries=entries,
        manifest_texts=manifest_texts,
    )
    return Ok(value=fingerprint)


async def fetch_readme(
    client: httpx.AsyncClient,
    repo: str,
    cache: RepoSeekCache | None = None,
    refresh: bool = False,
) -> str:
    """Best-effort README text, cached (including the no-README case)."""
    if cache is not None and not refresh:
        cached = cache.get("readmes", repo)
        if isinstance(cached, str):
            return cached

    text_r = await _get_text(
        client, f"/repos/{repo}/readme", "application/vnd.github.raw+json"
    )
    if isinstance(text_r, Ok):
        text = text_r.value[:README_MAX_CHARS]
        if cache is not None:
            cache.put("readmes", repo, text)
        return text
    if isinstance(text_r, Err) and text_r.code == "NOT_FOUND" and cache is not None:
        cache.put("readmes", repo, "")
    return ""


async def fetch_candidate_evidence(
    client: httpx.AsyncClient,
    repo: str,
    language: str | None,
    cache: RepoSeekCache | None = None,
    refresh: bool = False,
) -> CandidateEvidence:
    """Fetch dependencies and root shape for one candidate.

    Reads the repo root once to learn which manifest exists and what the
    top-level layout looks like, then fetches a single manifest in
    language-priority order. Failures return empty evidence rather than
    aborting the scan. Successful lookups are cached, including the
    "no manifest" case.
    """
    if cache is not None and not refresh:
        cached = cache.get("candidate_evidence", repo)
        if isinstance(cached, dict) and isinstance(cached.get("dependencies"), list):
            return CandidateEvidence(
                dependencies=[str(dep) for dep in cached["dependencies"]],
                manifest=cached.get("manifest"),
                top_level_dirs=[
                    str(name) for name in cached.get("top_level_dirs", []) if name
                ],
                top_level_files=[
                    str(name) for name in cached.get("top_level_files", []) if name
                ],
            )

    contents_r = await _get_json(client, f"/repos/{repo}/contents")
    if isinstance(contents_r, Err) or not isinstance(contents_r.value, list):
        return CandidateEvidence([], None, [], [])

    entries = contents_r.value
    dirs = sorted(
        {
            entry.get("name")
            for entry in entries
            if entry.get("type") == "dir" and entry.get("name")
        }
    )
    files = {
        entry.get("name")
        for entry in entries
        if entry.get("type") == "file" and entry.get("name")
    }
    files_sorted = sorted(files)
    manifest_files = {name for name in files if name in MANIFEST_PARSERS}

    def _store(dependencies: list[str], manifest: str | None) -> None:
        if cache is not None:
            cache.put(
                "candidate_evidence",
                repo,
                {
                    "dependencies": dependencies,
                    "manifest": manifest,
                    "top_level_dirs": dirs,
                    "top_level_files": files_sorted,
                },
            )

    if not manifest_files:
        _store([], None)
        return CandidateEvidence([], None, dirs, files_sorted)

    ordered = [name for name in manifest_candidates(language) if name in manifest_files]
    if not ordered:
        _store([], None)
        return CandidateEvidence([], None, dirs, files_sorted)

    filename = ordered[0]
    text_r = await _get_text(
        client,
        f"/repos/{repo}/contents/{quote(filename, safe='')}",
        "application/vnd.github.raw+json",
    )
    if isinstance(text_r, Err):
        return CandidateEvidence([], None, dirs, files_sorted)

    dependencies = sorted(parse_manifest(filename, text_r.value))
    _store(dependencies, filename)
    return CandidateEvidence(dependencies, filename, dirs, files_sorted)


async def fetch_candidate_dependencies(
    client: httpx.AsyncClient,
    repo: str,
    language: str | None,
    cache: RepoSeekCache | None = None,
    refresh: bool = False,
) -> tuple[list[str], str | None]:
    """Backward-compatible dependency-only view of candidate evidence."""
    evidence = await fetch_candidate_evidence(
        client, repo, language, cache=cache, refresh=refresh
    )
    return evidence.dependencies, evidence.manifest


async def enrich_readmes(
    results: list[RepoResult],
    query_text: str,
    limit: int = MAX_ENRICHED_RESULTS,
    client: httpx.AsyncClient | None = None,
    cache: RepoSeekCache | None = None,
    refresh: bool = False,
) -> list[RepoResult]:
    """Attach README coverage scores for a short description query.

    Used by describe-mode scans: no manifests or file-tree comparison are
    needed, only a README per candidate. The README cache makes repeat
    scans free.
    """
    if not results or limit <= 0 or not (query_text or "").strip():
        return list(results)

    head = results[:limit]
    tail = results[limit:]

    async def _run(active_client: httpx.AsyncClient) -> list[RepoResult]:
        readmes = await asyncio.gather(
            *[
                fetch_readme(active_client, repo.title, cache=cache, refresh=refresh)
                for repo in head
            ]
        )
        scores = query_readme_similarities(query_text, list(readmes))
        return [
            replace(repo, readme_similarity=score)
            for repo, score in zip(head, scores)
        ]

    if client is not None:
        head = await _run(client)
    else:
        async with httpx.AsyncClient(timeout=DEFAULT_TIMEOUT) as own_client:
            head = await _run(own_client)
    return head + tail


async def enrich_results(
    results: list[RepoResult],
    limit: int = MAX_ENRICHED_RESULTS,
    client: httpx.AsyncClient | None = None,
    cache: RepoSeekCache | None = None,
    refresh: bool = False,
    seed: RepoFingerprint | None = None,
) -> list[RepoResult]:
    """Attach dependency, README, and file-tree evidence to top results.

    README similarity is computed across the enriched head as one TF-IDF
    corpus so shared boilerplate is down-weighted. File-tree similarity uses
    the root listing already fetched for dependency detection, costing no
    extra request.
    """
    if not results or limit <= 0:
        return list(results)

    head = results[:limit]
    tail = results[limit:]

    async def _run(active_client: httpx.AsyncClient) -> list[RepoResult]:
        evidence = await asyncio.gather(
            *[
                fetch_candidate_evidence(
                    active_client, repo.title, repo.language, cache=cache, refresh=refresh
                )
                for repo in head
            ]
        )

        if seed is not None and seed.readme:
            readmes = await asyncio.gather(
                *[
                    fetch_readme(active_client, repo.title, cache=cache, refresh=refresh)
                    for repo in head
                ]
            )
            readme_scores = readme_similarities(seed.readme, list(readmes))
        else:
            readme_scores = [0.0] * len(head)

        enriched: list[RepoResult] = []
        for repo, item, readme_score in zip(head, evidence, readme_scores):
            enriched.append(
                replace(
                    repo,
                    dependencies=item.dependencies or repo.dependencies,
                    readme_similarity=readme_score,
                    file_tree_similarity=file_tree_similarity(
                        seed, item.top_level_dirs, item.top_level_files
                    )
                    if seed is not None
                    else 0.0,
                )
            )
        return enriched

    if client is not None:
        head = await _run(client)
    else:
        async with httpx.AsyncClient(timeout=DEFAULT_TIMEOUT) as own_client:
            head = await _run(own_client)
    return head + tail

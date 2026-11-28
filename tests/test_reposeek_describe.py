"""Tests for RepoSeek describe-mode scans and README coverage ranking."""

from __future__ import annotations

from dataclasses import replace
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from core.reposeek.cache import RepoSeekCache
from core.reposeek.describe import (
    build_describe_queries,
    scan_from_description,
)
from core.reposeek.models import RepoResult
from core.reposeek.repo_fetcher import enrich_readmes
from core.reposeek.router import router as reposeek_router
from core.reposeek.scoring import score_results
from core.reposeek.similarity import query_readme_similarities
from core.reposeek.storage import RepoSeekStore
from core.result import Err, Ok


def _make_result(
    title: str,
    stars: int = 0,
    license: str | None = None,
    description: str = "",
    language: str | None = "Python",
) -> RepoResult:
    return RepoResult(
        title=title,
        url=f"https://github.com/{title}",
        description=description,
        language=language,
        stars=stars,
        similarity_score=0.0,
        license=license,
    )


def _make_test_app() -> FastAPI:
    app = FastAPI()
    app.include_router(reposeek_router)
    return app


@pytest.fixture
def store(tmp_path):
    return RepoSeekStore(str(tmp_path))


@pytest.fixture
def cache(tmp_path):
    return RepoSeekCache(str(tmp_path))


@pytest.fixture(autouse=True)
def _isolated_store(store, cache):
    with (
        patch("core.reposeek.describe.RepoSeekStore", return_value=store),
        patch("core.reposeek.router.RepoSeekStore", return_value=store),
        patch("core.reposeek.describe.RepoSeekCache", return_value=cache),
    ):
        yield


class TestBuildDescribeQueries:
    def test_uses_keywords_readme_and_topics(self):
        queries = build_describe_queries(
            "self-hosted memory with MCP and audit trails", ["mcp", "memory"]
        )

        assert queries[0] == "self-hosted memory mcp"
        assert queries[1] == "self-hosted memory mcp in:readme"
        assert queries[2] == "topic:mcp topic:memory"

    def test_normalizes_topics(self):
        queries = build_describe_queries("memory tools", ["Local First", "MCP"])

        assert "topic:local-first topic:mcp" in queries

    def test_falls_back_to_raw_description(self):
        assert build_describe_queries("a b") == ["a b"]

    def test_deduplicates_queries(self):
        queries = build_describe_queries("memory", ["memory"])

        assert len(queries) == len(set(queries))


class TestQueryReadmeSimilarity:
    def test_idf_weighted_coverage(self):
        readmes = [
            "A quantum ledger for consensus",
            "A ledger for payments",
            "React chart components",
        ]

        scores = query_readme_similarities("quantum ledger consensus", readmes)

        assert scores[0] == 1.0
        assert scores[1] == 0.1719
        assert scores[2] == 0.0

    def test_empty_query_or_candidates(self):
        assert query_readme_similarities("", ["anything"]) == [0.0]
        assert query_readme_similarities("anything", []) == []


class TestDescribeScoring:
    def test_readme_coverage_outranks_popularity(self):
        profile = {
            "tech_stack": ["Python"],
            "description": "quantum ledger",
            "patterns": [],
            "topics": [],
            "mode": "describe",
        }
        relevant = _make_result("a/relevant")
        relevant = replace(relevant, readme_similarity=0.9)
        popular = _make_result("b/popular", stars=50_000)

        scored = score_results([popular, relevant], profile)

        assert scored[0].title == "a/relevant"
        assert "readme:0.90" in scored[0].match_reasons

    def test_describe_breakdown_has_no_dependency_signal(self):
        profile = {
            "tech_stack": ["Python"],
            "description": "quantum ledger",
            "patterns": [],
            "topics": [],
            "mode": "describe",
        }

        scored = score_results([_make_result("a/repo")], profile)

        assert scored[0].score_breakdown["dependency"] == 0.0
        assert scored[0].score_breakdown["readme"] == 0.0


class TestEnrichReadmes:
    async def test_attaches_scores(self):
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/a/relevant/readme"):
                return httpx.Response(200, text="quantum ledger consensus engine")
            if request.url.path.endswith("/b/other/readme"):
                return httpx.Response(200, text="React chart components")
            return httpx.Response(404)

        results = [_make_result("a/relevant"), _make_result("b/other")]
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            enriched = await enrich_readmes(
                results, "quantum ledger consensus", client=client
            )

        assert enriched[0].readme_similarity == 1.0
        assert enriched[1].readme_similarity == 0.0

    async def test_cache_hit_skips_http(self, cache):
        cache.put("readmes", "a/relevant", "quantum ledger consensus engine")
        cache.put("readmes", "b/other", "React chart components")
        calls: list[httpx.URL] = []
        transport = httpx.MockTransport(
            lambda request: calls.append(request.url) or httpx.Response(500)
        )

        results = [_make_result("a/relevant"), _make_result("b/other")]
        async with httpx.AsyncClient(transport=transport) as client:
            enriched = await enrich_readmes(
                results, "quantum ledger consensus", client=client, cache=cache
            )

        assert enriched[0].readme_similarity == 1.0
        assert calls == []

    async def test_empty_query_is_a_noop(self):
        results = [_make_result("a/relevant")]

        assert await enrich_readmes(results, "") == results


class TestDescribeEndpoint:
    def _post(self, payload):
        client = TestClient(_make_test_app())
        return client.post("/api/reposeek/describe", json=payload)

    def test_describe_scan_persists_batch(self, store):
        results = [
            _make_result("a/relevant", description="quantum ledger"),
            _make_result("b/other", description="charts"),
        ]

        async def _enrich(candidates, query, limit=8, cache=None, refresh=False):
            return [replace(r, readme_similarity=0.8) for r in candidates]

        with (
            patch(
                "core.reposeek.describe.search_github_queries",
                new_callable=AsyncMock,
                return_value=Ok(value=results),
            ),
            patch(
                "core.reposeek.describe.enrich_readmes",
                new_callable=AsyncMock,
                side_effect=_enrich,
            ) as enrich,
        ):
            response = self._post(
                {
                    "project": "my-project",
                    "description": "self-hosted memory with audit trails",
                    "topics": ["mcp", "memory"],
                }
            )

        assert response.status_code == 200
        data = response.json()
        assert data["describe"]["description"] == "self-hosted memory with audit trails"
        assert data["describe"]["topics"] == ["mcp", "memory"]
        assert data["cache"] == {"hits": 0, "misses": 0}
        assert len(data["repos"]) == 2
        enrich.assert_awaited_once()

        saved = store.list_batches("my-project")[0]
        assert saved["id"] == data["batch_id"]
        assert saved["describe"]["description"] == data["describe"]["description"]
        assert saved["query"]["mode"] == "describe"

    def test_describe_scan_can_skip_enrichment(self):
        with (
            patch(
                "core.reposeek.describe.search_github_queries",
                new_callable=AsyncMock,
                return_value=Ok(value=[_make_result("a/repo")]),
            ),
            patch(
                "core.reposeek.describe.enrich_readmes",
                new_callable=AsyncMock,
            ) as enrich,
        ):
            response = self._post(
                {
                    "project": "my-project",
                    "description": "memory tools",
                    "enrich": False,
                }
            )

        assert response.status_code == 200
        enrich.assert_not_awaited()
        assert response.json()["repos"][0]["readme_similarity"] == 0.0

    def test_describe_scan_applies_filters(self):
        results = [
            _make_result("mit/repo", stars=500, license="MIT"),
            _make_result("gpl/repo", stars=900, license="GPL-3.0"),
        ]
        with (
            patch(
                "core.reposeek.describe.search_github_queries",
                new_callable=AsyncMock,
                return_value=Ok(value=results),
            ),
            patch(
                "core.reposeek.describe.enrich_readmes",
                new_callable=AsyncMock,
                side_effect=lambda candidates, query, **kwargs: candidates,
            ),
        ):
            response = self._post(
                {
                    "project": "my-project",
                    "description": "memory tools",
                    "license_mode": "permissive",
                    "min_stars": 100,
                }
            )

        assert response.status_code == 200
        assert [repo["title"] for repo in response.json()["repos"]] == ["mit/repo"]

    def test_describe_scan_rate_limit(self):
        with patch(
            "core.reposeek.describe.search_github_queries",
            new_callable=AsyncMock,
            return_value=Err(error="rate limited", code="RATE_LIMITED"),
        ):
            response = self._post(
                {"project": "my-project", "description": "memory tools"}
            )

        assert response.status_code == 503
        assert response.headers["retry-after"] == "60"

    def test_describe_scan_rejects_short_description(self):
        response = self._post({"project": "my-project", "description": "a"})

        assert response.status_code == 422

    def test_describe_scan_rejects_same_as_seed_mode(self):
        response = self._post(
            {
                "project": "my-project",
                "description": "memory tools",
                "license_mode": "same_as_seed",
            }
        )

        assert response.status_code == 422

    def test_export_marks_describe_batches(self):
        with (
            patch(
                "core.reposeek.describe.search_github_queries",
                new_callable=AsyncMock,
                return_value=Ok(value=[]),
            ),
            patch(
                "core.reposeek.describe.enrich_readmes",
                new_callable=AsyncMock,
                side_effect=lambda candidates, query, **kwargs: candidates,
            ),
        ):
            client = TestClient(_make_test_app())
            client.post(
                "/api/reposeek/describe",
                json={
                    "project": "my-project",
                    "description": "self-hosted memory with audit trails",
                },
            )
            response = client.get(
                "/api/reposeek/my-project/export", params={"format": "markdown"}
            )

        assert response.status_code == 200
        assert "Description: self-hosted memory with audit trails" in response.text


class TestDescribeValidation:
    async def test_pipeline_rejects_short_description(self):
        result = await scan_from_description("my-project", "  ")

        assert isinstance(result, Err)
        assert result.code == "VALIDATION_ERROR"

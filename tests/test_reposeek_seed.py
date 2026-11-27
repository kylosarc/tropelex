"""Tests for RepoSeek seed scans — fingerprinting, enrichment, scoring, API.

All GitHub IO is mocked: MockTransport for the fetcher, AsyncMock for the
pipeline's external calls. No real API requests.
"""

from __future__ import annotations

from dataclasses import replace
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from core.github.search_client import parse_item
from core.reposeek import fingerprint as fingerprint_module
from core.reposeek.fingerprint import (
    RepoFingerprint,
    build_fingerprint,
    build_seed_queries,
    dependency_similarity,
    fingerprint_summary,
    fingerprint_to_profile,
    normalize_dependency,
    parse_cargo_toml,
    parse_gemfile,
    parse_go_mod,
    parse_manifest,
    parse_package_json,
    parse_pom_xml,
    parse_pyproject_toml,
    parse_repo_url,
    parse_requirements_txt,
)
from core.reposeek.models import RepoResult
from core.reposeek.repo_fetcher import (
    enrich_results,
    fetch_candidate_dependencies,
    fetch_repo_fingerprint,
)
from core.reposeek.router import router as reposeek_router
from core.reposeek.scoring import score_results
from core.reposeek.storage import RepoSeekStore
from core.result import Err, Ok

# ---------------------------------------------------------------------------
#  Helpers
# ---------------------------------------------------------------------------


def _make_result(
    title: str = "owner/repo",
    url: str | None = None,
    description: str = "",
    language: str | None = "Python",
    stars: int = 0,
    dependencies: list[str] | None = None,
    archived: bool = False,
    fork: bool = False,
    topics: list[str] | None = None,
) -> RepoResult:
    return RepoResult(
        title=title,
        url=url or f"https://github.com/{title}",
        description=description,
        language=language,
        stars=stars,
        similarity_score=0.0,
        dependencies=dependencies or [],
        archived=archived,
        fork=fork,
        topics=topics or [],
    )


def _make_fingerprint(**overrides) -> RepoFingerprint:
    base = {
        "repo": "seed/repo",
        "description": "AI memory tools for agents",
        "language": "Python",
        "languages": {"Python": 1000},
        "topics": ["ai", "memory"],
        "stars": 100,
        "dependencies": ["fastapi", "httpx"],
        "manifests": ["pyproject.toml"],
    }
    base.update(overrides)
    return RepoFingerprint(**base)


def _make_test_app() -> FastAPI:
    app = FastAPI()
    app.include_router(reposeek_router)
    return app


@pytest.fixture
def store(tmp_path):
    return RepoSeekStore(str(tmp_path))


@pytest.fixture(autouse=True)
def _isolated_store(store):
    """Keep both the seed pipeline and router writes inside tmp_path."""
    with (
        patch("core.reposeek.seed.RepoSeekStore", return_value=store),
        patch("core.reposeek.router.RepoSeekStore", return_value=store),
    ):
        yield


# ---------------------------------------------------------------------------
#  1. URL parsing
# ---------------------------------------------------------------------------


class TestParseRepoUrl:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("https://github.com/owner/repo", "owner/repo"),
            ("https://github.com/owner/repo.git", "owner/repo"),
            ("http://www.github.com/owner/repo/", "owner/repo"),
            ("github.com/owner/repo/tree/main/pkg", "owner/repo"),
            ("owner/repo", "owner/repo"),
            ("git@github.com:owner/repo.git", "owner/repo"),
        ],
    )
    def test_accepts_common_forms(self, raw, expected):
        assert parse_repo_url(raw) == Ok(value=expected)

    @pytest.mark.parametrize(
        "raw",
        ["", "   ", "https://gitlab.com/owner/repo", "owner-only", "https://github.com/", "owner/.."],
    )
    def test_rejects_invalid_forms(self, raw):
        result = parse_repo_url(raw)

        assert isinstance(result, Err)
        assert result.code == "VALIDATION_ERROR"

    def test_rejects_non_github_host_explicitly(self):
        result = parse_repo_url("https://gitlab.com/owner/repo")

        assert isinstance(result, Err)
        assert "github.com" in result.error


# ---------------------------------------------------------------------------
#  2. Manifest parsing
# ---------------------------------------------------------------------------


class TestManifestParsing:
    def test_requirements_handles_comments_extras_markers_and_egg(self):
        text = """
        # web
        requests[security]>=2.0  # http
        typing_extensions; python_version < "3.11"
        -r dev-requirements.txt
        -e git+https://example.com/pkg.git#egg=localpkg
        https://example.com/archive.whl
        """

        deps = parse_requirements_txt(text)

        assert deps == {"requests", "typing-extensions", "localpkg"}

    def test_pyproject_collects_project_optional_and_poetry(self):
        text = """
        [project]
        name = "x"
        dependencies = ["fastapi>=0.100", "httpx"]

        [project.optional-dependencies]
        dev = ["pytest>=8"]

        [tool.poetry.dependencies]
        python = "^3.10"
        pydantic = "^2"
        """

        deps = parse_pyproject_toml(text)

        assert deps == {"fastapi", "httpx", "pytest", "pydantic"}

    def test_pyproject_regex_fallback_without_toml(self, monkeypatch):
        monkeypatch.setattr(fingerprint_module, "_toml", None)
        text = """
        [project]
        dependencies = ["fastapi>=0.100", "httpx"]

        [project.optional-dependencies]
        dev = ["pytest"]

        [tool.poetry.dependencies]
        python = "^3.10"
        requests = "^2"
        """

        deps = parse_pyproject_toml(text)

        assert deps == {"fastapi", "httpx", "pytest", "requests"}

    def test_package_json_collects_all_sections(self):
        text = (
            '{"dependencies": {"react": "^18"},'
            ' "devDependencies": {"vite": "^5", "@types/node": "^20"},'
            ' "peerDependencies": {"react-dom": "^18"}}'
        )

        deps = parse_package_json(text)

        assert deps == {"react", "vite", "@types/node", "react-dom"}

    def test_package_json_invalid_returns_empty(self):
        assert parse_package_json("{not json") == set()

    def test_go_mod_handles_blocks_and_single_requires(self):
        text = """
        module example.com/x

        require (
            github.com/gin-gonic/gin v1.9.0
            golang.org/x/sync v0.1.0 // indirect
        )

        require github.com/stretchr/testify v1.8.0
        """

        deps = parse_go_mod(text)

        assert deps == {
            "github.com/gin-gonic/gin",
            "golang.org/x/sync",
            "github.com/stretchr/testify",
        }

    def test_cargo_reads_dependency_sections(self):
        text = """
        [package]
        name = "x"

        [dependencies]
        serde = { version = "1" }
        tokio = "1"

        [dev-dependencies]
        proptest = "1"
        """

        deps = parse_cargo_toml(text)

        assert deps == {"serde", "tokio", "proptest"}

    def test_gemfile_reads_quoted_and_parenthesized_gems(self):
        text = "source 'https://rubygems.org'\ngem 'rails', '~> 7'\ngem(\"pg\")\n"

        assert parse_gemfile(text) == {"rails", "pg"}

    def test_pom_reads_group_and_artifact(self):
        text = """
        <project><dependencies>
          <dependency>
            <groupId>org.springframework</groupId>
            <artifactId>spring-core</artifactId>
          </dependency>
        </dependencies></project>
        """

        assert parse_pom_xml(text) == {"org.springframework:spring-core"}

    def test_pom_malformed_returns_empty(self):
        assert parse_pom_xml("<project><dependencies>") == set()

    def test_parse_manifest_dispatches_by_filename(self):
        assert parse_manifest("package.json", '{"dependencies": {"react": "1"}}') == {"react"}
        assert parse_manifest("unknown.lock", '{"dependencies": {"react": "1"}}') == set()

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("requests>=2.0", "requests"),
            ("typing_extensions", "typing-extensions"),
            ("Django (>=4)", "django"),
            ("@types/node@^20", "@types/node"),
            ("pkg[extra]==1.0", "pkg"),
            ("", ""),
        ],
    )
    def test_normalize_dependency(self, raw, expected):
        assert normalize_dependency(raw) == expected


# ---------------------------------------------------------------------------
#  3. Fingerprints
# ---------------------------------------------------------------------------


class TestFingerprint:
    def test_build_fingerprint_composes_evidence(self):
        metadata = {
            "description": "Self-hosted memory",
            "language": "Python",
            "topics": ["ai", "memory"],
            "stargazers_count": 42,
            "archived": False,
            "pushed_at": "2026-01-01T00:00:00Z",
        }
        entries = [
            {"name": "pyproject.toml", "type": "file"},
            {"name": "tests", "type": "dir"},
            {"name": ".github", "type": "dir"},
            {"name": "Dockerfile", "type": "file"},
        ]

        fp = build_fingerprint(
            "owner/repo",
            metadata,
            {"Python": 900, "HTML": 10},
            "readme text",
            entries,
            {"pyproject.toml": '[project]\ndependencies = ["fastapi", "httpx"]'},
        )

        assert fp.repo == "owner/repo"
        assert fp.language == "Python"
        assert fp.languages == {"Python": 900, "HTML": 10}
        assert fp.dependencies == ["fastapi", "httpx"]
        assert fp.manifests == ["pyproject.toml"]
        assert fp.has_tests is True
        assert fp.has_ci is True
        assert fp.has_docker is True
        assert fp.topics == ["ai", "memory"]

    def test_build_fingerprint_infers_language_from_breakdown(self):
        fp = build_fingerprint("o/r", {}, {"Go": 500, "Shell": 2})

        assert fp.language == "Go"

    def test_summary_truncates_readme_and_omits_file_listing(self):
        fp = _make_fingerprint(readme="x" * 500, top_level_files=["a", "b"])

        summary = fingerprint_summary(fp)

        assert len(summary["readme_excerpt"]) == 280
        assert "top_level_files" not in summary
        assert summary["dependencies"] == ["fastapi", "httpx"]
        assert summary["scored_dependency_count"] == 2

    def test_summary_reports_scored_dependency_count(self):
        fp = _make_fingerprint(dependencies=["pytest", "ruff", "fastapi"])

        summary = fingerprint_summary(fp)

        assert summary["dependencies"] == ["pytest", "ruff", "fastapi"]
        assert summary["scored_dependency_count"] == 1

    def test_profile_dedupes_languages(self):
        fp = _make_fingerprint(
            language="Python",
            languages={"Python": 900, "HTML": 100},
            topics=["ai"],
        )

        profile = fingerprint_to_profile(fp)

        assert profile["tech_stack"] == ["Python", "HTML"]
        assert profile["dependencies"] == ["fastapi", "httpx"]
        assert profile["topics"] == ["ai"]

    def test_profile_drops_negligible_languages(self):
        fp = _make_fingerprint(
            language="Python",
            languages={"Python": 990, "Shell": 10},
        )

        assert fingerprint_to_profile(fp)["tech_stack"] == ["Python"]

    @pytest.mark.parametrize(
        ("seed", "candidate", "expected"),
        [
            ([], ["a"], 0.0),
            (["a"], [], 0.0),
            (["a", "b"], ["c", "d"], 0.0),
            (["a", "b", "c", "d"], ["a", "b", "x"], 0.5503),
        ],
    )
    def test_dependency_similarity(self, seed, candidate, expected):
        score, _shared = dependency_similarity(seed, candidate)

        assert score == expected

    def test_dependency_similarity_ignores_dev_tooling(self):
        score, shared = dependency_similarity(["pytest", "ruff"], ["pytest", "ruff"])

        assert (score, shared) == (0.0, 0)

    def test_dependency_similarity_keeps_runtime_alongside_dev_tooling(self):
        score, shared = dependency_similarity(
            ["pytest", "fastapi"], ["fastapi", "ruff"]
        )

        assert score == 1.0
        assert shared == 1

    def test_dependency_similarity_reports_shared_count(self):
        _score, shared = dependency_similarity(["a", "b", "c"], ["b", "c", "d"])

        assert shared == 2

    def test_build_seed_queries_uses_description_topics_and_deps(self):
        queries = build_seed_queries(_make_fingerprint())

        assert "memory tools agents" in queries
        assert "topic:ai topic:memory" in queries
        assert "fastapi httpx in:readme" in queries

    def test_build_seed_queries_falls_back_to_repo_name(self):
        fp = _make_fingerprint(
            description="", readme="", topics=[], dependencies=[], repo="owner/my-tool"
        )

        assert build_seed_queries(fp) == ["my tool"]

    def test_build_seed_queries_filters_non_simple_dependencies(self):
        fp = _make_fingerprint(
            description="", readme="", topics=[], dependencies=["github.com/x/y", "gin"]
        )

        assert build_seed_queries(fp) == ["gin in:readme"]


# ---------------------------------------------------------------------------
#  4. Scoring with dependency evidence
# ---------------------------------------------------------------------------


class TestSeedScoring:
    def test_dependency_overlap_outranks_popularity(self):
        profile = {
            "tech_stack": ["Python"],
            "description": "",
            "patterns": [],
            "topics": [],
            "dependencies": ["fastapi", "httpx", "pydantic", "sqlite"],
        }
        relevant = _make_result(
            title="a/relevant",
            stars=10,
            dependencies=["fastapi", "httpx", "pydantic", "sqlite"],
        )
        popular = _make_result(title="b/popular", stars=90_000)

        scored = score_results([popular, relevant], profile)

        assert scored[0].title == "a/relevant"
        assert "deps:4/4" in scored[0].match_reasons

    def test_breakdown_reports_every_signal(self):
        profile = {
            "tech_stack": ["Python"],
            "description": "",
            "patterns": [],
            "topics": [],
            "dependencies": ["fastapi", "httpx"],
        }

        scored = score_results(
            [_make_result(dependencies=["fastapi", "httpx"])], profile
        )

        breakdown = scored[0].score_breakdown
        assert set(breakdown) == {"language", "topics", "stars", "description", "dependency"}
        assert breakdown["dependency"] == 1.0
        assert breakdown["language"] == 1.0

    def test_project_profile_without_deps_keeps_zero_dependency_signal(self):
        profile = {"tech_stack": ["Python"], "description": "", "patterns": []}

        scored = score_results([_make_result(dependencies=["fastapi"])], profile)

        assert scored[0].score_breakdown["dependency"] == 0.0
        assert not any(reason.startswith("deps:") for reason in scored[0].match_reasons)

    def test_archived_and_fork_penalties_apply(self):
        profile = {"tech_stack": ["Python"], "description": "", "patterns": []}
        base = _make_result(title="a/base")
        archived = _make_result(title="b/archived", archived=True)
        forked = _make_result(title="c/fork", fork=True)

        scored = score_results([base, archived, forked], profile)
        by_title = {r.title: r for r in scored}

        assert by_title["a/base"].similarity_score == 0.3
        assert by_title["b/archived"].similarity_score == 0.15
        assert by_title["c/fork"].similarity_score == 0.255
        assert "archived_penalty" in by_title["b/archived"].match_reasons
        assert "fork_penalty" in by_title["c/fork"].match_reasons

    def test_archived_scores_lower_than_identical_active_repo(self):
        profile = {"tech_stack": ["Python"], "description": "memory", "patterns": []}
        active = _make_result(title="a/active", description="memory")
        archived = _make_result(title="b/archived", description="memory", archived=True)

        scored = score_results([active, archived], profile)

        assert scored[0].title == "a/active"
        assert scored[1].similarity_score == round(scored[0].similarity_score * 0.5, 4)

    def test_curated_lists_are_penalized(self):
        profile = {"tech_stack": ["Python"], "description": "", "patterns": []}
        tool = _make_result(title="a/tool")
        awesome = _make_result(
            title="vinta/awesome-python", description="A curated list of Python"
        )

        scored = score_results([awesome, tool], profile)
        by_title = {repo.title: repo for repo in scored}

        assert by_title["vinta/awesome-python"].similarity_score < by_title["a/tool"].similarity_score
        assert "list_penalty" in by_title["vinta/awesome-python"].match_reasons

    def test_short_language_names_do_not_substring_match(self):
        profile = {"tech_stack": ["Django"], "description": "", "patterns": []}

        scored = score_results([_make_result(language="Go")], profile)

        assert scored[0].score_breakdown["language"] == 0.0


# ---------------------------------------------------------------------------
#  5. Search item metadata
# ---------------------------------------------------------------------------


class TestParseItemMetadata:
    def test_parse_item_carries_topics_and_status(self):
        raw = {
            "full_name": "owner/repo",
            "html_url": "https://github.com/owner/repo",
            "description": "x",
            "language": "Python",
            "stargazers_count": 5,
            "topics": ["ai", "memory"],
            "archived": True,
            "fork": True,
            "pushed_at": "2026-01-01T00:00:00Z",
        }

        result = parse_item(raw)

        assert result.topics == ["ai", "memory"]
        assert result.archived is True
        assert result.fork is True
        assert result.pushed_at == "2026-01-01T00:00:00Z"


# ---------------------------------------------------------------------------
#  6. Fetcher (MockTransport, no network)
# ---------------------------------------------------------------------------


class TestRepoFetcher:
    async def test_fetch_repo_fingerprint_reads_all_evidence(self):
        metadata = {
            "description": "Self-hosted memory",
            "language": "Python",
            "topics": ["ai"],
            "stargazers_count": 10,
        }

        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path == "/repos/o/r":
                return httpx.Response(200, json=metadata)
            if path == "/repos/o/r/readme":
                return httpx.Response(200, text="# Repo\n\nA memory tool")
            if path == "/repos/o/r/languages":
                return httpx.Response(200, json={"Python": 100})
            if path == "/repos/o/r/contents":
                return httpx.Response(
                    200,
                    json=[
                        {"name": "pyproject.toml", "type": "file"},
                        {"name": "tests", "type": "dir"},
                    ],
                )
            if path == "/repos/o/r/contents/pyproject.toml":
                return httpx.Response(
                    200, text='[project]\ndependencies = ["fastapi", "httpx"]'
                )
            return httpx.Response(404)

        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            result = await fetch_repo_fingerprint("o/r", client=client)

        assert isinstance(result, Ok)
        fp = result.value
        assert fp.repo == "o/r"
        assert fp.dependencies == ["fastapi", "httpx"]
        assert fp.manifests == ["pyproject.toml"]
        assert fp.has_tests is True
        assert fp.readme.startswith("# Repo")

    async def test_fetch_repo_fingerprint_maps_404(self):
        transport = httpx.MockTransport(lambda request: httpx.Response(404))
        async with httpx.AsyncClient(transport=transport) as client:
            result = await fetch_repo_fingerprint("o/missing", client=client)

        assert isinstance(result, Err)
        assert result.code == "NOT_FOUND"

    async def test_fetch_repo_fingerprint_maps_rate_limit(self):
        transport = httpx.MockTransport(lambda request: httpx.Response(403))
        async with httpx.AsyncClient(transport=transport) as client:
            result = await fetch_repo_fingerprint("o/r", client=client)

        assert isinstance(result, Err)
        assert result.code == "RATE_LIMITED"

    async def test_candidate_dependencies_prefers_language_manifest(self):
        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path == "/repos/o/r/contents":
                return httpx.Response(
                    200,
                    json=[
                        {"name": "requirements.txt", "type": "file"},
                        {"name": "pyproject.toml", "type": "file"},
                    ],
                )
            if path == "/repos/o/r/contents/pyproject.toml":
                return httpx.Response(200, text='[project]\ndependencies = ["fastapi"]')
            return httpx.Response(404)

        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            deps, manifest = await fetch_candidate_dependencies(client, "o/r", "Python")

        assert deps == ["fastapi"]
        assert manifest == "pyproject.toml"

    async def test_candidate_dependencies_missing_contents_is_empty(self):
        transport = httpx.MockTransport(lambda request: httpx.Response(404))
        async with httpx.AsyncClient(transport=transport) as client:
            deps, manifest = await fetch_candidate_dependencies(client, "o/r", "Python")

        assert deps == []
        assert manifest is None

    async def test_enrich_results_only_touches_head(self):
        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path.endswith("/contents"):
                return httpx.Response(
                    200, json=[{"name": "package.json", "type": "file"}]
                )
            if path.endswith("/contents/package.json"):
                return httpx.Response(
                    200, text='{"dependencies": {"react": "18"}}'
                )
            return httpx.Response(404)

        results = [
            _make_result(title="a/one", language="JavaScript"),
            _make_result(title="b/two", language="JavaScript"),
        ]
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            enriched = await enrich_results(results, limit=1, client=client)

        assert enriched[0].dependencies == ["react"]
        assert enriched[1].dependencies == []

    async def test_enrich_results_empty_input(self):
        assert await enrich_results([]) == []


# ---------------------------------------------------------------------------
#  7. Seed endpoint
# ---------------------------------------------------------------------------


class TestSeedEndpoint:
    def _post(self, payload):
        client = TestClient(_make_test_app())
        return client.post("/api/reposeek/seed", json=payload)

    def test_seed_scan_persists_batch_and_scores(self, store):
        fp = _make_fingerprint()
        candidate = _make_result(
            title="candidate/repo",
            description="AI memory tools for agents",
            dependencies=["fastapi", "httpx"],
        )
        seed_itself = _make_result(
            title="seed/repo", url="https://github.com/seed/repo"
        )

        with (
            patch(
                "core.reposeek.seed.fetch_repo_fingerprint",
                new_callable=AsyncMock,
                return_value=Ok(value=fp),
            ),
            patch(
                "core.reposeek.seed.search_github_queries",
                new_callable=AsyncMock,
                return_value=Ok(value=[seed_itself, candidate]),
            ),
        ):
            response = self._post(
                {
                    "project": "my-project",
                    "repo_url": "https://github.com/seed/repo",
                    "enrich": False,
                }
            )

        assert response.status_code == 200
        data = response.json()
        assert data["seed"]["repo"] == "seed/repo"
        titles = [repo["title"] for repo in data["repos"]]
        assert titles == ["candidate/repo"]

        saved = store.list_batches("my-project")
        assert len(saved) == 1
        assert saved[0]["id"] == data["batch_id"]
        assert saved[0]["seed"]["repo"] == "seed/repo"
        assert saved[0]["results"][0]["title"] == "candidate/repo"

    def test_seed_batch_contains_seed_summary(self, store):
        fp = _make_fingerprint()
        with (
            patch(
                "core.reposeek.seed.fetch_repo_fingerprint",
                new_callable=AsyncMock,
                return_value=Ok(value=fp),
            ),
            patch(
                "core.reposeek.seed.search_github_queries",
                new_callable=AsyncMock,
                return_value=Ok(value=[]),
            ),
        ):
            response = self._post(
                {"project": "my-project", "repo_url": "seed/repo", "enrich": False}
            )

        assert response.status_code == 200
        batch_id = response.json()["batch_id"]
        saved = store.list_batches("my-project")
        assert len(saved) == 1
        assert saved[0]["id"] == batch_id
        assert saved[0]["seed"]["dependencies"] == ["fastapi", "httpx"]
        assert saved[0]["query"]["mode"] == "seed"

    def test_seed_scan_invalid_url_returns_422(self):
        with patch(
            "core.reposeek.seed.fetch_repo_fingerprint", new_callable=AsyncMock
        ) as fetch:
            response = self._post(
                {"project": "my-project", "repo_url": "https://gitlab.com/a/b"}
            )

        assert response.status_code == 422
        fetch.assert_not_awaited()

    def test_seed_scan_missing_repo_returns_404(self):
        with patch(
            "core.reposeek.seed.fetch_repo_fingerprint",
            new_callable=AsyncMock,
            return_value=Err(error="not found", code="NOT_FOUND"),
        ):
            response = self._post(
                {"project": "my-project", "repo_url": "owner/missing"}
            )

        assert response.status_code == 404

    def test_seed_scan_rate_limit_returns_503_with_retry_after(self):
        with patch(
            "core.reposeek.seed.fetch_repo_fingerprint",
            new_callable=AsyncMock,
            return_value=Err(error="rate limited", code="RATE_LIMITED"),
        ):
            response = self._post(
                {"project": "my-project", "repo_url": "owner/repo"}
            )

        assert response.status_code == 503
        assert response.headers["retry-after"] == "60"

    def test_seed_scan_applies_exclude_list(self, store):
        store.exclude_add("my-project", "https://github.com/blocked/repo", "")
        fp = _make_fingerprint()
        with (
            patch(
                "core.reposeek.seed.fetch_repo_fingerprint",
                new_callable=AsyncMock,
                return_value=Ok(value=fp),
            ),
            patch(
                "core.reposeek.seed.search_github_queries",
                new_callable=AsyncMock,
                return_value=Ok(
                    value=[
                        _make_result(title="blocked/repo"),
                        _make_result(title="allowed/repo"),
                    ]
                ),
            ),
        ):
            response = self._post(
                {"project": "my-project", "repo_url": "seed/repo", "enrich": False}
            )

        assert response.status_code == 200
        assert [r["title"] for r in response.json()["repos"]] == ["allowed/repo"]

    def test_seed_scan_enriches_before_scoring(self):
        fp = _make_fingerprint(dependencies=["fastapi", "httpx"])
        results = [_make_result(title="a/repo"), _make_result(title="b/repo")]

        async def _enrich(candidates, limit):
            return [replace(r, dependencies=["fastapi", "httpx"]) for r in candidates]

        with (
            patch(
                "core.reposeek.seed.fetch_repo_fingerprint",
                new_callable=AsyncMock,
                return_value=Ok(value=fp),
            ),
            patch(
                "core.reposeek.seed.search_github_queries",
                new_callable=AsyncMock,
                return_value=Ok(value=results),
            ),
            patch(
                "core.reposeek.seed.enrich_results",
                new_callable=AsyncMock,
                side_effect=_enrich,
            ) as enrich,
        ):
            response = self._post(
                {"project": "my-project", "repo_url": "seed/repo", "enrich": True}
            )

        assert response.status_code == 200
        enrich.assert_awaited_once()
        assert all(
            repo["score_breakdown"]["dependency"] == 1.0
            for repo in response.json()["repos"]
        )

    def test_export_marks_seed_batches(self):
        fp = _make_fingerprint(dependencies=["fastapi", "httpx"])
        with (
            patch(
                "core.reposeek.seed.fetch_repo_fingerprint",
                new_callable=AsyncMock,
                return_value=Ok(value=fp),
            ),
            patch(
                "core.reposeek.seed.search_github_queries",
                new_callable=AsyncMock,
                return_value=Ok(value=[]),
            ),
        ):
            client = TestClient(_make_test_app())
            client.post(
                "/api/reposeek/seed",
                json={"project": "my-project", "repo_url": "seed/repo", "enrich": False},
            )
            response = client.get(
                "/api/reposeek/my-project/export", params={"format": "markdown"}
            )

        assert response.status_code == 200
        assert "Seed: seed/repo (2 dependencies)" in response.text

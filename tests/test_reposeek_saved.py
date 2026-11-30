"""Tests for saved RepoSeek searches and scheduled runs."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from core.reposeek.models import RepoResult
from core.reposeek.router import router as reposeek_router
from core.reposeek.saved import (
    compute_next_run,
    is_due,
    run_due_saved_searches,
    run_saved_search,
    validate_saved_search,
)
from core.reposeek.storage import RepoSeekStore
from core.result import Err, Ok


def _make_result(title: str = "owner/repo", stars: int = 0) -> RepoResult:
    return RepoResult(
        title=title,
        url=f"https://github.com/{title}",
        description="",
        language="Python",
        stars=stars,
        similarity_score=0.0,
    )


def _saved(
    saved_id: str = "s1",
    name: str = "test search",
    mode: str = "seed",
    interval: str = "daily",
    enabled: bool = True,
    next_run_at: str | None = None,
    params: dict | None = None,
) -> dict:
    return {
        "id": saved_id,
        "name": name,
        "mode": mode,
        "params": params or {"repo_url": "https://github.com/seed/repo"},
        "enrich": False,
        "interval": interval,
        "enabled": enabled,
        "filters": {},
        "created_at": "2026-01-01T00:00:00+00:00",
        "last_run_at": None,
        "last_batch_id": None,
        "last_new_count": 0,
        "last_status": None,
        "last_error": None,
        "next_run_at": next_run_at,
    }


@pytest.fixture
def store(tmp_path):
    return RepoSeekStore(str(tmp_path))


@pytest.fixture(autouse=True)
def _isolated_store(store):
    with (
        patch("core.reposeek.saved.RepoSeekStore", return_value=store),
        patch("core.reposeek.router.RepoSeekStore", return_value=store),
    ):
        yield


def _make_test_app() -> FastAPI:
    app = FastAPI()
    app.include_router(reposeek_router)
    return app


class TestSavedStorage:
    def test_add_list_get_delete(self, store):
        store.add_saved("my-project", _saved())

        assert store.get_saved("my-project", "s1")["name"] == "test search"
        assert len(store.list_saved("my-project")) == 1
        assert store.delete_saved("my-project", "s1") is True
        assert store.delete_saved("my-project", "s1") is False
        assert store.list_saved("my-project") == []

    def test_update_saved(self, store):
        store.add_saved("my-project", _saved())

        updated = store.update_saved("my-project", "s1", {"enabled": False})

        assert updated["enabled"] is False
        assert store.get_saved("my-project", "s1")["enabled"] is False

    def test_update_batch(self, store):
        store.add_batch(
            "my-project", {"id": "b1", "depth": 0, "results": [], "item_scans_used": 0}
        )

        updated = store.update_batch("my-project", "b1", {"new_count": 3})

        assert updated["new_count"] == 3
        assert store.get_batch("my-project", "b1")["new_count"] == 3

    def test_saved_batches_filters_by_id(self, store):
        store.add_batch("my-project", {"id": "b1", "saved_search_id": "s1", "results": []})
        store.add_batch("my-project", {"id": "b2", "saved_search_id": "s2", "results": []})

        batches = store.saved_batches("my-project", "s1")

        assert [batch["id"] for batch in batches] == ["b1"]

    def test_all_saved_searches_attaches_project(self, store):
        store.add_saved("alpha", _saved("s1", name="alpha search"))
        store.add_saved("beta", _saved("s2", name="beta search"))

        all_saved = store.all_saved_searches()

        assert {(item["project"], item["name"]) for item in all_saved} == {
            ("alpha", "alpha search"),
            ("beta", "beta search"),
        }


class TestSavedSchedule:
    def test_compute_next_run(self):
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)

        assert compute_next_run("manual", now) is None
        assert compute_next_run("daily", now) == now + timedelta(days=1)
        assert compute_next_run("weekly", now) == now + timedelta(days=7)

    def test_is_due(self):
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        past = (now - timedelta(hours=1)).isoformat()
        future = (now + timedelta(hours=1)).isoformat()

        assert is_due(_saved(next_run_at=past), now)
        assert not is_due(_saved(next_run_at=future), now)
        assert not is_due(_saved(interval="manual", next_run_at=past), now)
        assert not is_due(_saved(enabled=False, next_run_at=past), now)
        assert is_due(_saved(next_run_at=None), now)

    def test_validate_modes(self):
        assert isinstance(validate_saved_search("project", {}), Ok)
        assert isinstance(
            validate_saved_search("seed", {"repo_url": "o/r"}), Ok
        )
        assert isinstance(
            validate_saved_search("describe", {"description": "memory tools"}), Ok
        )
        assert isinstance(validate_saved_search("bogus", {}), Err)
        assert isinstance(validate_saved_search("seed", {}), Err)
        assert isinstance(validate_saved_search("describe", {}), Err)


class TestRunSavedSearch:
    def _seed_pipeline(self, store, batches):
        """Return a fake pipeline that persists one batch and returns Ok."""
        counter = {"n": 0}

        async def _pipeline(project, *args, **kwargs):
            index = counter["n"]
            counter["n"] += 1
            batch = {
                "id": batches[index]["id"],
                "created_at": "2026-01-01T00:00:00+00:00",
                "depth": 0,
                "parent_batch_id": None,
                "source_item": None,
                "filters": {},
                "query": {},
                "results": [repo.to_dict() for repo in batches[index]["results"]],
                "item_scans_used": 0,
            }
            store.add_batch(project, batch)
            return Ok(
                {"batch_id": batch["id"], "depth": 0, "repos": batch["results"]}
            )

        return _pipeline

    async def test_first_run_marks_everything_new(self, store):
        store.add_saved("my-project", _saved(interval="manual"))
        batches = [{"id": "b1", "results": [_make_result("a/one"), _make_result("b/two")]}]
        pipeline = self._seed_pipeline(store, batches)

        with patch("core.reposeek.saved.scan_from_seed", new=pipeline):
            result = await run_saved_search("my-project", "s1")

        assert isinstance(result, Ok)
        assert result.value["new_count"] == 2
        saved = store.get_saved("my-project", "s1")
        assert saved["last_batch_id"] == "b1"
        assert saved["last_new_count"] == 2
        assert saved["last_status"] == "success"
        assert saved["next_run_at"] is None
        assert store.get_batch("my-project", "b1")["saved_search_id"] == "s1"

    async def test_second_run_reports_only_unseen_results(self, store):
        store.add_saved("my-project", _saved(interval="manual"))
        batches = [
            {"id": "b1", "results": [_make_result("a/one"), _make_result("b/two")]},
            {
                "id": "b2",
                "results": [_make_result("a/one"), _make_result("c/three")],
            },
        ]
        pipeline = self._seed_pipeline(store, batches)

        with patch("core.reposeek.saved.scan_from_seed", new=pipeline):
            await run_saved_search("my-project", "s1")
            result = await run_saved_search("my-project", "s1")

        assert isinstance(result, Ok)
        assert result.value["new_count"] == 1
        assert [repo["title"] for repo in result.value["new_repos"]] == ["c/three"]
        assert store.get_saved("my-project", "s1")["last_new_count"] == 1

    async def test_error_updates_status_and_next_run(self, store):
        store.add_saved("my-project", _saved(interval="daily"))

        async def _fail(project, *args, **kwargs):
            return Err(error="rate limited", code="RATE_LIMITED")

        with patch("core.reposeek.saved.scan_from_seed", new=_fail):
            result = await run_saved_search("my-project", "s1")

        assert isinstance(result, Err)
        saved = store.get_saved("my-project", "s1")
        assert saved["last_status"] == "error"
        assert saved["last_error"] == "rate limited"
        assert saved["next_run_at"] is not None

    async def test_missing_saved_search_is_not_found(self):
        result = await run_saved_search("my-project", "missing")

        assert isinstance(result, Err)
        assert result.code == "NOT_FOUND"

    async def test_due_runner_only_runs_due_searches(self, store):
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        store.add_saved("my-project", _saved("due", next_run_at=(now - timedelta(hours=1)).isoformat()))
        store.add_saved("my-project", _saved("manual", interval="manual", next_run_at=None))
        store.add_saved("my-project", _saved("future", next_run_at=(now + timedelta(hours=1)).isoformat()))
        store.add_saved("my-project", _saved("disabled", enabled=False, next_run_at=(now - timedelta(hours=1)).isoformat()))

        with patch(
            "core.reposeek.saved.run_saved_search",
            new_callable=AsyncMock,
            return_value=Ok(value={"batch_id": "b1", "new_count": 0}),
        ) as run:
            summaries = await run_due_saved_searches(now=now)

        assert [summary["saved_search_id"] for summary in summaries] == ["due"]
        assert run.await_count == 1

    async def test_due_runner_scopes_to_project(self, store):
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        past = (now - timedelta(hours=1)).isoformat()
        store.add_saved("alpha", _saved("a1", next_run_at=past))
        store.add_saved("beta", _saved("b1", next_run_at=past))

        with patch(
            "core.reposeek.saved.run_saved_search",
            new_callable=AsyncMock,
            return_value=Ok(value={"batch_id": "b1", "new_count": 0}),
        ) as run:
            summaries = await run_due_saved_searches(now=now, project="alpha")

        assert [(summary["project"], summary["saved_search_id"]) for summary in summaries] == [
            ("alpha", "a1")
        ]
        run.assert_awaited_once_with("alpha", "a1")


class TestSchedulerTick:
    async def test_tick_calls_due_runner(self, tmp_path):
        from core.scheduler import BackgroundScheduler

        scheduler = BackgroundScheduler(tmp_path)
        with patch(
            "core.reposeek.saved.run_due_saved_searches",
            new_callable=AsyncMock,
            return_value=[],
        ) as run:
            await scheduler._tick_reposeek_saved()

        run.assert_awaited_once_with(base_path=str(tmp_path))


class TestSavedEndpoints:
    def _post(self, path, payload):
        client = TestClient(_make_test_app())
        return client.post(path, json=payload)

    def test_create_and_list_seed_search(self, store):
        response = self._post(
            "/api/reposeek/my-project/saved",
            {
                "name": "MCP memory",
                "mode": "seed",
                "repo_url": "https://github.com/seed/repo",
                "interval": "daily",
            },
        )

        assert response.status_code == 200
        saved = response.json()["saved"]
        assert saved["mode"] == "seed"
        assert saved["next_run_at"] is not None
        assert store.list_saved("my-project")[0]["id"] == saved["id"]

        listing = TestClient(_make_test_app()).get("/api/reposeek/my-project/saved")
        assert listing.status_code == 200
        assert listing.json()["count"] == 1

    def test_create_describe_search(self):
        response = self._post(
            "/api/reposeek/my-project/saved",
            {
                "name": "memory tools",
                "mode": "describe",
                "description": "self-hosted memory with audit trails",
                "topics": ["MCP"],
                "interval": "weekly",
            },
        )

        assert response.status_code == 200
        saved = response.json()["saved"]
        assert saved["params"]["topics"] == ["mcp"]
        assert saved["next_run_at"] is not None

    def test_seed_mode_requires_repo_url(self):
        response = self._post(
            "/api/reposeek/my-project/saved",
            {"name": "bad", "mode": "seed"},
        )

        assert response.status_code == 422

    def test_same_as_seed_requires_seed_mode(self):
        response = self._post(
            "/api/reposeek/my-project/saved",
            {
                "name": "bad",
                "mode": "describe",
                "description": "memory tools",
                "license_mode": "same_as_seed",
            },
        )

        assert response.status_code == 422

    def test_update_and_delete(self, store):
        store.add_saved("my-project", _saved(interval="manual"))
        client = TestClient(_make_test_app())

        updated = client.patch(
            "/api/reposeek/my-project/saved/s1",
            json={"interval": "daily", "enabled": False, "name": "renamed"},
        )

        assert updated.status_code == 200
        saved = updated.json()["saved"]
        assert saved["name"] == "renamed"
        assert saved["enabled"] is False
        assert saved["next_run_at"] is not None

        deleted = client.delete("/api/reposeek/my-project/saved/s1")
        assert deleted.status_code == 200
        assert store.list_saved("my-project") == []

    def test_run_now(self):
        payload = {
            "saved": {"id": "s1", "name": "test"},
            "batch_id": "b1",
            "new_count": 2,
            "new_repos": [],
            "repos": [],
        }
        with patch(
            "core.reposeek.router.run_saved_search",
            new_callable=AsyncMock,
            return_value=Ok(value=payload),
        ) as run:
            response = self._post(
                "/api/reposeek/my-project/saved/s1/run", {"refresh": True}
            )

        assert response.status_code == 200
        assert response.json()["new_count"] == 2
        run.assert_awaited_once_with("my-project", "s1", refresh=True)

    def test_run_missing_search_is_404(self):
        response = self._post(
            "/api/reposeek/my-project/saved/missing/run", {}
        )

        assert response.status_code == 404

    def test_run_due_for_project(self):
        with patch(
            "core.reposeek.router.run_due_saved_searches",
            new_callable=AsyncMock,
            return_value=[{"saved_search_id": "s1", "status": "success"}],
        ) as run:
            response = self._post("/api/reposeek/my-project/saved/run-due", {})

        assert response.status_code == 200
        assert response.json()["count"] == 1
        run.assert_awaited_once_with(project="my-project")

    def test_invalid_mode_is_422(self):
        response = self._post(
            "/api/reposeek/my-project/saved",
            {"name": "bad", "mode": "nonsense"},
        )

        assert response.status_code == 422

"""Tests for canonical project identity, migration, and isolation."""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from core.memory.manager import MemoryManager
from core.paths import data_root
from core.project_identity import canonical_project_name
from core.project_migration import migrate
from core.project_registry import (
    list_projects,
    register_named_project,
    register_project,
    resolve_project_key,
)
from core.reposeek.storage import RepoSeekStore
from core.result import Err, Ok
from core.tropebook.web.server import app


def _project(name: str, decisions: int = 0, offset: int = 0) -> dict:
    return {
        "project_name": name,
        "created": "2026-01-01T00:00:00+00:00",
        "last_updated": "2026-01-01T00:00:00+00:00",
        "description": "",
        "decisions": [
            {
                "id": f"d{i}",
                "timestamp": "2026-01-01T00:00:00+00:00",
                "decision": f"decision {i}",
                "context": "",
            }
            for i in range(offset, offset + decisions)
        ],
        "session_history": [],
        "preferences": {},
        "patterns": [],
        "tech_stack": [],
    }


class TestCanonicalNames:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("Tropelex", "tropelex"),
            ("MyProject", "myproject"),
            ("my-project_123", "my-project_123"),
            ("  cup  ", "cup"),
        ],
    )
    def test_valid_names(self, raw, expected):
        assert canonical_project_name(raw) == Ok(value=expected)

    @pytest.mark.parametrize(
        "raw", ["", "owner/repo", "a\\b", "proj name", ".."]
    )
    def test_rejects_paths_and_spaces(self, raw):
        result = canonical_project_name(raw)
        assert isinstance(result, Err)
        assert result.code == "VALIDATION_ERROR"


class TestRegistry:
    def test_same_path_returns_same_key(self, tmp_path):
        repo = tmp_path / "Tropelex"
        repo.mkdir()

        first = register_project(str(repo), "Tropelex", base_path=str(tmp_path))
        second = register_project(str(repo), "Tropelex", base_path=str(tmp_path))

        assert isinstance(first, Ok)
        assert first.value["key"] == "tropelex"
        assert second.value["key"] == "tropelex"

    def test_same_basename_gets_distinct_keys_and_ambiguous_display(self, tmp_path):
        first = tmp_path / "orgA" / "backend"
        second = tmp_path / "orgB" / "backend"
        first.mkdir(parents=True)
        second.mkdir(parents=True)

        a = register_project(str(first), "backend", base_path=str(tmp_path))
        b = register_project(str(second), "backend", base_path=str(tmp_path))

        assert isinstance(a, Ok) and isinstance(b, Ok)
        assert a.value["key"] != b.value["key"]
        assert a.value["key"] == "backend"
        assert b.value["key"].startswith("backend-")
        assert resolve_project_key(a.value["key"], base_path=str(tmp_path)) == Ok(
            value=a.value["key"]
        )
        assert resolve_project_key(b.value["key"], base_path=str(tmp_path)) == Ok(
            value=b.value["key"]
        )

    def test_duplicate_display_name_is_ambiguous(self, tmp_path):
        register_named_project("alpha", "Shared", base_path=str(tmp_path))
        register_named_project("beta", "Shared", base_path=str(tmp_path))

        result = resolve_project_key("Shared", base_path=str(tmp_path))

        assert isinstance(result, Err)
        assert result.code == "AMBIGUOUS_PROJECT"

    def test_named_project_without_checkout(self, tmp_path):
        result = register_named_project("legacy", "Legacy", base_path=str(tmp_path))

        assert isinstance(result, Ok)
        assert result.value["repo_path"] is None
        assert list_projects(str(tmp_path))[0]["display_name"] == "Legacy"


class TestMemoryManagerIdentity:
    def test_case_insensitive_reads_and_writes(self, tmp_path):
        mm = MemoryManager(str(tmp_path))
        mm.save_project_memory("Tropelex", _project("Tropelex", 2))

        assert (tmp_path / "memory" / "tropelex.json").exists()
        assert len(mm.get_project_memory("TROPELEX")["decisions"]) == 2
        assert mm.list_projects() == ["tropelex"]

    def test_merges_legacy_case_variants_and_moves_them_to_trash(self, tmp_path):
        memory_dir = tmp_path / "memory"
        memory_dir.mkdir()
        (memory_dir / "Tropelex.json").write_text(json.dumps(_project("Tropelex", 3)))
        (memory_dir / "tropelex.json").write_text(
            json.dumps(_project("tropelex", 2, offset=3))
        )

        mm = MemoryManager(str(tmp_path))
        merged = mm.get_project_memory("Tropelex")

        assert merged["project_name"] == "Tropelex"
        assert len(merged["decisions"]) == 5
        assert (memory_dir / "tropelex.json").exists()
        assert not (memory_dir / "Tropelex.json").exists()
        trash = list((memory_dir / ".trash").glob("project-identity-*/*Tropelex.json*"))
        assert trash

    def test_list_projects_excludes_internal_and_dedupes(self, tmp_path):
        memory_dir = tmp_path / "memory"
        memory_dir.mkdir()
        (memory_dir / "event_dispatcher.json").write_text('{"last_tick": 1}')
        (memory_dir / "Tropelex.json").write_text(json.dumps(_project("Tropelex", 3)))
        (memory_dir / "tropelex.json").write_text(json.dumps(_project("tropelex", 1)))
        (memory_dir / "cup.json").write_text(json.dumps(_project("cup", 1)))

        mm = MemoryManager(str(tmp_path))

        assert mm.list_projects() == ["cup", "tropelex"]
        records = {record["name"]: record for record in mm.list_project_records()}
        assert records["tropelex"]["display_name"] == "Tropelex"


class TestMigration:
    def test_dry_run_reports_without_writing(self, tmp_path):
        memory_dir = tmp_path / "memory"
        memory_dir.mkdir()
        (memory_dir / "Tropelex.json").write_text(json.dumps(_project("Tropelex", 3)))
        (memory_dir / "tropelex.json").write_text(json.dumps(_project("tropelex", 2)))

        report = migrate(base_path=str(tmp_path), dry_run=True)

        assert report["dry_run"] is True
        assert report["memory"]["groups"][0]["key"] == "tropelex"
        assert (memory_dir / "Tropelex.json").exists()
        assert (memory_dir / "tropelex.json").exists()

    def test_execute_merges_and_is_idempotent(self, tmp_path):
        memory_dir = tmp_path / "memory"
        memory_dir.mkdir()
        (memory_dir / "Tropelex.json").write_text(json.dumps(_project("Tropelex", 3)))
        (memory_dir / "tropelex.json").write_text(
            json.dumps(_project("tropelex", 2, offset=3))
        )

        report = migrate(base_path=str(tmp_path), dry_run=False)

        assert report["memory"]["errors"] == []
        merged = json.loads((memory_dir / "tropelex.json").read_text())
        assert len(merged["decisions"]) == 5
        assert not (memory_dir / "Tropelex.json").exists()

        second = migrate(base_path=str(tmp_path), dry_run=False)
        assert second["memory"]["groups"][0]["decisions_before"] == 5
        assert second["memory"]["moved"] == []

    def test_prune_moves_test_projects_but_keeps_real_ones(self, tmp_path):
        memory_dir = tmp_path / "memory"
        memory_dir.mkdir()
        (memory_dir / "test-project.json").write_text(json.dumps(_project("test-project")))
        (memory_dir / "cup.json").write_text(json.dumps(_project("cup", 1)))

        report = migrate(
            base_path=str(tmp_path), dry_run=False, prune_tests=True
        )

        assert not (memory_dir / "test-project.json").exists()
        assert (memory_dir / "cup.json").exists()
        assert report["test_artifacts"]["moved"]


class TestDataRoot:
    def test_default_stores_honor_test_data_root(self):
        assert Path(data_root()) == Path(str(data_root()))
        assert MemoryManager().base_path == Path(data_root())
        assert RepoSeekStore().base_path == Path(data_root())


class TestGitRepoConflictGuard:
    async def test_repo_already_bound_to_another_project_is_rejected(self):
        from core.git_integration import sync_repo_to_memory

        class _FakeMM:
            def __init__(self):
                self.memories = {
                    "alpha": {},
                    "beta": {"git_repo_fingerprint": "fp-1"},
                }

            def list_projects(self):
                return list(self.memories)

            def get_project_memory(self, name):
                return self.memories.setdefault(name, {})

        with (
            patch("core.git_integration.is_git_repo", return_value=True),
            patch("core.git_integration.get_repo_fingerprint", return_value="fp-1"),
        ):
            result = await sync_repo_to_memory("/tmp/repo", "alpha", _FakeMM())

        assert result["synced"] is False
        assert result["repo_conflict"] is True
        assert result["conflicting_project"] == "beta"


class TestSoftDeleteSidecars:
    def test_delete_moves_sidecars_and_case_variants(self):
        project = f"softdel-{uuid.uuid4().hex[:8]}"
        mm = MemoryManager()
        mm.save_project_memory(project, _project(project, 1))

        memory_dir = Path(data_root()) / "memory"
        sidecars = [
            memory_dir / "agent_skills" / f"{project}.json",
            memory_dir / "prompt_genealogy" / f"{project}.json",
            memory_dir / "prefetch" / f"{project}_genealogy.json",
            memory_dir / "reposeek" / f"{project}.json",
        ]
        for path in sidecars:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("{}")

        client = TestClient(app)
        response = client.delete(f"/api/memory/{project}")

        assert response.status_code == 200
        assert not (memory_dir / f"{project}.json").exists()
        for path in sidecars:
            assert not path.exists()
        assert list((memory_dir / ".trash").glob("*/*"))


class TestProjectListEndpoint:
    def test_memory_endpoint_returns_records_and_skips_internal(self):
        project = f"endpoint-{uuid.uuid4().hex[:8]}"
        mm = MemoryManager()
        mm.save_project_memory(project, _project(project, 1))
        memory_dir = Path(data_root()) / "memory"
        (memory_dir / "event_dispatcher.json").write_text('{"last_tick": 1}')

        response = TestClient(app).get("/api/memory")

        assert response.status_code == 200
        names = [record["name"] for record in response.json()["projects"]]
        assert project in names
        assert "event_dispatcher" not in names


class TestRegisterEndpoint:
    def test_register_returns_stable_key(self, tmp_path):
        repo = tmp_path / "MyRepo"
        repo.mkdir()

        response = TestClient(app).post(
            "/api/projects/register",
            json={"repo_path": str(repo), "display_name": "MyRepo"},
        )

        assert response.status_code == 200
        data = response.json()
        assert data["key"] == "myrepo"
        assert data["display_name"] == "MyRepo"
        assert data["repo_path"] == str(repo.resolve())

    def test_register_missing_path_is_404(self, tmp_path):
        response = TestClient(app).post(
            "/api/projects/register",
            json={"repo_path": str(tmp_path / "missing")},
        )

        assert response.status_code == 404

"""Tests for core.memory.manager.MemoryManager"""

import pytest

from core.memory.manager import MemoryManager


@pytest.fixture
def mm(tmp_path):
    """Create a MemoryManager with a temp directory."""
    return MemoryManager(base_path=str(tmp_path))


class TestMemoryManagerCRUD:
    def test_create_and_get_project(self, mm):
        mm.add_decision("test-proj", "Used FastAPI", "REST API needed async support")
        memory = mm.get_project_memory("test-proj")
        assert memory["project_name"] == "test-proj"
        assert len(memory["decisions"]) == 1
        assert memory["decisions"][0]["decision"] == "Used FastAPI"

    def test_get_nonexistent_project_returns_empty(self, mm):
        memory = mm.get_project_memory("nonexistent")
        assert memory["project_name"] == "nonexistent"
        assert memory["decisions"] == []

    def test_save_and_reload(self, mm):
        mm.add_decision("proj-a", "Decision 1", "Context 1")
        memory = mm.get_project_memory("proj-a")
        assert len(memory["decisions"]) == 1

    def test_set_preference(self, mm):
        mm.set_preference("proj", "ui", "mobile-first")
        val = mm.get_preference("proj", "ui")
        assert val == "mobile-first"

    def test_get_preference_default(self, mm):
        val = mm.get_preference("proj", "missing", default="fallback")
        assert val == "fallback"

    def test_append_to_history(self, mm):
        mm.append_to_history("proj", {"type": "session", "summary": "Built UI"})
        memory = mm.get_project_memory("proj")
        assert len(memory["session_history"]) == 1
        assert memory["session_history"][0]["summary"] == "Built UI"

    def test_list_projects(self, mm):
        mm.add_decision("proj-a", "d", "c")
        mm.add_decision("proj-b", "d", "c")
        projects = mm.list_projects()
        assert "proj-a" in projects
        assert "proj-b" in projects

    def test_context_generation(self, mm):
        mm.add_decision("proj", "Used React", "Frontend needed SPA")
        mm.set_preference("proj", "theme", "dark")
        context = mm.get_context_for_project("proj")
        assert "proj" in context
        assert "Used React" in context
        assert "theme: dark" in context


class TestDecisionIdBackfill:
    """mm.add_decision itself never assigns an id (only the server.py
    endpoint does) — decisions written any other way, or predating id
    generation entirely, end up with no stable id. Every feature that
    matches decisions by id (dropdowns, Contradictions escalation, Cost
    Ledger, PR Bot) silently can't reference them, so get_project_memory
    backfills one on read.
    """

    def test_backfills_missing_id_on_load(self, mm):
        mm.add_decision("proj", "Used React", "Frontend needed SPA")
        memory = mm.get_project_memory("proj")
        assert memory["decisions"][0].get("id")

    def test_backfilled_id_is_stable_across_reloads(self, mm):
        mm.add_decision("proj", "Used React", "Frontend needed SPA")
        first = mm.get_project_memory("proj")["decisions"][0]["id"]
        second = mm.get_project_memory("proj")["decisions"][0]["id"]
        assert first == second

    def test_does_not_touch_decisions_that_already_have_an_id(self, mm):
        mm.add_decision("proj", "Used React", "Frontend needed SPA")

        def _mutate(m):
            m["decisions"][0]["id"] = "existing-id-123"
        mm._modify_project_memory("proj", _mutate)

        memory = mm.get_project_memory("proj")
        assert memory["decisions"][0]["id"] == "existing-id-123"

    def test_mixed_decisions_only_missing_ones_backfilled(self, mm):
        mm.add_decision("proj", "First", "c1")
        mm.add_decision("proj", "Second", "c2")

        def _mutate(m):
            m["decisions"][0]["id"] = "keep-me"
        mm._modify_project_memory("proj", _mutate)

        memory = mm.get_project_memory("proj")
        assert memory["decisions"][0]["id"] == "keep-me"
        assert memory["decisions"][1].get("id")
        assert memory["decisions"][1]["id"] != "keep-me"

    def test_no_decisions_no_error(self, mm):
        memory = mm.get_project_memory("empty-proj")
        assert memory["decisions"] == []


class TestPathTraversal:
    def test_safe_path_rejects_dotslash(self, mm):
        # Path components are rejected, never silently basename'd -- two
        # repos with the same basename must not share storage.
        with pytest.raises(ValueError, match="path separators"):
            mm._safe_path("../../../etc/passwd")

    def test_safe_path_rejects_slash(self, mm):
        with pytest.raises(ValueError, match="path separators"):
            mm._safe_path("proj/subdir")

    def test_safe_path_rejects_special_chars(self, mm):
        with pytest.raises(ValueError, match="lowercase letters"):
            mm._safe_path("proj name with spaces")

    def test_safe_path_accepts_valid_names(self, mm):
        path = mm._safe_path("my-project_123")
        assert path.name == "my-project_123.json"

    def test_safe_path_canonicalizes_case(self, mm):
        path = mm._safe_path("MyProject")
        assert path.name == "myproject.json"

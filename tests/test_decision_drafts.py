"""Tests for passively detected decision drafts and their review endpoints."""

from __future__ import annotations

import uuid

import pytest
from fastapi.testclient import TestClient

from core.decision_drafts import (
    add_decision_drafts,
    extract_decision_drafts,
    list_decision_drafts,
)
from core.memory.manager import MemoryManager
from core.tropebook.web.server import app


@pytest.fixture
def project():
    return f"test_decision_drafts_{uuid.uuid4().hex[:8]}"


@pytest.fixture
def client():
    return TestClient(app)


class TestExtraction:
    def test_detects_decision_shaped_phrase(self):
        drafts = extract_decision_drafts(
            "We decided to use SQLite for the local queue because it is simple."
        )

        assert drafts
        assert "SQLite" in drafts[0]["content"]
        assert drafts[0]["review_status"] == "pending"
        assert drafts[0]["promoted_decision_id"] is None

    def test_empty_summary_returns_no_drafts(self):
        assert extract_decision_drafts("") == []
        assert extract_decision_drafts("   ") == []


class TestMerge:
    def test_dedupes_by_normalised_content(self):
        memory = {}
        first = extract_decision_drafts("We decided to use SQLite for the queue.")
        second = extract_decision_drafts("We decided to use SQLite for the queue.")

        assert add_decision_drafts(memory, first) == 1
        assert add_decision_drafts(memory, second) == 0
        assert len(memory["decision_drafts"]) == 1

    def test_caps_to_newest_drafts(self):
        memory = {}
        drafts = [
            {
                "id": str(i),
                "content": f"Decision number {i} with enough words.",
                "review_status": "pending",
            }
            for i in range(5)
        ]

        add_decision_drafts(memory, drafts, max_drafts=3)

        assert [d["id"] for d in memory["decision_drafts"]] == ["2", "3", "4"]

    def test_list_filters_by_status(self):
        memory = {
            "decision_drafts": [
                {"id": "a", "review_status": "pending"},
                {"id": "b", "review_status": "dismissed"},
            ]
        }

        assert [d["id"] for d in list_decision_drafts(memory)] == ["a"]
        assert len(list_decision_drafts(memory, status="all")) == 2


class TestDecisionDraftEndpoints:
    def test_session_record_creates_drafts(self, client, project):
        created = client.post("/api/memory", json={"project_name": project})
        assert created.status_code == 200

        response = client.post(
            f"/api/memory/{project}/sessions/record",
            json={
                "summary": "We decided to use SQLite for the local queue.",
                "session_type": "test",
                "agent_name": "opencode",
            },
        )

        assert response.status_code == 200
        assert response.json()["decision_drafts_added"] >= 1
        drafts = client.get(f"/api/memory/{project}/decision-drafts").json()
        assert drafts["total"] >= 1

    def test_pending_draft_appears_in_needs_attention(self, client, project):
        client.post("/api/memory", json={"project_name": project})
        mm = MemoryManager()
        memory = mm.get_project_memory(project)
        memory["decision_drafts"] = [
            {
                "id": "draft-attention",
                "content": "Use SQLite for the local queue.",
                "review_status": "pending",
            }
        ]
        mm.save_project_memory(project, memory)

        response = client.get(f"/api/memory/{project}/needs-attention")

        assert response.status_code == 200
        kinds = [item["kind"] for item in response.json()["items"]]
        assert "decision_draft" in kinds

    def test_promote_without_category_is_rejected_then_succeeds(self, client, project):
        client.post("/api/memory", json={"project_name": project})
        client.post(
            f"/api/memory/{project}/sessions/record",
            json={
                "summary": "We decided to use SQLite for the local queue.",
                "session_type": "test",
                "agent_name": "opencode",
            },
        )
        draft = client.get(f"/api/memory/{project}/decision-drafts").json()["drafts"][0]

        rejected = client.post(
            f"/api/memory/{project}/decision-drafts/{draft['id']}/promote",
            json={"agent_name": "opencode"},
        )
        assert rejected.status_code == 422
        assert rejected.json()["detail"]["error"] == "tag_required"

        promoted = client.post(
            f"/api/memory/{project}/decision-drafts/{draft['id']}/promote",
            json={"safety_category": "general", "agent_name": "opencode"},
        )
        assert promoted.status_code == 200
        body = promoted.json()
        assert body["promoted"] is True
        assert body["draft"]["review_status"] == "promoted"
        assert body["decision"]["decision"] == draft["content"]

    def test_dismiss_pending_draft(self, client, project):
        client.post("/api/memory", json={"project_name": project})
        mm = MemoryManager()
        memory = mm.get_project_memory(project)
        memory["decision_drafts"] = [
            {
                "id": "draft-1",
                "content": "Use SQLite for the local queue.",
                "review_status": "pending",
            }
        ]
        mm.save_project_memory(project, memory)

        response = client.post(
            f"/api/memory/{project}/decision-drafts/draft-1/dismiss",
            json={"agent_name": "opencode"},
        )

        assert response.status_code == 200
        assert response.json()["draft"]["review_status"] == "dismissed"

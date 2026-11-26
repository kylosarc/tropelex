"""Tests for the append-only automation event log."""

from __future__ import annotations

import uuid

from fastapi.testclient import TestClient

from core.events import emit_event, read_events
from core.tropebook.web.server import app


class TestEventLog:
    def test_emit_and_read_roundtrip(self, tmp_path):
        event = emit_event(
            "decision.created",
            project="demo",
            actor="tester",
            payload={"decision_id": "d1"},
            base_dir=tmp_path,
        )

        assert event is not None
        events = read_events(base_dir=tmp_path)
        assert len(events) == 1
        assert events[0]["type"] == "decision.created"
        assert events[0]["project"] == "demo"
        assert events[0]["payload"]["decision_id"] == "d1"

    def test_filters_by_project_and_type(self, tmp_path):
        emit_event("a", project="one", base_dir=tmp_path)
        emit_event("b", project="two", base_dir=tmp_path)

        assert len(read_events(base_dir=tmp_path, project="one")) == 1
        assert len(read_events(base_dir=tmp_path, event_type="b")) == 1
        assert read_events(base_dir=tmp_path, project="missing") == []

    def test_idempotency_key_prevents_duplicate(self, tmp_path):
        first = emit_event("a", idempotency_key="same", base_dir=tmp_path)
        second = emit_event("a", idempotency_key="same", base_dir=tmp_path)

        assert first is not None
        assert second is None
        assert len(read_events(base_dir=tmp_path)) == 1

    def test_limit_returns_most_recent(self, tmp_path):
        for i in range(3):
            emit_event("a", payload={"i": i}, base_dir=tmp_path)

        events = read_events(base_dir=tmp_path, limit=2)

        assert [e["payload"]["i"] for e in events] == [1, 2]

    def test_blank_event_type_is_ignored(self, tmp_path):
        assert emit_event("   ", base_dir=tmp_path) is None
        assert read_events(base_dir=tmp_path) == []


class TestEventEndpoint:
    def test_events_endpoint_returns_structure(self):
        client = TestClient(app)

        response = client.get("/api/events?limit=1")

        assert response.status_code == 200
        body = response.json()
        assert "events" in body
        assert body["count"] == len(body["events"])

    def test_dispatch_endpoint_returns_summary(self, monkeypatch):
        from types import SimpleNamespace

        monkeypatch.setattr(
            "core.event_dispatcher.dispatch_pending",
            lambda **kwargs: SimpleNamespace(
                to_dict=lambda: {
                    "handlers": ["h"],
                    "processed": 1,
                    "failed": 0,
                    "dead_lettered": 0,
                    "errors": [],
                }
            ),
        )
        client = TestClient(app)

        response = client.post("/api/events/dispatch")

        assert response.status_code == 200
        assert response.json()["processed"] == 1

    def test_decision_write_emits_event(self, monkeypatch):
        client = TestClient(app)
        project = f"test_events_{uuid.uuid4().hex[:8]}"
        client.post("/api/memory", json={"project_name": project})
        calls = []
        monkeypatch.setattr(
            "core.events.emit_event",
            lambda event_type, **kwargs: calls.append((event_type, kwargs)),
        )

        response = client.post(
            f"/api/memory/{project}/decisions",
            json={
                "decision": "Use SQLite for the local queue.",
                "safety_metadata": {"safety_category": "general"},
            },
        )

        assert response.status_code == 200
        assert calls
        assert calls[0][0] == "decision.created"
        assert calls[0][1]["project"] == project

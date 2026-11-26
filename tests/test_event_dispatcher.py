"""Tests for the persistent event dispatcher and its default handler."""

from __future__ import annotations

import json

from core.event_dispatcher import Handler, dispatch_pending
from core.events import emit_event
from core.scheduler import BackgroundScheduler


def _read_jsonl(path):
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


class TestDispatch:
    def test_processes_matching_events_and_checkpoints(self, tmp_path):
        seen = []
        handler = Handler(
            "collector",
            frozenset({"a"}),
            lambda event, base_dir: seen.append(event["payload"]["i"]),
        )
        emit_event("a", payload={"i": 1}, base_dir=tmp_path)
        emit_event("a", payload={"i": 2}, base_dir=tmp_path)

        result = dispatch_pending(base_dir=tmp_path, handlers=[handler])
        second = dispatch_pending(base_dir=tmp_path, handlers=[handler])

        assert result.processed == 2
        assert result.failed == 0
        assert seen == [1, 2]
        assert second.processed == 0

    def test_retries_then_dead_letters(self, tmp_path):
        def always_fails(event, base_dir):
            raise RuntimeError("boom")

        handler = Handler("broken", frozenset({"a"}), always_fails)
        emit_event("a", base_dir=tmp_path)

        first = dispatch_pending(
            base_dir=tmp_path, handlers=[handler], max_attempts=2
        )
        second = dispatch_pending(
            base_dir=tmp_path, handlers=[handler], max_attempts=2
        )

        assert first.failed == 1
        assert first.dead_lettered == 0
        assert second.failed == 1
        assert second.dead_lettered == 1
        dead = _read_jsonl(tmp_path / "memory" / "event_dead_letter.jsonl")
        assert dead[0]["handler"] == "broken"
        assert dead[0]["attempts"] == 2

    def test_skips_unrelated_events_but_advances_checkpoint(self, tmp_path):
        seen = []
        handler = Handler(
            "only-a",
            frozenset({"a"}),
            lambda event, base_dir: seen.append(event["type"]),
        )
        emit_event("a", base_dir=tmp_path)
        emit_event("b", base_dir=tmp_path)

        first = dispatch_pending(base_dir=tmp_path, handlers=[handler])
        second = dispatch_pending(base_dir=tmp_path, handlers=[handler])

        assert first.processed == 1
        assert second.processed == 0
        assert seen == ["a"]

    def test_default_handler_notifies_trigger_failure(self, tmp_path):
        emit_event(
            "trigger.run",
            project="demo",
            payload={
                "event": "pre_push",
                "all_passed": False,
                "results": [{"name": "check", "passed": False, "severity": "warn"}],
            },
            base_dir=tmp_path,
        )

        result = dispatch_pending(base_dir=tmp_path)

        assert result.processed == 1
        notifications = _read_jsonl(tmp_path / "memory" / "notifications.jsonl")
        assert notifications[0]["type"] == "trigger_failure"
        assert notifications[0]["failed_checks"] == ["check"]

    async def test_scheduler_dispatch_runs_default_handler(self, tmp_path):
        emit_event(
            "trigger.run",
            project="demo",
            payload={"event": "pre_push", "all_passed": False, "results": []},
            base_dir=tmp_path,
        )
        scheduler = BackgroundScheduler(tmp_path)

        await scheduler._dispatch_events()

        assert (tmp_path / "memory" / "notifications.jsonl").is_file()

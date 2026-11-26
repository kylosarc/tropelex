"""A small, persistent dispatcher over the append-only event log.

Each handler keeps its own checkpoint, so adding a handler does not replay
events another handler already consumed. Failures are retried on the next
dispatch; after ``max_attempts`` the event is written to a dead-letter file
and the checkpoint advances.
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from core.events import iter_events

logger = logging.getLogger("tropelex.events.dispatcher")

DEFAULT_BASE_DIR = Path(__file__).resolve().parent.parent
STATE_FILENAME = "memory/event_dispatcher.json"
DEAD_LETTER_FILENAME = "memory/event_dead_letter.jsonl"
NOTIFICATIONS_FILENAME = "memory/notifications.jsonl"


@dataclass(frozen=True)
class Handler:
    name: str
    event_types: frozenset[str]
    fn: Callable[[dict[str, Any], Path], None]


@dataclass
class DispatchResult:
    handlers: list[str] = field(default_factory=list)
    processed: int = 0
    failed: int = 0
    dead_lettered: int = 0
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "handlers": self.handlers,
            "processed": self.processed,
            "failed": self.failed,
            "dead_lettered": self.dead_lettered,
            "errors": self.errors,
        }


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _load_state(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {"handlers": {}}
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return {"handlers": {}}
    if not isinstance(data, dict):
        return {"handlers": {}}
    data.setdefault("handlers", {})
    return data


def _save_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")
    os.replace(temp, path)


def _append_jsonl(path: Path, record: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, sort_keys=True, default=str) + "\n")


def notify_trigger_failure(event: dict[str, Any], base_dir: Path) -> None:
    """Write a notification when a trigger run has failed checks."""
    payload = event.get("payload", {})
    if payload.get("all_passed") is not False:
        return
    failed = [
        item.get("name")
        for item in payload.get("results", [])
        if isinstance(item, dict) and not item.get("passed")
    ]
    _append_jsonl(
        base_dir / NOTIFICATIONS_FILENAME,
        {
            "timestamp": _now(),
            "type": "trigger_failure",
            "project": event.get("project", ""),
            "event_id": event.get("id"),
            "trigger_event": payload.get("event"),
            "failed_checks": failed,
        },
    )


def default_handlers() -> tuple[Handler, ...]:
    return (
        Handler(
            name="trigger_failure_notifier",
            event_types=frozenset({"trigger.run"}),
            fn=notify_trigger_failure,
        ),
    )


def dispatch_pending(
    *,
    base_dir: Path | str | None = None,
    handlers: tuple[Handler, ...] | list[Handler] | None = None,
    max_attempts: int = 3,
) -> DispatchResult:
    base = Path(base_dir) if base_dir is not None else DEFAULT_BASE_DIR
    active = tuple(handlers) if handlers is not None else default_handlers()
    result = DispatchResult(handlers=[handler.name for handler in active])
    if not active:
        return result

    state_path = base / STATE_FILENAME
    state = _load_state(state_path)
    events = list(iter_events(base_dir=base))
    max_attempts = max(1, int(max_attempts))

    for handler in active:
        handler_state = state["handlers"].setdefault(
            handler.name,
            {"last_event_id": None, "attempts": {}},
        )
        attempts = dict(handler_state.get("attempts", {}))
        last_event_id = handler_state.get("last_event_id")

        start = 0
        if last_event_id:
            for index, event in enumerate(events):
                if event.get("id") == last_event_id:
                    start = index + 1
                    break

        for event in events[start:]:
            event_id = str(event.get("id") or "")
            if not event_id:
                continue

            if event.get("type") not in handler.event_types:
                handler_state["last_event_id"] = event_id
                continue

            attempt = int(attempts.get(event_id, 0))
            try:
                handler.fn(event, base)
            except Exception as exc:  # noqa: BLE001 - isolate handler failures
                attempt += 1
                result.failed += 1
                result.errors.append(f"{handler.name}: {exc}")
                if attempt >= max_attempts:
                    _append_jsonl(
                        base / DEAD_LETTER_FILENAME,
                        {
                            "timestamp": _now(),
                            "handler": handler.name,
                            "event": event,
                            "attempts": attempt,
                            "error": str(exc),
                        },
                    )
                    result.dead_lettered += 1
                    attempts.pop(event_id, None)
                    handler_state["last_event_id"] = event_id
                else:
                    attempts[event_id] = attempt
                    handler_state["last_error"] = str(exc)
                    handler_state["attempts"] = attempts
                    _save_state(state_path, state)
                    break
            else:
                result.processed += 1
                attempts.pop(event_id, None)
                handler_state["last_event_id"] = event_id

        handler_state["attempts"] = attempts
        _save_state(state_path, state)

    return result

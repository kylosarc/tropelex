"""Append-only event log for Tropelex automation.

This is the persistence seam under the trigger/plugin/git-hook work: every
interesting lifecycle action writes one JSON line, and the API/CLI can read
the recent stream without a database.

Deliberately simple: one append-only JSONL file, bounded reads, and optional
idempotency keys. A future dispatcher can consume the same file without
changing producers.
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import uuid
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger("tropelex.events")

DEFAULT_BASE_DIR = Path(__file__).resolve().parent.parent
EVENTS_FILENAME = "memory/events.jsonl"
MAX_READ = 500


def _events_path(base_dir: Path | str | None = None) -> Path:
    base = Path(base_dir) if base_dir is not None else DEFAULT_BASE_DIR
    return base / EVENTS_FILENAME


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def iter_events(*, base_dir: Path | str | None = None) -> Iterator[dict[str, Any]]:
    """Yield parsed events in append order. Malformed lines are skipped."""
    path = _events_path(base_dir)
    if not path.is_file():
        return

    try:
        with path.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(event, dict):
                    yield event
    except OSError as exc:
        logger.warning("Could not read event log %s: %s", path, exc)
        return


def read_events(
    *,
    base_dir: Path | str | None = None,
    project: str | None = None,
    event_type: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """Read recent events, newest last, with optional project/type filters."""
    bounded = max(1, min(int(limit), MAX_READ))
    events: list[dict[str, Any]] = []
    for event in iter_events(base_dir=base_dir):
        if project is not None and event.get("project") != project:
            continue
        if event_type is not None and event.get("type") != event_type:
            continue
        events.append(event)
    return events[-bounded:]


def _already_emitted(path: Path, idempotency_key: str) -> bool:
    if not idempotency_key or not path.is_file():
        return False
    try:
        with path.open("r", encoding="utf-8") as fh:
            for line in fh:
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(event, dict) and event.get("idempotency_key") == idempotency_key:
                    return True
    except OSError:
        return False
    return False


def emit_event(
    event_type: str,
    *,
    project: str = "",
    actor: str = "system",
    payload: dict[str, Any] | None = None,
    idempotency_key: str | None = None,
    base_dir: Path | str | None = None,
) -> dict[str, Any] | None:
    """Append one event. Never raises; returns the event or None on failure."""
    if not event_type or not event_type.strip():
        return None

    path = _events_path(base_dir)
    path.parent.mkdir(parents=True, exist_ok=True)

    if idempotency_key and _already_emitted(path, idempotency_key):
        return None

    event = {
        "id": uuid.uuid4().hex[:12],
        "timestamp": _now(),
        "type": event_type.strip(),
        "project": project,
        "actor": actor or "system",
        "payload": payload or {},
        "idempotency_key": idempotency_key,
    }

    line = json.dumps(event, sort_keys=True, default=str) + "\n"
    try:
        with path.open("a", encoding="utf-8") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            fh.write(line)
            fh.flush()
            os.fsync(fh.fileno())
            fcntl.flock(fh, fcntl.LOCK_UN)
    except OSError as exc:
        logger.warning("Could not append event %s: %s", event_type, exc)
        return None

    return event

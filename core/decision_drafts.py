"""Draft decisions detected from passive session capture.

These are deliberately not decisions. They live in a separate
``decision_drafts`` list until a user promotes one through the normal
``add_decision`` path, which keeps the explicit safety-category gate intact.
"""

from __future__ import annotations

import re
import uuid
from datetime import datetime, timezone
from typing import Any

MAX_DRAFTS = 100


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _normalise(content: str) -> str:
    return re.sub(r"\s+", " ", content.strip().lower()).strip(" .")


def build_decision_draft(
    detected: dict[str, str],
    session_summary: str,
    *,
    source: str = "session_summary",
    agent_name: str = "unspecified",
) -> dict[str, Any]:
    """Convert one ``detect_decisions`` hit into a reviewable draft."""
    content = str(detected.get("content", "")).strip()
    return {
        "id": uuid.uuid4().hex[:12],
        "content": content,
        "context": (
            f"Auto-detected from {source} for {agent_name}: "
            f"{session_summary[:300]}"
        ),
        "source": source,
        "agent_name": agent_name,
        "detected_type": detected.get("type", "decision"),
        "confidence": detected.get("confidence", "medium"),
        "review_status": "pending",
        "created_at": _now(),
        "promoted_decision_id": None,
    }


def extract_decision_drafts(
    session_summary: str,
    *,
    source: str = "session_summary",
    agent_name: str = "unspecified",
    limit: int = 5,
) -> list[dict[str, Any]]:
    """Detect decision-shaped phrases in a session summary as drafts.

    Uses the existing PatternLearner regex detector, but never writes a
    decision. False positives are acceptable here because promotion is
    explicit; silently writing them as authoritative would not be.
    """
    if not session_summary.strip():
        return []

    from core.learner.learner import PatternLearner

    detected = PatternLearner(None).detect_decisions(session_summary)
    return [
        build_decision_draft(
            item,
            session_summary,
            source=source,
            agent_name=agent_name,
        )
        for item in detected[:limit]
        if str(item.get("content", "")).strip()
    ]


def add_decision_drafts(
    memory: dict[str, Any],
    drafts: list[dict[str, Any]],
    *,
    max_drafts: int = MAX_DRAFTS,
) -> int:
    """Append new drafts, deduplicating by normalised content. Returns count added."""
    existing = memory.setdefault("decision_drafts", [])
    if not isinstance(existing, list):
        existing = []
        memory["decision_drafts"] = existing

    seen = {
        _normalise(str(draft.get("content", "")))
        for draft in existing
        if isinstance(draft, dict)
    }

    added = 0
    for draft in drafts:
        content = str(draft.get("content", "")).strip()
        key = _normalise(content)
        if not key or key in seen:
            continue
        existing.append(draft)
        seen.add(key)
        added += 1

    # Keep the newest drafts. Pending drafts are review work, so this cap is
    # deliberately generous compared with trigger/friction history.
    if len(existing) > max_drafts:
        memory["decision_drafts"] = existing[-max_drafts:]

    return added


def list_decision_drafts(
    memory: dict[str, Any],
    *,
    status: str = "pending",
) -> list[dict[str, Any]]:
    drafts = memory.get("decision_drafts", [])
    if not isinstance(drafts, list):
        return []
    if status == "all":
        return [d for d in drafts if isinstance(d, dict)]
    return [
        d for d in drafts
        if isinstance(d, dict) and d.get("review_status") == status
    ]


def get_decision_draft(memory: dict[str, Any], draft_id: str) -> dict[str, Any] | None:
    for draft in memory.get("decision_drafts", []):
        if isinstance(draft, dict) and draft.get("id") == draft_id:
            return draft
    return None


def dismiss_decision_draft(memory: dict[str, Any], draft_id: str) -> dict[str, Any] | None:
    draft = get_decision_draft(memory, draft_id)
    if draft is None:
        return None
    draft["review_status"] = "dismissed"
    draft["reviewed_at"] = _now()
    return draft


def mark_decision_draft_promoted(
    memory: dict[str, Any],
    draft_id: str,
    decision_id: str,
) -> dict[str, Any] | None:
    draft = get_decision_draft(memory, draft_id)
    if draft is None:
        return None
    draft["review_status"] = "promoted"
    draft["promoted_decision_id"] = decision_id
    draft["reviewed_at"] = _now()
    return draft

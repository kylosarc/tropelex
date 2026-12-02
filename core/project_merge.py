"""Reversible merges for project-identity migration.

Merging is deliberately conservative: the document with the most history is
the base, list entries are deduplicated by stable keys, and conflicting
scalars keep the base value. Nothing is deleted; callers move legacy files to
``memory/.trash`` after writing the merged canonical file.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _json_key(value: Any) -> str:
    return json.dumps(value, sort_keys=True, default=str)


def decision_key(decision: Any) -> tuple:
    """Deduplicate decisions by content first, then id, then JSON."""
    if not isinstance(decision, dict):
        return ("json", _json_key(decision))
    text = (decision.get("decision") or "").strip()
    if text:
        return (
            "content",
            decision.get("timestamp"),
            text,
            (decision.get("context") or "").strip(),
        )
    if decision.get("id"):
        return ("id", decision["id"])
    return ("json", _json_key(decision))


def item_key(item: Any) -> tuple:
    if isinstance(item, dict):
        for key in ("id", "bundle_id", "url", "path", "name", "session_id"):
            if item.get(key):
                return (key, str(item[key]))
        if item.get("timestamp") and (item.get("summary") or item.get("decision")):
            return (
                "timestamp-summary",
                item.get("timestamp"),
                item.get("summary") or item.get("decision"),
            )
    return ("json", _json_key(item))


def _merge_list(
    target: list, incoming: list, key: Callable[[Any], tuple] = item_key
) -> None:
    seen = {key(value) for value in target}
    for value in incoming:
        marker = key(value)
        if marker not in seen:
            target.append(copy.deepcopy(value))
            seen.add(marker)


def _merge_dict(target: dict, incoming: dict) -> None:
    for key, value in incoming.items():
        if key not in target or target[key] in (None, "", [], {}):
            target[key] = copy.deepcopy(value)
        elif isinstance(target[key], list) and isinstance(value, list):
            _merge_list(target[key], value)
        elif isinstance(target[key], dict) and isinstance(value, dict):
            _merge_dict(target[key], value)
        # Conflicting scalars keep the base value.


def _history_score(document: dict) -> tuple:
    return (
        len(document.get("decisions", [])),
        len(document.get("session_history", [])),
        len(json.dumps(document, default=str)),
    )


def merge_project_documents(
    documents: list[dict], canonical: str
) -> dict:
    """Merge project memory documents into one canonical document."""
    docs = [doc for doc in documents if isinstance(doc, dict)]
    if not docs:
        return {"project_name": canonical, "canonical_name": canonical}

    base = max(docs, key=_history_score)
    ordered = [base] + [doc for doc in docs if doc is not base]
    merged = copy.deepcopy(base)
    merged["canonical_name"] = canonical
    merged.setdefault("project_name", base.get("project_name") or canonical)

    decisions: list = []
    sessions: list = []
    for doc in ordered:
        _merge_list(decisions, list(doc.get("decisions", [])), decision_key)
        _merge_list(sessions, list(doc.get("session_history", [])))
    merged["decisions"] = decisions
    merged["session_history"] = sessions

    tech_stack: list = []
    for doc in ordered:
        for tech in doc.get("tech_stack", []) or []:
            if tech not in tech_stack:
                tech_stack.append(tech)
    if tech_stack:
        merged["tech_stack"] = tech_stack

    for doc in ordered:
        _merge_dict(merged, doc)
    # The loop above may have re-appended base lists; re-assert the merged ones.
    merged["decisions"] = decisions
    merged["session_history"] = sessions
    if tech_stack:
        merged["tech_stack"] = tech_stack

    created = [doc.get("created") for doc in docs if doc.get("created")]
    updated = [doc.get("last_updated") for doc in docs if doc.get("last_updated")]
    if created:
        merged["created"] = min(created)
    if updated:
        merged["last_updated"] = max(updated)
    else:
        merged["last_updated"] = _now()
    merged["identity_migrated_at"] = _now()
    return merged


def merge_sidecar_documents(documents: list[dict], canonical: str) -> dict:
    """Merge a per-project sidecar (skills, genealogy, prefetch, reposeek)."""
    docs = [doc for doc in documents if isinstance(doc, dict)]
    if not docs:
        return {"canonical_name": canonical}
    base = max(docs, key=lambda doc: len(json.dumps(doc, default=str)))
    merged = copy.deepcopy(base)
    for doc in docs:
        if doc is base:
            continue
        _merge_dict(merged, doc)
    merged["canonical_name"] = canonical
    merged["identity_migrated_at"] = _now()
    return merged

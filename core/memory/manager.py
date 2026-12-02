"""
Tropelex Memory Manager
Handles reading/writing project knowledge files and session memory.

File-level locking (fcntl.flock) prevents concurrent corruption when
multiple agents write to the same project memory simultaneously.
"""

import fcntl
import json
import logging
import os
import shutil
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from core.paths import data_root
from core.project_identity import (
    case_variants,
    display_name,
    group_project_files,
)
from core.project_merge import merge_project_documents
from core.project_registry import list_projects as registry_projects
from core.project_registry import resolve_project_key
from core.result import Err

logger = logging.getLogger("tropelex.memory")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@contextmanager
def _read_lock(path: Path):
    """Acquire a shared (read) lock on a file."""
    fh = path.open("r")
    try:
        fcntl.flock(fh, fcntl.LOCK_SH)
        yield fh
    finally:
        fcntl.flock(fh, fcntl.LOCK_UN)
        fh.close()


@contextmanager
def _write_lock(path: Path):
    """Acquire an exclusive (write) lock on a file.

    Creates the file if it doesn't exist so the lock can be acquired.
    """
    fh = path.open("a+")  # create if missing, position at end
    try:
        fcntl.flock(fh, fcntl.LOCK_EX)
        fh.seek(0)
        yield fh
    finally:
        fcntl.flock(fh, fcntl.LOCK_UN)
        fh.close()


class MemoryManager:
    def __init__(self, base_path: str | None = None):
        if base_path is None:
            base_path = str(data_root())
        self.base_path = Path(base_path)
        self.memory_dir = self.base_path / "memory"
        self.memory_dir.mkdir(parents=True, exist_ok=True)

    def _resolve_key(self, project_name: str) -> str:
        result = resolve_project_key(project_name, base_path=str(self.base_path))
        if isinstance(result, Err):
            # Ambiguous display names must not silently pick a project.
            raise ValueError(result.error)
        return result.value

    def _safe_path(self, project_name: str) -> Path:
        """Resolve path and guard against directory traversal."""
        name = self._resolve_key(project_name)
        return self.memory_dir / f"{name}.json"

    def _write_canonical(self, key: str, memory: dict[str, Any]) -> None:
        path = self.memory_dir / f"{key}.json"
        temp = path.with_suffix(".tmp")
        with open(temp, "w") as handle:
            json.dump(memory, handle, indent=2)
        os.replace(temp, path)

    def _ensure_canonical(self, key: str) -> None:
        """Merge legacy case variants into ``{key}.json``, reversibly.

        The first access after an identity change should not keep reading a
        different-case file while writes go to the canonical one. Legacy
        files move to ``memory/.trash/project-identity-<date>/``.
        """
        variants = case_variants(self.memory_dir, key)
        canonical_path = self.memory_dir / f"{key}.json"
        if not variants and canonical_path.exists():
            return
        if not variants:
            return

        documents = [data for path, data in variants if path != canonical_path]
        if canonical_path.exists():
            try:
                documents.append(json.loads(canonical_path.read_text()))
            except (OSError, json.JSONDecodeError):
                pass
        if not documents:
            return

        merged = merge_project_documents(documents, key)
        sources = [path.name for path, _data in variants if path != canonical_path]
        if canonical_path.exists():
            sources.append(canonical_path.name)
        merged["merged_from"] = sorted(set(sources))
        self._write_canonical(key, merged)

        dest = (
            self.memory_dir
            / ".trash"
            / f"project-identity-{datetime.now(timezone.utc).strftime('%Y-%m-%d')}"
        )
        dest.mkdir(parents=True, exist_ok=True)
        for path, _data in variants:
            if path == canonical_path:
                continue
            try:
                shutil.move(str(path), str(dest / f"{path.name}-{uuid.uuid4().hex[:8]}"))
            except OSError as exc:
                logger.warning("Could not move legacy project file %s: %s", path, exc)

    def get_project_memory(self, project_name: str) -> dict[str, Any]:
        key = self._resolve_key(project_name)
        self._ensure_canonical(key)
        memory_file = self.memory_dir / f"{key}.json"
        if memory_file.exists():
            try:
                with _read_lock(memory_file) as fh:
                    memory = json.load(fh)
            except json.JSONDecodeError as exc:
                logger.error("Corrupt memory file %s: %s", memory_file, exc)
                raise
            except OSError as exc:
                logger.error("Failed to read %s: %s", memory_file, exc)
                raise
            if self._backfill_decision_ids(memory):
                self.save_project_memory(key, memory)
            return memory
        return self._create_empty_project_memory(project_name.strip() or key)

    @staticmethod
    def _backfill_decision_ids(memory: dict[str, Any]) -> bool:
        """Assign a stable id to any decision missing one.

        Decisions created before id generation was added to add_decision
        have no id at all — every feature that matches decisions by id
        (dropdowns, Contradictions escalation, Cost Ledger, PR Bot, Doc
        Mining) silently can't reference them. Self-healing: runs on every
        load, but only ever writes once per decision since the id then
        persists. Returns True if anything changed (caller should save).
        """
        changed = False
        for d in memory.get("decisions", []):
            if not isinstance(d, dict):
                # Defensive against corrupted storage -- a non-dict entry
                # has no .get() to backfill onto.
                continue
            if not d.get("id"):
                d["id"] = uuid.uuid4().hex[:12]
                changed = True
        return changed

    def save_project_memory(self, project_name: str, memory: dict[str, Any]) -> None:
        key = self._resolve_key(project_name)
        self._ensure_canonical(key)
        memory_file = self.memory_dir / f"{key}.json"
        try:
            with _write_lock(memory_file) as fh:
                fh.seek(0)
                fh.truncate()
                json.dump(memory, fh, indent=2)
        except (OSError, TypeError) as exc:
            logger.error("Failed to save %s: %s", memory_file, exc)
            raise

    def _modify_project_memory(self, project_name: str, mutator) -> dict[str, Any]:
        """Atomic read-modify-write under a single write lock.

        The mutator receives the memory dict and should modify it in place.
        Returns the modified memory.
        """
        key = self._resolve_key(project_name)
        self._ensure_canonical(key)
        memory_file = self.memory_dir / f"{key}.json"
        with _write_lock(memory_file) as fh:
            fh.seek(0)
            try:
                memory = json.load(fh)
            except (json.JSONDecodeError, ValueError):
                memory = self._create_empty_project_memory(project_name)
            mutator(memory)
            memory["last_updated"] = _now()
            fh.seek(0)
            fh.truncate()
            json.dump(memory, fh, indent=2)
        return memory

    def update_project_memory(self, project_name: str, key: str, value: Any) -> None:
        def _mutate(m):
            m[key] = value
        self._modify_project_memory(project_name, _mutate)

    def append_to_history(self, project_name: str, entry: dict[str, Any]) -> None:
        def _mutate(m):
            m.setdefault("session_history", []).append({"timestamp": _now(), **entry})
        self._modify_project_memory(project_name, _mutate)

    def add_decision(self, project_name: str, decision: str, context: str) -> None:
        def _mutate(m):
            m.setdefault("decisions", []).append(
                {"timestamp": _now(), "decision": decision, "context": context}
            )
        self._modify_project_memory(project_name, _mutate)

    def get_preference(self, project_name: str, key: str, default: Any = None) -> Any:
        memory = self.get_project_memory(project_name)
        return memory.get("preferences", {}).get(key, default)

    def set_preference(self, project_name: str, key: str, value: Any) -> None:
        def _mutate(m):
            m.setdefault("preferences", {})[key] = value
        self._modify_project_memory(project_name, _mutate)

    def get_context_for_project(self, project_name: str) -> str:
        memory = self.get_project_memory(project_name)
        lines = [f"## {project_name} Memory\n"]
        lines.append(f"- Last updated: {memory.get('last_updated', 'never')}\n")

        if memory.get("description"):
            lines.append(f"- Description: {memory['description']}\n")

        if memory.get("preferences"):
            lines.append("\n### User Preferences")
            for k, v in memory["preferences"].items():
                lines.append(f"- {k}: {v}\n")

        if memory.get("decisions"):
            lines.append("\n### Key Decisions")
            for d in memory["decisions"][-5:]:
                ts = str(d.get("timestamp", ""))[:10]
                dec = d.get("decision", "")
                lines.append(f"- [{ts}] {dec}\n")

        if memory.get("tech_stack"):
            lines.append("\n### Tech Stack\n")
            for tech in memory["tech_stack"]:
                lines.append(f"- {tech}\n")

        if memory.get("session_history"):
            lines.append("\n### Recent Sessions\n")
            for s in memory["session_history"][-3:]:
                ts = str(s.get("timestamp", ""))[:10]
                insights = s.get("insights", [])
                if insights:
                    lines.append(f"- [{ts}] {'; '.join(insights[:2])}\n")

        return "".join(lines)

    def list_projects(self) -> list[str]:
        """List real project keys, excluding internal state and case duplicates."""
        records = registry_projects(str(self.base_path))
        keys = {record["key"] for record in records if record.get("key")}
        keys.update(group_project_files(self.memory_dir).keys())
        return sorted(keys)

    def list_project_records(self) -> list[dict[str, Any]]:
        """Project keys plus display names and repo paths for the UI."""
        records = registry_projects(str(self.base_path))
        output: dict[str, dict[str, Any]] = {
            record["key"]: {
                "name": record.get("key"),
                "display_name": record.get("display_name") or record.get("key"),
                "repo_path": record.get("repo_path"),
            }
            for record in records
            if record.get("key")
        }

        for canonical, files in group_project_files(self.memory_dir).items():
            if canonical in output:
                continue
            data = max(files, key=lambda item: len(item[1].get("decisions", [])))[1]
            output[canonical] = {
                "name": canonical,
                "display_name": display_name(files, canonical),
                "repo_path": data.get("repo_path"),
            }
        return sorted(output.values(), key=lambda record: record["display_name"])

    def _create_empty_project_memory(self, project_name: str) -> dict[str, Any]:
        return {
            "project_name": project_name,
            "created": _now(),
            "last_updated": _now(),
            "description": "",
            "decisions": [],
            "session_history": [],
            "preferences": {},
            "patterns": [],
            "tech_stack": [],
            "context": {},
        }

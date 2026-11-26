"""
CLI entrypoint for firing a trigger event from the command line, e.g. from
a git hook: `python -m core.triggers.cli pre_push`.

Not installed as a git hook by this sketch — see hooks/pre-push.sh for a
reference script the user can copy into .git/hooks/pre-push themselves.
"""

from __future__ import annotations

import sys
from pathlib import Path

from core.triggers import checks  # noqa: F401 - registers pre_push checks on import
from core.triggers.registry import record_trigger_run, registry


def _resolve_project(repo_path: Path, memory_manager) -> str:
    """Resolve a repo directory to its case-insensitive Tropelex project name."""
    candidate = repo_path.name.lower()
    for project in memory_manager.list_projects():
        if project.lower() == candidate:
            return project
    return candidate


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: python -m core.triggers.cli <event>", file=sys.stderr)
        print(f"known events: {', '.join(registry.registered_events())}", file=sys.stderr)
        return 2

    event = argv[1]
    repo_path = Path.cwd().resolve()
    results = registry.run(event, context={"repo_path": str(repo_path)})

    if not results:
        print(f"no checks registered for event '{event}'")
        return 0

    blocked = False
    for r in results:
        status = "PASS" if r.passed else ("BLOCK" if r.severity == "block" else "WARN")
        print(f"[{status}] {r.name}: {r.detail}")
        if not r.passed and r.severity == "block":
            blocked = True

    # Persist the firing so the dashboard and future sessions can see what
    # ran. A persistence failure must not hide the check result or change the
    # exit code the git hook depends on.
    try:
        from core.memory.manager import MemoryManager

        memory_manager = MemoryManager()
        project = _resolve_project(repo_path, memory_manager)
        record_trigger_run(project, memory_manager, event, results)

        from core.events import emit_event

        emit_event(
            "trigger.run",
            project=project,
            actor="trigger-cli",
            payload={
                "event": event,
                "all_passed": all(r.passed for r in results),
                "results": [
                    {
                        "name": r.name,
                        "passed": r.passed,
                        "severity": r.severity,
                    }
                    for r in results
                ],
            },
        )
    except Exception as exc:  # noqa: BLE001 - persistence is best-effort
        print(f"[WARN] could not persist trigger run: {exc}", file=sys.stderr)

    return 1 if blocked else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))

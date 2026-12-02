#!/usr/bin/env python3
"""Migrate project memory to canonical, path-based identities.

Dry-run by default. Use ``--execute`` to write merged canonical files and
move legacy case variants/sidecars to ``memory/.trash``. Use
``--prune-test-artifacts`` to move obvious test projects out of the live
dropdown as well.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from core.project_migration import migrate  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--base-path",
        default=str(_REPO_ROOT),
        help="Root containing memory/ (default: repo root)",
    )
    parser.add_argument(
        "--execute",
        action="store_true",
        help="Apply changes; without this the command only reports",
    )
    parser.add_argument(
        "--prune-test-artifacts",
        action="store_true",
        help="Move test-*/friction_smoke_*/intent-check-* projects to trash",
    )
    args = parser.parse_args()

    report = migrate(
        base_path=args.base_path,
        dry_run=not args.execute,
        prune_tests=args.prune_test_artifacts,
    )
    print(json.dumps(report, indent=2))
    return 0 if not report.get("memory", {}).get("errors") else 1


if __name__ == "__main__":
    raise SystemExit(main())

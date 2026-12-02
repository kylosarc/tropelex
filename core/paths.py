"""Central data-root resolution for persisted Tropelex stores.

Tests and alternate installs can redirect every memory-adjacent store with
``TROPELEX_DATA_DIR`` without touching the repo checkout or the server's
static/UI paths.
"""

from __future__ import annotations

import os
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent


def data_root() -> Path:
    """Root containing the ``memory/`` data directory."""
    raw = os.environ.get("TROPELEX_DATA_DIR")
    if raw:
        return Path(raw).expanduser().resolve()
    return _REPO_ROOT


def memory_dir() -> Path:
    return data_root() / "memory"

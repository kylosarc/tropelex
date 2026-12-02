"""TTL cache for RepoSeek GitHub lookups.

Seed fingerprints cost 5-8 API calls and each enriched candidate costs two.
Without a token the GitHub limit is 60 requests/hour, so repeated scans of the
same repos are expensive for no benefit. This cache stores those results under
``memory/reposeek/cache/`` for 24 hours by default; ``refresh=True`` bypasses
reads and replaces the entry.

One JSON file per cache kind (``fingerprints.json``, ``dependencies.json``)
keeps pruning simple and avoids a second storage layer. Writes are atomic
(temp file + replace) because scans can overlap.
"""

from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from typing import Any
from core.paths import data_root

logger = logging.getLogger("reposeek.cache")

DEFAULT_TTL_SECONDS = 24 * 60 * 60
DEFAULT_MAX_ENTRIES = 500
CACHE_VERSION = 2  # bump when cached payload shapes change


class RepoSeekCache:
    """Small TTL cache for fingerprint and dependency payloads."""

    def __init__(
        self,
        base_path: str | None = None,
        ttl_seconds: int = DEFAULT_TTL_SECONDS,
        max_entries: int = DEFAULT_MAX_ENTRIES,
    ):
        if base_path is None:
            base_path = str(data_root())
        self.base_path = Path(base_path)
        self.cache_dir = self.base_path / "memory" / "reposeek" / "cache"
        self.ttl_seconds = ttl_seconds
        self.max_entries = max_entries
        self.hits = 0
        self.misses = 0
        self.cache_dir.mkdir(parents=True, exist_ok=True)

    def _file(self, kind: str) -> Path:
        return self.cache_dir / f"{kind}.json"

    def _load(self, kind: str) -> dict[str, Any]:
        path = self._file(kind)
        if not path.exists():
            return {"version": CACHE_VERSION, "entries": {}}
        try:
            with open(path) as handle:
                data = json.load(handle)
        except (json.JSONDecodeError, OSError) as exc:
            logger.error("Corrupt or unreadable RepoSeek cache %s: %s", path, exc)
            return {"version": CACHE_VERSION, "entries": {}}
        if (
            not isinstance(data, dict)
            or data.get("version") != CACHE_VERSION
            or not isinstance(data.get("entries"), dict)
        ):
            return {"version": CACHE_VERSION, "entries": {}}
        return data

    def _save(self, kind: str, data: dict[str, Any]) -> None:
        path = self._file(kind)
        temp = path.with_suffix(".tmp")
        data["version"] = CACHE_VERSION
        try:
            with open(temp, "w") as handle:
                json.dump(data, handle, indent=2)
            os.replace(temp, path)
        except (OSError, TypeError) as exc:
            logger.error("Failed to write RepoSeek cache %s: %s", path, exc)
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                pass

    @staticmethod
    def _key(key: str) -> str:
        return (key or "").strip().lower()

    def get(self, kind: str, key: str) -> Any | None:
        """Return a cached value, or None on miss/expiry/corruption."""
        normalized = self._key(key)
        if not normalized:
            self.misses += 1
            return None

        entry = self._load(kind).get("entries", {}).get(normalized)
        if not isinstance(entry, dict):
            self.misses += 1
            return None

        fetched_at = entry.get("fetched_at", 0)
        if not isinstance(fetched_at, (int, float)) or time.time() - fetched_at > self.ttl_seconds:
            self.misses += 1
            return None

        self.hits += 1
        return entry.get("value")

    def put(self, kind: str, key: str, value: Any) -> None:
        """Store a value and prune the oldest entries beyond max_entries."""
        normalized = self._key(key)
        if not normalized:
            return

        data = self._load(kind)
        entries = data.setdefault("entries", {})
        entries[normalized] = {"fetched_at": time.time(), "value": value}

        if len(entries) > self.max_entries:
            newest = sorted(
                entries.items(),
                key=lambda item: item[1].get("fetched_at", 0)
                if isinstance(item[1], dict) else 0,
                reverse=True,
            )[: self.max_entries]
            data["entries"] = dict(newest)

        self._save(kind, data)

    def clear(self, kind: str | None = None) -> None:
        """Remove one cache kind, or every kind when *kind* is None."""
        kinds = [kind] if kind else [path.stem for path in self.cache_dir.glob("*.json")]
        for name in kinds:
            try:
                self._file(name).unlink(missing_ok=True)
            except OSError as exc:
                logger.error("Failed to clear RepoSeek cache %s: %s", name, exc)

    def stats(self) -> dict[str, int]:
        """Hit/miss counters for the current scan."""
        return {"hits": self.hits, "misses": self.misses}

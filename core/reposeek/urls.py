"""Small URL helpers shared by RepoSeek scan modes."""

from __future__ import annotations


def canonical_url(url: str) -> str:
    """Normalize a repo URL for comparisons (case, trailing slash)."""
    return (url or "").strip().rstrip("/").lower()

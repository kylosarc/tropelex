"""Result filters for RepoSeek.

These run after scoring and before clustering/capping. They are deliberately
separate from scoring: an archived repo can still be a useful reference, so
the default is to keep everything and let the caller narrow the set.

All predicates are pure; recency takes an injectable ``now`` for tests.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone

from core.reposeek.models import RepoResult

LICENSE_MODES = ("any", "permissive", "no_copyleft", "same_as_seed")

_PERMISSIVE_LICENSES = {
    "0BSD",
    "APACHE-2.0",
    "BSD-2-CLAUSE",
    "BSD-3-CLAUSE",
    "BSL-1.0",
    "CC0-1.0",
    "ISC",
    "MIT",
    "POSTGRESQL",
    "UNLICENSE",
    "X11",
    "ZLIB",
}
_COPYLEFT_PREFIXES = (
    "AGPL-",
    "CC-BY-SA-",
    "CDDL-",
    "EPL-",
    "EUPL-",
    "GPL-",
    "LGPL-",
    "MPL-",
    "SSPL-",
)


@dataclass(frozen=True)
class ResultFilters:
    """User-selected narrowing applied to a scan's results."""

    min_stars: int = 0
    pushed_within_days: int | None = None
    license_mode: str = "any"
    include_archived: bool = True
    include_forks: bool = True

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict | None) -> ResultFilters:
        if not isinstance(data, dict):
            return cls()
        pushed = data.get("pushed_within_days")
        return cls(
            min_stars=int(data.get("min_stars") or 0),
            pushed_within_days=int(pushed) if pushed not in (None, "") else None,
            license_mode=data.get("license_mode") or "any",
            include_archived=bool(data.get("include_archived", True)),
            include_forks=bool(data.get("include_forks", True)),
        )


def _normalized_license(value: str | None) -> str:
    return (value or "").strip().upper()


def _is_copyleft(license_id: str) -> bool:
    return license_id.startswith(_COPYLEFT_PREFIXES)


def _pushed_at(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def license_allows(
    result: RepoResult, mode: str, seed_license: str | None = None
) -> bool:
    """Whether a repo's SPDX license passes the selected mode."""
    if mode == "any":
        return True

    candidate = _normalized_license(result.license)
    if mode == "permissive":
        return candidate in _PERMISSIVE_LICENSES
    if mode == "no_copyleft":
        return not candidate or not _is_copyleft(candidate)
    if mode == "same_as_seed":
        seed = _normalized_license(seed_license)
        if not seed:
            return True  # no seed license to compare against
        return candidate == seed
    return True


def allows(
    result: RepoResult,
    filters: ResultFilters,
    seed_license: str | None = None,
    now: datetime | None = None,
) -> bool:
    """Apply every filter to one result."""
    if result.stars < filters.min_stars:
        return False
    if not filters.include_archived and result.archived:
        return False
    if not filters.include_forks and result.fork:
        return False

    if filters.pushed_within_days is not None:
        pushed = _pushed_at(result.pushed_at)
        if pushed is None:
            return False
        current = now or datetime.now(timezone.utc)
        if (current - pushed).days > filters.pushed_within_days:
            return False

    return license_allows(result, filters.license_mode, seed_license)


def apply_filters(
    results: list[RepoResult],
    filters: ResultFilters,
    seed_license: str | None = None,
    now: datetime | None = None,
) -> list[RepoResult]:
    """Return only results that pass *filters* (order preserved)."""
    return [
        result
        for result in results
        if allows(result, filters, seed_license=seed_license, now=now)
    ]

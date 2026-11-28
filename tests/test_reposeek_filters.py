"""Pure tests for RepoSeek result filters."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from core.reposeek.filters import (
    ResultFilters,
    allows,
    apply_filters,
    license_allows,
)
from core.reposeek.models import RepoResult


def _repo(
    title: str = "owner/repo",
    stars: int = 0,
    archived: bool = False,
    fork: bool = False,
    license: str | None = None,
    pushed_at: str | None = None,
) -> RepoResult:
    return RepoResult(
        title=title,
        url=f"https://github.com/{title}",
        description="",
        language="Python",
        stars=stars,
        similarity_score=0.0,
        archived=archived,
        fork=fork,
        license=license,
        pushed_at=pushed_at,
    )


class TestStarsAndFlags:
    def test_min_stars(self):
        filters = ResultFilters(min_stars=100)

        assert allows(_repo(stars=100), filters)
        assert allows(_repo(stars=500), filters)
        assert not allows(_repo(stars=99), filters)

    def test_archived_can_be_excluded(self):
        assert allows(_repo(archived=True), ResultFilters())
        assert not allows(
            _repo(archived=True), ResultFilters(include_archived=False)
        )

    def test_forks_can_be_excluded(self):
        assert allows(_repo(fork=True), ResultFilters())
        assert not allows(_repo(fork=True), ResultFilters(include_forks=False))

    def test_apply_filters_preserves_order(self):
        results = [_repo("a/one", stars=5), _repo("b/two", stars=50), _repo("c/three", stars=500)]

        filtered = apply_filters(results, ResultFilters(min_stars=10))

        assert [repo.title for repo in filtered] == ["b/two", "c/three"]


class TestRecency:
    def test_recent_repo_passes(self):
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        repo = _repo(pushed_at=(now - timedelta(days=10)).isoformat())

        assert allows(repo, ResultFilters(pushed_within_days=30), now=now)

    def test_old_repo_fails(self):
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        repo = _repo(pushed_at=(now - timedelta(days=40)).isoformat())

        assert not allows(repo, ResultFilters(pushed_within_days=30), now=now)

    def test_missing_or_invalid_date_fails_when_filtered(self):
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        filters = ResultFilters(pushed_within_days=30)

        assert not allows(_repo(), filters, now=now)
        assert not allows(_repo(pushed_at="not-a-date"), filters, now=now)

    def test_no_recency_filter_allows_missing_date(self):
        assert allows(_repo(), ResultFilters())


class TestLicenses:
    @pytest.mark.parametrize(
        ("license_id", "expected"),
        [
            ("MIT", True),
            ("Apache-2.0", True),
            ("BSD-3-Clause", True),
            ("GPL-3.0", False),
            ("AGPL-3.0", False),
            (None, False),
        ],
    )
    def test_permissive(self, license_id, expected):
        assert (
            license_allows(_repo(license=license_id), "permissive") is expected
        )

    @pytest.mark.parametrize(
        ("license_id", "expected"),
        [
            ("MIT", True),
            ("MPL-2.0", False),
            ("GPL-3.0", False),
            ("AGPL-3.0", False),
            (None, True),
        ],
    )
    def test_no_copyleft(self, license_id, expected):
        assert (
            license_allows(_repo(license=license_id), "no_copyleft") is expected
        )

    def test_same_as_seed(self):
        assert license_allows(_repo(license="MIT"), "same_as_seed", "MIT")
        assert license_allows(_repo(license="mit"), "same_as_seed", "MIT")
        assert not license_allows(_repo(license="Apache-2.0"), "same_as_seed", "MIT")
        assert not license_allows(_repo(license=None), "same_as_seed", "MIT")

    def test_same_as_seed_without_seed_license_allows_all(self):
        assert license_allows(_repo(license="GPL-3.0"), "same_as_seed", None)
        assert license_allows(_repo(license=None), "same_as_seed", None)


class TestSerialization:
    def test_roundtrip(self):
        filters = ResultFilters(
            min_stars=50,
            pushed_within_days=90,
            license_mode="no_copyleft",
            include_archived=False,
            include_forks=False,
        )

        assert ResultFilters.from_dict(filters.to_dict()) == filters

    def test_from_dict_defaults(self):
        assert ResultFilters.from_dict(None) == ResultFilters()
        assert ResultFilters.from_dict({}) == ResultFilters()

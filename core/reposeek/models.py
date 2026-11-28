"""Domain models for RepoSeek — immutable dataclasses for search queries and results."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field


@dataclass(frozen=True)
class RepoResult:
    """A single repository match returned by a RepoSeek query.

    Attributes:
        title: Repository name (owner/repo format).
        url: Full GitHub URL to the repository.
        description: Short repo description from the API.
        language: Primary programming language (may be None).
        stars: Current star count.
        similarity_score: Float 0-1 indicating relevance to the query.
        match_reasons: Human-readable explanations of why this repo matched.
        topics: GitHub topic tags.
        archived: Whether the repository is archived.
        fork: Whether the repository is a fork.
        pushed_at: ISO timestamp of the last push, when known.
        license: SPDX license identifier, when known.
        dependencies: Normalized dependency names, populated by enrichment.
        score_breakdown: Per-signal relevance (raw 0-1, before weighting).
        readme_similarity: TF-IDF cosine against the seed README (seed scans).
        file_tree_similarity: Top-level shape similarity to the seed.
        cluster_id: Representative repo title when this result is in a
            near-duplicate group, otherwise None.
        cluster_size: Number of repos in the group (1 when unique).
        duplicate_of: Representative title when this result is a duplicate.
    """

    title: str
    url: str
    description: str
    language: str | None
    stars: int
    similarity_score: float
    match_reasons: list[str] = field(default_factory=list)
    topics: list[str] = field(default_factory=list)
    archived: bool = False
    fork: bool = False
    pushed_at: str | None = None
    license: str | None = None
    dependencies: list[str] = field(default_factory=list)
    score_breakdown: dict[str, float] = field(default_factory=dict)
    readme_similarity: float = 0.0
    file_tree_similarity: float = 0.0
    cluster_id: str | None = None
    cluster_size: int = 1
    duplicate_of: str | None = None

    def to_dict(self) -> dict:
        """Serialize to a plain dict (safe for JSON, no circular refs)."""
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> RepoResult:
        """Deserialize from a dict, ignoring unknown keys."""
        return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})


@dataclass(frozen=True)
class SeekQuery:
    """Parameters for a RepoSeek search request.

    Attributes:
        query: Natural-language description of what to find.
        language: Restrict results to this language (None = any).
        topics: GitHub topic tags to filter on.
    """

    query: str
    language: str | None = None
    topics: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        """Serialize to a plain dict."""
        return asdict(self)

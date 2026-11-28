"""Pure-function scoring engine for RepoSeek results.

Two weight sets, chosen by available evidence:

* project scans (memory profile, no dependency data) keep the original
  0.3 language / 0.3 topic / 0.2 stars / 0.2 description blend;
* seed scans (fingerprint profile with dependencies) add dependency overlap,
  README TF-IDF, and file-tree shape signals, because "uses the same stack
  and describes the same thing" is stronger evidence than keyword overlap.

Every result carries the raw per-signal scores that produced its number, so
the UI can explain a match instead of showing one opaque value.
"""

from __future__ import annotations

import math
from dataclasses import replace

from core.reposeek.fingerprint import dependency_similarity, scoring_dependencies
from core.reposeek.models import RepoResult

_STAR_REF = 100_000  # Reference point for log-scaled star normalization

_PROJECT_WEIGHTS = {
    "language": 0.3,
    "topics": 0.3,
    "stars": 0.2,
    "description": 0.2,
}
_SEED_WEIGHTS = {
    "language": 0.20,
    "topics": 0.12,
    "stars": 0.08,
    "description": 0.10,
    "dependency": 0.25,
    "readme": 0.15,
    "file_tree": 0.10,
}
_DESCRIBE_WEIGHTS = {
    "language": 0.25,
    "topics": 0.20,
    "stars": 0.10,
    "description": 0.20,
    "readme": 0.25,
}

_ARCHIVED_PENALTY = 0.5
_FORK_PENALTY = 0.85
_LIST_PENALTY = 0.6
_MIN_REASON_SCORE = 0.01
_MIN_SUBSTRING_LEN = 3


def _language_score(repo_lang: str | None, profile_stack: list[str]) -> tuple[float, str | None]:
    """Exact match = 1.0, substring match = 0.5, none = 0.0.

    Substring matching only applies to names of at least 3 characters: a
    one- or two-letter language ("Go", "C", "R") would otherwise match
    every stack entry containing those letters.
    """
    if not repo_lang:
        return 0.0, None
    repo_lower = repo_lang.lower()
    for tech in profile_stack:
        tech_lower = tech.lower()
        if tech_lower == repo_lower:
            return 1.0, tech
        if len(repo_lower) >= _MIN_SUBSTRING_LEN and len(tech_lower) >= _MIN_SUBSTRING_LEN:
            if repo_lower in tech_lower or tech_lower in repo_lower:
                return 0.5, tech
    return 0.0, None


def _topic_score(
    repo_title: str,
    repo_desc: str,
    profile_stack: list[str],
    repo_topics: list[str] | None = None,
    profile_topics: list[str] | None = None,
) -> float:
    """Jaccard similarity between repo-derived tokens and profile signals."""
    tokens = set(
        repo_title.lower().split()
        + repo_desc.lower().split()
        + [t.lower() for t in (repo_topics or [])]
    )
    stack = {t.lower() for t in profile_stack}
    stack.update(t.lower() for t in (profile_topics or []))
    if not tokens and not stack:
        return 0.0
    return len(tokens & stack) / len(tokens | stack)


def _star_score(stars: int) -> float:
    """Log-scaled normalization against a 100K reference."""
    return math.log1p(stars) / math.log1p(_STAR_REF)


def _description_score(repo_desc: str, profile_desc: str) -> float:
    """Word-overlap (Jaccard) between profile description and repo description."""
    a = set(repo_desc.lower().split())
    b = set(profile_desc.lower().split())
    if not a and not b:
        return 0.0
    return len(a & b) / len(a | b)


def _is_list_repo(repo: RepoResult) -> bool:
    """Curated link lists are not similar projects, however many stars they have."""
    name = repo.title.rsplit("/", 1)[-1].lower()
    description = repo.description.lower()
    return (
        name.startswith("awesome")
        or "curated list" in description
        or "awesome list" in description
    )


def score_results(results: list[RepoResult], profile: dict) -> list[RepoResult]:
    """Score and rank results by similarity to the user profile.

    Args:
        results: Raw search results to score.
        profile: Keys — tech_stack (list[str]), description (str),
            patterns (list[str]); optional topics (list[str]) and
            dependencies (list[str]) for seed-based scans.

    Returns:
        New list of RepoResult sorted by similarity_score descending (pure,
        no mutation). Each result gets score_breakdown with raw 0-1 signals.
    """
    stack = profile.get("tech_stack", [])
    desc = profile.get("description", "")
    profile_topics = profile.get("topics", [])
    seed_deps = profile.get("dependencies", [])
    seed_dep_count = len(scoring_dependencies(seed_deps))
    if profile.get("mode") == "describe":
        weights = _DESCRIBE_WEIGHTS
    elif seed_deps:
        weights = _SEED_WEIGHTS
    else:
        weights = _PROJECT_WEIGHTS

    scored: list[RepoResult] = []
    for r in results:
        lang_s, matched_tech = _language_score(r.language, stack)
        topic_s = _topic_score(r.title, r.description, stack, r.topics, profile_topics)
        star_s = _star_score(r.stars)
        desc_s = _description_score(r.description, desc)
        dep_s, shared_deps = dependency_similarity(seed_deps, r.dependencies)

        signals = {
            "language": lang_s,
            "topics": topic_s,
            "stars": star_s,
            "description": desc_s,
            "dependency": dep_s,
            "readme": r.readme_similarity,
            "file_tree": r.file_tree_similarity,
        }
        base_score = sum(weights[name] * signals[name] for name in weights)

        penalty = 1.0
        reasons: list[str] = []
        if lang_s > 0 and matched_tech:
            reasons.append(f"language:{matched_tech.lower()}")
        if star_s > _MIN_REASON_SCORE:
            reasons.append(f"stars:{r.stars}")
        if desc_s > 0.05:
            reasons.append("description_match")
        if dep_s > 0 and seed_deps:
            reasons.append(f"deps:{shared_deps}/{seed_dep_count}")
        if r.readme_similarity > 0.15:
            reasons.append(f"readme:{r.readme_similarity:.2f}")
        if r.file_tree_similarity > 0.15:
            reasons.append(f"shape:{r.file_tree_similarity:.2f}")
        if r.archived:
            penalty *= _ARCHIVED_PENALTY
            reasons.append("archived_penalty")
        if r.fork:
            penalty *= _FORK_PENALTY
            reasons.append("fork_penalty")
        if _is_list_repo(r):
            penalty *= _LIST_PENALTY
            reasons.append("list_penalty")

        scored.append(
            replace(
                r,
                similarity_score=round(base_score * penalty, 4),
                match_reasons=reasons,
                score_breakdown={name: round(value, 4) for name, value in signals.items()},
            )
        )

    return sorted(scored, key=lambda x: x.similarity_score, reverse=True)

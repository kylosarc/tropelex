"""Near-duplicate clustering for RepoSeek results.

GitHub search is full of re-uploads, forks with the fork flag missing, and
``foo``/``foo-v2`` pairs. Rather than hiding results, this annotates them:
the best-scored member of a group is the representative, and the rest carry
``duplicate_of`` so the UI can explain why they look redundant.

Deliberately conservative -- exact normalized names, or very high name *and*
description overlap. Language ports (``python-httpx`` vs ``httpx``) are not
collapsed.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import replace

from core.reposeek.models import RepoResult

_FORK_SUFFIXES = (
    "-fork", "_fork", "-clone", "_clone", "-mirror", "_mirror",
    "-copy", "_copy", "-old", "_old", "-backup", "_backup",
)
_VERSION_SUFFIX = re.compile(r"[-_]?v?\d+$")
_TOKEN = re.compile(r"[a-z0-9]+")
_STOP_WORDS = {
    "the", "and", "for", "with", "from", "that", "this", "your", "you",
    "are", "was", "were", "has", "have", "had", "not", "but", "its",
    "into", "over", "under", "more", "most", "can", "will", "would",
    "could", "should", "a", "an", "of", "to", "in", "on", "at", "by",
    "or", "is", "it", "as", "be",
}
_NAME_JACCARD = 0.9
_DESCRIPTION_JACCARD = 0.8


def normalize_repo_name(title: str) -> str:
    """Lowercase a repo name, dropping fork/clone and version suffixes."""
    name = (title or "").rsplit("/", 1)[-1].lower().strip()
    changed = True
    while changed:
        changed = False
        for suffix in _FORK_SUFFIXES:
            if name.endswith(suffix) and len(name) > len(suffix):
                name = name[: -len(suffix)].rstrip("-_")
                changed = True
    name = _VERSION_SUFFIX.sub("", name).rstrip("-_")
    return name


def _tokens(text: str) -> set[str]:
    return {
        token
        for token in _TOKEN.findall((text or "").lower())
        if len(token) >= 3 and token not in _STOP_WORDS
    }


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def _is_duplicate(representative: RepoResult, candidate: RepoResult) -> bool:
    if representative.title.lower() == candidate.title.lower():
        return False

    name = normalize_repo_name(representative.title)
    candidate_name = normalize_repo_name(candidate.title)
    if name and name == candidate_name:
        return True

    name_overlap = _jaccard(_tokens(name), _tokens(candidate_name))
    if name_overlap < _NAME_JACCARD:
        return False

    description_overlap = _jaccard(
        _tokens(representative.description), _tokens(candidate.description)
    )
    return description_overlap >= _DESCRIPTION_JACCARD


def cluster_results(results: list[RepoResult]) -> list[RepoResult]:
    """Annotate near-duplicates, preserving score order.

    Representatives get ``cluster_id``/``cluster_size``; duplicates also get
    ``duplicate_of``. Singleton results are returned untouched.
    """
    ordered = sorted(results, key=lambda repo: repo.similarity_score, reverse=True)

    representatives: list[RepoResult] = []
    representative_for: dict[str, str] = {}
    for result in ordered:
        match = next(
            (rep for rep in representatives if _is_duplicate(rep, result)), None
        )
        if match is None:
            representatives.append(result)
            representative_for[result.title] = result.title
        else:
            representative_for[result.title] = match.title

    sizes = Counter(representative_for.values())
    annotated: list[RepoResult] = []
    for result in ordered:
        representative = representative_for[result.title]
        size = sizes[representative]
        if size <= 1:
            annotated.append(result)
        elif result.title == representative:
            annotated.append(
                replace(result, cluster_id=representative, cluster_size=size)
            )
        else:
            annotated.append(
                replace(
                    result,
                    cluster_id=representative,
                    cluster_size=size,
                    duplicate_of=representative,
                )
            )
    return annotated

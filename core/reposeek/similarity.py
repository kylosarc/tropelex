"""Content similarity for RepoSeek — README TF-IDF and file-tree shape.

Pure functions, no network. README similarity is computed across the seed and
the enriched candidate set so boilerplate shared by every README ("install",
"usage", "license") carries little weight while project-specific vocabulary
carries a lot. File-tree similarity compares top-level shape, which is cheap
because enrichment already fetches the repo root.
"""

from __future__ import annotations

import math
import re
from collections import Counter

from core.reposeek.fingerprint import RepoFingerprint, shape_flags

_WORD = re.compile(r"[a-z][a-z0-9+#.-]{2,}")
_STOP_WORDS = {
    "the", "and", "for", "with", "from", "that", "this", "your", "you",
    "are", "was", "were", "has", "have", "had", "not", "but", "its",
    "into", "over", "under", "more", "most", "can", "will", "would",
    "could", "should", "a", "an", "of", "to", "in", "on", "at", "by",
    "or", "is", "it", "as", "be", "we", "our", "their", "they", "them",
    "install", "installation", "usage", "using", "use", "used", "run",
    "running", "example", "examples", "pip", "npm", "yarn", "cargo",
    "license", "badge", "badges", "github", "https", "http", "www", "com",
    "org", "docs", "documentation", "readme", "project", "package",
}
_DIR_WEIGHT = 0.45
_FILE_WEIGHT = 0.35
_FLAG_WEIGHT = 0.20


def _term_counts(text: str) -> Counter[str]:
    return Counter(
        token
        for token in _WORD.findall((text or "").lower())
        if token not in _STOP_WORDS and not token.isdigit()
    )


def _tfidf_vectors(documents: list[Counter[str]]) -> list[dict[str, float]]:
    document_frequency: Counter[str] = Counter()
    for document in documents:
        document_frequency.update(document.keys())

    total_documents = len(documents)
    vectors: list[dict[str, float]] = []
    for document in documents:
        term_total = sum(document.values()) or 1
        vectors.append(
            {
                term: (count / term_total)
                * (math.log((1 + total_documents) / (1 + document_frequency[term])) + 1)
                for term, count in document.items()
            }
        )
    return vectors


def _cosine(a: dict[str, float], b: dict[str, float]) -> float:
    if not a or not b:
        return 0.0
    dot = sum(value * b.get(term, 0.0) for term, value in a.items())
    norm_a = math.sqrt(sum(value * value for value in a.values()))
    norm_b = math.sqrt(sum(value * value for value in b.values()))
    if not norm_a or not norm_b:
        return 0.0
    return dot / (norm_a * norm_b)


def readme_similarities(seed_readme: str, candidate_readmes: list[str]) -> list[float]:
    """TF-IDF cosine between the seed README and each candidate README.

    The candidate set supplies the IDF corpus, so terms unique to one project
    dominate and boilerplate sections contribute little. Returns one score
    per candidate, in order.
    """
    if not (seed_readme or "").strip() or not candidate_readmes:
        return [0.0 for _ in candidate_readmes]

    documents = [_term_counts(seed_readme)] + [
        _term_counts(readme) for readme in candidate_readmes
    ]
    vectors = _tfidf_vectors(documents)
    seed_vector = vectors[0]
    return [round(_cosine(seed_vector, vector), 4) for vector in vectors[1:]]


def query_readme_similarities(
    query: str, candidate_readmes: list[str]
) -> list[float]:
    """IDF-weighted coverage of a short query's terms in each README.

    Cosine is a poor fit when one side is a ten-word description and the other
    is a long README: the length mismatch drags every score toward zero. This
    measures "how much of the distinctive query vocabulary appears", weighting
    terms that are rare across the candidate set more heavily.
    """
    query_counts = _term_counts(query)
    if not query_counts or not candidate_readmes:
        return [0.0 for _ in candidate_readmes]

    documents = [_term_counts(readme) for readme in candidate_readmes]
    total_documents = len(documents)
    document_frequency: Counter[str] = Counter()
    for document in documents:
        document_frequency.update(document.keys())

    weights = {
        term: math.log((1 + total_documents) / (1 + document_frequency.get(term, 0)))
        for term in query_counts
    }
    total_weight = sum(weights.values())
    if total_weight <= 0:
        presence = [
            sum(1 for term in query_counts if term in document) / len(query_counts)
            for document in documents
        ]
        return [round(score, 4) for score in presence]

    return [
        round(
            sum(
                weight
                for term, weight in weights.items()
                if term in document
            )
            / total_weight,
            4,
        )
        for document in documents
    ]


def _overlap(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / min(len(a), len(b))


def _flag_agreement(seed: RepoFingerprint, candidate: tuple[bool, bool, bool]) -> float:
    seed_flags = (seed.has_tests, seed.has_ci, seed.has_docker)
    agreed = [
        1.0 if candidate_flag else 0.0
        for seed_flag, candidate_flag in zip(seed_flags, candidate)
        if seed_flag
    ]
    return sum(agreed) / len(agreed) if agreed else 0.0


def file_tree_similarity(
    seed: RepoFingerprint,
    candidate_dirs: list[str],
    candidate_files: list[str],
) -> float:
    """Compare top-level directory/file shape and structural flags.

    Uses overlap rather than Jaccard so a small candidate that mirrors the
    seed's `src`/`tests`/`docs` layout is not punished for having fewer
    top-level entries. Flags only count when the seed has them.
    """
    directory_score = _overlap(set(seed.top_level_dirs), set(candidate_dirs))
    file_score = _overlap(set(seed.top_level_files), set(candidate_files))
    candidate_flags = shape_flags(candidate_dirs, candidate_files)
    flag_score = _flag_agreement(seed, candidate_flags)
    return round(
        _DIR_WEIGHT * directory_score
        + _FILE_WEIGHT * file_score
        + _FLAG_WEIGHT * flag_score,
        4,
    )

"""Keyword extraction shared by RepoSeek's project scan and seed scan."""

from __future__ import annotations

_STOP_WORDS = {
    "a", "an", "the", "and", "or", "but", "in", "on", "at", "to", "for",
    "of", "with", "by", "from", "is", "it", "as", "be", "are", "was",
    "were", "been", "being", "have", "has", "had", "do", "does", "did",
    "will", "would", "could", "should", "may", "might", "can", "shall",
    "that", "this", "these", "those", "not", "no", "nor", "if", "then",
    "so", "up", "out", "its", "into", "across", "about", "than", "via",
    "also", "just", "use", "used", "using", "all", "each", "every",
    "built", "based", "like", "well", "new", "fast", "simple",
    "radical", "veracity", "principles", "next-gen", "generation",
}

# Suffixes that usually mark verbs/adjectives rather than the nouns GitHub
# search matches well. Explicit exceptions are tech terms that look like
# they end in -es but are meaningful.
_PLURAL_TECH = {
    "agents", "models", "tools", "systems", "plugins", "tokens",
    "mirrors", "simulators",
}


def extract_search_terms(description: str, max_words: int = 3) -> str:
    """Extract the most meaningful keywords from a description.

    Drops stop-words, short tokens, verbs, and common filler. Keeps up to
    *max_words* terms — GitHub search treats each word as required, so
    fewer words = more results. 3 words is the sweet spot.
    """
    words = description.split()
    keywords: list[str] = []
    for word in words:
        clean = word.lower().strip(".,;:!?\"'()-")
        if len(clean) <= 2:
            continue
        if clean in _STOP_WORDS:
            continue
        # Skip verbs/adj suffixes, but keep hyphenated compounds such as
        # "self-hosted" -- the hyphen is a strong signal, not a verb ending.
        if (
            len(clean) > 4
            and "-" not in clean
            and (clean.endswith("ing") or clean.endswith("ed") or clean.endswith("es"))
        ):
            if clean not in _PLURAL_TECH:
                continue
        keywords.append(clean)
    return " ".join(keywords[:max_words])

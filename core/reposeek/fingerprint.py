"""Repository fingerprints for RepoSeek.

A fingerprint is the evidence behind a repo: metadata, languages, topics,
README excerpt, dependency manifests, and top-level file-tree shape. It is
deliberately cheap to build -- a handful of GitHub API reads, no code index
-- so it can be reused as both a seed (what to search from) and a candidate
enrichment (what to compare against).

All parsing here is pure: text in, normalized dependency set out. Network
access lives in core/reposeek/repo_fetcher.py.
"""

from __future__ import annotations

import configparser
import json
import math
import re
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, field
from urllib.parse import urlsplit

from core.result import Err, Ok, Result

try:  # Python 3.11+
    import tomllib as _toml
except ModuleNotFoundError:  # pragma: no cover - exercised on 3.10 only
    try:
        import tomli as _toml  # type: ignore[no-redef]
    except ModuleNotFoundError:
        _toml = None  # type: ignore[assignment]

_README_EXCERPT_CHARS = 280
_REPO_PART = re.compile(r"^[A-Za-z0-9_.-]+$")
_SIMPLE_DEP = re.compile(r"^[a-z0-9][a-z0-9-]*$")

# Manifest filename -> parser. Order is also the preference order when a repo
# carries several manifests of the same ecosystem.
MANIFEST_PARSERS: dict[str, Callable[[str], set[str]]] = {}

# Language -> manifests worth trying first, most canonical first.
_LANGUAGE_MANIFESTS: dict[str, tuple[str, ...]] = {
    "python": ("pyproject.toml", "setup.cfg", "setup.py", "requirements.txt"),
    "javascript": ("package.json",),
    "typescript": ("package.json",),
    "go": ("go.mod",),
    "rust": ("Cargo.toml",),
    "ruby": ("Gemfile",),
    "java": ("pom.xml",),
    "kotlin": ("pom.xml",),
}

_DEPENDENCY_FILE_NAMES = (
    "pyproject.toml",
    "setup.cfg",
    "setup.py",
    "requirements.txt",
    "package.json",
    "go.mod",
    "Cargo.toml",
    "Gemfile",
    "pom.xml",
)

_TEST_DIRS = {"tests", "test", "spec", "__tests__"}
_CI_DIRS = {".github", ".circleci"}
_CI_FILES = {".gitlab-ci.yml", ".travis.yml", "Jenkinsfile", "azure-pipelines.yml"}
_DOCKER_FILES = {
    "Dockerfile",
    "docker-compose.yml",
    "docker-compose.yaml",
    "compose.yml",
    "compose.yaml",
}

# Dependencies almost every repo in an ecosystem carries. They are useful
# fingerprint evidence but terrible similarity signals: sharing pytest says
# nothing about whether two projects solve the same problem.
_UBIQUITOUS_DEV_DEPS = {
    "babel", "black", "build", "coverage", "cypress", "esbuild", "eslint", "flake8", "flaky",
    "hypothesis", "isort", "jest", "jsdom", "mkdocs", "mkdocs-material",
    "mockito", "mypy", "nodemon", "nox", "pip", "playwright",
    "pre-commit", "prettier", "pytest", "pytest-asyncio", "pytest-cov",
    "pytest-mock", "pytest-xdist", "responses", "respx", "rollup",
    "rspec", "rubocop", "ruff", "setuptools", "sphinx", "tox", "ts-node",
    "tsx", "twine", "typescript", "vite", "vitest", "webpack", "wheel",
}
_UBIQUITOUS_DEV_PREFIXES = ("@types/", "eslint-", "babel-")

_MIN_LANGUAGE_SHARE = 0.05


@dataclass(frozen=True)
class RepoFingerprint:
    """Evidence about one repository, used as a seed or a candidate profile."""

    repo: str
    description: str = ""
    language: str | None = None
    languages: dict[str, int] = field(default_factory=dict)
    topics: list[str] = field(default_factory=list)
    stars: int = 0
    archived: bool = False
    pushed_at: str | None = None
    license: str | None = None
    readme: str = ""
    dependencies: list[str] = field(default_factory=list)
    manifests: list[str] = field(default_factory=list)
    top_level_dirs: list[str] = field(default_factory=list)
    top_level_files: list[str] = field(default_factory=list)
    has_tests: bool = False
    has_ci: bool = False
    has_docker: bool = False

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> RepoFingerprint:
        """Deserialize a cached fingerprint, ignoring unknown keys."""
        return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})


def parse_repo_url(value: str) -> Result[str, Err]:
    """Normalize a GitHub repo reference to ``owner/repo``.

    Accepts ``https://github.com/owner/repo``, ``github.com/owner/repo``,
    ``owner/repo``, SSH remotes, ``.git`` suffixes, and deep links (the first
    two path segments win). Non-GitHub hosts are rejected explicitly rather
    than silently searched as a bare path.
    """
    raw = (value or "").strip().rstrip("/")
    if not raw:
        return Err(error="Repository URL must not be empty", code="VALIDATION_ERROR")

    if raw.endswith(".git"):
        raw = raw[:-4]

    if raw.startswith("git@"):
        _, _, raw = raw.partition(":")
        if not raw:
            return Err(error=f"Could not parse repository URL: {value}", code="VALIDATION_ERROR")
    elif "://" in raw:
        parsed = urlsplit(raw)
        host = parsed.netloc.lower()
        if host.startswith("www."):
            host = host[4:]
        if host != "github.com":
            return Err(
                error="Only github.com repository URLs are supported",
                code="VALIDATION_ERROR",
            )
        raw = parsed.path.strip("/")
    elif raw.lower().startswith("github.com/"):
        raw = raw[len("github.com/"):]

    raw = raw.split("?", 1)[0].split("#", 1)[0]
    parts = [part for part in raw.split("/") if part]
    if len(parts) < 2:
        return Err(
            error=f"Expected a GitHub repository as owner/repo, got: {value}",
            code="VALIDATION_ERROR",
        )

    owner, repo = parts[0], parts[1]
    if owner in {".", ".."} or repo in {".", ".."}:
        return Err(
            error=f"Invalid GitHub owner/repo: {owner}/{repo}",
            code="VALIDATION_ERROR",
        )
    if not _REPO_PART.match(owner) or not _REPO_PART.match(repo):
        return Err(
            error=f"Invalid GitHub owner/repo: {owner}/{repo}",
            code="VALIDATION_ERROR",
        )
    return Ok(value=f"{owner}/{repo}")


def normalize_dependency(raw: str) -> str:
    """Normalize a dependency name across ecosystems.

    Lowercases, drops version specifiers/extras/markers, and applies PEP 503
    dash normalization to unscoped package names. Go module paths and npm
    scopes keep their shape so exact matches stay meaningful.
    """
    value = (raw or "").strip().strip("\"'")
    if not value:
        return ""
    value = value.split(";", 1)[0].strip()  # environment markers
    value = value.split(" @ ", 1)[0].strip()  # direct references
    value = re.split(r"[\[(]", value, maxsplit=1)[0].strip()  # extras

    if value.startswith("@"):  # npm scoped package, optional @version suffix
        cut = value.find("@", 1)
        return (value[:cut] if cut != -1 else value).lower()

    value = re.split(r"[\s<>=!~^@]", value, maxsplit=1)[0].strip().rstrip(",")
    if not value:
        return ""
    if "/" in value or ":" in value:  # go module path, maven coordinate
        return value.lower()
    return re.sub(r"[-_.]+", "-", value.lower())


def _add_all(target: set[str], values: list[str]) -> None:
    for value in values:
        name = normalize_dependency(value)
        if name:
            target.add(name)


def _quoted_values(block: str) -> list[str]:
    """Pull double- and single-quoted strings out of a Python/TOML literal."""
    return re.findall(r'"([^"]+)"', block) + re.findall(r"'([^']+)'", block)


def _split_cfg_value(value: str) -> list[str]:
    """Split setup.cfg newline/comma lists without keeping version fragments."""
    parts: list[str] = []
    for line in value.splitlines():
        for part in line.split(","):
            cleaned = part.strip()
            if cleaned:
                parts.append(cleaned)
    return parts


def parse_requirements_txt(text: str) -> set[str]:
    """Extract package names from a pip requirements file."""
    deps: set[str] = set()
    for line in text.splitlines():
        stripped = line.split("#", 1)[0].strip()
        if not stripped:
            continue
        if stripped.startswith("-"):
            match = re.search(r"#egg=([A-Za-z0-9_.-]+)", line)
            if match:
                _add_all(deps, [match.group(1)])
            continue
        if "://" in stripped and "#egg=" not in stripped:
            continue
        _add_all(deps, [stripped])
    return deps


def _pyproject_via_toml(text: str) -> set[str] | None:
    if _toml is None:
        return None
    try:
        data = _toml.loads(text)
    except (ValueError, TypeError):
        return None

    deps: set[str] = set()
    project = data.get("project", {})
    _add_all(deps, list(project.get("dependencies", [])))
    for group in project.get("optional-dependencies", {}).values():
        _add_all(deps, list(group))
    for group in data.get("dependency-groups", {}).values():
        _add_all(deps, [item for item in group if isinstance(item, str)])

    poetry = data.get("tool", {}).get("poetry", {})
    for section in ("dependencies", "dev-dependencies"):
        for name in poetry.get(section, {}):
            if name.lower() != "python":
                _add_all(deps, [name])
    return deps


def _pyproject_via_regex(text: str) -> set[str]:
    """Best-effort fallback for Python 3.10 without tomli installed."""
    deps: set[str] = set()

    for block in re.findall(
        r"^\s*dependencies\s*=\s*\[(.*?)\]", text, re.DOTALL | re.MULTILINE
    ):
        _add_all(deps, _quoted_values(block))

    for section in re.findall(
        r"^\s*\[(?:project\.optional-dependencies|dependency-groups)\](.*?)(?=^\s*\[|\Z)",
        text,
        re.DOTALL | re.MULTILINE,
    ):
        _add_all(deps, _quoted_values(section))

    poetry = re.search(
        r"^\s*\[tool\.poetry\.(?:dev-)?dependencies\](.*?)(?=^\s*\[|\Z)",
        text,
        re.DOTALL | re.MULTILINE,
    )
    if poetry:
        for name in re.findall(
            r"^\s*([A-Za-z0-9_.-]+)\s*=", poetry.group(1), re.MULTILINE
        ):
            if name.lower() != "python":
                _add_all(deps, [name])
    return deps


def parse_pyproject_toml(text: str) -> set[str]:
    """Extract dependencies from PEP 621 and Poetry pyproject.toml files."""
    parsed = _pyproject_via_toml(text)
    return parsed if parsed is not None else _pyproject_via_regex(text)


def parse_setup_py(text: str) -> set[str]:
    """Extract dependencies from setup.py's install_requires/extras_require.

    setup.py is executable code, not data, so this is deliberately a
    best-effort literal scan: it handles the common list/tuple forms and
    ignores dynamic expressions it cannot evaluate.
    """
    deps: set[str] = set()

    for pattern in (
        r"install_requires\s*=\s*\[(.*?)\]",
        r"(?:tests_require|setup_requires)\s*=\s*\[(.*?)\]",
    ):
        for block in re.findall(pattern, text, re.DOTALL):
            _add_all(deps, _quoted_values(block))

    extras = re.search(r"extras_require\s*=\s*\{(.*?)\}", text, re.DOTALL)
    if extras:
        for block in re.findall(r":\s*[\[(](.*?)[\])]", extras.group(1), re.DOTALL):
            _add_all(deps, _quoted_values(block))
    return deps


def _setup_cfg_via_regex(text: str) -> set[str]:
    """Fallback for setup.cfg files configparser cannot read."""
    deps: set[str] = set()
    options = re.search(
        r"^\s*\[options\](.*?)(?=^\s*\[|\Z)", text, re.MULTILINE | re.DOTALL
    )
    if options:
        for key in ("install_requires", "setup_requires", "tests_require"):
            match = re.search(
                rf"^\s*{key}\s*=\s*(.*?)(?=^\s*[A-Za-z0-9_.-]+\s*=|^\s*\[|\Z)",
                options.group(1),
                re.MULTILINE | re.DOTALL,
            )
            if match:
                _add_all(deps, _split_cfg_value(match.group(1)))

    extras = re.search(
        r"^\s*\[options\.extras_require\](.*?)(?=^\s*\[|\Z)",
        text,
        re.MULTILINE | re.DOTALL,
    )
    if extras:
        current: list[str] = []
        for line in extras.group(1).splitlines():
            if "=" in line:
                if current:
                    _add_all(deps, _split_cfg_value("\n".join(current)))
                current = [line.split("=", 1)[1]]
            elif line.strip():
                current.append(line)
        if current:
            _add_all(deps, _split_cfg_value("\n".join(current)))
    return deps


def parse_setup_cfg(text: str) -> set[str]:
    """Extract dependencies from setup.cfg [options] and extras sections."""
    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read_string(text)
    except configparser.Error:
        return _setup_cfg_via_regex(text)

    deps: set[str] = set()
    if parser.has_section("options"):
        for key in ("install_requires", "setup_requires", "tests_require"):
            if parser.has_option("options", key):
                _add_all(deps, _split_cfg_value(parser.get("options", key)))

    if parser.has_section("options.extras_require"):
        for _, value in parser.items("options.extras_require"):
            _add_all(deps, _split_cfg_value(value))
    return deps


def parse_package_json(text: str) -> set[str]:
    """Extract dependency names from package.json (all dependency sections)."""
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return set()
    if not isinstance(data, dict):
        return set()
    deps: set[str] = set()
    for section in (
        "dependencies",
        "devDependencies",
        "peerDependencies",
        "optionalDependencies",
    ):
        block = data.get(section, {})
        if isinstance(block, dict):
            _add_all(deps, list(block))
    return deps


def parse_go_mod(text: str) -> set[str]:
    """Extract module paths from go.mod require blocks and bare requires."""
    deps: set[str] = set()
    in_block = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("require ("):
            in_block = True
            continue
        if in_block and stripped == ")":
            in_block = False
            continue
        if in_block:
            parts = stripped.split()
            if parts:
                _add_all(deps, [parts[0]])
        elif stripped.startswith("require "):
            parts = stripped.split()
            if len(parts) >= 2:
                _add_all(deps, [parts[1]])
    return deps


def parse_cargo_toml(text: str) -> set[str]:
    """Extract crate names from Cargo.toml dependency sections."""
    parsed: set[str] = set()
    if _toml is not None:
        try:
            data = _toml.loads(text)
        except (ValueError, TypeError):
            data = None
        if isinstance(data, dict):
            for section in ("dependencies", "dev-dependencies", "build-dependencies"):
                block = data.get(section, {})
                if isinstance(block, dict):
                    _add_all(parsed, list(block))
            workspace = data.get("workspace", {}).get("dependencies", {})
            if isinstance(workspace, dict):
                _add_all(parsed, list(workspace))
            return parsed

    section = re.search(
        r"^\[(?:dev-|build-)?dependencies\](.*?)(?=^\[|\Z)",
        text,
        re.DOTALL | re.MULTILINE,
    )
    if section:
        for name in re.findall(r"^([A-Za-z0-9_-]+)\s*=", section.group(1), re.MULTILINE):
            _add_all(parsed, [name])
    return parsed


def parse_gemfile(text: str) -> set[str]:
    """Extract gem names from a Gemfile."""
    deps: set[str] = set()
    for match in re.finditer(r"^\s*gem\s*\(?\s*[\"']([^\"']+)[\"']", text, re.MULTILINE):
        _add_all(deps, [match.group(1)])
    return deps


def parse_pom_xml(text: str) -> set[str]:
    """Extract groupId:artifactId coordinates from a Maven pom.xml."""
    deps: set[str] = set()
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        root = None

    if root is not None:
        for element in root.iter():
            if element.tag.rsplit("}", 1)[-1] != "dependency":
                continue
            group_id = artifact_id = ""
            for child in element:
                tag = child.tag.rsplit("}", 1)[-1]
                if tag == "groupId":
                    group_id = (child.text or "").strip()
                elif tag == "artifactId":
                    artifact_id = (child.text or "").strip()
            if artifact_id:
                _add_all(deps, [f"{group_id}:{artifact_id}" if group_id else artifact_id])
        return deps

    for block in re.findall(r"<dependency>(.*?)</dependency>", text, re.DOTALL):
        group = re.search(r"<groupId>([^<]+)</groupId>", block)
        artifact = re.search(r"<artifactId>([^<]+)</artifactId>", block)
        if artifact:
            coordinate = f"{group.group(1).strip()}:{artifact.group(1).strip()}" if group else artifact.group(1).strip()
            _add_all(deps, [coordinate])
    return deps


MANIFEST_PARSERS.update(
    {
        "requirements.txt": parse_requirements_txt,
        "pyproject.toml": parse_pyproject_toml,
        "setup.cfg": parse_setup_cfg,
        "setup.py": parse_setup_py,
        "package.json": parse_package_json,
        "go.mod": parse_go_mod,
        "Cargo.toml": parse_cargo_toml,
        "Gemfile": parse_gemfile,
        "pom.xml": parse_pom_xml,
    }
)


def parse_manifest(filename: str, text: str) -> set[str]:
    """Dispatch to the parser for *filename*; unknown manifests yield nothing."""
    parser = MANIFEST_PARSERS.get(filename)
    return parser(text) if parser else set()


def manifest_candidates(language: str | None) -> tuple[str, ...]:
    """Preferred manifest filenames for a primary language, then all others."""
    preferred = _LANGUAGE_MANIFESTS.get((language or "").lower(), ())
    rest = tuple(name for name in _DEPENDENCY_FILE_NAMES if name not in preferred)
    return preferred + rest


def _license_id(metadata: dict) -> str | None:
    value = metadata.get("license")
    if isinstance(value, dict):
        return value.get("spdx_id") or value.get("key") or None
    if isinstance(value, str):
        return value or None
    return None


def shape_flags(
    dirs: Iterable[str], files: Iterable[str]
) -> tuple[bool, bool, bool]:
    """Infer (has_tests, has_ci, has_docker) from a repo-root listing."""
    directory_names = set(dirs)
    file_names = set(files)
    has_tests = bool(directory_names & _TEST_DIRS) or any(
        name.startswith("test_") or name.endswith("_test.py") for name in file_names
    )
    has_ci = bool(directory_names & _CI_DIRS) or bool(file_names & _CI_FILES)
    has_docker = bool(file_names & _DOCKER_FILES) or "docker" in directory_names
    return has_tests, has_ci, has_docker


def build_fingerprint(
    repo: str,
    metadata: dict,
    languages: dict[str, int] | None = None,
    readme: str = "",
    root_entries: list[dict] | None = None,
    manifest_texts: dict[str, str] | None = None,
) -> RepoFingerprint:
    """Compose a fingerprint from already-fetched GitHub API payloads."""
    entries = root_entries or []
    files = {e.get("name", "") for e in entries if e.get("type") == "file"}
    dirs = {e.get("name", "") for e in entries if e.get("type") == "dir"}

    manifest_texts = manifest_texts or {}
    dependencies: set[str] = set()
    manifests: list[str] = []
    for filename in _DEPENDENCY_FILE_NAMES:
        if filename in manifest_texts:
            parsed = parse_manifest(filename, manifest_texts[filename])
            if parsed:
                dependencies |= parsed
                manifests.append(filename)

    language = metadata.get("language")
    language_bytes = {
        name: int(count or 0)
        for name, count in (languages or {}).items()
        if name
    }
    if not language and language_bytes:
        language = max(language_bytes, key=lambda name: language_bytes[name])

    has_tests, has_ci, has_docker = shape_flags(dirs, files)

    return RepoFingerprint(
        repo=repo,
        description=metadata.get("description") or "",
        language=language,
        languages=dict(
            sorted(language_bytes.items(), key=lambda item: item[1], reverse=True)
        ),
        topics=[t for t in (metadata.get("topics") or []) if t],
        stars=int(metadata.get("stargazers_count") or 0),
        archived=bool(metadata.get("archived")),
        pushed_at=metadata.get("pushed_at"),
        license=_license_id(metadata),
        readme=readme,
        dependencies=sorted(dependencies),
        manifests=manifests,
        top_level_dirs=sorted(dirs),
        top_level_files=sorted(files),
        has_tests=has_tests,
        has_ci=has_ci,
        has_docker=has_docker,
    )


def fingerprint_summary(fingerprint: RepoFingerprint) -> dict:
    """Serializable fingerprint without the full README or file listing."""
    return {
        "repo": fingerprint.repo,
        "description": fingerprint.description,
        "language": fingerprint.language,
        "languages": fingerprint.languages,
        "topics": fingerprint.topics,
        "stars": fingerprint.stars,
        "archived": fingerprint.archived,
        "pushed_at": fingerprint.pushed_at,
        "license": fingerprint.license,
        "readme_excerpt": fingerprint.readme[:_README_EXCERPT_CHARS],
        "dependencies": fingerprint.dependencies,
        "scored_dependency_count": len(scoring_dependencies(fingerprint.dependencies)),
        "manifests": fingerprint.manifests,
        "has_tests": fingerprint.has_tests,
        "has_ci": fingerprint.has_ci,
        "has_docker": fingerprint.has_docker,
    }


def fingerprint_to_profile(fingerprint: RepoFingerprint) -> dict:
    """Convert a fingerprint into the profile shape score_results expects.

    Only languages with a meaningful share of the codebase become profile
    tech. A repo with 99% Python and 1% Shell is a Python project; treating
    the Shell scripts as an equal language match produced false positives
    in live scans.
    """
    total_bytes = sum(fingerprint.languages.values())
    stack: list[str] = []
    seen: set[str] = set()
    for language in [fingerprint.language, *fingerprint.languages]:
        if not language or language.lower() in seen:
            continue
        count = fingerprint.languages.get(language, 0)
        share = (count / total_bytes) if total_bytes else 1.0
        if stack and share < _MIN_LANGUAGE_SHARE:
            continue
        seen.add(language.lower())
        stack.append(language)
    return {
        "tech_stack": stack[:4],
        "description": fingerprint.description,
        "patterns": [],
        "topics": fingerprint.topics,
        "dependencies": fingerprint.dependencies,
        "seed_repo": fingerprint.repo,
        "license": fingerprint.license,
    }


def scoring_dependencies(dependencies: list[str]) -> set[str]:
    """Dependency set with ubiquitous dev tooling removed, for scoring only."""
    normalized = {normalize_dependency(dep) for dep in dependencies}
    return {
        dep
        for dep in normalized
        if dep
        and dep not in _UBIQUITOUS_DEV_DEPS
        and not dep.startswith(_UBIQUITOUS_DEV_PREFIXES)
    }


def dependency_similarity(
    seed_deps: list[str], candidate_deps: list[str]
) -> tuple[float, int]:
    """Score dependency overlap, favoring shared stack over raw set size.

    Cosine similarity handles the common asymmetry (a seed's manifest
    includes dev tooling, a candidate lists only runtime deps) without
    letting a tiny candidate score 1.0 for one lucky match; seed coverage
    keeps the "how much of *our* stack does this repo share?" reading.
    Returns ``(score, shared_count)`` so callers can explain the number.
    """
    a = scoring_dependencies(seed_deps)
    b = scoring_dependencies(candidate_deps)
    if not a or not b:
        return 0.0, 0
    shared = a & b
    if not shared:
        return 0.0, 0
    cosine = len(shared) / math.sqrt(len(a) * len(b))
    coverage = len(shared) / len(a)
    return round(0.65 * cosine + 0.35 * coverage, 4), len(shared)


def _readme_first_sentence(readme: str) -> str:
    for raw in readme.splitlines():
        line = raw.strip().lstrip("#").strip()
        if len(line) < 20:
            continue
        if line.startswith(("![", "[!", "<", "```", "|", "---")):
            continue
        return line
    return ""


def build_seed_queries(fingerprint: RepoFingerprint, max_queries: int = 4) -> list[str]:
    """Build distinct GitHub repository-search queries from a fingerprint.

    Four dimensions, each narrow on purpose: description keywords, topics,
    dependencies mentioned in READMEs, and the repo name as a last resort.
    """
    from core.reposeek.text import extract_search_terms

    queries: list[str] = []

    terms = extract_search_terms(
        fingerprint.description or _readme_first_sentence(fingerprint.readme)
    )
    if terms:
        queries.append(terms)

    if fingerprint.topics:
        queries.append(" ".join(f"topic:{topic}" for topic in fingerprint.topics[:4]))

    distinctive = [
        dep
        for dep in sorted(scoring_dependencies(fingerprint.dependencies))
        if _SIMPLE_DEP.match(dep)
    ][:2]
    if distinctive:
        queries.append(f"{' '.join(distinctive)} in:readme")

    if not queries:
        name = fingerprint.repo.split("/")[-1].replace("-", " ").replace("_", " ")
        queries.append(name)

    unique: list[str] = []
    for query in queries:
        if query and query not in unique:
            unique.append(query)
    return unique[:max_queries]

"""Repository-provided secure publishing policy discovery.

The target repository may publish `.github/agent-policy.yaml` as machine-
readable policy. This module is shared by pre-write validation and legacy
branch creation so repository rules are enforced before any mutation.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import yaml

from clients.gh_cli_client import CLIError
from core.factory import get_service_factory

AGENT_POLICY_PATH = ".github/agent-policy.yaml"


@dataclass(frozen=True)
class RepositoryPolicy:
    """Normalized repository-provided publishing policy."""

    present: bool
    source: str
    branch_prefixes: tuple[str, ...] = ()
    branch_pattern: str = ""
    protected_patterns: tuple[str, ...] = ()
    max_files_per_commit: int | None = None
    max_commit_bytes: int | None = None
    require_conventional_commits: bool = False
    error: str = ""


def safe_patterns(values: Any) -> tuple[str, ...]:
    """Normalize a YAML list of protected path patterns."""
    if not isinstance(values, list):
        return ()
    patterns: list[str] = []
    for item in values:
        if isinstance(item, str):
            patterns.append(item.strip().lstrip("/"))
        elif isinstance(item, dict) and isinstance(item.get("pattern"), str):
            patterns.append(item["pattern"].strip().lstrip("/"))
    return tuple(pattern for pattern in patterns if pattern)


async def fetch_raw_file(repo: str, path: str, ref: str) -> str | None:
    """Fetch one UTF-8 file, returning None when it does not exist."""
    try:
        result = await get_service_factory().gh().run(
            [
                "api",
                "-H",
                "Accept: application/vnd.github.raw+json",
                f"repos/{repo}/contents/{quote(path, safe='/')}?ref={quote(ref, safe='')}",
            ]
        )
        return result.stdout
    except CLIError as exc:
        text = f"{exc} {exc.stderr}".lower()
        if exc.return_code in {1, 404} and ("404" in text or "not found" in text):
            return None
        raise


async def load_agent_policy(repo: str, ref: str) -> RepositoryPolicy:
    """Load and normalize `.github/agent-policy.yaml` when present."""
    raw = await fetch_raw_file(repo, AGENT_POLICY_PATH, ref)
    if raw is None:
        return RepositoryPolicy(present=False, source=AGENT_POLICY_PATH)
    try:
        document = yaml.safe_load(raw) or {}
    except yaml.YAMLError as exc:
        return RepositoryPolicy(present=True, source=AGENT_POLICY_PATH, error=f"invalid YAML: {exc}")
    if not isinstance(document, dict):
        return RepositoryPolicy(present=True, source=AGENT_POLICY_PATH, error="policy document must be a mapping")

    branch_values = document.get("branch_prefixes", document.get("allowed_branch_prefixes", []))
    branch_prefixes = tuple(
        value.strip()
        for value in branch_values
        if isinstance(value, str) and value.strip()
    ) if isinstance(branch_values, list) else ()
    branch_pattern = document.get("branch_pattern", "")
    if not isinstance(branch_pattern, str):
        return RepositoryPolicy(
            present=True,
            source=AGENT_POLICY_PATH,
            error="branch_pattern must be a string",
        )
    if branch_pattern and (
        len(branch_pattern) > 512 or not _SAFE_BRANCH_PATTERN_RE.fullmatch(branch_pattern)
    ):
        return RepositoryPolicy(
            present=True,
            source=AGENT_POLICY_PATH,
            error=(
                "branch_pattern must be a bounded type/slug expression such as "
                "'^(feat|fix)/[a-z0-9][a-z0-9._-]*$'"
            ),
        )
    if branch_pattern:
        try:
            re.compile(branch_pattern)
        except re.error as exc:
            return RepositoryPolicy(
                present=True,
                source=AGENT_POLICY_PATH,
                error=f"invalid branch_pattern: {exc}",
            )
    commit_value = document.get("commit")
    commit: dict[str, Any] = commit_value if isinstance(commit_value, dict) else {}

    def _positive_int(key: str) -> int | None:
        value = commit.get(key)
        return int(value) if isinstance(value, int) and value > 0 else None

    return RepositoryPolicy(
        present=True,
        source=AGENT_POLICY_PATH,
        branch_prefixes=branch_prefixes,
        branch_pattern=branch_pattern,
        protected_patterns=safe_patterns(document.get("protected_paths")),
        max_files_per_commit=_positive_int("max_files_per_commit"),
        max_commit_bytes=_positive_int("max_bytes"),
        require_conventional_commits=bool(
            commit.get("require_conventional_commits", document.get("require_conventional_commits", False))
        ),
    )


_BRANCH_TOKEN_RE = re.compile(r"^[a-z][a-z0-9-]{1,30}$")
_SAFE_BRANCH_PATTERN_RE = re.compile(
    r"^\^\([A-Za-z0-9_-]+(?:\|[A-Za-z0-9_-]+)+\)/"
    r"\[a-z0-9\]\[a-z0-9._-\]\*\$$"
)
# Heuristic documentation parsing is intentionally limited to common branch
# types; custom repositories can state custom prefixes explicitly in
# `.github/agent-policy.yaml` instead of relying on inference.
_KNOWN_BRANCH_TOKENS = frozenset(
    {
        "feat", "fix", "docs", "chore", "refactor", "test", "ci", "perf",
        "build", "revert", "style", "hotfix", "release", "deps", "security",
    }
)


# Words that mark text as being about branch names. English and Spanish are
# covered because contributor guides are often written in either language.
# Whole words only: "rama" must not match inside "programa".
_BRANCH_WORDS_RE = re.compile(r"\b(?:branch(?:es)?|ramas?)\b", re.IGNORECASE)
_NAMING_WORDS_RE = re.compile(
    r"\b(?:prefix(?:es)?|naming|one of|prefijos?|nombres?|nomenclatura|convenci[oó]n)\b",
    re.IGNORECASE,
)
_CONTEXT_WINDOW = 260


def _is_branch_naming_context(raw: str, match: re.Match[str]) -> bool:
    """True when the text around ``match`` talks about naming branches."""
    context = raw[max(0, match.start() - _CONTEXT_WINDOW) : match.end() + _CONTEXT_WINDOW]
    return bool(_BRANCH_WORDS_RE.search(context) and _NAMING_WORDS_RE.search(context))


def _documented_prefixes(raw: str) -> set[str]:
    """Extract branch type prefixes from contributor/agent instructions.

    Projects document the same convention in two common forms: exact slashed
    prefixes (``feat/``) and lists of bare Conventional Commit types (``feat``,
    ``fix``, ...). Bare tokens are accepted only when the surrounding text is
    explicitly about branch naming, avoiding unrelated commit-message examples.
    """
    found: set[str] = set()
    # A slashed token is also a folder name (`docs/`, `test/`, `build/`), so
    # it counts as a branch prefix only inside branch-naming text, as bare
    # tokens do.
    for match in re.finditer(r"`([a-z][a-z0-9-]*/)`", raw, flags=re.IGNORECASE):
        token = match.group(1).lower()
        if token[:-1] in _KNOWN_BRANCH_TOKENS and _is_branch_naming_context(raw, match):
            found.add(token)
    for match in re.finditer(r"`([A-Za-z][A-Za-z0-9-]{1,30})`", raw):
        token = match.group(1).lower()
        if not _BRANCH_TOKEN_RE.fullmatch(token) or token not in _KNOWN_BRANCH_TOKENS:
            continue
        if _is_branch_naming_context(raw, match):
            found.add(f"{token}/")
    for match in re.finditer(
        r"`([A-Za-z][A-Za-z0-9-]*(?:\|[A-Za-z][A-Za-z0-9-]*)+)`",
        raw,
    ):
        if not _is_branch_naming_context(raw, match):
            continue
        for token in match.group(1).lower().split("|"):
            if _BRANCH_TOKEN_RE.fullmatch(token) and token in _KNOWN_BRANCH_TOKENS:
                found.add(f"{token}/")
    return found


def _workflow_prefixes(raw: str) -> set[str]:
    """Extract branch prefixes enforced by common workflow validators."""
    found: set[str] = set()
    # Shell validators often escape the slash (`^(feat|fix)\/...`).
    for match in re.finditer(r"\^\(([^()]+)\)\\?/", raw):
        for token in match.group(1).split("|"):
            token = token.strip().lower()
            if _BRANCH_TOKEN_RE.fullmatch(token):
                found.add(f"{token}/")
    starts_with = re.compile(
        r"startsWith\(\s*(?:github\.head_ref|github\.event\.pull_request\.head\.ref)\s*,\s*['\"]([a-z][a-z0-9-]*/)['\"]",
        flags=re.IGNORECASE,
    )
    found.update(match.group(1).lower() for match in starts_with.finditer(raw))
    return found


async def _workflow_validator_prefixes(repo: str, ref: str) -> tuple[tuple[str, ...], str, str]:
    """Inspect workflow YAML for branch-name validators when available."""
    try:
        result = await get_service_factory().gh().run(
            ["api", f"repos/{repo}/contents/.github/workflows?ref={quote(ref, safe='')}"]
        )
    except CLIError as exc:
        text = f"{exc} {exc.stderr}".lower()
        if exc.return_code in {1, 404} and ("404" in text or "not found" in text):
            return (), "", ""
        raise
    try:
        listing = json.loads(result.stdout) if result.stdout.strip() else []
    except json.JSONDecodeError:
        return (), "", ""
    if not isinstance(listing, list):
        return (), "", ""
    paths = [
        str(item.get("path"))
        for item in listing
        if isinstance(item, dict)
        and item.get("type") == "file"
        and str(item.get("path", "")).endswith((".yml", ".yaml"))
    ][:40]
    prefixes: set[str] = set()
    sources: list[str] = []
    patterns: set[str] = set()
    for path in paths:
        raw = await fetch_raw_file(repo, path, ref)
        if raw is None:
            continue
        found = _workflow_prefixes(raw)
        if found:
            prefixes.update(found)
            sources.append(path)
            patterns.update(_workflow_branch_patterns(raw))
    selected_pattern = next(iter(patterns)) if len(patterns) == 1 else ""
    return tuple(sorted(prefixes)), "+".join(sources), selected_pattern


def _workflow_branch_patterns(raw: str) -> set[str]:
    """Extract complete type/slug regexes from common shell workflow validators."""
    return {
        match.group(0)
        for match in re.finditer(
            r"\^\([A-Za-z0-9_-]+(?:\|[A-Za-z0-9_-]+)+\)/"
            r"\[a-z0-9\]\[a-z0-9._-\]\*\$",
            raw,
        )
    }


async def infer_documented_branch_prefixes(repo: str, ref: str) -> tuple[tuple[str, ...], str, bool]:
    """Infer branch prefixes from agent/contributor docs and workflow validators.

    Explicit `.github/agent-policy.yaml` remains authoritative. Without it,
    documentation and CI validators are both inspected because either may be
    the rule that rejects a branch. When both are present, their intersection
    is used: it is the subset accepted by humans and automation alike.
    """
    doc_prefixes: set[str] = set()
    doc_sources: list[str] = []
    for path in ("AGENTS.md", "CONTRIBUTING.md"):
        raw = await fetch_raw_file(repo, path, ref)
        if raw is None:
            continue
        found = _documented_prefixes(raw)
        if found:
            doc_prefixes.update(found)
            doc_sources.append(path)

    workflow_prefixes, workflow_source, _ = await _workflow_validator_prefixes(repo, ref)
    workflow_set = set(workflow_prefixes)
    conflicting = False
    if doc_prefixes and workflow_set:
        prefixes = doc_prefixes & workflow_set
        conflicting = not prefixes
    else:
        prefixes = doc_prefixes or workflow_set
    sources = [*doc_sources, *([workflow_source] if workflow_source else [])]
    return tuple(sorted(prefixes)), "+".join(source for source in sources if source), conflicting


async def effective_branch_policy(
    repo: str,
    ref: str,
) -> tuple[RepositoryPolicy, tuple[str, ...], str, str, bool]:
    """Return repository branch prefixes and any complete workflow pattern."""
    policy = await load_agent_policy(repo, ref)
    if policy.error or policy.branch_prefixes or policy.branch_pattern:
        return policy, policy.branch_prefixes, policy.branch_pattern, policy.source, False

    doc_prefixes: set[str] = set()
    doc_sources: list[str] = []
    for path in ("AGENTS.md", "CONTRIBUTING.md"):
        raw = await fetch_raw_file(repo, path, ref)
        if raw is None:
            continue
        found = _documented_prefixes(raw)
        if found:
            doc_prefixes.update(found)
            doc_sources.append(path)

    workflow_prefixes, workflow_source, workflow_pattern = await _workflow_validator_prefixes(repo, ref)
    workflow_set = set(workflow_prefixes)
    conflicting = bool(doc_prefixes and workflow_set and not (doc_prefixes & workflow_set))
    prefixes = (doc_prefixes & workflow_set) if doc_prefixes and workflow_set else (doc_prefixes or workflow_set)
    sources = [*doc_sources, *([workflow_source] if workflow_source else [])]
    return (
        policy,
        tuple(sorted(prefixes)),
        workflow_pattern,
        "+".join(source for source in sources if source) or policy.source,
        conflicting,
    )


def branch_policy_rejection(name: str, prefixes: tuple[str, ...], pattern: str = "") -> str | None:
    """Return why a repository-specific branch naming policy rejects a name."""
    if prefixes and not any(name.startswith(prefix) for prefix in prefixes):
        return f"branch '{name}' does not match repository branch prefixes {list(prefixes)}"
    if pattern and re.fullmatch(pattern, name) is None:
        return f"branch '{name}' does not match repository branch pattern '{pattern}'"
    return None


async def effective_branch_prefixes(repo: str, ref: str) -> tuple[RepositoryPolicy, tuple[str, ...], str, bool]:
    """Return explicit repository policy prefixes or documented fallbacks.

    The policy object is always returned so callers can surface YAML errors.
    When no explicit prefixes exist, conventional prefixes documented in
    AGENTS.md/CONTRIBUTING.md and workflow validators are returned with their
    source. The boolean is true when both sources exist but have no overlap;
    callers must fail closed because no branch can satisfy both rules.
    """
    policy, prefixes, _, source, conflicting = await effective_branch_policy(repo, ref)
    return policy, prefixes, source, conflicting


__all__ = [
    "AGENT_POLICY_PATH",
    "RepositoryPolicy",
    "fetch_raw_file",
    "infer_documented_branch_prefixes",
    "load_agent_policy",
    "effective_branch_prefixes",
    "effective_branch_policy",
    "branch_policy_rejection",
    "safe_patterns",
]

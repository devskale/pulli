"""Fast, offline repository search and fuzzy matching.

Uses `discovery.discover()` directly with zero git subprocesses and zero
network calls — searching ~80 repos takes a few milliseconds, making it
fast enough for interactive shell tab-completion and `cd $(pulli find ...)`.
"""
from __future__ import annotations

from pathlib import Path

from .discovery import DEFAULT_MAX_DEPTH, RepoNode, discover, iter_repos, set_rels


def _subsequence_span(needle: str, haystack: str) -> int | None:
    """Return the span length if `needle` is a subsequence of `haystack`,
    else None. Tighter spans (characters closer together) rank higher."""
    if not needle:
        return 0
    pos = -1
    first = -1
    for ch in needle:
        pos = haystack.find(ch, pos + 1)
        if pos == -1:
            return None
        if first == -1:
            first = pos
    return pos - first + 1


def _token_score(token: str, rel_l: str, name_l: str) -> tuple[int, int] | None:
    """Rank how well a single lowercase token matches a repo's name/rel.

    Lower tuple = stronger match; None = no match.
    """
    if token == name_l:
        return (0, 0)
    if token == rel_l:
        return (1, 0)
    if name_l.startswith(token):
        return (2, len(name_l) - len(token))
    if rel_l.startswith(token):
        return (3, len(rel_l) - len(token))
    idx = name_l.find(token)
    if idx != -1:
        return (4, idx)
    idx = rel_l.find(token)
    if idx != -1:
        return (5, idx)
    span = _subsequence_span(token, name_l)
    if span is not None:
        return (6, span)
    span = _subsequence_span(token, rel_l)
    if span is not None:
        return (7, span)
    return None


def match_score(query: str, rel: str, name: str) -> tuple[int, int, int, str] | None:
    """Score `query` against a repo's display path `rel` and basename `name`.

    Supports multi-word queries (all whitespace-separated terms must match),
    case-insensitive exact, prefix, substring, and subsequence fuzzy matches.
    Returns a sortable key (lower is better), or None when it doesn't match.
    """
    tokens = [t for t in query.lower().split() if t]
    if not tokens:
        return (0, 0, len(rel), rel)
    rel_l = rel.lower()
    name_l = name.lower()
    worst_tier = 0
    total_detail = 0
    for tok in tokens:
        sc = _token_score(tok, rel_l, name_l)
        if sc is None:
            return None
        worst_tier = max(worst_tier, sc[0])
        total_detail += sc[1]
    return (worst_tier, total_detail, len(rel), rel)


def find_repos(
    roots: list[Path],
    query: str = "",
    *,
    max_depth: int = DEFAULT_MAX_DEPTH,
    follow_symlinks: bool = True,
) -> list[RepoNode]:
    """Discover repos under `roots` and return those matching `query`.

    Deduplicates by resolved real path across roots, and ranks matches from
    exact/prefix down to fuzzy subsequence matches.
    """
    seen: set[Path] = set()
    scored: list[tuple[tuple[int, int, int, str], RepoNode]] = []

    for raw_root in roots:
        root_p = raw_root.expanduser()
        try:
            resolved = root_p.resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        if not resolved.is_dir():
            continue
        tree = discover(
            resolved,
            follow_symlinks=follow_symlinks,
            max_depth=max_depth,
            link_root=root_p.absolute(),
        )
        if tree is None:
            continue
        set_rels(tree)
        for node in iter_repos(tree):
            if node.path in seen:
                continue
            seen.add(node.path)
            sc = match_score(query, node.rel, node.name)
            if sc is not None:
                scored.append((sc, node))

    scored.sort(key=lambda pair: pair[0])
    return [node for _, node in scored]


def looks_like_path(arg: str) -> bool:
    """True when `arg` is clearly written as a filesystem path, not a repo query."""
    if not arg:
        return False
    if arg in (".", ".."):
        return True
    return arg.startswith(("/", "~", "./", "../", ".\\", "..\\"))

"""Pull — update repos and report ahead/behind.

For every discovered work tree we report how far ahead/behind it is vs its
upstream, then fast-forward the ones that are behind.

Safety rules, in the order they are checked (`state.classify`). All of them
are *skip*, never *force* — pulli must never destroy or corrupt work:

  1. broken repo / no git work tree         → report, skip
  2. operation in progress (merge, rebase,
     bisect, cherry-pick, revert)           → report, skip
  3. no upstream (detached HEAD, no remote) → nothing to pull
  4. diverged (ahead *and* behind)          → report, skip (ff impossible)
  5. uncommitted changes to tracked files   → report, skip
  6. up to date                             → listed
  7. behind only                            → fast-forward to upstream

The fast-forward is `git merge --ff-only <upstream>` on the tracking ref
the fetch just updated. Never a merge or a rebase — and no second trip to
the remote: `git pull` would fetch again (so `--no-fetch` was not actually
offline) and, without `--ff-only`, can create a merge commit in a repo the
user never touched. Where a repo has diverged, pulli reports it and leaves
the merge-or-rebase decision to the human.

Repos unreachable from the network are never a failure: fetch is expected to
fail offline, so those repos are reported as offline (their numbers may be
stale) and the exit code stays 0. A non-zero exit means something needs a
human — a broken repo or a fast-forward that failed.
"""
from __future__ import annotations

import sys
from pathlib import Path

from .discovery import DEFAULT_MAX_DEPTH, RepoNode, discover, iter_repos, set_rels
from .search import match_score
from .state import classify, sort_key, view
from .status import collect_status, fetch_all, incoming_commits, run_git
from .style import BOLD, CYAN, DIM, GREEN, RED, YELLOW, Colorizer, pad
from .tree import scan_notes

#: A fast-forward is local (the fetch already happened), but checking out a
#: big one can still take a while on a slow disk.
_FF_TIMEOUT = 300


def _ab(node: RepoNode) -> str:
    """`↓behind ↑ahead`, or the no-upstream placeholder."""
    if not node.upstream:
        return "·  ·"
    return f"↓{node.behind or 0} ↑{node.ahead or 0}"


def _first_meaningful_line(text: str) -> str:
    """The first line of git's stderr worth showing a human.

    `git merge --ff-only` failures print several lines of `hint:` advice
    (the same three lines every time) before the actual `fatal:`. Leading
    with the hint buries the reason, so prefer a non-hint line.
    """
    for line in (text or "").splitlines():
        s = line.strip()
        if not s or s.lower().startswith("hint:"):
            continue
        return s
    return ""


def pull(
    root: Path,
    *,
    use_color: bool = True,
    dry_run: bool = False,
    fetch: bool = True,
    follow_symlinks: bool = True,
    max_depth: int = DEFAULT_MAX_DEPTH,
    link_root: Path | None = None,
    verbose: bool = False,
    timeout: float = 10.0,
    workers: int = 8,
    match: str | None = None,
    only: Path | None = None,
) -> int:
    """Pull every repo under `root` that is behind upstream.

    Fetches all repos first (unless `fetch=False`), so the behind/ahead
    decision is based on the current remote state rather than stale local
    refs. Then each pullable repo is fast-forwarded to its tracking ref.

    `match` is a fuzzy filter over all repos; `only` is the real path of the
    single repo to act on.

    Returns 0 when nothing needs a human, 1 on a broken repo or a failed
    fast-forward. Being offline is not a failure.
    """
    C = Colorizer(use_color)
    tree = discover(
        root,
        follow_symlinks=follow_symlinks,
        max_depth=max_depth,
        link_root=link_root,
    )
    if tree is None:
        print(f"pulli: could not read {root}", file=sys.stderr)
        return 1

    set_rels(tree)
    # Display paths are relative to what the user typed, not the resolved
    # path, so a root reached through a symlink still reads naturally.
    repos = list(iter_repos(tree))  # bare repos excluded
    if only:
        repos = [n for n in repos if n.path == only]
    if match:
        repos = [n for n in repos if match_score(match, n.rel, n.name) is not None]
        if not repos:
            print(f"pulli: no repo matching {match!r} under {link_root or root}", file=sys.stderr)
            return 2
    elif not repos:
        print("No git repos found.")
        for note in scan_notes(tree, C, max_depth):
            print(note)
        return 0

    # Fetch everything *first* so one pass over the results decides what to
    # do. Interleaving fetch and pull would decide on data that is stale by
    # the time we act on it.
    if fetch:
        fetch_all(repos, quiet=True, use_color=use_color, timeout=timeout,
                  workers=workers)
    if match or only:
        from .status import _collect_one
        for n in repos:
            _collect_one(n)
    else:
        collect_status(tree, workers=workers)
    repos.sort(key=sort_key)
    width = max(len(n.rel) for n in repos)

    def row(node: RepoNode, glyph: str, color: str, text: str) -> str:
        return f"  {C(glyph, color)} {pad(node.rel, width)}  {text}"

    def skipped(node: RepoNode, v, hint: str) -> str:
        text = _ab(node) + "  " + C(v.label, v.color)
        if v.detail:
            text += " " + C(v.detail, DIM)
        if v.note:
            text += "  " + C(v.note, DIM)
        return row(node, v.glyph, v.color, text + "  " + C(hint, DIM))

    buckets: dict[str, list[RepoNode]] = {}
    for node in repos:
        kind = classify(node).value
        buckets.setdefault(kind, []).append(node)
        v = view(node)
        if kind == "broken":
            line = row(node, v.glyph, v.color, C(v.label, v.color))
        elif kind == "busy":
            line = skipped(node, v, "skipping pull — finish it first")
        elif kind == "diverged":
            line = skipped(node, v, "needs merge or rebase — pulli leaves that to you")
        elif kind == "dirty":
            line = skipped(node, v, "skipping pull — commit or stash, then pulli pull again")
        elif kind == "ahead":
            line = row(node, v.glyph, v.color, f"{_ab(node)}  ahead, not pushed")
        elif kind == "current":
            # Up to date is listed, not silent: the report is the inventory.
            # A repo whose remote could not be reached says so instead of
            # claiming "up to date" on numbers that may be stale.
            what = v.label if node.fetch_failed else "up to date"
            text = f"{_ab(node)}  {C(what, v.color)}"
            if v.note:
                text += "  " + C(v.note, DIM)
            line = row(node, v.glyph, v.color, text)
        else:  # pullable
            continue  # printed by the pull loop, which knows the outcome
        print(line)

    pullable = buckets.get("pullable", [])
    pulled: list[RepoNode] = []
    failed: list[tuple[RepoNode, str]] = []

    if dry_run:
        print()
        print(C("Dry run — no pulls performed.", BOLD))
        for node in pullable:
            note = ""
            if node.dirty and node.untracked_only:
                note = C("  (untracked files only — safe)", DIM)
            print(row(node, "↓", CYAN, f"{_ab(node)}  would pull") + note)
    else:
        for node in pullable:
            # The commits this pull will bring in — captured *before* the
            # fast-forward, while the range HEAD..upstream still exists.
            assert node.upstream is not None
            new_commits: list[str] = []
            if verbose:
                new_commits = incoming_commits(node.path, node.upstream)
            rc, stdout, stderr = run_git(
                node.path, "merge", "--ff-only", "--quiet", node.upstream,
                timeout=_FF_TIMEOUT,
            )
            if rc == 0:
                pulled.append(node)
                note = ""
                if node.dirty and node.untracked_only:
                    note = C("  (untracked files kept)", DIM)
                print(row(node, "✓", GREEN, f"{_ab(node)}  pulled") + note)
                for c in new_commits:
                    print(C(f"      {c}", DIM))
            else:
                reason = _first_meaningful_line(stderr or stdout) or f"exit {rc}"
                failed.append((node, reason))
                print(row(node, "✗", RED,
                          f"{_ab(node)}  {C('pull failed: ' + reason, RED)}"))

    # ── summary ──────────────────────────────────────────────────────────
    counts = {k: len(v) for k, v in buckets.items()}
    offline = [n for n in repos if n.fetch_failed]

    print()
    if offline:
        # Name the repos: "1 repo(s) unreachable" without names sends the
        # reader hunting through the report for which line's ↓↑ is stale.
        # Keep pulli-side timeouts separate from unreachable remotes so a
        # slow remote is never mislabeled unreachable when another failed.
        timed_out = [n for n in offline if n.fetch_reason == "fetch timed out"]
        unreachable = [n for n in offline if n.fetch_reason != "fetch timed out"]
        for group, label, hint in (
            (timed_out, "fetch timed out",
             "(slow remote or big pack — rerun with a higher --timeout, or fetch by hand)"),
            (unreachable, "unreachable", "(rerun when online)"),
        ):
            if not group:
                continue
            names = ", ".join(n.rel for n in group)
            print(C(
                f"note: {len(group)} repo(s) {label} — their ↓↑ may be "
                f"stale {hint}.", YELLOW))
            print(C(f"      {names}", YELLOW))
    if dry_run:
        print(f"Would pull {len(pullable)} repo(s).")
    else:
        summary = f"Pulled {len(pulled)}"
        if counts.get("diverged"):
            summary += f", {counts['diverged']} diverged"
        if counts.get("dirty"):
            summary += f", {counts['dirty']} skipped dirty"
        if counts.get("busy"):
            summary += f", {counts['busy']} in progress"
        if failed:
            summary += f", {len(failed)} failed"
        offline_current = sum(1 for n in buckets.get("current", []) if n.fetch_failed)
        up_to_date = counts.get("current", 0) - offline_current
        if up_to_date or not offline_current:
            summary += f", {up_to_date} up to date"
        if offline_current:
            summary += f", {offline_current} offline"
        if counts.get("broken"):
            summary += f", {counts['broken']} broken"
        print(summary + ".")
        if counts.get("ahead"):
            print(
                f"{counts['ahead']} repo(s) ahead of upstream — push them; "
                "pulli only pulls."
            )
    for note in scan_notes(tree, C, max_depth):
        print(note)

    return 1 if (failed or counts.get("broken")) else 0

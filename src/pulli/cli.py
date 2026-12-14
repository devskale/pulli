"""pulli CLI — discover and display the repo tree, and pull what's behind.

Two commands:

    pulli [tree] [root] [options]   status list (default)
    pulli pull [root] [options]     fast-forward the repos that are behind

Invocation is forgiving by design: `pulli ~/code`, `pulli --no-fetch ~/code`
and `pulli tree ~/code` all mean the same thing, and flags may appear before
or after the subcommand.
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path

from . import __version__
from .update import update_hint
from .discovery import discover, iter_repos, set_rels
from .pull import pull
from .state import classify, needs_attention
from .status import collect_incoming, collect_status, fetch_all, fetch_and_status
from .tree import LiveTree, render, render_flat, scan_notes, _shorten_url
from .style import BOLD, RESET, Colorizer, should_color

SUBCOMMANDS = ("tree", "pull", "update")

#: How many directory levels `pulli` walks by default. Deep scans are
#: opt-in (`--max-depth`); whatever the limit hides is reported, never
#: silently skipped. The library default (`discovery.DEFAULT_MAX_DEPTH`)
#: is deeper — this one is about a routine run over a big tree.
DEFAULT_MAX_DEPTH = 2

#: A fetch that has not finished by then is abandoned and reported as
#: "fetch timed out" (the remote may be fine, just slow). On a train every
#: remote waits this long, so a lower `--timeout` is the fast way out.
DEFAULT_TIMEOUT = 10.0

#: Fetches run this many at a time. More is not always faster: an ssh
#: server starts refusing connections beyond roughly ten simultaneous
#: handshakes, which would show up as "unreachable" on healthy remotes.
DEFAULT_WORKERS = 8


class _VersionAction(argparse.Action):
    """Print the version, plus an update hint when one exists.

    The built-in version action prints a static string; this one asks the
    update module (synchronously — asking for the version is the one place
    a 3s PyPI check is worth the wait) and appends the hint below it.
    """

    def __init__(self, option_strings, dest, **kwargs):
        super().__init__(option_strings, dest, nargs=0, **kwargs)

    def __call__(self, parser, namespace, values, option_string=None):
        print(f"pulli {__version__}")
        hint = update_hint()
        if hint:
            print(hint, file=sys.stderr)
        parser.exit()


class _ExamplesAction(argparse.Action):
    """Print the examples verbatim and exit.

    argparse's built-in version action routes the text through its
    HelpFormatter, which re-wraps and collapses the newlines — one long
    line. Printing directly keeps one example per line.
    """

    def __init__(self, option_strings, dest, **kwargs):
        super().__init__(option_strings, dest, nargs=0, **kwargs)

    def __call__(self, parser, namespace, values, option_string=None):
        print(_EXAMPLES)
        parser.exit()


# `pulli --examples` — clig.dev: "Lead with examples. Users tend to use
# examples over other forms of documentation, so show them first."
_EXAMPLES = """\
examples:
  pulli                          status of all repos under the current dir
  pulli ~/code                   status of all repos under ~/code
  pulli --behind ~/code          only the repos that need a pull
  pulli --attention ~/code       dirty, diverged, behind — what needs you first
  pulli pull ~/code              fast-forward the repos that are behind
  pulli pull --dry-run ~/code    show what would be pulled, change nothing
  pulli --json ~/code            one JSON object per line, for scripts"""


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="pulli",
        description=(
            "Discover git repos under a directory, show their status, and "
            "fast-forward the ones that are behind upstream."
        ),
    )
    sub = p.add_subparsers(dest="command")

    def add_common(sp: argparse.ArgumentParser) -> None:
        sp.add_argument(
            "root",
            nargs="?",
            default=".",
            help="Root directory to scan (default: current dir).",
        )
        sp.add_argument(
            "-V", "--version",
            action=_VersionAction,
        )
        sp.add_argument(
            "--no-color",
            action="store_true",
            help="Disable ANSI colors (also implied when not a TTY).",
        )
        sp.add_argument(
            "--json",
            action="store_true",
            help="Machine-readable output (one JSON object per line).",
        )
        sp.add_argument(
            "--timeout",
            type=float,
            default=DEFAULT_TIMEOUT,
            help=f"Seconds a fetch may take before it is abandoned "
                 f"(default: {DEFAULT_TIMEOUT:g}).",
        )
        sp.add_argument(
            "--workers",
            type=int,
            default=DEFAULT_WORKERS,
            help=f"Fetches run this many at a time (default: {DEFAULT_WORKERS}).",
        )

    # `pulli tree` — the status list (default when no command given).
    tree_p = sub.add_parser("tree", help="Show the repo status list (default).")
    add_common(tree_p)
    tree_p.add_argument(
        "--no-symlinks",
        action="store_true",
        help="Do not follow symlinks (default: follow, marked).",
    )
    tree_p.add_argument(
        "--no-fetch",
        action="store_true",
        help="Do not fetch remotes before showing status (default: fetch).",
    )
    tree_p.add_argument(
        "--max-depth",
        type=int,
        default=DEFAULT_MAX_DEPTH,
        help=f"Maximum recursion depth (default: {DEFAULT_MAX_DEPTH}). "
             "Repos the limit hides are reported.",
    )
    tree_p.add_argument(
        "--tree",
        action="store_true",
        help="Show the full directory tree instead of the flat repo list.",
    )
    tree_p.add_argument(
        "--behind",
        action="store_true",
        help="Only repos that are behind upstream (need a pull).",
    )
    tree_p.add_argument(
        "--attention",
        action="store_true",
        help="Only repos that need you: dirty, diverged, behind, broken.",
    )
    tree_p.add_argument(
        "--no-summary",
        action="store_true",
        help="Omit the one-line summary under the list.",
    )
    tree_p.add_argument(
        "-v", "--verbose",
        action="store_true",
        help="List the incoming commits under each behind repo "
        "(git log --oneline, HEAD..upstream).",
    )

    # `pulli pull` — pull repos that are behind.
    pull_p = sub.add_parser("pull", help="Pull repos that are behind upstream.")
    add_common(pull_p)
    pull_p.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would be pulled without pulling.",
    )
    pull_p.add_argument(
        "-v", "--verbose",
        action="store_true",
        help="List the new commits under each pulled repo (git log --oneline).",
    )
    pull_p.add_argument(
        "--no-fetch",
        action="store_true",
        help="Use local refs only — no network at all; may be stale.",
    )
    pull_p.add_argument(
        "--no-symlinks",
        action="store_true",
        help="Do not follow symlinks (default: follow).",
    )
    pull_p.add_argument(
        "--max-depth",
        type=int,
        default=DEFAULT_MAX_DEPTH,
        help=f"Maximum recursion depth (default: {DEFAULT_MAX_DEPTH}).",
    )

    # `pulli update` — self-update.
    upd_p = sub.add_parser("update", help="Update pulli to the latest PyPI release.")
    upd_p.add_argument(
        "--check",
        action="store_true",
        help="Only show what would be updated, change nothing.",
    )

    p.add_argument("-V", "--version", action=_VersionAction)
    p.add_argument(
        "--examples",
        action=_ExamplesAction,
        help="Show usage examples.",
    )
    return p


def _inject_tree(argv: list[str]) -> list[str]:
    """Make `tree` the default subcommand, wherever the flags are.

    `pulli`, `pulli ~/code`, `pulli --no-fetch --max-depth 3 ~/code` and
    `pulli tree ~/code` all mean `tree`. Without this, a leading flag
    (`pulli --no-color .`) makes argparse reject the path as an invalid
    subcommand choice — which is exactly how the old version behaved.
    """
    if not argv:
        return ["tree"]
    first = argv[0]
    if first in SUBCOMMANDS or first in ("-V", "--version", "-h", "--help", "--examples"):
        return argv
    # Anything that isn't the `pull` subcommand falls through to `tree`.
    return ["tree", *argv]


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(
        _inject_tree(list(sys.argv[1:] if argv is None else argv))
    )
    try:
        if args.command == "pull":
            return _run_pull(args)
        if args.command == "update":
            return _run_update(args)
        return _run_tree(args)
    except KeyboardInterrupt:
        # Ctrl-C: one line and the conventional exit code (128 + SIGINT) —
        # not a traceback out of a thread pool.
        print("\npulli: interrupted", file=sys.stderr)
        return 130


def _run_update(args) -> int:
    """Self-update: refresh the version cache, then upgrade via uv/pipx.

    The installer that owns the binary decides the upgrade command — uv
    tool installs upgrade differently than pipx or a raw pip install, and
    guessing wrong would "succeed" while changing nothing.
    """
    from .update import _fetch_latest, _is_newer

    latest = _fetch_latest()
    if latest is None:
        print("pulli: could not reach PyPI — check your connection and retry.", file=sys.stderr)
        return 1
    if not _is_newer(latest):
        print(f"pulli {__version__} is up to date (PyPI: {latest}).")
        return 0
    if args.check:
        print(f"pulli {__version__} → {latest} would be installed. Run: pulli update")
        return 0

    # uv tool and pipx installs are indistinguishable by path (both land
    # in ~/.local/bin), so try each installer found on PATH — and keep
    # going when one fails: upgrading with the wrong tool errors out
    # instead of pretending to succeed, and the right one may be next.
    for name, cmd in (
        ("uv", ["uv", "tool", "upgrade", "pulli"]),
        ("pipx", ["pipx", "upgrade", "pulli"]),
    ):
        if not shutil.which(cmd[0]):
            continue
        print(f"pulli {__version__} → {latest} (via {name})")
        rc = subprocess.run(cmd).returncode
        if rc == 0:
            print(f"Updated to pulli {latest}.")
            return 0
    print(
        f"pulli {latest} is available, but no installer succeeded. Update manually, e.g.:\n"
        f"  pip install --upgrade pulli",
        file=sys.stderr,
    )
    return 1


def _use_color(args) -> bool:
    # --json is data: a consumer does not want escape codes in strings.
    if getattr(args, "json", False):
        return False
    return should_color(sys.stdout, override=False if args.no_color else None)


def _root_arg(args) -> Path:
    """Resolve the root, keeping the path the user typed for display.

    `resolve()` is what the walk needs (symlink-safe, comparable paths), but
    showing `/private/tmp/x` when the user asked for `~/code` is confusing —
    so the link path is what gets rendered, the resolved path is what git
    commands run against.
    """
    root = Path(args.root).expanduser()
    try:
        resolved = root.resolve(strict=True)
    except (OSError, RuntimeError):
        resolved = root.absolute()
    args.link_root = root.absolute()
    return resolved


def _check_root(root: Path) -> int | None:
    if not root.exists():
        print(f"pulli: no such directory: {root}", file=sys.stderr)
        return 2
    if not root.is_dir():
        print(f"pulli: not a directory: {root}", file=sys.stderr)
        return 2
    return None


def _summary(repos, use_color: bool) -> str:
    """One line under the list: the answer to "how are my repos doing?",
    without counting lines by hand. Counts come from the one classifier,
    so the summary can never disagree with the report or the tree."""
    counts: dict[str, int] = {}
    for r in repos:
        state = classify(r).value
        counts[state] = counts.get(state, 0) + 1
    offline = sum(1 for r in repos if r.fetch_failed)
    parts = [f"{len(repos)} repos"]
    for label in ("behind", "diverged", "ahead", "dirty", "broken"):
        # "behind" in the summary means pullable; pull.py reports the same
        # repos as "would pull".
        key = "pullable" if label == "behind" else label
        if counts.get(key):
            parts.append(f"{counts[key]} {label}")
    if offline:
        parts.append(f"{offline} offline")
    text = " · ".join(parts)
    if counts.get("pullable") or counts.get("diverged") or counts.get("broken"):
        # Something needs a human — make the line findable at a glance.
        hint = f"{text} — pulli pull would update {counts.get('pullable', 0)} of them"
        return BOLD + hint + RESET if use_color else hint
    return text


def _scan_notes(tree, args, *, use_color: bool) -> list[str]:
    """Repos a depth limit hid — said out loud, never silently skipped."""
    return scan_notes(tree, Colorizer(use_color), args.max_depth)


def _run_tree(args) -> int:
    root = _root_arg(args)
    if (rc := _check_root(root)) is not None:
        return rc

    tree = discover(
        root,
        follow_symlinks=not args.no_symlinks,
        max_depth=args.max_depth,
        link_root=getattr(args, "link_root", None),
    )
    if tree is None:
        print(f"pulli: could not read {root}", file=sys.stderr)
        return 1

    set_rels(tree)
    repos = list(iter_repos(tree))
    use_color = _use_color(args)
    fetch_kw = {"timeout": args.timeout, "workers": args.workers}

    if args.json:
        # JSON is data; the notes about an incomplete scan are not — they
        # go to stderr, where they cannot break a parser.
        if not args.no_fetch:
            fetch_all(repos, quiet=True, use_color=False, **fetch_kw)
        collect_status(tree, workers=args.workers)
        if args.verbose:
            collect_incoming(repos)
        _print_json(tree)
        for note in _scan_notes(tree, args, use_color=False):
            print(note, file=sys.stderr)
        return 0

    flat = not args.tree
    # Filters decide on fetched status, so they cannot stream: the skeleton
    # is printed before anything is known. Run the batch path instead.
    filtered = bool(getattr(args, "behind", False) or getattr(args, "attention", False))
    # -v needs the batch path too: the live tree rewrites each repo's line
    # in place under a fixed row budget, and extra commit lines would break
    # that arithmetic. Print complete, once — the point of -v is reading
    # the commits, not watching them arrive.
    verbose = bool(getattr(args, "verbose", False))
    if sys.stdout.isatty() and not filtered and not verbose:
        # Stream: print the skeleton immediately, then fill each repo's
        # status line in as it becomes ready — no blank-screen wait. The
        # renderer owns the summary placeholder too, because every row it
        # prints moves the cursor the rewrites are counted from.
        live = LiveTree(tree, use_color=use_color, flat=flat,
                        summary=flat and not args.no_summary)
        fetch_and_status(
            repos,
            quiet=True,
            use_color=use_color,
            fetch=not args.no_fetch,
            on_done=live.update,
            **fetch_kw,
        )
        live.finish(_summary(list(iter_repos(tree)), use_color))
    else:
        # Not a terminal: no in-place cursor control. Do the work, then
        # print the complete output once.
        if not args.no_fetch:
            fetch_all(repos, quiet=True, use_color=use_color, **fetch_kw)
        collect_status(tree, workers=args.workers)
        if verbose:
            collect_incoming(repos)
        if flat:
            shown = list(iter_repos(tree))
            if args.behind:
                shown = [r for r in shown if r.behind and not r.ahead]
            elif args.attention:
                shown = [r for r in shown if needs_attention(r)]
            if args.attention:
                shown.sort(key=lambda n: (not n.behind, n.rel))
            if not shown:
                # clig.dev: "It's rare that printing nothing at all is the
                # best default behavior." Say what was searched and that
                # it is empty — silence reads as a bug, not as a result.
                what = "behind" if args.behind else "needing attention"
                print(f"No repos {what} under {args.link_root}")
                return 0
            print(render_flat(tree, use_color=use_color, repos=shown,
                              verbose=verbose))
            if not args.no_summary:
                print()
                print(_summary(shown, use_color))
        else:
            print(render(tree, use_color=use_color, verbose=verbose))
    for note in _scan_notes(tree, args, use_color=use_color):
        print(note)
    return 0


def _run_pull(args) -> int:
    root = _root_arg(args)
    if (rc := _check_root(root)) is not None:
        return rc

    if args.json:
        # JSON output is an inventory: report what would happen, change
        # nothing. Silently ignoring --dry-run next to --json would be a
        # trap, so treat the combination as dry-run and say so.
        if not args.dry_run:
            print("pulli: --json implies --dry-run (no changes are made)", file=sys.stderr)
        return _pull_json(root, args)

    return pull(
        root,
        use_color=_use_color(args),
        dry_run=args.dry_run,
        fetch=not args.no_fetch,
        follow_symlinks=not args.no_symlinks,
        max_depth=args.max_depth,
        link_root=getattr(args, "link_root", None),
        verbose=getattr(args, "verbose", False),
        timeout=args.timeout,
        workers=args.workers,
    )


def _node_dict(n) -> dict:
    return {
        "path": n.rel,
        "name": n.name,
        "repo": n.is_repo,
        "state": classify(n).value,
        "bare": n.is_bare,
        "submodule": n.is_submodule,
        "symlink": n.is_symlink or None,
        "url": _shorten_url(n.url) or None,
        "branch": n.branch,
        "upstream": n.upstream,
        "behind": n.behind,
        "ahead": n.ahead,
        "dirty": n.dirty,
        "dirty_files": n.dirty_files or None,
        "operation": n.operation,
        "fetch_failed": n.fetch_failed or None,
        "error": n.error,
        "incoming": n.incoming or None,
    }


def _print_json(tree) -> None:
    for n in iter_repos(tree):
        print(json.dumps(_node_dict(n), ensure_ascii=False))


def _pull_json(root: Path, args) -> int:
    """`pulli pull --json`: the same decision the pull makes, as data."""
    tree = discover(
        root,
        follow_symlinks=not args.no_symlinks,
        max_depth=args.max_depth,
        link_root=getattr(args, "link_root", None),
    )
    set_rels(tree)
    repos = list(iter_repos(tree))
    if not args.no_fetch:
        fetch_all(repos, quiet=True, use_color=False,
                  timeout=args.timeout, workers=args.workers)
    collect_status(tree, workers=args.workers)

    counts: dict[str, int] = {}
    for n in sorted(repos, key=lambda x: x.rel):
        kind = classify(n).value
        counts[kind] = counts.get(kind, 0) + 1
        print(json.dumps({"path": n.rel, "action": kind, **_node_dict(n)}, ensure_ascii=False))

    print(
        json.dumps(
            {"summary": {"total": len(repos), **{f"n_{k}": v for k, v in counts.items()}}},
            ensure_ascii=False,
        )
    )
    for note in _scan_notes(tree, args, use_color=False):
        print(note, file=sys.stderr)
    return 1 if counts.get("broken") else 0


if __name__ == "__main__":
    raise SystemExit(main())

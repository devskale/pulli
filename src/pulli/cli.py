"""pulli CLI — discover and display the repo tree, and pull what's behind.

Commands:

    pulli [tree] [root|query] [options]  status list (default)
    pulli pull [root|query] [options]    fast-forward repos that are behind
    pulli find [query] [root] [options]  fast offline repo search
    pulli clone <repo> [options]         clone into configured clones dir
    pulli config [list|get|set|unset]    manage ~/.config/pulli/config.toml
    pulli completion <zsh|bash|fish>     print shell completion script
    pulli update [--check]               upgrade pulli to latest PyPI release

Invocation is forgiving by design: `pulli ~/code`, `pulli --no-fetch ~/code`
and `pulli tree ~/code` all mean the same thing, and flags may appear before
or after the path.
"""
from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

from . import __version__
from .clone import clone_repo
from .completion import SHELLS, complete_repos, render_completion
from .config import (
    DEFAULT_CLONES_DIR,
    LOCAL_CONFIG_NAME,
    SETTINGS,
    VALID_KEYS,
    config_path,
    effective_clones_dir,
    effective_root,
    find_local_config,
    init_config,
    key_help,
    resolve_settings,
    search_roots,
    set_value,
    unset_value,
)
from .discovery import RepoNode, discover, iter_repos, set_rels
from .pull import pull
from .search import find_repos, looks_like_path, match_score
from .state import RepoState, classify, needs_attention, sort_key
from .status import _collect_one, collect_incoming, collect_status, fetch_all, fetch_and_status
from .style import BOLD, DIM, RESET, Colorizer, should_color
from .tree import LiveTree, _shorten_url, can_stream, prune_tree, render, render_flat, scan_notes
from .update import update_hint

SUBCOMMANDS = ("tree", "pull", "find", "clone", "config", "completion", "update", "_complete")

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
  pulli                          status of repos under configured root (or .)
  pulli ~/code                   status of all repos under ~/code
  pulli --behind ~/code          only the repos that need a pull
  pulli --attention ~/code       dirty, diverged, behind — what needs you first
  pulli pull ~/code              fast-forward the repos that are behind
  pulli pull herdr               pull a repo by name under your configured root
  pulli pull --dry-run ~/code    show what would be pulled, change nothing
  pulli find caretcms            fast offline repo search
  pulli clone owner/repo --link  clone into clones_dir and link into ./.links/
  pulli config set root ~/code   set default root in ~/.config/pulli/config.toml
  pulli completion zsh --with-cd shell tab-completion + `pcd` repo jumper
  pulli --json ~/code            one JSON object per line, for scripts"""


def _non_negative_int(value: str) -> int:
    n = int(value)
    if n < 0:
        raise argparse.ArgumentTypeError("must be >= 0")
    return n


def _positive_int(value: str) -> int:
    n = int(value)
    if n < 1:
        raise argparse.ArgumentTypeError("must be >= 1")
    return n


def _positive_float(value: str) -> float:
    x = float(value)
    if x <= 0:
        raise argparse.ArgumentTypeError("must be > 0")
    return x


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
            default=None,
            help="Root directory to scan, or repo name/query (default: config root or current dir).",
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
            type=_positive_float,
            default=None,
            help=f"Seconds a fetch may take before it is abandoned "
                 f"(default: {DEFAULT_TIMEOUT:g}).",
        )
        sp.add_argument(
            "--workers",
            type=_positive_int,
            default=None,
            help=f"Fetches run this many at a time (default: {DEFAULT_WORKERS}).",
        )
        sp.add_argument(
            "-m", "--match",
            default=None,
            help="Filter to repos whose name or path matches this query.",
        )

    # `pulli tree` — the status list (default when no command given).
    tree_p = sub.add_parser("tree", help="Show the repo status list (default).")
    add_common(tree_p)
    tree_p.add_argument(
        "--no-symlinks",
        action="store_true",
        default=None,
        help="Do not follow symlinks (default: follow, marked).",
    )
    tree_p.add_argument(
        "--no-fetch",
        action="store_true",
        help="Do not fetch remotes before showing status (default: fetch).",
    )
    tree_p.add_argument(
        "--max-depth",
        type=_non_negative_int,
        default=None,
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
        default=None,
        help="Do not follow symlinks (default: follow).",
    )
    pull_p.add_argument(
        "--max-depth",
        type=_non_negative_int,
        default=None,
        help=f"Maximum recursion depth (default: {DEFAULT_MAX_DEPTH}).",
    )

    # `pulli find` — fast offline repo search.
    find_p = sub.add_parser("find", help="Search repos offline by name or path.")
    find_p.add_argument(
        "query",
        nargs="?",
        default="",
        help="Substring or fuzzy query (omit to list all discovered repos).",
    )
    find_p.add_argument(
        "root",
        nargs="?",
        default=None,
        help="Directory to search (default: configured root / clones_dir, or current dir).",
    )
    find_p.add_argument(
        "-a", "--abs",
        action="store_true",
        help="Print absolute filesystem paths.",
    )
    find_p.add_argument(
        "-1", "--first",
        action="store_true",
        help="Print only the best match (for `cd $(pulli find -1 -a query)`).",
    )
    find_p.add_argument(
        "--json",
        action="store_true",
        help="Machine-readable output (one JSON object per line).",
    )
    find_p.add_argument(
        "--no-symlinks",
        action="store_true",
        default=None,
        help="Do not follow symlinks.",
    )
    find_p.add_argument(
        "--max-depth",
        type=_non_negative_int,
        default=None,
        help=f"Maximum recursion depth (default: {DEFAULT_MAX_DEPTH}).",
    )

    # `pulli clone` — clone into configured clones_dir (and optionally symlink into .links/).
    clone_p = sub.add_parser("clone", help="Clone a repo into the configured clones folder.")
    clone_p.add_argument(
        "repo",
        help="Git URL, local path, or GitHub `owner/repo` shorthand.",
    )
    clone_p.add_argument(
        "name",
        nargs="?",
        default=None,
        help="Optional target folder name (default: derived from URL).",
    )
    clone_p.add_argument(
        "--into",
        default=None,
        help=f"Destination folder (default: PULLI_CLONES_DIR / config clones_dir / {DEFAULT_CLONES_DIR}).",
    )
    clone_p.add_argument(
        "-l", "--link",
        nargs="?",
        const=True,
        default=False,
        metavar="DIR",
        help="Symlink the cloned repo into DIR/.links/<name> (default: current dir).",
    )
    clone_p.add_argument(
        "--depth",
        type=_positive_int,
        default=None,
        help="Shallow clone depth passed to `git clone --depth`.",
    )
    clone_p.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would be cloned/linked without changing anything.",
    )
    clone_p.add_argument(
        "--no-color",
        action="store_true",
        help="Disable ANSI colors.",
    )

    # `pulli config` — manage canonical settings (~/.config/pulli/config.toml & .pulli.toml).
    cfg_p = sub.add_parser("config", help="View or update canonical pulli settings.")
    cfg_p.add_argument(
        "action",
        nargs="?",
        default="list",
        choices=("list", "get", "set", "unset", "init", "edit", "path"),
        help="Config action (default: list).",
    )
    cfg_p.add_argument(
        "key",
        nargs="?",
        default=None,
        help=f"Config key ({', '.join(VALID_KEYS)}).",
    )
    cfg_p.add_argument(
        "value",
        nargs="?",
        default=None,
        help="Value to set (for `pulli config set`).",
    )
    cfg_p.add_argument(
        "--local",
        action="store_true",
        help=f"Target workspace-local {LOCAL_CONFIG_NAME} instead of user config.",
    )
    cfg_p.add_argument(
        "--json",
        action="store_true",
        help="Machine-readable output (for `pulli config list`).",
    )
    cfg_p.add_argument(
        "--origin",
        action="store_true",
        help="Show where the setting value comes from (for `pulli config get`).",
    )
    cfg_p.add_argument(
        "--force",
        action="store_true",
        help="Overwrite an existing config file (for `pulli config init`).",
    )

    # `pulli completion` — shell completions.
    comp_p = sub.add_parser("completion", help="Print shell completion script.")
    comp_p.add_argument(
        "shell",
        choices=SHELLS,
        help="Target shell.",
    )
    comp_p.add_argument(
        "--with-cd",
        action="store_true",
        help="Also emit a tab-completed `pcd` repo jumper function.",
    )

    # Hidden fast helper for shell tab-completion scripts.
    hid_p = sub.add_parser("_complete", help=argparse.SUPPRESS)
    hid_p.add_argument("prefix", nargs="?", default="")
    hid_p.add_argument("--describe", action="store_true")
    hid_p.add_argument("--root", default=None)
    hid_p.add_argument("--max-depth", type=_non_negative_int, default=None)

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
    if args.command in ("tree", "pull", "find", "clone") or (
        args.command == "config" and args.action in ("list", "get")
    ):
        _warn_config()
    try:
        if args.command == "pull":
            return _run_pull(args)
        if args.command == "find":
            return _run_find(args)
        if args.command == "clone":
            return _run_clone(args)
        if args.command == "config":
            return _run_config(args)
        if args.command == "completion":
            print(render_completion(args.shell, with_cd=args.with_cd), end="")
            return 0
        if args.command == "_complete":
            for item in complete_repos(
                args.prefix,
                root=args.root,
                max_depth=args.max_depth,
                describe=args.describe,
            ):
                print(item)
            return 0
        if args.command == "update":
            return _run_update(args)
        return _run_tree(args)
    except KeyboardInterrupt:
        # Ctrl-C: one line and the conventional exit code (128 + SIGINT) —
        # not a traceback out of a thread pool.
        print("\npulli: interrupted", file=sys.stderr)
        return 130


def _warn_config() -> None:
    """Name config values that are ignored (stderr, so stdout stays data)."""
    problems: list[str] = []
    resolve_settings(problems=problems)
    for problem in problems:
        print(f"pulli: {problem}", file=sys.stderr)


def _apply_config_defaults(args, resolved: dict) -> None:
    """Fill unspecified CLI defaults from canonical layered settings."""
    if getattr(args, "max_depth", None) is None:
        args.max_depth = int(resolved["max_depth"].value)
    if getattr(args, "timeout", None) is None:
        args.timeout = float(resolved["timeout"].value)
    if getattr(args, "workers", None) is None:
        args.workers = int(resolved["workers"].value)
    if getattr(args, "no_symlinks", None) is None:
        args.no_symlinks = not bool(resolved["follow_symlinks"].value)


def _resolve_target(args, resolved: dict) -> tuple[Path, str | None] | int:
    """Resolve `args.root` into `(resolved_root, match_query)` or an error code.

    A repo *name* given to `pull` is a target, not a filter: it sets
    `args.only` to the one repo it names, or is refused when ambiguous.

    Supports both paths (`pulli ~/code`, `pulli .`) and repo name queries
    (`pulli pull herdr`, `pulli caretcms`) against the configured search roots.
    """
    raw = args.root
    match_q = getattr(args, "match", None)

    if raw is None:
        args.root = effective_root(None, resolved)
        root = _root_arg(args)
        if (rc := _check_root(root)) is not None:
            return rc
        return root, match_q

    candidate = Path(raw).expanduser()
    if candidate.exists():
        root = _root_arg(args)
        if (rc := _check_root(root)) is not None:
            return rc
        return root, match_q

    if looks_like_path(raw):
        root = _root_arg(args)
        return _check_root(root) or 2

    roots = search_roots(None, resolved)
    # Relative path inside a configured root (e.g. `pulli pull clones/herdr`).
    for base in roots:
        sub = base / raw
        if sub.is_dir():
            args.root = str(sub)
            return _root_arg(args), match_q

    # Otherwise treat `raw` as a repo name/query against configured search roots.
    # Every root is searched before deciding: a fuzzy hit in the first one
    # must not shadow the exact name in the next.
    query = f"{raw} {match_q}" if match_q else raw
    hits: list[tuple[Path, RepoNode]] = []
    seen: set[Path] = set()
    for base in roots:
        for node in find_repos(
            [base],
            query,
            max_depth=args.max_depth,
            follow_symlinks=not args.no_symlinks,
        ):
            if node.path not in seen:
                seen.add(node.path)
                hits.append((base, node))
    if hits:
        name = raw.strip().lower()
        exact = [h for h in hits if name in (h[1].name.lower(), h[1].rel.lower())]
        if args.command == "pull":
            targets = exact or hits
            if len(targets) > 1:
                print(f"pulli: {raw!r} matches {len(targets)} repos — nothing pulled:",
                      file=sys.stderr)
                for _, node in targets:
                    print(f"  {node.path}", file=sys.stderr)
                print("Name one by its path, or use --match to pull all matches under a root.",
                      file=sys.stderr)
                return 2
            base, node = targets[0]
            args.only = node.path
            args.root = str(base)
            return _root_arg(args), None
        base, _ = min(exact or hits, key=lambda h: match_score(query, h[1].rel, h[1].name))
        args.root = str(base)
        return _root_arg(args), query

    searched = ", ".join(str(r) for r in roots)
    print(f"pulli: no repo matching {raw!r} under {searched}", file=sys.stderr)
    return 2


def _run_find(args) -> int:
    resolved = resolve_settings()
    depth = args.max_depth if args.max_depth is not None else int(resolved["max_depth"].value)
    follow = (not args.no_symlinks) if args.no_symlinks is not None else bool(resolved["follow_symlinks"].value)
    query, root_arg = args.query, args.root
    if query and root_arg is None and looks_like_path(query) and Path(query).expanduser().is_dir():
        root_arg, query = query, ""
    roots = search_roots(root_arg, resolved)
    hits = find_repos(
        roots,
        query,
        max_depth=depth,
        follow_symlinks=follow,
    )
    if not hits:
        if query:
            searched = ", ".join(str(r) for r in roots)
            print(f"pulli: no repo matching {query!r} under {searched}", file=sys.stderr)
            return 1
        return 0
    if args.first:
        hits = hits[:1]
    if args.json:
        for n in hits:
            print(json.dumps({
                "path": n.rel,
                "abs": str(n.path),
                "name": n.name,
                "symlink": n.is_symlink or None,
                "submodule": n.is_submodule or None,
            }, ensure_ascii=False))
        return 0
    for n in hits:
        print(str(n.path) if args.abs else n.rel)
    return 0


def _run_clone(args) -> int:
    return clone_repo(
        args.repo,
        name=args.name,
        into=args.into,
        link=args.link,
        depth=args.depth,
        dry_run=args.dry_run,
        use_color=_use_color(args),
    )


def _format_setting_value(val) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, float):
        return f"{val:g}"
    return str(val)


def _run_config(args) -> int:
    action = args.action
    local = bool(getattr(args, "local", False))

    if action == "path":
        if local:
            print(find_local_config() or (Path.cwd() / LOCAL_CONFIG_NAME))
        else:
            print(config_path())
        return 0

    if action == "init":
        path, created = init_config(local=local, force=bool(args.force))
        if created:
            print(f"Created canonical config: {path}")
            return 0
        print(f"Config already exists: {path} (use --force to overwrite)", file=sys.stderr)
        return 1

    if action == "edit":
        path, created = init_config(local=local, force=False)
        if created:
            print(f"Created {path}", file=sys.stderr)
        editor = os.environ.get("VISUAL") or os.environ.get("EDITOR") or "vi"
        cmd = [*shlex.split(editor), str(path)]
        try:
            return subprocess.run(cmd).returncode
        except FileNotFoundError:
            print(f"pulli config edit: editor not found: {cmd[0]}", file=sys.stderr)
            return 1

    if action == "list":
        resolved = resolve_settings()
        user_p = config_path()
        local_p = find_local_config()
        if getattr(args, "json", False):
            settings_json = {}
            for k, rs in resolved.items():
                if k == "clones_dir" and rs.origin == "default" and resolved["root"].origin != "default":
                    settings_json[k] = {
                        "value": str(effective_clones_dir(None, resolved)),
                        "origin": "derived",
                        "source": "root",
                    }
                else:
                    settings_json[k] = {
                        "value": rs.value,
                        "origin": rs.origin,
                        "source": rs.source,
                    }
            payload = {
                "files": {
                    "user": str(user_p),
                    "user_exists": user_p.is_file(),
                    "local": str(local_p) if local_p else None,
                },
                "settings": settings_json,
            }
            print(json.dumps(payload, indent=2, ensure_ascii=False))
            return 0

        use_color = should_color(sys.stdout)
        C = Colorizer(use_color)
        print(C(f"user config:  {user_p}" + ("" if user_p.is_file() else " (not created)"), DIM))
        if local_p:
            print(C(f"local config: {local_p}", DIM))
        print()
        k_w = max(len(s.key) for s in SETTINGS)
        rows = []
        for spec in SETTINGS:
            rs = resolved[spec.key]
            val = rs.value
            origin = rs.origin
            if spec.key == "clones_dir" and rs.origin == "default" and resolved["root"].origin != "default":
                val = str(effective_clones_dir(None, resolved))
                origin = "derived (from root)"
            elif rs.origin == "env" and rs.source:
                origin = f"env ({rs.source})"
            rows.append((spec.key, _format_setting_value(val), origin))
        v_w = max(len(r[1]) for r in rows)
        for key, val_s, origin in rows:
            print(f"  {key:<{k_w}}  {val_s:<{v_w}}  {C(origin, DIM)}")
        return 0

    if action == "get":
        if not args.key:
            print("pulli config get: missing key", file=sys.stderr)
            return 2
        if args.key not in VALID_KEYS:
            print(f"pulli config: unknown key {args.key!r} (valid: {', '.join(VALID_KEYS)})",
                  file=sys.stderr)
            return 2
        resolved = resolve_settings()
        rs = resolved[args.key]
        val = rs.value
        origin = rs.origin
        if args.key == "clones_dir" and rs.origin == "default" and resolved["root"].origin != "default":
            val = str(effective_clones_dir(None, resolved))
            origin = "derived"
        val_s = _format_setting_value(val)
        if getattr(args, "origin", False):
            src = f":{rs.source}" if rs.source else ""
            print(f"{val_s}\t{origin}{src}")
        else:
            print(val_s)
        return 0

    if action == "set":
        if not args.key or args.value is None:
            print("usage: pulli config set [--local] <key> <value>", file=sys.stderr)
            for k, desc in key_help():
                print(f"  {k:<16} {desc}", file=sys.stderr)
            return 2
        try:
            val, path = set_value(args.key, args.value, local=local)
        except ValueError as e:
            print(f"pulli config: {e}", file=sys.stderr)
            return 2
        print(f"{args.key} = {_format_setting_value(val)}  ({path})")
        return 0

    if action == "unset":
        if not args.key:
            print("usage: pulli config unset [--local] <key>", file=sys.stderr)
            return 2
        try:
            removed, path = unset_value(args.key, local=local)
        except ValueError as e:
            print(f"pulli config: {e}", file=sys.stderr)
            return 2
        if removed:
            print(f"unset {args.key}  ({path})")
        else:
            print(f"{args.key} was not set in {path}.")
        return 0

    return 2


def _update_installers() -> tuple[tuple[str, list[str]], ...]:
    """Order installers with the likely owner of the running binary first."""
    uv = ("uv", ["uv", "tool", "upgrade", "pulli"])
    pipx = ("pipx", ["pipx", "upgrade", "pulli"])
    exe = (sys.executable or "").replace("\\", "/").lower()
    if "/pipx/" in exe:
        return (pipx, uv)
    return (uv, pipx)


def _run_update(args) -> int:
    """Self-update: refresh the version cache, then upgrade via uv/pipx.

    The installer that owns the binary decides the upgrade command — uv
    tool installs upgrade differently than pipx or a raw pip install, and
    guessing wrong would "succeed" while changing nothing.
    """
    from .update import _is_newer, _refresh

    latest = _refresh()
    if latest is None:
        print("pulli: could not reach PyPI — check your connection and retry.", file=sys.stderr)
        return 1
    if not _is_newer(latest):
        print(f"pulli {__version__} is up to date (PyPI: {latest}).")
        return 0
    if args.check:
        print(f"pulli {__version__} → {latest} would be installed. Run: pulli update")
        return 0

    # uv tool and pipx installs are indistinguishable by PATH entry (both
    # land in ~/.local/bin), so order by sys.executable and keep going when
    # one fails: upgrading with the wrong tool errors out instead of
    # pretending to succeed, and the right one may be next.
    for name, cmd in _update_installers():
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


def _summary(repos, use_color: bool, *, total: int | None = None) -> str:
    """One line under the list: the answer to "how are my repos doing?",
    without counting lines by hand. Counts come from the one classifier,
    so the summary can never disagree with the report or the tree."""
    counts: dict[str, int] = {}
    for r in repos:
        state = classify(r).value
        counts[state] = counts.get(state, 0) + 1
    offline = sum(1 for r in repos if r.fetch_failed)
    n = len(repos)
    if total is not None and total != n:
        head = f"{n} of {total} repos"
    else:
        head = f"{n} {'repo' if n == 1 else 'repos'}"
    parts = [head]
    for key, label in (
        ("pullable", "behind"),
        ("diverged", "diverged"),
        ("ahead", "ahead"),
        ("dirty", "dirty"),
        ("busy", "in progress"),
        ("broken", "broken"),
    ):
        if counts.get(key):
            parts.append(f"{counts[key]} {label}")
    if offline:
        parts.append(f"{offline} offline")
    text = " · ".join(parts)
    if counts.get("pullable"):
        text = f"{text} — pulli pull updates {counts['pullable']}"
    if (
        counts.get("pullable")
        or counts.get("diverged")
        or counts.get("busy")
        or counts.get("broken")
    ):
        # Something needs a human — make the line findable at a glance.
        return BOLD + text + RESET if use_color else text
    return text


def _filter_repos(repos, args):
    """Apply --behind / --attention filters using the single classifier."""
    if getattr(args, "behind", False):
        return sorted(
            (r for r in repos if classify(r) is RepoState.PULLABLE),
            key=lambda n: n.rel,
        )
    if getattr(args, "attention", False):
        return sorted(
            (r for r in repos if needs_attention(r)),
            key=sort_key,
        )
    return sorted(repos, key=lambda n: n.rel)


def _scan_notes(tree, args, *, use_color: bool) -> list[str]:
    """Repos a depth limit hid — said out loud, never silently skipped."""
    return scan_notes(tree, Colorizer(use_color), args.max_depth)


def _run_tree(args) -> int:
    settings = resolve_settings()
    _apply_config_defaults(args, settings)
    resolved = _resolve_target(args, settings)
    if isinstance(resolved, int):
        return resolved
    root, match_q = resolved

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
    all_repos = list(iter_repos(tree))
    if match_q:
        repos = [r for r in all_repos if match_score(match_q, r.rel, r.name) is not None]
        if not repos:
            print(f"pulli: no repo matching {match_q!r} under {args.link_root}", file=sys.stderr)
            return 2
    else:
        repos = all_repos
    use_color = _use_color(args)
    fetch_kw = {"timeout": args.timeout, "workers": args.workers}

    if args.json:
        # JSON is data; the notes about an incomplete scan are not — they
        # go to stderr, where they cannot break a parser.
        if not args.no_fetch:
            fetch_all(repos, quiet=True, use_color=False, **fetch_kw)
        if match_q:
            for r in repos:
                _collect_one(r)
        else:
            collect_status(tree, workers=args.workers)
        shown = _filter_repos(repos, args)
        if args.verbose:
            collect_incoming(shown, workers=args.workers)
        _print_json(shown)
        for note in _scan_notes(tree, args, use_color=False):
            print(note, file=sys.stderr)
        return 0

    flat = not args.tree
    # Filters decide on fetched status, so they cannot stream: the skeleton
    # is printed before anything is known. Run the batch path instead.
    filtered = bool(
        getattr(args, "behind", False)
        or getattr(args, "attention", False)
        or match_q
    )
    # -v needs the batch path too: the live tree rewrites each repo's line
    # in place under a fixed row budget, and extra commit lines would break
    # that arithmetic. Print complete, once — the point of -v is reading
    # the commits, not watching them arrive.
    verbose = bool(getattr(args, "verbose", False))
    want_summary = flat and not args.no_summary
    if (
        not filtered
        and not verbose
        and (repos or not flat)
        and can_stream(tree, flat=flat, summary=want_summary)
    ):
        # Stream: print the skeleton immediately, then fill each repo's
        # status line in as it becomes ready — no blank-screen wait. The
        # renderer owns the summary placeholder too, because every row it
        # prints moves the cursor the rewrites are counted from.
        live = LiveTree(tree, use_color=use_color, flat=flat,
                        summary=want_summary)
        fetch_and_status(
            repos,
            quiet=True,
            use_color=use_color,
            fetch=not args.no_fetch,
            on_done=live.update,
            **fetch_kw,
        )
        live.finish(_summary(repos, use_color))
    else:
        # Not a terminal, filtered, verbose, empty, or taller than the
        # viewport: do the work (with stderr spinner when on a TTY), then
        # print the complete output once.
        if not args.no_fetch:
            fetch_all(repos, quiet=True, use_color=use_color, **fetch_kw)
        if match_q:
            for r in repos:
                _collect_one(r)
        else:
            collect_status(tree, workers=args.workers)
        if flat or filtered:
            shown = _filter_repos(repos, args)
            if verbose:
                collect_incoming(shown, workers=args.workers)
            if not shown:
                # clig.dev: "It's rare that printing nothing at all is the
                # best default behavior." Say what was searched and that
                # it is empty — silence reads as a bug, not as a result.
                if args.behind:
                    msg = f"No repos behind under {args.link_root}"
                elif args.attention:
                    msg = f"No repos needing attention under {args.link_root}"
                else:
                    msg = f"No repos found under {args.link_root}"
                print(msg)
            elif not flat:
                print(render(prune_tree(tree, shown), use_color=use_color,
                             verbose=verbose))
            else:
                print(render_flat(tree, use_color=use_color, repos=shown,
                                  verbose=verbose))
                if not args.no_summary:
                    print()
                    print(_summary(shown, use_color,
                                   total=len(all_repos) if filtered else None))
        else:
            if verbose:
                collect_incoming(repos, workers=args.workers)
            print(render(tree, use_color=use_color, verbose=verbose))
    for note in _scan_notes(tree, args, use_color=use_color):
        print(note)
    return 0


def _run_pull(args) -> int:
    settings = resolve_settings()
    _apply_config_defaults(args, settings)
    resolved = _resolve_target(args, settings)
    if isinstance(resolved, int):
        return resolved
    root, match_q = resolved

    if args.json:
        # JSON output is an inventory: report what would happen, change
        # nothing. Silently ignoring --dry-run next to --json would be a
        # trap, so treat the combination as dry-run and say so.
        if not args.dry_run:
            print("pulli: --json implies --dry-run (no changes are made)", file=sys.stderr)
        return _pull_json(root, args, match=match_q)

    pull_kw: dict = {
        "use_color": _use_color(args),
        "dry_run": args.dry_run,
        "fetch": not args.no_fetch,
        "follow_symlinks": not args.no_symlinks,
        "max_depth": args.max_depth,
        "link_root": getattr(args, "link_root", None),
        "verbose": getattr(args, "verbose", False),
        "timeout": args.timeout,
        "workers": args.workers,
    }
    if match_q:
        pull_kw["match"] = match_q
    if only := getattr(args, "only", None):
        pull_kw["only"] = only
    return pull(root, **pull_kw)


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


def _print_json(repos) -> None:
    for n in repos:
        print(json.dumps(_node_dict(n), ensure_ascii=False))


def _pull_json(root: Path, args, *, match: str | None = None) -> int:
    """`pulli pull --json`: the same decision the pull makes, as data."""
    tree = discover(
        root,
        follow_symlinks=not args.no_symlinks,
        max_depth=args.max_depth,
        link_root=getattr(args, "link_root", None),
    )
    set_rels(tree)
    repos = list(iter_repos(tree))
    if match:
        repos = [n for n in repos if match_score(match, n.rel, n.name) is not None]
        if not repos:
            print(f"pulli: no repo matching {match!r} under {args.link_root}", file=sys.stderr)
            return 2
    only = getattr(args, "only", None)
    if only:
        repos = [n for n in repos if n.path == only]
    if not args.no_fetch:
        fetch_all(repos, quiet=True, use_color=False,
                  timeout=args.timeout, workers=args.workers)
    if match or only:
        for n in repos:
            _collect_one(n)
    else:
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

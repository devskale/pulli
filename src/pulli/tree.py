"""Render the repo tree to the terminal.

Layout (flat list — the default):

  clones/ghostty      ●   ↓141  ↑0   main  ghostty-org/ghostty
  kontext.one         ◐   ↑3         dirty 19 (README.md, …)  main  devskale/kontext.one
  www/chopdok         ↓   ↓5    ↑0   main  devskale/chopdok

and the tree (`--tree`):

  ~/code
  ├── clones/
  │   ├── herdr    ●   ↓0  ↑0   master  ogulcancelik/herdr
  │   └── gogcli   ◐   ↓0  ↑0   dirty 5  main  openclaw/gogcli
  └── handoffs -> code/skaleshare/handoffs (alias)

Conventions:
  - A repo row is `glyph, ↓behind ↑ahead, label, branch, remote`: the state
    comes first and the remote's name last, so a terminal too narrow for
    the row loses the least important end of it — not the state.
  - The glyph is `state.view()`: ● nothing to do, ↓ pull, ↑ push,
    ↕ decide, ◐ look, ✗ fix. Where the glyph alone is not enough the label
    spells it out (dirty N, merge in progress, offline — …).
  - A repo with no upstream (fresh init, detached HEAD, no remote) shows
    `·  ·` instead of a misleading `↓0 ↑0`.
  - The path is the row's anchor and is never dimmed; the remote's name is.
  - Rows that need the human are highlighted as a whole line
    (`state.line_color`).
  - Symlinks are suffixed with ` -> target` and a `(symlink)` marker.
    A link whose target is also reachable under its real name is shown as
    an alias, and never as a second pull target.
  - Submodules are suffixed with `(submodule)`; bare repos (`x.git/`) are
    shown but marked: no working tree, no pull.

Every value here comes from `RepoNode` fields filled in by `status.py`;
this module never shells out to git.
"""
from __future__ import annotations

import shutil
import sys
import threading
from dataclasses import replace

from .discovery import RepoNode, _INNER_SEARCH_DEPTH, iter_repos
from .state import line_color, view
from .style import (
    BOLD,
    CYAN,
    DIM,
    MAGENTA,
    YELLOW,
    Colorizer,
    highlight_line,
    pad,
    visible_width,
)

_BARE_NOTE = "(bare repo — nothing to pull)"
#: Visible width of the flat list's `↓behind ↑ahead` cell.
_AB_WIDTH = 8


def _visible_width(s: str) -> int:
    """Visible column count, ignoring ANSI escape sequences."""
    return visible_width(s)


def _clip_ansi(s: str, width: int) -> str:
    """Clip `s` to `width` *visible* columns, preserving ANSI escape codes.

    The live tree rewrites lines in place with cursor-up/down arithmetic that
    assumes every line occupies exactly one terminal row. A line wider than
    the terminal wraps onto a second row, and the arithmetic then lands on
    the wrong row — corrupting the display (the `mytestdir` bug). Clipping to
    the terminal width guarantees no line ever wraps.

    If truncation cuts into a colored region we append a reset so the color
    doesn't bleed into the next line.
    """
    if width <= 0 or _visible_width(s) <= width:
        return s
    out: list[str] = []
    vis = 0
    i = 0
    n = len(s)
    truncated = False
    while i < n:
        c = s[i]
        if c == "\x1b":
            # Copy the whole escape sequence through unchanged.
            if i + 1 < n and s[i + 1] == "[":
                j = i + 2
                while j < n and not ("\x40" <= s[j] <= "\x7e"):
                    j += 1
                j += 1  # the final byte (letter)
            else:
                j = i + 1
            out.append(s[i:j])
            i = j
        else:
            if vis >= width:
                truncated = True
                break
            out.append(c)
            vis += 1
            i += 1
    # Only a colored line needs the reset; plain (no-color) output must
    # stay free of escape codes even where it was clipped.
    if truncated and "\x1b[" in s:
        out.append("\x1b[0m")
    return "".join(out)


_COMMON_HOSTS = (
    "https://github.com/",
    "https://gitlab.com/",
    "https://bitbucket.org/",
    "http://github.com/",
    "http://gitlab.com/",
    "http://bitbucket.org/",
    "ssh://github.com/",
    "ssh://ssh.github.com:443/",
    "ssh://gitlab.com/",
    "ssh://bitbucket.org/",
)


def _shorten_url(url: str) -> str:
    """git@github.com:owner/repo.git -> owner/repo

    Strips credentials (user:pass@ or token@) so secrets never hit the
    terminal. This is the only place a remote URL becomes display text.
    """
    if not url:
        return ""
    # Strip userinfo from scheme://user:pass@host/path — only from the
    # authority (before the first '/'), never from '@' inside the path.
    if "://" in url:
        scheme, rest = url.split("://", 1)
        authority, sep, path = rest.partition("/")
        if "@" in authority:
            authority = authority.rsplit("@", 1)[1]
        url = f"{scheme}://{authority}{sep}{path}"
    elif "@" in url and ":" in url:
        # scp-like: git@host:owner/repo.git or user:pass@host:owner/repo.git
        # or token@host:owner/repo.git. Strip userinfo up to the last '@'
        # before the host:path separator.
        host_and_path = url.rsplit("@", 1)[1]
        if url.startswith("git@") and ":" in host_and_path:
            url = host_and_path.split(":", 1)[1]
        elif ":" in host_and_path:
            host, path = host_and_path.split(":", 1)
            if host in ("github.com", "gitlab.com", "bitbucket.org"):
                url = path
            else:
                url = host_and_path
        else:
            url = host_and_path
    # For the common hosts, drop scheme+host so the display is just
    # `owner/repo` — the same compact form as a scp-style `git@host:owner/repo`
    # URL. A less common host keeps its name so the repo is identifiable.
    for host in _COMMON_HOSTS:
        if url.startswith(host):
            url = url[len(host):]
            break
    if url.endswith(".git"):
        url = url[: -len(".git")]
    return url


def _ahead_behind(node: RepoNode, C) -> str:
    """↓behind ↑ahead, or a clear placeholder when there is no upstream.

    Showing `↓0 ↑0` for a repo with no upstream reads as "in sync with
    something", which is a lie — there is nothing to be in sync with.
    A count that is not zero is the one actionable number here, so it is
    highlighted (cyan, bold); zero stays quiet.
    """
    if not node.upstream:
        return "·  ·"
    behind, ahead = node.behind or 0, node.ahead or 0
    b = C(f"↓{behind}", CYAN, BOLD) if behind else f"↓{behind}"
    a = C(f"↑{ahead}", CYAN, BOLD) if ahead else f"↑{ahead}"
    return f"{b} {a}"


def _parts(node: RepoNode, C) -> list[str]:
    """The status columns of a repo row, most important first:

    `[glyph, ↓↑, label, note, changed files, branch, remote, fork]`.
    The flat list pads the first two; everything after is ragged, with the
    remote's name — the least important — at the very end.
    """
    v = view(node)
    if node.error:
        return [C(v.glyph, v.color), C(v.label, v.color)]
    parts = [C(v.glyph, v.color), _ahead_behind(node, C)]
    if v.label:
        parts.append(C(v.label, v.color) +
                     (f" {C(v.detail, DIM)}" if v.detail else ""))
    if v.note:
        parts.append(C(v.note, DIM))
    if node.branch:
        parts.append(node.branch)
    url = _shorten_url(node.url)
    if url:
        # A fork pulls from its own copy but usually wants to track the
        # parent — worth a marker so "behind 0" is not read as "caught up
        # with the parent" when it only means "caught up with my fork".
        parts.append(C(url, DIM) + (C("  ⑂ fork", MAGENTA) if node.is_fork else ""))
    return parts


def _repo_tail(node: RepoNode, C) -> str:
    """The status columns of a repo row, joined for the tree view."""
    return "  ".join(_parts(node, C))


def _flat_row(node: RepoNode, C, path_width: int) -> str:
    """One row of the flat list: the path, then the state columns.

    Path and ↓↑ cell are padded, so the glyphs and both arrows line up
    across rows whatever the counts; what follows is ragged.
    """
    parts = _parts(node, C)
    row = pad(node.rel, path_width) + "  " + parts[0]
    if len(parts) > 1 and not node.error:
        row += "  " + pad(parts[1], _AB_WIDTH)
        parts = parts[1:]
    return (row + "".join("  " + p for p in parts[1:])).rstrip()


def _label(node: RepoNode, C) -> str:
    name = node.name
    if node.is_submodule:
        return C(name, CYAN) + C(" (submodule)", DIM)
    if node.is_symlink:
        s = C(name, MAGENTA) + C(" -> " + (node.symlink_target or ""), DIM)
        # A link that is the only route to its target is just a
        # symlink. One whose target is also listed under its real name
        # is an alias: it shows a second name for a repo that appears
        # elsewhere in the tree, and must not look like a second one.
        return s + (C(" (alias)", DIM) if node.is_alias else C(" (symlink)", DIM))
    return name


def _build_lines(
    root: RepoNode,
    C,
    tail,
    verbose: bool = False,
) -> tuple[list[str], dict[int, int], dict[int, str]]:
    """Build the tree lines.

    `tail(node)` renders the status columns for a repo node (the batch
    renderer passes `_repo_tail`; the live renderer passes a placeholder).
    Returns `(lines, repo_line, repo_base)`:
      * `lines` — the rendered strings, one per row;
      * `repo_line` — maps `id(node)` -> line index for every repo node;
      * `repo_base` — maps `id(node)` -> the `prefix+connector+name` part of
        that line, so a live renderer can swap just the status tail in place.
    """
    lines: list[str] = []
    repo_line: dict[int, int] = {}
    repo_base: dict[int, str] = {}

    # Root header — annotated too when the root is itself a repo, so the
    # head of the tree isn't a bare path with no status next to it.
    root_label = C(str(root.link_path or root.path), BOLD)
    header = root_label
    if root.is_repo:
        header += "  " + tail(root)
        repo_line[id(root)] = 0
        repo_base[id(root)] = root_label
    elif root.is_bare:
        header += "  " + C(_BARE_NOTE, DIM)
    lines.append(header)

    def render_node(node: RepoNode, prefix: str, is_last: bool) -> None:
        connector = "└── " if is_last else "├── "
        name = _label(node, C)

        if node.is_alias:
            # The target is listed under its real name elsewhere; this is a
            # second name for it, not a second repo to pull. No status
            # columns — there is nothing here to report.
            lines.append(f"{prefix}{connector}{name}")
        elif node.is_repo:
            base = f"{prefix}{connector}{name}"
            lines.append(base + "  " + tail(node))
            repo_line[id(node)] = len(lines) - 1
            repo_base[id(node)] = base
            if verbose:
                # -v: the incoming commits under the repo row, indented like
                # a child so they read as belonging to it.
                vp = prefix + ("    " if is_last else "│   ")
                for c in node.incoming:
                    lines.append(vp + C(c, DIM))
        elif node.is_bare:
            lines.append(f"{prefix}{connector}{name}/  {C(_BARE_NOTE, DIM)}")
        elif node.is_symlink:
            # A link to a plain dir: the label already carries the marker,
            # and a trailing / would land *after* it — "(symlink)/".
            lines.append(f"{prefix}{connector}{name}")
        else:
            # plain directory — show with trailing /, no status
            lines.append(f"{prefix}{connector}{C(name + '/', DIM)}")

        child_prefix = prefix + ("    " if is_last else "│   ")
        for i, child in enumerate(node.children):
            render_node(child, child_prefix, i == len(node.children) - 1)

    last = len(root.children) - 1
    for i, child in enumerate(root.children):
        render_node(child, "", i == last)

    return lines, repo_line, repo_base


def _flat_width(repos) -> int:
    """Visible width of the widest display path — the flat list's path column."""
    return max((visible_width(n.rel) for n in repos), default=0)


def _build_flat_lines(
    root: RepoNode,
    C,
    repos=None,
    verbose: bool = False,
    skeleton: bool = False,
) -> tuple[list[str], dict[int, int]]:
    """Build a flat list: one line per repo, no tree structure.

    `repos` overrides the default "all repos sorted by path" — the CLI
    passes a filtered or attention-sorted list for --behind / --attention.
    `skeleton` renders every status as a dim `…` — what the live renderer
    prints before the first status has arrived. Returns `(lines, repo_line)`.
    """
    lines: list[str] = []
    repo_line: dict[int, int] = {}
    if repos is None:
        repos = sorted(iter_repos(root), key=lambda n: n.rel)
    if not repos:
        return lines, repo_line
    path_width = _flat_width(repos)
    for n in repos:
        if skeleton:
            lines.append(pad(n.rel, path_width) + "  " + C("…", DIM))
            repo_line[id(n)] = len(lines) - 1
            continue
        # Actionable rows get the whole line (see state.line_color).
        line = _flat_row(n, C, path_width)
        color = line_color(n)
        if color:
            line = highlight_line(line, color)
        lines.append(line)
        repo_line[id(n)] = len(lines) - 1
        if verbose:
            # -v: incoming commits, aligned under the status column so they
            # visually belong to their repo row.
            indent = " " * (path_width + 2)
            for c in n.incoming:
                lines.append(indent + C(c, DIM))
    return lines, repo_line


def prune_tree(root: RepoNode, repos) -> RepoNode:
    """A copy of the tree holding only `repos` and the dirs leading to them.

    A repo that is merely on the way to one is drawn as a plain directory:
    it was filtered out, and may not even have been checked, so it must not
    carry a status.
    """
    keep = {id(n) for n in repos}

    def _copy(node: RepoNode) -> RepoNode | None:
        children = [c for c in map(_copy, node.children) if c is not None]
        if id(node) in keep:
            return replace(node, children=children)
        if children or node is root:
            return replace(node, children=children, is_repo=False, is_submodule=False)
        return None

    pruned = _copy(root)
    assert pruned is not None  # the root is always kept
    return pruned


def render(root: RepoNode, *, use_color: bool = True, verbose: bool = False) -> str:
    """Render the full tree as a string."""
    C = Colorizer(use_color)
    lines, _, _ = _build_lines(root, C, lambda n: _repo_tail(n, C),
                               verbose=verbose)
    return "\n".join(lines)


def render_flat(root: RepoNode, *, use_color: bool = True, repos=None,
                verbose: bool = False) -> str:
    """Render a flat list of repos (one line each), not the tree.

    `repos` overrides the default "all repos sorted by path" list.
    """
    C = Colorizer(use_color)
    lines, _ = _build_flat_lines(root, C, repos=repos, verbose=verbose)
    return "\n".join(lines)


def can_stream(root: RepoNode, *, flat: bool, summary: bool, stream=None) -> bool:
    """True when `LiveTree` can safely rewrite every row inside the viewport.

    ANSI cursor-up clamps at the top of the visible terminal viewport and
    cannot reach lines that scrolled off into scrollback. When the skeleton
    would be taller than the terminal, fall back to the batch path (stderr
    spinner + one clean print) instead of corrupting the top visible line.
    """
    stream = stream if stream is not None else sys.stdout
    try:
        if not stream.isatty():
            return False
    except (AttributeError, OSError):
        return False
    try:
        height = shutil.get_terminal_size().lines
    except (OSError, ValueError):
        height = 24
    if flat:
        rows = sum(1 for _ in iter_repos(root))
    else:
        def _count(n: RepoNode) -> int:
            return 1 + sum(_count(c) for c in n.children)
        rows = _count(root)
    if summary:
        rows += 1
    return 0 < rows < height


class LiveTree:
    """Streams the tree to a terminal.

    Prints the skeleton immediately — every repo line shows a dim `…` where
    its status will go — then rewrites each repo's line in place as its
    status becomes available. The final output is identical to `render()`,
    it just appears incrementally instead of all at once after a multi-second
    fetch.

    Only meaningful when the stream is a real terminal and the skeleton fits
    within the viewport height (see `can_stream()`). Off a TTY `update()` is
    a no-op so it is safe to construct anywhere.
    """

    def __init__(self, root: RepoNode, *, use_color: bool = True, stream=None,
                 flat: bool = False, summary: bool = False) -> None:
        self.stream = stream if stream is not None else sys.stdout
        self.use_color = use_color
        self._C = Colorizer(use_color)
        self._lock = threading.Lock()
        self._flat = flat
        self._root = root
        # Terminal width: every rendered line is clipped to this so nothing
        # wraps. A wrapped line is two rows, which breaks the cursor
        # arithmetic the in-place rewrite relies on.
        self._width = self._terminal_width()
        self._path_width = _flat_width(iter_repos(root)) if flat else 0

        if not self._is_tty():
            # Not a real terminal: there is no in-place cursor control, so
            # streaming is impossible. Print the skeleton once and leave
            # update() inert. The CLI checks can_stream() before choosing
            # LiveTree, so this path is defensive.
            self._active = False
        else:
            self._active = True
        self._summary = bool(summary and self._active)
        lines, repo_line, repo_base = self._skeleton()
        self.lines = [_clip_ansi(line, self._width) for line in lines]
        self.repo_line = repo_line
        self._base = repo_base
        self._total = len(repo_line)
        self._done = 0
        self._print_skeleton()
        # Every line ended in a newline, so the cursor now sits one row
        # below the skeleton — that row, not `len(lines)`, is what the
        # up-counts are measured from.
        self._cursor = len(self.lines)
        if self._summary:
            # The summary prints its own placeholder right away ("N repos…")
            # and updates live as statuses land — the eye has the answer's
            # shape from the first frame on.
            word = "repo" if self._total == 1 else "repos"
            self.stream.write(self._C(f"{self._total} {word}…", DIM) + "\n")
            self.stream.flush()
            self._cursor += 1

    def _skeleton(self):
        if self._flat:
            lines, repo_line = _build_flat_lines(self._root, self._C, skeleton=True)
            return lines, repo_line, {}
        return _build_lines(self._root, self._C, lambda n: self._C("…", DIM))

    def _is_tty(self) -> bool:
        try:
            return self.stream.isatty()
        except (AttributeError, OSError):
            return False

    def _terminal_width(self) -> int:
        """Columns of the terminal, or a sane default when unknown."""
        try:
            return shutil.get_terminal_size().columns
        except (OSError, ValueError):
            return 80

    def _print_skeleton(self) -> None:
        for line in self.lines:
            self.stream.write(line + "\n")
        self.stream.flush()

    def _row(self, node: RepoNode) -> str:
        if self._flat:
            text = _flat_row(node, self._C, self._path_width)
            # Same highlight rule as _build_flat_lines (see state.line_color).
            color = line_color(node)
            if color:
                text = highlight_line(text, color)
            return text
        return self._base[id(node)] + "  " + _repo_tail(node, self._C)

    def update(self, node: RepoNode) -> None:
        """Swap a repo's `…` placeholder for its real status, in place."""
        if not self._active:
            return
        i = self.repo_line.get(id(node))
        if i is None:
            return
        text = _clip_ansi(self._row(node), self._width)
        with self._lock:
            self._rewrite(i, text)
            if self._summary:
                self._done += 1
                word = "repo" if self._total == 1 else "repos"
                prog = self._C(f"{self._total} {word} — {self._done}/{self._total}…", DIM)
                self._rewrite(self._cursor - 1, _clip_ansi(prog, self._width))

    def finish(self, summary: str) -> None:
        """Replace the summary placeholder with the real line."""
        if not self._summary:
            return
        with self._lock:
            # The cursor is on the empty row below the placeholder.
            self.stream.write("\x1b[1A\r\x1b[2K"
                             + _clip_ansi(summary, self._width) + "\n")
            self.stream.flush()

    def _rewrite(self, i: int, text: str) -> None:
        """Rewrite line `i` in place, then restore the cursor."""
        up = self._cursor - i
        if up > 0:
            self.stream.write(f"\x1b[{up}A")
        self.stream.write("\r\x1b[2K" + text)
        if up > 0:
            self.stream.write(f"\x1b[{up}B")
        self.stream.write("\r")
        self.stream.flush()


def scan_notes(tree: RepoNode, C, max_depth: int) -> list[str]:
    """What a depth-limited walk did not look at, as report lines.

    A limit that hides a repo silently is the worst miss a puller can make:
    the user believes everything was checked. So the repos spotted right
    below the limit are named, with the flag that lifts the limit.
    """
    notes: list[str] = []
    if tree.missed:
        shown = ", ".join(tree.missed[:8])
        more = len(tree.missed) - 8
        notes.append(C(
            f"note: {len(tree.missed)} repo(s) lie deeper than --max-depth "
            f"{max_depth} and were not checked — rerun with "
            f"--max-depth {max_depth + 1}", YELLOW))
        notes.append(C("      " + shown + (f"  +{more} more" if more > 0 else ""), YELLOW))
    if tree.missed_deep:
        notes.append(C(
            f"note: {len(tree.missed_deep)} repo(s) are nested deeper than "
            f"pulli searches inside a repo ({_INNER_SEARCH_DEPTH} levels): "
            + ", ".join(tree.missed_deep), YELLOW))
    return notes

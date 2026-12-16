"""Discover git repositories under a root directory.

Rules (confirmed with the user):
  1. When we hit a `.git`, we record that dir as a repo AND keep recursing
      into it to find nested repos (a repo can live inside another repo, at
      any depth). The plain dirs on the way are not shown unless they lead
      to a repo — a repo's own src/ layout is not part of the tree.
  2. Symlinks are followed by default and marked clearly in the output.
      `--no-symlinks` turns following off.
  3. Submodules are shown as separate nodes.

Pruned dirs (node_modules, vendor/, …) are never expanded into plain dirs,
but they are *searched* for repos at every depth: a repo checked out under
`vendor/github.com/owner/repo` is a real repo with its own remote.

`--max-depth` bounds the walk. A limit that cuts something is never silent:
the root node carries what was not looked at (see `RepoNode.missed` and
`RepoNode.missed_deep`), so the report can say so.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator

#: Library default for how many directory levels are walked. The CLI has its
#: own, shallower default (`cli.DEFAULT_MAX_DEPTH`) — each is defined once.
DEFAULT_MAX_DEPTH = 50

#: How many directory levels are walked *inside* a repo or a pruned dir when
#: looking for nested checkouts. `vendor/github.com/owner/repo` is three.
#: Without this bound, `--max-depth 50` would crawl every source tree of
#: every repo to its bottom (~/code: 3.7s → 50s). `--max-depth` still
#: applies on top of it.
_INNER_SEARCH_DEPTH = 3


@dataclass
class RepoNode:
    """A node in the discovered tree.

    May be a git repo (is_repo=True), a plain directory (is_repo=False),
    or a submodule (is_submodule=True).

    Two paths are tracked, and they are not interchangeable:

    * `path` — where git commands must run and what gets reported. Always
      the *real* (symlink-resolved) path, so `pulli` never pulls the same
      working tree twice because it was reachable by two links.
    * `link_path` — the path as the user wrote it, i.e. what a human expects
      to see in the tree. Falls back to `path` when there is no symlink.
    """

    path: Path  # real path: use this for git commands
    name: str
    depth: int  # 0 = the root arg itself
    parent: "RepoNode | None" = None
    children: list["RepoNode"] = field(default_factory=list)
    is_symlink: bool = False
    symlink_target: str | None = None  # raw readlink target if is_symlink
    link_path: Path | None = None  # path as displayed (default: same as `path`)
    is_submodule: bool = False
    is_repo: bool = False  # True if this dir has a git work tree
    is_alias: bool = False  # symlink whose target is listed elsewhere
    is_bare: bool = False  # True for bare repos — nothing to pull there
    # ── only the root node carries these: what the walk did not look at ──
    # Display paths of repos sitting right below a limit — the first kind
    # is lifted by a higher --max-depth, the second is nested deeper than
    # the nested-checkout search goes (see _INNER_SEARCH_DEPTH).
    missed: list[str] = field(default_factory=list)
    missed_deep: list[str] = field(default_factory=list)
    # status fields filled in by status.py
    branch: str | None = None
    ahead: int | None = None
    behind: int | None = None
    dirty: bool | None = None
    dirty_files: list[str] = field(default_factory=list)  # paths from status --porcelain
    untracked_only: bool = False  # dirty, but only untracked files — safe to fast-forward
    upstream: str | None = None
    url: str = ""  # remote url (credentials never stored — scrubbed at render)
    is_fork: bool = False  # origin is a fork: another remote points at a repo of the same name (likely the upstream parent)
    operation: str | None = None  # "merge in progress", "rebase in progress", …
    fetch_failed: bool = False  # fetch did not succeed (offline / unreachable)
    fetch_reason: str | None = None  # why the fetch failed
    error: str | None = None
    # incoming commits (git log --oneline HEAD..upstream), filled in only
    # when the caller asked for -v — one git call per behind repo.
    incoming: list[str] = field(default_factory=list)

    def set_rel(self, root: Path) -> None:
        """Display path relative to `root`.

        Built from the *link* path, not the real one: when the walk starts
        at a resolved root, the real paths have no common suffix with the
        root the user typed, and every entry would print as an absolute
        path into the symlink target.

        The root itself gets "." rather than "" — `pulli pull .` printing
        `✗ .  unreachable` is a message about the repo, and a bare "" is
        not a name a human can act on.
        """
        base = self.link_path or self.path
        if base == root:
            self._rel = "."
            return
        try:
            self._rel = str(base.relative_to(root))
        except ValueError:
            self._rel = str(base)

    @property
    def rel(self) -> str:
        # Deliberately loud: a caller that forgets set_rels() used to get a
        # silently-wrong absolute path, which then leaked into the report
        # and into sort order. Failing here points at the actual mistake.
        try:
            return self._rel
        except AttributeError:
            raise RuntimeError(
                f"RepoNode.rel read before set_rels(): {self.path}"
            ) from None


@dataclass
class _Scan:
    """What the walk could not look at, collected while it runs
    (display paths)."""

    missed: set[Path] = field(default_factory=set)       # below --max-depth
    missed_deep: set[Path] = field(default_factory=set)  # below the nested search


def _readlink(p: Path) -> str | None:
    """The raw target of a symlink, for display. Never raises."""
    try:
        return os.readlink(p)
    except OSError:
        return None


def _is_git_dir(p: Path) -> bool:
    """A directory is a git repo if it has a .git entry (dir for normal
    repos, file for worktrees/submodules pointing elsewhere)."""
    try:
        return (p / ".git").exists()
    except OSError:
        return False


def _is_bare_repo(p: Path) -> bool:
    """True if `p` is itself a git dir (bare repo or `.git` directory).

    Bare repos have no working tree: there is nothing to pull, and running
    `git fetch` on one just writes objects nobody reads — so they are
    recorded but excluded from fetch/pull.
    """
    try:
        return p.is_dir() and _is_git_dir_inner(p)
    except OSError:
        return False


def _is_git_dir_inner(p: Path) -> bool:
    """Cheap structural test for a git directory (no subprocess)."""
    for required in ("HEAD", "objects", "refs"):
        if not (p / required).exists():
            return False
    try:
        head = (p / "HEAD").read_text(errors="replace").strip()
        if head.startswith("ref:"):
            return True
        # Detached HEAD in a bare repo stores a 40-char (SHA-1) or 64-char (SHA-256) hex oid.
        return len(head) in (40, 64) and all(c in "0123456789abcdefABCDEF" for c in head)
    except OSError:
        return False


# Directories whose *contents* are never shown as plain dirs in the tree.
# They are still searched for repos (rule: a checkout under vendor/ or
# node_modules/ is a real repo), but node_modules alone can hold thousands
# of dirs, and none of them belong in a repo overview.
_PRUNED_DIRS: frozenset[str] = frozenset({
    # JS/TS
    "node_modules", ".pnpm", ".parcel-cache", ".turbo", ".svelte-kit",
    ".next", ".nuxt", ".astro", ".remax", "dist", "build", "out",
    # Python
    ".venv", "venv", "env", "__pycache__", ".mypy_cache", ".ruff_cache",
    ".pytest_cache", ".tox", ".eggs",
    # Rust / Go
    "target", "pkg",
    # VCS / metadata
    ".git", ".hg", ".svn", ".pi", ".claude", ".idea", ".vscode",
    # misc
    ".cache", ".gradle", ".terraform", "coverage", ".nyc_output",
    # dependency trees that are enormous and never contain repos
    "vendor", "Pods", "DerivedData", "site-packages", ".direnv",
    ".bundle", ".yarn", ".cargo", ".rustup", "go", "obj", "bin",
})


def _is_pruned(name: str) -> bool:
    """True if `name` is a directory whose plain contents we never show."""
    if name in _PRUNED_DIRS:
        return True
    if name.endswith(".egg-info"):
        return True
    return False


def _read_submodule_paths(repo_root: Path) -> list[str]:
    """Parse .gitmodules and return the list of submodule `path` values
    that are actually checked out (have a .git file/dir)."""
    gm = repo_root / ".gitmodules"
    if not gm.is_file():
        return []
    out: list[str] = []
    cur_path: str | None = None
    try:
        for line in gm.read_text(encoding="utf-8", errors="replace").splitlines():
            s = line.strip()
            if s.startswith("[submodule"):
                if cur_path and (repo_root / cur_path / ".git").exists():
                    out.append(cur_path)
                cur_path = None
            elif "=" in s:
                key, val = s.split("=", 1)
                if key.strip() == "path":
                    val = val.strip()
                    if len(val) >= 2 and val[0] == val[-1] == '"':
                        val = val[1:-1]
                    cur_path = val
        if cur_path and (repo_root / cur_path / ".git").exists():
            out.append(cur_path)
    except OSError:
        pass
    return out


def _entries(directory: Path) -> list[os.DirEntry]:
    """Dir entries of `directory` except `.git`, case-insensitively sorted.

    scandir over listdir: `is_dir()` / `is_symlink()` come from the entry
    itself instead of one extra stat per entry — across the ~100k
    directories of a real code tree that is seconds.
    """
    try:
        with os.scandir(directory) as it:
            ents = [e for e in it if e.name != ".git"]
    except OSError:
        return []
    ents.sort(key=lambda e: e.name.lower())
    return ents


def _repos_below(directory: Path, display_dir: Path) -> list[Path]:
    """Repos that are direct children of a dir a limit cut off.

    One directory read and one stat per entry: the cheapest possible answer
    to "did the limit hide something?" without walking any further.
    """
    found: list[Path] = []
    for e in _entries(directory):
        try:
            # A link is the symlink pass's business (it has its own depth
            # budget) — and its target is usually listed under its real
            # name already, so it would be a false alarm here.
            if e.is_symlink() or not e.is_dir(follow_symlinks=False):
                continue
        except OSError:
            continue
        if _is_git_dir(Path(e.path)):
            found.append(display_dir / e.name)
    return found


def discover(
    root: Path,
    *,
    follow_symlinks: bool = True,
    max_depth: int = DEFAULT_MAX_DEPTH,
    link_root: Path | None = None,
) -> RepoNode | None:
    """Walk `root` and build a tree of RepoNodes.

    Returns the root RepoNode (which may or may not itself be a repo), or
    None if root doesn't exist / isn't a directory.

    `link_root` is the path as the user spelled it. The walk runs on the
    resolved `root` (symlink-safe), while display paths are built from
    `link_root`, so `pulli ~/link-to-code` reports `~/link-to-code/foo`
    instead of leaking the resolved target.
    """
    if not root.is_dir():
        return None

    try:
        root_is_repo = _is_git_dir(root)
    except OSError:
        root_is_repo = False

    display_base = link_root if link_root is not None else root

    root_node = RepoNode(
        path=root,
        link_path=display_base,
        name=display_base.name or str(display_base),
        depth=0,
        is_repo=root_is_repo,
        is_bare=(not root_is_repo) and _is_bare_repo(root),
    )
    root_node.set_rel(display_base)

    # Real paths we've already walked, so a directory is never expanded
    # twice. Seeded with the root.
    visited: set[Path] = {root}
    scan = _Scan()

    if root_is_repo:
        _add_submodules(root_node, root, display_base, 0, visited)

    # A root that is itself a repo gets the nested-checkout search, not a
    # full crawl of its source tree.
    root_cap = _INNER_SEARCH_DEPTH if root_is_repo else max_depth
    _walk(
        root,
        display_base,
        root_node,
        max_depth=max_depth,
        visited=visited,
        depth=1,
        scan=scan,
        limit=min(max_depth, root_cap),
        fixable=max_depth <= root_cap,
        inside_repo=root_is_repo,
    )
    if follow_symlinks:
        _walk_links(root_node, root, display_base, max_depth, visited, scan,
                    inside_repo=root_is_repo)
    root_node.missed = sorted(_display_rel(p, display_base) for p in scan.missed)
    root_node.missed_deep = sorted(_display_rel(p, display_base) for p in scan.missed_deep)
    return root_node


def _display_rel(path: Path, base: Path) -> str:
    """A display path relative to the display base (absolute if outside)."""
    try:
        return str(path.relative_to(base))
    except ValueError:
        return str(path)


def _link_child(
    node: RepoNode,
    link: Path,
    name: str,
    display: Path,
    visited: set[Path],
) -> RepoNode | None:
    """Record one symlink entry as a child of `node`. Shared by every
    pass of the link walk.

    A link whose target was already walked is an *alias*: the directory
    exists here, but its repo is the one already listed elsewhere. Show
    the link so the tree still reflects what is on disk, but not as a
    second pull target — `pull` must never fast-forward the same work
    tree twice. Returns None when the link is unusable (broken, not a
    dir, unreadable).
    """
    try:
        target = link.resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    if not target.is_dir():
        return None
    already = target in visited
    if not already:
        visited.add(target)
    try:
        is_repo = _is_git_dir(target)
    except OSError:
        return None
    is_bare = (not is_repo) and (name.endswith(".git") or target.name.endswith(".git")) and _is_bare_repo(target)
    child = RepoNode(
        path=target,
        link_path=display,
        name=name,
        depth=node.depth + 1,
        parent=node,
        is_symlink=True,
        symlink_target=_readlink(link),
        is_repo=is_repo and not already,
        is_alias=already,
        is_bare=is_bare and not already,
    )
    node.children.append(child)
    if is_repo and not already:
        _add_submodules(child, target, display, node.depth + 1, visited)
    return child


def _walk_links(
    node: RepoNode,
    real_dir: Path,
    display_dir: Path,
    max_depth: int,
    visited: set[Path],
    scan: _Scan,
    *,
    inside_repo: bool = False,
) -> None:
    """Second pass: expand symlinks in an already-walked tree.

    Symlinks are handled *after* the plain walk on purpose. During the walk
    a link can claim a path that a real directory would have reached
    moments later — `link -> ../real` sorts before `real`, so the link
    would win and the actual directory would disappear from the tree, which
    is backwards. Walking links last means a real directory always wins, and
    a link is only shown when nothing else reaches its target.

    This pass also descends into plain directories the first walk skipped
    looking for symlinks: a repo checked out *inside* another repo often
    keeps links to sibling repos in a dot-dir (`.links/`), and those links
    are the whole point of the layout.
    """
    # As in _walk: a node deeper than max_depth is not expanded. The link
    # pass must respect the same limit as the plain walk, or --max-depth
    # silently stops applying the moment a symlink is followed.
    if node.depth + 1 > max_depth:
        scan.missed.update(_repos_below(real_dir, display_dir))
        return

    for e in _entries(real_dir):
        name = e.name
        link = real_dir / name
        try:
            is_sym = e.is_symlink()
        except OSError:
            continue
        if not is_sym:
            try:
                is_dir = e.is_dir(follow_symlinks=False)
            except OSError:
                continue
            if is_dir and not _is_pruned(name):
                existing = next(
                    (c for c in node.children if c.path == link), None
                )
                if existing is not None and not existing.is_repo and not existing.is_bare and not inside_repo:
                    # A plain dir outside a repo already recorded by _walk:
                    # keep walking it for symlinks up to max_depth.
                    _walk_links(existing, link, display_dir / name,
                                max_depth, visited, scan, inside_repo=False)
                elif existing is None or not existing.is_bare:
                    # Inside a repo (or a plain dir the first walk didn't
                    # keep): check direct links and one level down (`.links/`)
                    # without crawling the repo's whole source tree.
                    dir_node = existing if existing is not None else RepoNode(
                        path=link,
                        link_path=display_dir / name,
                        name=name,
                        depth=node.depth + 1,
                        parent=node,
                    )
                    _walk_links_plain(dir_node, link, display_dir / name,
                                      max_depth, visited)
                    if existing is None and dir_node.children:
                        node.children.append(dir_node)
            continue

        child = _link_child(node, link, name, display_dir / name, visited)
        # Expand a fresh link target in place — aliases are listed under
        # their real name already, and bare repos have no working tree.
        if child is not None and not child.is_alias and not child.is_bare:
            _walk_links(child, child.path, display_dir / name,
                        max_depth, visited, scan,
                        inside_repo=inside_repo or child.is_repo)

    node.children.sort(key=lambda c: c.name.lower())


def _record_direct_links(
    node: RepoNode,
    real_dir: Path,
    display_dir: Path,
    visited: set[Path],
) -> None:
    """Each symlink directly inside `real_dir` becomes a child of `node`.

    Terminal: never descends into plain dirs and never expands link
    targets — those are `_walk_links_plain`'s and `_walk_links`' jobs.
    """
    for e in _entries(real_dir):
        try:
            if not e.is_symlink():
                continue
        except OSError:
            continue
        _link_child(node, real_dir / e.name, e.name, display_dir / e.name, visited)
    node.children.sort(key=lambda c: c.name.lower())


def _walk_links_plain(
    node: RepoNode,
    real_dir: Path,
    display_dir: Path,
    max_depth: int,
    visited: set[Path],
) -> None:
    """Look for links inside a plain dir the first walk never recorded.

    Records the dir's direct symlinks as children of `node` — and, one
    level deeper (depth permitting), the direct symlinks of its plain
    subdirs. That second level is the `.links/` layout *inside a repo*:
    those links are the whole point of the layout, and without the
    descent a repo found by the normal walk never showed them, while the
    same repo reached via a symlink did — the path you took decided
    what you saw.

    Still bounded: the descent never goes below that one extra level,
    and plain dirs become nodes only when they hold links, so the tree
    does not grow a directory per level of indirection.
    """
    _record_direct_links(node, real_dir, display_dir, visited)
    if node.depth + 2 > max_depth:
        return
    for e in _entries(real_dir):
        name = e.name
        d = real_dir / name
        try:
            if e.is_symlink() or not e.is_dir(follow_symlinks=False) or _is_pruned(name):
                continue
        except OSError:
            continue
        existing_sub = next((c for c in node.children if c.path == d), None)
        sub = existing_sub if existing_sub is not None else RepoNode(
            path=d,
            link_path=display_dir / name,
            name=name,
            depth=node.depth + 1,
            parent=node,
        )
        _record_direct_links(sub, d, display_dir / name, visited)
        if existing_sub is None and sub.children:
            node.children.append(sub)


def _add_submodules(
    parent: RepoNode,
    repo_root: Path,
    display: Path,
    depth: int,
    visited: set[Path],
) -> None:
    """Attach each checked-out submodule to `parent` as its own node."""
    for sm_rel in _read_submodule_paths(repo_root):
        sm_dir = repo_root / sm_rel
        if not sm_dir.is_dir():
            continue
        try:
            visited.add(sm_dir.resolve())
        except (OSError, RuntimeError):
            pass
        parent.children.append(
            RepoNode(
                path=sm_dir,
                link_path=display / sm_rel,
                name=Path(sm_rel).name,
                depth=depth + 1,
                parent=parent,
                is_submodule=True,
                is_repo=True,
            )
        )


def _walk(
    current_dir: Path,
    display_dir: Path,
    current_node: RepoNode,
    *,
    max_depth: int,
    visited: set[Path],
    depth: int,
    scan: _Scan,
    limit: int,
    fixable: bool,
    inside_repo: bool = False,
    repos_only: bool = False,
) -> None:
    """Recurse into current_dir.

    - Outside any repo: every directory becomes a RepoNode so the tree
      structure is preserved for display/selection.
    - Inside a repo (or inside a pruned dir, `repos_only`): only repos and
      submodules become nodes. Plain directories are still *walked through*
      — a repo can sit at `outer/tools/inner` — but a plain dir is kept as
      a node only when something was found below it, so the tree does not
      grow a repo's internal src/ layout.

    `depth` is threaded explicitly: it is the depth of the children this
    frame examines (a submodule node is *displayed* as a child of its
    parent repo but sits one level deeper on disk, so deriving it from the
    display parent inflated it and made `--max-depth` cut walks short).

    `limit` is the effective depth limit of this subtree: `max_depth`, or
    the nested-checkout search bound, whichever is lower. `fixable` says
    whether a higher `--max-depth` would lift it.
    """
    if depth > limit:
        # The limit cut this dir off. Say what it hid instead of staying
        # silent: a repo the user *thinks* was checked is the worst miss.
        below = scan.missed if fixable else scan.missed_deep
        below.update(_repos_below(current_dir, display_dir))
        return

    for e in _entries(current_dir):
        name = e.name
        path = current_dir / name  # real path (parent is already real)
        display = display_dir / name  # what the user sees

        try:
            if e.is_symlink():
                continue  # symlinks are handled in the second pass
            if not e.is_dir(follow_symlinks=False):
                continue
        except OSError:
            continue

        # Mark every directory we *descend into* as seen — and only those —
        # so no directory is ever expanded twice: `pulli pull` must not
        # fast-forward the same work tree from two entries.
        if path in visited:
            continue
        visited.add(path)

        try:
            is_repo = _is_git_dir(path)
        except OSError:
            continue

        if is_repo:
            child = RepoNode(
                path=path,
                link_path=display,
                name=name,
                depth=depth,
                parent=current_node,
                is_repo=True,
            )
            current_node.children.append(child)

            # 3. Submodules: each checked-out submodule is a child node.
            _add_submodules(child, path, display, depth, visited)

            # 1. Recurse INTO this repo for nested checkouts — bounded by
            #    the nested search depth, never the repo's whole tree.
            cap = depth + _INNER_SEARCH_DEPTH
            _walk(path, display, child, max_depth=max_depth, visited=visited,
                  depth=depth + 1, scan=scan, limit=min(max_depth, cap),
                  fixable=max_depth <= cap, inside_repo=True)
            continue

        pruned = _is_pruned(name)
        # A `x.git` directory that is itself a git dir has no work tree.
        is_bare = name.endswith(".git") and _is_bare_repo(path)

        # Whether this dir is shown even when nothing was found below it:
        # top-level dirs and pruned dirs (so a vendored tree stays visible),
        # never a plain dir inside a repo or inside a pruned dir.
        show_always = not repos_only and (pruned or not inside_repo)
        child = RepoNode(
            path=path,
            link_path=display,
            name=name,
            depth=depth,
            parent=current_node,
            is_repo=False,
            is_bare=is_bare,
        )
        if show_always or is_bare:
            current_node.children.append(child)
        if is_bare:
            # A bare repo's interior (objects/, refs/) is noise; there is
            # no working tree to show or pull.
            continue
        if pruned:
            # A pruned dir is searched for checkouts only — bounded like a
            # repo, since its interior is not part of the tree either.
            cap = depth + _INNER_SEARCH_DEPTH
            sub_limit, sub_fixable = min(max_depth, cap), max_depth <= cap
        else:
            sub_limit, sub_fixable = limit, fixable
        _walk(path, display, child, max_depth=max_depth, visited=visited,
              depth=depth + 1, scan=scan, limit=sub_limit,
              fixable=sub_fixable, inside_repo=inside_repo,
              repos_only=repos_only or pruned)
        if not show_always and child.children:
            current_node.children.append(child)

    if inside_repo or repos_only:
        # Submodules were attached first (they belong to the repo itself);
        # keep them ahead of what the walk found, and the found in name
        # order — a dir kept after its recursion ran must not jump the queue.
        subs = [c for c in current_node.children if c.is_submodule]
        rest = sorted((c for c in current_node.children if not c.is_submodule),
                      key=lambda c: c.name.lower())
        current_node.children[:] = subs + rest


def set_rels(root: RepoNode, *, base: Path | None = None) -> None:
    """Fix up the .rel display paths for every node relative to `base`.

    `base` defaults to the root's *display* path (`link_path`) — the path
    the user typed, not the resolved one it was walked as. Relative to the
    resolved path, a root that contains a symlink (`/tmp` on macOS,
    `~/Projects -> …`) would print every repo as an absolute path.
    """

    def _fix(n: RepoNode) -> None:
        n.set_rel(base if base is not None else (root.link_path or root.path))
        for c in n.children:
            _fix(c)

    _fix(root)


def iter_repos(root: RepoNode, *, include_bare: bool = False) -> Iterator[RepoNode]:
    """Yield every RepoNode that is a pullable git work tree.

    Bare repos (`repo.git/`) are excluded by default: they have no working
    tree, so there is nothing to pull. Plain dirs are never yielded.
    """
    def _walk_node(n: RepoNode) -> Iterator[RepoNode]:
        if n.is_repo and (include_bare or not n.is_bare):
            yield n
        for c in n.children:
            yield from _walk_node(c)

    yield from _walk_node(root)

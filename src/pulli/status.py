"""Collect git status for each discovered repo.

Three git processes per repo, each answering one question:

  1. `git status --porcelain=v2 --branch` — branch, upstream, ahead/behind
     and every dirty path, from **one** atomic answer,
  2. `git remote -v` — every remote's url (display, fork marker),
  3. `git rev-parse --absolute-git-dir` — where the in-progress markers
     (MERGE_HEAD, rebase-*, …) live; they are then checked with `exists()`.

The single most important correctness rule in this module: **behind/ahead
must come from one process.** An earlier version ran two `rev-list` calls
(back, then ahead); if the remote moved in between, the two halves described
different worlds. `--porcelain=v2 --branch` prints `# branch.ab +A -B` next
to the dirt it reports, so the numbers, the branch and the dirty files always
describe the same moment.
"""
from __future__ import annotations

import os
import subprocess
import sys
import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlparse

from .discovery import RepoNode, iter_repos
from .spinner import Spinner

# ── shared git plumbing ──────────────────────────────────────────────────

#: Fetch exit codes that only mean "the network/remote was unavailable".
#: Anything else (bad config, broken objects, permission denied) is a real
#: failure and should be surfaced.
_OFFLINE_FETCH_CODES = frozenset({
    5,   # couldn't read Username / auth prompt failed
    7,   # couldn't connect
    17,  # remote end hung up unexpectedly
    23,  # write error
    28,  # operation timed out
    35,  # SSL connect error
    56,  # connection reset by peer
    58,  # could not read from remote repository
    65,  # no match for destination
    68,  # ssh: could not resolve hostname
    69,  # ssh: no route to host
    110,  # connection timed out
    111,  # connection refused
})

#: In-progress operations, in the order git's own status checks them. Each
#: is a file or directory directly inside the git dir.
_OPERATIONS: tuple[tuple[str, str], ...] = (
    ("MERGE_HEAD", "merge in progress"),
    ("rebase-merge", "rebase in progress"),
    ("rebase-apply", "rebase in progress"),
    ("rebase-merge-interactive", "rebase in progress"),
    ("BISECT_LOG", "bisect in progress"),
    ("CHERRY_PICK_HEAD", "cherry-pick in progress"),
    ("REVERT_HEAD", "revert in progress"),
)

_env_lock = threading.Lock()
_env_cache: dict[str, str] | None = None


def git_env() -> dict[str, str]:
    """A process-wide git environment that never blocks on prompts.

    Built once and cached: the subprocess API is global state, so mutating
    os.environ per-call would race across the fetch threads. Read-only
    checkouts must not abort because a remote is unreachable.
    """
    global _env_cache
    with _env_lock:
        if _env_cache is None:
            env = dict(os.environ)
            # Non-interactive: never block a fetch on a credential prompt.
            env["GIT_TERMINAL_PROMPT"] = "0"
            env["GIT_ASKPASS"] = env.get("GIT_ASKPASS", "echo")
            env["SSH_ASKPASS"] = env.get("SSH_ASKPASS", "echo")
            # `git status` refreshes the index when it may — an *optional*
            # lock. Another session committing in the same repo then hits
            # "Unable to create index.lock". pulli only reads, so it never
            # takes that lock; the merge that pulls still takes its real one.
            env.setdefault("GIT_OPTIONAL_LOCKS", "0")
            # Deliberately NOT setting GIT_SSH_COMMAND: the env var beats a
            # repo's `core.sshCommand` in git's precedence, so forcing one
            # here silently broke every repo that authenticates through it
            # (e.g. `ssh -i ~/.ssh/key -o IdentitiesOnly=yes`) — the fetch
            # then failed publickey auth and was reported "unreachable".
            # Hangs are already bounded by the subprocess timeout above, and
            # a passphrase prompt off-TTY goes through SSH_ASKPASS (echo →
            # empty → fast failure) instead of blocking.
            # Deterministic, locale-independent parsing of git output.
            env.setdefault("LC_ALL", "C")
            _env_cache = env
        return _env_cache


def run_git(
    repo: Path,
    *args: str,
    timeout: float = 30,
    env: dict[str, str] | None = None,
) -> tuple[int, str, str]:
    """Run a git command in `repo`, return (returncode, stdout, stderr)."""
    try:
        r = subprocess.run(
            ["git", *args],
            cwd=str(repo),
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env if env is not None else git_env(),
        )
        return r.returncode, r.stdout.strip(), r.stderr.strip()
    except subprocess.TimeoutExpired:
        return 128, "", f"git timed out after {timeout:g}s"
    except FileNotFoundError:
        return 127, "", "git executable not found"
    except OSError as e:  # e.g. cwd vanished between discovery and now
        return 128, "", str(e)


def _git_one(repo: Path, *args: str, env: dict[str, str] | None = None) -> str:
    """Run git, return stdout (stripped) or '' on failure."""
    rc, out, _ = run_git(repo, *args, env=env)
    return out if rc == 0 else ""


# ── remotes ──────────────────────────────────────────────────────────────


def _remotes(repo: Path, env: dict[str, str] | None = None) -> dict[str, str]:
    """name -> fetch url of every configured remote, in git's own order.

    One `git remote -v` for all of them. A remote with only a pushurl has
    no fetch line and is left out, exactly like `remote get-url` fails on
    it.
    """
    remotes: dict[str, str] = {}
    for line in _git_one(repo, "remote", "-v", env=env).splitlines():
        name, sep, rest = line.partition("\t")
        url = rest.strip()
        if not sep or not name or not url.endswith("(fetch)"):
            continue
        remotes.setdefault(name, url[: -len("(fetch)")].rstrip())
    return remotes


def _remote_url(remotes: dict[str, str]) -> str:
    """URL of the preferred remote, or '' when there is none.

    `origin` when it exists; otherwise the first configured remote, so a
    fresh `git init` with a differently named remote is still informative.
    """
    return remotes.get("origin") or next(iter(remotes.values()), "")


def _is_fork(remotes: dict[str, str]) -> bool:
    """True when the repo looks like a fork.

    Two signals, either one is enough:
      1. a remote named `upstream` — the documented GitHub convention for
         "the repo I forked from";
      2. remotes pointing at the same repo *name* under different *owners*
         (`devskale/rodney` + `simonw/rodney`), compared case-insensitively.

    Name comparison alone misses forks whose copy was renamed
    (`devskale/handyST` forked from `cjpais/Handy`) — hence signal 1.
    """
    if len(remotes) < 2:
        return False
    if "upstream" in remotes:
        return True
    owners: set[str] = set()
    names: set[str] = set()
    for url in remotes.values():
        owner, rname = _owner_repo(url)
        if rname:
            owners.add(owner.lower())
            names.add(rname.lower())
    # same repo name under more than one owner = a fork and its parent
    return len(names) == 1 and len(owners) >= 2


def _owner_repo(url: str) -> tuple[str, str]:
    """(owner, repo) from a remote url; ('', '') when unparseable.

    `git@h:owner/repo.git` and `https://h/owner/repo` -> ('owner', 'repo').
    """
    if not url:
        return "", ""
    if "://" in url:
        path = urlparse(url).path
    elif ":" in url:  # scp-like git@host:owner/repo
        path = url.split(":", 1)[1]
    else:
        path = url
    parts = [p for p in path.split("/") if p]
    if len(parts) < 2:
        return "", ""
    repo = parts[-1]
    if repo.endswith(".git"):
        repo = repo[: -len(".git")]
    return parts[-2], repo


# ── fetch ────────────────────────────────────────────────────────────────


def _classify_fetch(rc: int, err: str) -> str | None:
    """Return None if the fetch genuinely succeeded, else a short reason."""
    if rc == 0:
        return None
    if rc == 128:
        low = err.lower()
        # pulli killed the fetch (subprocess timeout) — the remote may be
        # perfectly healthy, just slow (a big pack on a slow link). This
        # must not be labeled "unreachable": the reader would look for a
        # network problem that doesn't exist (2026-11: kilocode, 810 commits
        # / 157 MB pack, fetch killed at 8s, reported unreachable).
        if low.startswith("git timed out after"):
            return "fetch timed out"
        # A hung/failed remote is *not* a repo problem — the tree can still be
        # built from local refs, and pulli stays useful offline.
        if any(s in low for s in ("timed out", "timeout", "could not resolve",
                                  "connection", "network", "unreachable",
                                  "no route to host", "couldn't read",
                                  "could not read username",
                                  "terminal prompts disabled",
                                  "authentication", "permission denied (publickey)",
                                  "could not read from remote", "early eof",
                                  "the remote end hung up", "unable to access")):
            return "unreachable"
        if "not a git repository" in low or "does not appear" in low:
            return "not a git repository"
        return err.splitlines()[0] if err else "fetch failed"
    if rc in _OFFLINE_FETCH_CODES:
        return "unreachable"
    return err.splitlines()[0] if err else f"fetch failed (exit {rc})"


def _common_git_dir(repo: Path) -> Path:
    """The git dir that holds `repo`'s refs — shared by linked worktrees.

    Plain file reads, no subprocess: a linked worktree's `.git` file names
    its private git dir, whose `commondir` file names the shared one.
    """
    dot_git = repo / ".git"
    try:
        if dot_git.is_dir():
            return dot_git.resolve()
        text = dot_git.read_text(encoding="utf-8", errors="surrogateescape")
        git_dir = repo / text.removeprefix("gitdir:").strip()
        common = git_dir / "commondir"
        if common.is_file():
            git_dir /= common.read_text(encoding="utf-8", errors="surrogateescape").strip()
        return git_dir.resolve()
    except (OSError, RuntimeError, ValueError):
        return dot_git


class _Fetcher:
    """Fetch repos, once per set of worktrees sharing a git dir and remote.

    Linked worktrees share their tracking refs. Fetching them in parallel
    makes the processes race for the same ref locks, and the losers fail
    with "cannot lock ref" — reported as offline on a healthy remote. So a
    shared git dir is fetched by one thread at a time, and the others reuse
    its result.
    """

    def __init__(self, nodes: list[RepoNode], *, timeout: float, env: dict[str, str]) -> None:
        self._timeout = timeout
        self._env = env
        self._dirs = {id(n): _common_git_dir(n.path) for n in nodes}
        self._shared = Counter(self._dirs.values())
        self._locks = {d: threading.Lock() for d in self._shared}
        self._results: dict[tuple[Path, str], str | None] = {}

    def fetch(self, node: RepoNode) -> str | None:
        """None on success, else the short reason (see `_classify_fetch`)."""
        common = self._dirs[id(node)]
        if self._shared[common] == 1:
            return self._run(node)
        # Worktrees may track different remotes; `git fetch` picks the
        # current branch's, so only the same remote is the same fetch.
        branch = _git_one(node.path, "symbolic-ref", "-q", "--short", "HEAD", env=self._env)
        remote = _git_one(node.path, "config", "--get", f"branch.{branch}.remote",
                          env=self._env) if branch else ""
        key = (common, remote or "origin")
        with self._locks[common]:
            if key not in self._results:
                self._results[key] = self._run(node)
            return self._results[key]

    def _run(self, node: RepoNode) -> str | None:
        rc, _, err = run_git(node.path, "fetch", "--quiet", "--prune",
                             timeout=self._timeout, env=self._env)
        return _classify_fetch(rc, err)


def fetch_all(
    nodes: list[RepoNode],
    *,
    timeout: float = 10.0,
    quiet: bool = False,
    workers: int = 8,
    use_color: bool = True,
) -> list[RepoNode]:
    """Fetch every repo so ahead/behind reflects the remote, not the last
    local fetch.

    Fetches run in a bounded thread pool and each one is bounded by
    `timeout`. Returns the list of repos whose fetch failed; `node.error` is
    left alone, so callers can tell "offline" (harmless) from "broken repo"
    (worth reporting).

    When stderr is a TTY, a spinner animates on stderr with live progress
    ("Fetching remotes… 3/8"), so a multi-second fetch never looks frozen.
    Off a TTY it is a no-op, so piped/captured output stays byte-clean.
    """
    if not nodes:
        return []

    candidates = [n for n in nodes if not n.error]
    failed: list[RepoNode] = []
    lock = threading.Lock()
    fetcher = _Fetcher(candidates, timeout=timeout, env=git_env())

    spinner = Spinner(f"Fetching remotes… 0/{len(candidates)}", use_color=use_color)
    done = 0

    def _do(node: RepoNode) -> None:
        nonlocal done
        reason = fetcher.fetch(node)
        if reason is not None:
            if not quiet:
                print(f"  fetch failed: {node.rel} — {reason}", file=sys.stderr)
            with lock:
                # An unreachable remote is expected (offline, VPN, credentials)
                # and is NOT a broken repo. Recording it as `error` would make
                # pulli report a perfectly healthy repo as broken and exit
                # non-zero, which is exactly wrong on a train.
                node.fetch_failed = True
                node.fetch_reason = reason
                failed.append(node)
        with lock:
            done += 1
            spinner.update(f"Fetching remotes… {done}/{len(candidates)}")

    spinner.start()
    try:
        n_workers = max(1, min(workers, len(candidates)))
        with ThreadPoolExecutor(max_workers=n_workers) as pool:
            # pool.map re-raises; _do never raises (git failures are captured
            # as return codes), so consume the iterator to completion.
            for _ in pool.map(_do, candidates):
                pass
    finally:
        spinner.stop()
    return failed


# ── streaming status ────────────────────────────────────────────────────


def fetch_and_status(
    nodes: list[RepoNode],
    *,
    timeout: float = 10.0,
    quiet: bool = False,
    workers: int = 8,
    use_color: bool = True,
    fetch: bool = True,
    on_done=None,
) -> list[RepoNode]:
    """Fetch + collect status for every repo, streaming results as they land.

    Each repo is processed by its own worker: fetch (unless `fetch=False`),
    then collect status, then `on_done(node)` is called so a live renderer
    can show the repo's line the moment it is ready — instead of waiting for
    the slowest remote and printing everything at once.

    Returns the list of repos whose fetch failed (unreachable / offline),
    the same contract as `fetch_all`. `on_done` is called from worker
    threads, so it must be thread-safe (the `LiveTree` locks internally).
    """
    if not nodes:
        return []

    candidates = [n for n in nodes if not n.error]
    failed: list[RepoNode] = []
    lock = threading.Lock()
    fetcher = _Fetcher(candidates if fetch else [], timeout=timeout, env=git_env())

    def _do(node: RepoNode) -> None:
        if fetch:
            reason = fetcher.fetch(node)
            if reason is not None:
                if not quiet:
                    print(f"  fetch failed: {node.rel} — {reason}", file=sys.stderr)
                with lock:
                    node.fetch_failed = True
                    node.fetch_reason = reason
                    failed.append(node)
        _collect_one(node)
        if on_done is not None:
            on_done(node)

    n_workers = max(1, min(workers, len(candidates)))
    with ThreadPoolExecutor(max_workers=n_workers) as pool:
        for _ in pool.map(_do, candidates):
            pass
    return failed


# ── incoming commits (-v) ───────────────────────────────────────────

_LOG_TIMEOUT = 30


def incoming_commits(repo: Path, upstream: str) -> list[str]:
    """`git log --oneline HEAD..upstream` — the commits a pull would bring
    in. Must run *before* any pull: after a fast-forward the range is
    empty. Returns [] on any git failure (stale refs, no upstream object).
    """
    rc, out, _ = run_git(repo, "log", "--oneline", f"HEAD..{upstream}",
                         timeout=_LOG_TIMEOUT)
    if rc != 0:
        return []
    return [line for line in out.splitlines() if line.strip()]


def collect_incoming(nodes: list[RepoNode], workers: int = 8) -> None:
    """Fill node.incoming for every repo that is behind its upstream.

    Only repos with something incoming are asked — verbose is an extra git
    call per *interesting* repo, not per repo in the tree.
    """
    targets = [
        n for n in nodes
        if n.upstream and (n.behind or 0) > 0 and not n.error
    ]
    if not targets:
        return

    def _do(n: RepoNode) -> None:
        assert n.upstream is not None
        n.incoming = incoming_commits(n.path, n.upstream)

    if len(targets) == 1 or workers <= 1:
        for n in targets:
            _do(n)
        return
    n_workers = max(1, min(workers, len(targets)))
    with ThreadPoolExecutor(max_workers=n_workers) as pool:
        for _ in pool.map(_do, targets):
            pass


# ── status collection ────────────────────────────────────────────────────


def collect_status(root: RepoNode, workers: int = 8) -> None:
    """Fill in branch/ahead/behind/dirty/upstream/error on every repo below
    `root` (and on `root` itself if it is one).

    Repos are inspected concurrently: the work is a few small git
    calls per repo, so it is entirely I/O- and process-bound, and doing it
    sequentially made a 50-repo tree visibly sluggish. Each repo writes only
    to its own node, so no locking is needed.
    """
    nodes = list(iter_repos(root))
    if not nodes:
        return
    if len(nodes) == 1 or workers <= 1:
        for n in nodes:
            _collect_one(n)
        return
    n_workers = max(1, min(workers, len(nodes)))
    with ThreadPoolExecutor(max_workers=n_workers) as pool:
        for _ in pool.map(_collect_one, nodes):
            pass


def _short_reason(err: str) -> str:
    """First meaningful line of a git error, for a status line."""
    for line in (err or "").splitlines():
        s = line.strip()
        if s and not s.lower().startswith("hint:"):
            return s
    return ""


def _collect_one(node: RepoNode) -> None:
    """Inspect one repo and fill in its status fields."""
    # The sanitized git env is passed per subprocess: mutating os.environ
    # from the thread pool would race across threads.
    _collect_one_locked(node, node.path, env=git_env())


def _collect_one_locked(node: RepoNode, repo: Path, env: dict[str, str]) -> None:
    """Inspect one repo: three git calls, then plain `exists()` checks."""
    # One process answers branch, upstream, ahead/behind and the dirty
    # paths, so they can never describe different moments. `--untracked-
    # files=normal` pins the default: a user's `status.showUntrackedFiles`
    # must not decide whether untracked-only content is reported.
    rc, out, err = run_git(
        repo, "status", "--porcelain=v2", "--branch",
        "--untracked-files=normal", env=env,
    )
    if rc != 0:
        node.error = _short_reason(err) or "not a git work tree"
        return

    st = _parse_status(out)

    remotes = _remotes(repo, env)
    node.url = _remote_url(remotes)
    node.is_fork = _is_fork(remotes)

    # Branch / ref name. A detached HEAD has no name — show the short sha.
    # (`(unknown)` is a never-committed submodule: HEAD points nowhere.)
    if st["head"] and not st["head"].startswith("("):
        node.branch = st["head"]
    elif st["oid"] and st["oid"] != "(initial)":
        node.branch = f"({st['oid'][:7]})"
    else:
        node.branch = "(detached)"

    # Upstream tracking ref, e.g. origin/main. It is only *comparable* when
    # the tracking ref exists locally; one that was pruned away has an
    # upstream configured but nothing to count against.
    node.upstream = st["upstream"]
    node.behind, node.ahead = st["behind"], st["ahead"]
    if node.upstream and node.behind is None:
        counts = _git_one(repo, "rev-list", "--left-right", "--count",
                          f"{node.upstream}...HEAD", env=env)
        parts = counts.split()
        if len(parts) == 2:
            try:
                # "<behind>\t<ahead>" for A=upstream, B=HEAD.
                node.behind, node.ahead = int(parts[0]), int(parts[1])
            except ValueError:
                pass
        if node.behind is None:
            node.upstream = None

    # Dirty paths: tracked changes first, then untracked — the order git
    # prints them.
    node.dirty_files = st["tracked"] + st["untracked"]
    node.dirty = bool(node.dirty_files)
    # Untracked-only dirty is safe to fast-forward: git refuses a pull only
    # when a tracked file would be overwritten.
    node.untracked_only = node.dirty and not st["tracked"]

    # In-progress merge/rebase/bisect: pulling is at best rude, at worst
    # corrupting. The markers are files in the git dir — one call finds it.
    gitdir = _git_one(repo, "rev-parse", "--absolute-git-dir", env=env)
    if gitdir:
        for marker, label in _OPERATIONS:
            if (Path(gitdir) / marker).exists():
                node.operation = label
                break


def _parse_status(out: str) -> dict:
    """The porcelain-v2 `--branch` output, as a dict.

    Header lines (`# branch.*`) carry the ref state; `1`/`2`/`u` entries are
    tracked changes (staged, unstaged, unmerged), `?` entries untracked.
    """
    st: dict = {"head": None, "oid": None, "upstream": None,
                "ahead": None, "behind": None, "tracked": [], "untracked": []}
    for line in out.splitlines():
        if not line:
            continue
        kind = line[0]
        if kind != "#":
            if kind in "12u":
                st["tracked"].append(_entry_path(line))
            elif kind == "?":
                st["untracked"].append(_unquote(line[2:]))
        elif line.startswith("# branch.head "):
            st["head"] = line[len("# branch.head "):].strip()
        elif line.startswith("# branch.oid "):
            st["oid"] = line[len("# branch.oid "):].strip()
        elif line.startswith("# branch.upstream "):
            st["upstream"] = line[len("# branch.upstream "):].strip()
        elif line.startswith("# branch.ab "):
            # "# branch.ab +<ahead> -<behind>"
            try:
                ahead, behind = line.split()[2:4]
                st["ahead"], st["behind"] = int(ahead), -int(behind)
            except ValueError:
                pass
    return st


def _entry_path(line: str) -> str:
    """Path from a porcelain-v2 entry line.

        1 <XY> <sub> <mH> <mI> <mW> <hH> <hI> <path>
        2 <XY> <sub> <mH> <mI> <mW> <hH> <hI> <X><score> <path>\t<origPath>
        u <XY> <sub> <m1> <m2> <m3> <mW> <h1> <h2> <h3> <path>

    A rename reports its *new* name first — what is on disk now.
    """
    kind = line[0]
    path = line.split(" ", 9 if kind == "2" else 8 if kind == "1" else 10)[-1]
    if kind == "2":
        path = path.partition("\t")[0]
    return _unquote(path)


_C_ESCAPES = {
    "a": b"\a",
    "b": b"\b",
    "f": b"\f",
    "n": b"\n",
    "r": b"\r",
    "t": b"\t",
    "v": b"\v",
    '"': b'"',
    "\\": b"\\",
}


def _unquote(s: str) -> str:
    """Decode git's C-style quoting (`"a b\\t.txt"`, `"caf\\303\\251.txt"`)."""
    if len(s) < 2 or not s.startswith('"') or not s.endswith('"'):
        return s
    body = s[1:-1]
    buf = bytearray()
    i = 0
    n = len(body)
    while i < n:
        c = body[i]
        if c == "\\" and i + 1 < n:
            nxt = body[i + 1]
            if (
                i + 3 < n
                and "0" <= nxt <= "3"
                and "0" <= body[i + 2] <= "7"
                and "0" <= body[i + 3] <= "7"
            ):
                buf.append(int(body[i + 1 : i + 4], 8))
                i += 4
            elif nxt in _C_ESCAPES:
                buf.extend(_C_ESCAPES[nxt])
                i += 2
            else:
                buf.extend(nxt.encode("utf-8"))
                i += 2
        else:
            buf.extend(c.encode("utf-8"))
            i += 1
    return buf.decode("utf-8", errors="replace")

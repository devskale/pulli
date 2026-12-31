"""Tests for pulli.

The interesting behaviour of pulli is *what it decides to do with a repo*,
so most of these build real git repositories in a temp dir and assert on
the decision — not on the formatting. Formatting is checked by a few
snapshot-ish assertions at the end.

Run with:  uv run pytest        (or: python -m pytest)
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from pulli import cli  # noqa: E402
from pulli.discovery import discover, iter_repos, set_rels  # noqa: E402
from pulli.pull import _first_meaningful_line, pull  # noqa: E402
from pulli.state import classify  # noqa: E402
from pulli.status import collect_status, fetch_all  # noqa: E402
from pulli.tree import _shorten_url, render, render_flat  # noqa: E402


# ── fixtures ─────────────────────────────────────────────────────────────


def _git(path: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=str(path), capture_output=True, text=True, check=True
    ).stdout.strip()


@pytest.fixture(autouse=True)
def _isolated_git_config(tmp_path_factory, monkeypatch):
    """A private global git config & pulli config so tests never touch the
    user's files or depend on machine-level defaults."""
    cfg = tmp_path_factory.mktemp("gitcfg") / "gitconfig"
    cfg.write_text(
        "[user]\n\tname=t\n\temail=t@example.com\n"
        "[init]\n\tdefaultBranch=main\n"
        "[advice]\n\tdetachedHead=false\n"
    )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(cfg))
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", "/dev/null")
    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "0")
    monkeypatch.setenv("PULLI_CONFIG", str(tmp_path_factory.mktemp("pullicfg") / "config.toml"))
    monkeypatch.setenv("PULLI_NO_LOCAL_CONFIG", "1")
    for var in (
        "PULLI_ROOT",
        "PULLI_CLONES_DIR",
        "PULLI_LINKS_DIR",
        "PULLI_CLONE_PROTOCOL",
        "PULLI_MAX_DEPTH",
        "PULLI_TIMEOUT",
        "PULLI_WORKERS",
        "PULLI_FOLLOW_SYMLINKS",
    ):
        monkeypatch.delenv(var, raising=False)


class Lab:
    """A directory of real git repos in every state pulli must reason about."""

    def __init__(self, root: Path):
        self.root = root
        self.upstream = root / "upstream"
        self.bare = root / "origin.git"
        self.upstream.mkdir()
        _git(self.upstream, "init", "-q", ".")
        (self.upstream / "a.md").write_text("one\n")
        _git(self.upstream, "add", "-A")
        _git(self.upstream, "commit", "-qm", "one")
        _git(root, "init", "-q", "--bare", "origin.git")
        self._push("main")

    def _push(self, branch: str) -> None:
        _git(self.upstream, "push", "-q", str(self.bare), branch)

    def advance_upstream(self) -> None:
        """Add an upstream commit and publish it — the thing that makes
        local clones 'behind'."""
        (self.upstream / "b.md").write_text("two\n")
        _git(self.upstream, "add", "-A")
        _git(self.upstream, "commit", "-qm", "two")
        self._push("main")

    def clone(self, name: str) -> Path:
        d = self.root / name
        _git(self.root, "clone", "-q", str(self.bare), name)
        return d

    def commit_in(self, repo: Path, fname: str, msg: str) -> None:
        (repo / fname).write_text(f"{msg}\n")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", msg)

    def head(self, repo: Path) -> str:
        return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def lab(tmp_path) -> Lab:
    return Lab(tmp_path)


def statuses(root: Path) -> dict[str, object]:
    """path -> RepoNode for every repo under root, with status filled in."""
    tree = discover(root)
    set_rels(tree)
    collect_status(tree)
    return {n.rel: n for n in iter_repos(tree)}


def actions(root: Path, **kw) -> tuple[dict[str, str], int, str]:
    """Run pull() and return (path -> action bucket, exit code, output).

    The buckets are read off the same tree pull() built, so the decision
    under test is the decision that was acted on.
    """
    import contextlib
    import io

    tree = discover(root)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = pull(root, use_color=False, **kw)
    set_rels(tree)
    collect_status(tree)
    return {n.rel: classify(n).value for n in iter_repos(tree)}, rc, buf.getvalue()


# ── discovery ────────────────────────────────────────────────────────────


def test_git_env_does_not_override_ssh_command():
    """git_env() must never set GIT_SSH_COMMAND.

    Regression: it used to set `ssh -oBatchMode=yes`, and the env var beats
    a repo's `core.sshCommand` in git's precedence — repos authenticating
    through a repo-specific ssh command (e.g. `ssh -i ~/.ssh/key -o
    IdentitiesOnly=yes`) then failed publickey auth and were reported
    "unreachable" although the network was fine.
    """
    import pulli.status as status

    status._env_cache = None  # recompute, whatever an earlier test cached
    env = status.git_env()
    assert "GIT_SSH_COMMAND" not in env


def test_fetch_honors_repo_core_sshcommand(lab, tmp_path):
    """A repo's core.sshCommand is what a fetch runs, not pulli's override.

    Builds a repo whose remote is ssh-shaped and whose core.sshCommand is
    a wrapper that records it ran and fails. If pulli's environment still
    forced GIT_SSH_COMMAND, git would ignore core.sshCommand entirely —
    the marker would stay missing (the 2026-11 "1 repo(s) unreachable"
    false report on a healthy sttts checkout).
    """
    import pulli.status as status

    status._env_cache = None
    clone = lab.clone("uses_sshcommand")
    marker = tmp_path / "ssh_ran"
    wrapper = tmp_path / "fake_ssh"
    wrapper.write_text(f'#!/bin/sh\ntouch "{marker}"\nexit 1\n')
    wrapper.chmod(0o755)
    _git(clone, "config", "core.sshCommand", str(wrapper))
    _git(clone, "remote", "set-url", "origin", "ssh://git@example.com/repo.git")

    tree = discover(lab.root)
    set_rels(tree)
    repos = [n for n in iter_repos(tree) if n.path == clone]
    failed = fetch_all(repos, timeout=5)

    assert marker.exists(), "fetch must have run the repo's core.sshCommand"
    assert [n.path for n in failed] == [clone]
    assert failed[0].fetch_failed


def test_finds_repos_at_several_depths(lab):
    lab.clone("a")
    (lab.root / "mid").mkdir()
    (lab.root / "mid" / "b").mkdir()
    _git(lab.root / "mid" / "b", "init", "-q", ".")
    found = statuses(lab.root)
    assert {"a", "mid/b"} <= set(found)


def test_nested_repo_inside_repo_is_found(lab):
    outer = lab.clone("outer")
    (outer / "vendor" / "inner").mkdir(parents=True)
    _git(outer / "vendor" / "inner", "init", "-q", ".")
    assert "outer/vendor/inner" in statuses(lab.root)


def test_nested_repo_in_vendored_dir_is_found(lab):
    """A repo checked out under vendor/ is still a repo with its own remote."""
    d = lab.root / "vendor" / "inner"
    d.mkdir(parents=True)
    _git(d, "init", "-q", ".")
    assert "vendor/inner" in statuses(lab.root)


def test_symlinked_repo_is_followed_and_marked(lab):
    """A link to a repo outside the tree is shown, and marked as a link."""
    outside = lab.root.parent / "elsewhere"
    outside.mkdir(exist_ok=True)
    _git(outside, "init", "-q", ".")
    os.symlink(outside, lab.root / "link")
    tree = discover(lab.root)
    set_rels(tree)
    link = [n for n in iter_repos(tree) if n.name == "link"][0]
    assert link.is_symlink
    assert link.path == outside.resolve()


def test_symlink_does_not_duplicate_a_repo(lab):
    """The same work tree reachable twice must be visited once, or `pull`
    would fast-forward it twice. The direct visit wins: if a repo is both
    ~/code/pi and ~/clones/pi, the user means the real directory."""
    lab.clone("real")
    os.symlink(lab.root / "real", lab.root / "link")
    tree = discover(lab.root)
    set_rels(tree)
    names = {n.name for n in iter_repos(tree)}
    assert "real" in names          # the direct visit wins
    assert "link" not in names      # and the link is not shown as well


def test_alias_link_in_recorded_dir_does_not_duplicate_it(lab):
    """A plain dir the first walk recorded (it holds a repo) must not be
    duplicated when the link pass finds an alias link in it too — the tree
    used to show the same directory twice, once per pass."""
    clones = lab.root / "clones"
    clones.mkdir()
    _git(lab.root, "clone", "-q", str(lab.bare), "clones/real")
    os.symlink(clones / "real", clones / "link")
    tree = discover(lab.root)
    set_rels(tree)
    dup = [c for c in tree.children if c.name == "clones"]
    assert len(dup) == 1
    names = {c.name for c in dup[0].children}
    assert names == {"real", "link"}
    # and the rendered tree shows the dir once, with both children in it
    out = render(tree, use_color=False)
    dir_lines = [line for line in out.splitlines() if line.rstrip().endswith("clones/")]
    assert len(dir_lines) == 1
    assert "(alias)" in out


def test_links_dir_inside_normally_walked_repo_is_found(lab):
    """A repo's .links/ dir of sibling links must be found by the normal
    walk — it used to appear only when the repo itself was reached via a
    symlink, so the path you took decided what you saw (the a2e3fb9
    regression)."""
    outside = lab.root.parent / "elsewhere"
    outside.mkdir(exist_ok=True)
    _git(outside, "init", "-q", ".")
    outer = lab.clone("outer")
    (outer / ".links").mkdir()
    os.symlink(outside, outer / ".links" / "sib")
    tree = discover(lab.root, max_depth=4)
    set_rels(tree)
    outer_node = [n for n in iter_repos(tree) if n.name == "outer"][0]
    links_dir = [c for c in outer_node.children if c.name == ".links"]
    assert links_dir, "`.links` dir not found under the repo"
    sib = [c for c in links_dir[0].children if c.name == "sib"]
    assert sib and sib[0].is_symlink
    # target is outside the walk — a real repo, not an alias, and pullable
    assert not sib[0].is_alias
    assert sib[0].path == outside.resolve()
    assert any(n.path == outside.resolve() for n in iter_repos(tree))


def test_links_dir_descent_respects_max_depth(lab):
    """The extra .links descent is depth-budgeted like everything else:
    at max_depth 2 the link (depth 3) stays hidden, at 3 it shows."""
    outer = lab.clone("outer")
    (outer / ".links").mkdir()
    os.symlink(lab.root / "outer", outer / ".links" / "self")
    shallow = discover(lab.root, max_depth=2)
    outer_node = [n for n in iter_repos(shallow) if n.name == "outer"][0]
    assert not [c for c in outer_node.children if c.name == ".links"]
    deep = discover(lab.root, max_depth=3)
    outer_node = [n for n in iter_repos(deep) if n.name == "outer"][0]
    assert [c for c in outer_node.children if c.name == ".links"]


def test_no_symlinks_flag_skips_links(lab):
    lab.clone("real")
    os.symlink(lab.root / "real", lab.root / "link")
    tree = discover(lab.root, follow_symlinks=False)
    assert "link" not in {n.name for n in iter_repos(tree)}
    assert "real" in {n.name for n in iter_repos(tree)}


def test_symlink_loop_terminates(lab):
    """A link back to an ancestor must not send the walk into itself."""
    (lab.root / "sub").mkdir()
    os.symlink(lab.root, lab.root / "sub" / "up")
    os.symlink(lab.root, lab.root / "self")
    tree = discover(lab.root, max_depth=10)
    assert tree is not None  # did not hang or crash


def test_bare_repo_is_marked_and_excluded(lab):
    _git(lab.root, "init", "-q", "--bare", "mirror.git")
    tree = discover(lab.root)
    set_rels(tree)
    bare = [n for n in tree.children if n.name == "mirror.git"][0]
    assert bare.is_bare
    # the bare repo is a child node, but never a pullable repo
    assert all(n.path != bare.path for n in iter_repos(tree))


def test_bare_repo_contents_not_expanded(lab):
    _git(lab.root, "init", "-q", "--bare", "mirror.git")
    tree = discover(lab.root)
    bare = [n for n in tree.children if n.name == "mirror.git"][0]
    assert bare.children == []


def test_pruned_dir_shown_as_leaf_but_nested_repo_found(lab):
    """node_modules is not expanded into thousands of plain dirs, but a git
    repo checked out inside one is still discovered and pullable."""
    d = lab.root / "node_modules" / "pkg"
    d.mkdir(parents=True)
    _git(d, "init", "-q", ".")
    (d / "src").mkdir()  # a plain dir that must NOT become a node
    tree = discover(lab.root)
    set_rels(tree)
    nm = [n for n in tree.children if n.name == "node_modules"][0]
    assert nm.is_repo is False
    names = {c.name for c in nm.children}
    assert "pkg" in names          # the repo is found
    assert "src" not in names      # its plain subdirs are not


def test_max_depth_limits_the_walk(lab):
    deep = lab.root / "a" / "b" / "c" / "d"
    deep.mkdir(parents=True)
    _git(deep, "init", "-q", ".")
    assert "a/b/c/d" in statuses(lab.root)
    shallow = discover(lab.root, max_depth=2)
    set_rels(shallow)
    names = {n.rel for n in iter_repos(shallow)}
    assert "a/b/c/d" not in names


def test_submodule_is_its_own_node(lab):
    """A submodule is a real repo on disk with its own remote."""
    inner = lab.root / "inner"
    inner.mkdir()
    _git(inner, "init", "-q", ".")
    (inner / "x").write_text("x\n")
    _git(inner, "add", "-A")
    _git(inner, "commit", "-qm", "x")
    inner_bare = lab.root / "inner.git"
    _git(lab.root, "init", "-q", "--bare", "inner.git")
    _git(inner, "push", "-q", str(inner_bare), "main")

    outer = lab.root / "outer"
    _git(lab.root, "clone", "-q", str(lab.bare), "outer")
    _git(outer, "-c", "protocol.file.allow=always", "submodule", "add", "-q",
          str(inner_bare), "sm")
    _git(outer, "commit", "-qm", "add submodule")

    tree = discover(lab.root)
    set_rels(tree)
    outer_node = [n for n in iter_repos(tree) if n.name == "outer"][0]
    sm = [c for c in outer_node.children if c.is_submodule]
    assert sm, "submodule node missing"
    assert sm[0].name == "sm"


# ── status ───────────────────────────────────────────────────────────────


def test_ahead_behind_is_correct(lab):
    r = lab.clone("r")
    lab.advance_upstream()
    _git(r, "fetch", "-q")
    assert statuses(lab.root)["r"].behind == 1
    assert statuses(lab.root)["r"].ahead == 0


def test_ahead_only(lab):
    r = lab.clone("r")
    lab.advance_upstream()
    _git(r, "fetch", "-q")
    lab.commit_in(r, "local.md", "local")
    n = statuses(lab.root)["r"]
    assert (n.behind, n.ahead) == (1, 1)


def test_no_upstream_is_reported_as_none(lab):
    r = lab.clone("r")
    _git(r, "remote", "remove", "origin")
    n = statuses(lab.root)["r"]
    assert n.upstream is None
    assert (n.behind, n.ahead) == (None, None)


def test_dirty_files_are_listed(lab):
    r = lab.clone("r")
    (r / "a.md").write_text("changed\n")
    (r / "untracked").write_text("new\n")
    n = statuses(lab.root)["r"]
    assert n.dirty
    assert set(n.dirty_files) == {"a.md", "untracked"}


def test_rename_path_is_the_new_name(lab):
    r = lab.clone("r")
    _git(r, "mv", "a.md", "renamed.md")
    n = statuses(lab.root)["r"]
    assert n.dirty_files == ["renamed.md"]


def test_detached_head(lab):
    r = lab.clone("r")
    _git(r, "checkout", "-q", "--detach", "HEAD")
    n = statuses(lab.root)["r"]
    assert n.branch.startswith("(")


def test_merge_in_progress_is_detected(lab):
    r = lab.clone("r")
    _git(lab.upstream, "checkout", "-q", "-b", "feat")
    (lab.upstream / "c.md").write_text("c\n")
    _git(lab.upstream, "add", "-A")
    _git(lab.upstream, "commit", "-qm", "feat")
    lab._push("feat")
    _git(r, "fetch", "-q", "origin")
    lab.commit_in(r, "local.md", "local")
    _git(r, "merge", "--no-commit", "--no-ff", "origin/feat")
    assert (r / ".git" / "MERGE_HEAD").exists()
    n = statuses(lab.root)["r"]
    assert n.operation == "merge in progress"


def test_fetch_failure_is_not_a_broken_repo(lab):
    """Offline is a normal condition, not a broken repo — it must not make
    the command fail."""
    r = lab.clone("r")
    _git(r, "remote", "set-url", "origin", str(lab.root / "gone.git"))
    tree = discover(lab.root)
    set_rels(tree)
    repos = list(iter_repos(tree))
    fetch_all(repos, quiet=True)
    collect_status(tree)
    n = repos[0]
    assert n.fetch_failed
    assert n.error is None
    _, rc, out = actions(lab.root)
    assert rc == 0
    assert "unreachable" in out
    # The note must name the repo — a bare count sends the reader hunting
    # for which line's ↓↑ is stale.
    assert "r" in out.split("unreachable")[1]


def test_fetch_timeout_is_not_labeled_unreachable(lab, monkeypatch):
    """A fetch killed by pulli's own timeout is 'fetch timed out', never
    'unreachable'.

    The remote may be perfectly healthy, just slow (a big pack on a slow
    link). Labeling it 'unreachable' sends the reader hunting for a network
    problem that doesn't exist (2026-11: kilocode, 810 commits / 157 MB
    pack, fetch killed at 8s, falsely reported unreachable).

    The hang is real, not mocked: a local TCP server accepts the fetch's
    connection and never answers, so the fetch runs until pulli's timeout
    kills it — the exact production path (run_git TimeoutExpired).
    """
    import socket
    import threading

    from pulli.status import _classify_fetch

    # What run_git returns on a subprocess timeout (pulli killed the fetch):
    assert _classify_fetch(128, "git timed out after 10s") == "fetch timed out"
    # What git itself reports when the *remote* is unreachable:
    assert _classify_fetch(128, "fatal: unable to access "
        "'https://github.com/x/y/': Could not resolve host: github.com"
    ) == "unreachable"

    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]

    def _sink():
        # Accept and hold connections open, never answer — a fetch hangs.
        while True:
            try:
                conn, _ = srv.accept()
            except OSError:
                return

    threading.Thread(target=_sink, daemon=True).start()
    try:
        r = lab.clone("r")
        _git(r, "remote", "set-url", "origin",
             f"http://127.0.0.1:{port}/repo.git")
        # 1s timeout so the test stays fast.
        _, rc, out = actions(lab.root, timeout=1)
        assert rc == 0
        assert "fetch timed out" in out
        assert "unreachable" not in out
        # The note names the repo.
        assert "r" in out.split("fetch timed out")[1]
    finally:
        srv.close()


# ── pull decisions ───────────────────────────────────────────────────────


def test_dry_run_changes_nothing(lab):
    r = lab.clone("r")
    lab.advance_upstream()
    _git(r, "fetch", "-q")
    before = lab.head(r)
    kinds, rc, out = actions(lab.root, dry_run=True)
    assert kinds["r"] == "pullable"
    assert "would pull" in out
    assert lab.head(r) == before


def test_pull_fast_forwards(lab):
    r = lab.clone("r")
    lab.advance_upstream()
    _git(r, "fetch", "-q")
    actions(lab.root)
    assert (r / "b.md").exists()
    assert _git(r, "rev-list", "--count", "HEAD..origin/main") == "0"


def test_dirty_repo_is_not_pulled(lab):
    r = lab.clone("r")
    lab.advance_upstream()
    _git(r, "fetch", "-q")
    before = lab.head(r)
    (r / "a.md").write_text("local edit\n")
    kinds, rc, out = actions(lab.root)
    assert kinds["r"] == "dirty"
    assert "skipping pull" in out
    assert lab.head(r) == before


def test_diverged_repo_is_not_pulled(lab):
    r = lab.clone("r")
    lab.advance_upstream()
    _git(r, "fetch", "-q")
    lab.commit_in(r, "local.md", "local")
    before = lab.head(r)
    kinds, rc, out = actions(lab.root)
    assert kinds["r"] == "diverged"
    assert "diverged" in out
    assert lab.head(r) == before  # untouched: no merge, no rebase


def test_ahead_only_repo_is_left_alone(lab):
    r = lab.clone("r")
    lab.commit_in(r, "local.md", "local")
    before = lab.head(r)
    kinds, _, out = actions(lab.root)
    assert kinds["r"] == "ahead"
    assert lab.head(r) == before


def test_merge_in_progress_is_never_pulled(lab):
    r = lab.clone("r")
    _git(lab.upstream, "checkout", "-q", "-b", "feat")
    (lab.upstream / "c.md").write_text("c\n")
    _git(lab.upstream, "add", "-A")
    _git(lab.upstream, "commit", "-qm", "feat")
    lab._push("feat")
    _git(r, "fetch", "-q", "origin")
    lab.commit_in(r, "local.md", "local")
    _git(r, "merge", "--no-commit", "--no-ff", "origin/feat")
    before = lab.head(r)
    kinds, _, out = actions(lab.root)
    assert kinds["r"] == "busy"
    assert "merge in progress" in out
    assert lab.head(r) == before
    assert (r / ".git" / "MERGE_HEAD").exists()  # merge left intact


def test_pull_lists_up_to_date_repos(lab):
    """The report names the repos that need nothing.

    "Pulled 0, 2 up to date" counts them but doesn't say which repos were
    checked — the report is the inventory, so every repo gets its line,
    including the quiet ones.
    """
    import contextlib
    import io

    lab.clone("fresh")
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        pull(lab.root, use_color=False, dry_run=True)
    line = [line for line in buf.getvalue().splitlines() if "fresh" in line][0]
    assert line.startswith("  ● fresh") and line.rstrip().endswith("up to date")


def test_up_to_date_repo_gets_a_line(lab):
    lab.clone("r")
    _, _, out = actions(lab.root)
    # every checked repo is named, including quiet ones
    line = [line for line in out.splitlines() if line.split()[1:2] == ["r"]][0]
    assert line.startswith("  ● r ") and line.rstrip().endswith("up to date")
    assert "Pulled 0" in out


def test_no_repos_found(tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    _, rc, out = actions(empty)
    assert rc == 0
    assert "No git repos found." in out


def test_broken_repo_exits_nonzero(lab, tmp_path):
    """A directory that claims to be a repo but is broken is a real problem
    and must be visible in the exit code."""
    lab.clone("ok")
    broken = lab.root / "broken"
    (broken / ".git").mkdir(parents=True)
    (broken / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    kinds, rc, out = actions(lab.root)
    assert "broken" in kinds
    assert rc == 1


# ── helpers ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "url,expected",
    [
        ("git@github.com:devskale/klark0.git", "devskale/klark0"),
        ("https://github.com/devskale/klark0.git", "devskale/klark0"),
        ("https://github.com/devskale/klark0", "devskale/klark0"),
        ("https://user:token@github.com/devskale/klark0.git", "devskale/klark0"),
        ("https://ghp_secret@github.com/devskale/klark0.git", "devskale/klark0"),
        ("/local/path/repo.git", "/local/path/repo"),
        ("", ""),
    ],
)
def test_shorten_url_strips_credentials(url, expected):
    """Credentials must never survive into display text.

    Known hosts (github.com, gitlab.com, bitbucket.org) are stripped to
    `owner/repo` regardless of scheme; a less common host keeps its name.
    The assertion is about the absence of the secret and the compact form.
    """
    out = _shorten_url(url)
    assert out == expected
    for secret in ("token", "SECRETTOKEN", "ghp_secret", "user:"):
        assert secret not in out


def test_credentials_never_reach_the_output(lab):
    r = lab.clone("r")
    _git(r, "remote", "set-url", "origin", "https://user:SECRETTOKEN@github.com/o/r.git")
    tree = discover(lab.root)
    set_rels(tree)
    collect_status(tree)
    out = render(tree, use_color=False)
    assert "SECRETTOKEN" not in out
    assert "user:" not in out


def test_first_meaningful_line_skips_hints():
    text = (
        "hint: Diverging branches can't be fast-forwarded, you need to either:\n"
        "hint:\n"
        "hint: \tgit merge --no-ff\n"
        "fatal: Not possible to fast-forward, aborting.\n"
    )
    assert _first_meaningful_line(text).startswith("fatal:")


# ── rendering ────────────────────────────────────────────────────────────


def test_render_marks_states(lab):
    lab.clone("ok")
    r2 = lab.clone("dirty")
    (r2 / "a.md").write_text("edit\n")
    tree = discover(lab.root)
    set_rels(tree)
    collect_status(tree)
    out = render(tree, use_color=False)
    assert "●" in out
    assert "dirty" in out
    assert "clean" not in out


def test_render_untracked_only_is_not_dirty(lab):
    """Untracked-only dirt renders as its own state, not `dirty`: git itself
    does not consider untracked-only content dirty, and a pull cannot
    conflict with an untracked file."""
    r = lab.clone("r")
    (r / "new.txt").write_text("new\n")
    tree = discover(lab.root)
    set_rels(tree)
    collect_status(tree)
    out = render(tree, use_color=False)
    assert "untracked 1" in out
    assert "dirty" not in out


def test_fork_marker(lab):
    """A repo whose remotes point at the same name under different owners
    is a fork and gets the ⑂ marker; a plain two-remote repo does not."""
    # The lab clone's origin is <root>/origin.git -> repo name 'origin'.
    r = lab.clone("rodney")
    _git(r, "remote", "set-url", "origin", "https://github.com/simonw/rodney.git")
    _git(r, "remote", "add", "fork", "https://github.com/devskale/rodney.git")
    plain = lab.clone("plain")
    _git(plain, "remote", "set-url", "origin", "https://github.com/simonw/rodney.git")
    _git(plain, "remote", "add", "other", "https://github.com/devskale/other-repo.git")
    tree = discover(lab.root)
    set_rels(tree)
    collect_status(tree)
    out = render_flat(tree, use_color=False)
    assert "⑂ fork" in out
    assert out.count("⑂") == 1
    assert "other-repo" not in out


def test_no_upstream_renders_placeholder(lab):
    r = lab.clone("r")
    _git(r, "remote", "remove", "origin")
    tree = discover(lab.root)
    set_rels(tree)
    collect_status(tree)
    out = render(tree, use_color=False)
    assert "↓0 ↑0" not in out
    assert "·  ·" in out


def test_render_flat_lists_only_repos(lab):
    """The default output is a flat list of repos — no tree scaffolding, no
    plain directories, no pruned dirs."""
    lab.clone("ok")
    (lab.root / "plaindir").mkdir()          # a plain dir must NOT appear
    (lab.root / "node_modules" / "x").mkdir(parents=True)  # pruned, no repo
    tree = discover(lab.root)
    set_rels(tree)
    collect_status(tree)
    out = render_flat(tree, use_color=False)
    lines = out.splitlines()
    assert "●" in out
    assert "clean" not in out
    assert "plaindir" not in out
    assert "node_modules" not in out
    assert not any("├──" in line or "└──" in line for line in lines)  # no connectors
    assert all(line.strip() for line in lines)  # no empty lines


def test_cli_default_is_flat_and_tree_flag_restores_tree(lab, capsys):
    """`pulli` (no flag) prints a flat list; `pulli --tree` prints the tree."""
    lab.clone("r")
    (lab.root / "plaindir").mkdir()
    assert cli.main(["--no-fetch", str(lab.root)]) == 0
    flat = capsys.readouterr().out
    assert "plaindir" not in flat
    assert "r" in flat

    assert cli.main(["--tree", "--no-fetch", str(lab.root)]) == 0
    tree = capsys.readouterr().out
    assert "plaindir" in tree
    assert "├──" in tree


# ── CLI ──────────────────────────────────────────────────────────────────


def test_cli_injects_tree_subcommand():
    assert cli._inject_tree([]) == ["tree"]
    assert cli._inject_tree(["~/code"]) == ["tree", "~/code"]
    assert cli._inject_tree(["--no-color", "."]) == ["tree", "--no-color", "."]
    assert cli._inject_tree(["pull", "."]) == ["pull", "."]
    assert cli._inject_tree(["tree", "."]) == ["tree", "."]
    assert cli._inject_tree(["-V"]) == ["-V"]


def test_cli_missing_root_exits_2(tmp_path):
    assert cli.main([str(tmp_path / "nope")]) == 2


def test_cli_file_as_root_exits_2(tmp_path):
    f = tmp_path / "afile"
    f.write_text("x")
    assert cli.main([str(f)]) == 2


def test_cli_json_is_parseable(lab, capsys):
    lab.clone("r")
    assert cli.main(["--json", "--no-fetch", str(lab.root)]) == 0
    out = capsys.readouterr().out
    recs = [json.loads(line) for line in out.splitlines() if line.strip()]
    assert recs and recs[0]["repo"] is True


def test_cli_pull_json_does_not_pull(lab, capsys):
    r = lab.clone("r")
    lab.advance_upstream()
    _git(r, "fetch", "-q")
    before = lab.head(r)
    assert cli.main(["pull", "--json", "--no-fetch", str(lab.root)]) == 0
    capsys.readouterr()
    assert lab.head(r) == before


# ── spinner ──────────────────────────────────────────────────────────────


class _FakeStream:
    """A stderr stand-in that records writes and reports its TTY-ness."""

    def __init__(self, isatty: bool) -> None:
        self._isatty = isatty
        self.buf: list[str] = []

    def isatty(self) -> bool:
        return self._isatty

    def write(self, s: str) -> None:
        self.buf.append(s)

    def flush(self) -> None:
        pass

    @property
    def text(self) -> str:
        return "".join(self.buf)


def test_spinner_is_noop_off_a_tty():
    """Captured/piped stderr must stay byte-clean: no animation, no ESC."""
    from pulli.spinner import Spinner

    stream = _FakeStream(isatty=False)
    sp = Spinner("Fetching remotes… 0/3", stream=stream)
    sp.start()
    sp.update("Fetching remotes… 1/3")
    sp.stop()
    assert stream.text == ""


def test_spinner_animates_on_a_tty_and_clears():
    from pulli.spinner import Spinner

    stream = _FakeStream(isatty=True)
    sp = Spinner("Fetching remotes… 0/3", stream=stream)
    sp.start()
    # Let a couple of frames land, then stop and confirm the line is wiped.
    import time
    time.sleep(0.05)
    sp.stop()
    assert "Fetching remotes" in stream.text
    assert "\r" in stream.text          # carriage-return rewrites
    assert "\x1b[2K" in stream.text     # erase-to-end-of-line on stop


def test_spinner_color_toggle():
    from pulli.spinner import Spinner

    colored = _FakeStream(isatty=True)
    sp = Spinner("x", stream=colored, use_color=True)
    sp._draw()
    assert "\x1b[36m" in colored.text  # cyan glyph
    assert "\x1b[2m" in colored.text   # dim message

    plain = _FakeStream(isatty=True)
    sp2 = Spinner("x", stream=plain, use_color=False)
    sp2._draw()
    assert "\x1b[" not in plain.text


def test_spinner_not_started_when_disabled():
    """start() on a non-TTY stream must not spawn a thread at all."""
    from pulli.spinner import Spinner

    stream = _FakeStream(isatty=False)
    sp = Spinner("x", stream=stream)
    sp.start()
    assert sp._thread is None
    sp.stop()
    assert stream.text == ""


def test_clip_ansi_truncates_to_width_preserving_colors():
    """A line wider than the terminal must be clipped, or it wraps and
    breaks the live tree's in-place cursor arithmetic."""
    from pulli.tree import _clip_ansi, _visible_width

    # A colored line wider than a narrow terminal.
    line = "\x1b[2mhttps://github.com/Kilo-Org/kilocode\x1b[0m  " \
           "\x1b[1m(detached)\x1b[0m  ·  ·  " \
           "\x1b[33m◐ offline — unreachable\x1b[0m"
    assert _visible_width(line) > 40
    clipped = _clip_ansi(line, 40)
    assert _visible_width(clipped) <= 40
    # Colors survive the clip and the truncated region is reset.
    assert "\x1b[2m" in clipped
    assert clipped.endswith("\x1b[0m")
    # A short line passes through untouched.
    assert _clip_ansi("short", 40) == "short"


# ── UX pass: summary, filters, empty state, env, depth ───────────────────


def test_cli_tree_prints_summary(lab, capsys):
    """The flat list ends with a one-line summary — the answer to "how are
    my repos doing?" without counting lines by hand (clig.dev: display
    output on success, keep it brief)."""
    lab.clone("clean")
    r = lab.clone("behind")
    lab.advance_upstream()
    _git(r, "fetch", "-q")
    assert cli.main(["--no-fetch", str(lab.root)]) == 0
    out = capsys.readouterr().out
    # lab.upstream is itself a repo under the root, so: upstream, clean, behind
    assert "3 repos" in out
    assert "1 behind" in out


def test_cli_tree_no_summary_flag(lab, capsys):
    lab.clone("r")
    assert cli.main(["--no-fetch", "--no-summary", str(lab.root)]) == 0
    out = capsys.readouterr().out
    assert "repos" not in out.splitlines()[-1]


def test_cli_behind_filter(lab, capsys):
    """--behind lists only repos that need a pull."""
    lab.clone("current")
    r = lab.clone("behind")
    lab.advance_upstream()
    _git(r, "fetch", "-q")
    assert cli.main(["--no-fetch", "--behind", str(lab.root)]) == 0
    out = capsys.readouterr().out
    assert "behind" in out
    assert "current" not in out


def test_cli_attention_filter(lab, capsys):
    """--attention lists dirty/diverged/behind repos, current ones not."""
    lab.clone("current")
    r = lab.clone("dirty")
    (r / "a.md").write_text("edit\n")
    assert cli.main(["--no-fetch", "--attention", str(lab.root)]) == 0
    out = capsys.readouterr().out
    assert "dirty" in out
    assert "current" not in out


def test_cli_verbose_lists_incoming_commits(lab, capsys):
    """tree -v lists the commits a pull would bring in, under the repo
    row — the flag used to be parsed and then ignored."""
    r = lab.clone("r")
    lab.advance_upstream()
    _git(r, "fetch", "-q")
    assert cli.main(["-v", "--no-fetch", str(lab.root)]) == 0
    out = capsys.readouterr().out
    assert "two" in out          # the upstream commit's message
    # and only for -v: the plain run stays one line per repo
    assert cli.main(["--no-fetch", str(lab.root)]) == 0
    assert "two" not in capsys.readouterr().out


def test_pull_verbose_lists_new_commits(lab, capsys):
    """pull -v shows each pulled repo's new commits (regression for the
    refactor onto status.incoming_commits)."""
    import contextlib
    import io

    r = lab.clone("r")
    lab.advance_upstream()
    _git(r, "fetch", "-q")
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = pull(lab.root, fetch=False, verbose=True, use_color=False)
    assert rc == 0
    out = buf.getvalue()
    assert "pulled" in out
    assert "two" in out          # the commit that just landed


def test_cli_filter_empty_says_so(lab, capsys):
    """An empty filter result prints a message, not silence (clig.dev:
    'It's rare that printing nothing at all is the best default')."""
    lab.clone("current")
    assert cli.main(["--no-fetch", "--behind", str(lab.root)]) == 0
    out = capsys.readouterr().out
    assert "No repos behind" in out


def test_cli_empty_dir_says_so(tmp_path, capsys):
    """A dir with no repos gets a message, not a blank screen."""
    empty = tmp_path / "empty"
    empty.mkdir()
    assert cli.main(["--no-fetch", str(empty)]) == 0
    out = capsys.readouterr().out
    assert "No repos" in out


def test_cli_no_color_env(monkeypatch, lab, capsys):
    """NO_COLOR (no-color.org) and TERM=dumb disable color without flags."""
    lab.clone("r")
    monkeypatch.setenv("NO_COLOR", "1")
    rc = cli.main([str(lab.root)])
    out = capsys.readouterr().out
    assert rc == 0
    assert "\x1b[" not in out


def test_cli_term_dumb_disables_color(monkeypatch, lab, capsys):
    lab.clone("r")
    monkeypatch.setenv("TERM", "dumb")
    rc = cli.main([str(lab.root)])
    out = capsys.readouterr().out
    assert rc == 0
    assert "\x1b[" not in out


def test_max_depth_limits_symlink_expansion(lab):
    """--max-depth must bound the symlink pass too, not just the plain
    walk — links used to expand one level beyond the limit. At depth 0 the
    plain walk shows no children, so the link pass must not either."""
    outside = lab.root.parent / "elsewhere"
    (outside / "deep").mkdir(parents=True)
    _git(outside, "init", "-q", ".")
    os.symlink(outside, lab.root / "link")
    tree = discover(lab.root, max_depth=0)
    assert tree.children == []  # depth 0: the root is the only level
    # and at depth 1 the link appears, but its children do not
    tree1 = discover(lab.root, max_depth=1)
    link = [n for n in tree1.children if n.name == "link"][0]
    assert link.is_symlink
    assert link.children == []


def test_tree_renders_symlink_without_trailing_slash_after_marker(lab):
    """A symlink to a plain dir must not render `(symlink)/` — the slash
    belongs to directories, and it landed after the marker."""
    target = lab.root.parent / "plain-target"
    target.mkdir(exist_ok=True)
    os.symlink(target, lab.root / "link")
    tree = discover(lab.root)
    out = render(tree, use_color=False)
    assert "(symlink)/" not in out
    assert "link -> " in out


# ── untracked-only dirty is pullable; skips say what to do ───────────────


def test_untracked_only_repo_is_pulled(lab):
    """Untracked files cannot conflict with a fast-forward — git itself
    refuses only when a tracked file would be overwritten. A repo whose
    changes are all `??` must be pulled, not skipped forever."""
    r = lab.clone("scratch")
    lab.advance_upstream()
    _git(r, "fetch", "-q")
    (r / "notes.md").write_text("local scratch\n")
    (r / ".tmp").mkdir()
    (r / ".tmp" / "cache.bin").write_text("x")
    kinds, rc, out = actions(lab.root, fetch=False)
    # The helper re-classifies after the run, so a *pulled* repo reads as
    # current — the decision under test is in the output and the worktree.
    assert "untracked files kept" in out
    assert (r / "b.md").exists()          # the pull actually happened
    assert (r / "notes.md").exists()     # the scratch file survived it
    assert rc == 0


def test_tracked_dirty_repo_is_still_skipped(lab):
    """A modified tracked file CAN conflict with a pull — still a skip."""
    r = lab.clone("work")
    lab.advance_upstream()
    _git(r, "fetch", "-q")
    (r / "a.md").write_text("edited\n")
    kinds, rc, out = actions(lab.root, fetch=False)
    assert kinds["work"] == "dirty"
    assert "skipping pull" in out


def test_dirty_skip_tells_you_what_to_do(lab):
    """A skip without a hint is a dead end (clig.dev: suggest what to run
    next). The dirty skip names the way out."""
    r = lab.clone("work")
    lab.advance_upstream()
    _git(r, "fetch", "-q")
    (r / "a.md").write_text("edited\n")
    _, _, out = actions(lab.root, fetch=False)
    assert "commit or stash" in out


def test_dry_run_marks_untracked_only_as_safe(lab):
    r = lab.clone("scratch")
    lab.advance_upstream()
    _git(r, "fetch", "-q")
    (r / "notes.md").write_text("scratch\n")
    _, _, out = actions(lab.root, fetch=False, dry_run=True)
    assert "untracked files only — safe" in out


# ── update check: cached, once a day, never in the way ──────────────────


def test_is_newer_compares_versions(monkeypatch):
    from pulli import update

    # Pin the running version so the test does not break on every release
    # (it compares against the live __version__, which moves with the repo).
    monkeypatch.setattr(update, "__version__", "0.2.3")

    assert update._is_newer("0.2.4") is True         # newer than 0.2.3
    assert update._is_newer("0.2.2") is False        # older
    assert update._is_newer("9.9.9") is True
    assert update._is_newer("0.10.0") is True         # 10 > 9 numerically, not lexically
    assert update._is_newer("0.2.3") is False         # equal is not newer
    assert update._is_newer(None) is False             # offline is never "newer"
    assert update._is_newer("") is False


def test_update_cache_roundtrip(tmp_path, monkeypatch):
    """The cache is written once and read while fresh; a stale cache reads
    as empty so the next run refreshes it."""
    from pulli import update

    monkeypatch.setenv("PULLI_CACHE_DIR", str(tmp_path))
    update._write_cache("1.2.3")
    latest = update._cached_latest()
    assert latest == "1.2.3"
    # force staleness by backdating checked_at
    data = json.loads((tmp_path / "update.json").read_text())
    data["checked_at"] = 0
    (tmp_path / "update.json").write_text(json.dumps(data))
    assert update._cached_latest() is None


def test_update_hint_offline_is_silent(tmp_path, monkeypatch):
    """A failed check must never print anything — an offline machine gets
    no noise, and the command's output stays byte-clean."""
    from pulli import update

    monkeypatch.setenv("PULLI_CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(update, "_fetch_latest", lambda: None)
    assert update.update_hint() is None


def test_update_hint_uses_fresh_cache(tmp_path, monkeypatch):
    from pulli import update

    monkeypatch.setenv("PULLI_CACHE_DIR", str(tmp_path))
    update._write_cache("9.9.9")
    # fetch would fail — the hint must come from the cache, not the net
    monkeypatch.setattr(update, "_fetch_latest", lambda: None)
    hint = update.update_hint()
    assert hint is not None and "9.9.9" in hint


def test_version_prints_hint_when_update_exists(tmp_path, monkeypatch, capsys):
    """`pulli --version` answers both questions: what am I, and am I old?"""
    import pytest
    from pulli import update
    from pulli import __version__ as ver

    monkeypatch.setenv("PULLI_CACHE_DIR", str(tmp_path))
    update._write_cache("9.9.9")
    # argparse's exit() raises SystemExit(0) — the version action's contract
    with pytest.raises(SystemExit) as e:
        cli.main(["--version"])
    assert e.value.code == 0
    out = capsys.readouterr()
    assert f"pulli {ver}" in out.out
    assert "9.9.9" in (out.out + out.err)


def test_update_check_up_to_date(tmp_path, monkeypatch, capsys):
    """`pulli update` against PyPI's real answer (or a stub): up to date
    means exit 0 and a clear message, not silence."""
    from pulli import update

    monkeypatch.setenv("PULLI_CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(update, "_fetch_latest", lambda: "0.2.1")
    assert cli.main(["update", "--check"]) == 0
    out = capsys.readouterr().out
    assert "up to date" in out


def test_update_falls_through_to_next_installer(tmp_path, monkeypatch, capsys):
    """A failing uv upgrade must not end the run — pulli may be a pipx
    install (both land in ~/.local/bin), so pipx gets its turn instead of
    exiting 1 with the job undone."""
    from pulli import update

    monkeypatch.setenv("PULLI_CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(update, "_fetch_latest", lambda: "9.9.9")
    monkeypatch.setattr(
        cli.shutil, "which", lambda n: {"uv": "/x/uv", "pipx": "/x/pipx"}[n]
    )

    tried: list[str] = []

    class _R:
        def __init__(self, rc: int) -> None:
            self.returncode = rc

    def fake_run(cmd, *a, **kw):
        tried.append(cmd[0])
        return _R(0 if cmd[0] == "pipx" else 1)  # uv fails, pipx wins

    monkeypatch.setattr(cli.subprocess, "run", fake_run)
    assert cli.main(["update"]) == 0
    out = capsys.readouterr().out
    assert tried == ["uv", "pipx"]
    assert "via pipx" in out
    assert "Updated" in out


def test_update_reports_when_no_installer_succeeds(tmp_path, monkeypatch, capsys):
    from pulli import update

    monkeypatch.setenv("PULLI_CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(update, "_fetch_latest", lambda: "9.9.9")
    monkeypatch.setattr(cli.shutil, "which", lambda n: None)  # nothing on PATH
    assert cli.main(["update"]) == 1
    out = capsys.readouterr()
    assert "no installer succeeded" in out.err


# ── three git calls per repo; status independent of user config ─────────


def test_status_needs_three_git_calls(lab, monkeypatch):
    """Branch, upstream, ahead/behind, dirt, remotes and the in-progress
    markers come from three git processes. There used to be thirteen —
    seven of them `rev-parse --git-path`, one per marker."""
    import pulli.status as status

    calls: list[tuple] = []
    real = status.run_git

    def counting(repo, *args, **kw):
        calls.append(args)
        return real(repo, *args, **kw)

    monkeypatch.setattr(status, "run_git", counting)
    r = lab.clone("r")
    tree = discover(lab.root)
    status._collect_one([n for n in iter_repos(tree) if n.path == r][0])
    assert len(calls) <= 3
    assert calls[0][0] == "status"       # one atomic answer for the numbers


def test_status_takes_no_index_lock():
    """`git status` refreshes the index when it may — an optional lock. A
    second session committing in the same repo then fails on index.lock;
    pulli only reads, so it must not take it."""
    import pulli.status as status

    status._env_cache = None
    assert status.git_env()["GIT_OPTIONAL_LOCKS"] == "0"


def test_untracked_setting_does_not_decide_pullability(lab):
    """A user's `status.showUntrackedFiles=no` must not hide untracked
    files: whether they exist decides if a repo is dirty or pullable."""
    r = lab.clone("r")
    _git(r, "config", "status.showUntrackedFiles", "no")
    (r / "notes.md").write_text("scratch\n")
    n = statuses(lab.root)["r"]
    assert n.untracked_only is True
    assert n.dirty_files == ["notes.md"]


def test_pruned_tracking_ref_is_no_upstream(lab):
    """`branch.main.merge` can outlive the tracking ref (pruned after the
    remote branch died). Nothing to count against then: no upstream — not a
    made-up `↓0 ↑0`."""
    r = lab.clone("r")
    _git(r, "update-ref", "-d", "refs/remotes/origin/main")
    n = statuses(lab.root)["r"]
    assert n.upstream is None
    assert (n.behind, n.ahead) == (None, None)


def test_rename_with_spaces_keeps_the_new_name(lab):
    r = lab.clone("r")
    (r / "old name.txt").write_text("x\n")
    _git(r, "add", "-A")
    _git(r, "commit", "-qm", "add")
    _git(r, "mv", "old name.txt", "new name.txt")
    assert statuses(lab.root)["r"].dirty_files == ["new name.txt"]


# ── discovery: nothing silently missed ──────────────────────────────────


def all_nodes(root):
    yield root
    for c in root.children:
        yield from all_nodes(c)


def test_nested_repo_under_a_plain_dir_inside_repo_is_found(lab):
    """`outer/tools/inner` — a repo two levels down inside another repo.
    The walk used to stop at a repo's direct children."""
    outer = lab.clone("outer")
    (outer / "tools").mkdir()
    _git(outer / "tools", "clone", "-q", str(lab.bare), "inner")
    assert "outer/tools/inner" in statuses(lab.root)
    # The plain dir on the way is shown because — and only because — it
    # leads to a repo.
    tree = discover(lab.root)
    outer_node = [n for n in iter_repos(tree) if n.name == "outer"][0]
    assert [c.name for c in outer_node.children] == ["tools"]
    assert [c.name for c in outer_node.children[0].children] == ["inner"]


def test_plain_dirs_inside_a_repo_are_not_shown(lab):
    """Searching a repo for nested checkouts must not put its own src/
    layout into the tree."""
    outer = lab.clone("outer")
    (outer / "src" / "lib").mkdir(parents=True)
    tree = discover(lab.root)
    outer_node = [n for n in iter_repos(tree) if n.name == "outer"][0]
    assert outer_node.children == []


def test_vendored_repo_three_levels_deep_is_found(lab):
    """`vendor/github.com/owner/repo` — the standard vendored layout. Pruned
    dirs used to be searched one level deep, which never reached it."""
    d = lab.root / "vendor" / "github.com" / "owner" / "repo"
    d.mkdir(parents=True)
    _git(d, "init", "-q", ".")
    assert "vendor/github.com/owner/repo" in statuses(lab.root)


def test_nested_search_is_bounded(lab):
    """Three levels of a repo are searched for nested checkouts; crawling
    every source tree to its bottom is what made deep scans unusable. A
    repo one level below that bound is reported instead of vanishing."""
    outer = lab.clone("outer")
    inside = outer / "a" / "b" / "found"            # three levels down
    inside.mkdir(parents=True)
    _git(inside, "init", "-q", ".")
    edge = outer / "a" / "b" / "c" / "reported"     # one below the bound
    edge.mkdir(parents=True)
    _git(edge, "init", "-q", ".")
    tree = discover(lab.root, max_depth=50)
    set_rels(tree)
    names = {n.rel for n in iter_repos(tree)}
    assert "outer/a/b/found" in names
    assert "outer/a/b/c/reported" not in names
    assert "outer/a/b/c/reported" in tree.missed_deep


def test_depth_limit_names_what_it_hid(lab, capsys):
    """A limit that hides a repo must say so: silence reads as 'all
    checked', which is the worst thing a puller can pretend."""
    deep = lab.root / "a" / "b" / "c"
    deep.mkdir(parents=True)
    _git(deep, "init", "-q", ".")
    assert discover(lab.root, max_depth=2).missed == ["a/b/c"]
    assert discover(lab.root, max_depth=3).missed == []

    assert cli.main(["--no-fetch", str(lab.root)]) == 0
    out = capsys.readouterr().out
    assert "a/b/c" in out and "--max-depth 3" in out   # named, with the way out
    assert not any(line.startswith("a/b/c") for line in out.splitlines())  # not listed as checked
    # lifting the limit lifts the note
    assert cli.main(["--no-fetch", "--max-depth", "3", str(lab.root)]) == 0
    assert "deeper than --max-depth" not in capsys.readouterr().out


def test_bare_repo_inside_a_repo_is_marked(lab):
    """A `x.git` inside a checkout is a backup, not a pull target."""
    outer = lab.clone("outer")
    _git(outer, "init", "-q", "--bare", "backups/mirror.git")
    tree = discover(lab.root)
    set_rels(tree)
    node = [n for n in all_nodes(tree) if n.name == "mirror.git"][0]
    assert node.is_bare and node.rel == "outer/backups/mirror.git"
    assert node.path not in {n.path for n in iter_repos(tree)}


def test_rels_stay_relative_through_a_symlinked_root(lab):
    """`pulli /tmp/x` and `pulli /private/tmp/x` must print the same rows.
    Display paths used to be made relative to the *resolved* root, so any
    symlink in the typed path (macOS /tmp, `~/Projects -> …`) turned every
    row into an absolute path."""
    lab.clone("r")
    link = lab.root.parent / "link-to-root"
    os.symlink(lab.root, link)
    seen = []
    for base in (link, lab.root):
        tree = discover(base.resolve(), link_root=base.absolute())
        set_rels(tree)
        seen.append({n.rel for n in iter_repos(tree)})
    assert seen[0] == seen[1] == {"r", "upstream"}


def test_submodule_path_is_nested_under_its_parent(lab):
    """A submodule's display path is `parent/sm` — it used to be just
    `sm`, as if it sat next to its parent repo."""
    inner = lab.root / "inner"
    inner.mkdir()
    _git(inner, "init", "-q", ".")
    (inner / "x").write_text("x\n")
    _git(inner, "add", "-A")
    _git(inner, "commit", "-qm", "x")
    _git(lab.root, "init", "-q", "--bare", "inner.git")
    _git(inner, "push", "-q", str(lab.root / "inner.git"), "main")
    _git(lab.root, "clone", "-q", str(lab.bare), "outer")
    _git(lab.root / "outer", "-c", "protocol.file.allow=always",
         "submodule", "add", "-q", str(lab.root / "inner.git"), "sm")
    tree = discover(lab.root)
    set_rels(tree)
    assert [n.rel for n in iter_repos(tree) if n.is_submodule] == ["outer/sm"]


# ── pull is local: a fast-forward of the tracking ref ───────────────────


def test_pull_does_not_need_the_network(lab):
    """`pull --no-fetch` is really offline: the fast-forward merges the
    tracking ref that is already local. It used to run `git pull`, which
    fetched again — and failed on a repo whose objects were all present."""
    r = lab.clone("r")
    lab.advance_upstream()
    _git(r, "fetch", "-q")
    _git(r, "remote", "set-url", "origin", str(lab.root / "gone.git"))
    before = lab.head(r)
    _, rc, out = actions(lab.root, fetch=False)
    assert rc == 0
    assert "pull failed" not in out
    assert lab.head(r) != before
    assert (r / "b.md").exists()


def test_offline_repo_is_not_reported_up_to_date(lab):
    """A repo whose remote could not be reached must not get a green 'up
    to date' in the pull report — the tree says offline, so the report
    says offline."""
    r = lab.clone("r")
    _git(r, "remote", "set-url", "origin", str(lab.root / "gone.git"))
    _, rc, out = actions(lab.root)
    assert rc == 0
    line = [line for line in out.splitlines() if line.split()[1:2] == ["r"]][0]
    assert "offline" in line
    assert "up to date" not in line


# ── one alphabet in every output ────────────────────────────────────────


def _four_states(lab) -> None:
    lab.clone("clean")
    lab.commit_in(lab.clone("ahead"), "l.md", "local")
    behind = lab.clone("behind")
    lab.advance_upstream()
    _git(behind, "fetch", "-q")
    diverged = lab.clone("diverged")
    # The remote moves on after the clone (Lab.advance_upstream works once).
    (lab.upstream / "c.md").write_text("three\n")
    _git(lab.upstream, "add", "-A")
    _git(lab.upstream, "commit", "-qm", "three")
    lab._push("main")
    lab.commit_in(diverged, "d.md", "local")  # … and so does the local branch
    _git(diverged, "fetch", "-q")


def test_every_state_has_its_own_glyph(lab):
    """● nothing to do, ↓ pull, ↑ push, ↕ decide, ◐ look, ✗ fix — the same
    in the flat list and in the pull report. Clean, ahead and behind used
    to share ●, and diverged was a bare ◐ with no word."""
    import contextlib
    import io

    from pulli.state import view

    _four_states(lab)
    tree = discover(lab.root)
    set_rels(tree)
    collect_status(tree)
    st = {n.rel: n for n in iter_repos(tree)}
    glyphs = {name: view(st[name]).glyph for name in ("clean", "ahead", "behind", "diverged")}
    assert glyphs == {"clean": "●", "ahead": "↑", "behind": "↓", "diverged": "↕"}
    flat = render_flat(tree, use_color=False)
    assert "↕" in flat and "diverged" in flat

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        pull(lab.root, use_color=False, dry_run=True, fetch=False)
    for glyph, name in (("●", "clean"), ("↑", "ahead"), ("↓", "behind"), ("↕", "diverged")):
        line = [line for line in buf.getvalue().splitlines() if line.split()[1:2] == [name]][0]
        assert line.split()[0] == glyph


def test_state_comes_before_the_remote_in_a_row(lab):
    """A row is cut at its right end on a narrow terminal, so the remote's
    name goes last and the state first. It used to be the other way round:
    in a 120-column pane the ↓↑ and the glyph were gone."""
    lab.clone("r")
    tree = discover(lab.root)
    set_rels(tree)
    collect_status(tree)
    row = render_flat(tree, use_color=False).splitlines()[0]
    assert row.index("●") < row.index("↓") < row.index("main") < row.index("origin")


def test_every_state_that_needs_a_human_is_highlighted(lab):
    """Behind rows are cyan; the states only a human can resolve (commit,
    merge, finish, fix) are yellow or red. Diverged used to be the quietest
    row in the list although it needs the most attention."""
    from pulli.state import line_color

    _four_states(lab)
    st = statuses(lab.root)
    assert line_color(st["behind"]) is not None
    assert line_color(st["diverged"]) is not None
    assert line_color(st["ahead"]) is None     # pushing is optional
    assert line_color(st["clean"]) is None


# ── CLI: timeouts, workers, default depth, Ctrl-C ───────────────────────


def test_cli_passes_timeout_and_workers(lab, monkeypatch):
    """On a train every unreachable remote waits the full timeout, so it
    must be a flag — and so must the number of parallel fetches."""
    lab.clone("r")
    seen: dict = {}
    monkeypatch.setattr(cli, "fetch_all", lambda repos, **kw: seen.update(kw) or [])
    assert cli.main(["--timeout", "3", "--workers", "2", str(lab.root)]) == 0
    assert (seen["timeout"], seen["workers"]) == (3.0, 2)
    seen.clear()
    monkeypatch.setattr(cli, "pull", lambda root, **kw: seen.update(kw) or 0)
    assert cli.main(["pull", "--timeout", "3", "--workers", "2", str(lab.root)]) == 0
    assert (seen["timeout"], seen["workers"]) == (3.0, 2)


def test_cli_default_depth_is_two(lab, capsys):
    """A routine run scans two levels; the note says what that hid."""
    deep = lab.root / "a" / "b" / "c"
    deep.mkdir(parents=True)
    _git(deep, "init", "-q", ".")
    assert cli.main(["--no-fetch", str(lab.root)]) == 0
    out = capsys.readouterr().out
    assert "a/b/c" in out                              # named in the note …
    assert not any(line.startswith("a/b/c") for line in out.splitlines())  # … not listed as checked


def test_ctrl_c_exits_cleanly(monkeypatch, capsys):
    """Ctrl-C ends the run with the conventional 130 and one line — not a
    traceback out of a thread pool."""
    def boom(*a, **kw):
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "discover", boom)
    assert cli.main(["--no-fetch", "."]) == 130
    err = capsys.readouterr().err
    assert "Traceback" not in err
    assert "interrupted" in err


def test_cli_json_has_the_state(lab, capsys):
    lab.clone("r")
    (lab.clone("dirty") / "a.md").write_text("edit\n")
    assert cli.main(["--json", "--no-fetch", str(lab.root)]) == 0
    recs = {json.loads(line)["path"]: json.loads(line)
            for line in capsys.readouterr().out.splitlines() if line.strip()}
    assert recs["r"]["state"] == "current"
    assert recs["dirty"]["state"] == "dirty"


def _screen(raw: str) -> list[str]:
    """The rows a terminal shows after receiving `raw` — just the control
    sequences the live renderer emits (cursor up/down, erase line, CR, LF)."""
    rows, cur, col, i = [""], 0, 0, 0
    while i < len(raw):
        c = raw[i]
        if c == "\x1b" and raw[i + 1:i + 2] == "[":
            j = i + 2
            while not raw[j].isalpha():
                j += 1
            p, f = raw[i + 2:j], raw[j]
            if f == "A":
                cur = max(0, cur - int(p or 1))
            elif f == "B":
                cur += int(p or 1)
            elif f == "K" and p == "2":
                rows[cur] = rows[cur][:col]
            i = j + 1
            continue
        if c == "\r":
            col = 0
        elif c == "\n":
            cur += 1
            if cur == len(rows):
                rows.append("")
            col = 0
        else:
            while cur >= len(rows):
                rows.append("")
            rows[cur] = rows[cur][:col] + c
            col += 1
        i += 1
    return [r.rstrip() for r in rows if r.strip()]


def test_live_screen_matches_the_plain_output(lab):
    """The streaming view must end on exactly the rows the plain render
    prints. The in-place rewrites were counted from the skeleton's length,
    but the summary placeholder moves the cursor one row further — so
    every status landed one row below its repo and a stale placeholder
    stayed at the top."""
    from pulli.tree import LiveTree, _clip_ansi

    _four_states(lab)
    tree = discover(lab.root)
    set_rels(tree)
    stream = _FakeStream(isatty=True)
    live = LiveTree(tree, use_color=False, stream=stream, flat=True, summary=True)
    repos = list(iter_repos(tree))
    collect_status(tree)
    for n in reversed(repos):          # statuses arrive in any order
        live.update(n)
    live.finish(cli._summary(repos, use_color=False))

    shown = _screen(stream.text)
    expected = [_clip_ansi(line, live._width)
                for line in render_flat(tree, use_color=False).splitlines()]
    expected.append(_clip_ansi(cli._summary(repos, use_color=False), live._width))
    assert shown == expected
    assert not any(r.endswith("…") for r in shown)


# ── review fixes: edge cases, consistency, and update/UX polish ──────────


def test_is_newer_pep440_prereleases_and_dev(monkeypatch):
    """PEP 440 ordering: 0.2.4.dev1 < 0.2.4rc1 < 0.2.4 < 0.2.4.post1,
    and 0.2.4rc1 > 0.2.3."""
    from pulli import update

    monkeypatch.setattr(update, "__version__", "0.2.3")
    assert update._is_newer("0.2.4rc1") is True
    assert update._is_newer("0.2.4a1") is True
    assert update._is_newer("0.2.4.dev1") is True
    assert update._is_newer("0.2.3.post1") is True

    monkeypatch.setattr(update, "__version__", "0.2.4")
    assert update._is_newer("0.2.4rc1") is False
    assert update._is_newer("0.2.4.dev1") is False
    assert update._is_newer("0.2.4.post1") is True
    assert update._is_newer("0.2.4.0") is False


def test_update_refreshes_cache_and_prefers_pipx_when_owned(tmp_path, monkeypatch, capsys):
    from pulli import update

    monkeypatch.setenv("PULLI_CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(update, "_fetch_latest", lambda: "9.9.9")
    monkeypatch.setattr(cli.sys, "executable", "/home/u/.local/pipx/venvs/pulli/bin/python")
    monkeypatch.setattr(
        cli.shutil, "which", lambda n: {"uv": "/x/uv", "pipx": "/x/pipx"}[n]
    )

    tried: list[str] = []

    class _R:
        def __init__(self, rc: int) -> None:
            self.returncode = rc

    monkeypatch.setattr(cli.subprocess, "run", lambda cmd, *a, **kw: (tried.append(cmd[0]), _R(0))[1])
    assert cli.main(["update"]) == 0
    assert tried == ["pipx"]
    assert update._cached_latest() == "9.9.9"


def test_update_cache_ignores_corrupt_types(tmp_path, monkeypatch):
    from pulli import update

    monkeypatch.setenv("PULLI_CACHE_DIR", str(tmp_path))
    (tmp_path / "update.json").write_text('{"latest": "1.0.0", "checked_at": "bad"}')
    assert update._cached_latest() is None


def test_unquote_decodes_utf8_octal_escapes(lab):
    from pulli.status import _unquote

    assert _unquote(r'"caf\303\251.txt"') == "café.txt"
    assert _unquote(r'"\303\274ber/a\tb.txt"') == "über/a\tb.txt"

    r = lab.clone("r")
    (r / "café.txt").write_text("hi\n")
    n = statuses(lab.root)["r"]
    assert "café.txt" in n.dirty_files


def test_shorten_url_edge_cases():
    assert _shorten_url("https://github.com/org/pkg@v2.git") == "org/pkg@v2"
    assert _shorten_url("https://user:p@ss@github.com/o/r.git") == "o/r"
    assert _shorten_url("ssh://git@ssh.github.com:443/devskale/sttts.git") == "devskale/sttts"
    assert _shorten_url("ssh://git@github.com/devskale/pulli.git") == "devskale/pulli"
    assert _shorten_url("ghp_secret@github.com:devskale/pulli.git") == "devskale/pulli"


def test_owner_repo_with_port():
    from pulli.status import _owner_repo

    assert _owner_repo("ssh://git@ssh.github.com:443/devskale/sttts.git") == ("devskale", "sttts")
    assert _owner_repo("https://host:8080/repo.git") == ("", "")


def test_cli_empty_dir_message_and_scan_notes(tmp_path, capsys):
    """An empty dir must not say 'needing attention', and hidden deep repos
    must still be reported in scan notes."""
    empty = tmp_path / "empty"
    empty.mkdir()
    assert cli.main(["--no-fetch", str(empty)]) == 0
    out = capsys.readouterr().out
    assert "No repos found" in out
    assert "needing attention" not in out

    deep_root = tmp_path / "deep"
    deep_repo = deep_root / "a" / "b" / "c"
    deep_repo.mkdir(parents=True)
    _git(deep_repo, "init", "-q", ".")
    assert cli.main(["--no-fetch", str(deep_root)]) == 0
    out = capsys.readouterr().out
    assert "No repos found" in out
    assert "a/b/c" in out and "--max-depth 3" in out


def test_cli_behind_filter_excludes_dirty_and_works_with_json(lab, capsys):
    """--behind matches PULLABLE (same as pull.py) and applies to --json too."""
    clean_behind = lab.clone("clean_behind")
    dirty_behind = lab.clone("dirty_behind")
    lab.advance_upstream()
    _git(clean_behind, "fetch", "-q")
    _git(dirty_behind, "fetch", "-q")
    (dirty_behind / "a.md").write_text("edit\n")

    assert cli.main(["--no-fetch", "--behind", "--json", str(lab.root)]) == 0
    recs = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert [r["path"] for r in recs] == ["clean_behind"]


def test_summary_includes_busy_and_never_says_update_zero(lab):
    r = lab.clone("diverged")
    lab.advance_upstream()
    _git(r, "fetch", "-q")
    lab.commit_in(r, "local.md", "local")

    busy = lab.clone("busy")
    _git(lab.upstream, "checkout", "-q", "-b", "feat")
    (lab.upstream / "c.md").write_text("c\n")
    _git(lab.upstream, "add", "-A")
    _git(lab.upstream, "commit", "-qm", "feat")
    lab._push("feat")
    _git(busy, "fetch", "-q", "origin")
    lab.commit_in(busy, "local.md", "local")
    _git(busy, "merge", "--no-commit", "--no-ff", "origin/feat")

    st = list(statuses(lab.root).values())
    s = cli._summary(st, use_color=False)
    assert "1 diverged" in s
    assert "1 in progress" in s
    assert "updates 0" not in s and "would update 0" not in s


def test_can_stream_falls_back_when_taller_than_terminal(lab, monkeypatch):
    from pulli.tree import can_stream

    for i in range(5):
        lab.clone(f"r{i}")
    tree = discover(lab.root)
    set_rels(tree)
    stream = _FakeStream(isatty=True)

    monkeypatch.setattr("pulli.tree.shutil.get_terminal_size", lambda: os.terminal_size((80, 4)))
    assert can_stream(tree, flat=True, summary=True, stream=stream) is False

    monkeypatch.setattr("pulli.tree.shutil.get_terminal_size", lambda: os.terminal_size((80, 30)))
    assert can_stream(tree, flat=True, summary=True, stream=stream) is True


def test_root_repo_discovers_submodules(lab):
    """Running pulli directly on a repo that has submodules must mark them as submodules."""
    inner = lab.root / "inner"
    inner.mkdir()
    _git(inner, "init", "-q", ".")
    (inner / "x").write_text("x\n")
    _git(inner, "add", "-A")
    _git(inner, "commit", "-qm", "x")
    _git(lab.root, "init", "-q", "--bare", "inner.git")
    _git(inner, "push", "-q", str(lab.root / "inner.git"), "main")
    outer = lab.clone("outer")
    _git(outer, "-c", "protocol.file.allow=always",
         "submodule", "add", "-q", str(lab.root / "inner.git"), "sm")

    tree = discover(outer)
    set_rels(tree)
    subs = [n for n in iter_repos(tree) if n.is_submodule]
    assert [s.rel for s in subs] == ["sm"]


def test_pull_offline_not_counted_as_up_to_date_in_summary(lab):
    r = lab.clone("r")
    _git(r, "remote", "set-url", "origin", str(lab.root / "gone.git"))
    _, rc, out = actions(lab.root)
    assert rc == 0
    summary_line = [line for line in out.splitlines() if line.startswith("Pulled ")][0]
    assert "1 offline" in summary_line


def test_cli_rejects_invalid_numeric_flags():
    with pytest.raises(SystemExit) as e:
        cli.main(["--workers", "0"])
    assert e.value.code == 2
    with pytest.raises(SystemExit) as e:
        cli.main(["--timeout", "0"])
    assert e.value.code == 2
    with pytest.raises(SystemExit) as e:
        cli.main(["--max-depth", "-1"])
    assert e.value.code == 2


# ── config, find, clone + .links, name-targeted pull, completion ─────────


def test_config_set_get_unset_and_env_precedence(tmp_path, monkeypatch, capsys):
    from pulli import config

    clones = tmp_path / "clones"
    assert cli.main(["config", "set", "clones_dir", str(clones)]) == 0
    capsys.readouterr()

    assert cli.main(["config", "get", "clones_dir", "--origin"]) == 0
    out = capsys.readouterr().out.strip()
    assert out.startswith(f"{clones}\tuser:")

    # Env var overrides config.toml.
    env_clones = tmp_path / "env_clones"
    monkeypatch.setenv("PULLI_CLONES_DIR", str(env_clones))
    assert config.effective_clones_dir() == env_clones
    assert cli.main(["config", "get", "clones_dir", "--origin"]) == 0
    assert "env:PULLI_CLONES_DIR" in capsys.readouterr().out

    monkeypatch.delenv("PULLI_CLONES_DIR")
    assert config.effective_clones_dir() == clones

    # Unset falls back to canonical built-in default (still exits 0 on `get`).
    assert cli.main(["config", "unset", "clones_dir"]) == 0
    capsys.readouterr()
    assert cli.main(["config", "get", "clones_dir", "--origin"]) == 0
    assert capsys.readouterr().out.strip() == f"{config.DEFAULT_CLONES_DIR}\tdefault"

    # Invalid key rejected loudly.
    assert cli.main(["config", "set", "bogus", "1"]) == 2
    assert "unknown config key" in capsys.readouterr().err


def test_config_layered_local_override_init_and_json(tmp_path, monkeypatch, capsys):
    """Precedence: default < user config.toml < local .pulli.toml < PULLI_* env."""
    from pulli import config

    monkeypatch.delenv("PULLI_NO_LOCAL_CONFIG", raising=False)
    workspace = tmp_path / "ws"
    nested = workspace / "sub" / "proj"
    nested.mkdir(parents=True)
    monkeypatch.chdir(nested)

    # `config init` creates a valid commented canonical template; second call refuses without --force.
    assert cli.main(["config", "init"]) == 0
    capsys.readouterr()
    assert cli.main(["config", "init"]) == 1
    capsys.readouterr()
    assert cli.main(["config", "init", "--force"]) == 0
    capsys.readouterr()

    # User sets max_depth=3; workspace .pulli.toml overrides to max_depth=4; env overrides to 5.
    assert cli.main(["config", "set", "max_depth", "3"]) == 0
    capsys.readouterr()
    assert config.resolve_settings()["max_depth"].origin == "user"
    assert config.resolve_settings()["max_depth"].value == 3

    (workspace / ".pulli.toml").write_text("max_depth = 4\nlinks_dir = \".deps\"\n")
    rs = config.resolve_settings()
    assert rs["max_depth"].origin == "local"
    assert rs["max_depth"].value == 4
    assert rs["links_dir"].value == ".deps"

    monkeypatch.setenv("PULLI_MAX_DEPTH", "5")
    rs = config.resolve_settings()
    assert rs["max_depth"].origin == "env"
    assert rs["max_depth"].value == 5

    # `config list --json` exposes files and every canonical setting with origin.
    assert cli.main(["config", "list", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["settings"]["max_depth"]["value"] == 5
    assert payload["settings"]["max_depth"]["origin"] == "env"
    assert payload["files"]["local"] == str((workspace / ".pulli.toml").resolve())


def test_config_derives_clones_dir_from_root_and_accepts_sectioned_toml(tmp_path, monkeypatch):
    from pulli import config

    my_root = tmp_path / "src"
    assert cli.main(["config", "set", "root", str(my_root)]) == 0
    # When root is configured and clones_dir isn't explicitly set, derives <root>/clones.
    assert config.effective_clones_dir() == my_root / "clones"

    # Hand-authored sectioned TOML aliases are also normalized to canonical keys.
    config.config_path().write_text(
        '[clone]\ndir = "/custom/clones"\nprotocol = "ssh"\n[scan]\nmax_depth = 4\n'
    )
    rs = config.resolve_settings()
    assert rs["clones_dir"].value == "/custom/clones"
    assert rs["clone_protocol"].value == "ssh"
    assert rs["max_depth"].value == 4


def test_find_ranks_exact_prefix_substring_and_fuzzy(lab, capsys):
    lab.clone("caretcms")
    lab.clone("caretcms-jw")
    lab.clone("herdr")

    assert cli.main(["find", "caretcms", str(lab.root)]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0] == "caretcms"
    assert "caretcms-jw" in out

    # Fuzzy subsequence match: cmjw -> caretcms-jw.
    assert cli.main(["find", "-1", "--abs", "cmjw", str(lab.root)]) == 0
    hit = capsys.readouterr().out.strip()
    assert Path(hit) == (lab.root / "caretcms-jw").resolve()

    # Non-matching query exits 1 so shell `cd "$(pulli find -1 -a nope)"` fails cleanly.
    assert cli.main(["find", "zzzz_nope", str(lab.root)]) == 1


def test_pull_by_repo_name_uses_configured_root(lab, monkeypatch, capsys):
    """`pulli pull herdr` resolves a repo name under configured root/clones_dir
    and fast-forwards only that repo, leaving siblings untouched."""
    clones = lab.root / "clones"
    clones.mkdir()
    herdr = clones / "herdr"
    other = clones / "other"
    _git(lab.root, "clone", "-q", str(lab.bare), "clones/herdr")
    _git(lab.root, "clone", "-q", str(lab.bare), "clones/other")
    lab.advance_upstream()
    _git(herdr, "fetch", "-q")
    _git(other, "fetch", "-q")
    other_before = lab.head(other)

    monkeypatch.setenv("PULLI_ROOT", str(lab.root))
    assert cli.main(["pull", "--no-fetch", "herdr"]) == 0
    out = capsys.readouterr().out
    assert "clones/herdr" in out
    assert "pulled" in out
    assert (herdr / "b.md").exists()
    assert lab.head(other) == other_before  # sibling untouched


def test_clone_into_clones_dir_and_link_into_dot_links(lab, tmp_path, monkeypatch, capsys):
    clones_dir = tmp_path / "my-clones"
    project = tmp_path / "my-project"
    project.mkdir()
    monkeypatch.setenv("PULLI_CLONES_DIR", str(clones_dir))

    # Clone local bare repo into clones_dir and symlink into project/.links/.
    assert cli.main(["clone", str(lab.bare), "demo", "--link", str(project)]) == 0
    out = capsys.readouterr().out
    assert "cloned" in out and "linked" in out
    dest = clones_dir / "demo"
    link = project / ".links" / "demo"
    assert (dest / ".git").exists()
    assert link.is_symlink()
    assert link.resolve() == dest.resolve()

    # Re-running is idempotent (already cloned + already linked).
    assert cli.main(["clone", str(lab.bare), "demo", "--link", str(project)]) == 0
    out2 = capsys.readouterr().out
    assert "already cloned" in out2 and "already linked" in out2


def test_clone_shorthand_expansion():
    from pulli.clone import expand_repo_url, repo_name_from_url

    assert expand_repo_url("devskale/pulli") == "https://github.com/devskale/pulli.git"
    assert expand_repo_url("devskale/pulli", protocol="ssh") == "git@github.com:devskale/pulli.git"
    assert repo_name_from_url("git@github.com:devskale/pulli.git") == "pulli"
    assert repo_name_from_url("https://github.com/devskale/pulli/") == "pulli"


def test_completion_scripts_and_dynamic_completer(lab, monkeypatch, capsys):
    lab.clone("alpha")
    lab.clone("beta")
    monkeypatch.setenv("PULLI_ROOT", str(lab.root))

    assert cli.main(["_complete", "al"]) == 0
    assert capsys.readouterr().out.splitlines() == ["alpha"]

    assert cli.main(["_complete", "--describe", "be"]) == 0
    desc = capsys.readouterr().out.strip()
    assert desc.startswith("beta:")

    for shell in ("zsh", "bash", "fish"):
        assert cli.main(["completion", shell, "--with-cd"]) == 0
        script = capsys.readouterr().out
        assert "pulli _complete" in script
        assert "pcd" in script


# ── targeting, config edits, clone identity, worktrees ───────────────────


def _behind(lab, *names: str) -> dict[str, Path]:
    repos = {}
    for name in names:
        (lab.root / name).parent.mkdir(parents=True, exist_ok=True)
        repos[name] = lab.clone(name)
    lab.advance_upstream()
    return repos


def test_pull_by_exact_name_leaves_fuzzy_matches_alone(lab, monkeypatch, capsys):
    """`pulli pull pi` used to pull every repo with a p…i in its path."""
    repos = _behind(lab, "clones/pi", "clones/pip-tools", "private-infra")
    monkeypatch.setenv("PULLI_ROOT", str(lab.root))
    assert cli.main(["pull", "pi"]) == 0
    assert (repos["clones/pi"] / "b.md").exists()
    assert not (repos["clones/pip-tools"] / "b.md").exists()
    assert not (repos["private-infra"] / "b.md").exists()


def test_pull_by_ambiguous_name_is_refused(lab, monkeypatch, capsys):
    repos = _behind(lab, "clones/pip-tools", "private-infra", "x/same", "y/same")
    monkeypatch.setenv("PULLI_ROOT", str(lab.root))
    for name in ("pi", "same"):  # several fuzzy hits; several exact ones
        for extra in ([], ["--json"]):
            assert cli.main(["pull", name, *extra]) == 2
            captured = capsys.readouterr()
            assert "matches 2 repos" in captured.err
            assert captured.out == ""
    assert not any((r / "b.md").exists() for r in repos.values())


def test_pull_by_unique_fuzzy_name_and_match_filter(lab, monkeypatch, capsys):
    repos = _behind(lab, "clones/pip-tools", "clones/pip-extra", "clones/other")
    monkeypatch.setenv("PULLI_ROOT", str(lab.root))
    assert cli.main(["pull", "othr"]) == 0
    assert (repos["clones/other"] / "b.md").exists()
    assert not (repos["clones/pip-tools"] / "b.md").exists()
    # --match stays a filter: it pulls all it matches.
    assert cli.main(["pull", "--match", "pip"]) == 0
    assert (repos["clones/pip-tools"] / "b.md").exists()
    assert (repos["clones/pip-extra"] / "b.md").exists()


def test_exact_name_in_later_root_beats_fuzzy_hit_in_first(lab, monkeypatch, capsys):
    repos = _behind(lab, "code/hyper-editor", "ext/team/hed")
    monkeypatch.setenv("PULLI_ROOT", str(lab.root / "code"))
    monkeypatch.setenv("PULLI_CLONES_DIR", str(lab.root / "ext"))
    assert cli.main(["--no-fetch", "hed"]) == 0
    assert "team/hed" in capsys.readouterr().out
    assert cli.main(["pull", "--json", "hed"]) == 0
    rows = [json.loads(x) for x in capsys.readouterr().out.splitlines()]
    assert [r["path"] for r in rows if "path" in r] == ["team/hed"]
    assert cli.main(["pull", "hed"]) == 0
    assert (repos["ext/team/hed"] / "b.md").exists()
    assert not (repos["code/hyper-editor"] / "b.md").exists()


@pytest.mark.parametrize("content", [b'root = "/x"\nworkers = = 3\n', b'root = "\xff"\n'])
def test_config_edit_refuses_an_unparsable_file(content, capsys):
    """A syntax error used to read as an empty file — and wipe it."""
    from pulli import config

    path = config.config_path()
    path.write_bytes(content)
    for argv in (["set", "max_depth", "3"], ["unset", "root"]):
        assert cli.main(["config", *argv]) == 2
        assert "cannot edit" in capsys.readouterr().err
        assert path.read_bytes() == content


def test_config_set_and_unset_keep_everything_else(capsys):
    from pulli import config

    path = config.config_path()
    before = (
        '# my notes\nroot = "/a#b"  # work\nmystery = [1, 2]\n\n'
        '[scan]\n# deep\nmax_depth = 4\nworkers = 2\n'
    )
    path.write_text(before)
    assert cli.main(["config", "set", "root", "/new"]) == 0
    assert path.read_text() == before.replace("/a#b", "/new")
    # A new key goes above the first table, where it is still top-level.
    assert cli.main(["config", "set", "timeout", "5"]) == 0
    assert config.resolve_settings()["timeout"].value == 5
    assert cli.main(["config", "unset", "timeout"]) == 0
    assert path.read_text() == before.replace("/a#b", "/new")
    # A sectioned spelling is unset too.
    assert cli.main(["config", "unset", "max_depth"]) == 0
    assert config.resolve_settings()["max_depth"].origin == "default"
    assert "# deep" in path.read_text() and "workers = 2" in path.read_text()


def test_config_set_keeps_the_init_template(capsys):
    from pulli import config

    assert cli.main(["config", "init"]) == 0
    template = config.config_path().read_text()
    assert cli.main(["config", "set", "max_depth", "3"]) == 0
    text = config.config_path().read_text()
    assert "# max_depth = 2\nmax_depth = 3\n" in text
    assert cli.main(["config", "unset", "max_depth"]) == 0
    assert config.config_path().read_text().split() == template.split()


def test_config_set_refuses_what_it_cannot_edit_safely(capsys):
    from pulli import config

    path = config.config_path()
    before = 'root = """\n/multi"""\n'
    path.write_text(before)
    assert cli.main(["config", "set", "root", "/new"]) == 2
    assert path.read_text() == before
    assert cli.main(["config", "set", "timeout", "nan"]) == 2


def test_clone_refuses_a_different_repo_of_the_same_name(tmp_path, monkeypatch, capsys):
    """`clone o2/repo --link` used to link o1's checkout and exit 0."""
    for owner in ("o1", "o2"):
        d = tmp_path / owner / "repo"
        d.mkdir(parents=True)
        _git(d, "init", "-q", ".")
        _git(d, "commit", "-q", "--allow-empty", "-m", owner)
    monkeypatch.setenv("PULLI_CLONES_DIR", str(tmp_path / "clones"))
    project = tmp_path / "project"
    assert cli.main(["clone", str(tmp_path / "o1/repo")]) == 0
    capsys.readouterr()
    for extra in ([], ["--dry-run"]):
        assert cli.main(["clone", str(tmp_path / "o2/repo"), "--link", str(project), *extra]) == 1
        assert "different repo" in capsys.readouterr().err
    assert not project.exists()
    assert cli.main(["clone", str(tmp_path / "o2/repo"), "repo2", "--link", str(project)]) == 0
    assert _git(project / ".links/repo2", "log", "--format=%s") == "o2"


def test_same_repo_across_url_spellings():
    from pulli.clone import _same_repo

    https = "https://github.com/Owner/Repo.git"
    for other in (
        "git@github.com:owner/repo", "ssh://git@github.com/owner/repo.git",
        "ssh://git@ssh.github.com:443/owner/repo.git",
        "https://user:tok@github.com/owner/repo/", "git@gh-work:owner/repo.git",
    ):
        assert _same_repo(https, other), other
    for other in ("https://github.com/other/repo", "https://gitlab.com/owner/repo", "/owner/repo"):
        assert not _same_repo(https, other), other


@pytest.mark.parametrize("streaming", [False, True])
def test_worktrees_of_one_repo_are_fetched_once(lab, monkeypatch, streaming):
    """Parallel fetches of linked worktrees raced for the same ref locks and
    the losers were reported offline."""
    import pulli.status as status

    main = lab.clone("wt/m")
    for i in range(3):
        _git(main, "worktree", "add", "-q", "--track", "-b", f"b{i}", f"../w{i}", "origin/main")
    # A worktree tracking another remote still needs its own fetch.
    _git(main, "remote", "add", "other", str(lab.bare))
    _git(main, "fetch", "-q", "other")
    _git(main, "worktree", "add", "-q", "--track", "-b", "o", "../w-other", "other/main")
    lab.advance_upstream()

    fetches = []
    real = status.run_git

    def counting(repo, *args, **kw):
        if args[0] == "fetch":
            fetches.append(repo.name)
        return real(repo, *args, **kw)

    monkeypatch.setattr(status, "run_git", counting)
    tree = discover(lab.root / "wt")
    set_rels(tree)
    nodes = list(iter_repos(tree))
    assert len(nodes) == 5
    if streaming:
        assert status.fetch_and_status(nodes, quiet=True) == []
    else:
        assert fetch_all(nodes, quiet=True) == []
        collect_status(tree)
    assert [n.behind for n in nodes] == [1] * 5
    assert len(fetches) == 2


@pytest.mark.parametrize("content", [
    b"max_depth = []\n", b"max_depth = inf\n", b"workers = nan\n", b"timeout = {}\n",
    b"timeout = [1]\n", b'root = "\xff"\n',
])
def test_invalid_config_values_fall_back_instead_of_crashing(content, lab, capsys):
    from pulli import config

    lab.clone("a")
    config.config_path().write_bytes(content)
    assert all(rs.origin == "default" for rs in config.resolve_settings().values())
    for argv in (["config", "list"], ["--no-fetch", "--json", str(lab.root)]):
        assert cli.main(argv) == 0
        captured = capsys.readouterr()
        assert captured.err.count("pulli: ignoring") == 1  # said once, on stderr
        assert "ignoring" not in captured.out


def test_config_set_names_the_expected_type(capsys):
    assert cli.main(["config", "set", "max_depth", "abc"]) == 2
    assert "max_depth must be an integer" in capsys.readouterr().err
    assert cli.main(["config", "set", "timeout", "abc"]) == 2
    assert "timeout must be a number" in capsys.readouterr().err


def test_display_url_keeps_logins_and_drops_secrets():
    from pulli.clone import _display_url

    for url, shown in (
        ("https://u:SECRET@h.example/a/b", "https://h.example/a/b"),
        ("https://SECRET@h.example/a/b", "https://h.example/a/b"),
        ("ssh://git:SECRET@h.example:22/a/b", "ssh://h.example:22/a/b"),
        ("ssh://git@h.example/a/b", "ssh://git@h.example/a/b"),
        ("git@h.example:a/b.git", "git@h.example:a/b.git"),
        ("https://h.example/a/b@v1", "https://h.example/a/b@v1"),
        ("/local/a@b", "/local/a@b"),
    ):
        assert _display_url(url) == shown


def test_clone_never_prints_credentials(tmp_path, capfd):
    """Neither pulli's lines nor git's own error (port 1 refuses at once)."""
    base = ["--into", str(tmp_path / "c")]
    assert cli.main(["clone", "https://u:SECRET@127.0.0.1:1/a/b", "--dry-run", *base]) == 0
    assert cli.main(["clone", "https://u:SECRET@127.0.0.1:1/a/b", *base]) == 1
    assert cli.main(["clone", "https://u:SECRET@127.0.0.1:1/", *base]) == 2
    captured = capfd.readouterr()
    assert "127.0.0.1:1/a/b" in captured.out
    assert "SECRET" not in captured.out + captured.err


def test_config_warning_names_the_source(monkeypatch, capsys):
    from pulli import config

    config.config_path().write_text("workers = 0\n[scan]\nmax_depth = -1\n")
    monkeypatch.setenv("PULLI_TIMEOUT", "soon")
    assert cli.main(["config", "get", "workers"]) == 0
    captured = capsys.readouterr()
    assert captured.out.strip() == "8"
    path = config.config_path()
    assert f"ignoring workers in {path}: workers must be >= 1" in captured.err
    assert f"ignoring [scan] max_depth in {path}" in captured.err
    assert "ignoring PULLI_TIMEOUT: timeout must be a number" in captured.err
    # Tab completion must stay silent.
    assert cli.main(["_complete", "x"]) == 0
    assert capsys.readouterr().err == ""


def test_tree_shows_only_what_the_filter_kept(lab, capsys):
    """`--tree -m aa` drew unchecked repos with a green "nothing to do" dot,
    and `--tree --behind` ignored the filter."""
    lab.clone("current")
    (lab.root / "grp").mkdir()
    lab.clone("grp/outer")
    lab.clone("grp/outer/inner")
    lab.advance_upstream()
    _git(lab.root / "current", "pull", "-q")
    # inner makes outer untracked-only; pull outer so only inner is behind.
    _git(lab.root / "grp/outer", "pull", "-q")

    for argv in (["-m", "inner"], ["--behind"]):
        # `upstream` (the lab's own work repo) has no upstream: never behind.
        assert cli.main(["--tree", "--max-depth", "4", *argv, str(lab.root)]) == 0
        lines = capsys.readouterr().out.splitlines()[1:]
        assert [x.split("── ")[1].split("  ")[0] for x in lines] == ["grp/", "outer/", "inner"]
        assert "↓1" in lines[2]
        assert "●" not in "".join(lines)

    assert cli.main(["--tree", "--no-fetch", "--behind", str(lab.root / "current")]) == 0
    assert "No repos behind" in capsys.readouterr().out
    # Without a filter the tree stays complete.
    assert cli.main(["--tree", "--no-fetch", str(lab.root)]) == 0
    assert "current" in capsys.readouterr().out

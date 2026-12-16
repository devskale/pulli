"""Clone a repo into the configured clones directory (and optionally link it).

Supports full git URLs and GitHub `owner/repo` shorthand. With `--link`,
also symlinks the cloned checkout into `.links/<name>` of the current
working directory (or a specified project directory) — matching the common
workspace layout where shared checkouts live once under `~/code/clones`
and projects link to them.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlparse

from .config import effective_clones_dir, resolve_settings
from .status import git_env
from .style import BOLD, CYAN, DIM, GREEN, RED, YELLOW, Colorizer

# GitHub-style `owner/repo` shorthand (no scheme, no colon, no leading dot/slash).
_SHORTHAND_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


def expand_repo_url(spec: str, *, protocol: str = "https") -> str:
    """Expand `owner/repo` shorthand into a cloneable URL; pass URLs/paths through."""
    s = spec.strip()
    if "://" in s or s.startswith(("git@", "/", "~", "./", "../")):
        return s
    # Local existing path (e.g. a bare repo in a relative dir) wins over shorthand.
    if Path(s).exists():
        return s
    if _SHORTHAND_RE.match(s):
        clean = s[:-4] if s.endswith(".git") else s
        if protocol == "ssh":
            return f"git@github.com:{clean}.git"
        return f"https://github.com/{clean}.git"
    return s


def repo_name_from_url(url: str) -> str:
    """Derive the local directory name from a repo URL or path."""
    s = url.strip().rstrip("/")
    if "://" in s:
        path = urlparse(s).path.rstrip("/")
    elif ":" in s and not Path(s).exists():
        path = s.split(":", 1)[1].rstrip("/")
    else:
        path = s
    name = path.rsplit("/", 1)[-1]
    if name.endswith(".git"):
        name = name[:-4]
    return name


def _create_link(
    target: Path,
    project_dir: Path,
    name: str,
    *,
    links_dir_name: str = ".links",
    dry_run: bool,
    C: Colorizer,
) -> int:
    """Symlink `<project_dir>/<links_dir_name>/<name> -> target` safely (never clobber)."""
    links_dir = project_dir if project_dir.name == links_dir_name else project_dir / links_dir_name
    link_path = links_dir / name
    resolved_target = target.resolve() if target.exists() else target.absolute()

    if link_path.is_symlink():
        try:
            if link_path.resolve(strict=True) == resolved_target:
                print(f"  {C('●', GREEN)} already linked: {link_path} -> {resolved_target}")
                return 0
        except (OSError, RuntimeError):
            pass
        print(
            f"pulli: {link_path} already exists and points elsewhere — not overwriting.",
            file=sys.stderr,
        )
        return 1
    if link_path.exists():
        print(
            f"pulli: {link_path} already exists and is not a symlink — not overwriting.",
            file=sys.stderr,
        )
        return 1

    if dry_run:
        print(f"  {C('→', CYAN)} would link {link_path} -> {resolved_target}")
        return 0

    links_dir.mkdir(parents=True, exist_ok=True)
    os.symlink(resolved_target, link_path)
    print(f"  {C('✓', GREEN)} linked {link_path} -> {resolved_target}")
    return 0


def clone_repo(
    spec: str,
    *,
    name: str | None = None,
    into: str | None = None,
    link: str | bool = False,
    depth: int | None = None,
    dry_run: bool = False,
    use_color: bool = True,
) -> int:
    """Clone `spec` into the configured clones dir (default ~/code/clones).

    If the destination already exists as a git repo, leaves it intact (and
    still creates the `.links/` symlink when `--link` is passed).
    """
    C = Colorizer(use_color)
    resolved = resolve_settings()
    protocol = str(resolved["clone_protocol"].value)
    links_dir_name = str(resolved["links_dir"].value)
    url = expand_repo_url(spec, protocol=protocol)
    repo_name = (name or repo_name_from_url(url)).strip()
    if not repo_name or "/" in repo_name or repo_name in (".", ".."):
        print(f"pulli: could not determine a valid folder name from {spec!r}", file=sys.stderr)
        return 2

    clones_root = effective_clones_dir(into, resolved)
    dest = clones_root / repo_name

    if dest.exists():
        if (dest / ".git").exists():
            print(f"  {C('●', GREEN)} already cloned: {dest}")
        else:
            print(
                f"pulli: destination already exists and is not a git repo: {dest}",
                file=sys.stderr,
            )
            return 1
    elif dry_run:
        print(C("Dry run — no clone performed.", BOLD))
        print(f"  {C('↓', CYAN)} would clone {url} {C('→', DIM)} {dest}")
    else:
        clones_root.mkdir(parents=True, exist_ok=True)
        cmd = ["git", "clone"]
        if depth is not None:
            cmd.extend(["--depth", str(depth)])
        cmd.extend([url, str(dest)])
        print(f"  {C('↓', CYAN)} cloning {url} {C('→', DIM)} {dest}")
        try:
            r = subprocess.run(cmd, env=git_env())
        except FileNotFoundError:
            print("pulli: git executable not found", file=sys.stderr)
            return 1
        if r.returncode != 0:
            print(f"  {C('✗', RED)} git clone failed (exit {r.returncode})", file=sys.stderr)
            return 1
        print(f"  {C('✓', GREEN)} cloned {dest}")

    if link:
        project_dir = Path.cwd() if link is True else Path(link).expanduser().absolute()
        rc = _create_link(
            dest, project_dir, repo_name,
            links_dir_name=links_dir_name,
            dry_run=dry_run, C=C,
        )
        if rc != 0:
            return rc
    elif not dry_run and not dest.exists():
        print(C(f"warning: expected checkout at {dest}", YELLOW), file=sys.stderr)

    return 0

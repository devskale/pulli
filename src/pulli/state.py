"""RepoState — one classifier, one precedence, every consumer a lookup.

"What state is this repo in?" used to be decided five times (pull's
_classify, cli's _needs_attention, tree's _line_color and _status_glyph,
cli's _summary counts), each with its own subtly different precedence —
and tree and pull could genuinely disagree about the same repo.

Now there is one precedence table, and it is pull.py's (the safety-
relevant one): a repo is classified by the first rule that matches.

    error        → BROKEN        report, skip, exit non-zero
    operation    → BUSY          report, skip
    diverged     → DIVERGED      report, skip (ff impossible)
    dirty-tracked→ DIRTY         report, skip (commit or stash first)
    behind       → PULLABLE      fast-forward to upstream
                   (untracked-only dirty does not block a pull)
    ahead        → AHEAD         note: push when you like
    otherwise    → CURRENT       listed, nothing to do

Every derived view — glyph, line color, attention filter, report bucket,
summary count — is a lookup on this enum, so the views can no longer
disagree with each other or with what pull actually does.

`view()` is the one place a repo becomes a picture. The glyph names the
kind of action the state asks for, and it is the same in the tree, the flat
list and the pull report:

    ●  nothing to do          ↓  pull            ↑  push
    ↕  decide (merge/rebase)  ◐  look            ✗  fix
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from .discovery import RepoNode
from .style import CYAN, GREEN, RED, YELLOW


class RepoState(Enum):
    BROKEN = "broken"          # git itself failed on this repo
    BUSY = "busy"              # merge/rebase/bisect in progress
    DIVERGED = "diverged"      # ahead *and* behind — ff impossible
    DIRTY = "dirty"            # tracked changes — pull would clobber
    PULLABLE = "pullable"      # behind only — fast-forward to upstream
    AHEAD = "ahead"            # commits not pushed
    CURRENT = "current"        # nothing to do


def classify(node: RepoNode) -> RepoState:
    """The one precedence table. First match wins."""
    if node.error:
        return RepoState.BROKEN
    if node.operation:
        return RepoState.BUSY
    behind, ahead = node.behind or 0, node.ahead or 0
    if behind and ahead:
        return RepoState.DIVERGED
    if node.dirty and not node.untracked_only:
        return RepoState.DIRTY
    if behind:
        return RepoState.PULLABLE
    if ahead:
        return RepoState.AHEAD
    return RepoState.CURRENT


# ── derived views: lookups, not logic ────────────────────────────────────


def _listing(files: list[str]) -> str:
    """`(a.md, b.txt, +2 more)` — the changed files, at most four."""
    shown = files[:4]
    more = len(files) - len(shown)
    return "(" + ", ".join(shown) + (f", +{more} more" if more > 0 else "") + ")"


@dataclass(frozen=True)
class View:
    """How one repo is drawn.

    `glyph` names the action the state asks for; `label` spells it out
    where the glyph alone does not (diverged, dirty, an operation in
    progress, offline); `detail` is dim text right after the label (the
    changed files); `note` is a dim column of its own (untracked files).
    """
    glyph: str
    color: str
    label: str = ""
    note: str = ""
    detail: str = ""


def view(node: RepoNode) -> View:
    """The picture of one repo — identical in every output pulli has."""
    state = classify(node)
    untracked = f"untracked {len(node.dirty_files)}" if node.untracked_only else ""
    # Tracked changes matter wherever they block a human decision (a merge
    # on top of them needs them handled first).
    changes = ""
    if node.dirty and not node.untracked_only:
        changes = _listing(node.dirty_files)
    if state is RepoState.BROKEN:
        return View("✗", RED, node.error or "error")
    if state is RepoState.BUSY:
        return View("◐", YELLOW, node.operation or "operation in progress",
                    detail=changes)
    if state is RepoState.DIVERGED:
        return View("↕", YELLOW, "diverged", note=untracked, detail=changes)
    if state is RepoState.DIRTY:
        return View("◐", YELLOW, f"dirty {len(node.dirty_files)}",
                    detail=_listing(node.dirty_files))
    if state is RepoState.PULLABLE:
        return View("↓", CYAN, "", note=untracked)
    if state is RepoState.AHEAD:
        return View("↑", CYAN, "", note=untracked)
    if node.fetch_failed:
        # Nothing to do by the local refs — but they may be stale, and the
        # green dot of "in sync" would be a claim this run could not check.
        return View("◐", YELLOW, f"offline — {node.fetch_reason or 'unreachable'}")
    return View("●", GREEN, "", note=untracked)


#: Whole-line highlight for actionable rows, None for quiet rows. Every
#: state that needs the human gets one: behind (pull me) in cyan, the ones
#: only a human can resolve (commit, merge, finish, fix) in yellow and red.
#: A repo that is merely ahead is quiet — pushing is optional.
_LINE_COLORS: dict[RepoState, str | None] = {
    RepoState.BROKEN: RED,
    RepoState.BUSY: YELLOW,
    RepoState.DIVERGED: YELLOW,
    RepoState.DIRTY: YELLOW,
    RepoState.PULLABLE: CYAN,
    RepoState.AHEAD: None,
    RepoState.CURRENT: None,
}


def line_color(node: RepoNode) -> str | None:
    """Whole-line highlight color, or None for a quiet row."""
    return _LINE_COLORS[classify(node)]


def needs_attention(node: RepoNode) -> bool:
    """A repo the user should look at: anything that is not CURRENT."""
    return classify(node) is not RepoState.CURRENT


#: Report order: what needs attention first. Tie-break on display path.
_RANKS: dict[RepoState, int] = {
    RepoState.BROKEN: 0,
    RepoState.BUSY: 1,
    RepoState.DIVERGED: 2,
    RepoState.PULLABLE: 3,
    RepoState.DIRTY: 4,
    RepoState.AHEAD: 5,
    RepoState.CURRENT: 6,
}


def sort_key(node: RepoNode) -> tuple[int, str]:
    return (_RANKS[classify(node)], node.rel)

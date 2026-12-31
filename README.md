<div align="center">

# pulli

**Discover git repositories under a directory, inspect their status, and fast-forward the ones behind upstream.**

[![PyPI](https://img.shields.io/pypi/v/pulli?style=flat-square&logo=pypi&logoColor=white)](https://pypi.org/project/pulli/)
[![Python](https://img.shields.io/pypi/pyversions/pulli?style=flat-square&logo=python&logoColor=white)](https://pypi.org/project/pulli/)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg?style=flat-square)](LICENSE)
[![Install with uvx](https://img.shields.io/badge/run-uvx_pulli-7c3aed?style=flat-square)](#once-without-installing-uvx)

[Install](#install) · [Usage](#usage)

</div>

---

Discover git repositories under a directory, show their status, and
fast-forward the ones that are behind upstream.

## Install

### Permanently (on your PATH)

```bash
uv tool install pulli
# or
pipx install pulli
```

Both put `pulli` on your PATH (`~/.local/bin/pulli`). After that just run
`pulli`.

### Once, without installing (`uvx`)

```bash
uvx pulli
uvx pulli ~/code
```

`uvx` fetches `pulli` from PyPI into a temporary cache and runs it
immediately — no permanent install, no PATH entry. Great for a one-off run
or to try it out. `uv run --from pulli pulli` does the same thing inside a
`uv run` context.

### From Git / a dev checkout

```bash
uv tool install git+https://github.com/devskale/pulli
# or, for a local checkout (development)
cd ~/code/pulli
uv tool install --force .
```

## Usage

```bash
pulli                          # status list of configured root (or current dir)
pulli ~/code                   # status list of ~/code  (= `pulli tree ~/code`)
pulli --no-fetch ~/code        # flags may come before or after the path
pulli pull                     # pull the repos that are behind
pulli pull herdr               # pull a repo by name under your configured root
pulli pull --dry-run ~/code    # show what would be pulled, don't pull
pulli find caretcms            # fast offline repo search
pulli clone owner/repo --link  # clone into clones_dir and link into ./.links/
```

### `tree` (default)

By default `pulli` prints a **flat list of the repos only** — one line per
repo, sorted by path — with no directory scaffolding and no `node_modules`/
`.claude`/`dist` noise. Pass `--tree` for the full directory tree instead.

| flag | effect |
| --- | --- |
| `--tree` | show the full directory tree instead of the flat repo list; with a filter, only the matching repos and the dirs leading to them |
| `--behind` | only the repos that need a pull |
| `--attention` | only dirty / diverged / behind / broken repos — what needs you first |
| `-m`, `--match Q` | only repos whose name or path matches `Q` (substring or fuzzy) |
| `--no-summary` | omit the one-line summary under the list |
| `--no-fetch` | don't fetch remotes before showing status |
| `--no-symlinks` | don't follow symlinks (default: follow, marked) |
| `--max-depth N` | limit recursion (default: 2). Repos the limit hides are named in a note |
| `--timeout S` | seconds a fetch may take before it is abandoned (default: 10) |
| `--workers N` | fetches run this many at a time (default: 8) |
| `-v`, `--verbose` | list the incoming commits under each behind repo |
| `--no-color` | disable ANSI colours (also implied off a TTY, by `NO_COLOR`, or `TERM=dumb`) |
| `--json` | one JSON object per line, for scripts |

`pulli --examples` prints a cheat sheet of common invocations.

The list ends with a one-line summary (`63 repos · 17 behind · 3 diverged …`),
so a scan answers "how are my repos doing?" without counting lines.

Fetches run in parallel, each bounded by `--timeout`. If you are offline (on
a train) unreachable remotes are reported as `offline` and the list still
renders — every one of them costs one timeout, so `--timeout 2` is the quick
way out when nothing is reachable. On a real terminal the list appears
immediately with a `…` per repo and fills in as statuses arrive; a spinner
on stderr counts the fetches. Piped or captured output has neither, and
stays byte-clean. Ctrl-C exits with 130 and one line, not a traceback.

### `find`

Fast, offline repo search (discovery only — no `git status`, no network):

```bash
pulli find                    # list all repos under configured root / clones_dir
pulli find caretcms           # substring or fuzzy match (e.g. `cmjw` → clones/caretcms-jw)
pulli find -1 --abs herdr     # print top match as an absolute path
cd "$(pulli find --abs | fzf)"
```

You can also pass a repo name directly to `pulli <name>` or `pulli pull <name>` from any directory once `root` or `clones_dir` is configured. `pulli pull <name>` acts on exactly one repo: the one with that name, else the only fuzzy match. If several qualify it lists them and pulls nothing; `--match` pulls every match.

### `clone`

Clone a repo into your configured clones directory (default `~/code/clones`), optionally symlinking it into a project's `.links/` folder:

```bash
pulli clone owner/repo                 # clones into ~/code/clones/repo
pulli clone owner/repo --link          # ... and symlinks ./.links/repo -> ~/code/clones/repo
pulli clone owner/repo --link ~/proj   # ... and symlinks ~/proj/.links/repo
pulli clone https://... --into ~/dir   # override destination folder
```

If the repo is already cloned in `clones_dir`, `pulli clone` leaves it untouched and still creates the `.links/` symlink when `--link` is given. If the folder holds a *different* repo, it stops with an error; pass another folder name.

### `config`

Canonical settings follow the standard 5-layer precedence (highest to lowest):

1. CLI flags / positional arguments
2. Environment variables (`PULLI_<KEY>`, plus `PULLI_CONFIG`)
3. Workspace-local `.pulli.toml` (nearest file walking up from cwd)
4. User config (`$XDG_CONFIG_HOME/pulli/config.toml`, default `~/.config/pulli/config.toml`)
5. Built-in canonical defaults

| key | env var | default | meaning |
| --- | --- | --- | --- |
| `root` | `PULLI_ROOT` | `.` | default scan/search root when no path is given |
| `clones_dir` | `PULLI_CLONES_DIR` | `~/code/clones` | destination for `pulli clone` (derives `<root>/clones` if `root` is set) |
| `links_dir` | `PULLI_LINKS_DIR` | `.links` | subdirectory name used by `pulli clone --link` |
| `clone_protocol` | `PULLI_CLONE_PROTOCOL` | `https` | `https` or `ssh` for `owner/repo` shorthand |
| `max_depth` | `PULLI_MAX_DEPTH` | `2` | default `--max-depth` |
| `timeout` | `PULLI_TIMEOUT` | `10` | default fetch timeout (seconds) |
| `workers` | `PULLI_WORKERS` | `8` | default parallel workers |
| `follow_symlinks` | `PULLI_FOLLOW_SYMLINKS` | `true` | follow symlinks by default |

```bash
pulli config                           # show every canonical setting + its origin
pulli config --json                    # machine-readable settings + origins
pulli config init                      # scaffold commented ~/.config/pulli/config.toml
pulli config edit                      # open config in $VISUAL / $EDITOR
pulli config set root ~/code           # persist user setting
pulli config set --local max_depth 3   # persist workspace override in ./.pulli.toml
pulli config get clones_dir --origin   # show effective value and where it came from
pulli config unset root
```

`set` and `unset` change only the one line and keep comments; a file with a syntax error is left untouched.

Invalid values are ignored with a note on stderr; the next layer's value applies.

### `completion`

Native shell tab-completion for subcommands, flags, and your discovered repo names:

```bash
# zsh (~/.zshrc)
eval "$(pulli completion zsh --with-cd)"

# bash (~/.bashrc)
eval "$(pulli completion bash --with-cd)"

# fish (~/.config/fish/config.fish)
pulli completion fish --with-cd | source
```

`--with-cd` also adds a tab-completed `pcd [query]` function to jump directly into any repo (using `fzf` when called with no arguments).

### `update`

Checks PyPI and upgrades pulli itself — the installer that owns the binary
(`uv tool` or `pipx`) decides the upgrade command.

```bash
pulli update            # upgrade to the latest PyPI release
pulli update --check   # show what would be updated, change nothing
```

`pulli --version` also reports when a newer release exists. Only `--version`
asks PyPI; the answer is cached for a day, and no other command ever
checks.

### `pull`

| flag | effect |
| --- | --- |
| `--dry-run` | decide and report, change nothing |
| `--no-fetch` | use local refs only — no network at all; may be stale |
| `--timeout S`, `--workers N` | as above |
| `-v`, `--verbose` | list the new commits under each pulled repo |
| `--json` | the same decision as data; implies `--dry-run` |
| `--no-color`, `--no-symlinks`, `--max-depth` | as above |

Fetches every repo first, then fast-forwards the ones that are behind — with
`git merge --ff-only <upstream>` on the tracking ref the fetch just
updated.

## What `pull` does and does not touch

Every rule below is a **skip, never a force** — pulli will not destroy or
corrupt work to make progress.

| repo state | action |
| --- | --- |
| behind upstream, clean | fast-forward to upstream |
| behind upstream, **untracked files only** | fast-forward — untracked files do not block it (marked `untracked N` instead of `dirty N`) |
| up to date | listed (`● repo  up to date`) — the report is the inventory: every checked repo is named |
| ahead only | nothing — local commits need a *push*, not a pull |
| uncommitted changes (tracked) | skipped, with the way out: *commit or stash, then pulli pull again* |
| diverged (ahead **and** behind) | skipped — a fast-forward is impossible; merge or rebase is your call |
| merge / rebase / bisect in progress | skipped, reported — never touched |
| no upstream (detached HEAD, no remote) | nothing to pull |
| remote unreachable | reported as `offline`; **not** a failure |
| broken repo | reported; exit code 1 |

`--ff-only` is the important part: a plain `git pull` can *create* a merge
commit (and a merge conflict) in a repo you never touched. pulli merges the
tracking ref with `--ff-only`, which refuses instead. It also means the pull
itself is local: `--no-fetch` really is offline, and a repo whose remote is
unreachable still fast-forwards to the state your last fetch brought.

Untracked files are kept, and a fast-forward cannot overwrite them: git
refuses when an incoming commit would add a file you have untracked, and
pulli reports that as a failed pull — nothing is lost either way.

Exit code is `0` when nothing needs you, `1` on a broken repo or a failed
pull. Being offline is not a failure.

```
$ pulli pull --dry-run ~/code
  ◐ klark0            ↓0 ↑0  merge in progress  skipping pull — finish it first
  ↕ aiuis/pi-gui      ↓4 ↑2  diverged  needs merge or rebase — pulli leaves that to you
  ◐ www/chopdok       ↓5 ↑0  dirty 1 (MERGE-REVIEW.md)  skipping pull — commit or stash, then pulli pull again
  ↑ throway           ↓0 ↑1  ahead, not pushed
  ● clones/herdr      ↓0 ↑0  up to date

Dry run — no pulls performed.
  ↓ chopdok           ↓5 ↑0  would pull

Would pull 1 repo(s).
```

## What the output shows

### Flat list (default)

```
aiuis/aiui             ◐  ↓0 ↑2    dirty 19 (AGENTS.md, ideas.md, +17 more)  main  devskale/aiui
clones/caretcms-jw     ↓  ↓11 ↑0   main  devskale/caretcms
clones/caretcms        ●  ↓0 ↑0    fix/stale-draft-render-guard  devskale/caretcms
kontext.one            ↕  ↓3 ↑26   diverged  main  devskale/kontext.one
```

Each row is `path  glyph  ↓behind ↑ahead  state  branch  remote`, sorted by
path. The state comes first and the remote's name last: a terminal too
narrow for a row loses the least important end of it, not the state. The
path is never dimmed; the remote is. Rows that need you are highlighted as
a whole line — behind in cyan, the states only a human can resolve in
yellow or red.

### Tree (`--tree`)

```
~/code
├── clones/
│   ├── herdr    ●  ↓0  ↑0   master  ogulcancelik/herdr
│   ├── pi       ↓  ↓33 ↑0   main    earendil-works/pi
│   └── gogcli   ◐  ↓0  ↑0   dirty 5  main  openclaw/gogcli
├── handoffs -> code/skaleshare/handoffs (alias)
├── kontext.one  ↕  ↓2  ↑3   diverged  main  devskale/kontext.one
│   ├── klark0     ●  ↓0  ↑0   dev      devskale/klark0
│   └── python-utils (submodule)  ●  ↓0 ↑0  main
└── backups/
    └── model-proxy.git/  (bare repo — nothing to pull)
```

### The glyphs

One alphabet, the same in the list, the tree and the pull report. The glyph
names the action a state asks for:

| glyph | meaning |
| --- | --- |
| `●` | nothing to do |
| `↓` | behind — `pulli pull` fast-forwards it |
| `↑` | ahead — needs a push, not a pull |
| `↕` | diverged — merge or rebase is your call |
| `◐` | look: tracked changes, an operation in progress, or a remote that could not be reached |
| `✗` | broken — git itself failed on this repo |

- **`↓N ↑M`** — commits behind / ahead of upstream; `·  ·` means there is
  no upstream to compare against (a fresh `git init`, a detached HEAD, a
  remote-less clone), which is not the same as "in sync"
- a word after the arrows says what there is to do: `dirty 3 (files)`,
  `diverged`, `merge in progress`, `offline — unreachable`
- **untracked-only** content is a note, not a state (`untracked N`): it
  does not make the repo dirty and a pull leaves it alone

## What is found

- **nested repos** — a repo inside another repo, at any depth up to three
  levels of directories below it (`outer/tools/inner`); the plain dirs on
  the way are not shown
- **pruned dirs** (`node_modules`, `vendor`, `.venv`, …) are never expanded
  into the tree, but are searched for checkouts the same three levels deep
  (`vendor/github.com/owner/repo`)
- **submodules** are their own nodes, marked `(submodule)`
- **symlinks** are followed by default and marked; one whose target is also
  reachable under its real name is shown as an `(alias)` and is never a
  second pull target. `--no-symlinks` skips them
- **bare repos** (`x.git/`) have no working tree: marked, never pulled
- **credentials** in remote URLs (tokens, `user:pass@`) are stripped before
  display

`--max-depth` (default 2) bounds all of it for a routine run. A limit that
hides something is never silent:

```
note: 22 repo(s) lie deeper than --max-depth 2 and were not checked — rerun with --max-depth 3
      agents/skills/mattpocock-skills, agents/skills/peep, …
```

## Development

```bash
uv run --extra dev pytest
```

Every test builds real git repositories in a temp dir — in each state pulli
reasons about (behind, ahead, diverged, dirty, detached, mid-merge, offline,
bare, symlinked, vendored, nested) — and asserts on the *decision*, plus a
cross-check that ahead/behind matches what `git rev-list` reports.

## Layout

```
src/pulli/
├── cli.py        # argparse entry point (tree, pull, find, clone, config, completion, update)
├── config.py     # XDG TOML config (~/.config/pulli/config.toml) + env overrides
├── discovery.py  # tree walk: repos, nested repos, submodules, symlinks, bare
├── search.py     # fast offline repo search and fuzzy ranking
├── clone.py      # clone into clones_dir + safe .links/ symlinking
├── completion.py # zsh/bash/fish completion scripts and fast repo completer
├── status.py     # per-repo git status, three git calls: branch, upstream,
│                 #   ahead/behind, dirty, remotes, operation in progress
├── state.py      # the one classifier and its tables: glyph, colour, order
├── pull.py       # the decision: what to skip, what to fast-forward
├── tree.py       # renderer: flat list, tree, live terminal, credential scrubbing
├── style.py      # ANSI palette, the color gate, padding and highlighting
├── spinner.py    # the stderr progress spinner (TTY only)
└── update.py     # PyPI version check and cache behind --version / update
```

`status.py` is the only module that asks git what a repo looks like;
everything else is a lookup on the fields it fills in, through the single
classifier in `state.py` — so the list, the tree and the pull report cannot
disagree about a repo.

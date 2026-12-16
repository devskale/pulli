"""Shell completion scripts (zsh, bash, fish) and repo-name completer.

Usage:
    eval "$(pulli completion zsh)"              # tab-complete pulli + repos
    eval "$(pulli completion zsh --with-cd)"    # ... plus `pcd <repo>` jumper
    eval "$(pulli completion bash --with-cd)"
    pulli completion fish --with-cd | source

Dynamic repo completion delegates to `pulli _complete`, which runs offline
discovery only (no `git status`, no network) so Tab stays instant.
"""
from __future__ import annotations

from pathlib import Path

from .config import resolve_settings, search_roots
from .search import find_repos

SHELLS = ("zsh", "bash", "fish")


def complete_repos(
    prefix: str = "",
    *,
    root: str | None = None,
    max_depth: int | None = None,
    describe: bool = False,
) -> list[str]:
    """Return completion candidates matching `prefix` under configured roots.

    When `describe=True` (zsh `_describe`), emits `rel:name` or `rel:full_path`
    entries (escaping colons in the candidate). Otherwise emits plain `rel`
    paths (or repo names when distinct).
    """
    resolved = resolve_settings()
    depth = max_depth if max_depth is not None else int(resolved["max_depth"].value)
    follow = bool(resolved["follow_symlinks"].value)
    roots: list[Path] = search_roots(root, resolved)
    repos = find_repos(roots, prefix, max_depth=depth, follow_symlinks=follow)

    out: list[str] = []
    seen: set[str] = set()
    for n in repos:
        key = n.rel if n.rel != "." else n.name
        if key in seen:
            continue
        seen.add(key)
        if describe:
            safe_key = key.replace(":", "\\:")
            out.append(f"{safe_key}:{n.path}")
        else:
            out.append(key)
    return out


_ZSH_SCRIPT = r"""#compdef pulli

_pulli_repos() {
  local -a repos
  repos=("${(@f)$(pulli _complete --describe -- "${PREFIX}" 2>/dev/null)}")
  if (( ${#repos} )); then
    _describe -t repos 'repository' repos
  fi
  _directories
}

_pulli() {
  local curcontext="$curcontext" state line
  typeset -A opt_args

  local -a subcommands
  subcommands=(
    'tree:Show repo status list (default)'
    'pull:Fast-forward repos that are behind upstream'
    'find:Search repos offline by name or path'
    'clone:Clone a repo into the configured clones folder'
    'config:View or update pulli configuration'
    'completion:Print shell completion script'
    'update:Upgrade pulli to the latest PyPI release'
  )

  _arguments -C \
    '(-V --version)'{-V,--version}'[Print version and check for updates]' \
    '--examples[Show usage examples]' \
    '1:command:->cmd' \
    '*::arg:->args'

  case "$state" in
    cmd)
      _describe -t commands 'pulli command' subcommands
      _pulli_repos
      ;;
    args)
      case "$words[1]" in
        tree)
          _arguments \
            '--tree[Show full directory tree]' \
            '--behind[Only repos needing a pull]' \
            '--attention[Only dirty/diverged/behind/broken repos]' \
            '(-m --match)'{-m,--match}'[Filter repos by name/path query]:query:' \
            '--no-summary[Omit summary line]' \
            '--no-fetch[Skip fetching remotes]' \
            '--no-symlinks[Do not follow symlinks]' \
            '--max-depth[Maximum scan depth]:depth:' \
            '--timeout[Fetch timeout in seconds]:seconds:' \
            '--workers[Parallel workers]:count:' \
            '(-v --verbose)'{-v,--verbose}'[List incoming commits]' \
            '--no-color[Disable ANSI colors]' \
            '--json[JSON lines output]' \
            '1:repo or dir:_pulli_repos'
          ;;
        pull)
          _arguments \
            '--dry-run[Report without pulling]' \
            '(-m --match)'{-m,--match}'[Only pull repos matching query]:query:' \
            '--no-fetch[Use local refs only]' \
            '--no-symlinks[Do not follow symlinks]' \
            '--max-depth[Maximum scan depth]:depth:' \
            '--timeout[Fetch timeout in seconds]:seconds:' \
            '--workers[Parallel workers]:count:' \
            '(-v --verbose)'{-v,--verbose}'[List pulled commits]' \
            '--no-color[Disable ANSI colors]' \
            '--json[JSON output (implies --dry-run)]' \
            '1:repo or dir:_pulli_repos'
          ;;
        find)
          _arguments \
            '(-a --abs)'{-a,--abs}'[Print absolute paths]' \
            '(-1 --first)'{-1,--first}'[Print only the top match]' \
            '--json[JSON lines output]' \
            '--max-depth[Maximum scan depth]:depth:' \
            '--no-symlinks[Do not follow symlinks]' \
            '1:query:_pulli_repos' \
            '2:root:_directories'
          ;;
        clone)
          _arguments \
            '--into[Destination clones folder]:dir:_directories' \
            '(-l --link)'{-l,--link}'[Symlink clone into .links/]::project dir:_directories' \
            '--depth[Shallow clone depth]:depth:' \
            '--dry-run[Show what would be cloned/linked]' \
            '--no-color[Disable ANSI colors]' \
            '1:repo URL or owner/repo:' \
            '2:folder name:'
          ;;
        config)
          _arguments \
            '--local[Target local .pulli.toml instead of user config]' \
            '--json[JSON output for list]' \
            '--origin[Show setting origin for get]' \
            '--force[Overwrite existing file for init]' \
            '1:action:(list get set unset init edit path)' \
            '2:key:(root clones_dir links_dir clone_protocol max_depth timeout workers follow_symlinks)' \
            '3:value:_directories'
          ;;
        completion)
          _arguments \
            '--with-cd[Also emit a tab-completed pcd repo jumper function]' \
            '1:shell:(zsh bash fish)'
          ;;
        update)
          _arguments '--check[Show what would be updated without changing anything]'
          ;;
      esac
      ;;
  esac
}

if [[ -n "${ZSH_VERSION:-}" ]] && (( $+functions[compdef] )); then
  compdef _pulli pulli
fi
"""

_ZSH_CD = r"""
# Jump directly to a repo discovered by pulli (with fzf fallback when interactive).
pcd() {
  local target
  if (( $# == 0 )) && (( $+commands[fzf] )); then
    target="$(pulli find --abs | fzf --height 40% --reverse)" || return
  else
    target="$(pulli find --first --abs "$*")" || return
  fi
  [[ -n "$target" ]] && cd "$target"
}

_pcd() {
  _pulli_repos
}

if [[ -n "${ZSH_VERSION:-}" ]] && (( $+functions[compdef] )); then
  compdef _pcd pcd
fi
"""

_BASH_SCRIPT = r"""# bash completion for pulli

_pulli_complete() {
  local cur prev cmd
  COMPREPLY=()
  cur="${COMP_WORDS[COMP_CWORD]}"
  prev="${COMP_WORDS[COMP_CWORD-1]}"
  cmd="${COMP_WORDS[1]:-}"

  if [[ $COMP_CWORD -eq 1 ]]; then
    local subs="tree pull find clone config completion update"
    local repos
    repos="$(pulli _complete -- "$cur" 2>/dev/null)"
    COMPREPLY=( $(compgen -W "$subs $repos" -- "$cur") )
    return 0
  fi

  case "$cmd" in
    tree)
      if [[ "$cur" == -* ]]; then
        COMPREPLY=( $(compgen -W "--tree --behind --attention -m --match --no-summary --no-fetch --no-symlinks --max-depth --timeout --workers -v --verbose --no-color --json" -- "$cur") )
      else
        local repos
        repos="$(pulli _complete -- "$cur" 2>/dev/null)"
        COMPREPLY=( $(compgen -W "$repos" -- "$cur") )
      fi
      ;;
    pull)
      if [[ "$cur" == -* ]]; then
        COMPREPLY=( $(compgen -W "--dry-run -m --match --no-fetch --no-symlinks --max-depth --timeout --workers -v --verbose --no-color --json" -- "$cur") )
      else
        local repos
        repos="$(pulli _complete -- "$cur" 2>/dev/null)"
        COMPREPLY=( $(compgen -W "$repos" -- "$cur") )
      fi
      ;;
    find)
      if [[ "$cur" == -* ]]; then
        COMPREPLY=( $(compgen -W "-a --abs -1 --first --json --max-depth --no-symlinks" -- "$cur") )
      else
        local repos
        repos="$(pulli _complete -- "$cur" 2>/dev/null)"
        COMPREPLY=( $(compgen -W "$repos" -- "$cur") )
      fi
      ;;
    clone)
      if [[ "$cur" == -* ]]; then
        COMPREPLY=( $(compgen -W "--into -l --link --depth --dry-run --no-color" -- "$cur") )
      fi
      ;;
    config)
      if [[ $COMP_CWORD -eq 2 ]]; then
        COMPREPLY=( $(compgen -W "list get set unset init edit path" -- "$cur") )
      elif [[ $COMP_CWORD -eq 3 ]]; then
        COMPREPLY=( $(compgen -W "root clones_dir links_dir clone_protocol max_depth timeout workers follow_symlinks" -- "$cur") )
      fi
      ;;
    completion)
      if [[ "$cur" == -* ]]; then
        COMPREPLY=( $(compgen -W "--with-cd" -- "$cur") )
      else
        COMPREPLY=( $(compgen -W "zsh bash fish" -- "$cur") )
      fi
      ;;
    update)
      COMPREPLY=( $(compgen -W "--check" -- "$cur") )
      ;;
  esac
}

complete -o default -F _pulli_complete pulli
"""

_BASH_CD = r"""
pcd() {
  local target
  if [[ $# -eq 0 ]] && command -v fzf >/dev/null 2>&1; then
    target="$(pulli find --abs | fzf --height 40% --reverse)" || return
  else
    target="$(pulli find --first --abs "$*")" || return
  fi
  [[ -n "$target" ]] && cd "$target"
}

_pcd_complete() {
  local cur="${COMP_WORDS[COMP_CWORD]}"
  local repos
  repos="$(pulli _complete -- "$cur" 2>/dev/null)"
  COMPREPLY=( $(compgen -W "$repos" -- "$cur") )
}
complete -F _pcd_complete pcd
"""

_FISH_SCRIPT = r"""# fish completion for pulli

function __pulli_repos
  pulli _complete -- (commandline -ct) 2>/dev/null
end

complete -c pulli -f -n "__fish_use_subcommand" -a "tree" -d "Show repo status list (default)"
complete -c pulli -f -n "__fish_use_subcommand" -a "pull" -d "Fast-forward repos behind upstream"
complete -c pulli -f -n "__fish_use_subcommand" -a "find" -d "Search repos offline by name or path"
complete -c pulli -f -n "__fish_use_subcommand" -a "clone" -d "Clone a repo into the configured clones folder"
complete -c pulli -f -n "__fish_use_subcommand" -a "config" -d "View or update pulli configuration"
complete -c pulli -f -n "__fish_use_subcommand" -a "completion" -d "Print shell completion script"
complete -c pulli -f -n "__fish_use_subcommand" -a "update" -d "Upgrade pulli to latest PyPI release"
complete -c pulli -n "__fish_use_subcommand" -a "(__pulli_repos)"

complete -c pulli -n "__fish_seen_subcommand_from tree pull find" -a "(__pulli_repos)"
complete -c pulli -n "__fish_seen_subcommand_from config" -a "list get set unset init edit path"
complete -c pulli -n "__fish_seen_subcommand_from completion" -a "zsh bash fish"
"""

_FISH_CD = r"""
function pcd --description "Jump to a repo discovered by pulli"
  set -l target
  if test (count $argv) -eq 0; and type -q fzf
    set target (pulli find --abs | fzf --height 40% --reverse)
  else
    set target (pulli find --first --abs "$argv")
  end
  and test -n "$target"
  and cd "$target"
end

complete -c pcd -f -a "(__pulli_repos)"
"""


def render_completion(shell: str, *, with_cd: bool = False) -> str:
    """Return the shell completion script for `shell` (zsh, bash, or fish)."""
    if shell == "zsh":
        return _ZSH_SCRIPT + (_ZSH_CD if with_cd else "")
    if shell == "bash":
        return _BASH_SCRIPT + (_BASH_CD if with_cd else "")
    if shell == "fish":
        return _FISH_SCRIPT + (_FISH_CD if with_cd else "")
    raise ValueError(f"unsupported shell: {shell!r} (expected one of {', '.join(SHELLS)})")

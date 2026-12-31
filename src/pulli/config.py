"""Canonical configuration — layered XDG + local TOML settings with origin tracking.

Follows SOTA CLI conventions (git, gh, uv, mise, jj, ripgrep) with a single
canonical schema and strict 5-layer precedence (highest to lowest):

  1. CLI flags / positional arguments
  2. Environment variables (`PULLI_<KEY>`, plus `PULLI_CONFIG`)
  3. Local / workspace config (nearest `.pulli.toml` walking up from cwd)
  4. User global config (`$XDG_CONFIG_HOME/pulli/config.toml`, default `~/.config/pulli/config.toml`)
  5. Canonical built-in defaults

Zero external dependencies: stdlib `tomllib` (Python 3.11+) reads TOML;
writing emits clean, commented or sorted canonical TOML atomically via
temp file + `os.replace`.
"""
from __future__ import annotations

import math
import os
import re
import tempfile
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

#: Default location where `pulli clone` stores cloned repositories.
DEFAULT_CLONES_DIR = "~/code/clones"

#: Filename for workspace / directory-scoped overrides.
LOCAL_CONFIG_NAME = ".pulli.toml"


@dataclass(frozen=True)
class SettingSpec:
    """One canonical configuration key."""

    key: str
    kind: str  # "path" | "str" | "int" | "float" | "bool" | "choice"
    default: Any
    env: str
    description: str
    choices: tuple[str, ...] = ()


#: The single canonical settings registry. Order defines display and TOML output.
SETTINGS: tuple[SettingSpec, ...] = (
    SettingSpec(
        key="root",
        kind="path",
        default=".",
        env="PULLI_ROOT",
        description="Default directory to scan/search when no path is given.",
    ),
    SettingSpec(
        key="clones_dir",
        kind="path",
        default=DEFAULT_CLONES_DIR,
        env="PULLI_CLONES_DIR",
        description="Default folder where `pulli clone` places new repositories.",
    ),
    SettingSpec(
        key="links_dir",
        kind="str",
        default=".links",
        env="PULLI_LINKS_DIR",
        description="Subdirectory name used by `pulli clone --link`.",
    ),
    SettingSpec(
        key="clone_protocol",
        kind="choice",
        default="https",
        env="PULLI_CLONE_PROTOCOL",
        description="Protocol for `owner/repo` shorthand in `pulli clone`.",
        choices=("https", "ssh"),
    ),
    SettingSpec(
        key="max_depth",
        kind="int",
        default=2,
        env="PULLI_MAX_DEPTH",
        description="Default --max-depth for repository discovery.",
    ),
    SettingSpec(
        key="timeout",
        kind="float",
        default=10.0,
        env="PULLI_TIMEOUT",
        description="Default fetch timeout in seconds.",
    ),
    SettingSpec(
        key="workers",
        kind="int",
        default=8,
        env="PULLI_WORKERS",
        description="Default parallel worker count for fetch and status.",
    ),
    SettingSpec(
        key="follow_symlinks",
        kind="bool",
        default=True,
        env="PULLI_FOLLOW_SYMLINKS",
        description="Follow symlinks during discovery by default.",
    ),
)

_SPECS: dict[str, SettingSpec] = {s.key: s for s in SETTINGS}
VALID_KEYS: tuple[str, ...] = tuple(s.key for s in SETTINGS)

# Optional nested TOML aliases accepted when users hand-author sectioned TOML.
_TABLE_ALIASES: dict[tuple[str, str], str] = {
    ("scan", "root"): "root",
    ("scan", "max_depth"): "max_depth",
    ("scan", "timeout"): "timeout",
    ("scan", "workers"): "workers",
    ("scan", "follow_symlinks"): "follow_symlinks",
    ("clone", "dir"): "clones_dir",
    ("clone", "clones_dir"): "clones_dir",
    ("clone", "protocol"): "clone_protocol",
    ("clone", "links_dir"): "links_dir",
}


@dataclass(frozen=True)
class ResolvedSetting:
    """An effective setting value together with where it came from."""

    key: str
    value: Any
    origin: str  # "default" | "user" | "local" | "env"
    source: str | None = None  # file path or env var name


def config_path() -> Path:
    """Canonical user config path (honors PULLI_CONFIG and XDG_CONFIG_HOME)."""
    override = os.environ.get("PULLI_CONFIG")
    if override:
        return Path(override).expanduser()
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".config"
    return base / "pulli" / "config.toml"


def find_local_config(start: Path | None = None) -> Path | None:
    """Walk upward from `start` (default cwd) for the nearest `.pulli.toml`."""
    if os.environ.get("PULLI_NO_LOCAL_CONFIG", "").strip().lower() in ("1", "true", "yes"):
        return None
    cur = (start or Path.cwd()).expanduser()
    try:
        cur = cur.resolve()
    except (OSError, RuntimeError):
        cur = cur.absolute()
    if cur.is_file():
        cur = cur.parent
    user_p: Path | None = None
    try:
        user_p = config_path().resolve()
    except (OSError, RuntimeError):
        pass
    for directory in (cur, *cur.parents):
        candidate = directory / LOCAL_CONFIG_NAME
        if candidate.is_file():
            try:
                if user_p is not None and candidate.resolve() == user_p:
                    continue
            except (OSError, RuntimeError):
                pass
            return candidate
    return None


def parse_value(key: str, raw: Any) -> Any:
    """Validate and coerce `raw` for canonical config `key`, or raise ValueError."""
    spec = _SPECS.get(key)
    if spec is None:
        known = ", ".join(VALID_KEYS)
        raise ValueError(f"unknown config key {key!r} (valid: {known})")

    if spec.kind == "path":
        s = str(raw).strip()
        if not s:
            raise ValueError(f"{key} cannot be empty")
        return s

    if spec.kind == "str":
        s = str(raw).strip()
        if not s or "/" in s or "\\" in s or s in (".", ".."):
            raise ValueError(f"{key} must be a single directory name (e.g. '.links')")
        return s

    if spec.kind == "int":
        if isinstance(raw, bool):
            raise ValueError(f"{key} must be an integer")
        try:
            n = int(raw)
        except (TypeError, ValueError, OverflowError):
            raise ValueError(f"{key} must be an integer") from None
        if key == "max_depth" and n < 0:
            raise ValueError("max_depth must be >= 0")
        if key == "workers" and n < 1:
            raise ValueError("workers must be >= 1")
        return n

    if spec.kind == "float":
        if isinstance(raw, bool):
            raise ValueError(f"{key} must be a number")
        try:
            x = float(raw)
        except (TypeError, ValueError, OverflowError):
            raise ValueError(f"{key} must be a number") from None
        if not math.isfinite(x) or x <= 0:
            raise ValueError("timeout must be a finite number > 0")
        return x

    if spec.kind == "bool":
        if isinstance(raw, bool):
            return raw
        s = str(raw).strip().lower()
        if s in ("1", "true", "yes", "on"):
            return True
        if s in ("0", "false", "no", "off"):
            return False
        raise ValueError(f"{key} must be true or false")

    if spec.kind == "choice":
        s = str(raw).strip().lower()
        if s not in spec.choices:
            opts = " or ".join(repr(c) for c in spec.choices)
            raise ValueError(f"{key} must be {opts}")
        return s

    raise ValueError(f"unsupported key {key!r}")


def _read_toml_file(path: Path | None, problems: list[str] | None = None) -> dict[str, Any]:
    """Read and validate canonical keys from a TOML file; {} when missing/invalid.

    What is ignored is described in `problems`, when given.
    """
    if problems is None:
        problems = []
    if path is None or not path.is_file():
        return {}
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        problems.append(f"ignoring config {path}: {e}")
        return {}
    if not isinstance(raw, dict):
        return {}

    out: dict[str, Any] = {}
    # Accept optional sectioned tables first so explicit top-level keys win.
    for section, body in raw.items():
        if isinstance(body, dict):
            for subkey, val in body.items():
                canonical = _TABLE_ALIASES.get((section, subkey))
                if canonical:
                    try:
                        out[canonical] = parse_value(canonical, val)
                    except ValueError as e:
                        problems.append(f"ignoring [{section}] {subkey} in {path}: {e}")
    for key, val in raw.items():
        if key in _SPECS:
            try:
                out[key] = parse_value(key, val)
            except ValueError as e:
                problems.append(f"ignoring {key} in {path}: {e}")
    return out


def resolve_settings(
    start: Path | None = None,
    *,
    problems: list[str] | None = None,
) -> dict[str, ResolvedSetting]:
    """Resolve every canonical setting with full precedence and origin info.

    Invalid values are skipped, never fatal; pass `problems` to learn which.
    """
    if problems is None:
        problems = []
    user_p = config_path()
    local_p = find_local_config(start)
    user_data = _read_toml_file(user_p, problems)
    local_data = _read_toml_file(local_p, problems)

    resolved: dict[str, ResolvedSetting] = {}
    for spec in SETTINGS:
        val: Any = spec.default
        origin = "default"
        source: str | None = None

        if spec.key in user_data:
            val = user_data[spec.key]
            origin = "user"
            source = str(user_p)

        if spec.key in local_data:
            val = local_data[spec.key]
            origin = "local"
            source = str(local_p)

        env_raw = os.environ.get(spec.env)
        if env_raw is not None and env_raw.strip() != "":
            try:
                val = parse_value(spec.key, env_raw)
                origin = "env"
                source = spec.env
            except ValueError as e:
                problems.append(f"ignoring {spec.env}: {e}")

        resolved[spec.key] = ResolvedSetting(spec.key, val, origin, source)
    return resolved


def load_config(start: Path | None = None) -> dict[str, Any]:
    """Return merged effective values for all configured (non-default) + default keys."""
    resolved = resolve_settings(start)
    return {k: rs.value for k, rs in resolved.items()}


def _format_toml_value(val: Any) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, int):
        return str(val)
    if isinstance(val, float):
        short = f"{val:g}"
        return short if float(short) == val else repr(val)
    escaped = str(val).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _write_atomic(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".pulli.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return path


def save_config(data: dict[str, Any], *, path: Path | None = None) -> Path:
    """Write validated canonical keys atomically to `path` (default user config)."""
    target = path or config_path()
    lines = ["# pulli configuration — https://github.com/devskale/pulli"]
    for spec in SETTINGS:
        if spec.key in data:
            val = parse_value(spec.key, data[spec.key])
            lines.append(f"{spec.key} = {_format_toml_value(val)}")
    return _write_atomic(target, "\n".join(lines) + "\n")


def canonical_template(*, include_values: dict[str, Any] | None = None) -> str:
    """Render a documented canonical config.toml template with all settings."""
    overrides = include_values or {}
    lines = [
        "# pulli canonical configuration",
        "# Precedence: CLI flags > PULLI_* env > .pulli.toml > ~/.config/pulli/config.toml > defaults",
        "",
    ]
    for spec in SETTINGS:
        lines.append(f"# {spec.description}  (env: {spec.env})")
        if spec.key in overrides:
            lines.append(f"{spec.key} = {_format_toml_value(overrides[spec.key])}")
        else:
            lines.append(f"# {spec.key} = {_format_toml_value(spec.default)}")
        lines.append("")
    return "\n".join(lines)


def init_config(*, local: bool = False, force: bool = False) -> tuple[Path, bool]:
    """Create a canonical commented config file. Returns `(path, created)`."""
    target = (Path.cwd() / LOCAL_CONFIG_NAME) if local else config_path()
    if target.exists() and not force:
        return target, False
    _write_atomic(target, canonical_template())
    return target, True


def _load_strict(path: Path) -> tuple[str, dict[str, Any]]:
    """`(text, parsed)` of a config file about to be edited.

    Reading settings tolerates a broken file; writing must not — treating
    it as empty would replace everything in it.
    """
    if not path.exists():
        return "", {}
    try:
        text = path.read_text(encoding="utf-8")
        return text, tomllib.loads(text)
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        raise ValueError(f"cannot edit {path}: {e} — fix it with `pulli config edit`") from e


_TABLE_RE = re.compile(r"^\s*\[\s*([A-Za-z0-9_-]+)\s*\]\s*(?:#.*)?$")
_ASSIGN_RE = re.compile(
    r"""^(\s*([A-Za-z0-9_-]+)\s*=\s*)
    (?:"(?:[^"\\]|\\.)*"|'[^']*'|[^#"'\s]+)
    (\s*(?:\#.*)?)$""",
    re.VERBOSE,
)


def _edit_toml(text: str, key: str, val: Any) -> str:
    """Set top-level `key` to `val` (None removes it, sectioned aliases
    included), leaving every other line — comments too — as it is."""
    lines = text.splitlines()
    out: list[str] = []
    section = ""
    done = val is None
    top_end = template = None  # where a new top-level line may go
    for line in lines:
        if line.lstrip().startswith("["):
            if top_end is None:
                top_end = len(out)
            m = _TABLE_RE.match(line)
            section = m.group(1) if m else "?"
        m = _ASSIGN_RE.match(line)
        if m and not section and m.group(2) == key:
            if val is None:
                continue
            line = f"{m.group(1)}{_format_toml_value(val)}{m.group(3)}"
            done = True
        elif m and val is None and _TABLE_ALIASES.get((section, m.group(2))) == key:
            continue
        out.append(line)
        if not section and re.match(rf"\s*#\s*{key}\s*=", line):
            template = len(out)  # right below the commented default
    if not done:
        at = template if template is not None else top_end if top_end is not None else len(out)
        out.insert(at, f"{key} = {_format_toml_value(val)}")
    return "\n".join(out) + "\n"


def _without_key(data: dict[str, Any], key: str) -> dict[str, Any]:
    """`data` minus `key` and its sectioned aliases."""
    return {
        k: {sk: sv for sk, sv in v.items() if _TABLE_ALIASES.get((k, sk)) != key}
        if isinstance(v, dict) else v
        for k, v in data.items() if k != key
    }


def _write_edit(path: Path, text: str, key: str, val: Any, expected: dict[str, Any]) -> None:
    """Write an in-place edit, but only once it parses to exactly `expected`.

    The line editor does not understand all of TOML (multi-line values,
    dotted or quoted keys); anything it would get wrong is refused here.
    """
    new = _edit_toml(text, key, val)
    try:
        ok = tomllib.loads(new) == expected
    except tomllib.TOMLDecodeError:
        ok = False
    if not ok:
        raise ValueError(f"cannot safely change {key} in {path} — use `pulli config edit`")
    _write_atomic(path, new)


def _edit_target(local: bool) -> Path:
    if local:
        return find_local_config() or (Path.cwd() / LOCAL_CONFIG_NAME)
    return config_path()


def set_value(key: str, raw: Any, *, local: bool = False) -> tuple[Any, Path]:
    """Validate, persist `key = raw`, and return `(parsed_value, path)`.

    Edits the file in place. Raises ValueError, leaving the file untouched,
    when it cannot be parsed.
    """
    val = parse_value(key, raw)
    path = _edit_target(local)
    text, data = _load_strict(path)
    if not text:
        return val, save_config({key: val}, path=path)
    _write_edit(path, text, key, val, {**data, key: val})
    return val, path


def unset_value(key: str, *, local: bool = False) -> tuple[bool, Path]:
    """Remove `key` from config file if present. Returns `(removed, path)`."""
    if key not in _SPECS:
        known = ", ".join(VALID_KEYS)
        raise ValueError(f"unknown config key {key!r} (valid: {known})")
    path = _edit_target(local)
    text, data = _load_strict(path)
    expected = _without_key(data, key)
    if expected == data:
        return False, path
    _write_edit(path, text, key, None, expected)
    return True, path


def _expand_path(raw: str) -> Path:
    return Path(os.path.expandvars(raw)).expanduser()


def effective_root(
    cli_root: str | None = None,
    resolved: dict[str, ResolvedSetting] | None = None,
) -> str:
    """Default scan root string: CLI arg > PULLI_ROOT > .pulli.toml > config.toml > '.'."""
    if cli_root:
        return cli_root
    rs = (resolve_settings() if resolved is None else resolved)["root"]
    return os.path.expandvars(str(rs.value))


def effective_clones_dir(
    cli_dir: str | None = None,
    resolved: dict[str, ResolvedSetting] | None = None,
) -> Path:
    """Default clones dir: CLI > PULLI_CLONES_DIR > config > <root>/clones (if root set) > ~/code/clones."""
    if cli_dir:
        return _expand_path(cli_dir)
    all_rs = resolve_settings() if resolved is None else resolved
    clones_rs = all_rs["clones_dir"]
    if clones_rs.origin != "default":
        return _expand_path(str(clones_rs.value))
    root_rs = all_rs["root"]
    if root_rs.origin != "default":
        return _expand_path(str(root_rs.value)) / "clones"
    return _expand_path(str(clones_rs.value))


def search_roots(
    cli_root: str | None = None,
    resolved: dict[str, ResolvedSetting] | None = None,
) -> list[Path]:
    """Ordered, deduplicated directories to search for repos by name.

    * Explicit `cli_root` always wins alone.
    * Otherwise uses configured `root` if non-default, plus configured
      `clones_dir` if non-default and outside `root`.
    * When neither is explicitly configured, falls back to `.`.
    """
    if cli_root:
        return [_expand_path(cli_root)]

    all_rs = resolve_settings() if resolved is None else resolved
    raw_roots: list[Path] = []
    if all_rs["root"].origin != "default":
        raw_roots.append(_expand_path(str(all_rs["root"].value)))
    if all_rs["clones_dir"].origin != "default":
        raw_roots.append(_expand_path(str(all_rs["clones_dir"].value)))

    if not raw_roots:
        return [Path(".")]

    # Drop a clones_dir that is already inside an earlier root so we don't
    # walk the same subtree twice.
    resolved_roots: list[tuple[Path, Path]] = []
    for p in raw_roots:
        try:
            rp = p.resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        if not rp.is_dir():
            continue
        if any(rp == prev_r or prev_r in rp.parents for _, prev_r in resolved_roots):
            continue
        resolved_roots.append((p, rp))
    return [p for p, _ in resolved_roots] or [raw_roots[0]]


def key_help() -> list[tuple[str, str]]:
    """(key, description) pairs for help output."""
    return [(s.key, s.description) for s in SETTINGS]

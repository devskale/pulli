"""Check PyPI for a newer pulli — at most once a day, never in the way.

Design rules:

  - The check is **cached** (default 24h): repeated runs cost nothing.
  - It **never fails or slows down** a real command: only `--version`
    asks, network errors are swallowed, and the fetch is bounded by a
    short timeout.
  - `pulli --version` is the one place that checks, so asking for the
    version always answers "is there an update?" too.
  - Zero dependencies: stdlib urllib against the PyPI JSON API.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.request
from pathlib import Path

from . import __version__

#: Seconds a cached result is considered fresh (24h).
TTL = 24 * 60 * 60

#: The fetch is capped so even a hanging connection cannot delay --version.
FETCH_TIMEOUT = 3.0

_PYPI_URL = "https://pypi.org/pypi/pulli/json"


def _cache_dir() -> Path:
    """Platform-appropriate cache dir (XDG on Linux, ~/Library/Caches on
    macOS), overridable for tests via PULLI_CACHE_DIR."""
    if os.environ.get("PULLI_CACHE_DIR"):
        return Path(os.environ["PULLI_CACHE_DIR"])
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Caches" / "pulli"
    xdg = os.environ.get("XDG_CACHE_HOME")
    base = Path(xdg) if xdg else Path.home() / ".cache"
    return base / "pulli"


def _cache_file() -> Path:
    return _cache_dir() / "update.json"


def _read_cache() -> dict | None:
    try:
        data = json.loads(_cache_file().read_text(encoding="utf-8"))
        if (
            isinstance(data, dict)
            and isinstance(data.get("latest"), str)
            and isinstance(data.get("checked_at"), (int, float))
        ):
            return data
    except (OSError, ValueError):
        pass
    return None


def _write_cache(latest: str) -> None:
    try:
        _cache_dir().mkdir(parents=True, exist_ok=True)
        _cache_file().write_text(
            json.dumps({"latest": latest, "checked_at": time.time()}),
            encoding="utf-8",
        )
    except OSError:
        pass  # a read-only cache dir must never break the command


def _fetch_latest() -> str | None:
    """Latest version on PyPI, or None (offline, blocked, slow, bad JSON).

    GIT_TERMINAL_PROMPT-style discipline: no prompts, no retries — a check
    that costs more than it returns is not worth having.
    """
    try:
        req = urllib.request.Request(_PYPI_URL, headers={"User-Agent": f"pulli/{__version__}"})
        with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT) as r:
            data = json.loads(r.read().decode("utf-8"))
        latest = data["info"]["version"]
        return latest if isinstance(latest, str) else None
    except (OSError, ValueError, KeyError):
        return None


_PEP440_RE = re.compile(
    r"""^\s*v?
    (?:(?P<epoch>\d+)!)?
    (?P<release>\d+(?:\.\d+)*)
    (?:[-_.]?(?P<pre_l>a|alpha|b|beta|c|rc)[-_.]?(?P<pre_n>\d+)?)?
    (?:[-_.]?(?:post|rev|r)[-_.]?(?P<post_n>\d+))?
    (?P<dev>[-_.]?dev[-_.]?(?P<dev_n>\d+)?)?
    (?:\+.*)?\s*$""",
    re.VERBOSE | re.IGNORECASE,
)

_PRE_ORDER = {"a": 0, "alpha": 0, "b": 1, "beta": 1, "c": 2, "rc": 2}


def _version_key(v: str) -> tuple | None:
    """PEP 440 sort key without external dependencies.

    Ordering for a given release N:
      N.devM < N{a|b|rc}M.devK < N{a|b|rc}M < N < N.postM
    Trailing zeros in the release tuple are stripped so 1.2 == 1.2.0.
    """
    m = _PEP440_RE.match(v)
    if not m:
        return None
    epoch = int(m.group("epoch") or 0)
    release = [int(x) for x in m.group("release").split(".")]
    while len(release) > 1 and release[-1] == 0:
        release.pop()

    pre_l = m.group("pre_l")
    post_n = m.group("post_n")
    dev_n = int(m.group("dev_n") or 0) if m.group("dev") else None

    if pre_l is None and post_n is None and dev_n is not None:
        # Pure dev release (e.g. 0.2.4.dev1) sorts before any alpha/beta/rc/final.
        pre = (-1, 0, 0)
        post = (-1, 0)
        dev = (0, dev_n)
    else:
        pre = (0, _PRE_ORDER[pre_l.lower()], int(m.group("pre_n") or 0)) if pre_l else (1, 0, 0)
        post = (1, int(post_n)) if post_n is not None else (0, 0)
        dev = (0, dev_n) if dev_n is not None else (1, 0)

    return (epoch, tuple(release), pre, post, dev)


def _is_newer(latest: str | None) -> bool:
    """True when `latest` is a newer release than the running one.

    Follows PEP 440 ordering so 0.10.0 > 0.9.0, 0.2.4rc1 < 0.2.4,
    0.2.4rc1 > 0.2.3, 0.2.4.dev1 < 0.2.4, and 0.2.4.post1 > 0.2.4.
    """
    if not latest:
        return False
    cur_k = _version_key(__version__)
    lat_k = _version_key(latest)
    if cur_k is not None and lat_k is not None:
        return lat_k > cur_k
    return False


def _cached_latest() -> str | None:
    """The cached latest version if the cache is fresh, else None."""
    data = _read_cache()
    if data and time.time() - data["checked_at"] < TTL:
        return data["latest"]
    return None


def update_hint() -> str | None:
    """One-line "an update exists" hint, or None.

    `pulli --version` is the only caller: it reads the day-old cache and
    refreshes it when stale (bounded by FETCH_TIMEOUT). No other command
    ever asks PyPI, and offline is simply None.
    """
    latest = _cached_latest()
    if latest is None:
        latest = _refresh()
    if _is_newer(latest):
        return f"pulli {latest} is available — run: pulli update"
    return None


def _refresh() -> str | None:
    latest = _fetch_latest()
    if latest:
        _write_cache(latest)
    return latest

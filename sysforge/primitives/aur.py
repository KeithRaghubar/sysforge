# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""
aur.py — AUR RPC queries, git clone, and AUR name-cache refresh

Public API:
    repo_packages(names)              -> set[str]          subset of names
                                         present in pacman sync DBs
    is_repo_package(name)             -> bool              True if name is in pacman sync DBs
    aur_info(names)                   -> dict[str, dict]   batch AUR RPC v5 query (name → result)
    aur_search(term)                  -> list[dict]        RPC v5 name-desc search (non-fatal)
    aur_clone(name, dest, *, ref=...) -> None              git clone from AUR into dest
    fetch_aur_name_cache()            -> Path | None       refresh
                                         ~/.cache/sysforge/aur-packages.txt

Two neighbouring concerns were split into their own modules and are re-exported
from here so existing ``from sysforge.primitives.aur import …`` call sites and
``patch("sysforge.primitives.aur.<name>")`` targets are unchanged:

  * local git plumbing — ``git_fetch_and_compare`` / ``git_is_dirty`` /
    ``purge_src`` / ``classify_head_vs_upstream`` and the
    ``TRANSIENT_GIT_ERRORS`` / ``RATE_LIMIT_GIT_ERRORS`` classifiers —
    now lives in ``primitives.git_ops``.
  * pre-build source acquisition — ``pkgctl_checkout`` (pkgctl repo clone)
    and ``import_pgp_keys`` (validpgpkey setup) — now lives in
    ``primitives.build_prep``.
"""
import gzip
import json
import re as _re
import shutil
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


from sysforge import log
from sysforge.primitives.paths import USER_CACHE_DIR

# git_ops (local git plumbing) and build_prep (pkgctl checkout + GPG key import)
# were split out of this module; re-export their public surface so existing
# ``from sysforge.primitives.aur import …`` imports and
# ``patch("sysforge.primitives.aur.<name>")`` targets keep working. The names
# are listed in __all__ below, which marks them as an intentional re-export for
# the linter.
from sysforge.primitives.git_ops import (
    GitFetchOutcome,
    RATE_LIMIT_GIT_ERRORS,
    TRANSIENT_GIT_ERRORS,
    classify_head_vs_upstream,
    git_fetch_and_compare,
    git_is_dirty,
    head_reachable_from_remote,
    is_rate_limit_error,
    is_transient_git_error,
    purge_src,
)
from sysforge.primitives.build_prep import (
    import_pgp_keys,
    pkgctl_checkout,
    pkgctl_switch_version,
)
from sysforge.primitives.net_policy import (
    KIND_AUR_CLONE,
    KIND_AUR_RPC,
    AurDisabled,
    get_policy,
)
from sysforge.primitives import run

# One module, one tag. The RPC-query/clone narration previously logged under a
# separate [MANIFEST] tag, but it is the same concern as the name-cache refresh
# (talking to the AUR) — collapsed to a single [AUR] in P3.5.
_log          = log.get_logger("AUR")

__all__ = [
    # AUR RPC / cache / clone / checkout — this module's own surface.
    "AurUnreachable",
    "aur_info",
    "fetch_aur_name_cache",
    "repo_packages",
    "is_repo_package",
    "pkgctl_checkout",
    "pkgctl_switch_version",
    "import_pgp_keys",
    "aur_clone",
    "is_aur_checkout",
    "AUR_RPC_URL",
    "AUR_GIT_BASE",
    "AUR_PACKAGES_URL",
    "AUR_CACHE_PATH",
    "AUR_CACHE_MAX_AGE",
    # Re-exported from primitives.git_ops (kept importable from here).
    "GitFetchOutcome",
    "git_fetch_and_compare",
    "classify_head_vs_upstream",
    "git_is_dirty",
    "head_reachable_from_remote",
    "purge_src",
    "is_transient_git_error",
    "is_rate_limit_error",
    "TRANSIENT_GIT_ERRORS",
    "RATE_LIMIT_GIT_ERRORS",
]


AUR_RPC_URL       = "https://aur.archlinux.org/rpc/v5/info"
AUR_SEARCH_URL    = "https://aur.archlinux.org/rpc/v5/search"
AUR_GIT_BASE      = "https://aur.archlinux.org"
AUR_PACKAGES_URL  = "https://aur.archlinux.org/packages.gz"
AUR_CACHE_PATH    = USER_CACHE_DIR / "aur-packages.txt"
AUR_CACHE_MAX_AGE = 86400   # 1 day in seconds

_REQUEST_TIMEOUT = 10   # seconds


def _aur_lookups_allowed() -> bool:
    """False under ``[aur] enabled = false`` (3.1.0-F3); callers return their
    empty result, which every caller already reads as "not found"."""
    try:
        get_policy().check(KIND_AUR_RPC, None)
    except AurDisabled:
        _log.debug("AUR lookup skipped: [aur] enabled = false")
        return False
    return True


class AurUnreachable(RuntimeError):
    """The AUR gave no usable answer, which says nothing about whether it has a
    package (4.2.0-B27)."""

    def __init__(self, cause: Exception) -> None:
        # URLError wraps the socket error; its own text is `<urlopen error ...>`.
        reason = getattr(cause, "reason", None)
        if isinstance(cause, json.JSONDecodeError):
            reason = "its answer could not be read"
        elif isinstance(cause, urllib.error.HTTPError) or not reason:
            reason = cause
        super().__init__(f"the AUR could not be reached: {reason}")


def aur_info(names: list[str], *, limiter=None, strict: bool = False) -> dict[str, dict]:
    """
    Batch query AUR RPC v5 for the given package names.

    Returns a dict mapping found package names to their AUR result dicts.
    Returns an empty dict on network error, timeout, or if names is empty: for a
    caller with a fallback. One that would tell the user "not found" passes
    ``strict`` and gets :class:`AurUnreachable` instead (4.2.0-B27).

    With ``limiter`` (the source-sync scheduler's), the request goes through
    ``rate_limit.http_get_with_rate_limit``: it waits out the shared penalty
    window, and a 429/503 sets it from ``Retry-After``, so the git fetches that
    follow wait too instead of hammering the same host (3.5.0-B83).
    """
    if not names:
        return {}
    if not _aur_lookups_allowed():
        return {}

    # AUR RPC expects literal arg[] keys; urllib.parse.urlencode percent-encodes
    # brackets by default, so build the query string manually.
    query = "&".join(f"arg[]={urllib.parse.quote(n)}" for n in names)
    url = f"{AUR_RPC_URL}?{query}"

    from sysforge.primitives.rate_limit import RateLimited, http_get_with_rate_limit
    try:
        if limiter is not None:
            body = http_get_with_rate_limit(url, limiter, timeout=_REQUEST_TIMEOUT)
        else:
            with urllib.request.urlopen(url, timeout=_REQUEST_TIMEOUT) as resp:  # noqa: S310 — fixed https AUR RPC endpoint, scheme not user-controlled
                body = resp.read()
        data = json.loads(body.decode())
    except RateLimited as e:
        if strict:
            raise AurUnreachable(e) from e
        _log.warn(f"AUR RPC rate-limited ({e}); later AUR requests wait it out")
        return {}
    except (urllib.error.URLError, OSError, json.JSONDecodeError) as e:
        if strict:
            raise AurUnreachable(e) from e
        _log.warn(f"AUR RPC query failed: {e}")
        return {}

    results = data.get("results", [])
    found = {r["Name"]: r for r in results}
    _log.info(f"AUR RPC: {len(found)}/{len(names)} found")
    return found


def aur_search(term: str) -> list[dict]:
    """Search the AUR by name+description via RPC v5 ``/search/<term>``.

    ``by=name-desc`` mirrors pacman ``-Ss`` (matches name and description), so
    the search verb's three sections behave consistently for one term. Returns
    the list of result dicts, or ``[]`` for an empty term. Raises
    :class:`AurUnreachable` when there is no usable answer, so that the verb can
    say its results are incomplete (4.2.0-B27).
    """
    if not term:
        return []
    if not _aur_lookups_allowed():
        return []
    url = f"{AUR_SEARCH_URL}/{urllib.parse.quote(term)}?by=name-desc"
    try:
        with urllib.request.urlopen(url, timeout=_REQUEST_TIMEOUT) as resp:  # noqa: S310 — fixed https AUR search endpoint, scheme not user-controlled
            data = json.loads(resp.read().decode())
    except (urllib.error.URLError, OSError, json.JSONDecodeError) as e:
        raise AurUnreachable(e) from e
    results = data.get("results", [])
    _log.info(f"AUR search '{term}': {len(results)} result(s)")
    return results


def fetch_aur_name_cache(force: bool = False) -> Path | None:
    """
    Download the AUR package name list (packages.gz) to ~/.cache/sysforge/aur-packages.txt.

    Skips the download if the cache file is less than AUR_CACHE_MAX_AGE seconds old,
    unless force=True.  Returns the cache path on success, None on failure.
    Network errors are logged as warnings and do not propagate. Returns None
    without a request when the AUR is disabled (3.1.0-F3).
    """
    if not _aur_lookups_allowed():
        return None
    cache = AUR_CACHE_PATH.expanduser()

    if not force and cache.exists():
        age = time.time() - cache.stat().st_mtime
        if age < AUR_CACHE_MAX_AGE:
            _log.info(f"name cache is fresh ({int(age)}s old): skipping refresh")
            return cache

    _log.info(f"refreshing AUR name cache → {cache}")
    try:
        with urllib.request.urlopen(AUR_PACKAGES_URL, timeout=_REQUEST_TIMEOUT) as resp:  # noqa: S310 — fixed https AUR packages endpoint, scheme not user-controlled
            raw = resp.read()
        names = gzip.decompress(raw).decode().splitlines()
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text("\n".join(n for n in names if n) + "\n")
        _log.info(f"AUR name cache updated: {len(names)} packages")
        return cache
    except (urllib.error.URLError, OSError, EOFError) as e:
        _log.warn(f"failed to refresh AUR name cache: {e}")
        return None


def repo_packages(names: list[str]) -> set[str]:
    """Return the subset of names present in any pacman sync DB.

    Runs a single pacman -Si invocation for all names — O(1) subprocesses.
    Packages not found produce errors to stderr only; found packages appear in stdout.
    """
    if not names:
        return set()
    result = run.probe(["pacman", "-Si", "--", *names])
    found: set[str] = set()
    for line in result.stdout.splitlines():
        m = _re.match(r"^Name\s*:\s*(\S+)", line)
        if m:
            found.add(m.group(1))
    return found


def is_repo_package(name: str) -> bool:
    """Return True if name exists in any pacman sync DB."""
    result = run.probe(["pacman", "-Si", "--", name], text=False)
    return result.returncode == 0


def is_aur_checkout(pkgbuild_dir) -> bool:
    """Whether syncing this directory would contact the AUR (3.1.0-F3, C3).

    A ``source = "aur"`` label is only a default (``build`` labels any untracked
    checkout that way), so what a sync would do decides, following its own
    clone test in ``source_sync``: no directory, or one without a PKGBUILD,
    is cloned from the AUR; a PKGBUILD with no ``.git`` is a hand-maintained
    directory with nothing to fetch (4.1.0-B9: it was counted as AUR, so
    ``[aur] enabled = false`` refused building one's own PKGBUILD); a checkout
    must have ``origin`` elsewhere to stay clear of the AUR. Any doubt (no
    origin, git failing) answers yes, since the gate it serves promises
    never to contact the AUR.
    """
    d = Path(pkgbuild_dir)
    if not (d / "PKGBUILD").is_file():
        return True
    if not (d / ".git").exists():
        return False
    try:
        proc = run.probe(["git", "-C", str(d), "remote", "get-url", "origin"])
    except OSError:
        return True
    url = (proc.stdout or "").strip() if proc.returncode == 0 else ""
    return not url or _url_host(url) == _AUR_HOST


_AUR_HOST = urllib.parse.urlsplit(AUR_GIT_BASE).hostname


def aur_origin_pkgbase(pkgbuild_dir) -> str | None:
    """The AUR pkgbase this checkout's ``origin`` clones, else ``None``.

    Strict, unlike :func:`is_aur_checkout` (which fails open for the
    AUR-disabled gate): no checkout, no origin, an unreadable one or another
    host all give ``None``. The source-sync short-circuit uses it to decide
    whether the AUR RPC entry of a name can vouch for a checkout (3.5.0-B144).
    """
    d = Path(pkgbuild_dir)
    if not (d / ".git").exists():
        return None
    try:
        proc = run.probe(["git", "-C", str(d), "remote", "get-url", "origin"])
    except OSError:
        return None
    url = (proc.stdout or "").strip() if proc.returncode == 0 else ""
    if not url or _url_host(url) != _AUR_HOST:
        return None
    path = (urllib.parse.urlsplit(url).path if "://" in url
            else url.split(":", 1)[1]).strip("/")
    name = path.removesuffix(".git")
    return name if name and "/" not in name else None

# Where `pkgctl repo clone` checks out an official package: one project per
# pkgbase under this group.
_REPO_HOST = "gitlab.archlinux.org"
_REPO_GROUP = "archlinux/packaging/packages/"


def repo_checkout_pkgbase(pkgbuild_dir) -> str | None:
    """The official packaging repo this checkout was cloned from, or None.

    Provenance comes from ``origin`` alone (3.5.0-B16): the host must be Arch's
    GitLab and the project must sit in the packaging group, whose project name
    is the pkgbase. The names a PKGBUILD declares prove nothing — an AUR
    PKGBUILD can list any pkgname it likes.
    """
    d = Path(pkgbuild_dir)
    if not (d / ".git").exists():
        return None
    try:
        proc = run.probe(["git", "-C", str(d), "remote", "get-url", "origin"])
    except OSError:
        return None
    url = (proc.stdout or "").strip() if proc.returncode == 0 else ""
    if not url or _url_host(url) != _REPO_HOST:
        return None
    path = (urllib.parse.urlsplit(url).path if "://" in url
            else url.split(":", 1)[1]).lstrip("/")
    if not path.startswith(_REPO_GROUP):
        return None
    name = path[len(_REPO_GROUP):].removesuffix(".git")
    return name if name and "/" not in name else None


def _url_host(url: str) -> str | None:
    """Host of a git remote URL: ``scheme://[user@]host[:port]/path`` or the
    scp-like ``[user@]host:path`` form AUR maintainers clone with."""
    if "://" in url:
        return urllib.parse.urlsplit(url).hostname
    head = url.split(":", 1)[0] if ":" in url else ""
    return head.rsplit("@", 1)[-1].lower() or None


def aur_clone(
    name: str,
    dest: Path,
    *,
    timeout: int | None = 60,
    ref: str | None = None,
) -> None:
    """
    Clone an AUR package repository into dest via git.

    Retries once with a short pause on timeouts and transient network errors
    (connection resets, recv failures, TLS hiccups) — these are common when
    AUR is under heavy concurrent load. Raises RuntimeError if the retry also
    fails, or immediately on non-transient errors (e.g. repository not found).

    ``ref`` restricts the clone to a specific branch or tag (``--branch``).
    The clone is always full-history: the source sync compares and resets
    against it (3.5.0-B94 removed an unused ``depth`` parameter).
    """
    # Source freeze (3.0.0-F2) and the AUR posture (3.1.0-F3, AurDisabled):
    # refuse before any process is spawned. Raising here (rather than
    # returning) is what lets the sync scheduler convert the denial into a
    # per-package blocker.
    get_policy().check(KIND_AUR_CLONE, name)
    timeout = timeout or None  # 0 → disable
    url = f"{AUR_GIT_BASE}/{name}.git"
    extra: list[str] = []
    if ref:
        extra += ["--branch", ref]

    _log.info(f"Cloning {name!r} from AUR → {dest}")
    dest.parent.mkdir(parents=True, exist_ok=True)

    for attempt in range(2):
        try:
            result = run.probe(["git", "clone", *extra, url, str(dest)], timeout=timeout)
        except subprocess.TimeoutExpired:
            shutil.rmtree(dest, ignore_errors=True)
            if attempt == 0:
                _log.warn(
                    f"{name!r}: AUR clone timed out after {timeout}s, retrying..."
                )
                time.sleep(2)
                continue
            raise RuntimeError(
                f"AUR clone timed out after {timeout}s for {name!r} (after retry). "
                "Check network connectivity, or increase [git] clone_timeout in sysforge.toml."
            ) from None

        if result.returncode == 0:
            # AUR's git backend answers an unknown repository name with an
            # *empty* repo instead of an error, so a typo'd or pkgname-instead-
            # of-pkgbase clone succeeds and leaves a .git-only tree behind.
            # Fail here rather than let the caller trip over the missing
            # PKGBUILD later, and don't leave the junk directory shadowing a
            # future correct clone.
            if not (dest / "PKGBUILD").exists():
                shutil.rmtree(dest, ignore_errors=True)
                raise RuntimeError(
                    f"AUR clone for {name!r} produced no PKGBUILD: AUR has no "
                    f"repository under that name (split packages live under "
                    f"their pkgbase)."
                )
            return

        stderr = result.stderr.strip()
        rate_limited = is_rate_limit_error(stderr)
        transient = is_transient_git_error(stderr)
        # Rate limits are a hard "stop retrying" — any retry extends the window.
        if attempt == 0 and transient and not rate_limited:
            shutil.rmtree(dest, ignore_errors=True)
            _log.warn(f"{name!r}: AUR clone hit transient error, retrying...")
            time.sleep(2)
            continue

        raise RuntimeError(f"AUR clone failed for {name!r}:\n{stderr}")

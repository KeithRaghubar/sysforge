# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""
vcs_pkgver.py — resolve effective [epoch:]pkgver-pkgrel for a VCS PKGBUILD.

For VCS packages (-git, -svn, -hg, -bzr) the static PKGBUILD pkgver is just a
seed; the real version is computed by pkgver() at build time after the
upstream sources are checked out. This module runs that pkgver() pass without
performing the build, so `sysforge update --devel` can vercmp against the
installed version and skip packages whose upstream HEAD has not advanced.

Two-step makepkg invocation:
    1. ``makepkg -od --nobuild --noprepare --nodeps --skippgpcheck --noconfirm``
       fetches/updates VCS sources and runs pkgver().
    2. ``makepkg --packagelist`` prints the resolved
       ``<pkgname>-[epoch:]<pkgver>-<pkgrel>-<arch>.pkg.tar`` filenames.

Caller policy: any failure (non-zero exit, timeout, unparseable output)
returns None. update/command.py treats None as "skip with warn" rather than
"rebuild on doubt" — explicit user choice; missed updates are preferable
to wasted rebuilds for transient pkgver() flakes.

Public API:
    evaluate_vcs_pkgver(pkgbuild_dir, *, timeout=300) -> str | None
    peek_upstream_commit(pkgbuild_dir, *, timeout=30) -> str | None
    read_built_upstream_commit(pkgbuild_dir, *, timeout=10) -> str | None
"""
import re
import subprocess
from pathlib import Path

from sysforge import log
from sysforge.primitives.makepkg_artifacts import _parse_built_pkg_filename
from sysforge.primitives.net_policy import (
    KIND_VCS_PEEK,
    KIND_VCS_RESOLVE,
    NetworkFrozen,
    get_policy,
)
from sysforge.primitives.pkgbuild_meta import parse_pkgbuild
from sysforge.primitives import run

_log = log.get_logger("VCS_PKGVER")


_RESOLVE_CMD = [
    "makepkg", "-od",
    "--nobuild", "--noprepare", "--nodeps",
    "--skippgpcheck", "--noconfirm",
]
_PACKAGELIST_CMD = ["makepkg", "--packagelist"]

# Any leftover bash variable reference after parse_pkgbuild's scalar pass —
# e.g. ${pkgver/-/_}, $_commit, ${var:-default}. Such URLs/fragments are
# unsafe to feed to git ls-remote because the literal we hold doesn't match
# what makepkg would resolve at build time.
_UNRESOLVED_BASH_VAR = re.compile(r"\$(?:\{[^}]*\}|\w+)")
_SHA1 = re.compile(r"^[0-9a-f]{40}$")


def evaluate_vcs_pkgver(
    pkgbuild_dir: Path, *, timeout: int = 300, pkgbase: str | None = None,
) -> str | None:
    """Run pkgver() in pkgbuild_dir and return ``[epoch:]pkgver-pkgrel`` or None.

    Returns None on any failure; stderr (or the exception) is logged at WARN
    so operators can investigate transient or persistent breakage.
    """
    pkgbuild_dir = Path(pkgbuild_dir)

    # Source freeze (3.0.0-F2). This seam is both an egress and an *execution*:
    # `makepkg -od` sources the PKGBUILD and runs pkgver(). --nobuild suppresses
    # build(), not top-level statements, so under freeze this must not run at
    # all. Degrading to None (rather than raising) hands update/version.py the
    # existing DEVEL_EVAL_FAILED action — a defined, non-fatal, per-package
    # outcome — so no new status is needed.
    #
    # ``pkgbase`` is the authoritative --thaw name (same contract as
    # ``git_ops.git_fetch_and_compare``): the checkout dir name is only correct
    # when it matches the pkgbase, which a coexist ``-sysforge`` rename or a
    # kernel local-rename breaks. Callers that track the pkgbase pass it.
    try:
        get_policy().check(KIND_VCS_RESOLVE, pkgbase or pkgbuild_dir.name)
    except NetworkFrozen as e:
        _log.warn(f"{e}: pkgver() not evaluated")
        return None

    pkgbuild_path = pkgbuild_dir / "PKGBUILD"
    if not pkgbuild_path.exists():
        _log.warn(f"{pkgbuild_dir}: PKGBUILD missing; cannot evaluate pkgver()")
        return None

    try:
        resolve = run.capture(_RESOLVE_CMD, cwd=pkgbuild_dir, timeout=timeout)
    except subprocess.TimeoutExpired:
        _log.warn(f"{pkgbuild_dir}: pkgver() resolve timed out after {timeout}s")
        return None
    if resolve is None:
        _log.warn(f"{pkgbuild_dir}: makepkg not on PATH")
        return None

    if resolve.returncode != 0:
        # makepkg's stderr is the operator-actionable signal here (network,
        # broken pkgver(), missing makedeps). Truncate to the last few lines
        # to keep the log readable when makepkg is verbose.
        tail = "\n".join(resolve.stderr.strip().splitlines()[-5:])
        _log.warn(
            f"{pkgbuild_dir}: makepkg pkgver-resolve exited "
            f"{resolve.returncode}\n{tail}"
        )
        return None

    try:
        listing = run.probe(_PACKAGELIST_CMD, cwd=pkgbuild_dir, timeout=30)
    except subprocess.TimeoutExpired:
        _log.warn(f"{pkgbuild_dir}: makepkg --packagelist timed out")
        return None

    if listing.returncode != 0:
        tail = "\n".join(listing.stderr.strip().splitlines()[-5:])
        _log.warn(
            f"{pkgbuild_dir}: makepkg --packagelist exited "
            f"{listing.returncode}\n{tail}"
        )
        return None

    # --packagelist prints one filename per pkgname, e.g.
    #   /pkgdest/foo-git-0.1.r5.gabcdef-1-x86_64.pkg.tar
    # Any line that resolves to a valid (epoch, pkgver, pkgrel) tuple is
    # equivalent for vercmp purposes (split packages share pkgver/pkgrel).
    for line in listing.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        filename = Path(line).name
        # Re-derive pkgname from the filename: strip the trailing
        # ``-<pkgver>-<pkgrel>-<arch>.pkg.tar.*`` segment. We don't know
        # pkgname up-front because split packages produce multiple lines.
        stem = filename
        for ext in (".pkg.tar.zst", ".pkg.tar.xz", ".pkg.tar.gz",
                    ".pkg.tar.bz2", ".pkg.tar.lz4", ".pkg.tar.lzo",
                    ".pkg.tar.lrz", ".pkg.tar.Z", ".pkg.tar"):
            if stem.endswith(ext):
                stem = stem[: -len(ext)]
                break
        # stem now looks like ``<pkgname>-[epoch:]<pkgver>-<pkgrel>-<arch>``;
        # peel off the trailing three segments to recover pkgname so we can
        # hand the filename to the canonical parser for validation.
        try:
            head, _ = stem.rsplit("-", 1)   # drop arch
            head, _ = head.rsplit("-", 1)   # drop pkgrel
            pkgname, _ = head.rsplit("-", 1)  # drop [epoch:]pkgver
        except ValueError:
            continue
        parsed = _parse_built_pkg_filename(pkgname, filename)
        if parsed is None:
            continue
        epoch, pkgver, pkgrel = parsed
        if epoch and epoch != "0":
            return f"{epoch}:{pkgver}-{pkgrel}"
        return f"{pkgver}-{pkgrel}"

    _log.warn(
        f"{pkgbuild_dir}: makepkg --packagelist produced no parseable "
        f"filename (stdout={listing.stdout!r})"
    )
    return None


_CHECKSUM_ARRAYS = frozenset({"cksums", "md5sums", "sha1sums", "sha224sums", "sha256sums",
                              "sha384sums", "sha512sums", "b2sums"})


def _single_git_source(globals_: dict) -> tuple[str, str, str | None] | None:
    """Identify the unique git source in a parsed PKGBUILD's ``source=()``.

    Returns ``(clone_name, url, fragment)`` where ``clone_name`` is the
    directory makepkg uses under ``srcdir/`` (per the ``name::vcs+url`` form
    or, lacking that, the URL basename minus a trailing ``.git``), ``url``
    is the bare upstream URL, and ``fragment`` is the literal ``#...`` body
    (without the leading ``#``) or None.

    Returns None when:
      - there is no git source, or more than one (multi-git PKGBUILDs fall
        through to the slow ``evaluate_vcs_pkgver`` path);
      - any of clone_name/url/fragment still contains an unresolved bash
        variable reference, since the literal we'd compare against is not
        what makepkg would resolve at build time.

    Recognises the makepkg(8) git source forms:
        ``git+<url>[#frag]``
        ``git://...[#frag]``
        ``<name>::<either-of-the-above>``
    """
    sources = globals_.get("source", []) or []
    if isinstance(sources, str):
        sources = [sources]
    git_entries: list[tuple[str, str, str | None]] = []
    for raw in sources:
        s = raw
        clone_name: str | None = None
        if "::" in s:
            clone_name, _, s = s.partition("::")
        if s.startswith("git+"):
            s = s[len("git+"):]
        elif s.startswith("git://"):
            pass
        else:
            continue
        url, _, fragment = s.partition("#")
        fragment = fragment or None
        if clone_name is None:
            base = url.rstrip("/").split("/")[-1]
            if base.endswith(".git"):
                base = base[:-4]
            clone_name = base
        git_entries.append((clone_name, url, fragment))
    if len(git_entries) != 1:
        return None
    clone_name, url, fragment = git_entries[0]
    for piece in (clone_name, url, fragment or ""):
        if _UNRESOLVED_BASH_VAR.search(piece):
            return None
    return (clone_name, url, fragment)


def peek_upstream_commit(
    pkgbuild_dir: Path, *, timeout: int = 30, pkgbase: str | None = None,
) -> str | None:
    """Resolve the current upstream commit SHA via ``git ls-remote``.

    Cheap probe used by ``sysforge update --devel`` to short-circuit the
    full ``evaluate_vcs_pkgver`` pass when nothing has moved since the last
    successful build. Returns a 40-char SHA on success.

    Returns None for non-single-git-source PKGBUILDs, unresolved variable
    references, missing PKGBUILD, ``git`` not on PATH, ls-remote failure
    or timeout, or empty/malformed ls-remote output.
    """
    pkgbuild_dir = Path(pkgbuild_dir)

    # Source freeze (3.0.0-F2). Gated as a *pair* with evaluate_vcs_pkgver:
    # this peek is the cheap short-circuit and None here means "fall through"
    # to the resolve, so gating only this one would make the freeze route
    # every VCS package into the heavier, code-executing path. ``pkgbase`` is
    # the authoritative --thaw name — see evaluate_vcs_pkgver.
    try:
        get_policy().check(KIND_VCS_PEEK, pkgbase or pkgbuild_dir.name)
    except NetworkFrozen as e:
        _log.warn(str(e))
        return None

    pkgbuild_path = pkgbuild_dir / "PKGBUILD"
    if not pkgbuild_path.exists():
        return None
    try:
        meta = parse_pkgbuild(pkgbuild_path)
    except Exception as e:
        _log.warn(f"{pkgbuild_dir}: PKGBUILD parse failed for ls-remote peek: {e}")
        return None
    src = _single_git_source(meta.get("globals", {}))
    if src is None:
        return None
    _, url, fragment = src

    # makepkg fragment grammar (PKGBUILD(5)): key=value pairs joined by '&'.
    # commit=<sha> is a hard pin — no network needed.
    # tag=<t>, branch=<b>, fragment=<ref> all become a refspec for ls-remote.
    ref = "HEAD"
    if fragment:
        for part in fragment.split("&"):
            key, _, val = part.partition("=")
            if key == "commit":
                if _SHA1.match(val):
                    return val
                # Short SHA or non-hex commit pin: we can't compare directly,
                # so fall through to ls-remote against HEAD as a best effort.
                continue
            if key in ("tag", "branch", "fragment") and val:
                ref = val
                break

    try:
        result = run.capture(["git", "ls-remote", url, ref], timeout=timeout)
    except subprocess.TimeoutExpired:
        _log.warn(f"{pkgbuild_dir}: git ls-remote {url} timed out after {timeout}s")
        return None
    if result is None:
        _log.warn(f"{pkgbuild_dir}: git not on PATH for ls-remote peek")
        return None

    if result.returncode != 0:
        tail = "\n".join(result.stderr.strip().splitlines()[-3:])
        _log.warn(
            f"{pkgbuild_dir}: git ls-remote exited {result.returncode}\n{tail}"
        )
        return None

    for line in result.stdout.splitlines():
        sha = line.split("\t", 1)[0].strip()
        if _SHA1.match(sha):
            return sha
    return None


def _held_commit(pkgbuild_dir: Path, clone: str, fragment: str | None) -> str | None:
    """The commit makepkg would check out of its existing mirror of *clone*
    under ``--holdver``, which skips the fetch. None without a mirror."""
    from sysforge.primitives.pacman import get_srcdest
    kind, _, value = (fragment or "").partition("=")
    value = value.partition("?")[0]
    ref = {"branch": f"refs/heads/{value}", "tag": f"refs/tags/{value}^{{commit}}",
           "commit": value}.get(kind, "HEAD")
    for parent in (get_srcdest(), pkgbuild_dir):
        mirror = parent / clone if parent else None
        if mirror is not None and mirror.is_dir():
            r = run.probe(["git", "-C", str(mirror), "rev-parse", "--verify", "-q", ref])
            sha = r.stdout.strip()
            return sha if r.returncode == 0 and _SHA1.match(sha) else None
    return None


def why_source_can_move(pkgbuild_dir: Path, built_commit: str | None) -> str | None:
    """Why building this PKGBUILD again with ``--holdver`` could compile code
    other than last time's, or None when it can't (4.2.0-F5).

    A checksum pins a file, and a full commit hash a git source. Any other git
    source has to sit in makepkg's mirror at *built_commit*, the upstream
    commit last built. What can't be told counts as able to move.
    """
    try:
        globals_ = parse_pkgbuild(Path(pkgbuild_dir) / "PKGBUILD").get("globals", {})
    except Exception as e:  # noqa: BLE001 - unparsable: nothing can be promised
        return f"its PKGBUILD could not be read ({e})"
    sources = globals_.get("source") or []
    sources = [sources] if isinstance(sources, str) else list(sources)
    sums = [v for k, v in globals_.items()
            if k in _CHECKSUM_ARRAYS and isinstance(v, list) and len(v) == len(sources)]
    for i, raw in enumerate(sources):
        url = raw.partition("::")[2] or raw
        scheme = url.partition("://")[0] if "://" in url else ""
        if not scheme:
            if url.startswith("$"):
                return f"its source {raw} could not be resolved"
            continue  # a file beside the PKGBUILD, reviewed with it
        if scheme == "git" or scheme.startswith("git+"):
            if re.fullmatch(r"commit=[0-9a-f]{40}", url.partition("#")[2].partition("?")[0]):
                continue
            single = _single_git_source(globals_)
            held = _held_commit(Path(pkgbuild_dir), single[0], single[2]) if single else None
            if built_commit is None or held != built_commit:
                return "the upstream commit it was last built from is not the one on disk"
        elif scheme.split("+")[0] in ("svn", "hg", "bzr", "fossil"):
            return f"its {scheme.split('+')[0]} source has no recorded commit"
        elif (not url.endswith((".sig", ".asc", ".sign"))
              and all(s[i] == "SKIP" for s in sums)):
            return f"its source {url.rsplit('/', 1)[-1]} has no checksum"
    return None


def _srcdir_candidates(pkgbuild_dir: Path, meta: dict, build_root: Path | None) -> list[Path]:
    """Where makepkg's ``srcdir`` can be, most specific first."""
    from sysforge.primitives.pacman import get_builddir
    out = [] if build_root is None else [Path(build_root) / "src"]
    builddir = get_builddir()
    if builddir is not None:
        globals_ = meta.get("globals", {})
        pkgbase = globals_.get("pkgbase") or globals_.get("pkgname") or pkgbuild_dir.name
        if isinstance(pkgbase, list):
            pkgbase = pkgbase[0] if pkgbase else pkgbuild_dir.name
        out.append(Path(builddir) / pkgbase / "src")
    out.append(pkgbuild_dir / "src")
    return out


def read_built_upstream_commit(pkgbuild_dir: Path, *, timeout: int = 10,
                               build_root: Path | None = None,
                               only_build_root: bool = False) -> str | None:
    """Read the just-built upstream commit SHA from ``srcdir/<clone>/HEAD``.

    Called from the build pipeline immediately after a successful
    ``makepkg`` so the SHA can be persisted in ``build_state.toml`` for the
    next ``--devel`` short-circuit. Returns None for non-single-git-source
    PKGBUILDs, missing clone dir, or rev-parse failures.

    The srcdir is ``<build root>/src``: ``build_root`` (the ``$BUILDDIR/<pkgbase>``
    the build used, ``makepkg_env.build_root``) first, then
    ``pacman.get_builddir()/<pkgbase>``, then the PKGBUILD dir, where makepkg
    builds when ``BUILDDIR`` is unset (3.5.0-B84). ``only_build_root`` looks
    nowhere else: a sandboxed build's tree is in the chroot, and one found on
    the host is from another build (4.0.1-B22).
    """
    pkgbuild_dir = Path(pkgbuild_dir)
    pkgbuild_path = pkgbuild_dir / "PKGBUILD"
    if not pkgbuild_path.exists():
        return None
    try:
        meta = parse_pkgbuild(pkgbuild_path)
    except Exception:
        return None
    src = _single_git_source(meta.get("globals", {}))
    if src is None:
        return None
    clone_name, _, _ = src
    candidates = ([Path(build_root) / "src"] if only_build_root and build_root
                  else _srcdir_candidates(pkgbuild_dir, meta, build_root))
    src_dir = next((d for d in candidates
                    if (d / clone_name).is_dir()), None)
    if src_dir is None:
        return None
    src_dir = src_dir / clone_name
    try:
        result = run.probe(["git", "-C", str(src_dir), "rev-parse", "HEAD"], timeout=timeout)
    except subprocess.TimeoutExpired:
        return None
    if result.returncode != 0:
        return None
    sha = result.stdout.strip()
    return sha if _SHA1.match(sha) else None

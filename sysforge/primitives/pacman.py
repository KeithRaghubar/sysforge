# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""
pacman.py — shared pacman query and batch build/install operations

Single home for all subprocess-level pacman interaction and batch build
infrastructure shared across update, build, and other commands that
build and install packages in batch.

Public API:
    BATCH_STRIP_FLAGS                          — frozenset
    BATCH_EXTRA_FLAGS                          — list[str]
    get_pkgdest()                   → Path | None
    get_builddir()                  → Path | None
    get_srcdest()                   → Path | None
    get_logdest()                   → Path | None
    snapshot_pkg_dir(directory)     → frozenset
    get_pacman_cache_dirs()         → list[Path]
    cached_pkg_files_for(names)     → dict[str, Path | None]
    batch_install_pkgs(pkg_paths, allow_break_deps=…, conflicts_out=…) → bool
    file_conflict_culprits(text)    → dict[pkgname, list[detail]]
    deps_broken_by_install(pkg_paths) → dict[holder, set[dep-spec]]
    read_pkgname_from_file(path)    → str | None
    read_pkg_replaces_from_file(path) → set
    pkg_supersedes_installed(path, installed) → set
    filter_pkgs_to_installed(paths, installed) → (keep, dropped)
    collect_builddeps(pkgbuild_paths) → list
    filter_missing_deps(deps)       → list
    batch_install_makedeps(deps)    → None
    install_repo_pkgs(names)        → None
    remove_pkgs(names)              → None
    reinstall_repo_pkgs(names)      → None
    get_installed_version(pkgname)  → str | None
    get_all_installed_packages()    → dict[str, str]
    get_foreign_packages()          → dict[str, str]
    get_pacman_sync_version(pkgname) → str | None
    checkupdates_map(timeout=60.0)  → dict[str, str] | None
    get_repo_candidate_version(pkgname) → str | None
    reset_repo_candidate_cache()    → None
    get_local_db_entry(pkgname)     → Path | None
    get_package_files(pkgname)      → list[str]
    get_all_package_files()         → dict[pkgname, list[str]]
    owners_of_paths(paths)          → dict[str, str]
    owners_of(candidates)           → dict[Path, str | None]
    get_package_depends(pkgname)    → list[str]
    get_pkgbase(pkgname)            → str | None
"""
import glob
import os
import re
import subprocess
from collections.abc import Container
from pathlib import Path

from sysforge import log
from sysforge.primitives.dep_spec import dep_name
from sysforge.primitives.makepkg_flags import INSTALL_FLAGS, SYNC_FLAGS
from sysforge.primitives.privilege import ensure_credentials, privileged_argv
from sysforge.primitives.pty_runner import strip_ansi
from sysforge.primitives import run
from sysforge.primitives.resource_guard import lift_for_child

_log = log.get_logger("PACMAN")


# ---------------------------------------------------------------------------
# pyalpm — optional fast path for read queries
#
# Set SYSFORGE_PACMAN_NO_PYALPM=1 to force the subprocess fallback even when
# pyalpm is installed (for parity testing).
# ---------------------------------------------------------------------------

try:
    import pyalpm  # type: ignore[import-not-found]
    _HAS_PYALPM = True
except ImportError:
    pyalpm = None  # type: ignore[assignment]
    _HAS_PYALPM = False


def _use_pyalpm() -> bool:
    return _HAS_PYALPM and not os.environ.get("SYSFORGE_PACMAN_NO_PYALPM")


def _alpm():
    """Return the ``pyalpm`` module, narrowed away from its None fallback.

    pyalpm has no type stubs and is an optional import (``pyalpm = None`` when
    absent, see above) so every attribute access on it reads as Optional to
    pyright. Every call site below is already gated by ``_use_pyalpm()``,
    which is True only when the real import succeeded — so this is always
    non-None in practice; the assert makes that provable at each use.
    """
    assert pyalpm is not None  # noqa: S101 — internal invariant, guarded by _use_pyalpm()
    return pyalpm


_PACMAN_CONF = Path("/etc/pacman.conf")
_PACMAN_DB = Path("/var/lib/pacman")
_alpm_handle = None
_alpm_handle_stamp: tuple[int | None, ...] = ()


def _alpm_db_stamp() -> tuple[int | None, ...]:
    """When the local and sync databases last changed.

    Every install, reinstall and removal adds or removes an entry directory
    under ``local``, and a refresh replaces the files in ``sync``, so the two
    directories' mtimes move with them.
    """
    def mtime(path: Path) -> int | None:
        try:
            return path.stat().st_mtime_ns
        except OSError:
            return None
    return tuple(mtime(_PACMAN_DB / d) for d in ("local", "sync"))


def _read_sync_repo_names() -> list[str]:
    """Parse /etc/pacman.conf for [<repo>] section names, skipping [options].

    Honours nothing else (Include, SigLevel, etc.) — we only need the names
    to register sync DBs. Order is preserved so multilib stays last.
    """
    if not _PACMAN_CONF.is_file():
        return ["core", "extra"]
    repos: list[str] = []
    section_re = re.compile(r"^\s*\[([^\]]+)\]\s*$")
    try:
        with _PACMAN_CONF.open(encoding="utf-8") as f:
            for line in f:
                m = section_re.match(line)
                if m and m.group(1) != "options":
                    repos.append(m.group(1))
    except OSError:
        return ["core", "extra"]
    return repos or ["core", "extra"]


def _get_alpm_handle():
    """Return a memoized libalpm handle with sync DBs registered.

    A handle keeps the databases as it first read them, so one is reused only
    until a transaction changes them: kept longer, it answered every question
    after an install with the packages from before it (4.0.1-B20).
    """
    global _alpm_handle, _alpm_handle_stamp
    stamp = _alpm_db_stamp()
    if _alpm_handle is not None and stamp == _alpm_handle_stamp:
        return _alpm_handle
    handle = _alpm().Handle("/", str(_PACMAN_DB))
    for repo in _read_sync_repo_names():
        try:
            handle.register_syncdb(repo, 0)
        except _alpm().error:
            continue
    _alpm_handle, _alpm_handle_stamp = handle, stamp
    return _alpm_handle


# ---------------------------------------------------------------------------
# Batch build flags
# ---------------------------------------------------------------------------

# Flags stripped from each per-package makepkg call during batch update/build.
# Deps are pre-installed in one shot; packages are installed in one shot at the end.
BATCH_STRIP_FLAGS = SYNC_FLAGS | INSTALL_FLAGS

# Always clean the build tree on update — prevents stale $srcdir from a previous
# failed run causing patch-already-applied errors in prepare().
BATCH_EXTRA_FLAGS = ["-C"]


# ---------------------------------------------------------------------------
# PKGDEST
# ---------------------------------------------------------------------------

def _resolve_makepkg_path(key: str) -> Path | None:
    """Resolve a makepkg path variable, mirroring makepkg's own precedence.

    makepkg lets the environment override ``makepkg.conf``, so we check
    ``os.environ`` first, then the layered system conf (``/etc/makepkg.conf``
    → ``$XDG_CONFIG_HOME/pacman/makepkg.conf`` → ``~/.makepkg.conf``). Quotes
    are stripped and ``~``/``$VARS`` expanded. Returns ``None`` when unset
    everywhere so callers can fall back to their own default.
    """
    raw = os.environ.get(key, "")
    if not raw:
        try:
            from sysforge.primitives.config import parse_system_makepkg_conf
            raw = parse_system_makepkg_conf().get(key, "")
        except Exception:
            raw = ""
    raw = raw.strip().strip("\"'")
    if not raw:
        return None
    return Path(os.path.expandvars(raw)).expanduser()


def get_pkgdest() -> Path | None:
    """Return PKGDEST from the env or layered system makepkg.conf, or None."""
    return _resolve_makepkg_path("PKGDEST")


def get_builddir() -> Path | None:
    """Return BUILDDIR from the env or layered system makepkg.conf, or None.

    This is the directory makepkg builds under (``$BUILDDIR/<pkgbase>``); when
    unset, makepkg builds in-place in the PKGBUILD directory, so callers append
    their own fallback.
    """
    return _resolve_makepkg_path("BUILDDIR")


def get_srcdest() -> Path | None:
    """Return SRCDEST from the env or layered system makepkg.conf, or None."""
    return _resolve_makepkg_path("SRCDEST")


def get_logdest() -> Path | None:
    """Return LOGDEST from the env or layered system makepkg.conf, or None.

    With ``OPTIONS+=log``, makepkg writes per-package build logs here rather
    than in the build directory.
    """
    return _resolve_makepkg_path("LOGDEST")


def detect_orphan_artifacts(
    pkgdest: Path,
    installed: dict[str, str],
) -> dict[str, list[Path]]:
    """Classify ``.pkg.tar*`` files in ``pkgdest`` as superseded build leftovers.

    Returns ``{"superseded": [...]}``: artifacts whose pkgname IS installed
    AND whose version is strictly older than the installed version. These
    are stale build outputs that ``--prune`` can safely delete because the
    installed package is, by definition, newer.

    Files newer than the installed version, files matching the installed
    version exactly, files whose pkgname is not installed at all, files
    whose ``.PKGINFO`` can't be read, and files whose filename doesn't parse
    are intentionally NOT classified — the caller can't safely tell whether
    they're stale or kept on purpose (e.g. a build of a kernel branch with
    local commits the user wants to keep around for later install). The
    guiding rule: if ``--prune`` wouldn't safely delete it, don't
    list it. ``.sig`` files are ignored.
    """
    from sysforge.primitives.version import vercmp  # avoid import cycle at module load

    superseded: list[Path] = []
    if not pkgdest.is_dir():
        return {"superseded": superseded}

    for path in sorted(pkgdest.glob("*.pkg.tar*")):
        if path.name.endswith(".sig"):
            continue
        pkgname = read_pkgname_from_file(path)
        if pkgname is None:
            continue
        if pkgname not in installed:
            # Not installed — could be a kept-for-later build, a test
            # artifact, or genuinely abandoned. We can't tell, so we
            # don't surface it.
            continue
        from sysforge.primitives.makepkg_artifacts import _parse_built_pkg_filename
        parsed = _parse_built_pkg_filename(pkgname, path.name)
        if parsed is None:
            continue
        epoch, pkgver, pkgrel = parsed
        artifact_ver = (
            f"{epoch}:{pkgver}-{pkgrel}" if epoch and epoch != "0"
            else f"{pkgver}-{pkgrel}"
        )
        try:
            cmp = vercmp(artifact_ver, installed[pkgname])
        except RuntimeError:
            continue
        if cmp < 0:
            superseded.append(path)

    return {"superseded": superseded}


# ---------------------------------------------------------------------------
# Package file collection
# ---------------------------------------------------------------------------

def snapshot_pkg_dir(directory: Path) -> frozenset:
    """Return frozenset of .pkg.tar* paths (not .sig) in directory.

    Matches both compressed (.pkg.tar.zst, .pkg.tar.xz) and uncompressed
    (.pkg.tar) packages — the latter is produced when PKGEXT='.pkg.tar'.
    """
    if not directory.exists():
        return frozenset()
    return frozenset(
        p for p in directory.glob("*.pkg.tar*")
        if not p.name.endswith(".sig")
    )


# ---------------------------------------------------------------------------
# Pacman cache (offline rollback source)
# ---------------------------------------------------------------------------

_DEFAULT_CACHE_DIR = Path("/var/cache/pacman/pkg")


def get_pacman_cache_dirs() -> list[Path]:
    """Return the configured pacman package cache directories.

    Reads ``CacheDir`` lines from the ``[options]`` section of
    /etc/pacman.conf (there may be several; pacman searches them in order),
    falling back to ``/var/cache/pacman/pkg`` when none are set — pacman's own
    default. Used to locate a previously-installed ``.pkg.tar*`` for offline
    rollback without re-downloading.
    """
    if not _PACMAN_CONF.is_file():
        return [_DEFAULT_CACHE_DIR]
    dirs: list[Path] = []
    in_options = False
    try:
        with _PACMAN_CONF.open(encoding="utf-8") as f:
            for raw in f:
                line = raw.strip()
                if line.startswith("[") and line.endswith("]"):
                    in_options = line == "[options]"
                    continue
                if not in_options or line.startswith("#") or "=" not in line:
                    continue
                key, _, val = line.partition("=")
                if key.strip() == "CacheDir":
                    for token in val.split():
                        dirs.append(Path(token))
    except OSError:
        return [_DEFAULT_CACHE_DIR]
    return dirs or [_DEFAULT_CACHE_DIR]


def cached_pkg_files_for(names) -> dict[str, Path | None]:
    """Locate each installed package's ``.pkg.tar*`` in the pacman cache.

    For every name in ``names`` that is currently installed, resolves its
    installed ``pkgver-pkgrel`` (``pacman -Q``) and finds the matching package
    archive under the configured cache dir(s). The returned dict maps:

      - name → Path     when the exact installed version's archive is cached
      - name → None     when the package is not installed, or its archive is
                        not present in any cache dir (e.g. cleared by paccache)

    The caller (toolchain stage snapshot) uses a complete mapping as the
    offline-undo source: ``batch_install_pkgs(list-of-Paths)`` reinstalls the
    prior-good set in one ``pacman -U`` transaction. ``None`` entries are how
    the caller learns auto-undo can't fully restore and warns up front.

    Matching is exact on ``<name>-<pkgver>-<pkgrel>-<arch>.pkg.tar*`` so a
    prefix collision (``llvm`` vs ``llvm-libs``) can't return the wrong file.
    """
    cache_dirs = get_pacman_cache_dirs()
    result: dict[str, Path | None] = {}
    for name in names:
        ver = get_installed_version(name)
        if ver is None:
            result[name] = None
            continue
        # Built archives are <name>-<pkgver>-<pkgrel>-<arch>.pkg.tar* — the
        # name+version prefix is followed by a '-<arch>' segment, so anchor on
        # "<name>-<ver>-" to avoid matching <name>-libs-<ver>.
        prefix = f"{name}-{ver}-"
        found: Path | None = None
        for cache_dir in cache_dirs:
            if not cache_dir.is_dir():
                continue
            for cand in sorted(cache_dir.glob(f"{name}-{ver}-*.pkg.tar*")):
                if cand.name.endswith(".sig"):
                    continue
                if cand.name.startswith(prefix):
                    found = cand
                    break
            if found is not None:
                break
        result[name] = found
    return result


def cached_repo_pkg_file(name: str, version: str) -> Path | None:
    """The cached *repo* archive of ``name`` at ``version`` (``[epoch:]pkgver-pkgrel``).

    Unlike :func:`cached_pkg_files_for`, keyed on the version asked for, not the
    installed one, and only an archive with a detached ``.sig`` beside it
    counts: repo downloads carry one and a locally built package never does, so
    a sysforge build that reached the cache is never taken for stock
    (3.5.0-F4). Exact ``<name>-<version>-`` prefix, as there. Never downloads.
    """
    prefix = f"{name}-{version}-"
    for cache_dir in get_pacman_cache_dirs():
        if not cache_dir.is_dir():
            continue
        for cand in sorted(cache_dir.glob(f"{glob.escape(prefix)}*.pkg.tar*")):
            if cand.name.endswith(".sig") or not cand.name.startswith(prefix):
                continue
            if cand.with_name(cand.name + ".sig").is_file():
                return cand
    return None


# ---------------------------------------------------------------------------
# Package install
# ---------------------------------------------------------------------------

def read_pkgname_from_file(path) -> str | None:
    """Return the pkgname recorded in a built package's .PKGINFO, or None.

    Uses bsdtar (already required by makepkg) to read the embedded
    .PKGINFO without fully extracting the archive.
    """
    try:
        result = run.probe(["bsdtar", "-xOqf", str(path), ".PKGINFO"], timeout=10)
    except subprocess.SubprocessError:
        return None
    if result.returncode != 0:
        return None
    for line in result.stdout.splitlines():
        if line.startswith("pkgname = "):
            return line[len("pkgname = "):].strip()
    return None


def _read_pkginfo_names(path, keys: tuple, exact: tuple = ()) -> dict:
    """Return {key: set of bare names} for the given .PKGINFO keys.

    One bsdtar per package, not one per field. Beware the key spellings:
    makepkg's ``write_kv_pair`` emits ``replaces`` and ``provides`` plural but
    ``conflict`` and ``depend`` **singular** — the .PKGINFO names are not the
    PKGBUILD array names. Version constraints (``foo<1.0``, ``wayland=1.26``)
    are stripped to the bare name; keys in *exact* also keep the unstripped
    value. Empty sets on any read failure.
    """
    out: dict = {k: set() for k in keys}
    try:
        result = run.probe(["bsdtar", "-xOqf", str(path), ".PKGINFO"], timeout=10)
    except subprocess.SubprocessError:
        return out
    if result.returncode != 0:
        return out
    for line in result.stdout.splitlines():
        for key in keys:
            prefix = f"{key} = "
            if line.startswith(prefix):
                val = line[len(prefix):].strip()
                name = re.split(r"[<>=]", val, maxsplit=1)[0].strip()
                if name:
                    out[key].add(name)
                    if key in exact:
                        out[key].add(val)
                break
    return out


def read_pkg_replaces_from_file(path) -> set:
    """Return the set of names a built package ``replaces`` (from its .PKGINFO).

    Used by :func:`filter_pkgs_to_installed` to keep a conflict-mode renamed
    artifact (``mesa-sysforge`` from a ``--pgo=use`` build) whose own pkgname is
    on neither the installed nor the requested list but which replaces a stock
    package that is. Empty set on any read failure.
    """
    return _read_pkginfo_names(path, ("replaces",))["replaces"]


def read_pkginfo_relations(path) -> dict:
    """Return ``{"depend": …, "provides": …}`` bare names from a built package.

    The edges a not-yet-installed artifact brings with it, for walking a
    dependency closure the host's local DB cannot see yet (the build sandbox's
    session seeding). Runtime ``depend`` only; ``provides`` keeps each
    versioned entry's exact form too (see :func:`get_provider_map`). Empty sets
    on any read failure.
    """
    return _read_pkginfo_names(path, ("depend", "provides"), exact=("provides",))


def _bare_name(dep: str) -> str:
    """Strip a version constraint (``foo<1.0``, ``wayland=1.26``) to the bare name."""
    return re.split(r"[<>=]", dep, maxsplit=1)[0].strip()


def supersedes_names(replaces, conflicts, provides) -> set:
    """The names a package declares itself a drop-in replacement for.

    ``replaces`` outright, plus every name it both ``conflicts`` with **and**
    ``provides`` (the AUR ``-git`` idiom). Pure rule over the three relation
    lists, version constraints ignored — the single home shared by
    :func:`pkg_supersedes_installed` (a built ``.pkg.tar``) and
    :func:`get_installed_substitutes` (the local DB).
    """
    rep = {_bare_name(d) for d in replaces} - {""}
    con = {_bare_name(d) for d in conflicts} - {""}
    prov = {_bare_name(d) for d in provides} - {""}
    return rep | (con & prov)


def pkg_supersedes_installed(path, installed: set) -> set:
    """Return the installed names this built package deliberately displaces.

    The one home for "this is an intended drop-in replacement", which packages
    declare two different ways:

    * an explicit ``replaces`` naming the installed package — what a
      conflict-mode ``-sysforge`` rename emits; and
    * the AUR ``-git`` idiom: ``conflicts`` **and** ``provides`` naming the same
      installed package (``wayland-git`` declares ``conflict = wayland`` plus
      ``provides = wayland=<ver>`` and no ``replaces`` at all).

    Requiring *both* halves of the second form is what keeps this narrow: a
    package that conflicts with something it does not provide is an unexpected
    collision, not a substitution, and must still stop the transaction for
    review. Empty set on any read failure — unreadable metadata never widens
    what gets auto-confirmed.

    A package never supersedes itself: some AUR packages declare the pair on
    their own name (cbonsai's ``provides=(cbonsai) conflicts=(cbonsai)``), and
    reinstalling one is no drop-in. Counting it would put ``--ask=4`` on the
    whole batch, which pacman applies to every conflict question in the
    transaction (4.0.0-B4).
    """
    fields = _read_pkginfo_names(
        path, ("pkgname", "replaces", "conflict", "provides"))
    return (supersedes_names(
        fields["replaces"], fields["conflict"], fields["provides"],
    ) - fields["pkgname"]) & installed


def filter_pkgs_to_installed(
    pkg_paths: list, installed: set,
) -> tuple[list, list]:
    """Split pkg files into (keep, dropped) by whether pkgname is in ``installed``.

    Built split-pkgbase runs emit .pkg.tar files for every sub-package, even
    ones the user never installed. Returns ``(keep, dropped)`` where
    ``dropped`` is ``[(path, pkgname)]``. Files whose pkgname can't be read
    fall through to ``keep`` so the caller can let pacman surface the error.

    A conflict-mode ``-sysforge`` rename (e.g. ``mesa --pgo=use`` → builds
    ``mesa-sysforge``) produces a pkgname on neither the installed nor the
    requested list, so the bare-pkgname test would wrongly drop it. Such a
    package declares ``replaces = <stock name>``; if any replaced name is in
    ``installed`` it is the drop-in the user asked for and is kept.
    """
    keep: list = []
    dropped: list = []
    for p in pkg_paths:
        pn = read_pkgname_from_file(p)
        if pn is None or pn in installed or read_pkg_replaces_from_file(p) & installed:
            keep.append(p)
        else:
            dropped.append((p, pn))
    return keep, dropped


# Matches pacman's transaction-preparation refusal when an upgrade would leave
# an installed package's dependency unsatisfied:
#   :: installing egl-wayland-git (1.1.21.r12.g5f743e6-1) breaks dependency
#      'egl-wayland-git=1.1.21.r10.g9cb24d8' required by lib32-egl-wayland-git
# pacman splits this refusal across BOTH streams: the generic "error: failed to
# prepare transaction" header goes to stderr, while the ``::`` line above —
# the only part naming the dependency and its holder — goes to stdout. Both
# must be read; parsing either alone silently finds nothing.
_BREAKS_DEP_RE = re.compile(
    r"breaks dependency '(?P<dep>[^']+)' required by (?P<holder>\S+)"
)


def deps_broken_by_install(pkg_paths: list, *, answers: "list[str] | tuple" = ()) -> dict:
    """Dry-run the install; report whose dependencies it would break.

    Returns ``{installed-pkgname: {dep-spec, ...}}`` — empty when the
    transaction prepares cleanly. ``pacman -U --print`` resolves the full
    transaction and then prints it instead of committing, so this is both
    unprivileged (no ``sudo`` prompt) and side-effect free; it is the probe
    behind :func:`batch_install_pkgs`'s ``allow_break_deps``.

    Both streams are captured and scanned together: pacman puts the ``::``
    detail line on stdout and only the generic header on stderr, so a probe
    reading one stream reports no breakage however badly the transaction is
    refused (3.1.0-B16).

    Any unexpected failure returns ``{}`` — "no *known* breakage". The caller
    treats that as "do not relax dependency checking", so a probe that cannot
    speak never widens what the real transaction is allowed to do.

    ``answers`` are the prompt answers the real install passes (``--ask=4``
    for a drop-in replacement): without them the probe stops at the conflict
    the install would auto-confirm and never reaches the dependency check
    (3.5.0-B90).
    """
    result = run.probe(
        ["pacman", "-U", "--print", *answers] + [str(p) for p in pkg_paths],
        stderr=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )
    if result.returncode == 0:
        return {}
    broken: dict = {}
    for m in _BREAKS_DEP_RE.finditer((result.stdout or "") + (result.stderr or "")):
        broken.setdefault(m.group("holder"), set()).add(m.group("dep"))
    return broken


# pacman's per-file line under "failed to commit transaction (conflicting
# files)": ``<pkgname>: <path> exists in filesystem`` — with a trailing
# ``(owned by <pkg>)`` when another package claims the path. The pkgname is
# the *incoming* package, i.e. the one to leave out of a retry.
_FILE_CONFLICT_RE = re.compile(
    r"^(?P<pkg>[^\s:]+): (?P<detail>/.+ exists in filesystem.*)$", re.MULTILINE,
)


def file_conflict_culprits(text: str) -> dict:
    """Return ``{pkgname: [detail, ...]}`` from a refused ``pacman -U``'s output.

    Empty unless pacman refused on file conflicts — any other refusal (deps,
    signatures, a locked DB) names no single package to leave out. 3.2.0-B33.
    """
    culprits: dict = {}
    for m in _FILE_CONFLICT_RE.finditer(strip_ansi(text or "")):
        culprits.setdefault(m.group("pkg"), []).append(m.group("detail").strip())
    return culprits


def conflict_questions(batch: list, installed: list) -> set:
    """Installed names a ``pacman -U`` of *batch* would ask to remove.

    Pure. ``batch`` is ``[(pkgname, conflicts, provides)]`` for the built
    packages, ``installed`` the local DB as ``[(pkgname, conflicts,
    provides)]``; relation entries may carry version constraints. pacman
    raises ``ALPM_QUESTION_CONFLICT_PKG`` for an installed package when a
    built one's ``conflicts`` names it or something it provides, or when its
    own ``conflicts`` names a built one or something that provides. An
    installed package the batch reinstalls is upgraded, not asked about, and a
    package never conflicts with itself.

    Version constraints are dropped, so a versioned conflict the installed
    version would not satisfy still counts. That over-reports, which only ever
    withholds ``--ask=4`` (the safe side), never widens it.
    """
    built = [(name, {_bare_name(c) for c in con} - {""},
              {name} | {_bare_name(p) for p in prov} - {""})
             for name, con, prov in batch]
    batch_names = {name for name, _con, _prov in built}
    asked: set = set()
    for iname, icon, iprov in installed:
        if iname in batch_names:
            continue
        inames = {iname} | {_bare_name(p) for p in iprov} - {""}
        iconflicts = {_bare_name(c) for c in icon} - {""}
        for _bname, bcon, bnames in built:
            if bcon & inames or iconflicts & bnames:
                asked.add(iname)
                break
    return asked


def batch_conflict_questions(pkg_paths: list) -> set:
    """:func:`conflict_questions` for built package files against the local DB.

    One ``.PKGINFO`` read per package. ``set()`` when no built package carries
    a ``conflict`` and no installed package conflicts with any of them, as
    well as on unreadable metadata (each unreadable file contributes nothing).
    """
    batch = []
    for p in pkg_paths:
        f = _read_pkginfo_names(p, ("pkgname", "conflict", "provides"))
        for name in f["pkgname"]:
            batch.append((name, f["conflict"], f["provides"]))
    if not batch:
        return set()
    installed = [(name, conflicts, provides)
                 for name, _v, _r, conflicts, provides in _installed_relation_rows()]
    return conflict_questions(batch, installed)


def batch_install_pkgs(
    pkg_paths: list,
    *,
    interactive: bool = False,
    allow_break_deps: "frozenset[str] | set[str]" = frozenset(),
    conflicts_out: "dict | None" = None,
) -> bool:
    """Install all built packages in one sudo pacman -U call. Returns True on success.

    With ``interactive=True`` the ``--noconfirm`` flag is dropped and the
    pacman streams stay inherited (not captured), so a package-conflict
    question (``X and Y are in conflict. Remove Y? [y/N]``) is put to the
    operator on the controlling TTY instead of being auto-answered ``N`` by
    ``--noconfirm`` and aborting the transaction (B6).

    Non-interactive runs (the default, and every ``sysforge update``) still
    auto-answer that prompt ``N`` — fatal for a deliberate drop-in replacement,
    of which there are two flavours: a conflict-mode ``-sysforge`` rename
    (``replaces = <stock name>``), and an AUR ``-git`` package that conflicts
    with and provides the stock name (``wayland-git`` over ``wayland``). pacman
    auto-processes neither on a local ``-U`` — ``replaces`` is honoured only
    during a sync upgrade — so it raises the conflict prompt regardless.
    When a built package supersedes something currently installed per
    :func:`pkg_supersedes_installed`, pass ``--ask=4``
    (``ALPM_QUESTION_CONFLICT_PKG``) so that intended removal is auto-confirmed
    — but only when **every** conflict question the batch raises
    (:func:`batch_conflict_questions`) is about a superseded package. pacman
    applies the one answer to every conflict question in the transaction, so a
    drop-in sharing a batch with an unrelated conflict would otherwise remove
    that package unasked (4.0.0-B5); then the flag is withheld, pacman answers
    N, and the install stops as it would with no drop-in present. Absent a
    drop-in the prompt keeps its safe default too.

    ``allow_break_deps`` names installed packages whose dependencies this
    install may break — the intra-batch exact-pin deadlock (3.1.0-B14). When a
    batch member pins a sibling by exact version (``depends=("foo=$pkgver")``),
    pacman refuses to upgrade the sibling alone, and the only package that
    would satisfy the new pin is the artifact this run has not built yet: no
    single transaction is valid. Passing the *later* batch members here lets
    the install proceed with ``--nodeps``, because those holders are about to
    be replaced in this very run. A single ``--nodeps`` (version checks only,
    not ``-dd``) is deliberate: a genuinely absent dependency still aborts.
    The relaxation is applied only when :func:`deps_broken_by_install` confirms
    every affected holder is in the set — breakage anywhere else keeps
    dependency enforcement fully on.

    ``conflicts_out``, when given, receives :func:`file_conflict_culprits` of a
    refused non-interactive transaction, so the caller can retry without the
    offending packages (3.2.0-B33). This function never retries itself: the
    toolchain rollback wants all-or-nothing, and which subset is acceptable
    is the caller's policy. Interactive runs do not capture pacman's output,
    so it stays empty there.
    """
    missing = [p for p in pkg_paths if not Path(p).exists()]
    if missing:
        for p in missing:
            _log.warn(f"Package file gone before install (removed by hook?): {p}")
        pkg_paths = [p for p in pkg_paths if Path(p).exists()]
    if not pkg_paths:
        _log.error("No package files remain to install after filtering missing paths")
        return False
    _log.info(f"Batch-installing {len(pkg_paths)} built package file(s)")
    argv = privileged_argv(["pacman", "-U"])
    if not interactive:
        argv.append("--noconfirm")
        # Auto-confirm only the intended drop-in replacement; see the docstring
        # and `pkg_supersedes_installed` for what qualifies.
        installed = set(get_all_installed_packages().keys())
        superseded: set = set()
        for p in pkg_paths:
            superseded |= pkg_supersedes_installed(p, installed)
        unexpected = (batch_conflict_questions(pkg_paths) - superseded
                      if superseded else set())
        if unexpected:
            _log.warn(
                "Not auto-confirming the drop-in replacement of "
                f"{', '.join(sorted(superseded))}: this install also conflicts "
                f"with {', '.join(sorted(unexpected))}, which no built package "
                "declares it replaces, and pacman would answer every conflict "
                "the same way"
            )
        elif superseded:
            _log.info(
                "Auto-confirming the replacement of "
                f"{', '.join(sorted(superseded))} (declared by the built "
                "package as a drop-in)"
            )
            argv.append("--ask=4")
    if allow_break_deps:
        broken = deps_broken_by_install(
            pkg_paths, answers=[a for a in argv if a.startswith("--ask=")])
        if broken and set(broken).issubset(set(allow_break_deps)):
            _log.info(
                "Relaxing dependency checks (--nodeps): this install breaks the "
                "stale pin(s) "
                + ", ".join(
                    f"{dep!r} held by {holder}"
                    for holder, deps in sorted(broken.items())
                    for dep in sorted(deps)
                )
                + ": every holder is a later member of this batch, about to "
                "be rebuilt and reinstalled in this run"
            )
            argv.append("--nodeps")
        elif broken:
            _log.warn(
                "Install would break dependencies held outside this batch: "
                + ", ".join(sorted(set(broken) - set(allow_break_deps)))
                + ": leaving dependency checks enforced"
            )
    argv += [str(p) for p in pkg_paths]
    # Interactive: inherit pacman's streams so the conflict prompt is visible
    # and stdin can answer it. Non-interactive: capture stderr to relay it.
    run_kwargs: dict = {} if interactive else {"stderr": subprocess.PIPE, "text": True}
    # Prompt (if sudo must) now, with the bar yielded — this runs inside the
    # `building` tracker for a just-in-time install (3.3.0-F3).
    ensure_credentials()
    if interactive:
        # Interactive runs keep pacman's prompts working on the terminal, and
        # since 3.3.0-B21 its output (hooks included) is also kept in the run
        # log — before, it went only to the terminal, which is what made the
        # intra-batch pin deadlock hard to diagnose (3.1.0-B14).
        returncode, tail = run_logged_transaction(argv)
        if returncode != 0:
            _log.error(f"pacman -U exited {returncode}; last output:")
            for line in tail:
                _log.error(f"  {line}")
            return False
    else:
        result = subprocess.run(argv, **run_kwargs, preexec_fn=lift_for_child)  # noqa: TID251 — privileged pacman -U; stderr parsed for file conflicts
        if result.returncode != 0:
            if result.stderr:
                for line in result.stderr.splitlines():
                    _log.error(line)
                if conflicts_out is not None:
                    conflicts_out.update(file_conflict_culprits(result.stderr))
            return False
    record_installed_artifacts(pkg_paths)
    return True


def record_installed_artifacts(pkg_paths, sentinel_dir=None) -> None:
    """Record a successful ``pacman -U`` of sysforge's own *pkg_paths*.

    Every such install calls this (3.5.0-B64), so the reconcile can tell them
    apart from an external ``pacman -S``, which demotes a source-built entry.
    Best-effort: a missing marker never fails the install. *sentinel_dir* is
    for an install into another root (``configure``'s target).
    """
    from sysforge.primitives.install_reconcile import record_self_install
    record_self_install(
        [n for n in (read_pkgname_from_file(p) for p in pkg_paths) if n],
        sentinel_dir=sentinel_dir,
    )
    if sentinel_dir is None:
        from sysforge.primitives import installed_artifacts
        installed_artifacts.record(pkg_paths)


# A pacman hook that failed: libalpm's hook wrapper prints the WARNING when a
# hook command exits non-zero (DKMS, mkinitcpio), and dkms/mkinitcpio print
# ``Error!``/``==> ERROR:`` themselves. pacman still exits 0 for all of them.
_HOOK_FAILURE_RE = re.compile(r"==> WARNING: .*exited \d+\s*$|^\s*Error!|==> ERROR:")
# pacman waiting for an answer: ``[Y/n]`` (translated, ``[O/n]`` in French) or
# ``(default=1):`` for a numbered choice, ending a line with no newline.
_PROMPT_RE = re.compile(r"(?:\[[^\s\[\]/]+/[^\s\[\]/]+\]|\(\S+=[^()]*\):)\s*$")
# Lines kept for a failing transaction's error message.
_TRANSACTION_TAIL = 30


def run_logged_transaction(argv: list[str]) -> tuple[int, list[str]]:
    """Run a pacman transaction on a pty, keeping its output (3.3.0-B21).

    Output is forwarded to the terminal as it arrives and each ANSI-stripped
    line is also written to the run log (``log.transcript``), so a hook's
    output (DKMS builds, mkinitcpio) survives the scrollback. A failed hook
    line is raised to ``warn()`` because pacman exits 0 for it. No rows are
    reserved, so stdin stays inherited and pacman's prompts still work. While
    one waits the progress clock stops, so a stage's install time is not the
    time the user took to answer (4.1.0-B16).
    Returns ``(returncode, last lines)``.
    """
    from sysforge import log as _rootlog
    from sysforge.primitives import pty_runner

    lines: list[str] = []

    def on_line(raw: str) -> None:
        line = pty_runner.strip_ansi(raw).rstrip()
        lines.append(line)
        _rootlog.transcript("[PACMAN]", line)
        if _HOOK_FAILURE_RE.search(line):
            _log.warn(f"pacman hook reported a failure: {line.strip()}")

    rc = pty_runner.run_with_pty(
        argv, cwd=Path.cwd(), env=dict(os.environ), line_callback=on_line,
        forward_bytes=True, reserve_bottom_rows=0, prompt_re=_PROMPT_RE)
    return rc, lines[-_TRANSACTION_TAIL:]


# ---------------------------------------------------------------------------
# Makedep handling
# ---------------------------------------------------------------------------

# PKGBUILD globals keys that name packages which must be installed before a
# `-s`-stripped batch build can proceed. makepkg checks runtime ``depends`` as
# well as ``makedepends``/``checkdepends`` before building (see /usr/bin/makepkg
# "Checking runtime dependencies…"); with ``-s`` stripped it does not install
# them, so every one must already be present or the build aborts (exit 8).
_BUILD_DEP_KEYS = ("depends", "makedepends", "checkdepends")

# PKGBUILD(5) pkgname grammar: alphanumerics and @._+-, not starting with a
# hyphen or a dot.
_PKGNAME_RE = re.compile(r"[A-Za-z0-9@_+][A-Za-z0-9@._+-]*")


def _collect_dep_names(pkgbuild_paths: list, keys, *, strict: bool = False) -> list:
    """Parse PKGBUILDs and return a sorted unique list of names from ``keys``.

    Version constraints are stripped ("cmake>=3.16" → "cmake") and any token whose
    name the static parser left as un-evaluated shell syntax is skipped so it is never
    handed to the repo ``pacman -S`` transaction as a bogus name.

    An unreadable PKGBUILD warns and is skipped by default, which suits the
    best-effort dep pre-install. ``strict=True`` re-raises instead, for callers
    to whom an empty result is indistinguishable from "has no deps" and that
    difference matters (the sandbox's dep injection, 3.2.0-B19).
    """
    from sysforge.primitives.pkgbuild_meta import parse_pkgbuild
    deps: set = set()
    for path in pkgbuild_paths:
        try:
            globals_ = parse_pkgbuild(path).get("globals", {})
            for key in keys:
                raw = globals_.get(key, [])
                if isinstance(raw, str):
                    raw = [raw]
                for dep in raw:
                    name = dep_name(dep)
                    if name is None:
                        continue
                    if not _PKGNAME_RE.fullmatch(name):
                        # A name pacman's grammar rejects (a leading `-` would
                        # parse as an option to a root pacman) never reaches
                        # a transaction (3.5.0-B53).
                        _log.warn(f"{Path(path).parent.name}: ignoring invalid "
                                  f"dependency name {name!r}")
                        continue
                    deps.add(name)
        except (OSError, KeyError, ValueError) as e:
            if strict:
                raise
            _log.warn(f"deps parse error ({Path(path).parent.name}): {e}")
    return sorted(deps)


def collect_builddeps(pkgbuild_paths: list, *, strict: bool = False) -> list:
    """Parse PKGBUILDs and return their depends + makedepends + checkdepends.

    The full set of packages makepkg requires present before building. Used by
    ``build_core.prepare_deps`` so the ``-s``-stripped batch build does not abort
    on a missing repo runtime ``depends`` (makepkg checks those too, not only
    makedepends).
    """
    return _collect_dep_names(pkgbuild_paths, _BUILD_DEP_KEYS, strict=strict)


def filter_missing_deps(deps: list) -> list:
    """Return the subset of deps not satisfiable by current pacman packages."""
    if not deps:
        return []
    if _use_pyalpm():
        try:
            localdb = _get_alpm_handle().get_localdb()
            return [
                dep for dep in deps
                if _alpm().find_satisfier(localdb.pkgcache, dep) is None
            ]
        except _alpm().error:
            pass
    result = run.probe(["pacman", "-T", "--", *deps])
    # pacman -T exits 0 if all satisfied, 127 if any are missing.
    # The missing deps are printed to stdout.
    return result.stdout.split()


def batch_install_makedeps(deps: list) -> None:
    _log.info(f"Batch-installing {len(deps)} missing makedep(s): {deps}")
    ensure_credentials()
    result = subprocess.run(  # noqa: TID251 — privileged pacman inherits the TTY, status inspected
        privileged_argv(["pacman", "-S", "--needed", "--noconfirm", "--", *deps]),
        preexec_fn=lift_for_child,
    )
    if result.returncode != 0:
        raise RuntimeError(f"makedep install failed (exit {result.returncode})")


def install_repo_pkgs(names: list, *, needed: bool = True) -> None:
    """Install repo packages via ``sudo pacman -S --needed --noconfirm``.

    ``needed=False`` drops ``--needed``, so a sysforge build at the repo's
    version is replaced too.

    Mutates the system; callers wrap this in an install-bearing sentinel scope.
    Raises RuntimeError on a non-zero pacman exit.
    """
    _log.info(f"Installing {len(names)} repo package(s): {names}")
    ensure_credentials()
    result = subprocess.run(  # noqa: TID251 — privileged pacman inherits the TTY, status inspected
        privileged_argv(["pacman", "-S", *(["--needed"] if needed else []),
                         "--noconfirm", "--", *names]),
        preexec_fn=lift_for_child,
    )
    if result.returncode != 0:
        raise RuntimeError(f"repo install failed (exit {result.returncode})")


def remove_pkgs(names: list, *, nodeps: bool = False) -> None:
    """Remove packages via ``sudo pacman -R --noconfirm``.

    Used by ``revert-to-stock`` to drop a renamed optimized build
    (e.g. ``mesa-sysforge``) before reinstalling the stock package. No-op
    on an empty list so callers need not guard. ``nodeps`` (``-Rdd``) removes a
    package something installed still depends on, for a caller that reinstalls
    the dependent's replacement right after (toolchain rollback, 3.5.0-B146).
    """
    if not names:
        return
    flag = "-Rdd" if nodeps else "-R"
    subprocess.run(  # noqa: TID251 — privileged; CalledProcessError is this helper's contract
        privileged_argv(["pacman", flag, "--noconfirm", "--", *names]),
        check=True,
        preexec_fn=lift_for_child,
    )


def reinstall_repo_pkgs(names: list, *, replace: bool = False) -> None:
    """(Re)install repo packages via ``sudo pacman -S --noconfirm`` (no
    ``--needed``), so a source-built package at the repo version is replaced
    by the repo binary. Used by ``revert-to-stock``. No-op on empty list.

    ``replace`` marks an intended swap over installed conflict-mode
    ``-sysforge`` builds. ``--noconfirm`` answers pacman's conflict question
    (``Remove mesa-sysforge? [y/N]``) with its default N, aborting the
    transaction, so ``replace`` adds ``--ask=4`` (``ALPM_QUESTION_CONFLICT_PKG``)
    to auto-confirm it, the same answer :func:`batch_install_pkgs` gives an
    intended drop-in (3.3.0-B6). Without it the safe default stands.
    """
    if not names:
        return
    argv = ["pacman", "-S", "--noconfirm"]
    if replace:
        argv.append("--ask=4")
    subprocess.run(privileged_argv([*argv, "--", *names]), check=True, preexec_fn=lift_for_child)  # noqa: TID251 — privileged; CalledProcessError is this helper's contract


def uninstall_pkgs(names: list, extra_flags: list | None = None) -> None:
    """Remove packages via ``sudo pacman -Rnsu`` (interactive confirmation).

    Distinct from :func:`remove_pkgs` (``-R --noconfirm``, used by
    revert-to-stock before an immediate reinstall). Here the removal is the
    whole point, so:

      ``-n`` skip ``.pacsave`` backups; ``-s`` recurse now-orphaned deps;
      ``-u`` restrict recursion to packages nothing else needs (won't strand a
      still-required dep).

    No ``--noconfirm`` -- pacman prints its own transaction + confirmation. No-op
    on an empty list. Raises ``subprocess.CalledProcessError`` on non-zero exit.
    """
    if not names:
        return
    argv = privileged_argv(["pacman", "-Rnsu", *(extra_flags or []), "--", *names])
    subprocess.run(argv, check=True, preexec_fn=lift_for_child)  # noqa: TID251 — privileged, interactive confirmation; CalledProcessError is this helper's contract


def _search(flag: str, term: str) -> str:
    """Run ``pacman <flag> --color always <term>``; return captured stdout.

    Forced colour preserves pacman's native rendering while capture lets the
    caller omit an empty section. Empty string on no match (exit != 0).
    """
    result = run.probe(["pacman", flag, "--color", "always", term])
    return result.stdout if result.returncode == 0 else ""


def search_local(term: str) -> str:
    """Installed packages matching ``term`` (``pacman -Qs``). Empty if none."""
    return _search("-Qs", term)


def search_repo(term: str) -> str:
    """Sync-DB packages matching ``term`` (``pacman -Ss``). Empty if none."""
    return _search("-Ss", term)


# ---------------------------------------------------------------------------
# Package queries
# ---------------------------------------------------------------------------

def get_installed_version(pkgname: str) -> str | None:
    """Run `pacman -Q pkgname`, return version string or None if not installed."""
    if _use_pyalpm():
        try:
            pkg = _get_alpm_handle().get_localdb().get_pkg(pkgname)
            return pkg.version if pkg else None
        except _alpm().error:
            pass
    result = run.probe(["pacman", "-Q", pkgname])
    if result.returncode != 0:
        return None
    # Output format: "pkgname version\n"
    parts = result.stdout.strip().split()
    return parts[1] if len(parts) >= 2 else None


def get_all_installed_packages() -> dict[str, str]:
    """Run `pacman -Q` and return {pkgname: installed_version} for all installed packages."""
    if _use_pyalpm():
        try:
            localdb = _get_alpm_handle().get_localdb()
            return {pkg.name: pkg.version for pkg in localdb.pkgcache}
        except _alpm().error:
            pass
    result = run.probe(["pacman", "-Q"])
    if result.returncode != 0:
        return {}
    packages = {}
    for line in result.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 2:
            packages[parts[0]] = parts[1]
    return packages


def diff_installed(
    before: dict[str, str],
    after: dict[str, str],
) -> dict[str, tuple[str | None, str | None]]:
    """Diff two :func:`get_all_installed_packages` snapshots (3.0.0-F5).

    Returns ``{pkgname: (old_version, new_version)}`` for every package whose
    installed state changed: an upgrade or downgrade carries both sides, a
    newly-installed package carries ``(None, new)`` and a removed one
    ``(old, None)``. Unchanged packages are omitted, so an empty dict means the
    transaction touched nothing.

    This is the reporting seam for the flag-triggered ``pacman -Syu``, which
    hands the whole transaction to pacman and so has no classified package list
    to render from. Reading the local DB back afterwards reports what pacman
    actually did rather than what a second resolver predicted.
    """
    changed: dict[str, tuple[str | None, str | None]] = {}
    for name, old in before.items():
        new_ver = after.get(name)
        if new_ver != old:
            changed[name] = (old, new_ver)
    for name, new_ver in after.items():
        if name not in before:
            changed[name] = (None, new_ver)
    return changed


InstalledFacts = tuple[str, int | None, int | None]


def get_installed_facts(root=None) -> dict[str, InstalledFacts]:
    """Return ``{pkgname: (version, installed_size, build_date)}`` for all installed packages.

    One pass over the local DB. Installed size and build date (epoch seconds)
    ride along free from the same pyalpm record (``pkg.isize``,
    ``pkg.builddate``), so the change summary's size column and its rebuild
    detection cost no extra query: a repackage at the same version and size
    differs only in its build date (4.0.1-B11). Falls back to ``pacman -Qi``
    (under the C locale, so ``Build Date`` parses) when pyalpm is unavailable.

    ``root`` reads another system's DB (the install stage's mounted target,
    2.6.1-F27) straight from ``<root>/var/lib/pacman/local/*/desc``, so neither
    pacman nor alpm has to be pointed at it. A root with no local DB raises —
    never an empty dict that would read as "nothing installed".
    """
    if root is not None:
        return _local_db_facts(Path(root) / "var/lib/pacman/local")

    if _use_pyalpm():
        try:
            localdb = _get_alpm_handle().get_localdb()
            return {pkg.name: (pkg.version, pkg.isize, pkg.builddate or None)
                    for pkg in localdb.pkgcache}
        except _alpm().error:
            pass

    result = run.probe(["pacman", "-Qi"], env={**os.environ, "LC_ALL": "C"})
    if result.returncode != 0:
        # Unlike get_all_installed_packages()'s {} fallback, this is a diff
        # input: an installed Arch system with zero packages does not exist,
        # so an empty result here is unambiguously a read failure, not a
        # defensible "assume nothing". Raise so every caller — not just
        # change_report.snapshot() — gets an honest failure signal instead of
        # a silently empty dict that reads as "nothing installed".
        raise RuntimeError(
            f"pacman -Qi failed (exit {result.returncode}): "
            f"{result.stderr.strip() or 'no output'}"
        )
    return _parse_qi_facts(result.stdout)


def _local_db_facts(db_dir: Path) -> dict[str, InstalledFacts]:
    """``{name: (version, isize, builddate)}`` from a local DB's ``desc`` files.

    ``desc`` is libalpm's on-disk record: ``%NAME%`` / ``%VERSION%`` /
    ``%SIZE%`` / ``%BUILDDATE%`` headers, each followed by its value line(s) and a blank line.
    Raises when the DB directory is absent or unreadable.
    """
    if not db_dir.is_dir():
        raise RuntimeError(f"no pacman local DB at {db_dir}")
    facts: dict[str, InstalledFacts] = {}
    for entry in sorted(db_dir.iterdir()):
        desc = entry / "desc"
        if not desc.is_file():
            continue
        fields: dict[str, str] = {}
        key = None
        for line in desc.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("%") and line.endswith("%"):
                key = line.strip("%")
            elif line and key and key not in fields:
                fields[key] = line
            elif not line:
                key = None
        name, version = fields.get("NAME"), fields.get("VERSION")
        if name and version:
            size, built = fields.get("SIZE"), fields.get("BUILDDATE")
            facts[name] = (version, int(size) if size and size.isdigit() else None,
                           int(built) if built and built.isdigit() else None)
    return facts


def _qi_build_date(value: str) -> int | None:
    """Epoch seconds from a C-locale ``Build Date`` (pacman's ``%c``, local time)."""
    import time
    try:
        return int(time.mktime(time.strptime(value, "%a %b %d %H:%M:%S %Y")))
    except (ValueError, OverflowError):
        return None


def _parse_qi_facts(text: str) -> dict[str, InstalledFacts]:
    """Parse ``pacman -Qi`` output into ``{name: (version, isize_bytes, builddate)}``.

    ``Installed Size`` is locale-formatted (e.g. ``142.30 MiB``); an
    unparseable value yields ``None`` rather than a guess, and the renderer
    then drops the size column entirely. ``Build Date`` is read in the C
    locale's ``%c`` form (the caller runs ``-Qi`` under ``LC_ALL=C``); any
    other form yields ``None``, which compares equal on both sides of a diff.
    """
    units = {"B": 1, "KiB": 1024, "MiB": 1024**2, "GiB": 1024**3, "TiB": 1024**4}
    facts: dict[str, InstalledFacts] = {}
    name = version = None
    isize: int | None = None
    built: int | None = None
    for line in text.splitlines():
        if not line.strip():
            if name and version:
                facts[name] = (version, isize, built)
            name = version = None
            isize = built = None
            continue
        key, _, value = line.partition(":")
        key = key.strip()
        value = value.strip()
        if key == "Name":
            name = value
        elif key == "Version":
            version = value
        elif key == "Build Date":
            built = _qi_build_date(value)
        elif key == "Installed Size":
            parts = value.split()
            if len(parts) == 2 and parts[1] in units:
                try:
                    isize = int(float(parts[0].replace(",", "")) * units[parts[1]])
                except ValueError:
                    isize = None
    if name and version:
        facts[name] = (version, isize, built)
    return facts


def get_installed_substitutes() -> dict[str, list[tuple[str, str]]]:
    """Map each name an installed package stands in for → ``[(pkgname, version)]``.

    Applies :func:`supersedes_names` to every local-DB entry, so
    ``cosmic-comp-git`` (conflicts + provides ``cosmic-comp``) yields
    ``{"cosmic-comp": [("cosmic-comp-git", "<ver>")]}``. A package never
    substitutes for itself. Lists are sorted by pkgname for stable output.
    Best-effort (read-only display input): ``{}`` when the DB can't be read.
    """
    rows = _installed_relation_rows()
    out: dict[str, list[tuple[str, str]]] = {}
    for name, version, replaces, conflicts, provides in rows:
        for stock in supersedes_names(replaces, conflicts, provides) - {name}:
            out.setdefault(stock, []).append((name, version))
    return {k: sorted(v) for k, v in out.items()}


def _installed_relation_rows() -> list[tuple[str, str, list, list, list]]:
    """Every local-DB entry as ``(name, version, replaces, conflicts, provides)``.

    pyalpm when available, else ``LC_ALL=C pacman -Qi``; ``[]`` when the DB
    can't be read.
    """
    if _use_pyalpm():
        try:
            localdb = _get_alpm_handle().get_localdb()
            rows = [(p.name, p.version, p.replaces, p.conflicts, p.provides)
                    for p in localdb.pkgcache]
            if rows:
                return rows
        except _alpm().error:
            pass
    result = run.probe(["pacman", "-Qi"], env={**os.environ, "LC_ALL": "C"})
    if result.returncode != 0:
        return []
    return _parse_qi_relations(result.stdout)


def _parse_qi_relations(text: str) -> list[tuple[str, str, list, list, list]]:
    """Parse ``LC_ALL=C pacman -Qi`` into ``(name, version, replaces, conflicts, provides)``.

    List fields are double-space separated, ``None`` when empty.
    """
    fields = {"Replaces": "replaces", "Conflicts With": "conflicts", "Provides": "provides"}
    rows = []
    cur: dict = {}

    def _flush():
        if cur.get("name") and cur.get("version"):
            rows.append((cur["name"], cur["version"], cur.get("replaces", []),
                         cur.get("conflicts", []), cur.get("provides", [])))

    for line in text.splitlines():
        if not line.strip():
            _flush()
            cur = {}
            continue
        key, _, value = line.partition(":")
        key = key.strip()
        value = value.strip()
        if key == "Name":
            cur["name"] = value
        elif key == "Version":
            cur["version"] = value
        elif key in fields:
            cur[fields[key]] = [] if value == "None" else value.split()
    _flush()
    return rows


_SONAME_PROVIDE = re.compile(r"^[^=\s]+\.so(?:\.[0-9]+)*(?:=|$)")


def installed_soname_provides(names) -> dict[str, list[str]]:
    """``{name: sorted soname provides}`` for installed packages ``names``.

    A soname provide is a ``Provides`` entry naming a shared library, as
    makepkg's autodeps record it (``libffi.so=8-64``). A package with none maps
    to ``[]``; a name that is not installed is left out. One ``LC_ALL=C pacman
    -Qi`` for the whole set; ``{}`` when it fails, which a caller must read as
    "unknown", never as "no sonames".
    """
    names = sorted(set(names))
    if not names:
        return {}
    result = run.probe(["pacman", "-Qi", *names], env={**os.environ, "LC_ALL": "C"})
    if result.returncode not in (0, 1) or not result.stdout:
        return {}
    return {
        name: sorted(p for p in provides if _SONAME_PROVIDE.match(p))
        for name, _ver, _rep, _con, provides in _parse_qi_relations(result.stdout)
    }


def get_foreign_packages() -> dict[str, str]:
    """
    Run `pacman -Qm` and return {pkgname: installed_version} for all
    foreign (non-repo) packages currently installed.
    """
    if _use_pyalpm():
        try:
            handle = _get_alpm_handle()
            sync_names: set[str] = set()
            for db in handle.get_syncdbs():
                sync_names.update(pkg.name for pkg in db.pkgcache)
            return {
                pkg.name: pkg.version
                for pkg in handle.get_localdb().pkgcache
                if pkg.name not in sync_names
            }
        except _alpm().error:
            pass
    result = run.probe(["pacman", "-Qm"])
    if result.returncode != 0:
        return {}
    packages = {}
    for line in result.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 2:
            packages[parts[0]] = parts[1]
    return packages


def get_sync_pkgnames() -> set[str]:
    """Every package name the sync repos carry (``pacman -Slq``), in one call.

    For a question asked of many names at once (``self-uninstall`` checking
    each source build for a stock version), where a ``pacman -Si`` per name
    would cost seconds. Empty when pacman cannot answer.
    """
    if _use_pyalpm():
        try:
            names: set[str] = set()
            for db in _get_alpm_handle().get_syncdbs():
                names.update(pkg.name for pkg in db.pkgcache)
            return names
        except _alpm().error:
            pass
    result = run.probe(["pacman", "-Slq"])
    if result.returncode != 0:
        return set()
    return {line.strip() for line in result.stdout.splitlines() if line.strip()}


def get_pacman_sync_version(pkgname: str) -> str | None:
    """Return the version available in pacman sync databases, or None if not found."""
    if _use_pyalpm():
        try:
            for db in _get_alpm_handle().get_syncdbs():
                pkg = db.get_pkg(pkgname)
                if pkg:
                    return pkg.version
            return None
        except _alpm().error:
            pass
    result = run.probe(["pacman", "-Si", "--", pkgname])
    if result.returncode != 0:
        return None
    for line in result.stdout.splitlines():
        if line.startswith("Version"):
            parts = line.split(":", 1)
            if len(parts) == 2:
                return parts[1].strip()
    return None


def get_sync_pkgbase(pkgname: str) -> str | None:
    """Return ``pkgname``'s pkgbase in the sync databases, or None if no repo has it.

    3.5.0-B13: a repo can move a package under another pkgbase (upstream folded
    clang/lld/… into ``llvm``), so the sync DB, not the name of a local checkout,
    says which PKGBUILD builds it. ``pacman -Si`` does not print the base;
    ``--print-format %e`` does. ``-dd`` keeps ``-Sp`` from also printing the
    dependencies it would pull in. One name per call: an unknown target fails
    the whole transaction.
    """
    if _use_pyalpm():
        try:
            for db in _get_alpm_handle().get_syncdbs():
                pkg = db.get_pkg(pkgname)
                if pkg:
                    return pkg.base or pkgname
            return None
        except _alpm().error:
            pass
    result = run.probe(["pacman", "-Sddp", "--print-format", "%n %e", "--", pkgname])
    if result.returncode != 0:
        return None
    for line in result.stdout.splitlines():
        name, _, base = line.strip().partition(" ")
        if name == pkgname and base:
            return base
    return None


def is_installed_repo_pkgbase(pkgbase: str) -> bool:
    """True when ``pkgbase`` is an official repo pkgbase you have a member of.

    3.5.0-B17: a split pkgbase (``linux-tools``: bpftool, perf, …) is no
    package name, so ``pacman -Si`` rejects it and no sync DB lookup by name
    finds it. An installed member whose *sync* pkgbase is the same proves it:
    the repo still builds that member from this pkgbase. A local build sharing
    the base name but filed under another repo base does not count.
    """
    members = [name for name, f in get_all_package_fields("%BASE%").items()
               if f["%BASE%"][:1] == [pkgbase]]
    return any(get_sync_pkgbase(m) == pkgbase for m in members)

# Sentinel for checkupdates_map: distinguishes "tool unavailable" (None) from
# "tool ran, nothing to upgrade" (empty dict).
CHECKUPDATES_UNAVAILABLE = None


def _sysupgrade_preview_db() -> Path:
    """The side copy of the sync DBs the upgrade preview refreshes (never the
    live sync DB): in the user's own cache dir, not a shared temp dir, where
    another local user could plant a directory or symlink in its place and
    forge the preview."""
    from sysforge.primitives.paths import USER_CACHE_DIR
    return USER_CACHE_DIR / "sysupgrade-db"


def _private_dir(path: Path) -> bool:
    """Create *path* mode 0700, or accept it if it is a real directory this
    user owns; tighten its mode. False for a symlink or someone else's."""
    import stat
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    import contextlib
    with contextlib.suppress(FileExistsError):
        path.mkdir(mode=0o700)
    st = path.lstat()
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
        return False
    if st.st_mode & 0o077:
        path.chmod(0o700)
    return True


def sysupgrade_preview(timeout: float = 120.0) -> list[str] | None:
    """The packages ``pacman -Syu`` would install or upgrade now (4.1.0-F5).

    Refreshes a side copy of the sync DBs (``fakeroot pacman -Sy --dbpath``, as
    ``checkupdates`` does, so the live sync DB is untouched and nothing is
    partially upgraded) and asks ``pacman -Sup`` for the transaction. Unlike
    ``checkupdates``, which drops ``[ignored]`` lines, this is pacman's own
    resolution: an ``IgnoreGroup`` member a newer repo package depends on is
    pulled into the transaction, and it is listed here.

    ``None`` when the preview could not be made (no fakeroot, a refresh or
    resolution error, a timeout): the caller must not assume an empty upgrade.
    """
    db = _sysupgrade_preview_db()
    try:
        if not _private_dir(db):
            _log.warn(f"sysupgrade preview: {db} is not a directory this user owns; "
                      "not using it")
            return None
        (db / "db.lck").unlink(missing_ok=True)  # ours: a killed run left it
        local = db / "local"
        if local.is_symlink() and local.readlink() != _LOCAL_DB_ROOT:
            local.unlink()
        if not local.is_symlink():
            local.symlink_to(_LOCAL_DB_ROOT)
    except OSError as e:
        _log.debug(f"sysupgrade preview: side DB unusable: {e}")
        return None
    side = ["--dbpath", str(db), "--logfile", "/dev/null"]
    try:
        sy = run.capture(["fakeroot", "--", "pacman", "-Sy", "--disable-sandbox-filesystem",
                          *side], timeout=timeout)
        if sy is None or sy.returncode != 0:
            _log.debug(f"sysupgrade preview: refresh failed: {sy and sy.stderr.strip()}")
            return None
        up = run.capture(["pacman", "-Sup", *side, "--print-format", "%n"], timeout=timeout)
    except (subprocess.TimeoutExpired, OSError) as e:
        _log.debug(f"sysupgrade preview: {e}")
        return None
    if up is None or up.returncode != 0:
        _log.debug(f"sysupgrade preview: resolution failed: {up and up.stderr.strip()}")
        return None
    return [ln.strip() for ln in up.stdout.splitlines() if _PKGNAME_RE.fullmatch(ln.strip())]


def sysupgrade_file_lists(timeout: float = 180.0) -> dict[str, list[str]] | None:
    """``{pkgname: paths}`` for the packages ``pacman -Syu`` would install,
    from the repos' files DBs (4.1.0-F9): what each will own once upgraded.

    Uses the side DB :func:`sysupgrade_preview` has just refreshed, and
    refreshes its files DBs there too (tens of MiB when they changed), so
    neither live DB is touched. Paths are as :func:`get_all_package_files`
    returns them. ``None`` when the lists could not be read.
    """
    side = ["--dbpath", str(_sysupgrade_preview_db()), "--logfile", "/dev/null"]
    try:
        up = run.capture(["pacman", "-Sup", *side, "--print-format", "%r/%n"], timeout=timeout)
        if up is None or up.returncode != 0:
            return None
        targets = [t for t in map(str.strip, up.stdout.splitlines())
                   if t.count("/") == 1 and all(map(_PKGNAME_RE.fullmatch, t.split("/")))]
        if not targets:
            return {}
        fy = run.capture(["fakeroot", "--", "pacman", "-Fy", "--disable-sandbox-filesystem",
                          *side], timeout=timeout)
        if fy is None or fy.returncode != 0:
            _log.debug(f"sysupgrade file lists: refresh failed: {fy and fy.stderr.strip()}")
            return None
        fl = run.capture(["pacman", "-Fl", *side, *targets], timeout=timeout)
    except (subprocess.TimeoutExpired, OSError) as e:
        _log.debug(f"sysupgrade file lists: {e}")
        return None
    if fl is None or fl.returncode != 0:
        _log.debug(f"sysupgrade file lists: {fl and fl.stderr.strip()}")
        return None
    out: dict[str, list[str]] = {}
    for line in fl.stdout.splitlines():
        name, _, path = line.partition(" ")
        if path and not path.endswith("/"):
            out.setdefault(name, []).append(path)
    return out


def checkupdates_map(timeout: float = 60.0) -> dict[str, str] | None:
    """Run ``checkupdates`` once and return ``{pkgname: new_version}``.

    Uses pacman-contrib's ``checkupdates`` because it refreshes the sync DBs
    to a side-copy of /var/lib/pacman/sync rather than the live one — safe to
    run without sudo and without partial-upgrade risk. Output lines are
    ``pkgname oldver -> newver``.

    Returns:
      - ``dict`` (possibly empty) when checkupdates ran. Empty means no repo
        upgrades pending.
      - ``None`` when ``checkupdates`` is not installed, timed out, or hit an
        I/O error. Caller treats this as "fast path unavailable" and surfaces
        a one-shot warning.

    checkupdates exit codes: 0 = updates pending (output is on stdout),
    2 = no updates (exit-0-with-empty-output on older releases; both handled
    by returning ``{}``), other = error (returns ``None``).
    """
    try:
        result = run.capture(["checkupdates"], timeout=timeout)
    except (subprocess.TimeoutExpired, OSError) as e:
        _log.warn(f"checkupdates failed: {e}")
        return None
    if result is None:  # pacman-contrib not installed
        return None

    # checkupdates exits 2 when there are no updates — not an error.
    if result.returncode not in (0, 2):
        if result.stderr.strip():
            _log.warn(f"checkupdates exited {result.returncode}: {result.stderr.strip()}")
        else:
            _log.warn(f"checkupdates exited {result.returncode}")
        return None

    updates: dict[str, str] = {}
    for line in result.stdout.splitlines():
        parts = line.split()
        # Expected: "pkgname oldver -> newver" (4 tokens). Tolerate the
        # alternate 3-token "pkgname oldver newver" form some forks emit.
        if len(parts) == 4 and parts[2] == "->":
            updates[parts[0]] = parts[3]
        elif len(parts) == 3:
            updates[parts[0]] = parts[2]
    return updates


# ---------------------------------------------------------------------------
# Local database queries (/var/lib/pacman/local)
# ---------------------------------------------------------------------------

_LOCAL_DB_ROOT = Path("/var/lib/pacman/local")

# The pacman group every sysforge-built package carries; `sysforge setup` adds
# it to pacman.conf's IgnoreGroup so `pacman -Syu` keeps the local builds.
IGNORE_GROUP = "sf-build"


def get_group_members(group: str, root: Path | None = None) -> set[str]:
    """Installed packages in *group*, read from the local DB's ``%GROUPS%``
    entries in one pass (no subprocess; the linkage hook runs mid-transaction)."""
    db_root = root or _LOCAL_DB_ROOT
    if not db_root.is_dir():
        return set()
    out: set[str] = set()
    for entry in db_root.iterdir():
        parts = entry.name.rsplit("-", 2)
        if len(parts) != 3:
            continue
        try:
            text = (entry / "desc").read_text()
        except OSError:
            continue
        if group in _desc_array(text, "%GROUPS%"):
            out.add(parts[0])
    return out


# ---------------------------------------------------------------------------
# Repo candidate version — sync DB cross-checked against a refreshed side copy
# ---------------------------------------------------------------------------

# Process-lifetime memo of one ``checkupdates`` run. ``_MISS`` distinguishes
# "not probed yet" from "probed, tool unavailable" (which caches ``None``).
_MISS = object()
_checkupdates_memo: object = _MISS


def reset_repo_candidate_cache() -> None:
    """Drop the memoized ``checkupdates`` result (tests; long-lived processes)."""
    global _checkupdates_memo
    _checkupdates_memo = _MISS


def _memoized_checkupdates() -> dict[str, str] | None:
    global _checkupdates_memo
    if _checkupdates_memo is _MISS:
        _checkupdates_memo = checkupdates_map()
    return _checkupdates_memo  # type: ignore[return-value]


def get_repo_candidate_version(pkgname: str) -> str | None:
    """Return the newest repo version of ``pkgname``, tolerating a stale sync DB.

    ``get_pacman_sync_version`` reads ``/var/lib/pacman/sync/*.db`` and never
    touches the network, so on a rolling repo it reports whatever the last
    ``pacman -Sy`` left on disk — a day-old DB pins a day-old release (3.1.0-B3).
    ``checkupdates`` refreshes a *side copy* of the sync DBs (no sudo, no
    partial-upgrade risk), so it sees the true candidate; this takes whichever
    of the two is newer by ``vercmp``.

    ``checkupdates`` only lists *installed* packages with a pending upgrade, so
    it is a strict enrichment: absent entry, unavailable tool, or an older value
    all fall back to the sync DB. Returns ``None`` only when the sync DB has no
    candidate at all (the package is not in any repo). The ``checkupdates`` run
    is memoized for the process — one probe, however many packages are pinned.
    """
    from sysforge.primitives.version import vercmp  # avoid import cycle at module load

    sync_version = get_pacman_sync_version(pkgname)
    if sync_version is None:
        # Not in any sync DB — checkupdates cannot rescue that, and a caller
        # distinguishing "no candidate" must keep seeing None.
        return None

    updates = _memoized_checkupdates()
    if not updates:
        return sync_version
    candidate = updates.get(pkgname)
    if candidate is None:
        return sync_version
    try:
        newer = vercmp(candidate, sync_version) > 0
    except (OSError, ValueError) as e:
        _log.warn(f"{pkgname}: vercmp failed ({e}); using sync-DB version")
        return sync_version
    if newer:
        _log.debug(
            f"{pkgname}: sync DB has {sync_version}, checkupdates has "
            f"{candidate}; sync DB is stale, using {candidate}"
        )
        return candidate
    return sync_version


def get_local_db_entry(pkgname: str, root: Path | None = None) -> Path | None:
    """
    Return the path to /var/lib/pacman/local/<pkgname>-<ver>/ for an installed
    package, or None if not installed. `root` overrides the DB root (for tests).

    Matches the DB directory by name (<pkgname>-<pkgver>-<pkgrel>). Multiple
    matches can occur if a pkgname is a prefix of another (e.g. `llvm` vs
    `llvm-libs`); this filters to exact-name matches only.
    """
    db_root = root or _LOCAL_DB_ROOT
    if not db_root.is_dir():
        return None
    # Directory names have the form <pkgname>-<pkgver>-<pkgrel>. Split on the
    # last two '-' separators to extract the name portion and compare exactly.
    matches: list[Path] = []
    for child in db_root.iterdir():
        if not child.is_dir():
            continue
        parts = child.name.rsplit("-", 2)
        if len(parts) == 3 and parts[0] == pkgname:
            matches.append(child)
    if not matches:
        return None
    if len(matches) > 1:
        # Shouldn't happen in practice — pacman keeps one entry per pkg.
        _log.warn(f"multiple local-db entries for {pkgname}: {[m.name for m in matches]}")
    return matches[0]


def get_package_files(pkgname: str, root: Path | None = None) -> list[str]:
    """
    Return the list of paths owned by an installed package, as recorded in
    /var/lib/pacman/local/<pkg>-<ver>/files. Paths are returned verbatim
    (no leading slash, e.g. "usr/lib/libfoo.so.1"). Directory entries
    (trailing '/') are filtered out. Empty list if not installed or unreadable.
    """
    entry = get_local_db_entry(pkgname, root=root)
    if entry is None:
        return []
    files_path = entry / "files"
    if not files_path.is_file():
        return []
    paths: list[str] = []
    in_files = False
    for line in files_path.read_text().splitlines():
        if line == "%FILES%":
            in_files = True
            continue
        if not in_files:
            continue
        if not line or line.endswith("/"):
            continue
        if line.startswith("%"):
            break
        paths.append(line)
    return paths


_QO_LINE_RE = re.compile(r"^(?P<path>.+) is owned by (?P<pkg>\S+) \S+$")
_QO_NOTFOUND_RE = re.compile(r"^error: No package owns (?P<path>.+)$")


def owners_of(candidates: list[Path]) -> dict[Path, str | None]:
    """Map each path in *candidates* to its owning package name, or None.

    Contract (distinct from :func:`owners_of_paths`, which just omits
    unowned paths): a path present with a package name is owned; present
    with ``None`` is **definitively unowned** (pacman said so explicitly);
    a path **absent from the dict entirely** means ownership could not be
    determined (the ``pacman -Qo`` command failed wholesale, e.g. a locked
    or missing DB). Callers doing artifact-inventory subtraction must not
    collapse absent into ``None`` — that would present system files as
    user-authored artifacts.

    Deliberately does **not** take the ``_use_pyalpm()`` fast path: pyalpm
    exposes no reverse index, so answering these lookups through it means
    iterating every installed package's file list (~960k entries, ~0.33s)
    versus one batched subprocess (~0.09s at 300 paths, near-flat in N).
    ``_use_pyalpm()`` exists to avoid subprocess cost on queries pyalpm can
    answer directly; this is the one query shape it cannot. Do not "restore"
    the pyalpm path here. Same rationale applies to :func:`owners_of_paths`,
    which is implemented in terms of this function.
    """
    paths_in = [Path(p) for p in candidates]
    if not paths_in:
        return {}
    try:
        proc = run.capture(  # noqa: S603 — fixed argv, paths are not shell-interpreted
            ["pacman", "-Qo", *[str(p) for p in paths_in]],
        )
    except (subprocess.SubprocessError, OSError):
        proc = None
    if proc is None:
        # Lookup unavailable wholesale — return {} (absent), never a dict of
        # Nones that would read as "confirmed unowned".
        return {}

    out: dict[Path, str | None] = {}
    for line in (proc.stdout or "").splitlines():
        m = _QO_LINE_RE.match(line.strip())
        if m:
            out[Path(m.group("path").rstrip("/"))] = m.group("pkg")
    for line in (proc.stderr or "").splitlines():
        m = _QO_NOTFOUND_RE.match(line.strip())
        if m:
            out[Path(m.group("path").rstrip("/"))] = None
    return out


def owners_of_paths(paths: list[str]) -> dict[str, str]:
    """Map each path to its owning package name (the reverse of
    :func:`get_package_files`). Paths with no owning package are absent from
    the result rather than raising.

    Thin wrapper over :func:`owners_of` (see its docstring for the batched
    ``pacman -Qo`` rationale and the deliberate pyalpm skip): keeps only the
    owned entries, dropping the unowned/undetermined distinction that
    :func:`owners_of` exposes.
    """
    if not paths:
        return {}
    result = owners_of([Path(p) for p in paths])
    return {str(p): pkg for p, pkg in result.items() if pkg is not None}


def get_pkgbase(pkgname: str, root: Path | None = None) -> str | None:
    """
    Return the %BASE% (pkgbase) recorded in /var/lib/pacman/local/<pkg>-<ver>/desc
    for an installed package. None if not installed, desc unreadable, or
    %BASE% not recorded (some older entries omit it; non-split packages
    typically don't record it either).

    Canonical source for mapping a split-subpackage name back to its parent
    pkgbase — works for any installed package (repo or foreign), no AUR
    access needed.
    """
    entry = get_local_db_entry(pkgname, root=root)
    if entry is None:
        return None
    desc_path = entry / "desc"
    if not desc_path.is_file():
        return None
    in_section = False
    for line in desc_path.read_text().splitlines():
        if line == "%BASE%":
            in_section = True
            continue
        if not in_section:
            continue
        if not line or line.startswith("%"):
            return None
        return line
    return None


def get_package_depends(pkgname: str, root: Path | None = None) -> list[str]:
    """
    Return the %DEPENDS% array from /var/lib/pacman/local/<pkg>-<ver>/desc
    for an installed package. Empty list if not installed, unreadable, or
    the package declares no depends.
    """
    entry = get_local_db_entry(pkgname, root=root)
    if entry is None:
        return []
    desc_path = entry / "desc"
    if not desc_path.is_file():
        return []
    return _desc_array(desc_path.read_text(), "%DEPENDS%")


def get_package_dates(
    pkgname: str, root: Path | None = None
) -> tuple[int | None, int | None]:
    """Return ``(%BUILDDATE%, %INSTALLDATE%)`` (epoch seconds) for an installed
    package, each ``None`` when not installed or not recorded.
    """
    entry = get_local_db_entry(pkgname, root=root)
    desc_path = entry / "desc" if entry is not None else None
    if desc_path is None or not desc_path.is_file():
        return None, None
    text = desc_path.read_text()

    def _int(section: str) -> int | None:
        vals = _desc_array(text, section)
        return int(vals[0]) if vals and vals[0].isdigit() else None

    return _int("%BUILDDATE%"), _int("%INSTALLDATE%")


def _desc_array(text: str, section: str) -> list[str]:
    """Return the entries of a local-db ``desc`` array section (``%DEPENDS%``…).

    The array runs until the first blank line or the next ``%SECTION%`` header.
    """
    values: list[str] = []
    in_section = False
    for line in text.splitlines():
        if line == section:
            in_section = True
            continue
        if not in_section:
            continue
        if not line or line.startswith("%"):
            break
        values.append(line)
    return values


def get_all_package_fields(
    *sections: str, root: Path | None = None
) -> dict[str, dict[str, list[str]]]:
    """``{pkgname: {section: values}}`` for every installed package, in ONE pass
    over the local DB (sections like ``"%DEPENDS%"``, ``"%BASE%"``,
    ``"%PROVIDES%"``).

    Whole-system walks use this instead of per-package readers, each of which
    re-enumerates the DB root (O(N^2) — 2.6.1-B22). Unreadable entries are
    skipped, matching the per-package readers' degrade-to-empty contract.
    """
    db_root = root or _LOCAL_DB_ROOT
    if not db_root.is_dir():
        return {}
    out: dict[str, dict[str, list[str]]] = {}
    for entry in db_root.iterdir():
        # <pkgname>-<pkgver>-<pkgrel>; non-package files (ALPM_DB_VERSION) and
        # non-directories fall out on the read below rather than costing a stat.
        parts = entry.name.rsplit("-", 2)
        if len(parts) != 3:
            continue
        try:
            text = (entry / "desc").read_text()
        except OSError:
            continue
        out[parts[0]] = {s: _desc_array(text, s) for s in sections}
    return out


def get_all_package_files(root: Path | None = None, *,
                          names: Container[str] | None = None) -> dict[str, list[str]]:
    """``{pkgname: owned paths}`` for every installed package, or those in
    *names*, in ONE pass over the local DB's ``files`` entries.

    Paths are as :func:`get_package_files` returns them (no leading slash,
    directory entries dropped). Reads the DB files directly like
    :func:`get_all_package_fields`: libalpm reads the same files to answer
    ``pkg.files``, so going through pyalpm would cost the same and add a second
    code path. Unreadable entries are skipped.
    """
    db_root = root or _LOCAL_DB_ROOT
    if not db_root.is_dir():
        return {}
    out: dict[str, list[str]] = {}
    for entry in db_root.iterdir():
        parts = entry.name.rsplit("-", 2)
        if len(parts) != 3 or (names is not None and parts[0] not in names):
            continue
        try:
            text = (entry / "files").read_text()
        except OSError:
            continue
        out[parts[0]] = [p for p in _desc_array(text, "%FILES%") if not p.endswith("/")]
    return out


def get_all_package_depends(root: Path | None = None) -> dict[str, list[str]]:
    """Return ``{pkgname: %DEPENDS%}`` for every installed package, in ONE pass
    over the local DB.

    Reverse-dependency walks must use this rather than calling
    :func:`get_package_depends` per package: that resolves
    ``<pkgname>-<pkgver>-<pkgrel>`` by enumerating the DB root every time, so a
    whole-system walk costs O(N^2) directory reads (~5.5M stats on a
    2,349-package host — 2.6.1-B22). Unreadable entries are skipped, matching
    the per-package reader's degrade-to-empty contract.
    """
    return {name: f["%DEPENDS%"]
            for name, f in get_all_package_fields("%DEPENDS%", root=root).items()}


def get_provider_map(root: Path | None = None) -> dict[str, str]:
    """Return ``{provided name: installed pkgname}`` from every ``%PROVIDES%``.

    Dependency walks over :func:`get_all_package_depends` key on pkgname, so a
    dep satisfied through ``provides`` (``vulkan-headers`` by
    ``vulkan-headers-git``) otherwise looks uninstalled. Keyed on the bare name
    and, for a versioned provide, on its exact form too: a soname dep names its
    ABI in the version (``libvulkan.so=1-64`` vs the lib32 ``=1-32``), so a
    walk tries the exact dep first. On two providers of one key the lexically
    first pkgname wins, so the answer does not depend on directory order.
    """
    out: dict[str, str] = {}
    fields = get_all_package_fields("%PROVIDES%", root=root)
    for name in sorted(fields):
        for prov in fields[name]["%PROVIDES%"]:
            if "=" in prov:
                out.setdefault(prov, name)
            out.setdefault(prov.split("=", 1)[0], name)
    return out

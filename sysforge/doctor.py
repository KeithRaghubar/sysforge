# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""
doctor.py — health-check an installed package's depends + linkage

Read-only. Never builds or installs. Answers "is this installed package's
declared world still satisfied by the currently installed system?" — the
class of breakage where a partial rebuild leaves an installed package
referencing ABIs that no longer exist (graphics-stack drift, etc.).

For each target package:
  - Read /var/lib/pacman/local/<pkg>-<ver>/ for owned files and depends.
  - Depends check: pacman -T for versioned package deps; soname_satisfied
    for libfoo.so[=N] entries.
  - ABI check: abi_check.check_so_files on the package's owned shared libs.

By default the walk recurses into the target's dep closure (BFS, dedup on
pkgname). --shallow restricts to direct depends only. --graphics expands
to a curated graphics-stack list driven by the hardware overlay's
gpu_vendors. --all verifies every installed package (foreign and
non-foreign); --repo narrows to non-foreign packages only.

Public API:
    cmd_doctor_system(args), cmd_doctor_pkg(args)
"""
from __future__ import annotations

import re
import tomllib
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from pathlib import Path

from sysforge import log
from sysforge.primitives import deep_scan
from sysforge.primitives import diagnostics as diag
from sysforge.primitives import graphics_stack
from sysforge.primitives import json_out
from sysforge.primitives import linkage
from sysforge.primitives import optional_libs
from sysforge.primitives import pacman
from sysforge.primitives import pkgfiles_probe
from sysforge.primitives import render
from sysforge.primitives import restart_probe
from sysforge.primitives.abi_check import (
    AbiCache,
    check_so_files,
    find_missing_needed,
    is_abi_check_skipped_package,
    needed_sonames,
    package_elf_files,
)
from sysforge.primitives.aur_resolve import _strip_version
from sysforge.primitives.prompt import prompt_choice
from sysforge.primitives.dep_analysis import (
    _default_ldconfig_fn,
    _parse_ldconfig,
    soname_available,
)
from sysforge.primitives.gfxperf_probe import check_gfxperf
from sysforge.primitives.graphics_probe import check_system_graphics
from sysforge.primitives.hardware_probe import parse_gpu_vendors
from sysforge.primitives.provides_lookup import (
    files_db_present,
    suggest_for_soname,
)
import contextlib

# [DOCTOR], matching the verb name (the runner derives the same tag from
# verb.name at dispatch) — [DOC] read like "documentation" and broke the
# every-verb-module-logs-under-its-verb-name convention.
_log = log.get_logger("DOCTOR")


# Issue-string soname extractors. Kept close to the formatters in
# _check_depends and abi_check.check_so_files — if either message text
# changes, these patterns need to follow.
_DEP_SONAME_ISSUE_RE = re.compile(r"^soname not found in ldconfig: (\S+)$")
_ABI_NEEDED_ISSUE_RE = re.compile(
    r": NEEDED lib '([^']+)' not found in ldconfig cache"
)
# An "undefined versioned symbol" issue carries the .so basename at the
# start of the line; the symbol itself isn't directly lookup-able, but the
# .so's NEEDED libs are the likely update/rebuild candidates.
_ABI_UNDEF_ISSUE_RE = re.compile(
    r"^(?P<soname>\S+\.so[^\s:]*): undefined versioned symbol "
)


# ---------------------------------------------------------------------------
# Graphics stack expansion
# ---------------------------------------------------------------------------

def _read_gpu_vendors(config) -> list[str]:
    """
    Return GPU vendors for the current box.

    Preferred source is `hardware_profile.toml` (written by the hardware
    pipeline stage). When absent or unreadable, fall back to parsing
    `lspci -nn`. Keeps `--graphics` and graphics_probe working on systems
    that haven't run the hardware stage.
    """
    hw_path = config.get("hardware_profile") if config else None
    if hw_path:
        path = Path(hw_path).expanduser()
        if path.is_file():
            try:
                with path.open("rb") as f:
                    hw = tomllib.load(f)
                vendors = hw.get("hardware", {}).get("gpu_vendors", [])
                result = [v for v in vendors if isinstance(v, str)]
                if result:
                    return result
            except Exception as e:
                _log.warn(f"failed to read hardware_profile at {path}: {e}")
    return _detect_gpu_vendors_via_lspci()


def _detect_gpu_vendors_via_lspci() -> list[str]:
    """
    Run `lspci -nn` and map VGA/3D-controller lines to vendor names.
    Returns an empty list if lspci is missing or fails.
    """
    result = run.probe(["lspci", "-nn"])
    if result.returncode != 0:  # includes lspci missing (127)
        return []
    return [v for v in parse_gpu_vendors(result.stdout) if v != "other"]


def _expand_graphics_targets(config, installed: dict[str, str]) -> list[str]:
    """The installed graphics stack: every package with a graphics role
    (``graphics_stack``, 4.1.0-F2), sorted. *config* is unused, kept for the
    callers' signature."""
    del config
    return sorted(graphics_stack.graphics_stack_names() & installed.keys())


# ---------------------------------------------------------------------------
# Per-package checks
# ---------------------------------------------------------------------------

@dataclass
class _Shared:
    """What the walk looks up once for all its packages (4.2.0-B18). Doing it
    per package read the whole local DB and the same few libraries thousands
    of times."""
    files: dict[str, list[str]]
    depends: dict[str, list[str]]
    #: The non-soname dependencies of any of them that pacman can't satisfy.
    unsatisfied: set[str]
    cache: AbiCache

    @classmethod
    def for_packages(cls, names: Iterable[str]) -> _Shared:
        wanted = set(names)
        depends = {n: d for n, d in pacman.get_all_package_depends().items() if n in wanted}
        specs = {e for d in depends.values() for e in d if ".so" not in _strip_version(e)}
        return cls(pacman.get_all_package_files(names=wanted), depends,
                   _unsatisfied(sorted(specs)), AbiCache())


def _shared_libs(elfs: list[Path]) -> list[Path]:
    """The shared libraries among a package's ELF files."""
    return [p for p in elfs if ".so" in p.name]


def _unsatisfied(specs: list[str]) -> set[str]:
    """The dependencies among *specs* that no installed package satisfies."""
    if not specs:
        return set()
    result = run.probe(["pacman", "-T", *specs])
    # pacman -T: exit 0 all satisfied; exit 127 some missing; stdout lists them.
    if result.returncode == 0:
        return set()
    return {s for line in result.stdout.splitlines() if (s := line.strip())}


def _check_depends(depends: list[str], ldconfig_set: set[str],
                   pkgname: str = "", unsatisfied: set[str] | None = None) -> list[str]:
    """
    Return list of human-readable issue strings for unsatisfied depends.

    Soname entries (libfoo.so[=N]) are checked against ldconfig_set with
    a filesystem fallback (so a stale /etc/ld.so.cache doesn't generate
    false positives). Everything else is one `pacman -T` call, unless the caller
    already knows which are ``unsatisfied``.
    """
    lib32 = pkgname.startswith("lib32-")
    issues: list[str] = []
    pkg_specs: list[str] = []
    for entry in depends:
        if ".so" in _strip_version(entry):
            if not soname_available(entry, ldconfig_set, lib32=lib32):
                issues.append(f"soname not found in ldconfig: {entry}")
        else:
            pkg_specs.append(entry)

    if unsatisfied is None:
        unsatisfied = _unsatisfied(pkg_specs)
    issues += [f"unsatisfied dep: {s}" for s in dict.fromkeys(pkg_specs) if s in unsatisfied]
    return issues


# ---------------------------------------------------------------------------
# Closure walk
# ---------------------------------------------------------------------------

def _walk_closure(roots: list[str], shallow: bool) -> list[str]:
    """
    BFS over %DEPENDS% starting from `roots`, deduped on installed pkgname.
    Returns the ordered list of packages to inspect (roots first).
    Entries that don't resolve to an installed package are dropped from the
    walk but still present in the report as "not installed" at the root level.
    """
    order: list[str] = []
    seen: set[str] = set()
    queue: deque[tuple[str, int]] = deque()
    for r in roots:
        queue.append((r, 0))
    installed = pacman.get_all_installed_packages()
    depends = pacman.get_all_package_depends()

    while queue:
        name, depth = queue.popleft()
        if name in seen:
            continue
        seen.add(name)
        order.append(name)
        if name not in installed:
            continue
        if shallow and depth >= 1:
            continue
        for dep in depends.get(name, []):
            base = _strip_version(dep)
            if ".so" in base:
                continue
            if base in seen or base not in installed:
                # Unknown provides (virtual pkg) → skip; not-installed gets
                # flagged as a depends issue at the parent anyway.
                continue
            queue.append((base, depth + 1))
    return order


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------

def _check_one(pkgname: str, ldconfig_set: set[str],
               installed: dict[str, str],
               file_root: Path,
               benign_sink: list[str] | None = None,
               installed_names=None,
               shared: _Shared | None = None,
               elfs: list[Path] | None = None,
               ) -> tuple[list[str], list[str], list[Path], bool]:
    """
    Return (dep_issues, abi_issues, so_paths, abi_skipped) for one package.

    The symbol walk covers the package's shared libraries; the NEEDED check
    (``find_missing_needed``) covers every ELF file it owns, so a program whose
    library a soname bump removed is reported too (4.1.0-B5). A soname both
    report appears once. ``installed_names`` is that check's lazy
    installed-file-basename lookup.

    abi_skipped is True when the package is in abi_check's bundled-binary
    skip list — its ABI pass is suppressed, but the depends check still runs.

    ``benign_sink`` is forwarded to ``check_so_files`` to accumulate demoted
    optional-symbol cases (reduced-target libLLVM target-init absences) for the
    caller's single summary line. ``shared`` and ``elfs`` (its ELF files) are
    what a walk over many packages has already looked up.
    """
    if pkgname not in installed:
        return ([f"{pkgname}: not installed"], [], [], False)
    if shared is None:
        shared = _Shared({pkgname: pacman.get_package_files(pkgname)},
                         {pkgname: (deps := pacman.get_package_depends(pkgname))},
                         _unsatisfied([d for d in deps if ".so" not in _strip_version(d)]),
                         AbiCache())
    dep_issues = _check_depends(shared.depends.get(pkgname, []), ldconfig_set,
                                pkgname=pkgname, unsatisfied=shared.unsatisfied)
    if elfs is None:
        elfs = package_elf_files(shared.files.get(pkgname, []), file_root)
    so_paths = _shared_libs(elfs)
    if is_abi_check_skipped_package(pkgname):
        return (dep_issues, [], so_paths, True)
    missing = [f.message for f in find_missing_needed(
        elfs, ldconfig_map=shared.cache.ldconfig_map, installed_names=installed_names)]
    shared.cache.prime(so_paths)
    # The symbol walk's own view of missing libraries stops at the loader's
    # path, so it also names one the package bundles elsewhere and loads itself.
    abi_issues = [i for i in check_so_files(so_paths, benign_sink=benign_sink,
                                               cache=shared.cache)
                  if i in missing or not _ABI_NEEDED_ISSUE_RE.search(i)]
    shared.cache.forget(so_paths)
    abi_issues += [m for m in missing if m not in abi_issues]
    return (dep_issues, abi_issues, so_paths, False)


# Suggestion kinds. Each finding implies a different fix action:
#   "install"      — soname missing on disk; the candidate package should be
#                    installed. Already-installed candidates are filtered out
#                    at lookup time so this list never re-recommends what's
#                    already on the system.
#   "abi_drift"    — soname IS installed but its exported versioned symbols
#                    don't match what the dependent .so was built against.
#                    Subdivided into:
#   "rebuild"      — abi_drift candidate that IS installed AND is foreign
#                    (locally built / AUR) → rebuild it against the current
#                    system. The actionable drift bucket.
#   "repo_rebuild" — abi_drift candidate that IS installed but comes from an
#                    official repo. Not actionable through the foreign-package
#                    rebuild flow; surfaced as informational so the user knows
#                    drift exists without polluting the actionable list.
#   abi_drift findings whose candidates are NOT installed remain "install"
#   (the upgrade source is missing entirely).
SUGGEST_KIND_INSTALL = "install"
SUGGEST_KIND_ABI_DRIFT = "abi_drift"
SUGGEST_KIND_REBUILD = "rebuild"
SUGGEST_KIND_REPO_REBUILD = "repo_rebuild"


def _collect_suggestions(pkgname: str,
                         dep_issues: list[str],
                         abi_issues: list[str],
                         so_paths: list[Path] | None = None,
                         cache: dict[tuple[str, bool, bool], list[str]] | None = None,
                         installed_names: set[str] | None = None,
                         foreign: set[str] | None = None,
                         rebuildable: set[str] | None = None,
                         ) -> dict[str, tuple[str, list[str]]]:
    """
    For each lookup-able issue, reverse-lookup candidate packages via
    `pacman -Fq`. Returns {issue_text: (kind, [candidate, ...])}. Issues
    with no extractable lookup are absent from the mapping.

    Handled shapes:
      - dep: "soname not found in ldconfig: <soname>"       (kind=install)
      - abi: "<file>: NEEDED lib '<soname>' not found …"    (kind=install)
      - abi: "<file>: undefined versioned symbol …"         (kind=abi_drift)
        — enumerate the NEEDED sonames of <file> and suggest whichever
        packages own them; those are the likely ABI-drift culprits and
        the fix is upgrade or rebuild, not reinstall.

    A package in *rebuildable* (``linkage.scope_packages``) that needs a
    library no package has any more, or a symbol its library dropped, is its
    own ``rebuild`` candidate.

    For ``install`` kind, the ``installed_names`` filter (if provided) is
    applied at the `suggest_for_soname` layer so the returned candidate
    list only contains packages the user does not yet have installed.

    For ``abi_drift`` kind, the candidate set is partitioned three ways
    when ``installed_names`` is supplied:
      * installed AND in ``foreign`` → ``rebuild`` (actionable: rebuild
        the locally-built package against current libs)
      * installed but NOT in ``foreign`` → ``repo_rebuild`` (informational:
        repo package whose drift the user can't fix locally — they must
        await a repo update or `pacman -S` reinstall)
      * not installed → ``install`` (upgrade source missing entirely)
    When ``foreign`` is None (legacy callers), the foreign-vs-repo split is
    skipped and any installed candidate is classified as ``rebuild``.
    A single `abi_drift` finding can split into up to three entries in the
    result dict, distinguished by issue suffix.

    If `cache` is provided it is consulted/populated per
    ``(soname, lib32, filter_installed)`` so repeated lookups across
    issues and across packages in a single doctor run collapse to one
    `pacman -Fq` subprocess per soname per filter mode.
    """
    lib32 = pkgname.startswith("lib32-")
    by_name: dict[str, Path] = {}
    for p in so_paths or ():
        by_name.setdefault(p.name, p)

    def _lookup(soname: str, *, filter_installed: bool) -> list[str]:
        key = (soname, lib32, filter_installed)
        if cache is not None and key in cache:
            return cache[key]
        names = installed_names if filter_installed else None
        result = suggest_for_soname(soname, lib32=lib32, installed_names=names)
        if cache is not None:
            cache[key] = result
        return result

    out: dict[str, tuple[str, list[str]]] = {}
    for issue in dep_issues:
        m = _DEP_SONAME_ISSUE_RE.match(issue)
        if not m:
            continue
        out[issue] = (SUGGEST_KIND_INSTALL,
                      _lookup(m.group(1), filter_installed=True))

    for issue in abi_issues:
        m = _ABI_NEEDED_ISSUE_RE.search(issue)
        if m:
            cands = _lookup(m.group(1), filter_installed=True)
            if not cands and rebuildable and pkgname in rebuildable:
                # No package carries the soname any more (a repo bump moved
                # it on): the fix is rebuilding this local build against the
                # library that replaced it (4.1.0-B5).
                out[issue] = (SUGGEST_KIND_REBUILD, [pkgname])
            else:
                out[issue] = (SUGGEST_KIND_INSTALL, cands)
            continue
        m = _ABI_UNDEF_ISSUE_RE.match(issue)
        if not m:
            continue
        if rebuildable and pkgname in rebuildable:
            # The package was built against a library that has since dropped the
            # symbol: rebuilding it, not the library, is the fix (4.2.0-B4).
            out[issue] = (SUGGEST_KIND_REBUILD, [pkgname])
            continue
        path = by_name.get(m.group("soname"))
        if path is None:
            continue
        seen: set[str] = set()
        merged: list[str] = []
        for soname in needed_sonames(path):
            for cand in _lookup(soname, filter_installed=False):
                if cand in seen:
                    continue
                seen.add(cand)
                merged.append(cand)
        if installed_names is not None:
            rebuild_foreign: list[str] = []
            rebuild_repo: list[str] = []
            install: list[str] = []
            for c in merged:
                bare = _bare_pkgname(c)
                if bare not in installed_names:
                    install.append(c)
                elif foreign is not None and bare not in foreign:
                    rebuild_repo.append(c)
                else:
                    rebuild_foreign.append(c)
            if rebuild_foreign:
                out[issue] = (SUGGEST_KIND_REBUILD, rebuild_foreign)
            if rebuild_repo:
                key = issue if not rebuild_foreign else f"{issue} [repo]"
                out[key] = (SUGGEST_KIND_REPO_REBUILD, rebuild_repo)
            if install:
                key = (issue if not (rebuild_foreign or rebuild_repo)
                       else f"{issue} [missing source]")
                out[key] = (SUGGEST_KIND_INSTALL, install)
        else:
            out[issue] = (SUGGEST_KIND_ABI_DRIFT, merged)
    return out


def _bare_pkgname(candidate: str) -> str:
    """Strip the optional ``repo/`` prefix that `pacman -Fq` emits."""
    return candidate.split("/", 1)[1] if "/" in candidate else candidate


def _origin_tag(pkgname: str, foreign: set[str], installed: dict[str, str],
                tracked: set[str] | None = None) -> str:
    """
    Return ``[aur]`` for foreign packages, ``[repo]`` for non-foreign installed
    packages, or ``""`` if the package isn't installed (header already reads
    ``(not installed)`` in that case).

    When ``tracked`` is supplied (the set of pkgnames known to
    ``build_state.toml``), foreign packages absent from it are tagged
    ``[aur][untracked]`` — the cheap signal that doctor sees the package
    but ``sysforge update`` won't rebuild it from a known PKGBUILD without
    a fresh fetch.
    """
    if pkgname not in installed:
        return ""
    if pkgname in foreign:
        if tracked is not None and pkgname not in tracked:
            return "[aur][untracked]"
        return "[aur]"
    return "[repo]"


_SUGGEST_LABEL = {
    SUGGEST_KIND_INSTALL: "install candidate",
    SUGGEST_KIND_ABI_DRIFT: "ABI-drift candidate (rebuild/upgrade)",
    SUGGEST_KIND_REBUILD: "rebuild candidate",
    SUGGEST_KIND_REPO_REBUILD: "repo rebuild candidate (await repo update)",
}


def _suggestion_remediation(kind: str, cands: list[str]) -> str:
    """Render one classified suggestion as a ``Finding.remediation`` string.

    The abi axis attaches these to its findings so ``--suggest`` candidates
    render as the renderer's ``→`` remediation line, instead of doctor
    hand-rolling a second printer (2.6.1-F1).
    """
    label = _SUGGEST_LABEL.get(kind, "candidate")
    if cands:
        return f"{label}: {', '.join(cands)}"
    if kind == SUGGEST_KIND_INSTALL:
        # Reaching here means the soname was absent from both the ld.so cache
        # AND every directory ldconfig scans (the filesystem fallback in
        # dep_analysis already checked those), yet the files db names an
        # installed owner. `sudo ldconfig` cannot help — the file is not on the
        # search path for it to cache. The real causes are a stale files db or a
        # soname-version drift, so point at those instead (2.1.0-B18).
        return ("owner installed but soname absent from the library search "
                "path; refresh the files db (`sudo pacman -Fy`) or rebuild the "
                "dependent package against current libraries")
    return f"{label}: no candidate in files db"


@dataclass
class WalkResult:
    """One package's raw walk output. Consumed by the ``--suggest``/``--apply``
    bridge, which needs the structured issue lists and soname paths that
    ``Finding`` deliberately does not carry (2.6.1-F1)."""
    pkgname: str
    version: str | None
    origin: str
    dep_issues: list[str]
    abi_issues: list[str]
    so_paths: list[Path]
    abi_skipped: bool


class AbiWalk:
    """The depends + ABI linkage walk, as an axis producer.

    ``run()`` returns ``Finding``s for rendering AND retains the structured
    ``WalkResult`` list on ``self.results`` for the ``--apply`` bridge. The
    side-channel is a deliberate, documented coupling: ``Finding`` carries no
    structured payload, and ``--apply`` needs classified candidates rather than
    rendered text. ``results`` is ``None`` until ``run()`` completes, and the
    bridge MUST treat ``None`` as a programming error, not an empty result
    (see ``_apply_rebuilds``).

    ``benign`` accumulates the optional-symbol cases demoted by
    ``check_so_files`` (reduced-target libLLVM target-init absences) across
    the whole walk, mirroring ``cmd_doctor_pkg``'s ``abi_benign`` list, so a later
    task can render the same one-line summary.
    """

    def __init__(self, args, config):
        self.args = args
        self.config = config
        self.results: list[WalkResult] | None = None
        self.benign: list[str] = []
        # Populated by ``run()``; the ``--suggest``/``--apply`` bridge needs the
        # same installed/foreign view the walk classified against, and must not
        # re-shell out to pacman to rebuild it.
        self.installed: dict[str, str] = {}
        self.foreign: set[str] = set()
        # What sysforge can rebuild: the linkage hook's scope.
        self.rebuildable: set[str] = set()
        # --suggest classification, accumulated across the whole walk. These are
        # the structured candidates ``--apply`` consumes; they deliberately do
        # not ride inside ``Finding`` (which carries no payload) — see the
        # class docstring's note on the side-channel.
        self.install_candidates: list[str] = []
        self.rebuild_candidates: list[str] = []
        self.repo_rebuild_candidates: list[str] = []
        self.drift_candidates: list[str] = []
        self.per_pkg_suggestions: list[
            tuple[str, list[str], list[str], list[str], list[str]]
        ] = []
        self.total_issues = 0
        self.affected: list[tuple[str, int, str]] = []
        self.scanned = 0

    def _roots(self, installed, foreign) -> list[str]:
        roots: list[str] = list(getattr(self.args, "packages", None) or [])
        if getattr(self.args, "graphics", False):
            roots.extend(_expand_graphics_targets(self.config, installed))
        if getattr(self.args, "all", False):
            roots.extend(installed.keys())
        if getattr(self.args, "repo", False):
            roots.extend(n for n in installed if n not in foreign)
        seen: set[str] = set()
        return [r for r in roots if not (r in seen or seen.add(r))]

    def run(self) -> list[diag.Finding]:
        installed = pacman.get_all_installed_packages()
        foreign = set(pacman.get_foreign_packages().keys())
        self.installed = installed
        self.foreign = foreign
        self.rebuildable = foreign | pacman.get_group_members(pacman.IGNORE_GROUP)
        roots = self._roots(installed, foreign)
        for r in roots:
            if r not in installed:
                _log.warn(f"{r}: not installed; will report as missing")

        targets = _walk_closure(roots, shallow=getattr(self.args, "shallow", False))
        ldconfig_set = _parse_ldconfig(_default_ldconfig_fn())
        file_root = Path("/")

        tracked_names: set[str] | None = None
        try:
            from sysforge.primitives.build_state import BuildState
            from sysforge.primitives.paths import resolve_state_dir
            state_dir, _ = resolve_state_dir(getattr(self.args, "state_dir", None))
            tracked_names = set(BuildState(state_dir).all_packages())
        except Exception:
            tracked_names = None

        suggest = bool(getattr(self.args, "suggest", False))
        if suggest and not files_db_present():
            _log.warn("--suggest: pacman files db not synced; "
                      "run `sudo pacman -Fy` (or `-Fyy`) first: "
                      "no candidate lookups will be performed")
            suggest = False
        installed_name_set = set(installed.keys())
        suggest_cache: dict[tuple[str, bool, bool], list[str]] = {}

        results: list[WalkResult] = []
        findings: list[diag.Finding] = []
        _names_memo: list[set[str]] = []

        def _installed_names() -> set[str]:
            # One local-DB pass for the whole walk, taken only if some NEEDED
            # soname is unresolved.
            if not _names_memo:
                _names_memo.append({p.rsplit("/", 1)[-1]
                                    for files in pacman.get_all_package_files().values()
                                    for p in files})
            return _names_memo[0]

        optional = optional_libs.OptionalLibraries(_installed_names)
        from sysforge.ui import progress
        audit = self._auditor(targets, ldconfig_set, file_root, _installed_names)
        audited = []
        for done, result in enumerate(deep_scan.in_parallel(audit, targets), 1):
            # B11: surface the progress instead of a static "starting…".
            progress.phase(f"doctor: auditing packages, {done}/{len(targets)}")
            audited.append(result)
        optional.look_up((name, m[1]) for name, (checked, _, _) in audited for issue in checked[1]
                         if (m := _ABI_NEEDED_ISSUE_RE.search(issue)))
        for pkgname, (checked, benign, deep) in audited:
            dep_issues, abi_issues, so_paths, abi_skipped = checked
            self.benign += benign
            # A library only an optional dependency brings: nothing is broken
            # and no repair applies, so it counts as no issue (4.2.0-B14).
            optional_issues = set()
            optional_by_file: dict[tuple[str, optional_libs.OptionalSource], list[str]] = {}
            for issue in abi_issues:
                if (m := _ABI_NEEDED_ISSUE_RE.search(issue)) and (
                        src := optional.source(pkgname, m[1],
                                               guess=pkgname not in self.rebuildable)):
                    optional_issues.add(issue)
                    optional_by_file.setdefault(
                        (issue.partition(": NEEDED lib ")[0], src), []).append(m[1])
            abi_issues = [i for i in abi_issues if i not in optional_issues]
            deep_issues = [i for i in deep if i not in abi_issues]
            abi_issues += deep_issues
            version = installed.get(pkgname)
            origin = _origin_tag(pkgname, foreign, installed, tracked=tracked_names)
            results.append(WalkResult(pkgname, version, origin, dep_issues,
                                      abi_issues, so_paths, abi_skipped))

            n = len(dep_issues) + len(abi_issues)
            if n:
                self.affected.append((pkgname, n, origin))
                self.total_issues += n

            suggestions = (
                _collect_suggestions(pkgname, dep_issues, abi_issues, so_paths,
                                     cache=suggest_cache,
                                     installed_names=installed_name_set,
                                     foreign=foreign,
                                     rebuildable=self.rebuildable)
                if suggest else None
            )
            if suggestions:
                self._classify(pkgname, suggestions)

            subject = f"{pkgname} {version or '(not installed)'}"
            if origin:
                subject += f" {origin}"

            # `_sugg` binds this iteration's suggestions — a bare closure over
            # the loop variable would resolve late and mis-attribute
            # remediations across packages (ruff B023).
            def _remediation(issue: str, _sugg=suggestions, _pkg=pkgname,
                             _deep=deep_issues) -> str:
                if not _sugg or issue not in _sugg:
                    if _pkg in self.rebuildable and (
                            _ABI_NEEDED_ISSUE_RE.search(issue)
                            or _ABI_UNDEF_ISSUE_RE.match(issue)
                            or issue in _deep):
                        return (f"rebuild {_pkg} against the current libraries: "
                                f"`{linkage.repair_command([_pkg])}`")
                    return ""
                kind, cands = _sugg[issue]
                return _suggestion_remediation(kind, cands)

            for issue in dep_issues:
                findings.append(diag.Finding(
                    "abi", diag.SEV_WARN, f"abi:depends:{pkgname}",
                    issue, remediation=_remediation(issue), subject=subject))
            for issue in abi_issues:
                findings.append(diag.Finding(
                    "abi", diag.SEV_WARN, f"abi:linkage:{pkgname}",
                    issue, remediation=_remediation(issue), subject=subject))
            for (file_name, src), sonames in optional_by_file.items():
                findings.append(diag.Finding(
                    "abi", diag.SEV_INFO, f"abi:optional:{pkgname}",
                    src.message(file_name, sonames),
                    remediation=(f"to use it, `sudo pacman -S {src.packages[0]}`"
                                 if src.certain else ""),
                    subject=subject))
            if abi_skipped:
                findings.append(diag.Finding(
                    "abi", diag.SEV_INFO, f"abi:skipped:{pkgname}",
                    "ABI check skipped: vendored prebuilt binaries "
                    "(reinstall cannot change on-disk symbols)",
                    subject=subject))
        self.scanned = len(targets)
        self.results = results
        return findings

    def _auditor(self, targets: list[str], ldconfig_set: set[str], file_root: Path,
                 installed_names: Callable[[], set[str]]):
        """The checks of one package, for several threads to run: what
        ``_check_one`` returns, the demoted symbols, and what ``--deep``
        (4.2.0-F1) adds."""
        shared = _Shared.for_packages(targets)
        scanner = (deep_scan.Scanner(shared.files, file_root, shared.cache)
                   if getattr(self.args, "deep", False) else None)

        def audit(pkgname: str):
            benign: list[str] = []
            elfs = package_elf_files(shared.files.get(pkgname, []), file_root)
            checked = _check_one(pkgname, ldconfig_set, self.installed, file_root,
                                 benign_sink=benign, installed_names=installed_names,
                                 shared=shared, elfs=elfs)
            deep = [] if scanner is None or pkgname not in self.installed else [
                f.message for f in scanner.findings(pkgname, elfs, symbols_checked=checked[2])]
            return checked, benign, deep
        return audit

    def _classify(self, pkgname: str, suggestions: dict) -> None:
        """Bucket one package's classified suggestions into the walk-wide
        candidate lists ``--apply`` reads, preserving first-seen order."""
        pkg_install: list[str] = []
        pkg_rebuild: list[str] = []
        pkg_repo_rebuild: list[str] = []
        pkg_drift: list[str] = []
        buckets = {
            SUGGEST_KIND_INSTALL: (pkg_install, self.install_candidates),
            SUGGEST_KIND_REBUILD: (pkg_rebuild, self.rebuild_candidates),
            SUGGEST_KIND_REPO_REBUILD: (pkg_repo_rebuild,
                                        self.repo_rebuild_candidates),
            SUGGEST_KIND_ABI_DRIFT: (pkg_drift, self.drift_candidates),
        }
        for kind, cands in suggestions.values():
            if kind not in buckets:
                continue
            local, gbl = buckets[kind]
            for c in cands:
                if c not in local:
                    local.append(c)
                if c not in gbl:
                    gbl.append(c)
        if pkg_install or pkg_rebuild or pkg_repo_rebuild or pkg_drift:
            self.per_pkg_suggestions.append(
                (pkgname, pkg_install, pkg_rebuild, pkg_repo_rebuild, pkg_drift)
            )


def _require_completed_walk(walk: "AbiWalk") -> None:
    """Guard the ``--apply`` side-channel against a misordered call.

    ``AbiWalk`` hands ``--suggest``/``--apply`` its classified candidates via
    ``walk.results`` rather than through ``Finding``, because ``Finding``
    carries no structured payload. That makes the apply bridge depend on the
    abi axis having already run — an ordering the type system cannot enforce.
    An unpopulated channel is a wiring bug, not an empty result, so it must
    fail loudly rather than silently apply nothing (2.6.1-F1).
    """
    if walk.results is None:
        raise RuntimeError(
            "--apply: the ABI walk did not run; its structured results are "
            "unavailable. This is a wiring bug: the abi axis must execute "
            "before the apply bridge (2.6.1-F1)."
        )


def _abi_walk_for(args, config) -> AbiWalk:
    """One AbiWalk per invocation, cached on args so the axis producer and the
    ``--apply`` bridge share the same instance (and therefore the same
    side-channel results)."""
    walk = getattr(args, "_abi_walk", None)
    if walk is None:
        walk = AbiWalk(args, config)
        args._abi_walk = walk
    return walk


def _derive_pkg_targets(args, config) -> list[str]:
    """Split package targets by provenance and record the derived ones.

    Explicitly named targets stay in ``args.packages``; targets a broad selector
    (``--all`` / ``--repo`` / ``--graphics``) expanded to go to
    ``args.derived_targets``, so the rust axis can collapse them into one survey
    finding instead of emitting a per-package line for hundreds of packages
    (2.6.1-F1). Idempotent: returns the recorded list.
    """
    installed = pacman.get_all_installed_packages()
    foreign = set(pacman.get_foreign_packages().keys())
    derived: list[str] = []
    if getattr(args, "graphics", False):
        derived.extend(_expand_graphics_targets(config, installed))
    if getattr(args, "all", False):
        derived.extend(installed.keys())
    if getattr(args, "repo", False):
        derived.extend(n for n in installed if n not in foreign)
    named = set(getattr(args, "packages", None) or [])
    seen: set[str] = set()
    args.derived_targets = [
        d for d in derived
        if d not in named and not (d in seen or seen.add(d))
    ]
    return args.derived_targets


# ---------------------------------------------------------------------------
# System-state axes (toolchain / hardware / graphics / …)
#
# Each axis is a finding-*producer* (returns ``list[diagnostics.Finding]``);
# rendering + exit-code reduction is centralised in
# ``primitives/diagnostics.py`` so doctor and (eventually) the internal callers
# share one shape, one renderer, one exit-code rule. New axes append a producer
# here and an entry in ``_SYSTEM_AXIS_ORDER`` / ``_system_axes``.
# ---------------------------------------------------------------------------

# Findings derived from the *running* kernel or the current boot (not the
# kernel/initramfs just built or installed) won't change until reboot — doctor
# re-probes live every run, but the live truth here is the booted kernel. Tag
# them so a user who applied a fix and re-ran doctor understands why the line
# persists. Annotated at the doctor boundary only: the underlying probes are
# reused by the kernel/toolchain stages, where the audited config is the
# just-built one and this caveat would be wrong.
_REBOOT_HINT = ("reflects the *running* kernel / current boot: "
                "reboot, then re-run doctor, to clear")


def _with_reboot_hint(
    findings: list[diag.Finding],
    *,
    only: Callable[[diag.Finding], bool] | None = None,
) -> list[diag.Finding]:
    """Append the reboot caveat to each finding's remediation (or just those
    matching ``only``), preserving any existing remediation text."""
    out: list[diag.Finding] = []
    for f in findings:
        if only is not None and not only(f):
            out.append(f)
            continue
        tail = f"{f.remediation} ({_REBOOT_HINT})" if f.remediation else _REBOOT_HINT
        out.append(replace(f, remediation=tail))
    return out


def _ran(findings, *check_ids) -> diag.AxisResult:
    """An axis of always-runnable checks: every listed check ran (3.4.0-F5)."""
    return diag.AxisResult(list(findings), diag.Roster(ran=list(check_ids)))


def _collect_toolchain_findings(config) -> diag.AxisResult:
    """Configured-vs-installed toolchain provenance (an LLVM build requested
    but stock repo LLVM installed, or LLVM left by the PGO build 5.0.0 removed).
    Built on
    ``llvm_state.detect_toolchain_config_mismatch`` — provenance reporting, not
    a third toolchain health probe.

    Also the installed libLLVM consumers that no longer load against the
    system libLLVM (3.5.0-B14), from the toolchain stage's own post-install
    fact. Graphics consumers are left to ``--graphics``, which reports them as
    the black-screen case."""
    from sysforge.primitives.llvm_state import detect_toolchain_config_mismatch
    from sysforge.primitives import toolchain_safety

    consumers = [
        f for f in toolchain_safety.check_installed_consumer_symbols() if not f.is_brick
    ]
    return _ran(
        diag.adapt_many("toolchain", [*detect_toolchain_config_mismatch(config), *consumers]),
        "toolchain_provenance", "libllvm_consumers",
    )


def _collect_rust_findings(config, args) -> diag.AxisResult:
    """Rust-toolchain provenance (effective toolchain, non-stable default, and
    rust-toolchain.toml pins for package targets). Advisory, read-only —
    see ``primitives/rust_probe.py``."""
    from sysforge.primitives import rust_probe
    packages = getattr(args, "packages", None) if args is not None else None
    derived = getattr(args, "derived_targets", None) if args is not None else None
    if (args is not None and not (packages or derived or getattr(args, "rust", False))
            and _nothing_built_here(args)):
        return diag.AxisResult([], diag.Roster(skipped=[(
            "active_toolchain", "sysforge has built no package here; "
            "`sysforge doctor system --rust` checks it anyway")]))
    return rust_probe.collect_rust_result(config, packages=packages,
                                          derived=derived or ())


def _nothing_built_here(args) -> bool:
    """True when sysforge has built no installed package, so advice about
    building is noise (4.2.0-B12). False when its records can't be read."""
    from sysforge.primitives.build_state import BUILD_MODE_PACMAN, BuildState
    from sysforge.primitives.paths import resolve_state_dir
    try:
        state_dir, _ = resolve_state_dir(getattr(args, "state_dir", None), provision=False)
        entries = BuildState(state_dir).all_packages().values()
    except Exception:  # noqa: BLE001 — unreadable: check anyway
        return False
    return all(e.get("build_mode") == BUILD_MODE_PACMAN for e in entries)


def _collect_cache_findings(config, args=None) -> diag.AxisResult:
    """Compile-cache *readiness* before a build relies on it (2.2.0-F1) — the
    point-in-time analog of ``--cache-report``'s per-build effectiveness. Reuses
    ``cache_probe.check_cache_readiness`` (the one home for cache knowledge); no
    cache subprocess logic lives here. Read-only.

    Absence is optional, not a defect: when *neither* tool is installed it's a
    single INFO (matches the boot axis's "missing-but-optional = INFO"); a tool
    that is installed but misconfigured (unwritable dir / unset-or-zero size cap)
    is a WARN carrying its remediation. A ready tool contributes to the axis's
    clean message — no finding.

    Skipped on a system where sysforge has built nothing, unless the user named
    the axis with ``--cache``."""
    from sysforge.primitives import cache_probe

    if args is not None and not getattr(args, "cache", False) and _nothing_built_here(args):
        return diag.AxisResult([], diag.Roster(skipped=[(
            "compile_cache", "sysforge has built no package here; "
            "`sysforge doctor system --cache` checks it anyway")]))

    rows = cache_probe.check_cache_readiness()
    # Each tool's readiness is always determinable (absent is an answer).
    roster = diag.Roster(ran=[f"cache:{r['tool']}" for r in rows])
    if all(r["state"] == "absent" for r in rows):
        return diag.AxisResult([diag.Finding(
            "cache", diag.SEV_INFO, "cache_none",
            "no compile cache configured (ccache/sccache absent); builds won't "
            "benefit from caching",
            remediation="install ccache and/or sccache to speed up rebuilds")], roster)

    out: list[diag.Finding] = []
    for r in rows:
        if r["state"] == "misconfigured":
            out.append(diag.Finding(
                "cache", diag.SEV_WARN, f"cache_misconfigured:{r['tool']}",
                f"{r['tool']} installed but not ready: {r['detail']}",
                remediation=r["remediation"] or ""))
    return diag.AxisResult(out, roster)


def _collect_hardware_findings() -> diag.AxisResult:
    """Device-driver coverage + the *running* kernel's boot-config gaps — the
    on-the-spot analog of the kernel stage's audit ("device X has no driver")."""
    from sysforge.primitives import device_probe, kernel_safety
    from sysforge.primitives.dep_analysis import _parse_kernel_config

    roster = diag.Roster(ran=["device_drivers"])
    devices = device_probe.enumerate_devices()
    findings = list(device_probe.check_unsupported_devices(devices=devices))
    running_cfg = _parse_kernel_config()
    if running_cfg:
        roster.ran.append("kernel_boot_config")
        findings += kernel_safety.audit_resolved_config(running_cfg, devices=devices)
    else:
        roster.skipped.append((
            "kernel_boot_config",
            "running kernel config not exposed (/proc/config.gz)"))
    # These read the running kernel's config + bound drivers.
    out = _with_reboot_hint(diag.adapt_many("hardware", findings))
    # Fixed by reloading a driver, so it carries no reboot hint.
    out += diag.record_many(roster, "bluetooth_controller", _bluetooth_findings())
    return diag.AxisResult(out, roster)


def _bluetooth_findings() -> list[diag.Finding] | diag.Skip:
    from sysforge.primitives import device_probe
    result = device_probe.check_bluetooth_controller()
    if isinstance(result, diag.Skip):
        return result
    return [result] if result else []


def _collect_graphics_findings(config) -> diag.AxisResult:
    """System-state graphics/windowing health (kernel/module params, driver
    version skew, Wayland protocol advertisement, Steam GPU accel, …), with the
    ran/skipped roster (3.1.0-F1)."""
    gpu_vendors = _read_gpu_vendors(config)
    res = check_system_graphics(config, gpu_vendors=gpu_vendors)
    return diag.AxisResult(diag.adapt_many("graphics", res.findings), res.roster)


def _collect_gfxperf_findings(config) -> diag.AxisResult:
    """Advisory graphics runtime-degradation checklist (video-decode path, GPU
    power/clock state, CPU governor, frame pacing, thermal/memory snapshots).
    Opt-in via --gfxperf; never contributes an error (WARN/INFO only)."""
    gpu_vendors = _read_gpu_vendors(config)
    res = check_gfxperf(config, gpu_vendors=gpu_vendors)
    return diag.AxisResult(diag.adapt_many("gfxperf", res.findings), res.roster)


def _collect_distro_findings(*, explicit: bool = False) -> diag.AxisResult:
    """Report the running distribution and its support tier, read from
    ``os-release(5)``. Read-only, no subprocess. ``primitives/os_release.py`` is
    the *only* home for distro identity — never sniff ``pacman.conf``,
    ``/etc/arch-release``, or the hostname."""
    from sysforge.primitives import os_release
    return _ran(os_release.collect_distro_findings(explicit=explicit), "os_release")


def _collect_pacman_findings() -> diag.AxisResult:
    """Local pacman-db consistency, stale lock, unmerged .pacnew/.pacsave,
    orphans, plus sysforge libalpm-hook drift. Read-only — never syncs or
    writes. See ``primitives/system_probe.py`` / ``primitives/pacman_hooks.py``."""
    from sysforge.primitives import system_probe
    res = system_probe.collect_system_result()
    roster = res.roster or diag.Roster()
    findings = res.findings + diag.record_many(roster, "pacman_hooks",
                                               _collect_hook_findings())
    return diag.AxisResult(findings, roster)


def _collect_hook_findings() -> list[diag.Finding]:
    """Report sysforge libalpm hooks that are missing from or stale against the
    shipped source — these silently disable `sysforge update`'s reminder and
    auto-demote logic. Read-only; remediation is `sysforge setup`."""
    from sysforge.primitives import pacman_hooks

    out: list[diag.Finding] = []
    for art, state in pacman_hooks.diff_status():
        if state == pacman_hooks.STATE_OK:
            continue
        verb = "missing" if state == pacman_hooks.STATE_MISSING else "stale"
        out.append(diag.Finding(
            "pacman", diag.SEV_WARN, f"hook_{state}:{art.name}",
            f"sysforge pacman hook {verb}: {art.dest}",
            remediation="run `sysforge setup` to install/refresh sysforge's pacman hooks"))
    return out


def _collect_config_findings() -> diag.AxisResult:
    """Retired and unknown settings in the live config files (3.5.0-F18).

    Read-only; the same inspection as `sysforge config check`. A file that does
    not parse is an error (every command reading it fails); a retired or
    unknown setting is a warning, since sysforge runs on, ignoring it."""
    from sysforge.primitives import config_schema
    from sysforge.primitives.paths import CONFIG_DIR
    out = []
    for i in config_schema.inspect(CONFIG_DIR):
        retired = i.kind.startswith("retired_")
        out.append(diag.Finding(
            "config", diag.SEV_ERROR if i.kind == "parse_error" else diag.SEV_WARN,
            f"config:{i.file}:{i.line}",
            f"{i.file} line {i.line}" + (f" {i.where}" if i.where else "") + f": {i.message}",
            remediation=("fix the file by hand" if i.kind == "parse_error" else
                         "sysforge config clean" if retired else
                         "check the spelling, or sysforge config clean --unknown")))
    return _ran(out, "retired_and_unknown_settings")


def _collect_state_findings(args) -> diag.AxisResult:
    """sysforge's own state integrity: recorded build failures, an interrupted
    stage sentinel, build_state drift. Read-only — does not recover or save.
    See ``primitives/state_probe.py``."""
    from sysforge.primitives import state_probe
    return state_probe.collect_state_result(
        state_dir=getattr(args, "state_dir", None))


def _collect_services_findings() -> diag.AxisResult:
    """Live service/driver runtime health: failed systemd units, firmware a
    driver requested but could not load. See ``primitives/runtime_probe.py``."""
    from sysforge.primitives import runtime_probe
    # Failed units are live; firmware-load failures are from this boot's log.
    res = runtime_probe.collect_runtime_result()
    return diag.AxisResult(_with_reboot_hint(
        res.findings, only=lambda f: f.check_id == "missing_firmware"), res.roster)


def _collect_audio_findings() -> diag.AxisResult:
    """Live PipeWire/WirePlumber sound-stack health: failed audio user services
    and a vanished output sink. Read-only — never restarts a unit. User-scoped,
    so it degrades to clean under sudo (no reachable session bus). See
    ``primitives/audio_probe.py``."""
    from sysforge.primitives import audio_probe
    return audio_probe.collect_audio_result()


def _collect_network_findings() -> diag.AxisResult:
    """Live network/connectivity configuration health: no default route,
    connection-manager ownership conflicts (>1 enabled manager), and a DNS
    provisioner conflict (resolved active but /etc/resolv.conf static). Read-only
    — never makes a network call or mutates a unit. See
    ``primitives/network_probe.py``."""
    from sysforge.primitives import network_probe
    return network_probe.collect_network_result()


def _collect_storage_findings(config) -> diag.AxisResult:
    """Storage / filesystem health: free space on the build dir and /etc/fstab
    integrity (entries whose device/UUID/label no longer resolve). Read-only —
    never mounts or writes. See ``primitives/storage_probe.py``."""
    from sysforge.primitives import config as cfgmod
    from sysforge.primitives import storage_probe
    doctor_cfg = cfgmod.load_sysforge_toml().get("doctor", {}) or {}
    return storage_probe.collect_storage_result(config, doctor_cfg=doctor_cfg)


def _collect_boot_findings() -> diag.AxisResult:
    """Running-system boot readiness — the analog of the kernel stage's gates
    1/3, reusing ``kernel_safety``: per-kernel boot artifacts (vmlinuz +
    initramfs + boot entry), a recovery fallback, /boot space, and DKMS modules
    for the running kernel. Boot-artifact gaps are brick-class."""
    from sysforge.primitives import kernel_safety

    out: list[diag.Finding] = []
    roster = diag.Roster(ran=["bootable_kernels"])
    kernels = kernel_safety.find_fallback_kernels()
    if not kernels:
        out.append(diag.Finding(
            "boot", diag.SEV_WARN, "boot_no_bootable_kernel",
            "no bootable kernel (vmlinuz + initramfs) found in /boot",
            remediation="reinstall your kernel package and regenerate the initramfs"))
    elif len(kernels) == 1:
        out.append(diag.Finding(
            "boot", diag.SEV_INFO, "boot_no_fallback",
            f"only one bootable kernel ({kernels[0]}); no recovery fallback if it "
            "fails to boot",
            remediation="install a second kernel (e.g. linux-lts) as a fallback"))

    kfindings = []
    for suffix in kernels:
        kfindings += kernel_safety.verify_boot_artifacts(suffix)
    if kernels:
        roster.ran.append("boot_artifacts")
    else:
        roster.skipped.append(("boot_artifacts", "no bootable kernel to verify"))
    # check_boot_mount_space returns None both when /boot is healthy and when
    # it is not separately mounted; either way the check ran.
    roster.ran.append("boot_space")
    space = kernel_safety.check_boot_mount_space()
    if space is not None:
        kfindings.append(space)
    try:
        kfindings += kernel_safety.check_dkms_for_kernel(
            kernel_safety.running_kernel_release())
    except Exception as e:  # noqa: BLE001 — best-effort, reported as a skip
        roster.skipped.append(("dkms_modules", f"could not query DKMS: {e}"))
    else:
        roster.ran.append("dkms_modules")

    out += diag.adapt_many("boot", kfindings)
    # Boot-artifact / /boot-space findings are filesystem-live (clear on the
    # next run); only the DKMS check is scoped to the running kernel.
    out += diag.record_many(roster, "boot_entries", _boot_entry_audit_findings())
    return diag.AxisResult(
        _with_reboot_hint(out, only=lambda f: f.check_id.startswith("dkms:")), roster)


def _boot_entry_audit_findings() -> list[diag.Finding] | diag.Skip:
    """sysforge-managed loader-entry health (3.3.0-F5), systemd-boot only.

    ``boot_entry_missing`` is filtered: ``verify_boot_artifacts`` already reports
    that id (brick-class) per kernel above. Best-effort: any read failure is
    simply no findings.
    """
    from sysforge.primitives import boot_entries, bootloader

    with contextlib.suppress(Exception):
        if bootloader.configured() != "systemd-boot":
            return diag.Skip("sysforge-managed entries are systemd-boot only")
        ents = boot_entries.load_entries(boot_entries.entries_dir())
        return [
            diag.Finding("boot", diag.SEV_WARN, check_id, msg, remediation=rem)
            for check_id, msg, rem in boot_entries.audit(ents, boot_entries.existing_images())
            if check_id != "boot_entry_missing"
        ]
    return diag.Skip("boot entries unreadable")


def _collect_restart_findings() -> diag.AxisResult:
    """Processes still running superseded code after an upgrade (2.4.0-F2).

    Evidence-based: a ``(deleted)`` mapping in ``/proc/<pid>/maps`` means the
    process is using a file that was replaced on disk. Advisory (never brick-
    class) — unlike the ``boot`` axis nothing here can leave the machine
    unbootable, it just means an upgrade has not taken effect yet. Read-only and
    never escalates.
    """
    report = restart_probe.scan_stale_processes()

    out: list[diag.Finding] = []
    # One finding per package, at that package's worst tier — a package mapped
    # by 290 processes is one problem, not 290. Tiered and untiered entries are
    # reduced separately: an untiered entry has no remediation to compare by
    # tier, but must still surface (spec step 4) rather than vanish, or the
    # axis can report clean while stale mappings genuinely exist.
    worst: dict[str, restart_probe.StaleEntry] = {}
    untiered: dict[str, restart_probe.StaleEntry] = {}
    for e in report.entries:
        key = e.package or e.path
        if e.tier is None:
            untiered.setdefault(key, e)
            continue
        prev = worst.get(key)
        if prev is None or restart_probe.tier_rank(e.tier) > restart_probe.tier_rank(prev.tier):
            worst[key] = e

    for key, e in sorted(worst.items()):
        subject = e.package or e.path
        if e.tier == restart_probe.TIER_REBOOT:
            if restart_probe.is_kernel_entry(e):
                remediation = "reboot to start using the installed kernel"
            else:
                remediation = "reboot to start using the replaced files"
        elif e.tier == restart_probe.TIER_RELOGIN:
            remediation = "log out and back in to restart the affected session processes"
        else:
            flag = " --user" if e.is_user_unit else ""
            remediation = f"systemctl{flag} restart {e.unit}"
        out.append(diag.Finding(
            "restart", diag.SEV_WARN, f"restart:{key}",
            f"{subject} was upgraded but running processes still use the "
            f"replaced files ({e.comm or f'pid {e.pid}'})",
            remediation=remediation))

    for key, e in sorted(untiered.items()):
        subject = e.package or e.path
        out.append(diag.Finding(
            "restart", diag.SEV_INFO, f"restart:{key}",
            f"{subject} was upgraded but running processes still use the "
            f"replaced files ({e.comm or f'pid {e.pid}'})"))

    if report.partial:
        out.append(diag.Finding(
            "restart", diag.SEV_INFO, "restart:partial_coverage",
            "some processes could not be inspected, so this list may be incomplete",
            remediation="re-run as `sudo sysforge doctor system --restart` for full coverage"))
    return _ran(out, "stale_processes")


def _collect_integrity_findings(args) -> diag.AxisResult:
    """`pacman -Qkk` package-file verification (opt-in --integrity axis).

    Read-only. Honors package targets so `doctor --integrity <pkg>` scopes the
    scan; a bare `--integrity` verifies every installed package."""
    packages = list(getattr(args, "packages", None) or [])
    return pkgfiles_probe.collect_integrity_result(packages or None)


# Canonical order every KNOWN axis renders in (explicit flags select from here).
_SYSTEM_AXIS_ORDER: tuple[str, ...] = (
    "distro", "toolchain", "rust", "cache", "hardware", "graphics", "gfxperf",
    "pacman", "state", "config", "boot", "restart", "storage", "services", "audio",
    "network", "integrity",
    # `abi` is registered here so axis lookup/selection is uniform, but it is
    # package-scoped: it never runs in a system sweep (_resolve_axis_names
    # excludes it) and its render order at package scope comes from
    # _PKG_AXES. Kept last so `distro` keeps leading the system report.
    "abi",
)

# Axes excluded from the default/`--all` sweep — advisory, opt-in via their flag.
_OPT_IN_AXES: frozenset[str] = frozenset({"gfxperf", "integrity", "rust"})

# CLI flag attribute → axis name. ``--graphics`` is also a package-walk trigger
# (the graphics-stack closure); both effects fire when it is set.
_AXIS_FLAGS: dict[str, str] = {
    "abi": "abi",
    "distro": "distro",
    "toolchain": "toolchain",
    "rust": "rust",
    "cache": "cache",
    "hardware": "hardware",
    "graphics": "graphics",
    "gfxperf": "gfxperf",
    "pacman": "pacman",
    "state": "state",
    "config_axis": "config",
    "boot": "boot",
    "restart": "restart",
    "storage": "storage",
    "services": "services",
    "audio": "audio",
    "network": "network",
    "integrity": "integrity",
}


def _abi_axis_result(walk) -> diag.AxisResult:
    """The abi walk as an axis with a roster (3.4.0-F5)."""
    findings = walk.run()
    roster = diag.Roster()
    if getattr(walk, "scanned", 0):
        roster.ran.append("depends_and_linkage")
    else:
        roster.skipped.append(("depends_and_linkage", "no installed target to scan"))
    return diag.AxisResult(findings, roster)


def _system_axes(config, args=None) -> dict[str, diag.Axis]:
    """Build the axis registry. Producer lookups go through module globals so
    tests can monkeypatch a ``_collect_*`` function."""
    return {
        "abi": diag.Axis(
            "abi", "package depends + ABI linkage",
            lambda: _abi_axis_result(_abi_walk_for(args, config)),
            clean_msg=("every target's depends are satisfied and all sonames "
                       "resolve")),
        "distro": diag.Axis(
            "distro", "distribution identity",
            # `--distro` also means "tell me what I'm on", so the explicit flag
            # turns the identity line on even when there is nothing to warn about.
            lambda: _collect_distro_findings(explicit=getattr(args, "distro", False)),
            clean_msg="running the primary supported base (Arch Linux)"),
        "toolchain": diag.Axis(
            "toolchain", "toolchain checks",
            lambda: _collect_toolchain_findings(config),
            clean_msg=("toolchain config matches the installed LLVM "
                       "(or no custom LLVM toolchain is configured), and every "
                       "installed libLLVM consumer resolves against it")),
        "rust": diag.Axis(
            "rust", "rust toolchain provenance",
            lambda: _collect_rust_findings(config, args),
            clean_msg=("Rust toolchain identified; no non-stable default or "
                       "uninstalled pin")),
        "cache": diag.Axis(
            "cache", "compile-cache readiness",
            lambda: _collect_cache_findings(config, args),
            clean_msg="compile cache(s) ready (writable dir, size cap set)"),
        "hardware": diag.Axis(
            "hardware", "hardware checks",
            lambda: _collect_hardware_findings(),
            clean_msg="no unsupported devices or boot-config gaps detected"),
        "graphics": diag.Axis(
            "graphics", "system graphics checks",
            lambda: _collect_graphics_findings(config),
            clean_msg="no graphics misconfiguration detected"),
        "gfxperf": diag.Axis(
            "gfxperf", "graphics performance checks",
            lambda: _collect_gfxperf_findings(config),
            clean_msg="no graphics-performance issues detected"),
        "pacman": diag.Axis(
            "pacman", "pacman / system integrity",
            lambda: _collect_pacman_findings(),
            clean_msg="local package database consistent; no config drift or orphans"),
        "state": diag.Axis(
            "state", "sysforge state integrity",
            lambda: _collect_state_findings(args),
            clean_msg="no build failures, stale sentinel, or state drift"),
        "config": diag.Axis(
            "config", "live config settings",
            lambda: _collect_config_findings(),
            clean_msg="no retired or unknown settings in the live config files"),
        "boot": diag.Axis(
            "boot", "boot / kernel runtime",
            lambda: _collect_boot_findings(),
            clean_msg="bootable kernel(s) with valid artifacts and a recovery fallback"),
        "restart": diag.Axis(
            "restart", "pending restarts",
            lambda: _collect_restart_findings(),
            clean_msg="no processes running superseded code; no restart pending"),
        "storage": diag.Axis(
            "storage", "storage / filesystem",
            lambda: _collect_storage_findings(config),
            clean_msg="adequate free space; all fstab entries resolve"),
        "services": diag.Axis(
            "services", "services / runtime health",
            lambda: _collect_services_findings(),
            clean_msg="no failed units or missing firmware"),
        "audio": diag.Axis(
            "audio", "audio / sound stack",
            lambda: _collect_audio_findings(),
            clean_msg="audio stack healthy (or not probeable under sudo)"),
        "network": diag.Axis(
            "network", "network / connectivity",
            lambda: _collect_network_findings(),
            clean_msg=("default route present; one connection manager; DNS "
                       "provisioning consistent")),
        "integrity": diag.Axis(
            "integrity", "package-file integrity",
            lambda: _collect_integrity_findings(args),
            clean_msg="all package-owned files match their recorded mtree"),
    }


# Axes that run at *package* scope, in canonical order. ``abi`` is the walk;
# ``rust``/``integrity`` are the two axes that scope themselves to targets.
_PKG_AXES: tuple[str, ...] = ("abi", "rust", "integrity")


def _resolve_axis_names(args) -> list[str]:
    """Which system axes to run, in canonical order. Explicit axis flags select
    exactly those; otherwise the 14 non-opt-in axes (the full sweep).

    ``abi`` is never part of a system sweep — a package walk is `doctor pkg`'s
    job and package targets no longer reach this function (2.6.1-F1).
    """
    explicit = {name for attr, name in _AXIS_FLAGS.items()
                if getattr(args, attr, False)}
    if explicit:
        return [n for n in _SYSTEM_AXIS_ORDER if n in explicit]
    return [n for n in _SYSTEM_AXIS_ORDER
            if n not in _OPT_IN_AXES and n != "abi"]


def _resolve_pkg_axis_names(args) -> list[str]:
    """Which axes run at package scope, in canonical order.

    Rule 1: no axis flag → that scope's defaults (abi + rust + integrity).
    Rule 2: a broad target selector (``--all``/``--repo``) suppresses the
    opt-ins, leaving ``--abi`` only — a whole-system rust/integrity scan is
    minutes of work nobody asked for. Naming an opt-in axis explicitly
    overrides rule 2.
    """
    explicit = {name for attr, name in _AXIS_FLAGS.items()
                if name in _PKG_AXES and getattr(args, attr, False)}
    # --suggest/--apply consume the abi walk's classified candidates, so they
    # imply --abi. Without this, `doctor pkg PKG --rust --apply` selects only
    # the rust axis, the walk never runs, and the apply bridge's ordering guard
    # fires an internal "wiring bug" error at a perfectly ordinary invocation.
    if explicit and (getattr(args, "suggest", False)
                     or getattr(args, "apply", False)):
        explicit.add("abi")
    if explicit:
        return [n for n in _PKG_AXES if n in explicit]
    broad = getattr(args, "all", False) or getattr(args, "repo", False)
    if broad:
        return ["abi"]
    return list(_PKG_AXES)


def _run_system_axes(args, config, axis_names: list[str],
                     json_docs: list | None = None) -> int:
    """Run + render the selected system axes; return the total error count.

    With *json_docs*, append each axis document there instead of rendering or
    emitting, so a caller composing several scopes emits one document.
    """
    if not axis_names:
        return 0
    from sysforge.ui import progress
    registry = _system_axes(config, args)
    axes = [registry[n] for n in axis_names if n in registry]
    # B11: keep the bottom-anchored phase indicator phase-accurate instead of
    # leaving the runner's generic "doctor: starting…" up for the whole sweep.
    results: dict[str, diag.AxisResult] = {}
    for ax in axes:
        progress.phase(f"doctor: {ax.label}")
        results[ax.name] = diag.run_axis(ax)
    if json_docs is not None or json_out.requested(args):
        docs = [diag.axis_document(ax.name, ax.label, results[ax.name]) for ax in axes]
        if json_docs is None:
            json_out.emit("doctor", {"scope": "system", "axes": docs})
        else:
            json_docs.extend(docs)
        return sum(d["errors"] for d in docs)
    errors = 0
    for ax in axes:
        res = results[ax.name]
        errors += diag.render_axis(
            _log, ax.label, res.findings,
            clean_msg=ax.clean_msg, quiet=args.findings_only, roster=res.roster,
        )
    return errors


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

def _render_pkg_axes(args, config, axis_names: list[str], walk: AbiWalk,
                     json_docs: list | None = None) -> int:
    """Run + render the selected package-scope axes; return the error count.

    ``abi`` renders grouped by package (its findings carry a ``subject``), the
    other package-scope axes render flat like every system axis.
    """
    from sysforge.ui import progress
    registry = _system_axes(config, args)
    errors = 0
    for name in axis_names:
        ax = registry.get(name)
        if ax is None:
            continue
        progress.phase(f"doctor: {ax.label}")
        res = diag.run_axis(ax)
        if json_docs is not None:
            # --json (3.4.0-F7): collect instead of render.
            json_docs.append(diag.axis_document(ax.name, ax.label, res))
            errors += json_docs[-1]["errors"]
            continue
        errors += diag.render_axis(
            _log, ax.label, res.findings,
            clean_msg=ax.clean_msg, quiet=args.findings_only,
            grouped=(name == "abi"), roster=res.roster,
        )
    return errors


def _affected_document(walk: AbiWalk) -> list[dict]:
    """The walk's affected packages as the doctor document's ``affected``."""
    return [{"name": n, "issues": c, "tag": t or None} for n, c, t in walk.affected]


def _render_walk_summary(walk: AbiWalk, suggest: bool) -> None:
    """The walk's tail: scan counts, the benign-demotion line, the affected
    list, and the ``--suggest`` candidate breakdown."""
    if walk.scanned:
        _log.newline()
        _log.ui(
            f"Scanned {walk.scanned} package(s); "
            f"{render.count(len(walk.affected), 'with issues', 'yellow')}, "
            f"{walk.total_issues} total finding(s)."
        )
        if walk.benign:
            _log.ui(
                f"ABI: {len(walk.benign)} optional LLVM target-init symbol(s) "
                "absent from reduced-target libLLVM (benign; -v to list)."
            )
    if walk.affected:
        names = ", ".join(
            f"{name} {tag} ({n})" if tag else f"{name} ({n})"
            for name, n, tag in walk.affected
        )
        _log.ui(f"Affected: {names}")
    if not suggest:
        return
    if not (walk.install_candidates or walk.rebuild_candidates
            or walk.repo_rebuild_candidates or walk.drift_candidates):
        return
    _log.ui(log.bold("Suggestions:"))
    for name, inst, rebuild, repo_rebuild, drift in walk.per_pkg_suggestions:
        parts: list[str] = []
        if inst:
            parts.append(f"install: {', '.join(inst)}")
        if rebuild:
            parts.append(f"rebuild: {', '.join(rebuild)}")
        if repo_rebuild:
            parts.append(f"repo-rebuild: {', '.join(repo_rebuild)}")
        if drift:
            parts.append(f"ABI-drift: {', '.join(drift)}")
        _log.ui(f"  {name}: {' | '.join(parts)}")
    if walk.install_candidates:
        _log.ui(f"Install candidates: {', '.join(walk.install_candidates)}")
    if walk.rebuild_candidates:
        _log.ui(
            "Rebuild candidates (foreign; ABI drift): "
            f"{', '.join(walk.rebuild_candidates)}"
        )
    if walk.repo_rebuild_candidates:
        _log.ui(
            "Repo packages with ABI drift "
            "(await repo update or `sudo pacman -S` to reinstall): "
            f"{', '.join(walk.repo_rebuild_candidates)}"
        )
    if walk.drift_candidates:
        _log.ui(
            "ABI-drift candidates (rebuild or upgrade, not reinstall): "
            f"{', '.join(walk.drift_candidates)}"
        )


def cmd_doctor_system(args):
    """``sysforge doctor system`` — system-state axes only.

    Bare ``sysforge doctor`` routes here too: with no axis flag it runs the 13
    non-opt-in axes, the fast full sweep that is the everyday entry point. No
    package targets reach this scope; the depends+ABI walk is ``doctor pkg``'s
    ``--abi`` axis (2.6.1-F1).
    """
    config = getattr(args, "config", None) or {}
    axis_names = _resolve_axis_names(args)
    if not axis_names:
        _log.error("nothing to check: pass an axis flag, or run bare "
                   "`sysforge doctor system` for the full sweep")
        return 2
    return 1 if _run_system_axes(args, config, axis_names) else 0


def run_graphics_check(args, *, perf: bool) -> int:
    """``sysforge graphics check``: the graphics system axis (plus ``gfxperf``
    with *perf*), then the depends + ABI walk over each graphics package and
    its direct depends, as one report (4.1.0-F2). The walk is shallow: the
    full closure (``doctor pkg --graphics``) reaches the whole desktop and
    systemd through the compositor, which is not a graphics answer.

    A front end over doctor's own axis runners, like bare ``doctor`` composing
    axes: rendering, exit code and ``--json`` are doctor's. ``--json`` emits
    one document with scope ``graphics``. Returns 1 when an axis reports an
    error or the walk finds an affected package, else 0.
    """
    config = getattr(args, "config", None) or {}
    args.graphics = True  # the walk's roots: the graphics stack
    args.shallow = True   # roots + direct depends, not the desktop's closure
    json_docs: list | None = [] if json_out.requested(args) else None
    system = ["graphics", "gfxperf"] if perf else ["graphics"]
    errors = _run_system_axes(args, config, system, json_docs)
    walk = _abi_walk_for(args, config)
    errors += _render_pkg_axes(args, config, ["abi"], walk, json_docs)
    if json_docs is not None:
        json_out.emit("doctor", {"scope": "graphics", "axes": json_docs,
                                 "affected": _affected_document(walk)})
    else:
        _render_walk_summary(walk, suggest=False)
        _queue_broken(args, walk)
    return 1 if errors or walk.affected else 0


def cmd_doctor_pkg(args):
    """``sysforge doctor pkg`` — package-scoped axes (abi / rust / integrity).

    args attributes:
        packages: list[str]       — positional package names (explicit targets)
        graphics: bool            — target the installed graphics stack
        all: bool                 — target every installed package
        repo: bool                — target every non-foreign package
        abi/rust/integrity: bool  — axis selectors
        shallow: bool             — skip transitive dep closure
        quiet: bool               — suppress clean lines in output
        suggest: bool             — look up candidate packages per soname
        apply: bool               — repair the REBUILD candidates
        no_queue: bool            — leave the repair queue alone
        yes: bool                 — skip the y/N prompt before --apply
        dry_run: bool             — report --apply work without rebuilding
    """
    config = getattr(args, "config", None) or {}
    apply_requested = bool(getattr(args, "apply", False))
    if apply_requested:
        # --apply has nothing to act on without --suggest's classified candidates.
        args.suggest = True

    axis_names = _resolve_pkg_axis_names(args)
    # Resolve broad selectors before deciding there is nothing to do: a
    # `--repo`/`--all` that expands to zero packages is a usage error, not a
    # silent clean run (idempotent — DoctorPkgVerb.pre_check may have run it).
    derived = _derive_pkg_targets(args, config)
    if not (getattr(args, "packages", None) or []) and not derived:
        _log.error(
            "nothing to check: pass PKG, --all, --repo, or --graphics "
            "(e.g. `sysforge doctor pkg mesa`)"
        )
        return 2

    walk = _abi_walk_for(args, config)
    json_docs: list | None = [] if json_out.requested(args) else None
    axis_error_count = _render_pkg_axes(args, config, axis_names, walk, json_docs)

    ran_abi = "abi" in axis_names
    if json_out.requested(args):
        json_out.emit("doctor", {
            "scope": "pkg",
            "axes": json_docs,
            "affected": _affected_document(walk) if ran_abi else [],
        })
    elif ran_abi:
        _render_walk_summary(walk, bool(getattr(args, "suggest", False)))
        if not apply_requested:
            _queue_broken(args, walk)

    # --apply bridge: hand REBUILD candidates to the shared repair. The guard
    # turns a misordered wiring into a loud failure rather than a silent no-op.
    if apply_requested:
        _require_completed_walk(walk)
        # A candidate is found by looking up a soname or a symbol, which a
        # package whose library is simply gone doesn't lead to.
        candidates = [*walk.rebuild_candidates,
                      *sorted(_broken(walk).keys() - set(walk.rebuild_candidates))]
        rc = _apply_rebuilds(args, candidates,
                             walk.install_candidates,
                             walk.rebuildable, walk.installed)
        # When apply runs, its return code dominates so a successful rebuild
        # produces exit 0 even if doctor found issues.
        return rc

    if (ran_abi and walk.affected) or axis_error_count:
        return 1
    return 0


def _apply_rebuilds(
    args, rebuild_candidates: list[str], install_candidates: list[str],
    rebuildable: set[str], installed: dict[str, str],
) -> int:
    """Repair the REBUILD-classified candidates (``repair_core``, 4.2.0-F6).

    Filters to the packages sysforge can rebuild (*rebuildable*: foreign, or
    built by sysforge). Repo candidates outside that
    scope are surfaced as informational (``run: sudo pacman -S ...``) rather
    than invoked. Install candidates (not yet installed) are out of v1.x
    scope — printed as a hint, never run.
    """
    eligible: list[str] = []
    pacman_only: list[str] = []
    for cand in rebuild_candidates:
        bare = cand.split("/", 1)[1] if "/" in cand else cand
        if bare not in installed:
            # Defensive: REBUILD by definition implies installed; skip stragglers.
            continue
        if bare in rebuildable:
            eligible.append(bare)
        else:
            pacman_only.append(bare)

    _log.newline()
    if pacman_only:
        _log.ui(
            "Repo packages with ABI drift (rebuild via pacman or set "
            "[build] repo_mode = \"build_from_source\" in packages.toml):"
        )
        for name in pacman_only:
            _log.ui(f"  → run: {log.cyan(f'sudo pacman -S {name}')}")
    if install_candidates:
        _log.ui(
            "Install candidates skipped; `sysforge doctor pkg --apply` only "
            "rebuilds (not installs) in v1.x:"
        )
        for cand in install_candidates:
            bare = cand.split("/", 1)[1] if "/" in cand else cand
            _log.ui(f"  → run: {log.cyan(f'sysforge build {bare}')}")

    if not eligible:
        _log.ui("No eligible rebuild candidates: nothing to apply.")
        return 0

    dry_run = bool(getattr(args, "dry_run", False))
    skip_prompt = bool(getattr(args, "yes", False))

    _log.ui(f"\n--apply: would rebuild {len(eligible)} package(s):")
    for name in eligible:
        _log.ui(f"  • {name}")

    if dry_run:
        _log.ui("\n(--dry-run: nothing rebuilt)")
        return 0

    if not skip_prompt:
        answer = prompt_choice(
            "Proceed with rebuild? [y/N] ", ["y", "yes"],
            default="", retry_on_invalid=False,
        )
        if answer not in {"y", "yes"}:
            _log.ui("Aborted.")
            return 0

    from sysforge import repair_core
    from sysforge.primitives.paths import resolve_state_dir
    config = getattr(args, "config", None) or {}
    state_dir, _ = resolve_state_dir(getattr(args, "state_dir", None))
    plan = repair_core.plan(eligible, state_dir=state_dir, config=config)
    result = repair_core.run_plan(plan, config=config, state_dir=state_dir, args=args)
    return repair_core.report(plan, result)


def _broken(walk: AbiWalk) -> dict[str, str]:
    """``{pkgname: why}`` for the affected packages sysforge can rebuild that
    the repair's own check calls broken too."""
    from sysforge import repair_core
    names = {n for n, _count, _tag in walk.affected} & walk.rebuildable
    return repair_core.find_broken(names) if names else {}


def _queue_broken(args, walk: AbiWalk) -> None:
    """Name the broken packages sysforge can rebuild, and queue them for the
    next ``update`` or ``repair`` (4.2.0-F2) unless ``--no-queue``."""
    from sysforge.primitives import repair_queue
    from sysforge.primitives.paths import resolve_state_dir
    broken = _broken(walk)
    if not broken:
        return
    queued = False
    if not getattr(args, "no_queue", False):
        state_dir, _ = resolve_state_dir(getattr(args, "state_dir", None), provision=False)
        try:
            repair_queue.add(state_dir, broken)
            queued = True
        except OSError as e:
            _log.info(f"broken packages not queued: {e}")
    _log.ui(f"Repair {', '.join(sorted(broken))}: `{linkage.repair_command(sorted(broken))}`"
            + (" (queued: the next `sysforge update` rebuilds them too)" if queued else ""))


# ---------------------------------------------------------------------------
# Verb wrapper
# ---------------------------------------------------------------------------

from sysforge.primitives.config import load_config as _load_config  # noqa: E402
from sysforge.verbs import ExecResult, PreCheckResult, Verb, VerbGroup  # noqa: E402
from sysforge.primitives import run


def _add_system_axis_flags(p):
    """Register the system-state axis flags on the `doctor system` subparser.

    The bare `doctor` parser takes no options: a bare run is `doctor system`
    with its defaults, and every flag lives on the subcommand (a flag on the
    parent would be dropped when a subcommand is named).
    """
    p.add_argument("--graphics", action="store_true",
        help="Run graphics system-state probes: nvidia-drm modeset, driver "
             "version skew, Wayland explicit-sync protocol, Steam GPU accel, "
             "and session type. Does not select packages: for the graphics "
             "package set use `doctor pkg --graphics`.")
    p.add_argument("--gfxperf", action="store_true",
        help="Advisory graphics-performance sweep (stutter/tearing/frame-drop "
             "contributors: video-decode path, GPU power/clocks, CPU governor, "
             "frame pacing, thermal). Opt-in; never fails. Combine with "
             "--graphics for the full graphics picture.")
    p.add_argument("--hardware", action="store_true",
        help="Run system-state hardware probes: inventory all PCI/USB devices, "
             "flag any present device with no kernel driver bound, and audit the "
             "running kernel's .config for boot-critical / device-driver gaps "
             "(the missing-driver class of bug).")
    p.add_argument("--distro", action="store_true",
        help="Report the running distribution and its support tier, read from "
             "os-release(5): Arch is the primary base, an Arch-derived distro "
             "(ID_LIKE=arch) has its packaging/dependency/makepkg.conf "
             "invariants validated but not the bootstrap/kernel/graphics "
             "checks, and anything else warns. Read-only, no subprocess; on "
             "plain Arch the bare sweep stays silent, this flag always prints "
             "the identity.")
    p.add_argument("--toolchain", action="store_true",
        help="Check that the configured toolchain matches what's installed: when "
             "the configuration asks for an LLVM built from source but stock "
             "repo LLVM is installed, or the installed LLVM was built by the PGO "
             "toolchain build that 5.0.0 removed, report it. Also report installed "
             "programs that no longer load against the system libLLVM (e.g. "
             "after building it with fewer LLVM targets).")
    p.add_argument("--rust", action="store_true",
        help="Report which Rust toolchain a build will actually use: the "
             "effective cargo/rustc owner (rustup channel or distro `rust` "
             "package) and a WARN if the active rustup default is non-stable "
             "(nightly/beta/pinned). Advisory, read-only; never fails, never "
             "rewrites a pin. Opt-in. For per-package rust-toolchain.toml pins "
             "use `doctor pkg PKG --rust`.")
    p.add_argument("--cache", action="store_true",
        help="Check compile-cache readiness *before* a build relies on it: "
             "whether ccache/sccache are installed, their cache dir is writable, "
             "and a non-zero size cap is set. Absence is informational, not a "
             "failure. Distinct from build verbs' --cache-report, which measures "
             "per-package hit rates *after* a build.")
    p.add_argument("--pacman", action="store_true",
        help="Check local package-database integrity (read-only, never syncs): "
             "`pacman -Dk` dependency consistency, a stale db.lck, unmerged "
             ".pacnew/.pacsave config files under /etc, and orphan packages.")
    p.add_argument("--state", action="store_true",
        help="Check sysforge's own state integrity: recorded build failures, an "
             "interrupted stage sentinel from a prior run, and build_state drift "
             "vs the live pacman database. Read-only (does not recover).")
    # dest: args.config holds the loaded config (4.0.0-B2).
    p.add_argument("--config", action="store_true", dest="config_axis",
        help="Check the live config files for settings sysforge retired or does "
             "not know (the same report as `sysforge config check`).")
    p.add_argument("--boot", action="store_true",
        help="Check running-system boot readiness (reusing the kernel stage's "
             "safety primitives): per-kernel boot artifacts (vmlinuz + initramfs "
             "+ boot entry), a recovery fallback kernel, /boot space, and DKMS "
             "modules for the running kernel.")
    p.add_argument("--restart", action="store_true",
        help="Check whether upgraded packages have actually taken effect: scans "
             "running processes for files replaced on disk (a `(deleted)` "
             "mapping) and reports whether the fix is a unit restart, a "
             "re-login, or a reboot. Read-only; never escalates, so coverage of "
             "other users' processes is reported as incomplete rather than "
             "prompting.")
    p.add_argument("--storage", action="store_true",
        help="Check storage/filesystem health: free space on the build dir "
             "(warns under [doctor] disk_low_gb) and /etc/fstab integrity "
             "(entries whose UUID/label/device no longer resolves). Read-only; "
             "never mounts.")
    p.add_argument("--services", action="store_true",
        help="Check live service/driver runtime health: failed systemd units "
             "(`systemctl --failed`), firmware a driver requested but could "
             "not load this boot, and error-priority journal lines this boot.")
    p.add_argument("--audio", action="store_true",
        help="Check live PipeWire/WirePlumber sound-stack health: failed audio "
             "user services (`systemctl --user --failed`) and a vanished output "
             "sink (only the dummy auto_null device present). User-scoped, so it "
             "degrades to clean under sudo.")
    p.add_argument("--network", action="store_true",
        help="Check network/connectivity configuration: no default route, "
             "connection-manager ownership conflicts (more than one of "
             "NetworkManager/systemd-networkd/dhcpcd/… enabled), and a DNS "
             "provisioner conflict (systemd-resolved active but "
             "/etc/resolv.conf is a static override). Read-only; no live "
             "network calls.")
    p.add_argument("--integrity", action="store_true",
        help="Verify package-owned files against alpm's recorded mtree via "
             "`pacman -Qkk`: files an admin or a misbehaving install script "
             "altered or removed outside a pacman transaction. Opt-in (excluded "
             "from the bare/full sweep because a whole-system scan re-hashes "
             "every packaged file); scope it with `doctor pkg PKG --integrity`. "
             "Read-only; never restores.")
    p.add_argument("--findings-only", action="store_true", dest="findings_only",
        help="Suppress clean lines; print only findings.")
    _add_json_flag(p)


def _add_json_flag(p) -> None:
    """``--json`` on every doctor entry point (3.4.0-F7)."""
    p.add_argument("--json", action="store_true", dest="json",
        help="Print one JSON document (schema 1) on stdout instead of the "
             "report: each axis's findings and the checks it ran and skipped. "
             "Everything else goes to stderr; the exit code is unchanged.")


class DoctorSystemVerb(Verb):
    """``doctor system`` — system-state axes. Read-only; no sentinel.

    Bare ``sysforge doctor`` dispatches here as well, so this verb owns the
    everyday full-sweep entry point (2.6.1-F1).
    """

    name = "doctor system"
    wants_run_log = True
    requires_sentinel = False

    @classmethod
    def run_log_name(cls) -> str | None:
        return "doctor"  # shared with `doctor pkg`

    @classmethod
    def add_parser(cls, sub):
        p = sub.add_parser("system",
            help="System-state axes: toolchain, cache, hardware, graphics, pacman, "
                 "state, config, boot, restart, storage, services, audio, network, distro. "
                 "With no axis flag, runs all 14 non-opt-in axes.")
        _add_system_axis_flags(p)
        p.set_defaults(verb_cls=cls, packages=[])
        return p

    def pre_check(self, args) -> PreCheckResult:
        # cmd_doctor_system reads args.config; the cli.py wrapper used to set it.
        if getattr(args, "config", None) is None:
            args.config = _load_config() or {}
        return PreCheckResult()

    def execute(self, args, pre: PreCheckResult) -> ExecResult:
        return ExecResult(exit_code=cmd_doctor_system(args) or 0)


class DoctorPkgVerb(Verb):
    """``doctor pkg`` — package-scoped axes (abi / rust / integrity).

    Changes no package by default: it prints findings and queues the broken
    packages. ``--apply`` repairs them (``repair_core``), so that run takes the
    sentinel and the build throttle, like ``repair``.
    """

    name = "doctor pkg"
    wants_run_log = True
    requires_sentinel = False

    @classmethod
    def run_log_name(cls) -> str | None:
        return "doctor"  # shared with `doctor system`

    @classmethod
    def add_parser(cls, sub):
        p = sub.add_parser("pkg",
            help="Package-scoped axes over one or more targets: --abi (depends + "
                 "ABI linkage), --rust (rust-toolchain.toml pins), --integrity "
                 "(pacman -Qkk). With no axis flag, runs all three.")
        p.add_argument("packages", nargs="*", metavar="PKG",
            help="Installed package names to check.")
        p.add_argument("--abi", action="store_true",
            help="Walk each target's depends and ABI linkage: unsatisfied "
                 "dependencies and unresolved sonames, over the transitive "
                 "dependency closure unless --shallow.")
        p.add_argument("--rust", action="store_true",
            help="Report each target's rust-toolchain.toml pin and whether that "
                 "toolchain is installed (uninstalled = mid-build network fetch). "
                 "A named target with no PKGBUILD or no pin is reported as such.")
        p.add_argument("--integrity", action="store_true",
            help="Verify each target's package-owned files against alpm's recorded "
                 "mtree via `pacman -Qkk`. Read-only; never restores.")
        p.add_argument("--all", action="store_true", dest="all",
            help="Target every installed package, foreign and non-foreign "
                 "(pacman -Q). Suppresses the opt-in axes: runs --abi only unless "
                 "you name another axis explicitly.")
        p.add_argument("--repo", action="store_true", dest="repo",
            help="Target every non-foreign (native repo) package. Narrower than "
                 "--all; suppresses the opt-in axes the same way.")
        p.add_argument("--graphics", action="store_true",
            help="Target the installed graphics stack: every package with a "
                 "graphics role (compositor, Wayland/XWayland, OpenGL/EGL, Vulkan, "
                 "VA-API/VDPAU, kernel driver), found from the files it installs. "
                 "See `sysforge graphics list`. A peer of --all / --repo. For "
                 "graphics system-state probes use `doctor system --graphics`.")
        p.add_argument("--shallow", action="store_true",
            help="Do not recurse into transitive dependencies of each target.")
        p.add_argument("--deep", action="store_true",
            help="Also check programs for symbols their libraries dropped, and "
                 "packages for a missing interpreter, a Python, Perl or kernel "
                 "version that is gone, and a CPU level this machine lacks. With "
                 "--all it takes a minute or more.")
        p.add_argument("--findings-only", action="store_true", dest="findings_only",
            help="Suppress clean lines; print only packages with issues.")
        p.add_argument("--suggest", "-s", action="store_true",
            help="For each unsatisfied soname, look up candidate packages "
                 "via `pacman -Fq`. Findings split into 'install candidates' "
                 "(missing from disk: install the package), 'rebuild "
                 "candidates' (installed; rebuild against the current system), "
                 "and 'ABI-drift candidates' (present but one of their "
                 "versioned symbols no longer resolves: rebuild or upgrade, "
                 "not reinstall). Requires a synced files db (`sudo pacman -Fy`).")
        p.add_argument("--apply", action="store_true",
            help="Rebuild the rebuild candidates from --suggest, as `sysforge "
                 "repair` does, and check them again. Implies --suggest. "
                 "Install candidates are printed but not installed.")
        p.add_argument("--no-queue", action="store_true", dest="no_queue",
            help="Don't queue the broken packages found for the next `sysforge "
                 "update`. --json never queues them.")
        p.add_argument("--yes", action="store_true", dest="yes",
            help="Skip the y/N prompt before --apply rebuilds.")
        p.add_argument("--dry-run", action="store_true", dest="dry_run",
            help="Report what --apply would rebuild without invoking the build.")
        _add_json_flag(p)
        p.set_defaults(verb_cls=cls)
        return p

    def pre_check(self, args) -> PreCheckResult:
        if json_out.requested(args) and getattr(args, "apply", False):
            return PreCheckResult(blocker=(
                "--json is a read-only report; it cannot be combined with "
                "--apply, which rebuilds packages"), exit_code=2)
        if getattr(args, "apply", False) and not getattr(args, "dry_run", False):
            self.requires_sentinel = self.throttle_process = True
        if getattr(args, "config", None) is None:
            args.config = _load_config() or {}
        # Split targets by provenance so the rust axis can collapse
        # broad-selector targets into one survey finding (2.6.1-F1).
        _derive_pkg_targets(args, args.config)
        return PreCheckResult()

    def execute(self, args, pre: PreCheckResult) -> ExecResult:
        return ExecResult(exit_code=cmd_doctor_pkg(args) or 0)


#: `sysforge doctor`: system / pkg. Bare `doctor` is `doctor system` (2.6.1-F1);
#: `packages=[]` keeps the shared target helpers happy at system scope.
DOCTOR_GROUP = VerbGroup(
    name="doctor",
    help="Diagnose system health (`doctor system`) or package health "
         "(`doctor pkg`). Bare `doctor` runs the full system sweep.",
    dest="doctor_cmd",
    members=(DoctorSystemVerb, DoctorPkgVerb),
    default=DoctorSystemVerb,
    defaults={"packages": [], "findings_only": False, "json": False},
)

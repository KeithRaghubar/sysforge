# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""
build_core.py — the shared source-build pipeline behind ``build`` and ``update``.

``sysforge build`` and ``sysforge update`` historically carried two separate
dependency-handling + build loops, which drifted: ``build`` left the profile's
``-s``/``-i`` makepkg flags in place (so makepkg ran ``pacman -S`` on deps,
breaking on AUR-only packages) and never pre-installed repo makedeps. This
module is the single entry point both verbs route through, so ``build`` is a
strict subset of ``update``:

    update  → prepare_deps → build loop → install_built   (build_and_install)
              + version check, source-sync scheduling, pacman -Syu, summaries
    build   → prepare_deps → build loop → install_built   (build_and_install)
              + --cleansrc, LLVM preflight

The dependency-prep, per-package makepkg invocation (with ``BATCH_STRIP_FLAGS``
so makepkg never resolves deps itself), and deferred bulk install all live here.
``update`` keeps everything that is genuinely update-specific (the
``--install-only`` artifact scan, toolchain pre-flight, ``pacman -Syu``, and the
result summary) around these calls.

Public API:
    BuildTarget, BuildOutcome
    prepare_deps(pkgbuild_paths, config, ...)
    build_and_install(targets, ...) -> BuildOutcome
    install_built(built_pkg_files, *, always_install=frozenset(), interactive=False)
        -> tuple[list[Path], dict[Path, str]]   # (installed, {not-installed: reason})
    not_installed_by_pkgbase(refused, pkgbase_of) -> dict[str, str]
    _find_existing_artifacts(...)        # also consumed by update's install_only scan
    _record_build_failure(state_dir, target, exc)
"""
import contextlib
import contextvars
import functools
import os
import time
from dataclasses import dataclass, field
from pathlib import Path

from sysforge import log
from sysforge.primitives import build_sandbox
from sysforge.primitives import interrupt
from sysforge.primitives import prepared_repairs
from sysforge.primitives import sudo_session
from sysforge.primitives.build_state import BuildState
from sysforge.primitives.linkage import rebuild_command
from sysforge.primitives.timing import PhaseRecord, PhaseTimer
from sysforge.primitives.makepkg_artifacts import find_artifacts
from sysforge.primitives.pacman import (
    BATCH_STRIP_FLAGS,
    BATCH_EXTRA_FLAGS,
    snapshot_pkg_dir,
    batch_install_pkgs,
    filter_pkgs_to_installed,
    collect_builddeps,
    filter_missing_deps,
    batch_install_makedeps,
    get_all_installed_packages,
    get_all_package_fields,
    get_pkgdest,
    read_pkgname_from_file,
)
from sysforge.primitives.aur import repo_packages
from sysforge.primitives.already_built import resolve_already_built
# Module-top (not lazy) so tests can monkeypatch
# ``sysforge.build_core.review_target`` to drive gate decisions.
from sysforge.primitives.pkgbuild_review import (
    DECISION_ABORT,
    DECISION_ACCEPT,
    DECISION_REFUSED,
    DECISION_SKIP,
    MODE_ACCEPT,
    MODE_OFF,
    MODE_PROMPT,
    change_summary,
    head_commit,
    review_deps,
    review_target,
)
from sysforge.ui import progress as _ui_progress

_log = log.get_logger("BUILD")


# ---------------------------------------------------------------------------
# Lightweight target + outcome structs
# ---------------------------------------------------------------------------

@dataclass
class BuildTarget:
    """A single package to source-build.

    ``update._UpdateResult`` already exposes all of these attributes, so it can
    be passed to :func:`build_and_install` directly (duck-typed); ``BuildVerb``
    constructs ``BuildTarget`` from a parsed PKGBUILD.
    """
    pkgbase: str
    pkgnames: list[str]
    pkgbuild_path: Path
    source: str | None = None
    pkgbuild_ver: str | None = None
    installed_ver: str | None = None
    # 3.0.0-B9: pass makepkg ``-f`` for *this* target alone. Set by update's
    # drift promotion and by ``build --rebuild`` — both rebuild at an unchanged
    # pkgver, where the matching artifact is still in PKGDEST and makepkg would
    # otherwise exit 13 and skip the build. Batch-wide flags stay batch-wide.
    force_rebuild: bool = False
    # The stage owning this package (kernel/toolchain), so a rebuild through
    # ``update --include-stage-owned`` builds and records as that stage does
    # rather than drifting on every axis (3.5.0-B63).
    owner_stage: str | None = None
    # False: a repair of a package another tool maintains (4.2.0-F6). Built with
    # the plain makepkg.conf flags and recorded nowhere, its failure included.
    adopt: bool = True


@dataclass
class BuildOutcome:
    built_pkgs: list[str] = field(default_factory=list)
    failed_pkgs: list[str] = field(default_factory=list)
    pgo_skipped_pkgs: list[str] = field(default_factory=list)
    built_pkg_files: list[Path] = field(default_factory=list)
    install_failed: bool = False
    # 3.2.0-B32: pkgbase -> why pacman did not install its artifact(s). Such a
    # pkgbase stays in ``built_pkgs`` (it did build); reporters subtract it.
    not_installed: dict[str, str] = field(default_factory=dict)
    # PKGBUILD review gate results: packages the user dropped at the prompt,
    # and whether the whole run was aborted there (nothing built/installed).
    review_skipped: list[str] = field(default_factory=list)
    aborted: bool = False
    # 3.0.0-F3: pkgbase -> why it was refused at the review gate (an untrusted
    # change with no terminal to review it, or a refused dependency), and the
    # packages accepted unreviewed under [build] review = "accept".
    review_refused: dict[str, str] = field(default_factory=dict)
    review_accepted: list[str] = field(default_factory=list)
    # Wall-clock phase durations (dep prep / per-package builds / install) —
    # aliases the PhaseTimer's records list, so callers without their own
    # timer can still render a report from the outcome.
    phase_records: list[PhaseRecord] = field(default_factory=list)
    # F38: repo + AUR dependency pkgnames installed as a build prerequisite
    # by prepare_deps, surfaced in the end-of-run summary as their own category.
    installed_deps: list[str] = field(default_factory=list)
    # 3.2.0-F15: payload-layout findings from this run's builds, for the
    # end-of-run summary (the mid-run warning is -v only).
    layout_findings: list[str] = field(default_factory=list)
    # 4.0.1-B13: pkgbase -> the failed AUR dependency it needs. These targets
    # were never started; they are in ``failed_pkgs`` too.
    dep_failed: dict[str, str] = field(default_factory=dict)


def merge_outcomes(first: BuildOutcome, second: BuildOutcome) -> BuildOutcome:
    """One outcome for two sequential :func:`build_and_install` passes (3.1.0-B12).

    Lists concatenate in pass order, ``not_installed`` merges, flags OR.
    ``phase_records`` is taken from *first*: both passes share the caller's
    timer, so the two lists are the same records and must not be doubled.
    """
    return BuildOutcome(
        built_pkgs=first.built_pkgs + second.built_pkgs,
        failed_pkgs=first.failed_pkgs + second.failed_pkgs,
        pgo_skipped_pkgs=first.pgo_skipped_pkgs + second.pgo_skipped_pkgs,
        built_pkg_files=first.built_pkg_files + second.built_pkg_files,
        install_failed=first.install_failed or second.install_failed,
        not_installed={**first.not_installed, **second.not_installed},
        review_skipped=first.review_skipped + second.review_skipped,
        aborted=first.aborted or second.aborted,
        review_refused={**first.review_refused, **second.review_refused},
        review_accepted=first.review_accepted + second.review_accepted,
        phase_records=first.phase_records,
        installed_deps=first.installed_deps + second.installed_deps,
        layout_findings=first.layout_findings + second.layout_findings,
        dep_failed={**first.dep_failed, **second.dep_failed},
    )


def target_from_pkgbuild(pkgbuild_path) -> BuildTarget:
    """Build a :class:`BuildTarget` from a PKGBUILD path.

    Derives ``pkgbase``/``pkgnames`` with the same static parse the build
    worker uses (``makepkg_wrapper`` records build state the same way), so a
    split package yields every ``pkgname``. ``source`` is left ``None`` — the
    ``build`` verb has no version-check classification, and ``BuildState.record``
    keeps the prior provenance sticky when a caller passes ``None``.
    """
    from sysforge.primitives.pkgbuild_meta import parse_pkgbuild

    globals_ = parse_pkgbuild(pkgbuild_path).get("globals", {})
    pkgnames = globals_.get("pkgname", [])
    if isinstance(pkgnames, str):
        pkgnames = [pkgnames]
    pkgbase = globals_.get("pkgbase") or (pkgnames[0] if pkgnames else "unknown")
    return BuildTarget(
        pkgbase=pkgbase,
        pkgnames=list(pkgnames),
        pkgbuild_path=Path(pkgbuild_path),
    )


# ---------------------------------------------------------------------------
# Built-artifact discovery + failure recording
# (moved from update.py — both modules and the install_only scan use them)
# ---------------------------------------------------------------------------

def _find_existing_artifacts(
    search_dir: Path,
    pkgnames: list[str],
    pkgbuild_ver: str | None,
    installed_ver: str | None = None,
) -> list[Path]:
    """Locate already-built .pkg.tar artifacts matching pkgnames.

    Thin delegate: the matcher itself lives in ``primitives.makepkg_artifacts``
    (3.1.0-F9), because the build sandbox's dependency injection needs the same
    selection logic and ``primitives/`` cannot import from ``build_core``. Kept
    as a name here because ``update``'s install-only scan imports it.
    """
    return find_artifacts(
        search_dir, pkgnames,
        pkgbuild_ver=pkgbuild_ver, installed_ver=installed_ver,
    )


def _record_build_failure(state_dir, target, exc) -> None:
    """Persist a build failure to build_state.toml's ``[failures]`` table.

    Opens a fresh BuildState so loop-time success writes (recorded by the
    build worker on disk) aren't clobbered. Pulls the diagnosis signature/fix
    from the exception's ``.diagnosis`` (attached by makepkg_wrapper) when
    present. Best-effort: recording must never turn a build failure into a
    crash. The entry is auto-cleared on the next successful build of the same
    pkgbase (see BuildState.record). A target sysforge doesn't adopt leaves no
    record: ``build --failed`` would retry it as a sysforge build.
    """
    if not getattr(target, "adopt", True):
        return
    try:
        diagnosis = getattr(exc, "diagnosis", None) or []
        first = diagnosis[0] if diagnosis else None
        bs_fail = BuildState(_state_dir_path(state_dir))
        bs_fail.record_failure(
            target.pkgbase,
            error=str(exc),
            pkgver=getattr(target, "pkgbuild_ver", None),
            signature=getattr(first, "signature", None),
            fix_cmd=getattr(first, "fix_cmd", None),
        )
        bs_fail.save()
    except Exception as e:  # pragma: no cover - defensive
        _log.warn(f"Failed to record build failure for {target.pkgbase!r}: {e}")


def _record_review_refusal(state_dir, pkgbase: str, why: str) -> None:
    """Persist a review-gate refusal as a ``kind = "review"`` failure (3.5.0-F23).

    Without this an unattended run's refusals lived only in its summary, so
    nothing could retry them afterwards. Same shape and posture as
    :func:`_record_build_failure`: a fresh BuildState, best-effort, cleared by
    the next successful build of the pkgbase.
    """
    try:
        bs_fail = BuildState(_state_dir_path(state_dir))
        bs_fail.record_failure(pkgbase, error=f"refused at review: {why}", kind="review")
        bs_fail.save()
    except Exception as e:  # pragma: no cover - defensive
        _log.warn(f"Failed to record review refusal for {pkgbase!r}: {e}")


# ---------------------------------------------------------------------------
# Dependency preparation
# ---------------------------------------------------------------------------

def install_missing_repo_deps(pkgbuild_paths, *, exclude=frozenset(),
                              installed_deps_out: list | None = None) -> None:
    """Install every missing *repo* build dependency in one ``pacman -S``.

    The one home for what makepkg's ``--syncdeps`` would otherwise do from
    inside the build (3.4.0-F1): collects ``depends`` + ``makedepends`` +
    ``checkdepends``, keeps only names a sync repo carries (an AUR name would
    abort the whole transaction), drops ``exclude`` (the packages about to be
    built — sysforge never installs the stock copy of what it is building),
    and installs through the privilege seam, so a sudo prompt is sysforge's
    own (bar hidden, clock paused) instead of arriving inside build output.
    Best-effort: a failure warns and lets the build surface the real error.
    """
    if not pkgbuild_paths:
        return
    build_deps = collect_builddeps(pkgbuild_paths)
    missing_deps = [d for d in filter_missing_deps(build_deps) if d not in exclude]
    repo_missing = sorted(repo_packages(missing_deps)) if missing_deps else []
    if not repo_missing:
        return
    try:
        batch_install_makedeps(repo_missing)
        if installed_deps_out is not None:
            installed_deps_out.extend(repo_missing)
    except RuntimeError as e:
        _log.error(str(e))
        _log.warn("makedep pre-install failed: some builds may fail")


def _requirer_closure(deps, seeds: set[str]) -> set[str]:
    """``seeds`` plus every name that transitively requires one of them,
    walking ``ResolvedDep.required_by`` upward to the targets at the top."""
    by_name = {d.name: d for d in deps}
    affected = set(seeds)
    frontier = list(seeds)
    while frontier:
        dep = by_name.get(frontier.pop())
        for parent in (getattr(dep, "required_by", None) or []) if dep else []:
            if parent not in affected:
                affected.add(parent)
                frontier.append(parent)
    return affected


def _dep_failure_reasons(deps, err) -> dict[str, str]:
    """Every name a failed dependency build leaves unbuildable, and why.

    ``deps`` is the whole resolved list: a batch member that is itself missing
    still links the targets above it to the dependency below.
    """
    bad = ", ".join(err.failed)
    reasons = {}
    for name in err.unreached:
        for hit in _requirer_closure(deps, {name}):
            reasons.setdefault(hit, f"needs {name}, not built because {bad} failed to build")
    # Last, so a name needing both is given the direct cause.
    reasons.update({name: f"needs {bad}, which failed to build"
                    for name in _requirer_closure(deps, set(err.failed))})
    return reasons


def _review_aur_deps(aur_deps, *, review, review_trusted, state_dir,
                     refused_out=None, accepted_out=None):
    """The dependency review gate: the deps still to build, or ``None`` when
    the user aborted.

    Batched, all-or-nothing (no per-dep skip: dropping a dep breaks its
    dependent). Mirrors the target gate's modes, including saving the baseline
    on accept (3.5.0-B8). A dep carries no pkgbase; its clone dir is named for
    it. A refusal drops the changed deps and everything that needs them,
    named in ``refused_out``.
    """
    buildable = [
        (d, d.pkgbuild_path.parent) for d in aur_deps
        if d.source == "aur" and getattr(d, "pkgbuild_path", None) is not None
    ] if review in (MODE_PROMPT, MODE_ACCEPT) else []
    if not buildable:
        return aur_deps
    if state_dir is None:
        from sysforge.primitives.paths import resolve_state_dir
        state_dir, _ = resolve_state_dir(None)
    bs_deps = BuildState(state_dir)
    changed: list[str] = []
    dep_trusted = "aur" in review_trusted
    decision = review_deps(
        [(d.name, src, bs_deps.reviewed_commit(src.name, [d.name])) for d, src in buildable],
        mode=review, trusted=dep_trusted, changed_out=changed,
    )
    if decision == DECISION_ABORT:
        return None
    if decision == DECISION_REFUSED:
        affected = _requirer_closure(aur_deps, set(changed))
        if refused_out is not None:
            reason = f"needs {', '.join(sorted(changed))}, whose source changed"
            refused_out.update({name: reason for name in affected})
        return [d for d in aur_deps if d.name not in affected]
    if decision == DECISION_ACCEPT:
        _save_review_baseline(bs_deps, [(src.name, src) for _, src in buildable])
        if review == MODE_ACCEPT and not dep_trusted and accepted_out is not None:
            accepted_out.extend(changed)
    return aur_deps


def prepare_deps(
    pkgbuild_paths: list[Path],
    config: dict,
    *,
    building_names: "frozenset[str] | set[str]" = frozenset(),
    profile_conf: str | None = None,
    cc: str | None = None,
    cxx: str | None = None,
    ld: str | None = None,
    state_dir: Path | None = None,
    review: str = "off",
    review_trusted: "frozenset[str]" = frozenset(),
    interactive: bool = False,
    installed_deps_out: list[str] | None = None,
    refused_out: dict[str, str] | None = None,
    accepted_out: list[str] | None = None,
    dep_failed_out: dict[str, str] | None = None,
    adopt: bool = True,
) -> bool:
    """Pre-install missing repo makedeps, then resolve + build AUR/local deps.

    Returns ``True`` to proceed, ``False`` when the user aborted the run at the
    dependency review gate (the caller treats this like a target-gate abort:
    clean return, nothing built or installed by the build loop). A refusal
    (3.0.0-F3) drops the changed dependencies and reports every name that needs
    them in ``refused_out``; the run continues.

    This is what frees the per-package makepkg invocation from having to sync
    deps itself (``-s`` is stripped below): every repo makedep is installed in
    one ``pacman -S`` transaction, and every AUR/local dependency is built and
    installed via :func:`build_resolved_deps`. ``building_names`` are the
    pkgbases we are about to build ourselves — excluded so we never try to
    resolve a target as its own dependency.

    The repo arm installs **only** packages that exist in a sync repo. AUR-only
    makedeps are filtered out here (``repo_packages``) and left to the AUR arm:
    mixing an AUR name into the ``pacman -S`` transaction makes pacman abort the
    whole transaction with "target not found", installing none of the repo
    makedeps either (the proton-cachyos exit-8 regression).

    A dependency that fails to build stops the AUR arm, and every name that
    needs it, or one after it, is reported in ``dep_failed_out`` (4.0.1-B13).
    Other failures (the repo transaction, dependency resolution) warn and let
    the build proceed: a genuinely missing dep surfaces as a per-package build
    failure with a diagnosis, rather than aborting the whole batch up front.
    """
    # It reaches build_resolved_deps' "AUR dep" tracker (3.3.0-F2).
    _ui_progress.require_no_tracker("prepare_deps")
    if not pkgbuild_paths:
        return True

    # Repo build deps — one sudo transaction. This collects depends +
    # makedepends + checkdepends, not just makedepends: the per-package makepkg
    # call below runs with -s stripped, and makepkg checks runtime ``depends``
    # before building too, so a missing repo runtime dep would abort the build
    # (exit 8). Restrict to sync-repo packages so AUR deps don't poison the
    # pacman -S transaction (they're built by the AUR arm below).
    install_missing_repo_deps(pkgbuild_paths, installed_deps_out=installed_deps_out)

    # AUR/local deps — resolve transitively, build in topo order.
    from sysforge.build.aur_deps import DepBuildError, build_resolved_deps
    from sysforge.primitives.aur_resolve import resolve_aur_deps_batch
    try:
        all_deps = resolve_aur_deps_batch(pkgbuild_paths, config, fetch=True)
        aur_deps = [d for d in all_deps if d.name not in building_names]
        from sysforge.primitives.net_policy import get_policy
        if not get_policy().aur_enabled:
            for d in aur_deps:
                if d.source == "unknown":
                    _log.warn(f"{d.name} is not in the repos, and AUR lookups are "
                              "off ([aur] enabled = false)")
        # Not only a warning: makepkg's "missing dependencies" would be all the
        # user sees of it (4.2.0-B27).
        for d in aur_deps:
            if d.aur_error:
                _log.error(f"dependency {d.name} is not in the repos, and {d.aur_error}")
        kept_deps = _review_aur_deps(
            aur_deps, review=review, review_trusted=review_trusted, state_dir=state_dir,
            refused_out=refused_out, accepted_out=accepted_out)
        if kept_deps is None:
            return False
        aur_deps = kept_deps
        if aur_deps:
            try:
                built_dep_names = build_resolved_deps(
                    aur_deps,
                    profile_conf=profile_conf,
                    cc_override=cc,
                    cxx_override=cxx,
                    ld_override=ld,
                    state_dir=state_dir,
                    interactive=interactive,
                    adopt=adopt,
                )
            except DepBuildError as e:
                _log.error(f"AUR dependency {', '.join(e.failed)} failed to build: {e}")
                built_dep_names = e.built
                if dep_failed_out is not None:
                    dep_failed_out.update(_dep_failure_reasons(all_deps, e))
            if installed_deps_out is not None:
                installed_deps_out.extend(built_dep_names)
    except RuntimeError as e:
        _log.error(f"AUR dep resolution failed: {e}")
        _log.warn("AUR dep resolution failed: some builds may fail")
    return True


def _save_review_baseline(bs: BuildState, accepted: list[tuple[str, Path]]) -> None:
    """Save each accepted clone's HEAD as its review baseline (3.5.0-B8).

    Runs at accept time, before anything builds, so a failed build never
    re-presents a diff the user already accepted. ``bs`` was loaded by the
    gate just before; nothing else writes build_state while it prompts.
    Best-effort: a state write error never blocks the build.
    """
    try:
        changed = False
        for pkgbase, pkgbuild_dir in accepted:
            head = head_commit(pkgbuild_dir)
            if head is not None:
                bs.set_reviewed(pkgbase, head)
                changed = True
        if changed:
            bs.save()
    except Exception as e:  # noqa: BLE001 — bookkeeping only; never fail a build
        _log.warn(f"review baseline not saved: {e}")


# ---------------------------------------------------------------------------
# Install
# ---------------------------------------------------------------------------

def _forget_uninstalled(state_dir: Path, names: list, installed: set) -> None:
    """Drop build_state records for built-but-not-installed split members.

    Best-effort: a state read/write error never fails the install.
    """
    stale = sorted({n for n in names if n and n not in installed})
    if not stale:
        return
    try:
        bs = BuildState(state_dir)
        forgotten = [n for n in stale if bs.delete(n)]
        if forgotten:
            bs.save()
            _log.info(
                "Not tracking uninstalled split sub-package(s): "
                + ", ".join(forgotten)
            )
    except Exception as e:  # noqa: BLE001 — bookkeeping only; never fail the install
        _log.info(f"build_state cleanup of dropped sub-packages skipped: {e}")


# Reason recorded for an artifact pacman refused without naming a culprit
# (dependency, signature or DB-lock failures) — pacman's own error lines
# precede it in the run log.
INSTALL_REFUSED_REASON = "pacman -U refused the transaction (see its error above)"


def _state_dir_path(state_dir: Path | None) -> Path:
    """The caller's state dir, else the resolved default — the same fallback
    makepkg_wrapper applies when it records the build."""
    if state_dir is not None:
        return Path(state_dir)
    from sysforge.primitives.paths import resolve_state_dir
    return resolve_state_dir(None)[0]


def _restore_reverted_state(state_dir: Path | None, files: list[Path]) -> None:
    """Put back the build record of each installed artifact a refused install
    had reverted (3.3.0-B2).

    A rerun reuses an "already built" artifact without recording it, so once
    pacman installs that artifact this is the only place its record returns.
    A no-op for a fresh build, whose record was never reverted. A member of a
    split package installed later than its siblings takes their record, since
    its own was dropped when it wasn't installed (4.2.0-B15). Best-effort, like
    :func:`_revert_uninstalled_state`.
    """
    if not files:
        return
    try:
        bs = BuildState(_state_dir_path(state_dir))
        restored = [pn for f in files if (pn := bs.restore_reverted(f.name))]
        if undescribed := [f for f in files if not bs.describes(f.name)]:
            bases = get_all_package_fields("%BASE%")
            for f in undescribed:
                base = bases.get(read_pkgname_from_file(f) or "", {}).get("%BASE%")
                if base and (pn := bs.copy_sibling_record(f.name, base[0])):
                    restored.append(pn)
        if restored:
            bs.save()
            _log.info(
                "build_state restored to the installed build for: "
                + ", ".join(sorted(restored))
            )
    except Exception as e:  # noqa: BLE001 — bookkeeping only; never fail an install
        _log.info(f"build_state restore skipped: {e}")


def _snapshot_state(state_dir: Path | None, pkgnames) -> dict | None:
    """``{pkgname: entry-or-None}`` from build_state, for :func:`_revert_uninstalled_state`.

    ``None`` when the state cannot be read — then nothing is reverted, which
    is the pre-B34 behaviour, never worse.
    """
    try:
        bs = BuildState(_state_dir_path(state_dir))
        return {
            pn: (dict(e) if (e := bs.get(pn)) is not None else None)
            for pn in pkgnames
        }
    except Exception as e:  # noqa: BLE001 — bookkeeping only; never fail a build
        _log.info(f"build_state snapshot skipped: {e}")
        return None


def _revert_uninstalled_state(
    state_dir: Path | None, files: list[Path], prior: dict | None,
) -> None:
    """Point build_state back at what is installed for refused artifacts.

    3.2.0-B34: ``makepkg_wrapper`` records the new version and flags as soon
    as the build succeeds; when pacman then refuses the artifact, that entry
    described a package that never reached the system. Best-effort, like
    :func:`_forget_uninstalled`.
    """
    if not prior:
        return
    try:
        bs = BuildState(_state_dir_path(state_dir))
        reverted = []
        for path in files:
            pn = read_pkgname_from_file(path)
            if pn is not None and pn in prior:
                bs.revert_record(pn, prior[pn], artifact=path.name)
                reverted.append(pn)
        if reverted:
            bs.save()
            _log.info(
                "build_state left at the installed version for: "
                + ", ".join(sorted(reverted))
            )
    except Exception as e:  # noqa: BLE001 — bookkeeping only; never fail the install
        _log.info(f"build_state revert of uninstalled packages skipped: {e}")


def not_installed_by_pkgbase(
    refused: dict[Path, str], pkgbase_of: dict[Path, str],
) -> dict[str, str]:
    """Fold :func:`install_built`'s per-file reasons into ``{pkgbase: reason}``
    for the summaries; a split pkgbase's distinct reasons are joined."""
    out: dict[str, str] = {}
    for path, reason in refused.items():
        base = pkgbase_of.get(path, path.name)
        reasons = out[base].split("; ") if base in out else []
        if reason not in reasons:
            out[base] = "; ".join(reasons + [reason])
    return out


def install_built(
    built_pkg_files: list[Path],
    *,
    always_install: "frozenset[str] | set[str]" = frozenset(),
    interactive: bool = False,
    allow_break_deps: "frozenset[str] | set[str]" = frozenset(),
    state_dir: Path | None = None,
) -> tuple[list[Path], dict[Path, str]]:
    """Dedupe, filter to the install keep-set, and bulk ``pacman -U``.

    Returns ``(installed_files, not_installed)`` — ``not_installed`` maps each
    artifact pacman did not install to a one-line reason; empty on success.
    The currently-installed set is
    re-fetched here because makedep + AUR-dep pre-install may have expanded it
    since the caller last looked. Split-pkgbase safety: makepkg emits one
    .pkg.tar per pkgname in the PKGBUILD, but we only install the sub-packages
    the user already has on the system **plus** ``always_install`` — the
    pkgnames the user explicitly asked to build. Without the latter a fresh
    ``sysforge build <new-pkg>`` would build the artifact and then drop it
    (its pkgname isn't installed yet), so the package never gets installed.

    ``allow_break_deps`` is forwarded verbatim to
    :func:`~sysforge.primitives.pacman.batch_install_pkgs` — see its docstring
    for the intra-batch exact-pin deadlock it licenses (3.1.0-B14).

    With ``state_dir``, a dropped sub-package that is not installed also loses
    the ``build_state`` record ``makepkg_wrapper`` wrote for it at build time
    (3.2.0-B31) — the wrapper records every PKGBUILD ``pkgname``, but only this
    filter knows which ones reach the system.

    File conflicts (3.2.0-B33): the install stays one transaction so pacman
    resolves the batch's inter-dependencies together, which makes it
    all-or-nothing — one stray untracked file used to strand every artifact.
    When pacman names the packages whose files conflict, those are set aside
    and the rest retried as one transaction. A refusal naming no culprit
    fails everything still pending; a retry is never the identical set.
    """
    seen: set = set()
    deduped: list[Path] = []
    for p in built_pkg_files:
        if p not in seen:
            seen.add(p)
            deduped.append(p)
    built_pkg_files = deduped

    if built_pkg_files:
        keep_names = set(get_all_installed_packages().keys()) | set(always_install)
        built_pkg_files, dropped = filter_pkgs_to_installed(
            built_pkg_files, keep_names
        )
        if dropped:
            _log.info(
                f"Skipping install of {len(dropped)} split sub-package(s) "
                "not currently on the system:"
            )
            for path, pn in dropped:
                _log.info(f"  - {pn} ({path.name})")
            if state_dir is not None:
                _forget_uninstalled(state_dir, [pn for _p, pn in dropped],
                                    keep_names)

    not_installed: dict[Path, str] = {}
    pending = list(built_pkg_files)
    while pending:
        conflicts: dict = {}
        if batch_install_pkgs(
            pending, interactive=interactive,
            allow_break_deps=allow_break_deps, conflicts_out=conflicts,
        ):
            if state_dir is not None:
                _restore_reverted_state(state_dir, pending)
            return pending, not_installed
        culprits: dict[Path, list] = {}
        if conflicts:
            for p in pending:
                pn = read_pkgname_from_file(p)
                if pn in conflicts:
                    culprits[p] = conflicts[pn]
        if not culprits:
            break
        for p, details in culprits.items():
            not_installed[p] = "; ".join(details)
            _log.warn(
                f"Not installing {p.name}: {'; '.join(details)}; "
                "move the file aside (or remove the package owning it) and "
                "run `sysforge update --install-only`"
            )
        pending = [p for p in pending if p not in culprits]
        if pending:
            _log.info(
                f"Retrying the install without {len(culprits)} conflicting "
                f"package(s): {len(pending)} left"
            )
    for p in pending:
        not_installed[p] = INSTALL_REFUSED_REASON
    if not_installed:
        _log.error(
            f"{len(not_installed)} built package file(s) were not installed"
        )
    return [], not_installed


# ---------------------------------------------------------------------------
# Shared BuildOptions factory for pipeline stages
# ---------------------------------------------------------------------------

# Constant BuildOptions fields per install-bearing pipeline stage. A stage
# declares only the fields that are *always* the same for it; per-call values
# (cc_override, update, source, toolchain_variant, extra_flags, …) are passed
# as overrides to make_build_options(). Kernel's ``no_install=True`` is the
# build/install split that lets Gate 2 audit the resolved config pre-install;
# toolchain's ``pgo_managed=True`` marks its makepkg runs as PGO-orchestrated.
_STAGE_BUILD_DEFAULTS: dict[str, dict] = {
    "kernel": {"owner_stage": "kernel", "no_install": True},
    # force_batch: a failed pass aborts the stage, never the retry / edit
    # PKGBUILD / swap-compiler menu. A hand-patched PKGBUILD or a swapped
    # compiler would leave the PGO passes built from different inputs.
    "toolchain": {"pgo_managed": True, "force_batch": True},
    "packages": {},
}


def make_build_options(stage: str, options, **overrides):
    """Assemble a ``BuildOptions`` for a pipeline stage's makepkg invocation.

    Maps the fields common to every stage's run-options object — ``no_pkg_log``
    → ``pkg_log``, plus ``persist_log`` / ``state_dir`` / ``abi_check`` — then
    layers in the stage's constant defaults from ``_STAGE_BUILD_DEFAULTS`` and
    finally the caller's per-call ``overrides`` (which win over both). Fields
    that differ per stage or per package — ``profile_conf``, ``log_dir``,
    ``update``, ``cc_override`` / ``cxx_override`` / ``ld_override``, ``source``,
    ``toolchain_variant``, ``extra_flags``, … — are passed explicitly as
    overrides by the caller; anything a stage omits keeps its ``BuildOptions``
    default.

    This centralizes the three install-bearing stages' (``kernel`` /
    ``toolchain`` / ``packages``) hand-assembly so a stage-wide default lives in
    exactly one place. Every caller passes its stage's ``RunOptions``, so each
    field is read directly: a ``getattr`` default here would hide a renamed
    field behind a silent ``False`` (the shape of 3.5.0-B129).
    """
    from sysforge.build.makepkg_wrapper import BuildOptions

    if stage not in _STAGE_BUILD_DEFAULTS:
        raise ValueError(f"unknown build stage {stage!r}")
    fields: dict = {
        "pkg_log": not options.no_pkg_log,
        "persist_log": options.persist_log,
        "state_dir": options.state_dir,
        "abi_check": options.abi_check,
    }
    fields.update(_STAGE_BUILD_DEFAULTS[stage])
    fields.update(overrides)
    return BuildOptions(**fields)


# ---------------------------------------------------------------------------
# Build + install
# ---------------------------------------------------------------------------

def _order_targets_by_intra_deps(targets) -> tuple[list, dict[str, set[str]]]:
    """Topologically order batch targets so a member that build-depends on
    another member builds after it.

    The recursive AUR resolver only orders *missing* deps — a batch sibling
    that is already installed (at a stale version) never creates an edge, so
    an alphabetical batch can configure against the old installed version of
    a sibling whose new version sits unbuilt later in the batch (the Vulkan
    1.4.354 headers/loader failure). Edges are derived from each target's
    ``depends`` + ``makedepends`` + ``checkdepends`` matched against every
    other target's ``pkgname``s and ``provides`` (version constraints
    stripped; soname provides like ``libvulkan.so`` participate — the parse
    is purely intra-batch, nothing external is queried).

    Returns ``(ordered_targets, intra_deps)`` where ``intra_deps`` maps a
    pkgbase to the batch pkgbases it depends on — the build loop uses it to
    install a freshly built dep before its dependent configures. On a
    dependency cycle the original order is kept (warned), matching the
    pre-ordering behaviour.
    """
    from graphlib import CycleError, TopologicalSorter

    from sysforge.primitives.dep_spec import dep_name
    from sysforge.primitives.pkgbuild_meta import parse_pkgbuild

    if len(targets) < 2:
        return list(targets), {}

    by_pkgbase = {t.pkgbase: t for t in targets}
    provider_of: dict[str, str] = {}
    metas: dict[str, dict] = {}
    for t in targets:
        try:
            globals_ = parse_pkgbuild(t.pkgbuild_path).get("globals", {})
        except Exception as e:
            _log.debug(f"intra-batch dep parse failed for {t.pkgbase}: {e}")
            globals_ = {}
        metas[t.pkgbase] = globals_
        for pn in (getattr(t, "pkgnames", None) or []):
            provider_of.setdefault(pn, t.pkgbase)
        for prov in globals_.get("provides", []) or []:
            if (provided := dep_name(prov)) is not None:
                provider_of.setdefault(provided, t.pkgbase)

    intra_deps: dict[str, set[str]] = {}
    for t in targets:
        dep_bases: set[str] = set()
        for key in ("depends", "makedepends", "checkdepends"):
            for spec in metas[t.pkgbase].get(key, []) or []:
                dep_base = provider_of.get(dep_name(spec) or "")
                if dep_base is not None and dep_base != t.pkgbase:
                    dep_bases.add(dep_base)
        if dep_bases:
            intra_deps[t.pkgbase] = dep_bases

    if not intra_deps:
        return list(targets), {}

    sorter = TopologicalSorter()
    for t in targets:  # insertion order keeps unrelated members stable
        sorter.add(t.pkgbase, *sorted(intra_deps.get(t.pkgbase, ())))
    try:
        ordered_names = list(sorter.static_order())
    except CycleError as e:
        _log.warn(
            f"intra-batch dependency cycle ({' -> '.join(e.args[1])}): "
            "keeping original build order"
        )
        return list(targets), intra_deps

    ordered = [by_pkgbase[n] for n in ordered_names if n in by_pkgbase]
    if [t.pkgbase for t in ordered] != [t.pkgbase for t in targets]:
        _log.info(
            "Reordered batch for intra-batch deps: "
            + " ".join(t.pkgbase for t in ordered)
        )
    return ordered, intra_deps


def resolve_cleanbuild_flags(
    *, no_cleanbuild: bool, extra_flags: list | None, pgo_mode: str | None
) -> tuple[list, frozenset]:
    """Compute the makepkg ``(batch_flags, strip_flags)`` for the build loop.

    The single home for cleanbuild policy across ``build`` and ``update``:

    - Normally ``-C`` (cleanbuild: wipe ``$srcdir`` before building) is on so a
      stale ``$srcdir`` from a prior failed run can't cause
      patch-already-applied errors. ``no_cleanbuild`` opts out, and we also add
      ``-C``/``--cleanbuild`` to ``strip_flags`` so a user-passed flag can't
      re-add it.
    - PGO (``--pgo=record``/``--pgo=use``) forces a full clean build (``-C -c``)
      regardless of ``no_cleanbuild`` (F24): an instrumentation- or
      profile-use pass must never reuse stale object files left by a
      *differently*-instrumented prior run, so the cleanbuild opt-out cannot
      apply and ``-C``/``-c`` are never stripped.
    """
    if pgo_mode:
        # -C wipes $srcdir before the build (no cross-pass object reuse); -c
        # cleans work dirs after. Forced on, never stripped.
        return ["-C", "-c"] + (extra_flags or []), BATCH_STRIP_FLAGS
    cleanbuild_flags = [] if no_cleanbuild else BATCH_EXTRA_FLAGS
    batch_flags = cleanbuild_flags + (extra_flags or [])
    strip_flags = (
        BATCH_STRIP_FLAGS | {"--cleanbuild", "-C"} if no_cleanbuild
        else BATCH_STRIP_FLAGS
    )
    return batch_flags, strip_flags


def _source_built_abi_skew(pkg_files: list, state_dir) -> list:
    """Pre-install ABI skew gate (3.2.0-B20); returns the blocking findings.

    Runs for every build, independent of ``--abi-check`` (which stays the
    advisory, repo-wide report). Inert when nothing is source-built. A checker
    that cannot run (missing binutils, unreadable archive) warns and admits the
    install: the gate exists to stop a known skew, not to make every build
    depend on the checker's own health.
    """
    if not pkg_files:
        return []
    from sysforge.primitives import abi_check

    try:
        source_built = build_sandbox.source_built_packages(state_dir)
        return abi_check.source_built_skew_findings(pkg_files, source_built)
    except Exception as exc:
        _log.warn(f"pre-install ABI skew check could not run: {exc}")
        return []


# The libLLVM package itself and the soname/package deps that mark a consumer.
_LIBLLVM_PKGNAMES = frozenset({"llvm-libs", "llvm"})


def _links_libllvm(pkgname: str) -> bool:
    """Whether an installed package is libLLVM or declares a dependency on it."""
    from sysforge.primitives import pacman

    if pkgname in _LIBLLVM_PKGNAMES:
        return True
    for dep in pacman.get_package_depends(pkgname):
        name = dep.split(">", 1)[0].split("<", 1)[0].split("=", 1)[0]
        if name == "llvm-libs" or name.startswith("libLLVM"):
            return True
    return False


def _post_install_libllvm_check(installed_files: list) -> list:
    """Re-verify libLLVM consumers after an install touched libLLVM (3.2.0-B21).

    The pre-install skew gate (3.2.0-B20) reads the package archive; this is the
    backstop for what only the *installed* file set shows (a split member with
    another soname, a dep JIT-installed mid-batch). Runs the toolchain stage's
    own post-install fact, ``check_installed_consumer_symbols``, only when an
    installed package is libLLVM or depends on it, and reports each finding as
    an error. Post-install and advisory: the packages are already in place, so
    it names the rollback rather than undoing anything. Never raises.
    """
    from sysforge.primitives import toolchain_safety

    try:
        names = {read_pkgname_from_file(f) for f in installed_files}
        if not any(n and _links_libllvm(n) for n in names):
            return []
        findings = toolchain_safety.check_installed_consumer_symbols()
    except Exception as exc:  # noqa: BLE001 — advisory backstop
        _log.warn(f"post-install libLLVM consumer check could not run: {exc}")
        return []
    for f in findings:
        _log.error(f"post-install: {f.message}")
    if findings:
        _log.error(
            "post-install: a libLLVM consumer no longer resolves its symbols; "
            "the desktop may fail to start on next login. Restore the prior "
            "version from the pre-build snapshot or with "
            "`sudo pacman -U /var/cache/pacman/pkg/<previous package>`, then "
            "run `sysforge doctor system --graphics`."
        )
    return findings


def _post_install_mesa_smoke(installed_files: list, state_dir) -> None:
    """Hand this install's package names to the mesa smoke check (3.2.0-F10).

    ``mesa_smoke.post_install`` decides whether the mesa stack was touched and
    holds a source-built member; it is advisory and never raises. ``update``
    turns this off and calls it once after its trailing ``pacman -Syu``.
    """
    if not installed_files:
        return
    from sysforge.primitives import mesa_smoke
    changed = {n for n in (read_pkgname_from_file(f) for f in installed_files) if n}
    if changed:
        mesa_smoke.post_install(changed, state_dir)


def _refuse_skewed_install(target, findings: list, state_dir, outcome) -> None:
    """Record a target whose artifacts failed :func:`_source_built_abi_skew`."""
    libs = sorted({lib for f in findings for lib in f.libs})
    msg = (
        f"refusing to install: {len(findings)} versioned symbol(s) unresolved by "
        f"source-built {', '.join(libs)}; built against a different build of "
        f"that library than this host runs; installing it would fail to load"
    )
    _log.error(f"{target.pkgbase}: {msg}")
    for f in findings[:10]:
        _log.error(f"  {f.message}")
    if len(findings) > 10:
        _log.error(f"  … and {len(findings) - 10} more")
    outcome.failed_pkgs.append(target.pkgbase)
    _record_build_failure(state_dir, target, msg)


# The ExitStack of the build_and_install call in flight, so the credential
# keepalive can be entered at the first point a build needs sudo and still be
# released when the call returns, on every path (3.4.0-F1).
_build_credentials: contextvars.ContextVar[contextlib.ExitStack | None] = (
    contextvars.ContextVar("sysforge_build_credentials", default=None))


def _holds_build_credentials(fn):
    """Give each ``build_and_install`` call its own credential scope."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with contextlib.ExitStack() as stack:
            token = _build_credentials.set(stack)
            try:
                return fn(*args, **kwargs)
            finally:
                _build_credentials.reset(token)
    return wrapper


def _keep_credentials_for_the_build() -> None:
    """Authenticate once, then keep sudo warm until the build returns (3.4.0-F1).

    Every escalation a build makes — the repo dependency install, AUR
    dependency installs, the just-in-time sibling installs and the final
    ``pacman -U`` — goes through the privilege seam, and with the timestamp
    refreshed in the background none of them prompts mid-run, however long
    the builds between them take. ``authenticate()`` comes first (it prompts,
    with the progress bar yielded, only if sudo would) because the keepalive's
    refresh inherits stdio and must never be the thing that prompts. A refused
    or timed-out prompt aborts before anything is built: every path below ends
    in an install, so building first would only waste the build.
    """
    stack = _build_credentials.get()
    if stack is None or os.geteuid() == 0:
        return
    if not sudo_session.authenticate():
        raise RuntimeError(
            "[SYSFORGE] sudo authentication failed or timed out before the "
            "build: nothing was built or installed. Re-run when you can "
            "answer the prompt."
        )
    stack.enter_context(sudo_session.keepalive(tag="BUILD"))


def _report_tally(tick, outcome: BuildOutcome) -> None:
    """Tell the `building` tracker the outcomes so far (4.0.0-F2).

    Read from the outcome lists, which every success and failure site already
    writes, as absolute counts: reporting once before each tick and once after
    the loop covers every exit from an item (``continue`` included) without
    touching a single failure site.
    """
    tick.tally(len(set(outcome.built_pkgs)), len(set(outcome.failed_pkgs)))


def _review_gate(targets, bs_review: BuildState, *, review, review_trusted,
                 state_dir, outcome: BuildOutcome) -> list:
    """The target review gate: the targets still to build. Skips, refusals and
    unreviewed accepts land in *outcome*; an abort sets ``outcome.aborted``
    and returns nothing to build."""
    kept = []
    for t in targets:
        reviewed = bs_review.reviewed_commit(
            t.pkgbase, getattr(t, "pkgnames", None) or [])
        pkgbuild_dir = Path(t.pkgbuild_path).parent
        trusted = (getattr(t, "source", None) or "aur") in review_trusted
        decision = review_target(
            t.pkgbase, pkgbuild_dir, reviewed, mode=review, trusted=trusted,
        )
        if decision == DECISION_ABORT:
            _log.ui(
                "[SYSFORGE] Aborted at PKGBUILD review: "
                "nothing was built or installed."
            )
            outcome.aborted = True
            return []
        if decision == DECISION_SKIP:
            _log.ui(f"[SYSFORGE] {t.pkgbase}: skipped at PKGBUILD review")
            outcome.review_skipped.append(t.pkgbase)
            continue
        if decision == DECISION_REFUSED:
            outcome.review_refused[t.pkgbase] = (
                change_summary(pkgbuild_dir, reviewed) or "unreviewed source change")
            _record_review_refusal(state_dir, t.pkgbase, outcome.review_refused[t.pkgbase])
            continue
        if decision == DECISION_ACCEPT:
            # Saved now, not after the build (3.5.0-B8): accepting is the
            # consent, and a later abort or failed build doesn't undo it.
            _save_review_baseline(bs_review, [(t.pkgbase, pkgbuild_dir)])
            if review == MODE_ACCEPT and not trusted:
                outcome.review_accepted.append(t.pkgbase)
        kept.append(t)  # accept | clean | no_git
    return kept


def _drop_refused(targets, dep_refused: dict[str, str], state_dir,
                  outcome: BuildOutcome) -> list:
    """A refused dependency refuses every target that needs it (3.0.0-F3)."""
    still = []
    for t in targets:
        hit = {t.pkgbase, *(getattr(t, "pkgnames", None) or [])} & dep_refused.keys()
        if hit:
            outcome.review_refused[t.pkgbase] = dep_refused[sorted(hit)[0]]
            _record_review_refusal(state_dir, t.pkgbase, outcome.review_refused[t.pkgbase])
        else:
            still.append(t)
    return still


def review_before_build(targets, *, config, state_dir, review,
                        review_trusted=frozenset()) -> tuple[list, BuildOutcome]:
    """Ask every review question *targets* and their AUR dependencies raise,
    and build nothing (4.1.0-F9): the targets to build, and an outcome holding
    only the review results.

    ``update`` calls this before its system upgrade. An accept saves the
    baseline, so :func:`build_and_install`'s own gate passes these sources
    without asking and still stops at any it has not seen: the gate is never
    turned off for having run here. Dependencies that cannot be resolved now
    are left to that gate.
    """
    outcome = BuildOutcome()
    if review not in (MODE_PROMPT, MODE_ACCEPT) or not targets:
        return list(targets), outcome
    kept = _review_gate(targets, BuildState(state_dir), review=review,
                        review_trusted=review_trusted, state_dir=state_dir, outcome=outcome)
    if not kept:
        return [], outcome
    from sysforge.primitives.aur_resolve import resolve_aur_deps_batch
    building = {t.pkgbase for t in kept}
    try:
        deps = [d for d in resolve_aur_deps_batch(
                    [t.pkgbuild_path for t in kept if t.pkgbuild_path], config, fetch=True)
                if d.name not in building]
    except RuntimeError as e:
        _log.info(f"AUR dependencies not reviewed yet, resolution failed: {e}")
        return kept, outcome
    refused: dict[str, str] = {}
    if _review_aur_deps(deps, review=review, review_trusted=review_trusted,
                        state_dir=state_dir, refused_out=refused,
                        accepted_out=outcome.review_accepted) is None:
        _log.ui("[SYSFORGE] Aborted at dependency PKGBUILD review: "
                "nothing was built or installed.")
        outcome.aborted = True
        return [], outcome
    return _drop_refused(kept, refused, state_dir, outcome), outcome


@_holds_build_credentials
def build_and_install(
    targets,
    *,
    config: dict,
    sync_source: bool,
    interactive: bool = False,
    no_cleanbuild: bool = False,
    profile_conf: str | None = None,
    cc: str | None = None,
    cxx: str | None = None,
    ld: str | None = None,
    toolchain: str | None = None,
    save_toolchain: bool = False,
    reset_toolchain: bool = False,
    state_dir: Path | None = None,
    pkg_log: bool = True,
    persist_log: bool = False,
    log_dir: Path | None = None,
    cache_report: bool = False,
    abi_check: bool = False,
    extra_flags: list | None = None,
    active_variant: str | None = None,
    toolchain_fingerprint: str | None = None,
    pkgdest: Path | None = None,
    review: str = "prompt",
    review_trusted: "frozenset[str]" = frozenset(),
    pgo_mode: str | None = None,
    timer: PhaseTimer | None = None,
    mesa_smoke: bool = True,
    install: bool = True,
    show_estimate: bool = True,
) -> BuildOutcome:
    """Resolve deps, build every target, then bulk-install — the shared core.

    Each target's makepkg call runs with ``strip_flags=BATCH_STRIP_FLAGS``
    (drops ``-s``/``--syncdeps``/``-i``/``--install``) and ``force_batch`` when
    non-interactive, so makepkg never touches pacman — deps were already
    handled by :func:`prepare_deps`, and the built artifacts are installed in
    one transaction at the end.

    ``sync_source`` is the one deliberate caller difference: ``update`` passes
    ``False`` (Phase 2 already synced sources via the scheduler); ``build``
    passes ``not --no-update`` to keep its inline per-package source sync, which
    already routes through ``source_sync.get_scheduler()`` inside ``run()``.

    ``show_estimate=False`` leaves out the expected build times, for a caller
    whose own list already gave them (4.2.0-F8).

    ``review`` selects the PKGBUILD review gate mode (one home, both verbs):
    ``"prompt"`` presents each target whose clone HEAD differs from its
    recorded ``reviewed_commit`` for review *before* dep prep and the build
    loop, so a skip never installs that package's makedeps and an abort
    leaves nothing built or installed. With no terminal, ``"prompt"`` refuses
    the change instead (3.0.0-F3): the target lands in
    ``outcome.review_refused`` and the rest of the batch still builds; a
    refused AUR dependency refuses every target that needs it. ``"accept"``
    runs the same comparison but accepts changes without asking and lists
    them in ``outcome.review_accepted``; ``"off"`` skips the gate entirely
    (``--no-review`` / ``[build] review = false``). Targets whose ``source``
    is in ``review_trusted`` (``"aur"`` covers AUR dependencies) are accepted
    without asking in either active mode.

    ``pgo_mode`` (``"record"``/``"use"``/``None``) drives instrumentation
    PGO (`build --pgo`), threaded into every target's ``BuildOptions``.
    ``use`` earns the ``-sysforge`` rename (``build_mode = "pgo"``).

    ``toolchain`` (``build --toolchain``, 3.5.0-F14) swaps each named
    target's whole compiler bundle; ``save_toolchain``/``reset_toolchain``
    write or remove the target's ``[package_compiler_overrides]`` row first.
    None of the three reaches AUR dependencies, which keep their own profile.

    ``mesa_smoke`` runs the post-install mesa smoke check after the bulk
    install (3.2.0-F10); ``update`` passes ``False`` and runs it once after its
    system upgrade.

    ``install=False`` (``repair --prepare``, 4.2.0-F5) needs no root: it takes
    no snapshot, installs no dependency (the caller checks they are there) and
    no result. ``outcome.built_pkg_files`` is then what was built, and
    build_state keeps describing the installed version. Pass one target: a
    dependency between two would need the first installed.
    """
    # A stale caller with an unknown mode (the removed "auto") must fail
    # loudly: anything else would silently run with the gate off.
    if review not in (MODE_PROMPT, MODE_ACCEPT, MODE_OFF):
        raise ValueError(f"build_and_install: unknown review mode {review!r}")
    # Opens the "building" tracker; refuse before any sync side effect rather
    # than when the nested tracker would open (3.3.0-F2).
    _ui_progress.require_no_tracker("build_and_install")
    outcome = BuildOutcome()
    if timer is None:
        timer = PhaseTimer()
    # Alias (not copy) so records appended after any return still surface.
    outcome.phase_records = timer.records
    if not targets:
        return outcome
    if install:
        prepared_repairs.stop_background_build()

    # Imported here (not at module top) so tests patching
    # ``sysforge.build.makepkg_wrapper.run`` are observed.
    from sysforge.build.makepkg_wrapper import (
        BuildOptions,
        run as build_run,
        PGOBuildSkipped,
        AlreadyBuilt,
        built_manifest_artifacts,
    )
    from sysforge.primitives.cache_probe import reset_session, emit_session_report
    from sysforge.primitives import payload_layout
    reset_session()
    payload_layout.reset_session()
    from sysforge.primitives import mesa_pgo
    mesa_pgo.reset_skew_session()

    # ── PKGBUILD review gate ──────────────────────────────────────────────
    # For the `build` path (sync_source=True) the wrapper's inline sync hasn't
    # run yet, so pre-sync each target through the scheduler — the wrapper's
    # later request dedups against the scheduler cache, and the gate sees the
    # post-fetch HEAD instead of reviewing a stale clone. Best-effort: real
    # sync failures still surface through the wrapper's own request.
    review_active = review in (MODE_PROMPT, MODE_ACCEPT)
    if review_active and sync_source:
        from sysforge.primitives.source_sync import SyncRequest, get_scheduler
        _ui_progress.phase("syncing sources")
        scheduler = get_scheduler()
        for t in targets:
            try:
                scheduler.request(SyncRequest(
                    pkgbase=t.pkgbase,
                    pkgbuild_dir=Path(t.pkgbuild_path).parent,
                    source=getattr(t, "source", None) or "aur",
                ))
            except Exception as e:
                _log.debug(f"review pre-sync {t.pkgbase}: {e}")
    bs_review: BuildState | None = None
    if review_active:
        if state_dir is None:
            from sysforge.primitives.paths import resolve_state_dir
            _review_state_dir, _ = resolve_state_dir(None)
        else:
            _review_state_dir = state_dir
        bs_review = BuildState(_review_state_dir)
        targets = _review_gate(
            targets, bs_review, review=review, review_trusted=review_trusted,
            state_dir=state_dir, outcome=outcome)
        if not targets:
            return outcome

    # Pre-build: optional snapshot + learned time estimate (1.2.0-F21).
    from sysforge.primitives import snapshot as _snapshot
    from sysforge.primitives import build_estimate as _estimate
    if install:
        _snapshot.ensure_pre_build_snapshot(config, interactive=interactive)
    if review_active:
        _bs_est = bs_review  # reuse the review-gate reader
    else:
        from sysforge.primitives.paths import resolve_state_dir
        _est_state_dir = state_dir or resolve_state_dir(None)[0]
        _bs_est = BuildState(_est_state_dir)
    _est_per_target = _estimate.per_target_seconds(
        [getattr(t, "pkgnames", None) or [] for t in targets], _bs_est)
    _est_seconds = sum(s for s in _est_per_target if s is not None)
    _est_known = any(s is not None for s in _est_per_target)
    if show_estimate and _est_known:
        listed = len(targets) > 1
        _log.ui("[SYSFORGE] " + str(_estimate.format_total(
            _est_per_target, unknown_mark="?" if listed else "")))
        if listed:
            times = [_estimate.format_duration(s) for s in _est_per_target]
            width = max(map(len, times))
            for t, took in zip(targets, times, strict=True):
                _log.ui(f"    {took:>{width}}  {t.pkgbase}")
    _actual_start = time.monotonic()

    # Artifacts land in PKGDEST when the system makepkg.conf sets one — the
    # snapshot/AlreadyBuilt scans must look there, not in the PKGBUILD dir.
    # Resolved here (not per caller) so `build` and `update` cannot drift:
    # `update` passes its own resolved value; a caller passing None gets the
    # same system-conf lookup.
    if pkgdest is None:
        pkgdest = get_pkgdest()

    # ── Intra-batch dependency ordering ───────────────────────────────────
    # A batch member whose new version is a build dep of another member must
    # build *and install* first — the dependent would otherwise configure
    # against the stale installed version (prepare_deps only handles missing
    # deps; installed siblings never create an edge there).
    targets, intra_deps = _order_targets_by_intra_deps(targets)

    # The pkgnames the user explicitly asked to build are always installed,
    # even if not currently on the system (a fresh build). For ``update`` these
    # are already-installed packages, so the union is a no-op there.
    requested = {
        pn for t in targets for pn in (getattr(t, "pkgnames", None) or [])
    }
    # build_state as it stood before any build — makepkg_wrapper records each
    # target at build time, and a refused install must be able to undo that.
    prior_state = _snapshot_state(state_dir, requested)

    pkgbuild_paths = [t.pkgbuild_path for t in targets if t.pkgbuild_path]
    building_names = {t.pkgbase for t in targets}
    # First sudo use is the dependency prep below; take credentials now so
    # nothing in the rest of the build prompts mid-output (3.4.0-F1).
    if install:
        _keep_credentials_for_the_build()
    _ui_progress.phase("resolving dependencies")
    dep_refused: dict[str, str] = {}
    dep_failed: dict[str, str] = {}
    with timer.phase("dep prep", aside=build_sandbox.take_upkeep):
        proceed = not install or prepare_deps(
            pkgbuild_paths,
            config,
            building_names=building_names,
            profile_conf=profile_conf,
            cc=cc,
            cxx=cxx,
            ld=ld,
            state_dir=state_dir,
            review=review,
            review_trusted=review_trusted,
            interactive=interactive,
            installed_deps_out=outcome.installed_deps,
            refused_out=dep_refused,
            accepted_out=outcome.review_accepted,
            dep_failed_out=dep_failed,
            adopt=any(getattr(t, "adopt", True) for t in targets),
        )
    if not proceed:
        _log.ui(
            "[SYSFORGE] Aborted at dependency PKGBUILD review: "
            "nothing was built or installed."
        )
        outcome.aborted = True
        return outcome
    if dep_refused or dep_failed:
        # A refused dependency refuses every target that needs it (3.0.0-F3),
        # and one that failed to build fails them (4.0.1-B13); the rest of the
        # batch still builds.
        targets = _drop_refused(targets, dep_refused, state_dir, outcome)
        still = []
        for t in targets:
            names = {t.pkgbase, *(getattr(t, "pkgnames", None) or [])}
            failed_hit = names & dep_failed.keys()
            if failed_hit:
                why = dep_failed[sorted(failed_hit)[0]]
                _log.error(f"{t.pkgbase}: skipped: {why}")
                outcome.dep_failed[t.pkgbase] = why
                _record_build_failure(state_dir, t, why)
            else:
                still.append(t)
        targets = still
        if not targets:
            outcome.failed_pkgs.extend(outcome.dep_failed)
            return outcome
        kept_bases = {t.pkgbase for t in targets}
        intra_deps = {
            base: deps & kept_bases
            for base, deps in intra_deps.items() if base in kept_bases
        }
        requested = {
            pn for t in targets for pn in (getattr(t, "pkgnames", None) or [])
        }

    # Cleanbuild policy (one home): -C by default, opt-out via no_cleanbuild,
    # and a forced -C -c under --pgo so a PGO pass never reuses stale objects.
    batch_flags, strip_flags = resolve_cleanbuild_flags(
        no_cleanbuild=no_cleanbuild, extra_flags=extra_flags, pgo_mode=pgo_mode)

    built_files_by_pkgbase: dict[str, list[Path]] = {}
    # Files handed to the just-in-time install (skipped by the final bulk
    # install) vs. the subset it actually installed (filter-survivors, kept
    # for outcome reporting).
    jit_handled: set[Path] = set()
    jit_files: list[Path] = []
    not_installed: dict[Path, str] = {}

    # Per-target expected durations, in final build order, so the live ETA
    # weighs a 20-minute package and a 30-second one by their own history
    # instead of a batch mean that swings at every completion (3.3.0-F1).
    _expected = _estimate.per_target_seconds(
        [getattr(t, "pkgnames", None) or [t.pkgbase] for t in targets], _bs_est)
    with _ui_progress.tracker(len(targets), "building", expected=_expected) as _tick:
        for _idx, target in enumerate(targets):
            # Between packages is a safe stop: a first Ctrl-C inside the
            # verb's sentinel scope ends the run here (3.5.0-B44).
            interrupt.checkpoint()
            if _idx:
                _report_tally(_tick, outcome)
            _tick(target.pkgbase)
            # ── Just-in-time install of intra-batch deps ──────────────────
            # Deferred bulk install would leave this target configuring
            # against the stale installed version of a sibling we just
            # rebuilt — install the sibling's artifacts now. A failed sibling
            # only warns: the dependent may still build against the
            # installed version, and its own failure gets recorded normally.
            dep_bases = intra_deps.get(target.pkgbase, set())
            if dep_bases:
                failed_deps = dep_bases & set(outcome.failed_pkgs)
                if failed_deps:
                    _log.warn(
                        f"{target.pkgbase}: intra-batch dep(s) "
                        f"{', '.join(sorted(failed_deps))} failed to build; "
                        "building against the installed version"
                    )
                pending_bases = [
                    dep for dep in sorted(dep_bases)
                    if any(
                        f not in jit_handled
                        for f in built_files_by_pkgbase.get(dep, [])
                    )
                ]
                pending = [
                    f for dep in pending_bases
                    for f in built_files_by_pkgbase.get(dep, [])
                    if f not in jit_handled
                ]
                if pending:
                    _log.info(
                        f"{target.pkgbase}: installing intra-batch dep(s) "
                        f"before building: {', '.join(pending_bases)}"
                    )
                    # Overlay the JIT install onto the build counter without
                    # advancing it, then hand the line back to "building".
                    _tick.note(
                        f"installing {len(pending_bases)} intra-batch dep(s) "
                        f"for {target.pkgbase}"
                    )
                    # Intra-batch exact-pin deadlock (3.1.0-B14): a member
                    # pinning a sibling by exact version (``foo=$pkgver``)
                    # leaves pacman no valid transaction — it refuses to
                    # upgrade the sibling while the *installed* dependent still
                    # pins the old version, and the package that would satisfy
                    # the new pin is the artifact this run has not built yet.
                    # Members still ahead in the batch are about to be rebuilt
                    # and reinstalled, so a pin they hold may be broken now;
                    # everything already built (or outside the batch) still
                    # enforces its deps. pacman.batch_install_pkgs verifies the
                    # actual breakage is confined to this set before acting.
                    later_pkgnames = frozenset(
                        pn for t in targets[_idx:] for pn in (t.pkgnames or [])
                    )
                    with timer.phase(f"install deps: {target.pkgbase}"):
                        installed_files, jit_refused = install_built(
                            pending, always_install=requested,
                            interactive=interactive,
                            allow_break_deps=later_pkgnames,
                            state_dir=state_dir,
                        )
                    _tick.resume()
                    jit_handled.update(pending)
                    jit_files.extend(installed_files)
                    not_installed.update(jit_refused)
            search_dir = pkgdest if pkgdest else target.pkgbuild_path.parent
            build_start = time.time()
            # 3.0.0-B5: the ungated-source warning moved to
            # makepkg_wrapper.run(), the seam toolchain/kernel builds cross too.
            # Per-target force (B9): the batch's cleanbuild policy is a batch
            # decision, but ``-f`` is a property of the individual target, so
            # layer it on rather than folding it into batch_flags.
            forced = bool(getattr(target, "force_rebuild", False))
            target_flags = (
                batch_flags + ["-f"]
                if forced and "-f" not in batch_flags
                else batch_flags
            )
            with timer.phase(f"build: {target.pkgbase}", aside=build_sandbox.take_upkeep):
                try:
                    build_run(target.pkgbuild_path, options=BuildOptions(
                        pkg_log=pkg_log,
                        persist_log=persist_log,
                        log_dir=log_dir,
                        profile_conf=profile_conf,
                        cc_override=cc,
                        cxx_override=cxx,
                        ld_override=ld,
                        # Named targets only; deps keep their own profile.
                        toolchain_override=toolchain,
                        save_toolchain=save_toolchain,
                        reset_toolchain=reset_toolchain,
                        cache_report=False,
                        abi_check=abi_check,
                        init_session=(
                            not outcome.built_pkgs and not outcome.failed_pkgs
                        ),
                        update=sync_source,
                        state_dir=state_dir,
                        extra_flags=target_flags,
                        strip_flags=strip_flags,
                        interactive=interactive,
                        force_batch=not interactive,
                        source=target.source,
                        toolchain_variant=active_variant,
                        toolchain_fingerprint=toolchain_fingerprint,
                        pgo_mode=pgo_mode,
                        owner_stage=getattr(target, "owner_stage", None),
                        adopt=getattr(target, "adopt", True),
                    ))
                    new_pkgs = sorted(
                        p for p in snapshot_pkg_dir(search_dir)
                        if p.stat().st_mtime >= build_start
                    )
                    # Before anything can install or re-inject these (the JIT
                    # path, the final bulk install, the sandbox registry).
                    skew = _source_built_abi_skew(new_pkgs, state_dir)
                    if skew:
                        _refuse_skewed_install(target, skew, state_dir, outcome)
                        continue
                    outcome.built_pkg_files.extend(new_pkgs)
                    built_files_by_pkgbase[target.pkgbase] = new_pkgs
                    outcome.built_pkgs.append(target.pkgbase)
                    # Under the build sandbox an intra-batch dep (installed on
                    # the host only after the batch) is invisible to the next
                    # container, so its artifacts are handed back in as ``-I``
                    # to the targets whose closure needs them.
                    # Registered unconditionally: the registry is inert while
                    # the sandbox is off, and a conditional here would be a
                    # second place the policy has to be read correctly.
                    build_sandbox.register_artifacts(new_pkgs)
                except PGOBuildSkipped as e:
                    _log.warn(str(e))
                    outcome.pgo_skipped_pkgs.append(target.pkgbase)
                except AlreadyBuilt:
                    if forced:
                        # -f was on the command line, so makepkg cannot
                        # legitimately have skipped the build. Reusing the
                        # stale artifact here is exactly the silent no-op B9
                        # was; fail loudly so it can't regress unnoticed.
                        msg = (
                            "makepkg reported already built despite -f "
                            "(forced rebuild): refusing to reuse the stale "
                            "artifact"
                        )
                        _log.error(f"{target.pkgbase}: {msg}")
                        outcome.failed_pkgs.append(target.pkgbase)
                        _record_build_failure(state_dir, target, msg)
                        continue
                    # 2.5.1-F2: policy-routed. "reuse" is trivially REUSE today;
                    # the seam call is the one home any future policy lands in.
                    resolve_already_built("reuse", interactive=interactive)
                    # A renamed build's artifacts are named by its manifest; a
                    # stock-named lookup would install a leftover stock build
                    # instead, or find nothing (3.5.0-B60).
                    existing = built_manifest_artifacts(target.pkgbuild_path.parent)
                    if existing is None:
                        existing = _find_existing_artifacts(
                            search_dir, target.pkgnames, target.pkgbuild_ver,
                        )
                    # A reused artifact is as exposed as a fresh one: the
                    # broken build from an earlier run is exactly what sits
                    # in PKGDEST waiting to be "installed as already built".
                    skew = _source_built_abi_skew(existing, state_dir)
                    if skew:
                        _refuse_skewed_install(target, skew, state_dir, outcome)
                        continue
                    if existing:
                        # Said at default verbosity: exit 0 after compiling
                        # nothing reads as a rebuild (4.2.0-B3).
                        _log.ui(
                            f"{target.pkgbase}: nothing compiled; using the package file "
                            f"from an earlier build (`{rebuild_command([target.pkgbase])}` "
                            "compiles it again)"
                        )
                        outcome.built_pkg_files.extend(existing)
                        built_files_by_pkgbase[target.pkgbase] = list(existing)
                        outcome.built_pkgs.append(target.pkgbase)
                        build_sandbox.register_artifacts(existing)
                    else:
                        msg = (
                            f"makepkg reported already built but no matching "
                            f".pkg.tar found in {search_dir}"
                        )
                        _log.error(f"{target.pkgbase}: {msg}")
                        outcome.failed_pkgs.append(target.pkgbase)
                        _record_build_failure(state_dir, target, msg)
                except (RuntimeError, SystemExit) as e:
                    _log.error(f"Build failed for {target.pkgbase!r}: {e}")
                    outcome.failed_pkgs.append(target.pkgbase)
                    _record_build_failure(state_dir, target, e)
        _report_tally(_tick, outcome)
    # After the loop: inside it a non-empty failed_pkgs means a build has run
    # (init_session), and the tracker counts only the targets it was given.
    outcome.failed_pkgs.extend(outcome.dep_failed)

    # Post-build feedback: estimated vs actual (only when history existed).
    if _est_known:
        # The estimate sums package build times, which leave upkeep out.
        _upkeep_s = sum(r.duration_ms for r in timer.records
                        if r.name == build_sandbox.UPKEEP_PHASE) / 1000
        _actual = int(time.monotonic() - _actual_start - _upkeep_s)
        _log.ui(f"[SYSFORGE] {_estimate.format_estimate_vs_actual(_est_seconds, _actual)}")

    # Final bulk install: everything built this run except files the
    # just-in-time path already installed (re-running pacman -U on those
    # would only re-trigger hooks). ``install_failed`` accumulates across
    # both paths.
    if not install:
        _revert_uninstalled_state(state_dir, outcome.built_pkg_files, {
            n: prior_state[n] for t in targets if getattr(t, "adopt", True)
            for n in t.pkgnames if prior_state and n in prior_state})
        _ui_progress.phase(None)
        return outcome
    remaining = [f for f in outcome.built_pkg_files if f not in jit_handled]
    if remaining:
        _ui_progress.phase("installing built packages")
    with timer.phase("install"):
        installed_now, final_refused = install_built(
            remaining, always_install=requested, interactive=interactive,
            state_dir=state_dir,
        )
    not_installed.update(final_refused)
    outcome.built_pkg_files = jit_files + installed_now
    outcome.layout_findings = payload_layout.session_findings()
    _post_install_libllvm_check(outcome.built_pkg_files)
    if mesa_smoke:
        _post_install_mesa_smoke(outcome.built_pkg_files, state_dir)
    if not_installed:
        outcome.install_failed = True
        outcome.not_installed = not_installed_by_pkgbase(not_installed, {
            f: base for base, files in built_files_by_pkgbase.items() for f in files
        })
        _revert_uninstalled_state(state_dir, list(not_installed), prior_state)
    _ui_progress.phase(None)

    if cache_report:
        emit_session_report()

    return outcome

# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""
repair_core.py — rebuild broken packages, then check that they work (4.2.0-F6).

The one repair, behind ``sysforge repair``, ``doctor pkg --apply`` and the
check ``update`` makes after its own rebuilds. It is level 2 (§Philosophy
"Levels of use"): it builds through ``build_core.build_and_install`` and never
loads ``update``.

A repaired package stays with the tool that installed it. One sysforge has a
source-build record for keeps its profile and its record; any other is built
with the plain ``makepkg.conf`` flags and recorded nowhere
(``BuildTarget.adopt``), so another AUR helper goes on updating it.

The rebuild always compiles: a broken package's version hasn't changed, so its
earlier package file would only be installed again.
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

from sysforge import build_core, log
from sysforge.build_core import BuildOutcome, BuildTarget
from sysforge.primitives import linkage, pacman, repair_queue
from sysforge.primitives.build_state import BUILD_MODE_PACMAN, BuildState

_log = log.get_logger("REPAIR")


@dataclass
class RepairPlan:
    """What a repair will build, and why each package it can't build is out."""
    targets: list[BuildTarget] = field(default_factory=list)
    impossible: dict[str, str] = field(default_factory=dict)


@dataclass
class RepairResult:
    outcome: BuildOutcome
    #: pkgname -> what is still wrong with it, after the rebuilds.
    still_broken: dict[str, str] = field(default_factory=dict)


def describe(findings) -> str:
    """One line for a package's findings: the first, and how many more."""
    f = findings[0]
    text = f"{f.so} needs {f.soname}" if f.soname else f.message
    return text + (f" (and {len(findings) - 1} more)" if len(findings) > 1 else "")


def find_broken(pkgnames: Iterable[str] | None = None) -> dict[str, str]:
    """``{pkgname: what is wrong}`` for each of *pkgnames* (default: every
    package sysforge can rebuild) with a missing library or a dropped symbol.
    A name that isn't installed is not broken."""
    files = pacman.get_all_package_files()
    names = linkage.scope_packages() if pkgnames is None else set(pkgnames)
    found = linkage.broken_packages(names & files.keys(), files_by_pkg=files, symbols=True)
    return {name: describe(findings) for name, findings in found.items()}


def recheck(state_dir, pkgnames: Iterable[str]) -> dict[str, str]:
    """Scan *pkgnames* again, settle the queue with the result, and return the
    ones still broken."""
    names = set(pkgnames)
    broken = find_broken(names) if names else {}
    repair_queue.settle(state_dir, names, broken)
    return broken


def settle_after_build(state_dir, pkgnames: Iterable[str]) -> None:
    """Take each of *pkgnames* that works now off the queue, and name what is
    still waiting. ``build`` calls it: building doesn't add to its run."""
    queued = repair_queue.pending(state_dir)
    if not queued:
        return
    recheck(state_dir, set(pkgnames) & queued.keys())
    if waiting := sorted(repair_queue.pending(state_dir)):
        _log.ui(f"Still broken: {', '.join(waiting)}. Repair: "
                f"`{linkage.repair_command()}`")


def _pkgbuild_for(base: str, entry: dict, config: dict) -> Path:
    from sysforge.primitives.config import find_pkgbuild
    recorded = entry.get("pkgbuild_dir")
    if recorded and (Path(recorded) / "PKGBUILD").is_file():
        return Path(recorded) / "PKGBUILD"
    return find_pkgbuild(entry.get("origin_pkgbase") or base, config)


def plan(pkgnames: Iterable[str], *, state_dir, config: dict) -> RepairPlan:
    """One target per pkgbase of *pkgnames*, carrying the members installed.

    May clone a source that isn't on disk yet (``find_pkgbuild``).
    """
    bs = BuildState(state_dir)
    bases = {n: (f.get("%BASE%") or [n])[0]
             for n, f in pacman.get_all_package_fields("%BASE%").items()}
    members: dict[str, list[str]] = {}
    for name, base in sorted(bases.items()):
        members.setdefault(base, []).append(name)

    out = RepairPlan()
    done: set[str] = set()
    for name in sorted(set(pkgnames)):
        if name not in bases:
            out.impossible[name] = "not installed"
            continue
        base = bases[name]
        if base in done:
            continue
        done.add(base)
        entry = bs.get(name) or {}
        ours = entry.get("build_mode") not in (None, BUILD_MODE_PACMAN)
        owner = entry.get("owner_stage")
        if ours and owner:
            out.impossible[name] = f"`sysforge run {owner}` built it; run that again"
            continue
        try:
            path = _pkgbuild_for(base, entry if ours else {}, config)
            target = build_core.target_from_pkgbuild(path)
        except (OSError, RuntimeError) as e:
            out.impossible[name] = f"no PKGBUILD found: {e}"
            continue
        # The members installed, not all the PKGBUILD makes: a repair installs
        # nothing the user doesn't have.
        target.pkgnames = members[base]
        target.source = entry.get("source") if ours else None
        target.force_rebuild = True
        target.adopt = ours
        out.targets.append(target)
    return out


def run_plan(repair_plan: RepairPlan, *, config: dict, state_dir, args,
             sync_source: bool = True) -> RepairResult:
    """Build and install *repair_plan*'s targets, then check them again.

    *args* supplies the review flags (``resolve_review_policy``) and the log
    options, where the calling command has them.
    """
    from sysforge.primitives.config import load_repo_optin
    from sysforge.primitives.pipeline_state import (
        PipelineState, get_toolchain_fingerprint, get_toolchain_variant,
    )
    from sysforge.primitives.pkgbuild_review import resolve_review_policy

    names = {n for t in repair_plan.targets for n in t.pkgnames}
    if not repair_plan.targets:
        return RepairResult(BuildOutcome())
    ours = any(t.adopt for t in repair_plan.targets)
    pstate = PipelineState(state_dir) if ours else None
    review = resolve_review_policy(args, load_repo_optin(config)[0])
    outcome = build_core.build_and_install(
        repair_plan.targets,
        config=config,
        sync_source=sync_source,
        state_dir=state_dir,
        log_dir=Path(args.log_dir) if getattr(args, "log_dir", None) else None,
        active_variant=get_toolchain_variant(pstate) if pstate else None,
        toolchain_fingerprint=get_toolchain_fingerprint(pstate) if pstate else None,
        review=review.mode,
        review_trusted=review.trusted,
    )
    if outcome.aborted:
        return RepairResult(outcome)
    return RepairResult(outcome, recheck(state_dir, names))


def report(repair_plan: RepairPlan, result: RepairResult) -> int:
    """Print how the repair went; return the exit code: 0 only when every
    package it was asked to repair works."""
    for name, why in repair_plan.impossible.items():
        _log.ui(f"  not repaired: {name}: {why}")
    if result.outcome.aborted:
        return 2
    fixed = sorted({n for t in repair_plan.targets for n in t.pkgnames}
                   - result.still_broken.keys())
    failed = [*result.outcome.failed_pkgs, *result.outcome.not_installed,
              *result.outcome.review_refused, *result.outcome.review_skipped]
    for base, why in result.outcome.review_refused.items():
        _log.ui(f"  not repaired: {base}: refused at review: {why}")
    if fixed and not failed:
        _log.ui(f"Repaired: {', '.join(fixed)}")
    for name, why in sorted(result.still_broken.items()):
        _log.ui(f"  still broken: {name}: {why}")
    return 1 if result.still_broken or repair_plan.impossible or failed else 0

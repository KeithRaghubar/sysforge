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
from sysforge.primitives import deep_scan, linkage, pacman, prepared_repairs, repair_queue
from sysforge.primitives.build_state import BUILD_MODE_PACMAN, BuildState
from sysforge.primitives.prepared_repairs import Prepared
from sysforge.primitives.version import vercmp

_log = log.get_logger("REPAIR")


@dataclass
class RepairPlan:
    """What a repair will build, and why each package it can't build is out."""
    targets: list[BuildTarget] = field(default_factory=list)
    impossible: dict[str, str] = field(default_factory=dict)
    #: pkgbase -> its package files, built earlier by ``prepare`` and still
    #: fit to install. These targets aren't built again.
    prepared: dict[str, list[Path]] = field(default_factory=dict)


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
    package sysforge can rebuild) that can't run as it should.
    A name that isn't installed is not broken."""
    files = pacman.get_all_package_files()
    names = linkage.scope_packages() if pkgnames is None else set(pkgnames)
    found = deep_scan.broken_packages(names & files.keys(), files_by_pkg=files)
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
        _log.ui(f"{log.red('Still broken:')} {', '.join(waiting)}. Repair: "
                f"`{linkage.repair_command()}`")


def _pkgbuild_for(base: str, entry: dict, config: dict) -> Path:
    from sysforge.primitives.config import find_pkgbuild
    recorded = entry.get("pkgbuild_dir")
    if recorded and (Path(recorded) / "PKGBUILD").is_file():
        return Path(recorded) / "PKGBUILD"
    return find_pkgbuild(entry.get("origin_pkgbase") or base, config)


def _usable(base: str, prep: Prepared) -> list[Path]:
    """The files of a background build that can be installed now: unchanged,
    built for the versions installed, and not broken themselves."""
    installed = pacman.get_all_installed_packages()
    if any(installed.get(n) != v for n, v in prep.installed.items()) or not prep.intact():
        return []
    files = [Path(f) for f in sorted(prep.files)]
    if unfit := deep_scan.broken_archives(files):
        _log.info(f"{base}: the build prepared earlier no longer fits "
                  f"({describe(next(iter(unfit.values())))}); building it again")
        return []
    return files


def _why_not_prepare(target: BuildTarget, entry: dict, bs: BuildState,
                     config: dict) -> str | None:
    """Why *target* can't be built unattended and without root, or None.

    Only the exact source last accepted at review counts: the PKGBUILD's
    commit, and the upstream code it was last built from.
    """
    from sysforge.primitives import build_sandbox, git_ops, vcs_pkgver
    from sysforge.primitives.config import load_conflict_groups
    from sysforge.primitives.flag_drift import current_sandboxed
    from sysforge.primitives.pkgbuild_review import head_commit

    directory = Path(target.pkgbuild_path).parent
    reviewed = bs.reviewed_commit(target.pkgbase, target.pkgnames)
    if reviewed is None:
        return "you have not reviewed its PKGBUILD with sysforge yet"
    if head_commit(directory) != reviewed:
        return "its PKGBUILD changed since you last reviewed it"
    if git_ops.has_uncommitted_edits(directory):
        return "its PKGBUILD has uncommitted edits"
    if why := vcs_pkgver.why_source_can_move(directory, entry.get("built_upstream_commit")):
        return why
    policy = build_sandbox.get_policy()
    sandboxed = (current_sandboxed(entry, config, load_conflict_groups(), policy)
                 if target.adopt else policy.enabled)
    if sandboxed is not False:
        return "it builds in the sandbox, which needs root"
    missing = pacman.filter_missing_deps(pacman.collect_builddeps([target.pkgbuild_path]))
    if missing:
        return f"it needs {', '.join(sorted(missing))} installed to build"
    return None


def _prepare_one(target: BuildTarget, *, config: dict, state_dir, args) -> dict[str, str]:
    """Build *target* and return its installable files with their digests.
    Raises ``RuntimeError`` saying why there are none."""
    outcome = _build([target], config=config, state_dir=state_dir, args=args,
                     sync_source=False, install=False, extra_flags=["--holdver"])
    if target.pkgbase not in outcome.built_pkgs:
        raise RuntimeError("it no longer builds; see `sysforge log " + target.pkgbase + "`")
    installed = pacman.get_all_installed_packages()
    files, _ = pacman.filter_pkgs_to_installed(outcome.built_pkg_files, set(target.pkgnames))
    for file in files:
        name = pacman.read_pkgname_from_file(file)
        version = file.name.removeprefix(f"{name}-").rsplit("-", 1)[0]
        if name in installed and vercmp(version, installed[name]) < 0:
            raise RuntimeError(f"it built {version}, older than the installed {installed[name]}")
    if not files:
        raise RuntimeError("the build made none of the installed packages")
    if unfit := deep_scan.broken_archives(files):
        raise RuntimeError(f"rebuilt, {describe(next(iter(unfit.values())))} still")
    return {str(f): prepared_repairs.sha256(f) for f in files}


def prepare(repair_plan: RepairPlan, *, config: dict, state_dir, args) -> dict[str, Prepared]:
    """Build *repair_plan*'s targets and install nothing (4.2.0-F5); record and
    return what each pkgbase got. A build already prepared is kept.

    Targets are built one at a time against what is installed now.
    """
    installed = pacman.get_all_installed_packages()
    bs = BuildState(state_dir)
    results: dict[str, Prepared] = {}
    for name, why in repair_plan.impossible.items():
        results[name] = Prepared({name: installed.get(name, "")}, why_not=why)
    known = prepared_repairs.load()
    for target in repair_plan.targets:
        base = target.pkgbase
        if base in repair_plan.prepared:
            results[base] = known[base]
            continue
        versions = {n: installed[n] for n in target.pkgnames if n in installed}
        entry = next((e for n in target.pkgnames if (e := bs.get(n))), {})
        why = _why_not_prepare(target, entry, bs, config)
        files: dict[str, str] = {}
        if why is None:
            try:
                files = _prepare_one(target, config=config, state_dir=state_dir, args=args)
            except RuntimeError as e:
                why = str(e)
        results[base] = Prepared(versions, files, why or "")
        # After each: a later target can run for an hour or be stopped.
        prepared_repairs.save(prepared_repairs.load() | results)
    prepared_repairs.save(results)
    return results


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
    known = prepared_repairs.load()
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
        prep = known.get(target.pkgbase)
        if prep is not None and prep.files and (files := _usable(target.pkgbase, prep)):
            out.prepared[target.pkgbase] = files
    return out


def _build(targets: list[BuildTarget], *, config: dict, state_dir, args,
           sync_source: bool, **options) -> BuildOutcome:
    from sysforge.primitives.config import load_repo_optin
    from sysforge.primitives.pipeline_state import (
        PipelineState, get_toolchain_fingerprint, get_toolchain_variant,
    )
    from sysforge.primitives.pkgbuild_review import resolve_review_policy

    pstate = PipelineState(state_dir) if any(t.adopt for t in targets) else None
    review = resolve_review_policy(args, load_repo_optin(config)[0])
    return build_core.build_and_install(
        targets,
        config=config,
        sync_source=sync_source,
        state_dir=state_dir,
        log_dir=Path(args.log_dir) if getattr(args, "log_dir", None) else None,
        active_variant=get_toolchain_variant(pstate) if pstate else None,
        toolchain_fingerprint=get_toolchain_fingerprint(pstate) if pstate else None,
        review=review.mode,
        review_trusted=review.trusted,
        **options,
    )


def _install_prepared(repair_plan: RepairPlan, state_dir) -> dict[str, str]:
    """Install the builds prepared earlier; ``{pkgbase: why}`` for the ones
    pacman refused."""
    base_of = {f: base for base, files in repair_plan.prepared.items() for f in files}
    _, refused = build_core.install_built(list(base_of), state_dir=state_dir)
    prepared_repairs.discard(repair_plan.prepared)
    return build_core.not_installed_by_pkgbase(refused, base_of)


def run_plan(repair_plan: RepairPlan, *, config: dict, state_dir, args,
             sync_source: bool = True, show_estimate: bool = True) -> RepairResult:
    """Install what was prepared earlier, build and install the rest, then
    check every package again.

    *args* supplies the review flags (``resolve_review_policy``) and the log
    options, where the calling command has them. ``show_estimate`` as in
    ``build_and_install``.
    """
    names = {n for t in repair_plan.targets for n in t.pkgnames}
    if not names:
        return RepairResult(BuildOutcome())
    # Before the build: another broken package may need one of these to build.
    refused = _install_prepared(repair_plan, state_dir) if repair_plan.prepared else {}
    to_build = [t for t in repair_plan.targets if t.pkgbase not in repair_plan.prepared]
    outcome = (_build(to_build, config=config, state_dir=state_dir, args=args,
                      sync_source=sync_source, show_estimate=show_estimate)
               if to_build else BuildOutcome())
    outcome.not_installed = refused | outcome.not_installed
    if outcome.aborted:
        return RepairResult(outcome)
    return RepairResult(outcome, recheck(state_dir, names))


def report(repair_plan: RepairPlan, result: RepairResult) -> int:
    """Print how the repair went; return the exit code: 0 only when every
    package it was asked to repair works."""
    for name, why in repair_plan.impossible.items():
        _log.ui(f"  {log.red('not repaired:')} {name}: {why}")
    if result.outcome.aborted:
        return 2
    fixed = sorted({n for t in repair_plan.targets for n in t.pkgnames}
                   - result.still_broken.keys())
    failed = [*result.outcome.failed_pkgs, *result.outcome.not_installed,
              *result.outcome.review_refused, *result.outcome.review_skipped]
    for base, why in result.outcome.review_refused.items():
        _log.ui(f"  {log.red('not repaired:')} {base}: refused at review: {why}")
    if fixed and not failed:
        _log.ui(f"{log.green('Repaired:')} {', '.join(fixed)}")
    for name, why in sorted(result.still_broken.items()):
        _log.ui(f"  {log.red('still broken:')} {name}: {why}")
    return 1 if result.still_broken or repair_plan.impossible or failed else 0

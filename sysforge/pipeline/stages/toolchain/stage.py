# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""
toolchain/stage.py — the ``ToolchainStage`` entry point.

Deliberately thin. This module holds the stage's *sequencing* — the order the
gates, passes, verification and registration run in, and the branch between the
GCC (register-only) and LLVM (build) paths — and delegates every step to the
sibling module that owns it.

Read this file to learn what the toolchain stage does; read the siblings to
learn how each step works.
"""
from pathlib import Path
import contextlib

from sysforge.pipeline.stages.base import Stage
from sysforge.primitives import build_sandbox
from sysforge.primitives import sudo_session
from sysforge.primitives import toolchain_safety
from sysforge.primitives.stage_sentinel import Recovery, sentinel_scope

from sysforge.pipeline.stages.toolchain import (
    build,
    config,
    constants,
    gates,
    identity,
    install,
    measure,
    pkgbuilds,
    verify,
)

from sysforge.pipeline.state import resolve_state_dir
from sysforge.primitives import pacman
from sysforge.primitives.build_state import BuildState, toolchain_members
from sysforge.primitives.llvm_targets import resolve_or_detect_llvm_targets
from sysforge.primitives import config as prim_config
from sysforge.primitives import prompt
from sysforge.primitives import stage_timings
from sysforge.ui import progress
from sysforge import log

_log = log.get_logger("TOOLCHAIN")


# ---------------------------------------------------------------------------
# Stage
# ---------------------------------------------------------------------------


def healable_drift_line(message: str, *, queued: bool) -> str:
    """Gate 3's line for a healable std:: re-export drift.

    Only promises the consumer rebuild when one is queued: with
    ``rebuild_soname_consumers = off`` (or the rebuild declined) nothing is,
    so the line points at the manual rebuild (3.5.0-B98).
    """
    if queued:
        return f"Gate 3: std:: re-export drift (healable by the queued consumer rebuild): {message}"
    return ("Gate 3: std:: re-export drift, and no consumer rebuild is queued; "
            f"rebuild the consumer yourself with `sysforge build <pkg> --rebuild -si`: {message}")


class ToolchainStage(Stage):
    name = "toolchain"
    description = "LLVM/GCC toolchain build"
    depends_on = ["reconfigure"]
    makepkg_bearing = True
    reports_changes = True

    # "Before" side of the F26 identity block. A class attribute, not a
    # constructor field: stages/__init__.py instantiates every stage once at
    # import, so this instance is effectively a module-level singleton.
    _identity_before: identity.ToolchainIdentity | None = None

    def change_extras(self, sysforge_config, state, options):
        """Toolchain identity + flag delta (2.6.1-F26). Advisory; never raises."""
        from sysforge.primitives.change_report import ExtraBlock

        blocks = []
        if self._identity_before is not None:
            lines = identity.toolchain_identity_lines(
                self._identity_before, identity.probe_toolchain_identity(state, options)
            )
            if lines:
                blocks.append(ExtraBlock(label="Toolchain:", lines=lines))
        return blocks

    def run(self, sysforge_config, state, options):
        self._identity_before = identity.probe_toolchain_identity(state, options)
        # Parsed once, here, into a frozen dataclass (3.2.0-F6): defaults
        # applied in one place, so no downstream read can invent its own.
        tcfg = config.load()
        if tcfg is not None:
            tcfg = tcfg.with_run_overrides(options)
        if tcfg is None or not tcfg.enabled:
            _log.ui(
                "toolchain.toml absent or disabled: stage is a no-op"
            )
            # Clear any prior cc/cxx/ld result so downstream stages
            # (packages, kernel) don't keep using stale toolchain
            # overrides from a previous enabled run.
            if state.get_stage_result("toolchain"):
                state.set_stage_result("toolchain", {})
                try:
                    state.save()
                except PermissionError:
                    _log.warn(
                        "Cannot write state: stale toolchain result will persist",
                    )
            return

        compiler = tcfg.compiler
        config.warn_retired_keys(tcfg)

        # GCC path: never build from source. Register system gcc paths so
        # downstream stages (packages, kernel) pick them up; stock gcc-libs
        # from pacman/base-devel provides the runtime. This is intentionally
        # the only behaviour for compiler="gcc" — sysforge does not own a
        # GCC build path (no meaningful performance gain, error-prone, and
        # base-devel already covers it).
        if compiler == "gcc":
            cc, cxx, ld = identity.compiler_paths("gcc")
            _log.ui(
                f"Compiler: gcc; registering system paths (no build): cc={cc}  cxx={cxx}",
            )
            state.set_stage_result(
                "toolchain", {"cc": cc, "cxx": cxx, "variant": "gcc"}
            )
            try:
                state.save()
            except PermissionError:
                _log.warn(
                    "Cannot write state: toolchain results will not be checkpointed",
                )
            identity.propagate_default_toolchain(compiler, options)
            return

        # skip_build (LLVM only): register clang paths without building.
        # The variant is the installed clang's own, from its build record, so
        # downstream conditionals see the actual compiler, not just the
        # stage's current action.
        if tcfg.skip_build:
            cc, cxx, ld = identity.compiler_paths(compiler)
            variant = identity.installed_variant(resolve_state_dir(options.state_dir)[0])
            _log.ui(
                f"skip_build=true; skipping build, registering {compiler} "
                f"(variant={variant}): cc={cc}  cxx={cxx}",
            )
            result = {"cc": cc, "cxx": cxx, "variant": variant}
            if ld is not None:
                result["ld"] = ld
            state.set_stage_result("toolchain", result)
            try:
                state.save()
            except PermissionError:
                _log.warn(
                    "Cannot write state: toolchain results will not be checkpointed",
                )
            identity.propagate_default_toolchain(compiler, options)
            return

        # Nothing above reads the package lists; everything below does.
        config.require_merged_lists(tcfg)

        # Repo-install path: when packages.toml [build] repo_mode is "pacman",
        # honor the user's package-sourcing preference and pull the stock LLVM
        # suite from the repos instead of compiling it.
        if config.resolve_packages_repo_mode(sysforge_config) == prim_config.REPO_MODE_PACMAN:
            self._install_stock(state, options, tcfg)
            return

        # From source. The stage counts its own steps on the bar (3.5.0-F6):
        # a predicted plan, refined once the PKGBUILDs resolve and corrected
        # by each step() as the run goes, with an ETA from recorded durations.
        timings_dir = resolve_state_dir(options.state_dir)[0]
        with progress.steps("toolchain", planned_steps(tcfg, options),
                            expected=stage_timings.expected(timings_dir, "toolchain"),
                            on_done=step_recorder(timings_dir, options)):
            progress.step("preflight")
            self._build_from_source(sysforge_config, state, options, tcfg)

    def _install_stock(self, state, options, tcfg):
        """Install the stock LLVM suite from the repos and register it.

        A sysforge build already installed at the repo's version is replaced
        too, with every other member the stage built: leaving clang-libs behind
        would pair a sysforge libclang-cpp with the stock libLLVM (4.0.1-F7).
        """
        suite = list(tcfg.packages)
        state_dir = resolve_state_dir(options.state_dir)[0]
        tracked = toolchain_members(BuildState(state_dir).all_packages(), suite)
        installed = set(pacman.get_all_installed_packages()) if tracked else set()
        replaced = [n for n in tracked if n in installed]
        names = list(dict.fromkeys([*suite, *replaced]))
        cc, cxx, ld = identity.compiler_paths(tcfg.compiler)
        _log.ui(
            f"repo_mode=pacman; installing {len(names)} LLVM "
            f"package(s) from repo (no build): {' '.join(names)}",
        )
        if replaced:
            _log.ui(f"replacing sysforge's builds of: {' '.join(replaced)}")
        if options.dry_run:
            _log.ui(f"[dry-run] would install from repo: {' '.join(names)}")
        else:
            # sudo must be usable before the sentinel goes down, or a
            # declined prompt leaves a recovery for an install that never
            # ran (3.5.0-B75, as 3.5.0-B30 for the from-source install).
            if not sudo_session.authenticate():
                raise RuntimeError(
                    "[TOOLCHAIN] sudo was not authorized, so nothing was "
                    "installed; rerun: sysforge run toolchain")
            # Install is the mutation window — wrap in the sentinel so an
            # interrupted/failed install blocks the next run with a recovery
            # command.
            with sentinel_scope(
                options.state_dir,
                "toolchain",
                recovery=Recovery.pacman_sync(names),
                retry_cmd="sysforge run toolchain",
                compiler=tcfg.compiler,
            ):
                pacman.install_repo_pkgs(names, needed=not replaced)
                # Records of builds that are gone, installed or not: pacman
                # owns the suite now.
                if tracked:
                    bs = BuildState(state_dir)  # re-read: the install ran hooks
                    for name in tracked:
                        bs.delete(name)
                    bs.save()
        result = {"cc": cc, "cxx": cxx, "variant": constants.VARIANT}
        if ld is not None:
            result["ld"] = ld
        state.set_stage_result("toolchain", result)
        try:
            state.save()
        except PermissionError:
            _log.warn(
                "Cannot write state: toolchain results will not be checkpointed",
            )
        identity.propagate_default_toolchain(tcfg.compiler, options)

    def _build_from_source(self, sysforge_config, state, options, tcfg):
        """Resolve, gate, build, audit, install and verify the LLVM suite."""
        compiler = tcfg.compiler
        all_names = list(tcfg.packages)
        cc, cxx, ld = identity.compiler_paths(compiler)
        _log.ui(f"Compiler: {compiler}  |  Packages: {len(all_names)}")

        # Resolve PKGBUILDs for all packages. Sync through SourceSyncScheduler
        # unless --no-update was passed; --cleansrc[/-force] forces the sync
        # path even with --no-update so an explicit purge isn't silently
        # skipped.
        try:
            pkgbuild_map = pkgbuilds.resolve_all_pkgbuilds(
                all_names, sysforge_config,
                update=not options.no_update,
                cleansrc=getattr(options, "cleansrc", False),
                cleansrc_force=getattr(options, "cleansrc_force", False),
                dry_run=options.dry_run,
            )
        except pkgbuilds.CheckoutsMissing as missing:
            _log.ui(f"[dry-run] would clone {', '.join(missing.pkgbases)}; the preview "
                    "stops here, since the rest of the plan reads their PKGBUILDs")
            return

        # LLVM safety pre-flight: refuse-by-default on dirty/diverged trees.
        # Strict mode is rule-driven from sysforge.toml [safety]; the CLI
        # --allow-dirty-llvm flag bypasses it.
        pkgbuilds.run_llvm_preflight(all_names, sysforge_config, options)

        # What the install step puts on the system, and so what the snapshot
        # must be able to roll back: the configured names plus every installed
        # member of the PKGBUILDs being built (lldb, libclc, … from llvm).
        install_set = pkgbuilds.install_names(pkgbuild_map)

        pkgbuilds.show_resolution_table(pkgbuild_map)
        pkgbuilds.show_version_changes(pkgbuild_map)

        # Capture the prior-good install set BEFORE any mutation so it can be
        # restored offline if Gate 3 (post-install verify) fails. Cheap pacman
        # cache lookup; safe in dry-run (read-only).
        snapshot = gates.snapshot_suite(
            pkgbuild_map, extra_names=install_set,
        )

        # B1: consolidated resolution summary — one labelled block plus the
        # readable core of a --dry-run preview (kernel parity).
        gates.log_toolchain_resolution_summary(
            compiler=compiler, variant=constants.VARIANT, pkgbuild_map=pkgbuild_map,
            tcfg=tcfg, options=options, snapshot=snapshot,
        )

        # Gate 1 — cheap pre-build preflight. Hard-fails (overridable) on
        # definite-failure conditions BEFORE any build time is spent; dry-run
        # downgrades bricks to warnings.
        gates.gate1_preflight(
            tcfg.lib32_pkgs, pkgbuild_map, options, tcfg, snapshot=snapshot,
        )

        # Pre-build soname gate: if the about-to-be-built libLLVM bumps the
        # soname, warn + list the installed consumers that would break and
        # (per gates.rebuild_soname_consumers mode) require approval up front. The
        # captured consumers are rebuilt after Gate 3 so there is no
        # post-install shock. Returns [] when nothing changes / dry-run / off.
        soname_consumers = gates.gate_soname_consumers(
            pkgbuild_map, all_names, options, tcfg,
        )
        progress.plan_steps(planned_steps(
            tcfg, options, consumers=bool(soname_consumers))[1:])

        # Prompt for confirmation (interactive only; --yes answers it)
        if prompt.is_interactive() and not (options.dry_run or options.yes):
            pkgbuilds.confirm_or_abort(
                options.state_dir, standalone=bool(getattr(options, "standalone", False)))

        # Advisory lock around the whole build → audit → snapshot → install
        # window, mirroring the kernel stage's kernel-build.lock, so two
        # concurrent `sysforge run toolchain` runs can't clobber each other's
        # build trees. Skipped in dry-run (the lock file would be a side effect).
        state_dir = resolve_state_dir(options.state_dir)[0]
        _lock = contextlib.nullcontext() if options.dry_run else build.suite_lock(state_dir)
        with _lock:
            # Build WITHOUT installing. The build mutates nothing, so it runs
            # OUTSIDE the sentinel; a failure leaves no sentinel behind
            # (matches kernel). Exempt from the build sandbox (4.0.0-B10), but
            # only here: the soname-consumer rebuild after Gate 3 builds
            # ordinary packages and keeps sandbox_builds.
            progress.step("build")
            with build_sandbox.suppressed():
                build.build_suite(pkgbuild_map, options)

            # Gate 2 — pre-install ABI-hazard audit, OUTSIDE the
            # sentinel: an unhealable brick aborts here leaving nothing installed
            # and no sentinel, keeping the live toolchain intact. A healable
            # std:: re-export drift returns the libLLVM consumers to rebuild
            # after Gate 3 (same machinery as a soname bump).
            progress.step("audit")
            abi_consumers = gates.gate2_audit(
                pkgbuild_map, all_names, options, tcfg, dry_run=options.dry_run,
            )

            # Members this install adds (clang-libs, the first run after clang
            # 23.1.3-4): rollback removes them first, and the stored recovery
            # cannot, so it reinstalls from the repos (3.5.0-B146).
            added = () if options.dry_run else gates.install_adds(pkgbuild_map, install_set)

            # sudo must be usable before the sentinel goes down: an unanswered
            # prompt means nothing ran, and a sentinel left for it would offer
            # a recovery that replaces the live toolchain (3.5.0-B30).
            progress.step("install")
            retry = "sysforge run toolchain"
            if not options.dry_run and not sudo_session.authenticate():
                raise RuntimeError(
                    "[TOOLCHAIN] sudo was not authorized, so nothing was "
                    f"installed; rerun: {retry}")

            # Install + post-install verify are the mutation window — wrap them
            # in the sentinel so an interrupted/failed install blocks the next
            # run with a recovery command. CleanExitRequested → RuntimeError
            # translation (with retry_cmd + the recovery) happens inside
            # sentinel_scope. See primitives/stage_sentinel.py.
            # A dry run writes no sentinel (3.5.0-B74), as it takes no lock.
            install_scope = (
                contextlib.nullcontext()
                if options.dry_run
                else sentinel_scope(
                    options.state_dir,
                    "toolchain",
                    recovery=gates.snapshot_recovery(snapshot, added=added),
                    retry_cmd=retry,
                    compiler=compiler,
                )
            )
            with install_scope as sentinel:
                if options.dry_run:
                    _log.ui("[dry-run] would install built toolchain and verify")
                else:
                    progress.phase(f"installing {len(install_set)} packages")
                    install.install_suite(pkgbuild_map, install_set)

                # Gate 3 — post-install verify (H). On failure, auto-restore the
                # prior-good toolchain from the snapshot (offline pacman -U):
                #   restore OK   → live /usr is whole again → clear sentinel + raise.
                #   restore FAIL → keep sentinel (recovery_cmd = snapshot restore).
                #
                # expected_targets is the *actually resolved* LLVM_TARGETS_TO_BUILD
                # the build patched in (resolve_or_detect_llvm_targets — the same
                # value makepkg_wrapper used), NOT just toolchain.toml [llvm]
                # targets. On an autodetect host that key is unset, so the old
                # `tcfg[...]` form resolved to None and skipped check #3 entirely —
                # the gap that let a target-reduced libLLVM install unverified.
                expected_targets = resolve_or_detect_llvm_targets(
                    config.TOOLCHAIN_PATH, state_dir / "hardware_profile.toml",
                )
                progress.step("verify")
                if not options.dry_run:
                    progress.phase("LLVM suite checks")
                    issues = list(
                        verify.verify_llvm_install(expected_targets=expected_targets)
                    )
                    progress.phase("installed libLLVM consumers")
                    # Consumer sufficiency vs the NOW-INSTALLED libLLVM (graphics
                    # globs + every installed libLLVM consumer, 3.5.0-B14). An
                    # *unhealable* dropped backend an installed consumer imports
                    # is folded into `issues` so the same
                    # snapshot auto-restore fires while rollback is still armed
                    # (inside the sentinel). *Healable* std:: re-export misses are
                    # EXPECTED here (mesa is not rebuilt until after Gate 3): they
                    # must NOT trip rollback, or we would revert the very libLLVM
                    # the post-Gate-3 consumer rebuild is about to make coherent.
                    # The batch's own members (lldb, libclc, ...) were just
                    # replaced: they are not stale consumers (3.5.0-B20).
                    shipped = toolchain_safety.shipped_pkgnames(
                        install.collect_packages(pkgbuild_map)
                    )
                    for f in toolchain_safety.check_installed_consumer_symbols(
                        exclude=shipped,
                    ):
                        if f.healable:
                            _log.ui(healable_drift_line(
                                f.message,
                                queued=bool(soname_consumers or abi_consumers)))
                        else:
                            issues.append(f.message)
                    if issues:
                        _log.warn("Gate 3: post-install LLVM verification failed:")
                        for issue in issues:
                            _log.warn(f"  - {issue}")
                        _log.warn("Attempting automatic rollback to the prior-good toolchain…")
                        progress.phase("rolling back to the prior toolchain")
                        if gates.rollback_to_snapshot(snapshot, added=added):
                            # Live /usr restored — the system is whole, so clear
                            # the sentinel and raise (nothing to recover at next run).
                            if sentinel is not None:  # None only under --dry-run
                                sentinel.clear()
                            raise RuntimeError(
                                "[TOOLCHAIN] Built toolchain failed Gate-3 verification; "
                                "the prior toolchain was restored from the pacman cache. "
                                "Investigate the build (see findings above) before retrying."
                            )
                        # Restore failed / snapshot incomplete — leave the
                        # sentinel in place with the snapshot recovery command.
                        raise RuntimeError(
                            "[TOOLCHAIN] Built toolchain failed Gate-3 verification AND "
                            "automatic rollback could not complete. The live toolchain may "
                            "be inconsistent. Stage sentinel left in place; restore with: "
                            f"{gates.snapshot_recovery_cmd(snapshot, added=added)}"
                        )
        # Toolchain is installed and Gate-3-verified. Rebuild the libLLVM
        # consumers so the live system is left coherent: the pre-build soname
        # gate's set (re-link the new soname) merged with Gate 2's same-soname
        # std:: re-export drift set (re-link std:: to libstdc++). OUTSIDE the
        # sentinel — a consumer rebuild failure must not roll back the intended
        # toolchain bump; it surfaces as an actionable error instead.
        rebuild_consumers = sorted(set(soname_consumers) | set(abi_consumers))
        if rebuild_consumers and not options.dry_run:
            progress.step("consumers")
            gates.rebuild_soname_consumers(rebuild_consumers, sysforge_config, options, state)

        # Write compiler paths + variant to pipeline state for downstream
        # stages. ``variant`` is the canonical signal consumers read via
        # ``state.get_toolchain_variant`` — do not derive it from the cc path.
        result = {"cc": cc, "cxx": cxx, "variant": constants.VARIANT, "ld": ld}
        state.set_stage_result("toolchain", result)
        try:
            state.save()
        except PermissionError:
            _log.warn(
                "Cannot write state: toolchain results will not be checkpointed",
            )

        # Installed + Gate-3-verified: sync the profile default to the configured
        # compiler (outside the sentinel, on success only — a failed build above
        # returns/raises before here, so the default never flips to an
        # uninstalled llvm).
        identity.propagate_default_toolchain(compiler, options)

        _log.ui(
            f"Toolchain stage complete. cc={cc}  cxx={cxx}"
            + (f"  ld={ld}" if ld else ""),
        )

        # A from-source toolchain is installed and Gate-3-verified: point at
        # the bench, or run it under [bench] after_build (3.4.0-F11). Outside
        # the sentinel and never raising, so a bench that cannot run leaves the
        # install untouched.
        if tcfg.bench_after_build and not options.dry_run:
            progress.step("bench")
        measure.after_install(tcfg, options)


def step_recorder(timings_dir: Path, options):
    """``on_done`` for the stage's steps: record each into stage_timings, or
    ``None`` under ``--dry-run``, whose seconds-long steps would teach the ETA
    that an hour-long build takes a moment."""
    return stage_timings.recorder(timings_dir, "toolchain", dry_run=options.dry_run)


def planned_steps(tcfg, options, *, consumers: bool = False) -> list[str]:
    """The steps a from-source run is expected to take, in order (3.5.0-F6).

    A prediction for the bar's count and ETA: ``progress.step`` drops a planned
    step the run skips and inserts one it did not foresee, so a wrong guess
    costs a moment of a wrong total, never a wrong step name.
    """
    steps = ["preflight", "build", "audit", "install", "verify"]
    if consumers:
        steps.append("consumers")
    if tcfg.bench_after_build and not options.dry_run:
        steps.append("bench")
    return steps

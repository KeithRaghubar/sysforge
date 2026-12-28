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
from sysforge.primitives import build_fingerprint
from sysforge.primitives import build_sandbox
from sysforge.primitives import sudo_session
from sysforge.primitives import toolchain_safety
from sysforge.primitives.makepkg_pgo import resolve_pgo_store
from sysforge.primitives.stage_sentinel import Recovery, sentinel_scope

from sysforge.pipeline.stages.toolchain import (
    bolt,
    config,
    gates,
    identity,
    measure,
    pgo,
    pkgbuilds,
    profdata,
    verify,
)

from sysforge.primitives import pacman
from sysforge.primitives import config as prim_config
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
        # Whether BOLT applied, at the end where it is read (4.0.1-B9).
        if (bolt_outcome := bolt.outcome()) is not None:
            blocks.append(ExtraBlock(label="BOLT:", lines=[bolt_outcome]))
        return blocks

    def run(self, sysforge_config, state, options):
        bolt.reset_outcome()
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

        config.warn_deprecated_flags(options)
        compiler = tcfg.compiler
        pgo_enabled = tcfg.pgo_enabled
        # resolve_pgo_store owns its own precedence and takes the whole table.
        pgo_store = resolve_pgo_store(tcfg.raw)

        # --bolt-only / --install-only act on what a PGO LLVM run left; refuse
        # any other configuration before a register-only path returns quietly.
        no_build = gates.no_build_mode(options)
        if no_build and not (compiler == "llvm" and pgo_enabled and not tcfg.skip_build):
            raise RuntimeError(
                f"[TOOLCHAIN] {no_build} needs the PGO LLVM toolchain "
                '(toolchain.toml compiler = "llvm", [pgo] enabled, no skip_build): '
                "it uses what a PGO run left")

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
        # Variant reflects on-disk clang provenance (pgo_llvm if a profdata
        # + version sidecar pair is present, else stock_llvm) so downstream
        # conditionals see the actual installed compiler, not just the
        # stage's current action.
        if tcfg.skip_build:
            cc, cxx, ld = identity.compiler_paths(compiler)
            variant = profdata.resolve_skip_build_variant(pgo_store)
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

        # Repo-install path (LLVM, PGO off): when packages.toml [build]
        # repo_mode is "pacman", honor the user's package-sourcing preference
        # and pull the stock LLVM suite from the repos instead of compiling it.
        # PGO is deliberately excluded — a profiled toolchain is the point of
        # enabling PGO and has no repo artifact, so PGO always builds from
        # source regardless of repo_mode.
        if not pgo_enabled and (
            config.resolve_packages_repo_mode(sysforge_config) == prim_config.REPO_MODE_PACMAN
        ):
            self._install_stock(state, options, tcfg)
            return

        # From source. The stage counts its own steps on the bar (3.5.0-F6):
        # a predicted plan, refined once the PKGBUILDs resolve and corrected
        # by each step() as the run goes, with an ETA from recorded durations.
        from sysforge.pipeline.state import resolve_state_dir

        timings_dir = resolve_state_dir(options.state_dir)[0]
        with progress.steps("toolchain", planned_steps(tcfg, options, no_build),
                            expected=stage_timings.expected(timings_dir, "toolchain"),
                            on_done=step_recorder(timings_dir, options)):
            progress.step("preflight")
            self._build_from_source(sysforge_config, state, options, tcfg, no_build)

    def _install_stock(self, state, options, tcfg):
        """Install the stock LLVM suite from the repos and register it.

        A sysforge build already installed at the repo's version is replaced
        too, with every other member the stage built: leaving clang-libs behind
        would pair a sysforge libclang-cpp with the stock libLLVM (4.0.1-F7).
        """
        from sysforge.pipeline.state import resolve_state_dir
        from sysforge.primitives.build_state import BuildState, toolchain_members

        suite = [*tcfg.pgo_pkgs, *tcfg.non_pgo_pkgs, *tcfg.lib32_pkgs]
        state_dir = resolve_state_dir(options.state_dir)[0]
        tracked = toolchain_members(BuildState(state_dir).all_packages(), suite)
        installed = set(pacman.get_all_installed_packages()) if tracked else set()
        replaced = [n for n in tracked if n in installed]
        names = list(dict.fromkeys([*suite, *replaced]))
        cc, cxx, ld = identity.compiler_paths(tcfg.compiler)
        _log.ui(
            f"repo_mode=pacman, PGO off; installing {len(names)} LLVM "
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
                pgo=False,
            ):
                pacman.install_repo_pkgs(names, needed=not replaced)
                # Records of builds that are gone, installed or not: pacman
                # owns the suite now.
                if tracked:
                    bs = BuildState(state_dir)  # re-read: the install ran hooks
                    for name in tracked:
                        bs.delete(name)
                    bs.save()
        result = {"cc": cc, "cxx": cxx, "variant": "stock_llvm"}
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

    def _build_from_source(self, sysforge_config, state, options, tcfg, no_build):
        """Resolve, gate, build, audit, install and verify the LLVM suite."""
        compiler = tcfg.compiler
        pgo_enabled = tcfg.pgo_enabled
        staging1, staging, staging3 = tcfg.staging1, tcfg.staging, tcfg.staging3
        pgo_store = resolve_pgo_store(tcfg.raw)
        bolt_only = no_build == "--bolt-only"

        pgo_pkgs, non_pgo_pkgs, lib32_pkgs = (
            list(tcfg.pgo_pkgs), list(tcfg.non_pgo_pkgs), list(tcfg.lib32_pkgs)
        )

        all_names = pgo_pkgs + non_pgo_pkgs + lib32_pkgs
        # The pgo/non-pgo split is only known after PKGBUILD resolution folds
        # split packages into their pkgbase; the build plan prints it then
        # (3.5.0-B28), so the header states only the configured total.
        _log.ui(
            f"Compiler: {compiler}  |  PGO: {'on' if pgo_enabled else 'off'}  |  "
            f"Packages: {len(all_names)}",
        )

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

        # An unset `pgo` with nothing to reuse and a recipe that can't be
        # trained on (4.0.1-B24) means "not PGO", not an error (4.0.1-F7).
        # Decided here, before the tree checks, because the recipe is only
        # known now and the stock packages need no clean checkout.
        if pgo_enabled and not tcfg.asks_for_pgo(options) and pgo.cannot_train(
                {n: pkgbuild_map[n] for n in pgo_pkgs}, pgo_store):
            from dataclasses import replace

            tcfg = replace(tcfg, pgo=False)
            pgo_enabled = False
            _log.ui("PGO: off (`pgo` is not set, there is no saved profile to reuse, and "
                    "this llvm PKGBUILD cannot be trained on)")
            if (config.resolve_packages_repo_mode(sysforge_config)
                    == prim_config.REPO_MODE_PACMAN):
                progress.plan_steps([])
                self._install_stock(state, options, tcfg)
                return
        if pgo_enabled:
            config.warn_deprecated_keys(tcfg)

        # LLVM safety pre-flight: refuse-by-default on dirty/diverged trees.
        # Strict mode is rule-driven from sysforge.toml [safety]; the CLI
        # --allow-dirty-llvm flag bypasses dirty/diverged blockers (a stale
        # PGO profdata mismatch is never suppressible).
        pkgbuilds.run_llvm_preflight(all_names, sysforge_config, options)

        pgo_map = {n: pkgbuild_map[n] for n in pgo_pkgs}
        non_pgo_map = {n: pkgbuild_map[n] for n in non_pgo_pkgs}
        lib32_map = {n: pkgbuild_map[n] for n in lib32_pkgs}
        # 3.5.0-F2: a name the pgo PKGBUILD builds (clang, lld, … since upstream
        # merged them into llvm) is built in the pgo passes, never a second time
        # in Pass 2/4b. A no-op for the old per-package layout.
        pgo_map, non_pgo_map, lib32_map = pkgbuilds.partition_by_pkgbuild(
            pgo_map, non_pgo_map, lib32_map,
        )
        pgo_pkgs, non_pgo_pkgs, lib32_pkgs = (
            list(pgo_map), list(non_pgo_map), list(lib32_map)
        )
        # What the install step puts on the system, and so what the snapshot
        # must be able to roll back: the configured names plus every installed
        # member of the PKGBUILDs being built (lldb, libclc, … from llvm).
        install_set = pkgbuilds.install_names({**pgo_map, **non_pgo_map, **lib32_map})

        # Training-corpus extras (e.g. mesa): compiled by the instrumented
        # stage1 clang in Pass 3 purely to enrich clang.profdata with non-LLVM
        # (graphics/C-heavy) codegen; never installed. Resolved through the same
        # scheduler-synced PKGBUILD path as the toolchain packages. Best-effort
        # — a resolution miss degrades to an LLVM-only corpus with a warning,
        # never blocks the toolchain build. PGO path only (a non-PGO single-pass
        # build generates no profraw, so the corpus is meaningless there).
        corpus_map: dict[str, Path] = {}
        corpus_extras = list(tcfg.training_corpus) if pgo_enabled else []
        if corpus_extras:
            try:
                corpus_resolved = pkgbuilds.resolve_all_pkgbuilds(
                    corpus_extras, sysforge_config,
                    update=not options.no_update,
                    cleansrc=getattr(options, "cleansrc", False),
                    cleansrc_force=getattr(options, "cleansrc_force", False),
                )
                corpus_map = {n: corpus_resolved[n] for n in corpus_extras}
                _log.ui(
                    f"[PGO] Training-corpus extras: {', '.join(corpus_extras)} "
                    "(compiled in Pass 3 for profile enrichment; not installed)",
                )
            except RuntimeError as e:
                _log.warn(
                    f"[PGO] Could not resolve training-corpus extras "
                    f"{corpus_extras}: {e}; proceeding with LLVM-only corpus",
                )

        role_map = (
            (
                {n: "pgo" for n in pgo_pkgs}
                | {n: "non-pgo" for n in non_pgo_pkgs}
                | {n: "lib32" for n in lib32_pkgs}
            )
            if pgo_enabled
            else {n: "lib32" for n in lib32_pkgs}
        )
        pkgbuilds.show_resolution_table(pkgbuild_map, role_map=role_map or None)
        pkgbuilds.show_version_changes(pkgbuild_map)

        # Capture the prior-good install set BEFORE any mutation so it can be
        # restored offline if Gate 3 (post-install verify) fails. Cheap pacman
        # cache lookup; safe in dry-run (read-only).
        snapshot = gates.snapshot_suite(
            {**pgo_map, **non_pgo_map, **lib32_map}, extra_names=install_set,
        )

        # B1: consolidated resolution summary — one labelled block plus the
        # readable core of a --dry-run preview (kernel parity).
        variant = "pgo_llvm" if pgo_enabled else "stock_llvm"
        gates.log_toolchain_resolution_summary(
            compiler=compiler, pgo=pgo_enabled, variant=variant,
            pgo_pkgs=pgo_pkgs, non_pgo_pkgs=non_pgo_pkgs, lib32_pkgs=lib32_pkgs,
            staging1=staging1, staging=staging, staging3=staging3, pgo_store=pgo_store,
            tcfg=tcfg, options=options, snapshot=snapshot,
        )

        # Gate 1 — cheap pre-build preflight. Hard-fails (overridable) on
        # definite-failure conditions BEFORE any build time is spent; dry-run
        # downgrades bricks to warnings. Runs for both PGO and non-PGO.
        gates.gate1_preflight(
            lib32_pkgs, staging1, staging, pgo_store,
            pkgbuild_map, options, tcfg, snapshot=snapshot,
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
            tcfg, options, no_build, bootstrap=bool(non_pgo_map),
            reuse_profdata=_predict_profdata_reuse(pgo_store, pgo_map, options),
            consumers=bool(soname_consumers))[1:])

        # Prompt for confirmation (interactive only)
        try:
            from sysforge.primitives import prompt as _prompt

            if _prompt.is_interactive() and not options.dry_run:
                pkgbuilds.confirm_or_abort(
                    options.state_dir, mode=no_build,
                    standalone=bool(getattr(options, "standalone", False)))
        except RuntimeError:
            raise

        # Advisory lock around the whole build → audit → snapshot → install
        # window, mirroring the kernel stage's kernel-build.lock. Guards the
        # PGO /var/tmp staging dirs + pgo_store cache (and the non-PGO build area) so
        # two concurrent `sysforge run toolchain` runs can't clobber each
        # other. Skipped in dry-run (the lock file would be a side effect).
        _lock = (
            contextlib.nullcontext()
            if options.dry_run
            else pgo.pgo_lock(pgo.pgo_lock_path(staging1))
        )
        with _lock:
            # Build WITHOUT installing (both paths). The build mutates nothing,
            # so it runs OUTSIDE the sentinel; a build-pass failure leaves no
            # sentinel behind (matches kernel).
            # Stage exemption from the build sandbox, held across every pass
            # (4.0.0-B10). Passes 1-3 carry no owner_stage (it marks only the
            # install-bearing builds in build_state), so the wrapper's per-build
            # check missed them and pass 1 was refused as a profile-generate
            # build. Scoped to the build alone: the soname-consumer rebuild
            # after Gate 3 builds ordinary packages and keeps sandbox_builds.
            with build_sandbox.suppressed():
                if pgo_enabled:
                    # Opt-in input-fingerprint reuse (Pass 4): CLI --reuse-built /
                    # --no-reuse-built > toolchain.toml reuse_unchanged > off.
                    # config_digest folds the flag-relevant config (profiles/rules)
                    # + the toolchain settings (e.g. [llvm] targets, which drive the
                    # LLVM_TARGETS_TO_BUILD cmake patch the upstream-PKGBUILD hash
                    # can't see) so a config edit between runs invalidates the cache.
                    reuse_built = prim_config.resolve_tristate_flag(
                        getattr(options, "reuse_built", None), tcfg.reuse_unchanged)
                    config_digest = build_fingerprint.hash_obj({
                        "profiles": sysforge_config.get("profiles"),
                        "rules": sysforge_config.get("rules"),
                        "toolchain": tcfg.reuse_digest_raw,
                    })
                    if bolt_only:
                        # 3.5.0-F7: BOLT the last Pass-4a tree, repackage llvm,
                        # build nothing; Gate 2 / install / Gate 3 below as usual.
                        built_map, cc, cxx, ld, variant = pgo.bolt_only(
                            pgo_map, non_pgo_map, lib32_map, pgo_store, options, tcfg=tcfg,
                        )
                    elif no_build == "--install-only":
                        # 3.5.0-F8: install the last run's packages as built.
                        built_map, cc, cxx, ld, variant = pgo.install_only(
                            pgo_map, non_pgo_map, lib32_map, options,
                        )
                    else:
                        built_map, cc, cxx, ld, variant = pgo.build_llvm_pgo_inner(
                            pgo_map, non_pgo_map, lib32_map,
                            staging1, staging, staging3, pgo_store, options,
                            config_digest=config_digest,
                            reuse_built=reuse_built,
                            corpus_map=corpus_map,
                            # [bolt] (opt-in) links 4a/4b with -Wl,--emit-relocs and
                            # BOLTs the 4a build tree before install (3.5.0-F3).
                            tcfg=tcfg,
                        )
                else:
                    built_map, cc, cxx, ld, variant = pgo.build_llvm_single(
                        pgo_map, non_pgo_map, lib32_map, options
                    )

            # Gate 2 — pre-install ABI-hazard audit (both paths), OUTSIDE the
            # sentinel: an unhealable brick aborts here leaving nothing installed
            # and no sentinel, keeping the live toolchain intact. A healable
            # std:: re-export drift returns the libLLVM consumers to rebuild
            # after Gate 3 (same machinery as a soname bump).
            progress.step("audit")
            abi_consumers = gates.gate2_audit(
                built_map, all_names, options, tcfg, dry_run=options.dry_run,
            )

            # Members this install adds (clang-libs, the first run after clang
            # 23.1.3-4): rollback removes them first, and the stored recovery
            # cannot, so it reinstalls from the repos (3.5.0-B146).
            added = () if options.dry_run else gates.install_adds(built_map, install_set)

            # sudo must be usable before the sentinel goes down: an unanswered
            # prompt means nothing ran, and a sentinel left for it would offer
            # a recovery that replaces the live toolchain (3.5.0-B30).
            # A PGO build is kept for --install-only (3.5.0-F8); a single-pass
            # build has no such recovery, so it reruns.
            progress.step("install")
            retry = ("sysforge run toolchain --install-only" if pgo_enabled
                     else "sysforge run toolchain")
            if not options.dry_run and not sudo_session.authenticate():
                raise RuntimeError(
                    "[TOOLCHAIN] sudo was not authorized, so nothing was installed "
                    f"and the built packages are kept; install them with: {retry}")

            # Install + post-install verify are the mutation window — wrap them
            # in the sentinel so an interrupted/failed install blocks the next
            # run with a recovery command. CleanExitRequested → RuntimeError
            # translation (with retry_cmd + the recovery) happens inside
            # sentinel_scope. See primitives/stage_sentinel.py.
            # A dry run takes no lock and writes no sentinel (3.5.0-B74), as
            # the PGO lock above.
            install_scope = (
                contextlib.nullcontext()
                if options.dry_run
                else sentinel_scope(
                    options.state_dir,
                    "toolchain",
                    recovery=gates.snapshot_recovery(snapshot, added=added),
                    retry_cmd=retry,
                    compiler=compiler,
                    pgo=pgo_enabled,
                )
            )
            with install_scope as sentinel:
                if options.dry_run:
                    _log.ui("[dry-run] would install built toolchain and verify")
                else:
                    label = "PGO optimize" if pgo_enabled else "LLVM build (single pass, no PGO)"
                    progress.phase(f"installing {len(install_set)} packages")
                    try:
                        profdata.pgo_install(
                            label, built_map, options.dry_run, members=install_set,
                        )
                    except RuntimeError as e:
                        if not pgo_enabled:
                            raise
                        raise RuntimeError(
                            f"{e}; the built packages are kept: once the system is "
                            f"consistent, install them without rebuilding: {retry}"
                        ) from e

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
                from sysforge.pipeline.state import resolve_state_dir
                from sysforge.primitives.llvm_targets import (
                    resolve_or_detect_llvm_targets,
                )
                # Resolve the state dir the same way the build's patcher did
                # (makepkg_wrapper._maybe_patch_llvm_targets → resolve_state_dir),
                # so Gate 3 reads the same hardware_profile.toml. options.state_dir
                # may be None (env/default fallback); resolve_state_dir handles it.
                _gate3_state_dir, _ = resolve_state_dir(options.state_dir)
                hw_profile = _gate3_state_dir / "hardware_profile.toml"
                expected_targets = resolve_or_detect_llvm_targets(
                    config.TOOLCHAIN_PATH, hw_profile,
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
                        profdata.collect_pgo_packages(built_map)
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
                        evidence_path = (
                            verify.dump_stage_dynsym_evidence(staging3, state.path.parent)
                            if pgo_enabled
                            else None
                        )
                        _log.warn("Gate 3: post-install LLVM verification failed:")
                        for issue in issues:
                            _log.warn(f"  - {issue}")
                        if evidence_path is not None:
                            _log.warn(f"Diagnostic evidence written to: {evidence_path}")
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
                    # Verify passed — safe to wipe the stage3 prefix (PGO only):
                    # it held the optimized libLLVM that the non-pgo sub-pass
                    # linked against and is no longer needed. stage2 is the
                    # Pass-4a tree's compiler: CMake recorded its clang and
                    # every object depends on its builtin headers, so without
                    # it `makepkg --repackage` rebuilds the whole tree with a
                    # compiler that is gone. With [bolt] enabled it is kept
                    # until the next 4-pass run purges it, so `--bolt-only` and
                    # a reused Pass 4a can still BOLT the tree (4.0.1-B5).
                    if pgo_enabled:
                        if not tcfg.bolt.enabled:
                            profdata.remove_staging(staging, options.dry_run)
                        profdata.remove_staging(staging3, options.dry_run)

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
        result = {"cc": cc, "cxx": cxx, "variant": variant, "ld": ld}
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


def planned_steps(tcfg, options, no_build: str | None, *, bootstrap: bool = True,
                  reuse_profdata: bool = False, consumers: bool = False) -> list[str]:
    """The steps a from-source run is expected to take, in order (3.5.0-F6).

    A prediction for the bar's count and ETA: ``progress.step`` drops a planned
    step the run skips and inserts one it did not foresee, so a wrong guess
    costs a moment of a wrong total, never a wrong step name.
    """
    if no_build == "--install-only":
        build: list[str] = []
    elif no_build == "--bolt-only":
        build = ["bolt"]
    elif not tcfg.pgo_enabled:
        build = ["build"]
    elif reuse_profdata:
        build = ["optimize"]
    else:
        build = ["instrument", *(["bootstrap"] if bootstrap else []), "train", "optimize"]
    tail = ["audit", "install", "verify"]
    if consumers:
        tail.append("consumers")
    if tcfg.bench_after_build and not options.dry_run:
        tail.append("bench")
    return ["preflight", *build, *tail]


def _predict_profdata_reuse(pgo_store: Path, pgo_map: dict, options) -> bool:
    """Whether Pass 4 will reuse the stored profile (the default answer to
    ``build_llvm_pgo_inner``'s reuse prompt). Read-only; never raises."""
    if getattr(options, "rebuild_profdata", False) or options.dry_run:
        return False
    try:
        return profdata.check_existing_profdata(pgo_store, pgo_map)[0] == "ready"
    except Exception:  # noqa: BLE001 — a plan is only a prediction
        return False

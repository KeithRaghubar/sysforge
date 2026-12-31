# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""
kernel/stage.py — the ``KernelStage`` entry point.

Sequencing only: the order in which config resolution, source sync, kconfig
authoring, the three gates, the build and the post-install steps run, and the
resolution summary that reports what was chosen and why. Every step delegates
to the sibling module that owns it.
"""
import dataclasses
import contextlib

from sysforge import build_core
from sysforge.build_core import make_build_options
from sysforge.primitives.makepkg_flags import SYNC_FLAGS
from sysforge.pipeline.stages.base import Stage
from sysforge.primitives import boot_entries
from sysforge.primitives import kbuild_progress
from sysforge.primitives import kernel_fdo
from sysforge.primitives import stage_timings
from sysforge.primitives import sudo_session
from sysforge.primitives.build_lock import build_lock
from sysforge.build.makepkg_wrapper import AlreadyBuilt
from sysforge.build.makepkg_wrapper import install_built_packages
from sysforge.build.makepkg_wrapper import run as makepkg_run
from sysforge.primitives.stage_sentinel import sentinel_scope
from sysforge.ui import progress

from sysforge.pipeline.stages.kernel import (
    config,
    constants,
    fdo,
    gates,
    install,
    kconfig,
    source,
)

from sysforge import log

_log = log.get_logger("KERNEL")


def planned_steps(options) -> list[str]:
    """The steps a kernel run is expected to take, in order.

    A prediction for the bar's count and ETA, as the toolchain stage's: a dry
    run builds, audits and verifies nothing, and ``progress.step`` drops a
    planned step the run skips (a ``--autofdo=capture`` run takes none).
    """
    if options.dry_run:
        return ["source", "config", "preflight", "install"]
    return ["source", "config", "preflight", "build", "audit", "install", "verify"]


# Resolution summary
# ---------------------------------------------------------------------------


def log_resolution_summary(
    *, pkgname, compiler, compiler_origin, cc, cxx, variant, bootloader,
    bootloader_installed, source, kconfig_target, base_config_source,
    hw_kconfig_count, manual_kconfig_count, device_kconfig_count,
    kernel_cfg, allow_boot_audit_failure, build_headers, build_docs,
    fdo_kconfig_count=0, fdo_label="off",
):
    """Emit one labelled block of the resolved kernel-build plan.

    Consolidates what the stage decided (compiler + its origin, inherited
    toolchain variant, bootloader, source, config review, kconfig counts,
    and the boot-safety gate settings) so the operator can eyeball it before a
    long build — and so ``--dry-run`` has a readable summary rather than only
    scattered ``[dry-run] would …`` lines.
    """
    compiler_label = compiler or "profile default"
    boot_note = "" if bootloader_installed else "  (not detected installed!)"
    gates = (
        f"fallback={'required' if kernel_cfg.require_fallback_kernel else 'off'} "
        f"boot_audit={'on' if kernel_cfg.boot_audit else 'off'}"
        f"{' (failure allowed)' if allow_boot_audit_failure else ''} "
        f"min_boot_free={kernel_cfg.min_boot_free_mb}MiB "
        f"lsmod_snapshot={'on' if kernel_cfg.capture_lsmod_snapshot else 'off'}"
    )
    _log.ui("Kernel build plan:")
    _log.ui(f"  package:    {pkgname}")
    _log.ui(
        f"  compiler:   {compiler_label} (from {compiler_origin}; "
        f"cc={cc or '-'} cxx={cxx or '-'})"
    )
    _log.ui(f"  variant:    {variant}")
    _log.ui(f"  bootloader: {bootloader}{boot_note}")
    _log.ui(f"  source:     {source}")
    kconfig_counts = (
        f"{hw_kconfig_count} hardware, {device_kconfig_count} device, "
        f"{manual_kconfig_count} manual"
    )
    if fdo_kconfig_count:
        kconfig_counts += f", {fdo_kconfig_count} fdo"
    _log.ui(f"  kconfig:    {kconfig_target} ({kconfig_counts})")
    _log.ui(f"  base cfg:   {base_config_source}")
    _log.ui(f"  fdo:        {fdo_label}")
    _log.ui(f"  hardening:  {'on' if kernel_cfg.hardening else 'off'}")
    _log.ui(
        f"  subpkgs:    headers={'on' if build_headers else 'off'} "
        f"docs={'on' if build_docs else 'off'}"
    )
    _log.ui(f"  gates:      {gates}")


# ---------------------------------------------------------------------------
# Stage
# ---------------------------------------------------------------------------


class KernelStage(Stage):
    name = "kernel"
    description = "Build and install a custom kernel"
    depends_on = ["packages"]
    makepkg_bearing = True
    reports_changes = True

    # Captured during run() for the F25 change-summary blocks. Class attributes,
    # not constructor fields: stages/__init__.py instantiates every stage once
    # at import, so this instance is effectively a module-level singleton, and
    # each run() must reset them rather than inherit a prior run's result.
    _kconfig_drift = None    # list[KconfigDrift] | None; None = check did not run
    _kconfig_diff = None     # (prev_release, list[KconfigChange]) | None

    def change_extras(self, sysforge_config, state, options):
        """Kconfig diff + drift blocks (2.6.1-F25). Advisory; never raises."""
        from sysforge.primitives.change_report import ExtraBlock

        blocks = []
        if self._kconfig_diff is not None:
            prev_release, changes = self._kconfig_diff
            blocks.append(ExtraBlock(
                label="Kconfig vs previous build:",
                lines=gates.kconfig_diff_lines(prev_release, changes),
            ))
            # The inline block is capped; the log gets everything.
            for change in changes[gates.KCONFIG_DIFF_CAP:]:
                _log.info(
                    f"kconfig diff (full): {change.option}: "
                    f"{change.old or '(absent)'} → {change.new or '(absent)'} "
                    f"({change.kind})"
                )
        if self._reported_kconfig_merge:
            blocks.append(ExtraBlock(
                label="Kconfig merge drift:",
                lines=gates.kconfig_drift_lines(self._kconfig_drift),
            ))
        return blocks

    # True once a run has reached the point where the merge-drift check either
    # ran or was skipped. Without it, a stage that no-opped early (kernel.toml
    # disabled) would render a "did NOT run" block about a check that was never
    # applicable.
    _reported_kconfig_merge = False

    def run(self, sysforge_config, state, options):
        from sysforge.pipeline.state import resolve_state_dir

        self._kconfig_drift = None
        self._kconfig_diff = None
        self._reported_kconfig_merge = False

        # Parsed once, here, into a frozen dataclass (3.2.0-F6).
        kernel_cfg = config.load()
        if kernel_cfg is None or not kernel_cfg.enabled:
            _log.ui("kernel.toml absent or disabled: stage is a no-op")
            return

        # The stage counts its own steps on the bar, as the toolchain stage
        # does (3.5.0-F6), with an ETA from each step's recorded durations.
        timings_dir = resolve_state_dir(options.state_dir)[0]
        with progress.steps("kernel", planned_steps(options),
                            expected=stage_timings.expected(timings_dir, "kernel"),
                            on_done=stage_timings.recorder(
                                timings_dir, "kernel", dry_run=options.dry_run)):
            self._run(kernel_cfg, sysforge_config, state, options)

    def _run(self, kernel_cfg, sysforge_config, state, options):
        """Sync, configure, gate, build, audit, install and verify the kernel."""
        from sysforge.pipeline.state import (
            get_toolchain_fingerprint,
            get_toolchain_variant,
            resolve_state_dir,
        )
        from sysforge.primitives.build_state import BuildState

        from sysforge.primitives import snapshot
        snapshot.ensure_pre_build_snapshot(sysforge_config, dry_run=options.dry_run)

        # pkgbuild_src_dir is optional in kernel.toml: when unset, fall back to
        # the global [paths] pkgbuild_src_dir. Resolve once and carry it forward
        # so the kernel_cfg-only config.pkgbuild_path() call sites pick up the
        # global value without each needing the full config dict.
        #
        # This used to write back into the config dict in place. KernelConfig is
        # frozen (3.2.0-F6), so it rebinds to a new instance instead: the
        # resolved value still reaches every downstream reader, but nothing
        # holding the original sees it change underneath them. `raw` is updated
        # alongside the field, since the resolvers below read it.
        from sysforge.primitives.config import resolve_pkgbuild_src_dir
        eff_src_dir = resolve_pkgbuild_src_dir(sysforge_config, build_cfg=kernel_cfg.raw)
        if eff_src_dir:
            kernel_cfg = dataclasses.replace(
                kernel_cfg,
                pkgbuild_src_dir=eff_src_dir,
                raw={**kernel_cfg.raw, "pkgbuild_src_dir": eff_src_dir},
            )

        # F40: decouple what to pull (upstream_pkgname) from what to build/
        # install as (pkgname); source auto-resolves local → repo → aur when
        # omitted, keyed off the (possibly not-yet-cloned) source dir.
        upstream_pkgname, pkgname = config.resolve_names(kernel_cfg)
        bootloader = config.resolve_bootloader(kernel_cfg, options)
        manage_entries, entries_prefix = config.resolve_boot_entries(kernel_cfg, bootloader)
        src_dir = config.srcdir_path(kernel_cfg)
        src_kind = config.resolve_source(kernel_cfg, src_dir)

        # Hoisted once: shared by the drift check below, the compiler nudge
        # downstream, and the BuildState.record() variant stamp later in run.
        variant = get_toolchain_variant(state)
        state_dir, _ = resolve_state_dir(options.state_dir)

        # Sample-based FDO (AutoFDO / Propeller). The request is resolved up
        # front so the LLVM-only gate fires before any work and the read-only
        # `capture` step can short-circuit (print perf/converter commands, no
        # build). What the build applies and installs as is decided later, by
        # `fdo.plan_fdo_build` right after the PKGBUILD is synced and validated:
        # it compares the PKGBUILD's pkgver against the profiled round, so it
        # must read the post-sync PKGBUILD. Until then only the plain `pkgname`
        # is in play; `fdo_eff_pkgname` does not exist yet. kernel.toml
        # `[fdo] mode` makes a plain run a config-driven (non-explicit) `use`
        # build; it never implies `capture`, so that branch stays CLI-only.
        fdo_mode, fdo_propeller, fdo_explicit = fdo.resolve_fdo(options, kernel_cfg)
        if fdo_mode:
            _fdo_compiler, _fdo_cc, _ = config.resolve_compiler(kernel_cfg, options, state)
            fdo.gate_fdo_llvm(fdo_mode, fdo_propeller, _fdo_compiler, _fdo_cc,
                              explicit=fdo_explicit)
            if fdo_mode == "capture":
                fdo.run_fdo_capture(pkgname, fdo_propeller, options.dry_run)
                return

        # A1: per-kernel toolchain drift. update/command.py's drift sweep skips
        # stage-owned packages (the kernel is one), so this stage owns the
        # drift signal for its own package. Same shape as update/command.py:1180-1205.
        # Compared with what this run builds with, not the active variant: a
        # kernel kept on the other compiler (kernel.toml / --toolchain) records
        # that compiler, so it would otherwise warn on every run (3.5.0-B126).
        from sysforge.primitives.pipeline_state import variant_built_with
        recorded_variant = (BuildState(state_dir).get(pkgname) or {}).get("toolchain_variant")
        _, _cc, _ = config.resolve_compiler(kernel_cfg, options, state)
        build_variant = variant_built_with(variant, _cc)
        if recorded_variant and variant != "system" and recorded_variant != build_variant:
            _log.warn(
                f"Installed {pkgname} was built under toolchain variant "
                f"{recorded_variant!r}; this build uses {build_variant!r}. "
                "Rebuilding will switch toolchains."
            )

        # A2: surface bootloader mismatch before the build runs, so users on a
        # grub-only system who left bootloader defaulting to systemd-boot get
        # a single early warning instead of a post-install bootctl failure.
        if bootloader != "none":
            installed_bootloaders = source.probe_installed_bootloader()
            if installed_bootloaders and bootloader not in installed_bootloaders:
                _log.warn(
                    f"kernel.toml bootloader = {bootloader!r} but installation "
                    f"not detected (found: {sorted(installed_bootloaders) or 'none'}). "
                    "Post-install step will likely fail: pass "
                    "--bootloader=<installed> or update kernel.toml."
                )

        # F6: managed systemd-boot entries — refuse before the build if they
        # cannot be produced (wrong partition, no template), and prune entries
        # whose kernel was removed since the last run.
        entries_template = install.preflight_boot_entries(pkgname, manage=manage_entries)
        install.prune_boot_entries(manage=manage_entries, dry_run=options.dry_run)

        # The PKGBUILD's config UI runs unless kernel.toml review_config,
        # --no-review-config, --unattended or a missing terminal turns it off
        # (one resolver, 3.5.0-F22). When it runs, makepkg_wrapper skips the
        # plan's olddefconfig rewrite so the PKGBUILD's target (typically
        # `make nconfig`) runs as written on the controlling terminal. The
        # stage's own questions do not depend on it: they ask
        # prompt.is_interactive() directly.
        config_review = config.resolve_config_review(kernel_cfg, options)

        # F37: configured kconfig_targets sequence — resolved/validated here
        # (config-load time) so a bad list (unknown target, two UI targets, a
        # prompting target requested non-interactively) raises ValueError and
        # aborts before any makepkg invocation, rather than failing mid-build.
        # None when the key is unset — zero behavior change.
        kconfig_targets = kconfig.resolve_kconfig_targets(kernel_cfg, interactive=config_review)

        # lsmod snapshot — captured before build for localmodconfig
        # reproducibility. Opt-out via `capture_lsmod_snapshot = false` (Gate 1
        # warns that localmodconfig strips drivers for inactive hardware).
        if kernel_cfg.capture_lsmod_snapshot:
            kconfig.capture_lsmod_snapshot(state_dir, options.dry_run)

        # Pre-sync the kernel PKGBUILD tree through SourceSyncScheduler. This
        # is the only allowed code path for refreshing sources (CLAUDE.md #3).
        # Running it here (vs. relying on makepkg_wrapper's internal sync)
        # makes --cleansrc work even when --no-update is also set. Sync runs
        # BEFORE the PKGBUILD path is required (F40) so a missing tree is
        # bootstrapped by the scheduler's clone-if-missing path instead of
        # aborting with "clone it first".
        progress.step("source")
        synced = source.presync_kernel_source(
            src_dir, options, state_dir, source=src_kind,
        )
        pkgbuild = config.pkgbuild_path(kernel_cfg)

        # A3: static-parse the freshly-synced PKGBUILD and confirm its pkgbase
        # matches the *pre-rename* name of the tree — upstream_pkgname when
        # tracking an upstream, else the local pkgname. Catches a mis-cloned/
        # typo'd tree before makepkg --install fails late after a multi-hour
        # build; the local rename is a patch applied later in makepkg_wrapper.
        source.validate_pkgname_matches_pkgbuild(pkgbuild, upstream_pkgname or pkgname)

        # FDO plan: one decision threaded through the rest of the stage.
        # `fdo_env` (CLANG_AUTOFDO_PROFILE / CLANG_PROPELLER_PROFILE_PREFIX
        # make-variables; round-2 record also applies the pinned AutoFDO
        # profile) and `fdo_opt_build_mode` (use only) feed the build call;
        # `fdo_eff_pkgname` is the installed role name the post-install gates
        # verify. A missing profile refuses here: after the sync, before any
        # build. A Propeller round profiled against a different pkgver refuses
        # when explicit; config-driven, it (or an unknown building pkgver, as for
        # a VCS kernel) falls back to AutoFDO only.
        fdo_plan = fdo.plan_fdo_build(
            fdo_mode, fdo_propeller, pkgname, explicit=fdo_explicit,
            building_pkgver=fdo.building_pkgver(pkgbuild),
            dry_run=options.dry_run)
        fdo_mode, fdo_propeller = fdo_plan.mode, fdo_plan.propeller
        fdo_env = fdo_plan.env
        fdo_opt_build_mode = fdo_plan.build_mode
        fdo_eff_pkgname = fdo_plan.eff_pkgname
        if fdo_mode == "record":
            _log.ui(
                f"{'Propeller round 2' if fdo_propeller else 'AutoFDO round 1'} "
                f"record-build: profiling kernel installs as {fdo_eff_pkgname} "
                f"(coexists with {pkgname}; boot into it to collect samples)"
                + ("; applies the pinned AutoFDO profile" if fdo_propeller else ""))
        elif fdo_mode == "use":
            _log.ui(
                f"AutoFDO{' + Propeller' if fdo_propeller else ''} use-build: "
                f"consuming {fdo_plan.profile_store} → installs as {fdo_eff_pkgname} "
                f"(coexists with {pkgname})")
            if fdo_plan.force_rebuild:
                _log.info(
                    f"applied profile differs from the last {fdo_eff_pkgname} install "
                    "(or none is recorded): forcing a fresh build")

        # A4: warn + confirm if the *installed* kernel name shadows a pacman repo
        # package (would overwrite the official package on install). For an FDO
        # build that is its role name (<pkg>-sysforge-profiling / -fdo /
        # -propeller), which never collides; without FDO it is the stock pkgname.
        source.check_pkgname_repo_collision(fdo_eff_pkgname, options)

        # Compiler resolution: CLI > kernel.toml > the toolchain stage's result.
        compiler, cc, cxx = config.resolve_compiler(kernel_cfg, options, state)
        if getattr(options, "compiler", None):
            compiler_origin = "--toolchain"
        elif kernel_cfg.compiler:
            compiler_origin = "kernel.toml"
        elif cc:
            compiler_origin = "the last `run toolchain`"
        else:
            compiler_origin = "profile default"
        if compiler:
            _log.info(f"Kernel compiler override: {compiler}  (cc={cc}  cxx={cxx})")
        elif cc:
            _log.info(f"Compiler from the last `run toolchain`: cc={cc} cxx={cxx or '-'}")
        else:
            _log.info("No kernel compiler override: profile defaults apply")

        # 3.3: surface the inherited toolchain variant when the user hasn't
        # set `compiler` explicitly. The pipeline-state fallback already
        # routes the right cc/cxx through; this just makes the inheritance
        # visible so the operator can persist it in kernel.toml (and survive
        # a future toolchain-stage disable that clears [stages.toolchain.result]).
        if compiler is None and variant == "pgo_llvm":
            _log.warn(
                "Active toolchain variant: pgo_llvm; kernel will inherit the "
                "clang of the last `run toolchain`. Set `compiler = \"llvm\"` "
                "in kernel.toml (or pass --toolchain llvm) to make this explicit "
                "and survive future toolchain-stage disable."
            )
        elif compiler is None and variant == "stock_llvm":
            _log.info(
                "Active toolchain variant: stock_llvm; kernel will inherit "
                "clang from the last `run toolchain`. Set `compiler = \"llvm\"` "
                "in kernel.toml to make this explicit."
            )

        # 4a: configured-vs-installed toolchain mismatch. The variant nudge above
        # reflects what the toolchain *stage* registered in pipeline state; this
        # reflects on-disk reality via collect_llvm_state (provenance, not a
        # health probe). It fires even when the toolchain stage never populated
        # pipeline state — e.g. toolchain.toml asks for an LLVM built here but a
        # stock repo llvm is installed, so the kernel won't be built with the
        # toolchain the user thinks is active. Surfaced standalone via
        # `sysforge doctor system --toolchain`.
        from sysforge.primitives.llvm_state import detect_toolchain_config_mismatch
        for finding in detect_toolchain_config_mismatch(sysforge_config):
            _log.warn(f"{finding.message}: {finding.remediation}")

        # Base .config seeding — written before the fragment so the build order
        # is base → fragment overlay. "pkgbuild" (default) is a no-op; "running"
        # or a path seeds sysforge.base.config for the PKGBUILD to copy to .config.
        progress.step("config")
        base_config_source = kconfig.write_base_config(kernel_cfg, options.dry_run, options)

        # kconfig fragment — requires hardware_profile.toml (hardware stage).
        # Written after the source sync so a --cleansrc re-clone doesn't wipe
        # it, and after compiler resolution so the fragment header can carry
        # the toolchain provenance (C2). Still before the build, which reads
        # sysforge.config in the PKGBUILD's prepare().
        # FDO (record/use) needs CONFIG_AUTOFDO_CLANG (+ CONFIG_PROPELLER_CLANG)
        # in the fragment — and therefore the fragment itself. Refuse the
        # contradictory "FDO requested but kconfig_merge = false" combo rather
        # than silently building an unprofiled kernel.
        fdo_extra_kconfig = (
            kernel_fdo.fdo_kconfig(propeller=fdo_propeller) if fdo_mode else None
        )
        if fdo_extra_kconfig and not kernel_cfg.kconfig_merge:
            raise RuntimeError(
                "[KERNEL] --autofdo needs the kconfig fragment to set "
                f"{', '.join(fdo_extra_kconfig)}, but kernel.toml kconfig_merge = "
                "false disables it. Set kconfig_merge = true to use kernel FDO."
            )

        provenance = f"toolchain variant: {variant}  cc: {cc or '-'}"
        (
            fragment_path, hw_kconfig_count, manual_kconfig_count,
            device_kconfig_count, fdo_kconfig_count,
        ) = kconfig.write_kconfig_fragment(
            kernel_cfg, sysforge_config, options.dry_run, provenance=provenance,
            state_dir=state_dir, extra_kconfig=fdo_extra_kconfig,
        )
        kconfig.write_hotplug_fragment(kernel_cfg, options, options.dry_run)
        kconfig.stage_lsmod_snapshot(kernel_cfg, state_dir, options.dry_run)

        if kconfig_targets:
            kconfig_target = f"{' → '.join(kconfig_targets)} (configured)"
        elif config_review:
            kconfig_target = "make nconfig (user-supplied)"
        else:
            kconfig_target = "make olddefconfig (patched)"
        _log.info(f"Kernel kconfig target: {kconfig_target}")

        # C3: a run with the config review open needs the operator to drive
        # the PKGBUILD's kconfig UI, so say so; nothing to nudge otherwise.
        if config_review and not options.dry_run:
            _log.info(
                "Opening the kernel config review (the PKGBUILD's `make nconfig`/"
                "etc. runs as written); pass --no-review-config to skip it."
            )

        allow_boot_audit_failure = bool(getattr(options, "allow_boot_audit_failure", False))
        build_headers, build_docs = config.resolve_subpackages(kernel_cfg, options)

        if fdo_mode:
            fdo_label = (
                f"autofdo={fdo_mode}{' +propeller' if fdo_propeller else ''}"
            )
            if fdo_eff_pkgname != pkgname:
                fdo_label += f" → {fdo_eff_pkgname}"
        else:
            fdo_label = "off"

        # B1: consolidated resolution summary — one labelled block instead of
        # decisions scattered across the log. Useful before a multi-hour build
        # and the readable core of a --dry-run preview.
        log_resolution_summary(
            pkgname=pkgname,
            compiler=compiler,
            compiler_origin=compiler_origin,
            cc=cc,
            cxx=cxx,
            variant=variant,
            bootloader=bootloader,
            bootloader_installed=(
                bootloader == "none" or bootloader in source.probe_installed_bootloader()
            ),
            source=src_kind,
            kconfig_target=kconfig_target,
            base_config_source=base_config_source,
            hw_kconfig_count=hw_kconfig_count,
            manual_kconfig_count=manual_kconfig_count,
            device_kconfig_count=device_kconfig_count,
            kernel_cfg=kernel_cfg,
            allow_boot_audit_failure=allow_boot_audit_failure,
            build_headers=build_headers,
            build_docs=build_docs,
            fdo_kconfig_count=fdo_kconfig_count,
            fdo_label=fdo_label,
        )

        # FDO feasibility advisory (record only — a `use` build already has its
        # profile). Surfaces this host's branch-sampling capability before the
        # operator commits to building + booting a profiling kernel: AMD branch
        # sampling is experimental for AutoFDO, and an AMD CPU without the
        # `brs`/`amd_lbr_v2` cpuinfo flag has no path (3.3.0-B22).
        if fdo_mode == "record":
            _sampling = kernel_fdo.detect_branch_sampling()
            if _sampling.supported:
                _hint_prefix = (
                    boot_entries.effective_prefix(entries_template, entries_prefix)
                    if entries_template is not None else None
                )
                _log.warn(
                    "AutoFDO profiling kernel: after install, reboot into it and "
                    "run `sysforge run kernel --autofdo=capture"
                    f"{' --propeller' if fdo_propeller else ''}`. {_sampling.note}"
                    + (" To boot it once: sudo bootctl set-oneshot "
                       f"{boot_entries.entry_filename(fdo_eff_pkgname, _hint_prefix)}"
                       if entries_template is not None else "")
                )
            else:
                _log.warn(
                    "AutoFDO profiling kernel requested, but branch sampling is "
                    f"unsupported on this CPU: {_sampling.note} The collected "
                    "profile may be unusable."
                )

        # Gate 1 — cheap preflight (fallback-kernel guarantee, /boot space,
        # root-topology capture, advisory warnings). Hard-fails *before* the
        # build so a missing fallback / full /boot aborts with nothing spent.
        # Keyed on the kernel this run replaces: an FDO build installs under its
        # role name, so the plain <pkgname> kernel counts as a fallback.
        progress.step("preflight")
        topology = gates.gate1_preflight(
            kernel_cfg, options, fdo_eff_pkgname, dry_run=options.dry_run,
        )
        # A CONFIG_RUST=y fragment needs host Rust tooling the kernel tree
        # pins; refuse now rather than let olddefconfig drop it (3.0.0-F1).
        gates.gate_rust_preflight(fragment_path, state_dir, dry_run=options.dry_run)
        # Module-signature enforcement or a forced lockdown would leave the
        # host's DKMS modules unloadable on the next boot (3.4.0-F3).
        gates.gate_dkms_module_enforcement(fragment_path, dry_run=options.dry_run)

        # Advisory lock around the whole build → audit → install window so two
        # concurrent `sysforge run kernel` runs sharing this state dir can't
        # clobber ~/builds/<pkgbase> (the second nconfig/makepkg would step on
        # the first's .config). Scoped to state_dir (not /var/tmp) so test runs
        # with a tmp state dir are isolated. Skipped in dry-run — nothing is
        # built, and the lock file would be a side effect. Shared primitive with
        # the toolchain stage's lock (see primitives/build_lock.py).
        _lock = (
            contextlib.nullcontext()
            if options.dry_run
            else build_lock(state_dir / "kernel-build.lock", label="kernel", noun="build")
        )
        # B5: the kernel build runs as long as a toolchain build and
        # installs the same way (install_built_packages → sudo pacman -U from
        # this process), so credentials authenticated here would be long expired
        # by the time the install runs and the prompt would go stale. Warm them
        # once while the operator is still present, then keep them warm for the
        # whole build → audit → install window. Authenticating *before* starting
        # the daemon is load-bearing: the refresh inherits stdio, so with no
        # cached timestamp it would prompt from a background thread.
        if not options.dry_run and not sudo_session.authenticate():
            raise RuntimeError(
                "[KERNEL] sudo was not authorized, so nothing was built; "
                "rerun: sysforge run kernel")
        _sudo = sudo_session.keepalive(tag="KERNEL", enabled=not options.dry_run)

        with _lock, _sudo:
            # Build WITHOUT installing, then audit the resolved .config, then
            # install — so a boot-critical kconfig drop (Gate 2) aborts before
            # any mutation and the running kernel stays bootable. The build
            # itself mutates nothing, so it runs outside the install sentinel;
            # a Gate 2 abort therefore leaves no sentinel behind.
            # B7: True when the install below installs a previously built
            # (stale) package rather than this run's fresh build — the
            # install-failure guidance keys on it to break the re-run loop.
            already_built = False
            # The tree makepkg actually built in (profile BUILDDIR, post-rename
            # pkgbase) — the gates must look there, not guess from the system
            # conf + checkout name (3.2.0-B37). Stays None on the AlreadyBuilt
            # and dry-run paths: no fresh tree to demand.
            built_dir = None
            # AlreadyBuilt install-as-built only: the reused package's own
            # resolved config, when one can be verified (3.3.0-B11).
            reused_config = None
            # The pkgver this build produced, read inside the build lock (a
            # concurrent run cannot rewrite the build files under us) for the
            # post-install FDO sidecar.
            fdo_built_pkgver = None
            if options.dry_run:
                _log.ui(f"[dry-run] would build {pkgname} (no install) from {pkgbuild}")
            else:
                # B6: the pre-nconfig pause now lives *inside* the patched
                # PKGBUILD's prepare() (kconfig_plan),
                # right after the base seed + fragment merge assemble the final
                # .config and immediately before `make nconfig`. A stage-level
                # pause here would fire before makepkg runs those in-prepare()
                # merges — the exact "confirm before the config is assembled"
                # defeat B6 describes — so it is deliberately not emitted here.
                progress.step("build")
                toolchain_fingerprint = get_toolchain_fingerprint(state)
                _log.info(f"Building kernel (no install): {pkgname} from {pkgbuild}")

                def _kernel_build_options(extra_flags=None):
                    # One builder for both the normal build and the B5
                    # AlreadyBuilt "rebuild to review" retry (which adds -f) —
                    # so the retry can never drift from the real build's options.
                    return make_build_options(
                        "kernel", options,
                        extra_flags=extra_flags,
                        # makepkg never escalates (3.4.0-F1): the profile's
                        # --syncdeps is stripped; deps are installed above.
                        strip_flags=SYNC_FLAGS,
                        log_dir=options.log_dir,
                        profile_conf=(
                            getattr(options, "profile_conf", None)
                            or sysforge_config.get("profile_conf")
                        ),
                        update=(not options.no_update) and not synced,
                        interactive=config_review,
                        cc_override=cc,
                        cxx_override=cxx,
                        source=src_kind,
                        toolchain_variant=variant if variant != "system" else None,
                        toolchain_fingerprint=toolchain_fingerprint,
                        kernel_build_headers=build_headers,
                        kernel_build_docs=build_docs,
                        kconfig_targets=kconfig_targets,
                        # FDO profile path make-variables (extra_env → `make`):
                        # use-builds, and the round-2 record build, which applies
                        # the pinned AutoFDO copy (CLANG_AUTOFDO_PROFILE). The
                        # optimization build_mode is set for use-builds only.
                        extra_env=fdo_env,
                        optimization_build_mode=fdo_opt_build_mode,
                        # Coexist pkgbase rename (patch_pkgbase_rename):
                        # - record: the distinct profiling name (F26), so the
                        #   instrumented kernel never overwrites the production one.
                        # - use: the role name (-fdo / -propeller, F6), so the
                        #   optimized kernel never overwrites the plain one.
                        # - otherwise the F40 local-rename: patch the cloned
                        #   upstream's pkgbase to the local pkgname so the build
                        #   installs alongside the official package. None when
                        #   neither applies (names match or pure-local).
                        rename_pkgbase_to=(
                            fdo_eff_pkgname
                            if fdo_mode in ("record", "use")
                            else (
                                pkgname
                                if upstream_pkgname and pkgname != upstream_pkgname
                                else None
                            )
                        ),
                    )

                # What --syncdeps did, through the privilege seam (3.4.0-F1).
                build_core.install_missing_repo_deps(
                    [pkgbuild], exclude=frozenset({pkgname, fdo_eff_pkgname}))

                # Forced (-f) for every record and for a use whose applied
                # profile changed (FdoPlan.force_rebuild); otherwise makepkg may
                # reuse the package in PKGDEST (exit 13, the B5 prompt below).
                # Kbuild prints no total, so the bar's percentage is measured
                # against this kernel's recent step counts (kbuild_progress).
                with kbuild_progress.counting(
                        kbuild_progress.expected(state_dir, fdo_eff_pkgname)) as kbuild:
                    try:
                        built_dir = makepkg_run(pkgbuild, options=_kernel_build_options(
                            extra_flags=["-f"] if fdo_plan.force_rebuild else None))
                    except AlreadyBuilt as exc:
                        # B5: makepkg exit 13 skipped the build — and with it the
                        # in-prepare() kconfig review this run promised.
                        # Ask the operator (install as-built / rebuild with -f to
                        # review / abort); unattended runs keep the proceed path.
                        if source.resolve_already_built_action(config_review) == "rebuild":
                            built_dir = makepkg_run(
                                pkgbuild,
                                options=_kernel_build_options(extra_flags=["-f"]),
                            )
                        else:
                            already_built = True
                            # 3.3.0-B11: the tree that built the reused package
                            # (or its archived config), verified against the
                            # release the artifact ships, so Gate 2 and the drift
                            # check run instead of reporting "did not run".
                            reused_config = gates.resolve_reused_config(
                                state_dir, pkgname, pkgbuild.parent,
                                build_dir=getattr(exc, "build_dir", None))
                kbuild_progress.record(state_dir, fdo_eff_pkgname, kbuild.count)

                # Gate 2 — resolved-.config audit (raises on brick, pre-install).
                progress.step("audit")
                gates.gate2_audit(
                    pkgbuild.parent, topology,
                    allow_boot_audit_failure=allow_boot_audit_failure, state_dir=state_dir,
                    build_dir=built_dir, reused=reused_config,
                    already_built=already_built,
                )

                # Advisory: warn if any option sysforge merged didn't survive
                # the build's kconfig resolution (nconfig toggle or olddefconfig
                # dep drop). Never raises; no-op when no fragment was written.
                self._kconfig_drift = gates.gate2_kconfig_drift(
                    pkgbuild.parent, fragment_path, build_dir=built_dir,
                    reused=reused_config, already_built=already_built,
                )
                self._reported_kconfig_merge = fragment_path is not None

                # Archive this build's resolved .config so the *next* run can
                # diff against it, and capture the previous one for this run's
                # summary. Best-effort: never raises, never blocks the install.
                self._kconfig_diff = gates.record_and_diff_kconfig(
                    state_dir, pkgname, pkgbuild.parent, build_dir=built_dir
                )
                fdo_built_pkgver = fdo.built_pkgver(pkgbuild, pkgname=fdo_eff_pkgname)

            # B4: acquire credentials *before* the sentinel scope. A sudo
            # prompt that times out makes sudo exit non-zero without ever
            # execing pacman — nothing installed, no file touched — but inside
            # the scope that surfaces as a RuntimeError, and by contract any
            # exception leaves the sentinel in place. The operator would then
            # have to run a pointless mkinitcpio to clear a sentinel guarding a
            # mutation that never began. Probing out here keeps the
            # classification narrow: only a *pre-install* auth failure is a
            # clean abort; a pacman -U that actually ran and failed still leaves
            # the sentinel behind, as it must.
            if not options.dry_run and not sudo_session.authenticate():
                raise RuntimeError(
                    "[KERNEL] sudo authentication failed or timed out before "
                    "the install step: nothing was installed and the system is "
                    "unchanged. Re-run when you can answer the prompt: "
                    "sysforge run kernel"
                )

            # Install + boot wiring are the mutation window — wrap them in the
            # sentinel so an interrupted install / mkinitcpio / bootloader regen
            # blocks the next run with a recovery command (the failure mode that
            # leaves the system kernel-installed but initramfs-missing →
            # unbootable). A dry run installs nothing, so it takes no sentinel
            # or lock (3.5.0-B141).
            with (contextlib.nullcontext() if options.dry_run else sentinel_scope(
                options.state_dir,
                "kernel",
                recovery=constants.kernel_recovery(),
                retry_cmd="sysforge run kernel",
                pkgname=fdo_eff_pkgname,
                bootloader=bootloader,
                compiler=compiler or "default",
            )):
                progress.step("install")
                if options.dry_run:
                    _log.ui(f"[dry-run] would install {fdo_eff_pkgname} and wire it into boot")
                else:
                    try:
                        install_built_packages(
                            pkgbuild.parent, noconfirm=not config_review)
                    except RuntimeError as e:
                        if already_built:
                            # B7: AlreadyBuilt → install-as-built → install
                            # failure is the state that reproduces itself on
                            # every re-run (the stale package keeps
                            # short-circuiting the build). Point at the exit.
                            raise RuntimeError(
                                f"[KERNEL] {e}: installing a previously built "
                                "(stale) package failed; break the loop with a "
                                "fresh build: bump pkgver/pkgrel, or remove the "
                                "stale package(s) from PKGDEST and re-run."
                            ) from e
                        raise

                install.run_mkinitcpio(options.dry_run)
                install.update_bootloader(bootloader, options.dry_run)
                entry_version = None if options.dry_run else gates.installed_kernel_release(
                    pkgbuild.parent, build_dir=built_dir, reused=reused_config,
                    already_built=already_built)
                try:
                    install.sync_boot_entries(
                        pkgname, fdo_eff_pkgname, install.fdo_role(fdo_mode, fdo_propeller),
                        entry_version,
                        manage=manage_entries, prefix=entries_prefix, dry_run=options.dry_run,
                    )
                except RuntimeError as e:
                    raise RuntimeError(
                        f"[KERNEL] {fdo_eff_pkgname} is installed (initramfs and "
                        f"bootloader updated) but its boot entry could not be "
                        f"written: {e}; fix that and re-run `sysforge run kernel`, "
                        'or set boot_entries = "off" in kernel.toml and add an '
                        "entry by hand"
                    ) from e

                # Gate 3 — post-install boot-readiness (raises on brick). Inside
                # the sentinel so an unbootable result blocks the next run for
                # recovery. Keyed on the *installed* name: an FDO use-build is
                # renamed to its role name (<pkg>-sysforge-fdo / -propeller), so
                # /boot/vmlinuz-<that> is what must exist.
                if not options.dry_run:
                    progress.step("verify")
                    gates.gate3_verify(
                        pkgbuild.parent, fdo_eff_pkgname, bootloader,
                        build_dir=built_dir, reused=reused_config,
                        already_built=already_built,
                    )

        # Record round: write round.toml for capture (vmlinux tree, profiled
        # pkgver, pinned-profile hash). Outside the sentinel (install and Gate 3
        # already succeeded) and best-effort, so a sidecar failure never strands
        # a recovery sentinel over a good install. Use round: record the
        # applied-profile fingerprint (applied.toml). pkgver was read inside the
        # build lock from the build makepkg actually ran (fdo.built_pkgver).
        if not options.dry_run:
            fdo.finish_fdo_build(
                fdo_plan, built_dir=built_dir, pkgver=fdo_built_pkgver)

        _log.info(f"Kernel stage complete: {fdo_eff_pkgname}")

# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""
update.py — check for and rebuild outdated sysforge-managed packages

Iteration scope is the live install set: every installed AUR package
(`pacman -Qm`) plus repo packages selected by an override in packages.toml.
packages.toml entries apply as overrides where present (see
DESIGN.md §Package Manifest); installed packages with no entry use defaults.

Compares installed package versions against the latest PKGBUILD versions in
pkgbuild_src_dir (after source sync), then rebuilds packages where the
PKGBUILD is newer than what is installed.

VCS packages (-git, -svn, -hg, -bzr) carry a static seed pkgver that does
not reflect upstream HEAD; their real version is computed by pkgver() at
build time. Without --devel they are flagged DEVEL and skipped. With
--devel each VCS pkgbase has its pkgver() resolved up-front (a one-shot
makepkg --nobuild pass) and vercmp'd against the installed version, so
only packages whose upstream actually advanced are rebuilt.

Phases:
    0. Init — load state, config, packages.toml overrides, open unified log
    1. Package set assembly — walk pacman -Qm + override-tagged repo
    2. Source sync — batched RPC + shallow fetch via SourceSyncScheduler
    3. Version check — parallel PKGBUILD parsing + vercmp
    4. Summary + dry-run gate, then the PKGBUILD reviews and the plan's
       confirmation, then the system upgrade when one was asked for
    5+6. Build + install — delegated to build_core.build_and_install (the
         shared engine behind `build` and `update`: makedep pre-install, AUR
         dep build, makepkg with -s/-i stripped, deferred bulk install). The
         --install-only artifact-scan path stays here and reuses
         build_core.install_built.

Public API:
    cmd_update(args)
"""
import argparse
import os
import re
import sys
import tomllib
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from typing import Any
from pathlib import Path

from sysforge.primitives.sleep_inhibit import WHAT_SLEEP
from sysforge import log

_log = log.get_logger("UPDATE")
import contextlib

from sysforge import build_core
from sysforge import update_plan
from sysforge.build_core import _find_existing_artifacts
from sysforge.verbs.shared import entry_is_inert
from sysforge.pipeline.state import (
    PipelineState,
    get_toolchain_fingerprint,
    get_toolchain_variant,
    resolve_state_dir,
)
from sysforge.primitives.aur import fetch_aur_name_cache
from sysforge.primitives.build_state import (
    BuildState,
    group_by_pkgbase,
)
from sysforge.primitives.config import (
    expand_package_groups,
    load_config,
    load_conflict_groups,
    load_consumes_inference,
    load_preserved_system_tokens,
    load_sysforge_toml,
    parse_system_makepkg_conf,
    resolve_flag_default,
    resolve_tristate_flag,
)
from sysforge.primitives.flag_drift import (
    STATUS_PARSE_ERROR,
    builds_with_repo_compiler,
    current_compiler,
    current_sandboxed,
    drift_candidate,
    resolve_flag_drift,
)
from sysforge.primitives.pipeline_state import variant_family, variant_for_compiler
from sysforge.primitives.llvm_state import (
    collect_llvm_state,
    preflight_suppressed,
)
from sysforge.primitives.llvm_state import (
    render_preflight as render_llvm_preflight,
)
from sysforge.build.makepkg_wrapper import expand_makepkg_flags
from sysforge.primitives import build_estimate, json_out, pager
from sysforge.primitives.opt_out import OptOutError, OptOutList
from sysforge.primitives.pacman import (
    checkupdates_map,
    diff_installed,
    get_all_installed_packages,
    get_pkgdest,
    read_pkgname_from_file,
)
from sysforge.primitives.paths import resolve_packages_path
from sysforge.primitives.pkgbuild_meta import parse_pkgbuild
from sysforge.primitives.pkgbuild_review import (
    MODE_PROMPT,
    ReviewPolicy,
    change_summary,
    resolve_review_policy,
)
from sysforge.primitives.prompt import is_interactive, no_prompt_reason, prompt_choice
from sysforge.primitives.privilege import privileged_argv
from sysforge.primitives.resource_guard import lift_for_child
from sysforge.primitives.profile import (
    match_rules,
    resolve_consumes,
    resolve_profile,
)
from sysforge.primitives import build_sandbox
from sysforge.primitives import net_policy
from sysforge.primitives import restart_probe
from sysforge.primitives import sudo_session
from sysforge.primitives.source_sync import (
    STATUS_FROZEN,
    STATUS_PURGE_REFUSED,
    get_scheduler,
)
from sysforge.primitives.timing import PhaseTimer, render_report
from sysforge.primitives.toolchain_preflight import (
    auto_remediate as auto_remediate_toolchain,
)
from sysforge.primitives.toolchain_preflight import (
    collect_required_toolchains,
)
from sysforge.primitives.toolchain_preflight import (
    render_preflight as render_toolchain_preflight,
)
from sysforge.primitives.toolchain_preflight import (
    run_preflight as run_toolchain_preflight,
)
from sysforge.ui import progress as _ui_progress  # noqa: E402
from sysforge.update_assemble import split_toolchain_first
from sysforge.update_assemble import _assemble_package_set
from sysforge.update_result import _UpdateResult
from sysforge.update_summary import (
    ResultSummary,
    _pkgbase_label,
    _print_result_summary,
    _print_summary,
    render_versions_report,
)
from sysforge.update_split import annotate_split_members
from sysforge.update_sync import _sync_sources
from sysforge.update_version import _check_one_pkgbase

# Escape sequences to restore the terminal after an interrupted child that
# entered alt-screen / hid the cursor / left SGR state set (e.g. a pager
# killed by Ctrl-C). Written verbatim to stdout from the cmd_update finally
# block when stdout is a TTY. ``?1049l`` also restores the saved cursor even
# when no alt-screen was entered (xterm, xterm.js), and the progress bar leaves
# a stale one, so the leading DECSC makes that restore a no-op (3.5.0-B132).
_TERMINAL_RESET = "\x1b7\x1b[?1049l\x1b[?25h\x1b[0m"


def _resolve_drift_axes(args, update_cfg=None) -> tuple[bool, bool, bool]:
    """Resolve (all, toolchain, flag) rebuild-on-drift from CLI + [update].

    ``--rebuild-on-drift`` (or ``[update] rebuild_on_drift``) is the umbrella
    that opts into both axes. A flag beats the config, a per-axis flag beats
    the umbrella flag, and ``--no-…`` turns a kind off for one run even when the
    config has it on (``config.resolve_tristate_flag``, 4.0.1-B7).

    ``[update]`` lives in sysforge.toml (alongside ``[build]``/``[safety]``),
    not profiles.toml — loaded via ``load_sysforge_toml()`` unless a config
    dict is injected directly (tests).
    """
    if update_cfg is None:
        update_cfg = load_sysforge_toml().get("update", {})
    ucfg = dict(update_cfg or {})
    # A flag beats the config, and a specific flag beats the umbrella
    # (--no-rebuild-on-drift turns off both kinds unless one is asked for by
    # name); with no flag, either config key turns a kind on (4.0.1-B7).
    flag_all = getattr(args, "rebuild_on_drift", None)
    rebuild_all = resolve_tristate_flag(flag_all, ucfg.get("rebuild_on_drift"))

    def _kind(flag, key):
        default = (flag_all if flag_all is not None
                   else bool(ucfg.get(key)) or bool(ucfg.get("rebuild_on_drift")))
        return resolve_tristate_flag(flag, default)

    return (rebuild_all,
            _kind(getattr(args, "rebuild_on_toolchain_drift", None),
                  "rebuild_on_toolchain_drift"),
            _kind(getattr(args, "rebuild_on_flag_drift", None), "rebuild_on_flag_drift"))


def _suppress_pagers_in_env(interactive: bool) -> None:
    """Force PAGER/GIT_PAGER/SYSTEMD_PAGER/LESS to non-paging values.

    Applied for the lifetime of cmd_update when ``--interactive`` is not
    set, so no subprocess (pacman post-install hooks, git, systemd tools
    invoked by hooks, makepkg subshells, meson configure, etc.) inherits
    a $PAGER that would put the terminal into alt-screen mode.

    Override (not setdefault): an exported ``PAGER=less`` from the user's
    .zshrc is a preference for *interactive shells*, not consent to be
    paged in the middle of a batch update. The only opt-in for paging is
    ``--interactive``, which short-circuits this function entirely.
    sysforge's own paging is not a subprocess: the user's values are saved
    first (``pager.remember_user_pager``) for ``maybe_pager`` to use.
    """
    if interactive:
        return
    # sysforge's own pager (the review gate's diff view) keeps the user's.
    pager.remember_user_pager()
    os.environ["PAGER"] = "cat"
    os.environ["GIT_PAGER"] = "cat"
    os.environ["SYSTEMD_PAGER"] = "cat"
    os.environ["LESS"] = "-RFX"


def _toolchain_preflight_for_batch(to_build, config, args) -> bool:
    """Run the toolchain preflight against ``to_build``.

    Returns ``True`` when the batch may proceed (everything green or all
    failures cleared by auto-remediation), ``False`` when the user should
    fix something and re-invoke (and a fix-it block has been printed).
    """
    if getattr(args, "no_toolchain_preflight", False):
        return True

    inference_map = load_consumes_inference()
    conflict_groups = load_conflict_groups()
    rules = config.get("rules", [])

    # Matches `RUSTUP_TOOLCHAIN=stable`, `export RUSTUP_TOOLCHAIN=nightly`,
    # `RUSTUP_TOOLCHAIN="1.78"`, etc. Picked up from the build()/check() body
    # so the preflight probes the toolchain the PKGBUILD will actually use,
    # not the workstation's default. First pin in any function body wins —
    # if a PKGBUILD pins different toolchains across functions, that's
    # already ambiguous behaviour we'd defer to makepkg anyway.
    _rustup_pin_re = re.compile(r"RUSTUP_TOOLCHAIN[ \t]*=[ \t]*[\"']?([^\s\"';#]+)")

    per_pkg: dict[str, frozenset[str]] = {}
    lib32: set[str] = set()
    rust_pins: dict[str, str] = {}
    compilers: set[str] = set()
    for r in to_build:
        if r.pkgbuild_path is None:
            continue
        # Wide except: preflight is best-effort. If any per-package resolution
        # blows up (malformed PKGBUILD, missing profile, etc.) we skip that
        # package and let the actual build path surface the real error.
        try:
            pkgmeta = parse_pkgbuild(r.pkgbuild_path)
            matched = match_rules(pkgmeta, rules)
            resolved = resolve_profile(pkgmeta, matched, config, conflict_groups)
            consumes = resolve_consumes(resolved, pkgmeta, inference_map)
        except Exception as e:
            _log.warn(f"preflight: skipping {r.pkgbase}; {e}")
            continue
        per_pkg[r.pkgbase] = consumes
        # The resolved compiler(s) for this package — checked for executability
        # by the preflight so a broken toolchain (e.g. a clang that can't run)
        # aborts before any build instead of failing each package at compiler
        # detection.
        for key in ("CC", "CXX"):
            val = resolved.get(key)
            if val:
                compilers.add(val)
        # split-package PKGBUILDs may have multiple pkgnames; if any of them
        # is a lib32-* name, the whole pkgbase needs the i686 cross target.
        if any(str(n).startswith("lib32-") for n in r.pkgnames):
            lib32.add(r.pkgbase)
        functions = pkgmeta.get("functions") or {}
        for body in (functions.get("build", ""), functions.get("check", "")):
            m = _rustup_pin_re.search(body or "")
            if m:
                rust_pins[r.pkgbase] = m.group(1)
                break

    required = collect_required_toolchains(
        per_pkg, frozenset(lib32), rust_pins, frozenset(compilers)
    )
    if not required:
        return True

    report = run_toolchain_preflight(required)
    if report.failed:
        report = auto_remediate_toolchain(report)
    if report.failed:
        _log.ui(render_toolchain_preflight(report, classify=True))
        return False

    rendered = render_toolchain_preflight(report, classify=True)
    if rendered:
        _log.ui(rendered)
    return True


# ---------------------------------------------------------------------------
# packages.toml loader
# ---------------------------------------------------------------------------

def _load_overrides(path: Path) -> tuple[dict, dict[str, dict]]:
    """Load packages.toml and return (build_cfg, overrides_by_name).

    `overrides_by_name` is keyed by package name; each value is the raw
    [[package]] entry dict. Entries are *overrides* applied to the live
    install set — they do not declare what should be installed.

    Emits a warn for any inert override entry (no behavior-changing field
    set) — those have no effect and should be removed.

    Returns ({}, {}) if the file does not exist or cannot be parsed.
    """
    if not path.exists():
        return {}, {}
    try:
        with path.open("rb") as f:
            data = tomllib.load(f)
        build_cfg = dict(data.get("build", {}))
        overrides: dict[str, dict] = {}
        for entry in expand_package_groups(data):
            name = entry.get("name")
            if not name:
                continue
            overrides[name] = entry
            # Group-derived entries without defaults are legitimately inert at
            # steady-state (their meaning is the bootstrap install set) — only
            # hand-written [[package]] entries get the cleanup nudge.
            if entry_is_inert(entry) and "group" not in entry:
                _log.warn(
                    f"{name}: inert override (no behavior-changing field); "
                    "has no effect; remove or add enable_build_from_source/cache/reason"
                )
        return build_cfg, overrides
    except Exception:
        return {}, {}


# ---------------------------------------------------------------------------
# Phase 5 helpers
# ---------------------------------------------------------------------------
# Built-artifact discovery (_find_existing_artifacts) and failure recording
# (_record_build_failure) live in sysforge.build_core, the shared build engine
# behind both `build` and `update`. They are imported at the top of this module.


# ---------------------------------------------------------------------------
# Pacman hook sentinels (libalpm PostTransaction reminder consumption)
# ---------------------------------------------------------------------------

# Path is fixed by the libalpm hooks shipped under /usr/share/libalpm/hooks/
# (see PKGBUILD package() and tools/pacman-hook-helper.sh). The matching
# tmpfiles.d entry creates the directory on package install; this function
# tolerates a missing dir for installs that predate the hooks.
_SENTINEL_DIR = Path("/var/lib/sysforge/sentinels")

_SENTINEL_REMINDERS = {
    "kernel": (
        "Kernel package(s) changed since last sysforge run: review whether "
        "kernel-dependent AUR packages (nvidia-dkms, *-headers, vbox modules) "
        "need a `sysforge update`."
    ),
    "toolchain": (
        "Toolchain package(s) (llvm/clang/gcc) changed since last sysforge "
        "run: packages built against the prior toolchain may want a rebuild; "
        "PGO profdata cached under toolchain.toml `pgo_store` may be stale."
    ),
}


def _prune_managed_boot_entries() -> None:
    """A kernel package was removed/changed: drop sysforge-managed loader entries
    whose image is gone (3.3.0-F5). Best-effort; never fails `update`."""
    try:
        from sysforge.pipeline.stages.kernel import config as kconfig
        from sysforge.pipeline.stages.kernel import install as kinstall
        kc = kconfig.load()
        if kc is None:
            return
        manage, _ = kconfig.resolve_boot_entries(kc, kconfig.resolve_bootloader(kc, None))
        kinstall.prune_boot_entries(manage=manage, dry_run=False)
    except Exception as e:
        _log.warn(f"could not prune stale sysforge boot entries: {e}")


def _read_only_run(args) -> bool:
    """``--dry-run`` and the list-and-exit reports never mutate the system."""
    return any(getattr(args, k, False) is True for k in ("dry_run", "explain_drift", "versions"))


def _consume_pacman_hook_sentinels(
    silent: bool = False, reminders_only: bool = False,
    *, prune_boot_entries: bool = True,
) -> None:
    """Surface kernel/toolchain reminders dropped by pacman PostTransaction
    hooks since the last `sysforge update` run, then unlink them.

    The buildstate + self-install sentinels feed the external-install demotion
    reconcile (see ``_reconcile_external_demotions``). The start-of-run call
    passes ``reminders_only=True`` so those two survive for the reconcile step;
    the end-of-run call (default) clears them along with any kernel/toolchain
    sentinels sysforge's own Phase 5 (pacman -U) / Phase 6.5 (pacman -Syu)
    transactions just dropped, so they don't re-fire on the next invocation.

    silent=True suppresses the kernel/toolchain warnings but still unlinks.
    ``prune_boot_entries=False`` skips the privileged managed-entry prune (read-only
    update routes: ``--dry-run`` and the drift/versions reports).
    """
    if not _SENTINEL_DIR.is_dir():
        return
    for kind, reminder in _SENTINEL_REMINDERS.items():
        path = _SENTINEL_DIR / kind
        if path.exists():
            if not silent:
                _log.warn(reminder)
            if kind == "kernel" and prune_boot_entries:
                _prune_managed_boot_entries()
            with contextlib.suppress(OSError):
                path.unlink()
    if reminders_only:
        return
    from sysforge.primitives.install_reconcile import clear_reconcile_sentinels
    clear_reconcile_sentinels(_SENTINEL_DIR)


def _consume_artifact_sentinel(silent: bool = False) -> None:
    """Surface artifact-inventory changes flagged by the ``artifacts`` pacman
    PostTransaction hook since the last run, then unlink the sentinel.

    The hook only records that *a* transaction happened; the real check runs
    here, as the user, where the registry + ignore-list live. Warn only when
    something actually drifted or a new candidate appeared — most transactions
    touch nothing in the inventory, so a fixed reminder would be pure noise
    (this is why it is not a static ``_SENTINEL_REMINDERS`` entry). Best-effort:
    a corrupt registry/ignore-list or IO error never aborts ``sysforge update``;
    the sentinel is unlinked regardless.

    ``silent=True`` unlinks without scanning or warning — the end-of-run clear
    of a sentinel sysforge's own Phase 5/6.5 transactions just dropped.
    """
    path = _SENTINEL_DIR / "artifacts"
    if not path.exists():
        return
    if not silent:
        from sysforge.primitives import artifacts
        drifted: list = []
        new_cands: list = []
        try:
            registry = artifacts.ArtifactRegistry()
            ignore = artifacts.IgnoreList()
            drifted = artifacts.iter_drifted(registry)
            new_cands = artifacts.iter_offerable(registry, ignore)
        except (artifacts.ArtifactError, OSError):
            drifted, new_cands = [], []
        if drifted or new_cands:
            parts: list[str] = []
            if drifted:
                parts.append(
                    f"{len(drifted)} managed artifact(s) no longer match what "
                    "you deployed: see `sysforge artifact list`"
                )
            if new_cands:
                parts.append(
                    f"{len(new_cands)} new adoptable candidate(s): run "
                    "`sysforge artifact review`"
                )
            _log.warn("; ".join(parts))
    with contextlib.suppress(OSError):
        path.unlink()


def _reconcile_external_demotions(bs: BuildState, *, read_only: bool = False) -> None:
    """Demote source-built packages reinstalled externally via ``pacman -S``.

    Through ``install_reconcile.consume_external_installs`` (the sync-repo
    filter, the demotion, the removed packages' failure clear and the
    sentinel clear), then saves if anything
    changed. Best-effort — a sentinel/IO error never aborts the
    update. Stage-owned packages are exempt (handled in BuildState).

    ``read_only`` (``--dry-run`` and the reports) demotes in memory only, so
    the preview matches what a real run would do, and neither saves nor
    unlinks the sentinels the real run still needs (3.5.0-B97).
    """
    from sysforge.primitives.install_reconcile import consume_external_installs
    try:
        result = consume_external_installs(bs, _SENTINEL_DIR, read_only=read_only)
        if result.changed and not read_only:
            bs.save()
        if result.demoted and not read_only:
            _log.info(
                "demoted "
                f"{len(result.demoted)} source-built package(s) reinstalled from "
                f"the repo: {', '.join(sorted(result.demoted))}"
            )
        if result.cleared_failures and not read_only:
            _log.info(
                "cleared the build failure of "
                f"{len(result.cleared_failures)} removed package(s): "
                f"{', '.join(result.cleared_failures)}"
            )
    except Exception as e:
        _log.info(f"external-install reconcile skipped (non-fatal): {e}")


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

def cmd_update(args) -> int:
    """Entry point for `sysforge update`. Returns the run's exit code."""

    # reminders_only: leave the buildstate + self-install sentinels in place so
    # the body's _reconcile_external_demotions can read them; it unlinks them.
    prune = not _read_only_run(args)
    _consume_pacman_hook_sentinels(reminders_only=True, prune_boot_entries=prune)
    _consume_artifact_sentinel()
    _suppress_pagers_in_env(getattr(args, "interactive", False))

    try:
        return _cmd_update_body(args)
    finally:
        # B2: sysforge's own Phase 5 (pacman -U) / Phase 6.5 (pacman -Syu)
        # transactions drop kernel/toolchain reminder sentinels. Swallow them
        # here so an early return or exception after Phase 6.5 can't leave
        # sysforge's own change to be re-surfaced as an external "changed since
        # last run" reminder on the next invocation. reminders_only=True leaves
        # the reconcile (buildstate/self-install) sentinels for the body's
        # reconcile step; on the error path they persist for the next run, where
        # sysforge's own -U entries appear in both and cancel out. The body's
        # end-of-run call still clears the reconcile pair on the success path.
        _consume_pacman_hook_sentinels(
            silent=True, reminders_only=True, prune_boot_entries=prune)
        _consume_artifact_sentinel(silent=True)
        # Defensive: if any subprocess (pacman hook, makepkg subshell, etc.)
        # entered alt-screen mode and died without restoring, emit the reset
        # so the caller's scrollback isn't lost. No-op when stdout isn't a
        # TTY (CI, pipes).
        if sys.stdout.isatty():
            try:
                sys.stdout.write(_TERMINAL_RESET)
                sys.stdout.flush()
            except (OSError, ValueError):
                pass


def _sample(names, limit: int = 3) -> str:
    """``a, b, c (+N more)`` — the capped list the drift notices print."""
    more = f" (+{len(names) - limit} more)" if len(names) > limit else ""
    return ", ".join(names[:limit]) + more


def _partition_flag_drift(drifted_bases, results, fold_owner):
    """Split flag-drifted pkgbases into what ``--rebuild-on-flag-drift`` queues
    and what it cannot (3.2.0-B40).

    Queued: in this run's walk, buildable (a resolvable PKGBUILD) and either
    ``UP_TO_DATE`` (promoted below) or already ``NEEDS_REBUILD``. Everything
    else is returned with the command that would rebuild it — the owning
    stage for a stage-owned fold entry (``fold_owner`` maps pkgbase →
    ``owner_stage``), otherwise ``sysforge build <pkg>``. Pure; mirrors the
    promotion loop's predicate so the notice cannot promise what it skips.
    """
    by_base = {r.pkgbase: r for r in results}
    queued: list[str] = []
    not_queued: list[tuple[str, str]] = []
    for pb in drifted_bases:
        r = by_base.get(pb)
        if (
            r is not None
            and r.pkgbuild_path is not None
            and r.action in ("UP_TO_DATE", "NEEDS_REBUILD")
        ):
            queued.append(pb)
            continue
        owner = fold_owner.get(pb)
        not_queued.append(
            (pb, f"`sysforge run {owner}`" if owner else f"`sysforge build {pb}`")
        )
    return queued, not_queued


def _detect_stage_owned_updates(
    stage_owned_packages, *, all_installed, sync_failures,
    rpc_version_by_base, pacman_updates_map, skip_sync_check, offline,
) -> list[tuple[str, str | None, str | None, str]]:
    """Advisory-only: which stage-owned packages have a newer upstream version.

    Reuses the same per-pkgbase check the walk runs. Respects the offline gate
    exactly as the main walk does — offline skips the network check, so no
    advisory is produced. Best-effort: a None/failed check omits that package.
    """
    if offline or not stage_owned_packages:
        return []
    pkgbase_map, pkgbase_entry = group_by_pkgbase(stage_owned_packages)
    advisories: list[tuple[str, str | None, str | None, str]] = []
    for pkgbase, pkgnames in sorted(pkgbase_map.items()):
        entry = pkgbase_entry[pkgbase]
        owner = entry.get("owner_stage", "")
        if entry.get("source") == "repo":
            # 3.0.0-B1: stage-owned packages are excluded from the walk and so
            # from _sync_sources, which leaves a `source = "repo"` checkout on
            # the detached-HEAD pin `_pin_repo_checkout` left behind — it only
            # advances inside the owning stage's own run. _check_one_pkgbase
            # would compare the installed version against that pinned tree's
            # pkgbuild_ver, which are the same value by construction, so the
            # advisory this feature exists for never fired. Read the candidate
            # from pacman's sync DB instead: it is the authority the pin itself
            # targets, and it is offline-safe (local /var/lib/pacman/sync).
            # The walk's exclusion and the pin's lifecycle stay untouched —
            # syncing stage-owned sources from `update` is exactly the
            # double-processing the owner_stage skip exists to prevent.
            hit = _stage_owned_repo_advisory(
                pkgbase, pkgnames, all_installed, owner,
                origin=entry.get("origin_pkgbase"))
            if hit is not None:
                installed_ver, candidate_ver = hit
                advisories.append((pkgbase, installed_ver, candidate_ver, owner))
            continue
        try:
            r = _check_one_pkgbase(
                pkgbase, pkgnames, entry, sync_failures, all_installed,
                set(), skip_sync_check, rpc_version_by_base, False, None,
                pacman_updates_map,
            )
        except Exception:  # noqa: S112 — best-effort per-pkgbase check, skip on failure
            continue
        if r is not None and r.action in ("NEEDS_REBUILD", "NEEDS_PACMAN_UPGRADE"):
            advisories.append((pkgbase, r.installed_ver, r.pkgbuild_ver, owner))
    return advisories


def _stage_owned_repo_advisory(
    pkgbase: str, pkgnames: list[str], all_installed: dict[str, str],
    owner: str = "", origin: str | None = None,
) -> tuple[str, str] | None:
    """Sync-DB candidate for a stage-owned ``source = "repo"`` pkgbase.

    Returns ``(installed_ver, candidate_ver)`` when the sync DB carries a
    version newer than what is installed, else ``None``. Best-effort: an
    unresolvable name, a package the sync DB does not know, or a vercmp
    failure omits the advisory rather than raising — this path is advisory
    only and must never fail an update run (3.0.0-B1).

    ``origin`` is the stock upstream base of a locally renamed build (the
    kernel's ``linux`` → ``linux-sysforge``): the sync DB knows only that
    name, so a miss on the renamed one retries it, as the repo pin does
    (2.1.0-B12). Without it a renamed kernel never advised (4.0.0-B6).
    """
    from sysforge.primitives.pacman import get_pacman_sync_version
    from sysforge.primitives.version import vercmp

    # A split package's members all track the pkgbase version; use the first
    # name that is actually installed and known to the sync DB.
    for name in sorted(pkgnames) or [pkgbase]:
        installed_ver = all_installed.get(name)
        if not installed_ver:
            continue
        try:
            candidate_ver = get_pacman_sync_version(name)
            if not candidate_ver and origin and origin != name:
                candidate_ver = get_pacman_sync_version(origin)
        except Exception:  # noqa: S112 — advisory only, skip on probe failure
            continue
        if not candidate_ver:
            continue
        try:
            newer = vercmp(candidate_ver, installed_ver) > 0
        except RuntimeError:
            continue
        # 3.5.0-B11: say which package, whose, and what the comparison meant;
        # vercmp's own line carries only the operands.
        subject = name if name == pkgbase else f"{name} ({pkgbase})"
        whose = f"{owner}-owned" if owner else "stage-owned"
        verdict = "newer than" if newer else "not newer than"
        _log.info(
            f"{whose} {subject}: repo {candidate_ver} is {verdict} "
            f"installed {installed_ver}"
        )
        return (installed_ver, candidate_ver) if newer else None
    return None


def _build_result_summary(
    *, results, built_pkgs, failed_pkgs, pacman_upgrade_pkgs,
    installed_deps, pgo_skipped_pkgs, cleansrc_failures,
    install_only, pacman_upgrade_failed, skipped, stage_owned_updates,
    system_upgrade_ran=False, sysupgrade_changes=None, not_installed=None,
    layout_findings=None, pgo_staleness_lines=None,
    review_refused=None, review_accepted=None, dep_failed=None,
) -> ResultSummary:
    """Assemble a ``ResultSummary`` from ``update``'s per-run state.

    Lives here (not in ``update_summary.py``) because it reads ``results``,
    keeping the renderer pure.
    """
    versions = {
        r.pkgbase: (r.installed_ver, r.pkgbuild_ver) for r in results
    }
    labels = {r.pkgbase: _pkgbase_label(r) for r in results if r.via}
    return ResultSummary(
        built_pkgs=list(built_pkgs),
        failed_pkgs=list(failed_pkgs),
        not_installed=dict(not_installed or {}),
        pacman_upgrade_pkgs=list(pacman_upgrade_pkgs),
        installed_deps=list(installed_deps),
        pgo_skipped_pkgs=list(pgo_skipped_pkgs),
        cleansrc_failures=list(cleansrc_failures),
        install_only=install_only,
        pacman_upgrade_failed=pacman_upgrade_failed,
        skipped=skipped,
        versions=versions,
        labels=labels,
        stage_owned_updates=list(stage_owned_updates),
        system_upgrade_ran=system_upgrade_ran,
        sysupgrade_changes=dict(sysupgrade_changes or {}),
        layout_findings=list(layout_findings or []),
        pgo_staleness_lines=list(pgo_staleness_lines or []),
        review_refused=dict(review_refused or {}),
        review_accepted=list(review_accepted or []),
        dep_failed=dict(dep_failed or {}),
    )


def _emit_restart_notice(*, emit) -> None:
    """One-line advisory when upgraded packages have not taken effect yet.

    Best-effort by construction: the update itself already succeeded, so a probe
    failure must never turn a successful run into a failed one.
    """
    try:
        report = restart_probe.scan_stale_processes()
    except Exception:  # noqa: BLE001 — advisory only; never fail a completed update
        return
    if not report.entries or report.highest_tier is None:
        return

    top_entries = [e for e in report.entries if e.tier == report.highest_tier]
    if any(restart_probe.is_kernel_entry(e) for e in top_entries):
        subject = "the running kernel"
    else:
        pkgs = sorted({e.package for e in top_entries if e.package})
        subject = ", ".join(pkgs) if pkgs else "some packages"
    action = {
        restart_probe.TIER_REBOOT: "reboot to apply",
        restart_probe.TIER_RELOGIN: "log out and back in to apply",
        restart_probe.TIER_RESTART_UNIT: "restart the affected service(s) to apply",
    }[report.highest_tier]
    emit(f"still running superseded code: {subject}; {action} "
         f"(details: sysforge doctor system --restart)")


def _emit_timings(timer: PhaseTimer, args) -> None:
    """Render the phase wall-clock report under [UPDATE].

    Always written at info level (lands in the unified log); promoted to UI
    output when --timings is set."""
    timer.stop()  # close any open start()-phase on early-exit paths
    emit = _log.ui if getattr(args, "timings", False) else _log.info
    for line in render_report(timer, title="Phase timings"):
        emit(line)


def _raise_if_frozen(frozen_sync_pkgs: dict) -> None:
    """Turn source-freeze denials into the run's non-zero exit — one home.

    3.0.0-F2: ``_cmd_update_body`` has several returns after the sync phase,
    and each one re-deriving "did the freeze refuse anything?" is how a fourth
    return added later silently exits 0 — the exact silent-success shape this
    feature exists to close. Every post-sync exit calls this instead. (The
    read-only ``--explain-drift`` / ``--dry-run`` returns sit *before* the sync
    phase and correctly exit 0.)

    ``RuntimeError`` is the runner's established "exit 1" seam
    (``verbs/runner.py`` catches it around ``execute()``).
    """
    if frozen_sync_pkgs:
        raise RuntimeError(
            f"{len(frozen_sync_pkgs)} package(s) refused by the source freeze: "
            f"{', '.join(sorted(frozen_sync_pkgs))}"
        )


def _failure_exit_code(
    *,
    failed_pkgs,
    install_failed: bool = False,
    pacman_upgrade_failed: bool = False,
    review_refused=(),
) -> int:
    """Turn a run's failure tallies into the process exit code — one home.

    3.0.0-B4: the summary already prints what failed, but automation reads
    the exit code, and every ``update`` route used to return 0 regardless.
    This is the counterpart of :func:`_raise_if_frozen` for the *non*-freeze
    failures: build failures, cleansrc ``STATUS_PURGE_REFUSED`` denials
    (both land in ``failed_pkgs``), a failed ``pacman -U`` install and a
    failed ``pacman -Syu``.

    A **partial** failure exits 1: one package out of twenty failing to
    build is still a run that did not do what was asked, and a wrapper that
    wants to tolerate it can compare the summary counts. The freeze path
    keeps its ``RuntimeError`` (``_raise_if_frozen``) because a refused sync
    leaves a sentinel worth prompting about; an ordinary build failure does
    not, so it travels as ``ExecResult.exit_code`` instead — non-zero exit
    without arming the recovery prompt (``verbs/runner.py``).

    A package refused at the review gate (``review_refused``, 3.0.0-F3) did
    not do what was asked either: exit 1, no recovery prompt, since nothing
    was built for it.

    Read-only routes (``--explain-drift``, ``--dry-run``) return before any of
    these tallies exist and keep exiting 0.
    """
    if failed_pkgs or install_failed or pacman_upgrade_failed or review_refused:
        return 1
    return 0


@dataclass
class UpdateRun:
    """The state one ``sysforge update`` run accumulates across its phases (3.2.0-F3).

    ``_cmd_update_body`` is the ordered list of phase functions in
    :data:`_PHASES`; each takes this record, reads what earlier phases left on
    it and writes what later ones need. A phase returns an exit code to end
    the run early (a dry-run or report gate, "nothing to rebuild", an abort)
    or ``None`` to continue. Grouped by the phase that first sets each field.
    """

    # Phase 0: inputs, state and config
    args: argparse.Namespace
    timer: PhaseTimer = field(default_factory=PhaseTimer)
    install_only: bool = False
    offline: bool = False
    state_dir: Path = field(init=False)  # set by _phase_init
    bs: BuildState = field(init=False)  # set by _phase_init
    active_variant: str | None = None
    active_fingerprint: str | None = None
    all_installed: dict[str, str] = field(default_factory=dict)
    unified_log_active: bool = False
    unified_log_path: Path = field(init=False)  # set by _phase_init
    config: dict = field(default_factory=dict)
    build_cfg: dict = field(default_factory=dict)
    overrides_by_name: dict[str, dict] = field(default_factory=dict)
    review_policy: ReviewPolicy = field(default_factory=ReviewPolicy)
    system_upgrade: bool = False
    # Phase 0.5: what the system upgrade would change; None when it does not
    # run before the builds (not requested, deferred, nothing to upgrade).
    sysupgrade_names: list[str] | None = None
    # {pkgname: libraries it links that the upgrade removes} (4.1.0-F9).
    lib_changes: dict[str, list] = field(default_factory=dict)
    llvm_preflight_text: str | None = None
    # Phase 4.7: the system upgrade, run before anything is built (4.1.0-F5).
    # ``sysupgrade_early`` is True once it ran (whatever its exit); False
    # leaves the upgrade to the trailing Phase 6.5 -Syu, as before.
    sysupgrade_early: bool = False
    sysupgrade_early_failed: bool = False
    sysupgrade_early_changes: dict = field(default_factory=dict)
    # What it changed, for the mesa smoke trigger; None when unknown.
    sysupgrade_early_changed: set[str] | None = field(default_factory=set)
    # Why it was left for the end, for the plan; None when it was not.
    sysupgrade_deferred: str | None = None
    # Phase 1-2: package set and source sync
    stage_owned_packages: Any = None
    unrecorded_names: set[str] = field(default_factory=set)
    pkgbase_map: dict[str, list[str]] = field(default_factory=dict)
    pkgbase_entry: dict[str, dict] = field(default_factory=dict)
    rpc_version_by_base: dict[str, str] = field(default_factory=dict)
    sync_failures: dict = field(default_factory=dict)
    pacman_updates_map: dict[str, str] | None = None
    # Phase 3-4: version verdicts and drift
    skip_sync_check: bool = False
    results: list[_UpdateResult] = field(default_factory=list)
    _rebuild_tc_drift: bool = False
    _rebuild_fl_drift: bool = False
    drifted: list[tuple[str, str, str]] = field(default_factory=list)
    flag_drifted: list[tuple[str, list[str]]] = field(default_factory=list)
    # pkgbase -> why it was promoted to a rebuild: --rebuild-on-*-drift
    # ("toolchain drifted" | "flags drifted") or a library it needs is gone
    # (LINKAGE_REASON, 4.1.0-F6); filled by _phase_plan.
    promoted: dict[str, str] = field(default_factory=dict)
    # Broken packages this run set out to repair, checked again at the end.
    repairing: set[str] = field(default_factory=set)
    # pkgbase -> its verdict before the forecast made it a rebuild; checked
    # after the upgrade.
    forecast_bases: dict[str, str] = field(default_factory=dict)
    # What the review before the upgrade decided (4.1.0-F9).
    early_review: build_core.BuildOutcome = field(default_factory=build_core.BuildOutcome)
    # What this run is about to change (3.1.0-F4); built by _phase_plan.
    plan: "update_plan.Plan | None" = None
    # The pkgbases whose build times the confirmed plan listed (4.2.0-F8).
    timed_bases: frozenset[str] = frozenset()
    # Phase 5: build
    to_build: list[_UpdateResult] = field(default_factory=list)
    pending_pacman_upgrade: list[_UpdateResult] = field(default_factory=list)
    cleansrc_failures: dict[str, str] = field(default_factory=dict)
    frozen_sync_pkgs: dict[str, str] = field(default_factory=dict)
    sysupgrade_pending: bool = False
    built_pkgs: list[str] = field(default_factory=list)
    failed_pkgs: list[str] = field(default_factory=list)
    pgo_skipped_pkgs: list[str] = field(default_factory=list)
    review_skipped_pkgs: list[str] = field(default_factory=list)
    review_refused: dict[str, str] = field(default_factory=dict)
    review_accepted: list[str] = field(default_factory=list)
    install_failed: bool = False
    not_installed: dict[str, str] = field(default_factory=dict)
    outcome: build_core.BuildOutcome | None = None


def _phase_init(run: UpdateRun) -> int | None:
    """Phase 0: Init."""
    _ui_progress.phase("loading state and config")
    run.timer = PhaseTimer()
    run.install_only = getattr(run.args, "install_only", False)
    # --explain-drift implies offline (3.4.0-B14): both drift axes read only
    # build_state and the local PKGBUILDs, so fetching sources first is network
    # I/O the report never uses.
    explain_drift = getattr(run.args, "explain_drift", False) is True
    run.offline = (getattr(run.args, "offline", False) or run.install_only
                   or explain_drift)
    if run.install_only or explain_drift:
        run.args.offline = True

    run.state_dir, _ = resolve_state_dir(getattr(run.args, "state_dir", None))
    run.bs = BuildState(run.state_dir)
    # The AUR name list feeds shell completion only. Refresh it only when this
    # run tracks something from the AUR, so an AUR-free user's update makes no
    # AUR request (3.1.0-F3); [aur] enabled = false makes it a no-op as well.
    if not run.offline and any(
            (e or {}).get("source") == "aur" for e in run.bs.all_packages().values()):
        fetch_aur_name_cache()

    # External-install demotion: a source-built package reinstalled from the
    # repo via `pacman -S` (buildstate hook target, minus sysforge's own
    # pacman -U self-install targets) is demoted back to a plain pacman marker
    # so this run doesn't rebuild it from source and undo the user's switch.
    _reconcile_external_demotions(run.bs, read_only=_read_only_run(run.args))

    _read_installed_state(run)

    # Unified log — always on, always truncate.
    run.unified_log_active = not getattr(run.args, "dry_run", False)
    run.unified_log_path = (
        Path(run.args.log_dir) if getattr(run.args, "log_dir", None) else run.state_dir
    ) / log.verb_log_name(UpdateVerb.name)
    if run.unified_log_active:
        try:
            log.open_unified_log(run.unified_log_path, purge=True, label="sysforge update")
            _log.info(f"Unified log: {run.unified_log_path}")
        except OSError as e:
            run.unified_log_active = False
            _log.warn(
                f"Cannot write unified log to {run.unified_log_path}: {e}; "
                f"logging to terminal only"
            )

    config_paths = ([Path(run.args.profile_conf)]
                    if getattr(run.args, "profile_conf", None) else None)
    run.config = load_config(config_paths=config_paths) or {}
    if getattr(run.args, "packages", None):
        run.config["packages_file"] = run.args.packages

    packages_path = resolve_packages_path(run.config)
    run.build_cfg, run.overrides_by_name = _load_overrides(packages_path)

    # PKGBUILD review gate (3.0.0-F3): prompt at a terminal, refuse an
    # untrusted change without one; [build] review = "accept" / false and
    # --review / --no-review adjust it. One resolver for update and build.
    run.review_policy = resolve_review_policy(run.args, run.build_cfg)

    # 3.0.0-F4: the trailing `pacman -Syu` (Phase 6.5) is an update-run
    # option, not a consequence of `repo_mode`. Off by default, so a plain
    # run behaves exactly as before; --no-sysupgrade is the explicit-off leg
    # that outranks the config default (same shape as --no-review).
    if getattr(run.args, "no_sysupgrade", False):
        run.system_upgrade = False
    else:
        run.system_upgrade = resolve_flag_default(
            run.args, "sysupgrade", run.build_cfg, "system_upgrade")



def _run_syu(run: UpdateRun, *, noconfirm: bool
             ) -> tuple[int, dict | None, set[str] | None]:
    """One ``pacman -Syu``: its exit code, what it changed (name → (old, new))
    and the changed names, both ``None`` when the local-DB snapshot failed.

    The before/after snapshot (3.0.0-F5) is reporting-only and best-effort: a
    failed probe never fails an otherwise-successful upgrade. It feeds the
    flag route's change report and the mesa smoke trigger (3.2.0-F10).
    """
    # 3.4.0-B1: unattended like the rest of update — pacman's defaults answer
    # its prompts (a package conflict defaults to No and aborts the
    # transaction). --interactive hands the questions to the operator.
    cmd = privileged_argv(["pacman", "-Syu"])
    if noconfirm:
        cmd.append("--noconfirm")
    before: dict[str, str] | None = None
    try:
        before = get_all_installed_packages()
    except Exception:  # noqa: BLE001 — reporting only, never fatal
        _log.debug("system-upgrade report: pre-transaction snapshot failed")
    import subprocess as _subprocess
    with run.timer.phase("pacman -Syu"):
        rc = _subprocess.run(cmd, preexec_fn=lift_for_child).returncode  # noqa: TID251 — pacman -Syu is interactive and owns the TTY
    changes = None
    if before is not None:
        try:
            changes = diff_installed(before, get_all_installed_packages())
            _log.debug(f"system-upgrade report: {len(changes)} package(s) changed")
        except Exception:  # noqa: BLE001 — reporting only, never fatal
            _log.debug("system-upgrade report: post-transaction snapshot failed")
    return rc, changes, (set(changes) if changes is not None else None)


def _early_sysupgrade_names(run: UpdateRun) -> list[str] | None:
    """The packages ``pacman -Syu`` would change now, when it can run before
    the builds; else ``None``, with the reason in ``run.sysupgrade_deferred``.

    It stays at the end when it would touch a package sysforge builds (an
    ``IgnoreGroup = sf-build`` member that a newer repo package depends on):
    pacman pulls such a package into the transaction even under IgnoreGroup,
    and ``--noconfirm`` takes the stock build over the source-built one. After
    the builds, the run's own newer build satisfies the dependency instead. It
    also stays at the end when the transaction cannot be previewed.
    """
    from sysforge.primitives import pacman as _pacman
    preview = _pacman.sysupgrade_preview()
    if preview is None:
        _log.warn("system upgrade: could not preview the transaction; it runs "
                  "after the builds instead")
        run.sysupgrade_deferred = "no preview of the transaction"
        return None
    touched = sorted(set(preview) & _pacman.get_group_members(_pacman.IGNORE_GROUP))
    if touched:
        _log.warn(
            f"system upgrade: it would replace {', '.join(touched)}, which sysforge "
            f"builds ({_pacman.IGNORE_GROUP}), with the repo build; it runs after "
            "the builds instead, so this run's own build satisfies what needs it")
        run.sysupgrade_deferred = f"it would replace {', '.join(touched)} (sysforge builds)"
        return None
    return preview


def _phase_sysupgrade_preview(run: UpdateRun) -> int | None:
    """Phase 0.5: what the system upgrade will change, without changing it.

    Also forecasts which of sysforge's builds link a library the upgrade
    removes (4.1.0-F9), so their rebuilds are reviewed and listed with the
    rest before it runs. A dry run previews too; the other reports do not.
    """
    if not run.system_upgrade or run.offline or (
            _read_only_run(run.args) and not getattr(run.args, "dry_run", False)):
        return None
    _ui_progress.phase("previewing the system upgrade")
    names = _early_sysupgrade_names(run)
    if names is None:
        return None
    if not names:
        _log.info("system upgrade: nothing to upgrade")
        run.sysupgrade_early = True
        return None
    run.sysupgrade_names = names
    run.lib_changes = _forecast_lib_changes(names)
    return None


def _forecast_lib_changes(names: list[str]) -> dict[str, list]:
    """``linkage.forecast`` for an upgrade of *names*; empty, with a note, when
    it can't be made. The check after the upgrade does not depend on it."""
    from sysforge.primitives import linkage
    from sysforge.primitives import pacman as _pacman
    try:
        files = _pacman.get_all_package_files()
        # The files DBs are a big download: only for an upgrade with libraries.
        if not any(".so" in p.rsplit("/", 1)[-1] for n in names for p in files.get(n, [])):
            return {}
        new_files = _pacman.sysupgrade_file_lists()
        if new_files is None:
            _log.warn("system upgrade: could not read the new packages' file lists; "
                      "library changes are checked after it instead")
            return {}
        return linkage.forecast(new_files, files_by_pkg=files)
    except Exception as e:
        _log.warn(f"system upgrade: library changes not forecast ({e}); "
                  "they are checked after it instead")
        return {}


def _phase_sysupgrade(run: UpdateRun) -> int | None:
    """Phase 4.7: the system upgrade, before anything is built (4.1.0-F5).

    Run last, it left every build of the run compiled and linked against the
    repo state it was about to replace: a toolchain bump stamped them all with
    the old compiler (reported as drift by the next run), a soname bump left
    them linked against the removed library.

    It runs after the reviews and the plan's confirmation (4.1.0-F9), so a run
    asks its questions first. Reading diffs takes time and the mirror may have
    moved, so the transaction is previewed again: one that would now replace a
    sysforge build is left for the end.
    """
    if run.sysupgrade_names is None:
        return None
    _ui_progress.phase("previewing the system upgrade")
    names = _early_sysupgrade_names(run)
    if names is None:
        return None  # sysupgrade_pending stays set: Phase 6.5 runs it
    run.sysupgrade_early = True
    run.sysupgrade_pending = False
    if not names:
        return None
    _ui_progress.phase(None)
    _log.info(f"Running pacman -Syu before the builds ({len(names)} package(s))")
    with contextlib.ExitStack() as credentials:
        _hold_credentials(credentials)
        rc, changes, changed = _run_syu(
            run, noconfirm=not getattr(run.args, "interactive", False))
    run.sysupgrade_early_changes = changes or {}
    run.sysupgrade_early_changed = changed
    if rc != 0:
        _log.error(f"pacman -Syu exited {rc}; building against the system as it is")
        run.sysupgrade_early_failed = True
    return None


def _phase_recheck(run: UpdateRun) -> int | None:
    """Phase 4.8: check the build list against the upgraded system (4.1.0-F9).

    The list was made, reviewed and confirmed before the upgrade. Re-reads the
    toolchain identity and the installed set, drops what the upgrade made
    unnecessary, and adds what it drifted or broke. An addition is built
    without a second confirmation, but never unreviewed: the gate in
    ``build_and_install`` still asks about any source not accepted yet.
    """
    planned = {r.pkgbase for r in run.to_build}
    if run.sysupgrade_early and run.sysupgrade_names:
        _ui_progress.phase("checking the upgraded system")
        built_here = {n for r in run.to_build for n in r.pkgnames
                      if (run.bs.get(n) or {}).get("build_mode") not in (None, "pacman")}
        _reconcile_external_demotions(run.bs, read_only=False)
        _read_installed_state(run)
        for r in run.results:
            r.installed_ver = next((run.all_installed[n] for n in r.pkgnames
                                    if n in run.all_installed), r.installed_ver)
            if r.action == "NEEDS_REBUILD" and any(
                    n in built_here and (run.bs.get(n) or {}).get("build_mode") == "pacman"
                    for n in r.pkgnames):
                _log.ui(f"{r.pkgbase}: not rebuilt: the upgrade installed the repo package")
                r.action = "UP_TO_DATE"
        _report_llvm_state(run)
        run.timer.start("drift detection")
        _phase_toolchain_drift(run)
        _phase_flag_drift(run)
    _drop_wrong_forecasts(run)
    _promote_drift(run)
    _promote_broken_linkage(run)
    decided = {*run.early_review.review_skipped, *run.early_review.review_refused}
    _select_builds(run)
    run.to_build = [r for r in run.to_build if r.pkgbase not in decided]
    added = [r.pkgbase for r in run.to_build if r.pkgbase not in planned]
    if added:
        _log.ui(f"the system upgrade adds {len(added)} rebuild(s): " + ", ".join(
            f"{pb} ({run.promoted.get(pb, 'outdated')})" for pb in added))
    return None


def _drop_wrong_forecasts(run: UpdateRun) -> None:
    """Take back a rebuild listed only because of the forecast, once the files
    on disk show the package still finds its libraries. When that can't be
    checked the rebuild stays: it is only slower."""
    if not run.forecast_bases:
        return
    from sysforge.primitives import linkage
    rows = [r for r in run.results if r.pkgbase in run.forecast_bases]
    try:
        broken = linkage.broken_packages({n for r in rows for n in r.pkgnames})
    except Exception as e:
        _log.info(f"forecast rebuilds kept, the linkage check failed: {e}")
        return
    for r in rows:
        if not broken.keys() & set(r.pkgnames):
            r.action = run.forecast_bases[r.pkgbase]
            r.force_rebuild = False
            run.promoted.pop(r.pkgbase, None)
            _log.info(f"{r.pkgbase}: not rebuilt: it still finds its libraries")
    run.forecast_bases = {}


def _asks_before_changes(run: UpdateRun) -> bool:
    """Whether this run confirms before changing anything (3.1.0-F4): a
    terminal, no ``--yes``, ``[build] confirm_plan`` not false."""
    if getattr(run.args, "yes", False) or run.build_cfg.get("confirm_plan", True) is False:
        return False
    return bool(is_interactive() and sys.stdout.isatty())


def _read_installed_state(run: UpdateRun) -> None:
    """The toolchain identity and the installed set, read in Phase 0 and again
    after an early system upgrade (4.1.0-F5) changed both."""
    # Active toolchain variant — stamped onto every rebuild via BuildOptions
    # and used below to surface drift between installed packages' recorded
    # variant and what's active now. ``"system"`` means the toolchain stage
    # has never run on this state dir; treat as a benign no-op (no stamp).
    _pstate = PipelineState(run.state_dir)
    run.active_variant = get_toolchain_variant(_pstate)
    # Companion to active_variant (Q9): identity of the active toolchain's
    # compiler, computed once. Stamped onto every rebuild below and compared
    # against each package's recorded fingerprint to catch a same-variant
    # toolchain rebuild (fresh codegen, unchanged soname). None when variant is
    # "system" (no toolchain stage run — nothing to compare).
    run.active_fingerprint = get_toolchain_fingerprint(_pstate)

    # Superset sync: build_state.toml carries an entry for every installed
    # package (pacman-mode marker for those sysforge didn't build), so that
    # every `pacman -Q` name has a known state and zombie entries left by
    # prior parser runs (e.g. literal ``$_pkgname`` keys) are pruned.
    run.all_installed = get_all_installed_packages()
    try:
        sync_result = run.bs.sync_with_installed(run.all_installed)
    except OSError as e:
        _log.warn(f"build_state sync failed: {e}")
    else:
        added, removed = sync_result
        # A preview never rewrites build_state (3.5.0-B97); the in-memory
        # sync still feeds its plan.
        if (added or removed) and not _read_only_run(run.args):
            run.bs.save()
            _log.info(f"build_state sync: +{added} pacman-mode, -{removed} stale")


def _phase_assemble(run: UpdateRun) -> int | None:
    """Phase 1: Package set assembly."""
    _ui_progress.phase("assembling package set")
    # 3.4.0-F4: reverted/forgotten packages stay out of every passive adoption
    # source. `update <pkg>` is an explicit adoption and clears the record —
    # but only on a run that mutates; a read-only report changes nothing.
    opt_out_list = OptOutList(run.state_dir)
    try:
        explicit = getattr(run.args, "pkgnames", None) or []
        if explicit and not _read_only_run(run.args):
            for base in opt_out_list.clear(explicit):
                _log.ui(f"{base}: maintained again (named on the command line)")
        opted_out = opt_out_list.load()
    except OptOutError as e:
        _log.error(str(e))
        return 1
    packages, run.unrecorded_names, run.stage_owned_packages = _assemble_package_set(
        run.args, run.bs, run.config, run.build_cfg, run.overrides_by_name,
        opted_out=opted_out,
    )

    if not packages:
        # Keep going when profiled build_state entries exist: Phase 4.3's
        # build-state-wide fold still owes them drift detection (repo-class
        # packages recorded by `sysforge build` with no override). Every
        # phase in between no-ops on an empty package set.
        _has_source_built_entries = any(
            drift_candidate(e) for e in run.bs.all_packages().values()
        )
        if not _has_source_built_entries:
            print(
                "[SYSFORGE] No installed packages in scope (no foreign packages, "
                "and no repo packages with overrides in packages.toml).",
                file=sys.stderr,
            )
            return 0

    run.pkgbase_map, run.pkgbase_entry = group_by_pkgbase(packages)


def _phase_llvm_preflight(run: UpdateRun) -> int | None:
    """Phase 1.5: LLVM safety pre-flight (informational)."""
    _report_llvm_state(run)

    # Authoritative pkgbuild versions for packages whose PKGBUILDs use bash
    # parameter expansion the static parser can't evaluate. The scheduler's
    # SourceMetaCache holds the latest AUR RPC Version per pkgbase; read again
    # after the source sync, which records this run's RPC answers.
    run.rpc_version_by_base = _cached_rpc_versions()


def _report_llvm_state(run: UpdateRun) -> None:
    """The LLVM summary; again after the upgrade only if it now differs."""
    if preflight_suppressed(run.args):
        return
    report = collect_llvm_state(list(run.pkgbase_map.keys()), run.config)
    text = render_llvm_preflight(report) if report.states else None
    if text and text != run.llvm_preflight_text:
        _log.ui(text)
    run.llvm_preflight_text = text


def _cached_rpc_versions() -> dict[str, str]:
    return {
        pb: meta["rpc_version"]
        for pb, meta in get_scheduler().cache.all().items()
        if meta.get("rpc_version")
    }


def _phase_source_sync(run: UpdateRun) -> int | None:
    """Phase 2: Source sync."""
    with run.timer.phase("source sync"):
        run.sync_failures = _sync_sources(run.pkgbase_map, run.pkgbase_entry, run.args)
    # A pkgbase first resolved this run (a split base, 3.5.0-B108) is usable now,
    # not only on the next run.
    run.rpc_version_by_base.update(_cached_rpc_versions())

    # Pacman fast-path: one ``checkupdates`` call covers every pacman-class
    # repo package in scope. Only run it when at least one pacman-class
    # entry exists — skip the subprocess otherwise so default-mode runs
    # (``repo_mode = "pacman"``) pay nothing for this feature.
    has_pacman_class = any(
        e.get("repo_class") == "pacman" for e in run.pkgbase_entry.values()
    )
    if has_pacman_class and not run.offline:
        run.pacman_updates_map = checkupdates_map()
        if run.pacman_updates_map is None:
            _log.warn(
                "checkupdates unavailable: pacman-class repo packages will "
                "be reported as SKIPPED_NO_CHECKUPDATES; install pacman-contrib"
            )
    else:
        # Offline or no pacman-class packages — pass an empty dict so the
        # worker takes the "no upgrade pending" branch (UP_TO_DATE).
        run.pacman_updates_map = {} if has_pacman_class else None


def _phase_version_check(run: UpdateRun) -> int | None:
    """Phase 3: Version check."""
    run.skip_sync_check = run.offline
    run.results = []

    force_devel = getattr(run.args, "devel", False)
    # Per-pkgbase upstream-commit cache for the --devel ls-remote short-circuit.
    # Read once before fan-out so worker threads don't all touch BuildState.
    # Field is only populated for single-git-source VCS packages that have
    # been successfully built since the optimisation landed; missing → None
    # means the worker falls back to the full evaluate_vcs_pkgver path.
    built_commit_by_base: dict[str, str | None] = {}
    if force_devel:
        for pkgbase, pkgnames in run.pkgbase_map.items():
            for pn in pkgnames:
                rec = run.bs.get(pn)
                if rec is not None:
                    sha = rec.get("built_upstream_commit")
                    if sha:
                        built_commit_by_base[pkgbase] = sha
                        break
    run.timer.start("version check")
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = {
            pool.submit(
                _check_one_pkgbase, pkgbase, pkgnames,
                run.pkgbase_entry[pkgbase], run.sync_failures, run.all_installed,
                run.unrecorded_names, run.skip_sync_check, run.rpc_version_by_base,
                force_devel,
                built_commit_by_base.get(pkgbase),
                run.pacman_updates_map,
            ): pkgbase
            for pkgbase, pkgnames in sorted(run.pkgbase_map.items())
        }
        with _ui_progress.tracker(len(futures), "version check") as _tick:
            for fut in as_completed(futures):
                _tick(futures[fut])
                result = fut.result()
                if result is not None:
                    run.results.append(result)

    run.results.sort(key=lambda r: r.pkgbase)
    # 3.2.0-B31: name the members actually driving each split pkgbase and
    # flag any member a stock repo package displaced, so the summary can say
    # why a replaced package's pkgbase is still being rebuilt.
    annotate_split_members(run.results, run.pkgbase_entry, run.all_installed)
    run.timer.stop()


def _phase_summary(run: UpdateRun) -> int | None:
    """Phase 4: Summary + dry-run gate."""
    # --versions renders its own focused table below and would otherwise print
    # two overlapping reports for one walk (3.1.0-F6).
    # --json (3.4.0-F7) replaces the summary with the dry-run document.
    if not getattr(run.args, "versions", False) and not json_out.requested(run.args):
        _print_summary(run.results, run.args)

    _ui_progress.phase("checking toolchain and flag drift")
    run.timer.start("drift detection")
    # --rebuild-on-drift (or [update] rebuild_on_drift) is the umbrella that
    # opts into both drift axes; CLI flags still win over config. Resolved
    # before the drift advisories below so each can tell the user whether a
    # rebuild is already going to happen (3.1.0-B2).
    _rebuild_all_drift, run._rebuild_tc_drift, run._rebuild_fl_drift = _resolve_drift_axes(run.args)


def _phase_toolchain_drift(run: UpdateRun) -> int | None:
    """Phase 4.25: Toolchain-variant drift."""
    # Compare each result's recorded toolchain_variant (from build_state)
    # against the active toolchain. Drift means "the installed binary was
    # produced under a different compiler identity than is active now".
    # Pure pacman-mode entries have no variant and are never drift candidates.
    # Surface as a one-line summary (always) and a full list under
    # --explain-drift; opt-in rebuild via --rebuild-on-toolchain-drift.
    # (pkgbase, recorded_variant, reason). The reason distinguishes the two
    # cases the drift check now folds together: a different variant name, or a
    # same-variant toolchain rebuild caught by the fingerprint (Q9).
    reported = run.drifted  # an earlier pass this run (Phase 4.8 checks again)
    run.drifted = []
    _cgroups = None
    if run.active_variant != "system":
        seen_bases: set[str] = set()
        for r in run.results:
            if r.pkgbase in seen_bases:
                continue
            seen_bases.add(r.pkgbase)
            # Pick the recorded variant from any one pkgname under this base
            # — toolchain stamping is per-pkgname but the build that produced
            # them is per-pkgbase, so all entries in a split package agree.
            for name in r.pkgnames:
                rec = run.bs.get(name) or {}
                rec_variant = rec.get("toolchain_variant")
                if rec_variant is None:
                    continue
                # Built in the sandbox with the repo LLVM (a Rust package:
                # Arch's rust links it), recorded as `sandbox|…`. While the next
                # build would do the same, the host toolchain is not its
                # compiler and a rebuild would record the same stamp, so it is
                # not drift (3.5.0-B145; the B125 rule, for the same family).
                if str(rec.get("toolchain_fingerprint") or "").startswith("sandbox|"):
                    if _cgroups is None:
                        _cgroups = load_conflict_groups()
                    if builds_with_repo_compiler(rec, run.config, _cgroups,
                                                 build_sandbox.get_policy()):
                        break
                if rec_variant != run.active_variant:
                    # The other family on purpose (a [package_compiler_overrides]
                    # row, a profile's toolchain): the build used the compiler
                    # the config still picks, so a rebuild would change nothing
                    # (3.5.0-B125). A one-off `build --toolchain` is still drift.
                    rec_family = variant_family(rec_variant)
                    if rec_family not in (None, variant_family(run.active_variant)):
                        if _cgroups is None:
                            _cgroups = load_conflict_groups()
                        _want = variant_for_compiler(
                            current_compiler(rec, run.config, _cgroups))
                        if variant_family(_want) == rec_family:
                            break
                    run.drifted.append((
                        r.pkgbase, rec_variant,
                        f"built under a different variant than active "
                        f"({run.active_variant})",
                    ))
                else:
                    # Same variant name: flag only when both fingerprints are
                    # present and differ. A missing recorded fingerprint (built
                    # before Q9) is never flagged — compared only when both sides
                    # exist. This is the same-variant, same-soname, different-
                    # codegen case (e.g. a fresh-profdata PGO rebuild).
                    rec_fp = rec.get("toolchain_fingerprint")
                    if (rec_fp and run.active_fingerprint
                            and rec_fp != run.active_fingerprint):
                        run.drifted.append((
                            r.pkgbase, rec_variant,
                            f"toolchain rebuilt since build (same variant: "
                            f"{rec_variant})",
                        ))
                break

    if run.drifted and run.drifted != reported:
        sample = ", ".join(f"{pb} ({rv})" for pb, rv, _ in run.drifted[:3])
        more = f" (+{len(run.drifted) - 3} more)" if len(run.drifted) > 3 else ""
        # Only advertise the opt-in flag when it is not already in effect —
        # telling the user to pass a flag whose rebuild is about to run in the
        # same output is what made same-version rebuilds read as spurious
        # reinstalls (3.1.0-B2).
        _hint = ("rebuilding (--rebuild-on-toolchain-drift)"
                 if run._rebuild_tc_drift else
                 "Pass --rebuild-on-toolchain-drift to rebuild, or "
                 "--explain-drift to list.")
        _log.ui(
            f"toolchain drift: {len(run.drifted)} package(s) built under a "
            f"different toolchain than active ({run.active_variant}): {sample}{more}. "
            f"{_hint}"
        )


def _phase_flag_drift(run: UpdateRun) -> int | None:
    """Phase 4.3: Flag drift."""
    # Re-resolve the current profile for each profiled package and diff the
    # serialized flags against what was recorded at build time. Same
    # detect-and-report contract as toolchain drift above: surfaced always,
    # listed under --explain-drift, rebuilt only via --rebuild-on-flag-drift.
    # This is the canonical home for flag-drift detection (the shared engine
    # is resolve_flag_drift in primitives/flag_drift.py).
    # Conflict groups are loaded lazily so a run with no profiled packages
    # pays nothing.
    flag_drifted: list[tuple[str, list[str]]] = []  # (pkgbase, diff lines)
    _flag_seen: set[str] = set()
    _flag_cgroups = None
    _flag_ptokens = None
    _flag_sysconf = None
    for r in run.results:
        if r.pkgbase in _flag_seen:
            continue
        _flag_seen.add(r.pkgbase)
        entry = None
        for name in r.pkgnames:
            entry = run.bs.get(name)
            if entry is not None:
                break
        if not entry or not drift_candidate(entry):
            continue
        if _flag_cgroups is None:
            # Hoisted: the drift comparison is against the *effective* flags
            # (3.1.0-B11), so it reads the preserve table and the system conf —
            # once per run, not once per package.
            _flag_cgroups = load_conflict_groups()
            _flag_ptokens = load_preserved_system_tokens()
            _flag_sysconf = parse_system_makepkg_conf()
        fd = resolve_flag_drift(
            entry, run.config, _flag_cgroups,
            system_assignments=_flag_sysconf,
            preserved_system_tokens=_flag_ptokens,
            sandbox_policy=build_sandbox.get_policy(),
            state_dir=run.state_dir,
        )
        if fd.status == STATUS_PARSE_ERROR:
            _log.warn(
                f"flag drift: {r.pkgbase}; failed to parse PKGBUILD: {fd.error}"
            )
            continue
        if fd.drifted:
            flag_drifted.append((r.pkgbase, fd.diffs))

    # Build-state-wide coverage (absorbed from the removed `converge` verb):
    # profiled build_state entries outside this run's package walk — e.g.
    # stage-owned (kernel/toolchain) packages filtered from the walk, or
    # entries excluded by a `sysforge update <pkg>` name filter — still get
    # drift detection. (A plain source-built package is now in the walk under
    # the build_state-is-authority model, so it is promotable directly.)
    # Detect/report and --explain-drift only: promotion to NEEDS_REBUILD needs
    # an entry in this run's walk, so out-of-walk drifters get a `sysforge
    # build` / owning-stage hint instead.
    _fold_filter = set(getattr(run.args, "pkgnames", None) or [])
    fold_drifted: dict[str, str | None] = {}  # pkgbase -> owner_stage
    _fold_map, _fold_entry = group_by_pkgbase(run.bs.all_packages())
    for pkgbase, pkgnames in sorted(_fold_map.items()):
        if pkgbase in _flag_seen:
            continue
        _flag_seen.add(pkgbase)
        if _fold_filter and not (_fold_filter & ({pkgbase} | set(pkgnames))):
            continue
        entry = _fold_entry[pkgbase]
        if not drift_candidate(entry):
            continue
        if _flag_cgroups is None:
            _flag_cgroups = load_conflict_groups()
            _flag_ptokens = load_preserved_system_tokens()
            _flag_sysconf = parse_system_makepkg_conf()
        fd = resolve_flag_drift(
            entry, run.config, _flag_cgroups,
            system_assignments=_flag_sysconf,
            preserved_system_tokens=_flag_ptokens,
            sandbox_policy=build_sandbox.get_policy(),
            state_dir=run.state_dir,
        )
        if fd.status == STATUS_PARSE_ERROR:
            _log.warn(
                f"flag drift: {pkgbase}; failed to parse PKGBUILD: {fd.error}"
            )
            continue
        if fd.drifted:
            flag_drifted.append((pkgbase, fd.diffs))
            fold_drifted[pkgbase] = entry.get("owner_stage")

    reported = run.flag_drifted
    run.flag_drifted = flag_drifted
    if flag_drifted and flag_drifted != reported:
        sample = ", ".join(pb for pb, _ in flag_drifted[:3])
        more = f" (+{len(flag_drifted) - 3} more)" if len(flag_drifted) > 3 else ""
        if run._rebuild_fl_drift:
            # State what this run will actually rebuild, and separately what
            # drifted but needs another command — a hint picked from the flag
            # alone promised rebuilds the promotion below never queues
            # (3.2.0-B40). The opt-in hint stays suppressed (3.1.0-B2).
            queued, not_queued = _partition_flag_drift(
                [pb for pb, _ in flag_drifted], run.results, fold_drifted,
            )
            _parts = []
            if queued:
                _parts.append(
                    f"rebuilding (--rebuild-on-flag-drift): {_sample(queued)}"
                )
            if not_queued:
                _parts.append(
                    "not queued: "
                    + _sample([f"{pb} ({how})" for pb, how in not_queued])
                )
            _log.ui(
                f"flag drift: {len(flag_drifted)} package(s) resolve to "
                f"different flags than when built. {'; '.join(_parts)}"
            )
        else:
            _log.ui(
                f"flag drift: {len(flag_drifted)} package(s) resolve to different "
                f"flags than when built: {sample}{more}. Pass "
                "--rebuild-on-flag-drift to rebuild, or --explain-drift to list."
            )

    if getattr(run.args, "versions", False):
        # 3.1.0-F6 — read-only report at the same seam as --explain-drift: the
        # walk has already produced `results`, so this costs nothing extra.
        # Stage-owned packages come from the advisory path (not
        # --include-stage-owned) because only that path carries the owning
        # stage, which is what makes a toolchain/kernel row actionable.
        versions_stage_owned = _detect_stage_owned_updates(
            run.stage_owned_packages,
            all_installed=run.all_installed,
            sync_failures=run.sync_failures,
            rpc_version_by_base=run.rpc_version_by_base,
            pacman_updates_map=run.pacman_updates_map,
            skip_sync_check=run.skip_sync_check,
            offline=run.offline,
        )
        render_versions_report(
            run.results,
            versions_stage_owned,
            devel_resolved=bool(getattr(run.args, "devel", False)),
            emit=_log.ui,
        )
        _emit_timings(run.timer, run.args)
        return 0

    if getattr(run.args, "explain_drift", False):
        if not run.drifted:
            log.result(
                f"[SYSFORGE] No toolchain drift. Active variant: "
                f"{run.active_variant}."
            )
        else:
            log.result(
                f"[SYSFORGE] {len(run.drifted)} package(s) built under a "
                f"different toolchain than active "
                f"({run.active_variant}):"
            )
            for pkgbase, rec_variant, reason in sorted(run.drifted):
                log.result(f"  {pkgbase:<40}  recorded={rec_variant}  ({reason})")
        if not flag_drifted:
            log.result("[SYSFORGE] No flag drift.")
        else:
            log.result(
                f"[SYSFORGE] {len(flag_drifted)} package(s) resolve to "
                "different flags than when built:"
            )
            for pkgbase, diffs in sorted(flag_drifted):
                log.result(f"  {pkgbase}")
                for line in diffs:
                    log.result(line)
        _emit_timings(run.timer, run.args)
        return 0

    run.timer.stop()


def _build_seconds(run: UpdateRun) -> dict[str, int | None]:
    """The expected build time of each package this run compiles (4.2.0-F8)."""
    if run.install_only:
        return {}
    seconds = build_estimate.per_target_seconds([r.pkgnames for r in run.to_build], run.bs)
    return {r.pkgbase: s for r, s in zip(run.to_build, seconds, strict=True)}


def _dry_run_document(run: UpdateRun) -> dict:
    """The ``update --dry-run --json`` body (3.4.0-F7), built from the same
    ``run.results`` and drift lists the human summary and advisories read.
    ``rebuild`` on a drift axis says whether this run's flags would promote it.
    ``estimated_build_seconds`` is null for a package with no build history,
    and for one the run doesn't build.
    """
    build_seconds = _build_seconds(run)
    return {
        "offline": bool(run.offline),
        "packages": [
            {"pkgbase": r.pkgbase, "pkgnames": list(r.pkgnames), "action": r.action,
             "installed": r.installed_ver, "available": r.pkgbuild_ver,
             "source": r.source, "has_build_record": r.has_build_record,
             "estimated_build_seconds": build_seconds.get(r.pkgbase),
             "library_changes": [
                 {"library": c.stem, "from": c.old, "to": c.new}
                 for c in update_plan.changes_for(r, run.lib_changes)]}
            for r in run.results
        ],
        "drift": {
            "toolchain": {
                "active": run.active_variant,
                "rebuild": bool(run._rebuild_tc_drift),
                "packages": [{"pkgbase": pb, "recorded": rv, "reason": why}
                             for pb, rv, why in sorted(run.drifted)],
            },
            "flags": {
                "rebuild": bool(run._rebuild_fl_drift),
                "packages": [{"pkgbase": pb, "diff": [d.strip() for d in diffs]}
                             for pb, diffs in sorted(run.flag_drifted)],
            },
        },
        "sync_failures": [
            {"pkgbase": pb, "status": st, "error": err or None}
            for pb, (st, err) in sorted((run.sync_failures or {}).items())
        ],
    }


def _promote_drift(run: UpdateRun) -> None:
    """--rebuild-on-*-drift: promote drifted UP_TO_DATE packages to rebuilds.

    Runs before the --dry-run answer, so a dry run lists exactly what the real
    run would build (3.5.0-B5). Records why in ``run.promoted`` for the plan.
    """
    if run._rebuild_tc_drift and run.drifted:
        drifted_bases = {pb for pb, _, _ in run.drifted}
        promoted = 0
        unbuildable = 0
        for r in run.results:
            if r.pkgbase in drifted_bases and r.action == "UP_TO_DATE":
                if r.pkgbuild_path is None:
                    unbuildable += 1
                    continue
                r.action = "NEEDS_REBUILD"
                # B9: unchanged pkgver -> makepkg needs -f or it skips this.
                r.force_rebuild = True
                run.promoted[r.pkgbase] = "toolchain drifted"
                promoted += 1
        if promoted:
            _log.ui(
                f"--rebuild-on-toolchain-drift: promoted {promoted} "
                "UP_TO_DATE package(s) to NEEDS_REBUILD"
            )
        if unbuildable:
            _log.warn(
                f"--rebuild-on-toolchain-drift: {unbuildable} drifted "
                "package(s) have no resolvable PKGBUILD (likely pacman-class); "
                "skipped"
            )

    if run._rebuild_fl_drift and run.flag_drifted:
        flag_bases = {pb for pb, _ in run.flag_drifted}
        promoted = 0
        unbuildable = 0
        for r in run.results:
            if r.pkgbase in flag_bases and r.action == "UP_TO_DATE":
                if r.pkgbuild_path is None:
                    unbuildable += 1
                    continue
                r.action = "NEEDS_REBUILD"
                # B9: unchanged pkgver -> makepkg needs -f or it skips this.
                r.force_rebuild = True
                run.promoted[r.pkgbase] = "flags drifted"
                promoted += 1
        if promoted:
            _log.ui(
                f"--rebuild-on-flag-drift: promoted {promoted} "
                "UP_TO_DATE package(s) to NEEDS_REBUILD"
            )
        if unbuildable:
            _log.warn(
                f"--rebuild-on-flag-drift: {unbuildable} drifted "
                "package(s) have no resolvable PKGBUILD; skipped"
            )


def _entry_for(run: UpdateRun, r) -> dict | None:
    for name in r.pkgnames:
        entry = run.bs.get(name)
        if entry is not None:
            return entry
    return None


def _reviewed_for(run: UpdateRun, r) -> str | None:
    """The review baseline the gate will diff ``r`` against (3.5.0-B8)."""
    return run.bs.reviewed_commit(r.pkgbase, r.pkgnames)


def _build_run_plan(run: UpdateRun) -> update_plan.Plan:
    pol = run.review_policy
    review_marks: set[str] = set()
    if pol.mode == MODE_PROMPT:
        for r in run.to_build:
            if pol.trusts(r.source) or r.pkgbuild_path is None:
                continue
            reviewed = _reviewed_for(run, r)
            if change_summary(Path(r.pkgbuild_path).parent, reviewed):
                review_marks.add(r.pkgbase)
    sandbox = build_sandbox.get_policy()
    sandbox_marks: dict[str, str] = {}
    if run.to_build and update_plan.profiles_override_sandbox(run.config):
        cgroups = load_conflict_groups()
        for r in run.to_build:
            entry = _entry_for(run, r)
            now = current_sandboxed(entry, run.config, cgroups, sandbox) if entry else None
            if now is not None and now != sandbox.enabled:
                sandbox_marks[r.pkgbase] = ("sandboxed: profile override" if now
                                            else "host build: profile override")
    return update_plan.build_plan(
        to_build=run.to_build, pending_pacman_upgrade=run.pending_pacman_upgrade,
        sysupgrade_pending=run.sysupgrade_pending, promoted=run.promoted,
        sysupgrade_deferred=run.sysupgrade_deferred,
        sysupgrade_names=run.sysupgrade_names, lib_changes=run.lib_changes,
        review_marks=review_marks,
        sandbox_marks=sandbox_marks,
        build_seconds=_build_seconds(run),
        posture=update_plan.posture_line(pol, sandbox, net_policy.get_policy()),
    )


LINKAGE_REASON = "needs a library or symbol that is gone"


def _force_rebuild(run: UpdateRun, r, reason: str) -> bool:
    """Turn a verdict of "nothing newer" into a rebuild; whether it did.

    Without ``--devel`` a VCS package is ``DEVEL``: its version was never
    checked and it carries no PKGBUILD path. It is rebuilt from the checkout it
    was last built from (4.1.0-B15).
    """
    if r.action == "DEVEL" and not run.install_only:
        src = (run.pkgbase_entry.get(r.pkgbase) or {}).get("pkgbuild_dir")
        if not src or not (Path(src) / "PKGBUILD").is_file():
            return False
        r.pkgbuild_path = Path(src) / "PKGBUILD"
        r.pkgbuild_ver = r.installed_ver
    elif r.action != "UP_TO_DATE" or r.pkgbuild_path is None:
        return False
    r.action = "NEEDS_REBUILD"
    r.force_rebuild = True  # unchanged pkgver: makepkg needs -f
    run.promoted[r.pkgbase] = reason
    return True


def _promote_broken_linkage(run: UpdateRun, *, final: bool = True) -> None:
    """Rebuild what the linkage hook flagged (4.1.0-F6) or ``doctor`` queued
    (4.2.0-F2).

    Each package in ``repair_queue`` is checked again, for symbols as well as
    libraries (a rebuild since then fixes it); an ``UP_TO_DATE`` one still
    broken is promoted to ``NEEDS_REBUILD``, with no flag to opt in, because a
    program that cannot load its libraries has no state worth keeping. One this
    run does not manage is named with the command that repairs it. An entry
    leaves the queue when its package works: here, or in
    :func:`_check_repairs` after the install. A read-only run leaves the queue
    alone. ``final=False`` is the pass before the confirmation; unmanaged
    packages are named by the later one.
    """
    from sysforge import repair_core
    from sysforge.primitives import linkage, repair_queue
    queued = repair_queue.pending(run.state_dir)
    if not queued:
        return
    try:
        broken = repair_core.find_broken(queued)
    except Exception as e:
        _log.info(f"re-check of broken packages skipped (non-fatal): {e}")
        return
    if final and not _read_only_run(run.args):
        repair_queue.settle(run.state_dir, queued, broken)
    if not broken:
        return
    managed: set[str] = set()
    promoted: list[str] = []
    for r in run.results:
        hit = broken.keys() & set(r.pkgnames)
        if not hit:
            continue
        if r.action != "DEVEL":
            managed |= hit
        if _force_rebuild(run, r, LINKAGE_REASON):
            promoted.append(r.pkgbase)
            managed |= hit
    run.repairing |= managed
    if promoted:
        _log.ui(f"rebuilding {len(promoted)} broken package(s): "
                f"{', '.join(sorted(promoted))}")
    unmanaged = sorted(broken.keys() - managed)
    if unmanaged and final:
        _log.ui(f"{len(unmanaged)} broken package(s) this run does not rebuild: "
                f"{', '.join(unmanaged)}. Repair: `{linkage.repair_command(unmanaged)}`")


def _check_repairs(run: UpdateRun) -> list[str]:
    """The packages this run set out to repair that are still broken, after the
    same check ``repair`` makes (4.2.0-F6)."""
    from sysforge import repair_core
    if not run.repairing or _read_only_run(run.args):
        return []
    try:
        still = repair_core.recheck(run.state_dir, run.repairing)
    except Exception as e:
        _log.info(f"check after the rebuild skipped (non-fatal): {e}")
        return []
    for name, why in sorted(still.items()):
        _log.ui(f"still broken: {name}: {why}")
    return sorted(still)


FORECAST_REASON = "needs a library the system upgrade replaces"


def _promote_forecast(run: UpdateRun) -> None:
    """Rebuild what the coming upgrade is about to break (4.1.0-F9)."""
    for r in run.results:
        before = r.action
        if (run.lib_changes.keys() & set(r.pkgnames)
                and _force_rebuild(run, r, FORECAST_REASON)):
            run.forecast_bases[r.pkgbase] = before


def _select_builds(run: UpdateRun) -> None:
    """``run.to_build`` from the verdicts, less what failed to sync."""
    # _check_one_pkgbase already resolved VCS pkgver() under --devel and set
    # NEEDS_REBUILD / UP_TO_DATE / DEVEL_EVAL_FAILED accordingly. The plain
    # NEEDS_REBUILD filter here therefore picks up genuinely-stale -git
    # packages and excludes up-to-date ones.
    run.to_build = [r for r in run.results if r.action == "NEEDS_REBUILD"]
    # A stage-owned package rebuilt here (--include-stage-owned) builds and
    # records under its owner, or drift replays it differently forever
    # (3.5.0-B63).
    recorded = run.bs.all_packages()
    for r in run.to_build:
        r.owner_stage = next((recorded[n]["owner_stage"] for n in r.pkgnames
                              if (recorded.get(n) or {}).get("owner_stage")), None)
    if run.sync_failures:
        run.to_build = [r for r in run.to_build if r.pkgbase not in run.sync_failures]


def _phase_plan(run: UpdateRun) -> int | None:
    """Phase 4.5: Plan. What this run will change, and --dry-run's answer."""
    dry_run = getattr(run.args, "dry_run", False)
    _promote_drift(run)
    _promote_broken_linkage(run, final=dry_run)
    _promote_forecast(run)
    _select_builds(run)
    run.pending_pacman_upgrade = [
        r for r in run.results if r.action == "NEEDS_PACMAN_UPGRADE"
    ]

    # Exclude packages that failed source sync (cleansrc refusal, etc.)
    run.cleansrc_failures = {k: msg for k, (status, msg) in run.sync_failures.items()
                         if status == STATUS_PURGE_REFUSED}
    # Source-freeze denials (3.0.0-F2): a blocker like cleansrc refusal, but
    # a distinct reason — kept in its own map so it isn't mislabeled as a
    # cleansrc failure in the summary, while still counting as a build
    # failure (non-zero exit) below.
    run.frozen_sync_pkgs = {k: msg for k, (status, msg) in run.sync_failures.items()
                        if status == STATUS_FROZEN}

    # New-2 (review): a run where every candidate was refused by the source
    # freeze must not take this early "nothing to rebuild" exit — that is
    # exactly the "prints a line, exits 0" mode the freeze feature exists to
    # close. Falling through with an empty to_build is already a supported
    # path (see the pacman-upgrade-only `if not to_build: pass` branch just
    # below) — it proceeds to Phase 6.5, then reaches the summary print and
    # the frozen-set raise at the end of this function.
    # 3.0.0-F4: a requested system upgrade is work in its own right — an
    # otherwise-idle run must fall through to Phase 6.5 rather than print
    # "Nothing to rebuild." and exit. Offline runs never dispatch it, so the
    # early exit still applies there.
    run.sysupgrade_pending = (run.system_upgrade and not run.offline
                              and not run.sysupgrade_early)

    run.plan = _build_run_plan(run)
    if dry_run:
        if json_out.requested(run.args):
            json_out.emit("update-dry-run", _dry_run_document(run))
        else:
            for line in update_plan.render_plan(run.plan):
                _log.ui(line)
        _emit_timings(run.timer, run.args)
        return 0
    return None


def _phase_review(run: UpdateRun) -> int | None:
    """Phase 4.55: review what the plan will build, and its AUR dependencies,
    before the plan is confirmed and the system upgraded (4.1.0-F9)."""
    if not run.to_build or run.install_only:
        return None
    _ui_progress.phase("reviewing sources")
    run.to_build, run.early_review = build_core.review_before_build(
        run.to_build, config=run.config, state_dir=run.state_dir,
        review=run.review_policy.mode, review_trusted=run.review_policy.trusted)
    run.review_refused = dict(run.early_review.review_refused)
    run.review_accepted = list(run.early_review.review_accepted)
    if run.early_review.aborted:
        _raise_if_frozen(run.frozen_sync_pkgs)
        return _failure_exit_code(failed_pkgs=[], review_refused=run.review_refused)
    # The gate wrote baselines and refusals through its own handle; a later
    # save of this run's older copy would undo them.
    run.bs = BuildState(run.state_dir)
    run.plan = _build_run_plan(run)
    return None


def _phase_confirm(run: UpdateRun) -> int | None:
    """Phase 4.6: confirm the plan before anything changes (3.1.0-F4).

    Asked only at a terminal: with no terminal the review gate (3.0.0-F3)
    already refuses unreviewed code, and a timer would answer --yes without
    reading, so a refusal here would protect nothing. Runs before the system
    upgrade, the toolchain pre-flight and any sudo prompt, so declining costs
    nothing.
    """
    if run.plan is None or run.plan.is_empty():
        return None
    if not _asks_before_changes(run):
        if not (getattr(run.args, "yes", False)
                or run.build_cfg.get("confirm_plan", True) is False):
            _log.info(f"plan confirmation skipped: {no_prompt_reason()}")
        return None
    _ui_progress.phase(None)
    for line in update_plan.render_plan(run.plan):
        _log.ui(line)
    answer = prompt_choice(":: Proceed? [Y/n] ", ("y", "yes", "n", "no"),
                           default="y", eof_default="n")
    if answer in ("y", "yes"):
        run.timed_bases = frozenset(r.pkgbase for r in run.to_build)
        return None
    log.result("[SYSFORGE] Nothing changed.")
    _emit_timings(run.timer, run.args)
    return 0


def _phase_build(run: UpdateRun) -> int | None:
    """Phase 5: Build."""
    # A purge refusal is a failure like a freeze denial: fall through to the
    # summary and its non-zero exit rather than report success (3.5.0-B51).
    # A system upgrade that already ran (4.1.0-F5) still reaches Phase 6.5,
    # which reports it and runs the mesa smoke check on what it changed.
    if (not run.to_build and not run.pending_pacman_upgrade and not run.frozen_sync_pkgs
            and not run.cleansrc_failures and not run.sysupgrade_pending
            and not run.sysupgrade_early and not run.review_refused):
        _ui_progress.phase(None)
        log.result("[SYSFORGE] Nothing to rebuild.")
        _emit_timings(run.timer, run.args)
        _raise_if_frozen(run.frozen_sync_pkgs)
        return 0

    pkgdest = get_pkgdest()
    built_pkg_files: list = []
    run.built_pkgs = []
    run.failed_pkgs = []
    run.pgo_skipped_pkgs = []
    run.review_skipped_pkgs = []
    run.install_failed = False
    run.not_installed = {}  # pkgbase -> reason (3.2.0-B32)
    run.outcome = None  # only set on the build_and_install path (Task 3: F38)

    if not run.to_build:
        # Nothing to source-build, but pacman-class upgrades are pending —
        # skip Phase 5 (source build) and fall through to Phase 6.5
        # (pacman -Syu) below. Bypass install_only/normal-build branching.
        pass
    elif run.install_only:
        # Skip the whole build loop: no makedep batching, no AUR-dep resolution,
        # no makepkg invocation. For each result the version-check filter has
        # already proved is newer than installed, look for a matching artifact
        # at exactly that pkgbuild_ver in PKGDEST and queue it for install.
        pkgbase_of: dict = {}
        with _ui_progress.tracker(len(run.to_build), "scanning") as _tick:
            for result in run.to_build:
                _tick(result.pkgbase)
                search_dir = pkgdest if pkgdest else (
                    result.pkgbuild_path.parent if result.pkgbuild_path else None
                )
                existing = _find_existing_artifacts(
                    search_dir, result.pkgnames, result.pkgbuild_ver,
                    installed_ver=result.installed_ver,
                ) if search_dir else []
                if existing:
                    _log.info(
                        f"{result.pkgbase}: queuing pre-built artifact "
                        f"({existing[0].name})"
                    )
                    built_pkg_files.extend(existing)
                    run.built_pkgs.append(result.pkgbase)
                    pkgbase_of.update((f, result.pkgbase) for f in existing)
                else:
                    _log.info(
                        f"{result.pkgbase}: [SKIP] no built artifact for "
                        f"{result.pkgbuild_ver} in {search_dir}"
                    )
        # Install the queued pre-built artifacts (no build happened).
        built_pkg_files, refused = build_core.install_built(
            built_pkg_files, state_dir=run.state_dir)
        run.install_failed = bool(refused)
        run.not_installed = build_core.not_installed_by_pkgbase(refused, pkgbase_of)
        if not built_pkg_files and run.built_pkgs and not run.install_failed:
            _log.warn("No .pkg.tar.* files eligible to install: nothing to do")
    else:
        # ── Phase 4.5: Toolchain pre-flight ───────────────────────────────
        # Probes rust/cmake/meson availability (incl. rustup cross targets
        # for lib32-* packages) before any makepkg runs. Auto-remediates a
        # missing `rustup target add ...` when run interactively; otherwise
        # prints a fix block and aborts the batch.
        _ui_progress.phase("toolchain preflight")
        if not _toolchain_preflight_for_batch(run.to_build, run.config, run.args):
            print("[SYSFORGE] Toolchain pre-flight failed: aborting batch.",
                  file=sys.stderr)
            sys.exit(1)

        # ── Phase 5 + 6: dep prep, build loop, bulk install ───────────────
        # The shared build engine behind both `build` and `update`. `update`
        # passes sync_source=False because Phase 2 already synced sources via
        # the scheduler. `to_build` elements (_UpdateResult) are duck-typed as
        # BuildTargets (pkgbase / pkgnames / pkgbuild_path / source / ...).
        # The plan already gave the build times, unless the check after the
        # system upgrade changed the list since.
        show_estimate = run.timed_bases != {r.pkgbase for r in run.to_build}

        def _build(targets, fingerprint):
            return build_core.build_and_install(
                targets,
                config=run.config,
                sync_source=False,
                # 3.2.0-F10: update runs the mesa smoke check once, after
                # its trailing pacman -Syu (_install_and_report).
                mesa_smoke=False,
                interactive=getattr(run.args, "interactive", False),
                no_cleanbuild=getattr(run.args, "no_cleanbuild", False),
                profile_conf=getattr(run.args, "profile_conf", None),
                state_dir=run.state_dir,
                pkg_log=not getattr(run.args, "no_pkg_log", False),
                persist_log=resolve_tristate_flag(
                    getattr(run.args, "persist_log", None), run.build_cfg.get("persist_log")),
                log_dir=Path(run.args.log_dir) if getattr(run.args, "log_dir", None) else None,
                cache_report=resolve_tristate_flag(
                    getattr(run.args, "cache_report", None), run.build_cfg.get("cache_report")),
                extra_flags=(
                    expand_makepkg_flags(run.args.makepkg)
                    if getattr(run.args, "makepkg", None) else None
                ),
                active_variant=run.active_variant,
                toolchain_fingerprint=fingerprint,
                pkgdest=pkgdest,
                review=run.review_policy.mode,
                review_trusted=run.review_policy.trusted,
                timer=run.timer,
                show_estimate=show_estimate,
            )

        # 3.1.0-B12: a toolchain package in the batch (only reachable via
        # --include-stage-owned or by naming it) builds and installs as its
        # own pass first. Then the fingerprint is re-read from the compiler
        # now on disk, so the rest builds against — and is stamped with — the
        # new toolchain, instead of a mix of old and new under a stale stamp.
        toolchain_first, to_build_rest = split_toolchain_first(
            run.to_build, BuildState(run.state_dir))
        if toolchain_first and to_build_rest:
            _log.ui(
                f"[SYSFORGE] Building {len(toolchain_first)} toolchain package(s) "
                f"first ({', '.join(t.pkgbase for t in toolchain_first)}), then "
                f"the {len(to_build_rest)} package(s) they compile"
            )
            run.outcome = _build(toolchain_first, run.active_fingerprint)
            if not run.outcome.aborted:
                run.active_fingerprint = get_toolchain_fingerprint(PipelineState(run.state_dir))
                run.outcome = build_core.merge_outcomes(
                    run.outcome, _build(to_build_rest, run.active_fingerprint))
        else:
            run.outcome = _build(run.to_build, run.active_fingerprint)
        if run.outcome.aborted:
            # User aborted at the PKGBUILD review gate — build_core already
            # printed the abort line; nothing was built or installed. A
            # mixed run (some packages frozen, some buildable) must not let
            # this early return swallow the freeze denial — same silent-
            # success shape as the "Nothing to rebuild" route at :1034.
            _raise_if_frozen(run.frozen_sync_pkgs)
            # 3.0.0-B4: packages that failed to build *before* the operator
            # aborted at a later target's review gate still count — the abort
            # exits early but does not un-fail them.
            return _failure_exit_code(failed_pkgs=run.outcome.failed_pkgs,
                                      review_refused={**run.review_refused,
                                                      **run.outcome.review_refused})
        run.built_pkgs = run.outcome.built_pkgs
        run.failed_pkgs = run.outcome.failed_pkgs
        run.pgo_skipped_pkgs = run.outcome.pgo_skipped_pkgs
        run.review_skipped_pkgs = run.outcome.review_skipped
        run.review_refused = {**run.review_refused, **run.outcome.review_refused}
        run.review_accepted = run.review_accepted + run.outcome.review_accepted
        built_pkg_files = run.outcome.built_pkg_files
        run.install_failed = run.outcome.install_failed
        run.not_installed = run.outcome.not_installed
        if not built_pkg_files and run.built_pkgs and not run.install_failed:
            _log.warn("No .pkg.tar.* files eligible to install: nothing to do")


def _phase_install_and_report(run: UpdateRun) -> int:
    """Phase 6.5 + run report, holding sudo from the ``pacman -Syu`` onward.

    The build's keepalive (3.4.0-F1) ends when ``build_and_install`` returns,
    but the trailing ``-Syu`` and the end-of-run sentinel consume after it
    (which prunes stale boot entries with sudo when the upgrade touched a
    kernel) can outlast the sudo timestamp — a slow download or DKMS rebuild
    then left that prune prompting at an unattended terminal (3.4.0-B2).
    """
    with contextlib.ExitStack() as credentials:
        return _install_and_report(run, credentials)


def _hold_credentials(credentials: contextlib.ExitStack) -> None:
    """Authenticate (yielding the bar if sudo must prompt) and keep sudo warm
    until *credentials* closes. A failed prompt is not fatal here: the
    ``-Syu`` itself asks again and reports its own failure."""
    if sudo_session.authenticate():
        credentials.enter_context(sudo_session.keepalive(tag="UPDATE"))


def _install_and_report(run: UpdateRun, credentials: contextlib.ExitStack) -> int:
    """Phase 6.5: Bulk pacman upgrade (pacman-class repo packages)."""
    # Source-built artifacts are installed first so the `IgnoreGroup =
    # sf-build` line in /etc/pacman.conf (added by `sysforge setup`) keeps
    # `pacman -Syu` from clobbering them with upstream repo binaries. We
    # invoke a single transaction even though the version-check already
    # listed specific packages — running -Syu is what the user would do
    # by hand and stays consistent with `pacman -Syu` semantics.
    # Hand the bottom row back before pacman -Syu — it owns the TTY (its own
    # progress bars, and the confirmation prompt under --interactive).
    _ui_progress.phase(None)
    pacman_upgrade_pkgs = sorted(r.pkgbase for r in run.pending_pacman_upgrade)
    pacman_upgrade_failed = False
    system_upgrade_ran = False
    sysupgrade_changes: dict[str, tuple[str | None, str | None]] = {}
    # 3.2.0-F10: what pacman -Syu changed, for the mesa smoke trigger. Empty
    # when pacman did not run; None when it ran but the snapshot failed.
    pacman_changed: set[str] | None = set()
    if (pacman_upgrade_pkgs or run.sysupgrade_pending) and not run.offline:
        if pacman_upgrade_pkgs:
            _log.info(
                f"Running pacman -Syu for {len(pacman_upgrade_pkgs)} repo "
                f"package(s): {' '.join(pacman_upgrade_pkgs)}"
            )
        else:
            # 3.0.0-F4 flag-only route: no classified package list exists —
            # pacman resolves the transaction itself, one subprocess, no
            # widened walk and no checkupdates probe.
            system_upgrade_ran = True
            _log.info("Running pacman -Syu (system upgrade requested)")
        _hold_credentials(credentials)
        rc, changes, pacman_changed = _run_syu(run, noconfirm=not getattr(
            run.args, "interactive", False))
        if system_upgrade_ran and not getattr(run.args, "no_sysupgrade_report", False):
            sysupgrade_changes = changes or {}
        if rc != 0:
            _log.error(f"pacman -Syu exited {rc}")
            pacman_upgrade_failed = True
    if run.sysupgrade_early:
        # 4.1.0-F5: the upgrade ran before the builds; report it here as the
        # trailing one would have been.
        system_upgrade_ran = True
        if not getattr(run.args, "no_sysupgrade_report", False):
            sysupgrade_changes = {**run.sysupgrade_early_changes, **sysupgrade_changes}
        pacman_upgrade_failed = pacman_upgrade_failed or run.sysupgrade_early_failed
        pacman_changed = (None if pacman_changed is None or run.sysupgrade_early_changed is None
                          else pacman_changed | run.sysupgrade_early_changed)

    # 3.2.0-F10: one mesa smoke check per update, after everything is installed.
    built_names = {
        n for n in (read_pkgname_from_file(f)
                    for f in (run.outcome.built_pkg_files if run.outcome else []))
        if n
    }
    smoke_changed = None if pacman_changed is None else built_names | pacman_changed
    if smoke_changed is None or smoke_changed:
        from sysforge.primitives import mesa_smoke
        mesa_smoke.post_install(smoke_changed, run.state_dir)

    # (The build cache-probe session report is emitted inside
    # build_core.build_and_install when --cache-report is set.)

    # Sync failures from cleansrc refusals count as build failures.
    run.failed_pkgs.extend(sorted(run.cleansrc_failures))
    # Frozen sync denials are blockers too (3.0.0-F2) — must count toward a
    # non-zero exit like PURGE_REFUSED, not print nothing and exit 0.
    run.failed_pkgs.extend(sorted(run.frozen_sync_pkgs))

    # review_skipped_pkgs are inside to_build (they reached the engine's gate),
    # so add them back into the skipped count. The early review already took its
    # skips and refusals out of to_build; a refusal is reported on its own.
    skipped = (len(run.results) - len(run.to_build) - len(run.pending_pacman_upgrade)
               + len(run.review_skipped_pkgs) - len(run.early_review.review_refused))
    if run.install_only:
        skipped += len(run.to_build) - len(run.built_pkgs) - len(run.failed_pkgs)
    installed_deps = run.outcome.installed_deps if run.outcome is not None else []
    stage_owned_updates = _detect_stage_owned_updates(
        run.stage_owned_packages,
        all_installed=run.all_installed,
        sync_failures=run.sync_failures,
        rpc_version_by_base=run.rpc_version_by_base,
        pacman_updates_map=run.pacman_updates_map,
        skip_sync_check=run.skip_sync_check,
        offline=run.offline,
    )
    from sysforge.primitives import mesa_pgo
    from sysforge.primitives.config import load_sysforge_toml, resolve_pgo_skew_warn_ratio
    _threshold = resolve_pgo_skew_warn_ratio(load_sysforge_toml())
    pgo_staleness_lines = [mesa_pgo.staleness_line(r, _threshold)
                     for r in mesa_pgo.take_skew_reports()
                     if mesa_pgo.is_stale(r, _threshold)]
    summary = _build_result_summary(
        results=run.results,
        built_pkgs=run.built_pkgs,
        failed_pkgs=run.failed_pkgs,
        pacman_upgrade_pkgs=pacman_upgrade_pkgs,
        installed_deps=installed_deps,
        pgo_skipped_pkgs=run.pgo_skipped_pkgs,
        cleansrc_failures=sorted(run.cleansrc_failures),
        install_only=run.install_only,
        pacman_upgrade_failed=pacman_upgrade_failed,
        skipped=skipped,
        stage_owned_updates=stage_owned_updates,
        system_upgrade_ran=system_upgrade_ran,
        sysupgrade_changes=sysupgrade_changes,
        not_installed=run.not_installed,
        layout_findings=run.outcome.layout_findings if run.outcome is not None else [],
        pgo_staleness_lines=pgo_staleness_lines,
        review_refused=run.review_refused,
        review_accepted=run.review_accepted,
        dep_failed=run.outcome.dep_failed if run.outcome is not None else {},
    )
    # Route through _log.ui (not bare print) so the end-of-run summary is
    # mirrored into the unified log the way the old inline block was.
    _print_result_summary(summary, emit=_log.ui)
    _emit_restart_notice(emit=_log.ui)

    _emit_timings(run.timer, run.args)

    if run.unified_log_active:
        log.close_unified_log(
            success=(not run.failed_pkgs and not run.install_failed
                     and not pacman_upgrade_failed),
            persist=True,
        )
        _log.ui(f"[SYSFORGE] Unified log: {run.unified_log_path}")

    # Clear sentinels that our own Phase 5 / Phase 6.5 pacman transactions
    # may have dropped this run; the start-of-cmd_update consume already
    # surfaced anything left by transactions outside sysforge.
    _consume_pacman_hook_sentinels(silent=True, prune_boot_entries=not _read_only_run(run.args))

    # 3.0.0-F2 (Important-4, narrowed per New-1 review): a source-freeze
    # denial is a blocker, not a skip — it must not print a summary line and
    # then exit 0. Gated on frozen_sync_pkgs specifically, NOT the wider
    # failed_pkgs (which also carries build failures and cleansrc refusals
    # that exited 0 before this feature and must keep doing so — this commit
    # is scoped to the freeze, not a general exit-code fix). The summary/log/
    # sentinel work above has already run, so raise last. RuntimeError is the
    # runner's established "exit 1" seam (verbs/runner.py catches it around
    # execute()).
    _raise_if_frozen(run.frozen_sync_pkgs)
    still_broken = _check_repairs(run)

    # 3.0.0-B4: everything else that failed (build failures, cleansrc
    # PURGE_REFUSED denials, a failed pacman -U install, a failed pacman
    # -Syu) becomes the exit code rather than a RuntimeError — reported, but
    # without arming the sentinel recovery prompt the freeze path wants.
    return _failure_exit_code(
        failed_pkgs=run.failed_pkgs + still_broken,
        install_failed=run.install_failed,
        pacman_upgrade_failed=pacman_upgrade_failed,
        review_refused=run.review_refused,
    )

# The update run, in order. Each phase is a function of the run record, so
# "which phase did this fail in" is a stack frame, not a comment search.
_PHASES: tuple[Callable[[UpdateRun], int | None], ...] = (
    _phase_init,
    _phase_sysupgrade_preview,
    _phase_assemble,
    _phase_llvm_preflight,
    _phase_source_sync,
    _phase_version_check,
    _phase_summary,
    _phase_toolchain_drift,
    _phase_flag_drift,
    _phase_plan,
    _phase_review,
    _phase_confirm,
    _phase_sysupgrade,
    _phase_recheck,
    _phase_build,
    _phase_install_and_report,
)


def _cmd_update_body(args) -> int:
    run = UpdateRun(args=args)
    for phase in _PHASES:
        rc = phase(run)
        if rc is not None:
            return rc
    raise AssertionError("the last update phase always returns an exit code")



# ---------------------------------------------------------------------------
# Verb wrapper
# ---------------------------------------------------------------------------

from sysforge.verbs import ExecResult, PreCheckResult, Verb  # noqa: E402
from sysforge.verbs.helpers import CLEANSRC_FORCE_HELP, PACKAGES_FILE_HELP  # noqa: E402


class UpdateVerb(Verb):
    """Check for and rebuild outdated sysforge-managed packages.

    ``--install-only`` is incompatible with build-tuning flags; that
    conflict is enforced in ``pre_check`` so the verb short-circuits
    before any state mutation.

    Sentinel: yes. ``cmd_update`` issues ``sudo pacman -U`` against built
    artifacts at the end of the run; an interrupt between build and
    install can leave the live system mismatched, so the sentinel covers
    the whole run.
    """

    name = "update"
    inhibit = WHAT_SLEEP  # rebuilds can run for hours (4.0.0-F1)
    throttle_process = True  # every child inherits [build] (4.0.1-F1)
    requires_sentinel = True

    def uses_initial_setup(self, args) -> bool:
        return True

    @classmethod
    def run_log_name(cls) -> str | None:
        # Opened by _phase_init with update's own lifecycle, not the runner's.
        return cls.name

    @classmethod
    def add_parser(cls, sub):
        p = sub.add_parser("update",
            help="Check for and rebuild outdated sysforge-managed packages.")
        p.add_argument("--dry-run", action="store_true", dest="dry_run",
            help="Show what would be rebuilt without doing it.")
        p.add_argument("--json", action="store_true", dest="json",
            help="With --dry-run: print one JSON document (schema 1) on stdout "
                 "instead of the summary: each package's verdict and both drift "
                 "axes. Everything else goes to stderr; the exit code is unchanged.")
        p.add_argument("--devel", action="store_true", dest="devel",
            help="Resolve and rebuild VCS packages (-git, -svn, -hg, -bzr) whose "
                 "upstream HEAD has advanced past the installed version. "
                 "Resolution runs makepkg --nobuild per VCS package; up-to-date "
                 "packages are skipped, not rebuilt. Per-package upstream commits "
                 "recorded in build_state are reused on subsequent runs to "
                 "short-circuit the resolve via git ls-remote.")
        p.add_argument("--offline", action="store_true", dest="offline",
            help="No network: skip the source sync, clones, and AUR RPC. Pure local "
                 "version check.")
        p.add_argument("--install-only", action="store_true", dest="install_only",
            help="Skip rebuild; install only those locally-built artifacts in PKGDEST that are "
                 "newer than the installed version. Implies --offline. Mutually exclusive with "
                 "--makepkg, --no-cleanbuild, --cleansrc, --cleansrc-force, --interactive, and "
                 "--cache-report.")
        p.add_argument("--packages", metavar="FILE", dest="packages",
            help=PACKAGES_FILE_HELP)
        p.add_argument("--state-dir", metavar="DIR", dest="state_dir",
            help="Override state directory.")
        p.add_argument("--profile-conf", metavar="FILE", dest="profile_conf",
            help="Path to a profiles.toml to use instead of the default.")
        p.add_argument("--cache-report", action=argparse.BooleanOptionalAction,
            default=None, dest="cache_report",
            help="Print a structured cache summary after the run. Default: [build] "
                 "cache_report in packages.toml; --no-cache-report turns it off for "
                 "this run. Builds run in the build sandbox show n/a: they never use "
                 "the host caches.")
        p.add_argument("--no-pkg-log", action="store_true", dest="no_pkg_log",
            help="Disable per-package log files.")
        p.add_argument("--persist-log", action=argparse.BooleanOptionalAction,
            default=None, dest="persist_log",
            help="Keep log files after successful completion. Default: [build] "
                 "persist_log in packages.toml; --no-persist-log turns it off for "
                 "this run.")
        p.add_argument("--log-dir", metavar="DIR", dest="log_dir",
            help="Directory for per-package log files.")
        p.add_argument("--makepkg", "-m", metavar="FLAGS",
            help="Extra flags passed verbatim to makepkg. Usually optional: bare "
                 "makepkg short flags are forwarded implicitly (sysforge update -f "
                 "works without -m). -m is only needed for makepkg long flags "
                 "(e.g. --skippgpcheck), flags that take a value (-p, -D), or "
                 "flags sysforge claims for itself (-h, -V).")
        p.add_argument("--yes", action="store_true", dest="yes",
            help="Do not ask before changing anything: confirm the plan "
                 "(update asks at a terminal by default; [build] confirm_plan "
                 "in packages.toml). Does not accept PKGBUILD review prompts.")
        p.add_argument("--interactive", action="store_true",
            help="Pause on build failures to allow manual correction "
                 "(default: log failure and continue), and let the trailing "
                 "pacman -Syu ask its confirmation prompts (default: "
                 "--noconfirm).")
        p.add_argument("--no-cleanbuild", action="store_true", dest="no_cleanbuild",
            help="Skip the automatic --cleanbuild (-C) added for update runs. "
                 "Useful when packages are already built and you only need to "
                 "re-run the install step.")
        p.add_argument("--cleansrc", action="store_true", dest="cleansrc",
            help="Purge each package's src dir and re-clone before building. "
                 "Per-package fatal if the clone has uncommitted changes, "
                 "ahead-of-upstream commits, or no upstream. That package is "
                 "reported failed and the run continues.")
        p.add_argument("--cleansrc-force", action="store_true", dest="cleansrc_force",
            help=CLEANSRC_FORCE_HELP)
        p.add_argument("--llvm-preflight", action=argparse.BooleanOptionalAction,
            default=None, dest="llvm_preflight",
            help="Show (or, with --no-llvm-preflight, suppress) the LLVM source "
                 "pre-flight summary. Overrides [safety] llvm_preflight.")
        p.add_argument("--sandbox", action=argparse.BooleanOptionalAction,
            default=None, dest="sandbox",
            help="Build every package of this run in (or, with --no-sandbox, "
                 "outside) the clean-chroot build sandbox. Overrides [security] "
                 "sandbox_builds and any profile's sandbox_builds.")
        p.add_argument("--snapshot", action=argparse.BooleanOptionalAction,
            default=None, dest="pre_build_snapshot",
            help="Take (or, with --no-snapshot, skip) the btrfs snapshot before "
                 "building. Overrides [build] pre_build_snapshot.")
        review_group = p.add_mutually_exclusive_group()
        review_group.add_argument("--review", action="store_true", dest="review",
            help="Review changed sources of every type, including trusted ones "
                 "(by default Arch's own packaging repos). Without this flag, update "
                 "prompts at a terminal for untrusted changes and refuses them with "
                 "no terminal or with --unattended.")
        review_group.add_argument("--no-review", action="store_true", dest="no_review",
            help="Skip the PKGBUILD review gate entirely. "
                 "Also configurable via [build] review = false in packages.toml.")
        sysupgrade_group = p.add_mutually_exclusive_group()
        sysupgrade_group.add_argument("--sysupgrade", action="store_true", dest="sysupgrade",
            help="Run a single `pacman -Syu` system upgrade before anything is "
                 "built, so the builds compile and link against the upgraded system. "
                 "When the upgrade would replace a package sysforge builds (a repo "
                 "package needs a newer one), it runs after the builds instead. "
                 "Independent of repo_mode: no extra packages enter the version-check "
                 "walk. Also settable via [build] system_upgrade = true in packages.toml.")
        sysupgrade_group.add_argument("--no-sysupgrade", action="store_true", dest="no_sysupgrade",
            help="Skip the system upgrade even when "
                 "[build] system_upgrade = true is set in packages.toml.")
        p.add_argument("--no-sysupgrade-report", action="store_true",
            dest="no_sysupgrade_report",
            help="Skip the version-change report for the system upgrade. "
                 "The report is on by default and applies only to the "
                 "--sysupgrade / [build] system_upgrade route (the classified "
                 "pacman-class list already itemizes itself); it snapshots the "
                 "local package DB either side of the transaction and prints one "
                 "`pkg: old -> new` line per change, capped at the default "
                 "verbosity and printed in full under -v.")
        p.add_argument("--no-toolchain-preflight", action="store_true",
            dest="no_toolchain_preflight",
            help="Skip the toolchain pre-flight (rust/cmake/meson availability + "
                 "lib32 cross targets) that normally runs before the build loop.")
        p.add_argument("--include-stage-owned", action="store_true", dest="include_stage_owned",
            help="Include packages owned by `run kernel` or `run toolchain` (e.g. "
                 "the kernel's `linux-sysforge`). Skipped by default; the owning "
                 "command (`sysforge run kernel`) is the canonical update path.")
        # --versions and --explain-drift are both list-and-exit reports; the
        # group makes argparse reject the combination instead of update.py
        # silently picking a winner at its early-exit seam.
        _report = p.add_mutually_exclusive_group()
        _report.add_argument("--versions", action="store_true", dest="versions",
            help="List packages with a newer version available and exit. Read-only: "
                 "no source sync beyond the version check, no rebuild, no stage. "
                 "Unlike a normal run this always includes stage-owned "
                 "(toolchain/kernel) packages, annotated with the stage that owns "
                 "them. It is the quick answer to 'is there a new toolchain or "
                 "kernel?' without entering `run toolchain` / `run kernel`. "
                 "Up-to-date packages collapse into a count. VCS packages report "
                 "no available version unless --devel is also passed.")
        _report.add_argument("--explain-drift", action="store_true", dest="explain_drift",
            help="List drifted packages and exit, across both axes: toolchain "
                 "drift (recorded toolchain_variant differs from the active "
                 "gcc / stock_llvm / pgo_llvm) and flag drift (profiled packages "
                 "whose flags now resolve differently than when built, with a "
                 "per-key diff). Informational; no source sync, no rebuild.")
        p.add_argument("--rebuild-on-toolchain-drift", action=argparse.BooleanOptionalAction,
            default=None,
            dest="rebuild_on_toolchain_drift",
            help="Treat toolchain-variant drift as an upgrade trigger: packages "
                 "built under a different toolchain than is active now are added "
                 "to the rebuild queue. Off by default: drift is reported but "
                 "not acted on, since most C/C++ packages don't measurably "
                 "benefit from a re-stamp. Also settable via "
                 "[update] rebuild_on_toolchain_drift = true in sysforge.toml.")
        p.add_argument("--rebuild-on-flag-drift", action=argparse.BooleanOptionalAction,
            default=None,
            dest="rebuild_on_flag_drift",
            help="Treat flag drift as an upgrade trigger: profiled packages whose "
                 "flags now resolve differently than when built are added to the "
                 "rebuild queue. Off by default: flag drift is reported but not "
                 "acted on, since one profile edit can drift every profiled "
                 "package. Also settable via [update] rebuild_on_flag_drift = true "
                 "in sysforge.toml.")
        p.add_argument("--rebuild-on-drift", action=argparse.BooleanOptionalAction,
            default=None,
            dest="rebuild_on_drift",
            help="Umbrella for both --rebuild-on-toolchain-drift and "
                 "--rebuild-on-flag-drift: rebuild anything that has drifted. "
                 "Also settable via [update] rebuild_on_drift = true in sysforge.toml.")
        p.add_argument("pkgnames", metavar="PKG", nargs="*",
            help="Limit update to these package names (default: all sysforge-managed packages).")
        p.set_defaults(verb_cls=cls)
        return p

    def pre_check(self, args) -> PreCheckResult:
        if json_out.requested(args) and not getattr(args, "dry_run", False):
            # 3.4.0-F7: a real update's output is a log, not an answer.
            return PreCheckResult(
                blocker="--json needs --dry-run: only the plan is machine-readable",
                exit_code=2)
        if getattr(args, "install_only", False):
            conflicts = [
                ("--makepkg", getattr(args, "makepkg", None)),
                ("--no-cleanbuild", getattr(args, "no_cleanbuild", False)),
                ("--cleansrc", getattr(args, "cleansrc", False)),
                ("--cleansrc-force", getattr(args, "cleansrc_force", False)),
                ("--interactive", getattr(args, "interactive", False)),
                ("--cache-report", getattr(args, "cache_report", False)),
            ]
            bad = [name for name, val in conflicts if val]
            if bad:
                return PreCheckResult(
                    blocker=(
                        f"--install-only is incompatible with: {', '.join(bad)} "
                        "(no rebuild happens, so build-tuning flags have no effect)"
                    ),
                    exit_code=1,
                )
        # Dry runs and offline-only paths don't mutate the live system —
        # skip the sentinel for those cases.
        if getattr(args, "dry_run", False):
            self.requires_sentinel = False
        return PreCheckResult()

    def execute(self, args, pre: PreCheckResult) -> ExecResult:
        # 3.0.0-B4: a run where any package failed to build/install exits
        # non-zero. ExecResult.exit_code (not RuntimeError) is the seam:
        # non-zero without preserving the sentinel, since a reported build
        # failure needs no recovery prompt on the next invocation.
        return ExecResult(exit_code=cmd_update(args))

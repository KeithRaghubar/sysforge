# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""
kernel/kconfig.py — authoring the kconfig fragment the PKGBUILD merges.

The stage never edits a kernel .config directly. It composes a *fragment* from
three sources — hardware detection, the running system's loaded modules, and
the user's manual ``[[kconfig]]`` entries — and lets the PKGBUILD's prepare()
overlay it. That division is deliberate: the PKGBUILD stays buildable by hand.

The lsmod snapshot is union-merged across runs rather than replaced, because a
device that was not plugged in during this boot still needs its driver.
"""
from pathlib import Path
import tomllib

from sysforge.pipeline.stages.kernel import config
from sysforge.primitives import kconfig_plan

from sysforge import log

_log = log.get_logger("KERNEL")


def merge_lsmod(prior_text: str, current_text: str) -> str:
    """Union-merge two lsmod outputs by module name (first column).

    Current rows win for modules present in both (fresher Size/Used data);
    prior-only rows are retained — the snapshot grows monotonically so
    ``make localmodconfig`` keeps modules that are only loaded intermittently
    (USB devices, VPN, container netfilter, …). Output stays valid lsmod
    format: header line then one row per module.
    """

    def rows(text):
        lines = [line for line in text.splitlines() if line.strip()]
        if not lines or not lines[0].startswith("Module"):
            raise ValueError("not lsmod output")
        return {line.split()[0]: line for line in lines[1:] if line.split()}

    current = rows(current_text)
    merged = rows(prior_text)
    merged.update(current)
    header = current_text.splitlines()[0]
    return header + "\n" + "\n".join(merged[name] for name in sorted(merged)) + "\n"


def capture_lsmod_snapshot(state_dir, dry_run):
    """
    Capture current lsmod output to <state_dir>/lsmod.snapshot.
    Used by the PKGBUILD's prepare() to run make localmodconfig reproducibly
    on any machine with the same module set, not just the build machine.

    The snapshot accumulates: each capture is union-merged with the prior
    one by module name, so intermittently-loaded modules (USB devices, VPN,
    container netfilter, …) are never dropped just because they weren't
    loaded during this particular capture. There is no reset flag — delete
    <state_dir>/lsmod.snapshot to start over.
    """
    snapshot_path = Path(state_dir) / "lsmod.snapshot"
    if dry_run:
        _log.ui(f"[dry-run] would capture lsmod snapshot → {snapshot_path}")
        return

    result = run.probe(["lsmod"])
    if result.returncode != 0:
        _log.warn(
            f"lsmod failed (exit {result.returncode}): skipping snapshot"
        )
        return

    out = result.stdout
    if snapshot_path.exists():
        try:
            out = merge_lsmod(snapshot_path.read_text(), out)
            _log.info(f"Merged lsmod snapshot (accumulating): {snapshot_path}")
        except (ValueError, UnicodeDecodeError) as e:
            _log.warn(
                f"Existing lsmod snapshot unreadable ({e}): starting fresh. "
                f"(Delete {snapshot_path} to reset the accumulated module set.)"
            )

    snapshot_path.parent.mkdir(parents=True, exist_ok=True)
    snapshot_path.write_text(out)
    _log.info(f"Captured lsmod snapshot: {snapshot_path}")


def stage_lsmod_snapshot(kernel_cfg, state_dir, dry_run):
    """Copy the accumulated snapshot next to the PKGBUILD for the minimizer.

    ``prepare()`` can reach ``$startdir`` but not ``<state_dir>``, so the
    snapshot is staged as ``kconfig_plan.LSMOD_FILE`` where the rendered
    ``localmodconfig`` guard passes it as ``LSMOD=`` (3.2.0-B35). Returns the
    staged path, or ``None`` when capture is off, the snapshot is missing, or
    on dry-run — in which case any stale copy from a prior run is removed so
    the minimizer falls back to live ``lsmod`` rather than old data.
    """
    staged = config.pkgbuild_path(kernel_cfg).parent / kconfig_plan.LSMOD_FILE
    snapshot = Path(state_dir) / "lsmod.snapshot"

    if dry_run:
        return None
    if not kernel_cfg.capture_lsmod_snapshot or not snapshot.is_file():
        if staged.exists():
            try:
                staged.unlink()
                _log.info(f"Removed stale staged lsmod snapshot: {staged}")
            except OSError as exc:
                _log.warn(f"Could not remove stale staged lsmod snapshot {staged}: {exc}")
        return None

    staged.write_text(snapshot.read_text())
    _log.info(f"Staged lsmod snapshot for localmodconfig: {staged}")
    return staged


# ---------------------------------------------------------------------------
# kconfig overrides
# ---------------------------------------------------------------------------

import re as _re
from sysforge.primitives import run

_KCONFIG_OPTION_RE = _re.compile(r"^CONFIG_[A-Z0-9_]+$")


def validate_manual_kconfig(entries):
    """
    Validate [[kconfig]] entries from kernel.toml.
    Returns a dict {option: value} of validated entries.
    Raises RuntimeError on bad format or duplicate options.
    """
    if isinstance(entries, dict):
        # A `[kconfig]` table, not the `[[kconfig]]` array-of-tables this reads.
        # Most often it is the TOML capture trap: a live `[kconfig]` header
        # swallows every top-level key written below it.
        captured = [k for k in entries if not _KCONFIG_OPTION_RE.match(k)]
        detail = (
            f" (top-level key(s) {', '.join(sorted(captured))} were swallowed by the "
            f"table header: move them above it)"
            if captured
            else ""
        )
        raise RuntimeError(
            f"[KERNEL] kernel.toml: kconfig is a table, but manual overrides use the "
            f"[[kconfig]] array-of-tables form "
            f'(e.g. [[kconfig]] / option = "CONFIG_HZ_1000" / value = "y"){detail}'
        )

    seen = {}
    for i, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise RuntimeError(
                f"[KERNEL] kernel.toml [[kconfig]] entry [{i}]: expected a table with "
                f"'option' and 'value' keys, got {type(entry).__name__} {entry!r}"
            )
        option = entry.get("option", "").strip()
        value = str(entry.get("value", "")).strip()

        if not option:
            raise RuntimeError(
                f"[KERNEL] kernel.toml [[kconfig]] entry [{i}] is missing 'option'"
            )
        if not _KCONFIG_OPTION_RE.match(option):
            raise RuntimeError(
                f"[KERNEL] kernel.toml [[kconfig]] entry [{i}]: invalid option {option!r} "
                f"(must match CONFIG_[A-Z0-9_]+)"
            )
        if not value:
            raise RuntimeError(
                f"[KERNEL] kernel.toml [[kconfig]] entry [{i}]: {option} has empty value "
                f"(use 'n' to disable)"
            )
        if option in seen:
            raise RuntimeError(
                f"[KERNEL] kernel.toml [[kconfig]]: duplicate option {option!r}"
            )
        seen[option] = value

    return seen


KCONFIG_UI_TARGETS = ("config", "nconfig", "menuconfig", "xconfig", "gconfig")
KCONFIG_PROMPTING_TARGETS = (
    "oldconfig",
    "localmodconfig",
    "localyesconfig",
    "mod2yesconfig",
)
KCONFIG_SILENT_TARGETS = (
    "olddefconfig",
    "defconfig",
    "allmodconfig",
    "alldefconfig",
    "savedefconfig",
    "listnewconfig",
)
# randconfig deliberately absent: a randomized kernel config on a production
# build path is a boot-safety hazard with no user story.

KCONFIG_ALL_TARGETS = (
    KCONFIG_UI_TARGETS + KCONFIG_PROMPTING_TARGETS + KCONFIG_SILENT_TARGETS
)

KCONFIG_SILENT_EQUIVALENT = {
    "oldconfig": "olddefconfig",
}

# 3.4.0-F3: the opt-in compile-time hardening set (kernel.toml `hardening`),
# from the kernel's self-protection recommendations, checked against Arch's
# x86_64 config. Merged at the LOWEST precedence, so a device, hardware, fdo or
# manual entry overrides any token (with a conflict warning). Most tokens are
# already on in Arch's config: listing them pins them against a base config or
# kconfig sequence that would otherwise drop them. Every symbol here is a
# `bool` and architecture-independent, so the set applies unchanged on the gcc
# and llvm paths and raises no drift warning on a supported build.
#
# DKMS-safe by construction: never module-signature enforcement
# (MODULE_SIG_FORCE) or a forced lockdown mode, which would leave an unsigned
# DKMS module (NVIDIA on the tested hardware) unloadable on the next boot.
# gates.gate_dkms_module_enforcement guards the merged result for a manual
# entry; test_hardening_set_never_enforces_module_signatures_or_lockdown pins
# this set. The runtime half (sysctl.d, kernel command line) is system policy
# and deliberately absent (docs/design/20-scope.md).
HARDENING_KCONFIG = {
    # Memory protections: W^X kernel and module text, guard-paged stacks
    "CONFIG_STRICT_KERNEL_RWX": "y",
    "CONFIG_STRICT_MODULE_RWX": "y",
    "CONFIG_DEBUG_WX": "y",
    "CONFIG_VMAP_STACK": "y",
    "CONFIG_SCHED_STACK_END_CHECK": "y",
    # Address-space randomisation
    "CONFIG_RANDOMIZE_BASE": "y",
    "CONFIG_RANDOMIZE_MEMORY": "y",
    "CONFIG_RANDOMIZE_KSTACK_OFFSET": "y",
    "CONFIG_RANDOMIZE_KSTACK_OFFSET_DEFAULT": "y",
    # Compiler-inserted checks
    "CONFIG_STACKPROTECTOR": "y",
    "CONFIG_STACKPROTECTOR_STRONG": "y",
    "CONFIG_FORTIFY_SOURCE": "y",
    "CONFIG_HARDENED_USERCOPY": "y",
    "CONFIG_INIT_STACK_ALL_ZERO": "y",
    # Allocator hardening
    "CONFIG_SLAB_FREELIST_RANDOM": "y",
    "CONFIG_SLAB_FREELIST_HARDENED": "y",
    "CONFIG_SLAB_BUCKETS": "y",
    "CONFIG_SHUFFLE_PAGE_ALLOCATOR": "y",
    "CONFIG_INIT_ON_ALLOC_DEFAULT_ON": "y",
    # Measurable runtime cost: zeroes every freed page/object (a few percent
    # on allocation-heavy work). Not on in Arch's config.
    "CONFIG_INIT_ON_FREE_DEFAULT_ON": "y",
    # Small runtime cost: clears call-used registers on function return,
    # shrinking ROP gadgets. Not on in Arch's config.
    "CONFIG_ZERO_CALL_USED_REGS": "y",
    # Corruption detection: a detected list corruption BUGs instead of
    # continuing on a corrupted structure. Not on in Arch's config.
    "CONFIG_LIST_HARDENED": "y",
    "CONFIG_BUG_ON_DATA_CORRUPTION": "y",
    # Attack surface
    "CONFIG_STRICT_DEVMEM": "y",
    "CONFIG_IO_STRICT_DEVMEM": "y",
    "CONFIG_SECCOMP": "y",
    "CONFIG_SECCOMP_FILTER": "y",
    "CONFIG_SECURITY_YAMA": "y",
    "CONFIG_COMPAT_BRK": "n",
}

# F2: hotplug driver classes re-enabled as modules AFTER config minimization
# (localmodconfig strips drivers for hardware not currently plugged in). Merged
# via a dedicated post-minimization fragment (sysforge.hotplug.config) so the
# minimizer can't strip them back out. Curated — NOT hardware-derived: F2 only
# *adds* modules; boot safety (kernel_safety.py) remains the authority for what
# must be present. Tristate symbols are "m" (loadable modules); the handful of
# `bool` symbols must be "y" — kconfig rejects "m" for a bool and discards the
# whole assignment with `symbol value 'm' invalid for X`, silently losing the
# intent (2.6.1-B17). Check the symbol's type in the kernel tree before adding.
HOTPLUG_KCONFIG = {
    # USB host + gadget
    "CONFIG_USB": "m",
    "CONFIG_USB_XHCI_HCD": "m",
    "CONFIG_USB_EHCI_HCD": "m",
    "CONFIG_USB_OHCI_HCD": "m",
    "CONFIG_USB_STORAGE": "m",
    "CONFIG_USB_UAS": "m",
    "CONFIG_USB_ACM": "m",
    "CONFIG_USB_SERIAL": "m",
    # USB4 / Thunderbolt (CONFIG_THUNDERBOLT was renamed CONFIG_USB4 in 5.6)
    "CONFIG_USB4": "m",
    # MMC / SD
    "CONFIG_MMC": "m",
    "CONFIG_MMC_BLOCK": "m",
    "CONFIG_MMC_SDHCI": "m",
    "CONFIG_MMC_SDHCI_PCI": "m",
    # Hot-plug PCI + CardBus / PCMCIA (HOTPLUG_PCI*, CARDBUS are bool → "y")
    "CONFIG_HOTPLUG_PCI": "y",
    "CONFIG_HOTPLUG_PCI_PCIE": "y",
    "CONFIG_PCCARD": "m",
    "CONFIG_CARDBUS": "y",
    # Hot-plug HID / input
    "CONFIG_HID_GENERIC": "m",
    "CONFIG_USB_HID": "m",
    "CONFIG_HID_MULTITOUCH": "m",
    # Removable-media filesystems (3.2.0-B35) — never loaded while capturing
    # unless media happened to be mounted, so localmodconfig strips them.
    # NLS_UTF8 is exFAT's default iocharset (the mount fails without it);
    # NLS_ISO8859_1 backs the common `iocharset=iso8859-1` vfat mount.
    "CONFIG_FAT_FS": "m",
    "CONFIG_VFAT_FS": "m",
    "CONFIG_EXFAT_FS": "m",
    "CONFIG_ISO9660_FS": "m",
    "CONFIG_UDF_FS": "m",
    "CONFIG_NTFS3_FS": "m",
    "CONFIG_NLS_UTF8": "m",
    "CONFIG_NLS_ISO8859_1": "m",
}


def resolve_kconfig_targets(kernel_cfg, *, interactive):
    """
    Validate and reorder the [kernel] kconfig_targets list from kernel.toml.

    Returns None when the key is unset (feature off, zero behavior change).
    Otherwise returns the validated list with any UI target (menuconfig,
    nconfig, xconfig, gconfig, config) moved last, since those must run
    after any non-interactive targets have shaped the .config.

    Raises ValueError on: an unknown target, more than one UI target, or a
    prompting target (oldconfig/localmodconfig/localyesconfig/mod2yesconfig)
    requested when interactive=False (the config review is off).
    """
    targets = kernel_cfg.kconfig_targets
    if not targets:
        return None

    ui_targets = []
    other_targets = []

    for target in targets:
        if target == "randconfig":
            raise ValueError(
                "kconfig_targets: randconfig is not allowed; a randomized "
                "kernel config is a boot-safety hazard"
            )
        if target not in KCONFIG_ALL_TARGETS:
            raise ValueError(
                f"kconfig_targets: unknown target {target!r}; allowed targets "
                f"are {', '.join(KCONFIG_ALL_TARGETS)}"
            )

        if not interactive and target in KCONFIG_PROMPTING_TARGETS:
            if target in KCONFIG_SILENT_EQUIVALENT:
                raise ValueError(
                    f"kconfig_targets: {target!r} needs the config review, which "
                    f"this run skips; use {KCONFIG_SILENT_EQUIVALENT[target]} instead"
                )
            raise ValueError(
                f"kconfig_targets: {target!r} needs the config review, which "
                f"this run skips (kernel.toml review_config, --no-review-config, "
                f"--unattended or no terminal)"
            )

        if target in KCONFIG_UI_TARGETS:
            ui_targets.append(target)
        else:
            other_targets.append(target)

    if len(ui_targets) > 1:
        raise ValueError(
            f"kconfig_targets: at most one UI target is allowed, got "
            f"{ui_targets}"
        )

    for target in other_targets + ui_targets:
        if target in ("localmodconfig", "localyesconfig"):
            _log.warn(
                f"kconfig_targets: {target} over-minimizes the config to "
                "modules currently loaded on this machine; high risk, low "
                "reward. It accumulates an lsmod snapshot at "
                "<state_dir>/lsmod.snapshot; delete that file to reset it."
            )

    return other_targets + ui_targets


def load_hardware_kconfig(sysforge_config, state_dir=None):
    """
    Load the [kconfig] and [kconfig_devices] tables from hardware_profile.toml.
    Returns (kconfig, device_kconfig) dicts {option: value}; both empty if the
    hardware profile is absent. hardware_profile.toml is emitted by the
    hardware stage; its absence is not an error here — kconfig entries are
    simply skipped with an INFO log.

    The path comes from ``sysforge_config["hardware_profile"]`` (set when the full
    pipeline runs in one process); when the kernel stage runs standalone that
    key is empty, so we fall back to ``state_dir / "hardware_profile.toml"`` —
    where the hardware stage actually writes it. Mirrors the resolution in
    reconfigure.py's hardware-profile review step.
    """
    hw_path = sysforge_config.get("hardware_profile")
    if not hw_path and state_dir is not None:
        hw_path = state_dir / "hardware_profile.toml"
    if not hw_path:
        _log.ui(
            "No hardware_profile configured: hardware kconfig entries skipped "
            "(hardware stage not run)",
        )
        return {}, {}

    hw_path = Path(hw_path).expanduser()
    if not hw_path.exists():
        _log.ui(
            f"hardware_profile.toml not found at {hw_path}: hardware kconfig entries skipped",
        )
        return {}, {}

    with hw_path.open("rb") as f:
        hw = tomllib.load(f)

    kconfig = hw.get("kconfig", {})
    device_kconfig = hw.get("kconfig_devices", {})
    if kconfig or device_kconfig:
        _log.ui(
            f"Loaded {len(kconfig)} hardware + {len(device_kconfig)} device "
            "kconfig entry/entries from hardware_profile.toml",
        )
    return kconfig, device_kconfig


# A decimal or hex value, written bare: kconfig rejects a quoted value for an
# int or hex symbol (3.5.0-B80).
_NUMERIC_KCONFIG_VALUE = _re.compile(r"-?[0-9]+|0[xX][0-9a-fA-F]+")


def format_kconfig_line(option, value):
    """Format a single option=value pair as a kernel .config line."""
    if value in ("y", "m"):
        return f"{option}={value}"
    if value == "n":
        return f"# {option} is not set"
    if _NUMERIC_KCONFIG_VALUE.fullmatch(str(value)):
        return f"{option}={value}"
    return f'{option}="{value}"'


def write_hotplug_fragment(kernel_cfg, options, dry_run):
    """Write (or remove) the post-minimization hotplug fragment (F2).

    When ``keep_hotplug_drivers`` resolves true, writes ``sysforge.hotplug.config``
    next to the PKGBUILD with the curated ``HOTPLUG_KCONFIG`` set at each
    symbol's kconfig-legal value (``=m`` for tristate, ``=y`` for bool) and
    returns its path. This fragment is merged AFTER the minimization sequence
    (see kconfig_plan.hotplug_merge_step) so ``localmodconfig`` can't
    strip the modules back out.

    When disabled (or dry-run), removes any stale fragment from a prior run so
    "off" means off, and returns ``None``. Mirrors the stale-cleanup contract of
    ``write_kconfig_fragment`` (kconfig_merge = false path).
    """
    fragment_path = config.pkgbuild_path(kernel_cfg).parent / "sysforge.hotplug.config"

    if not config.resolve_keep_hotplug_drivers(kernel_cfg, options):
        if not dry_run and fragment_path.exists():
            try:
                fragment_path.unlink()
                _log.info(f"Removed stale hotplug fragment: {fragment_path}")
            except OSError as exc:
                _log.warn(
                    f"Could not remove stale hotplug fragment {fragment_path}: {exc}"
                )
        return None

    if dry_run:
        _log.ui(
            f"[dry-run] would write hotplug fragment ({len(HOTPLUG_KCONFIG)} "
            "modules re-enabled post-minimization)"
        )
        return None

    lines = [
        "# Generated by SysForge: do not edit manually",
        "# Merged into .config AFTER minimization (localmodconfig) so hotplug",
        "# driver classes stay available as modules. keep_hotplug_drivers = true.",
    ]
    lines += [f"{option}={value}" for option, value in HOTPLUG_KCONFIG.items()]
    fragment_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    _log.info(
        f"Wrote hotplug fragment ({len(HOTPLUG_KCONFIG)} modules): {fragment_path}"
    )
    return fragment_path


def _remove_stale_fragment(kernel_cfg, dry_run):
    """Remove a prior run's ``sysforge.config`` so no fragment means none merged."""
    if dry_run:
        return
    stale = config.pkgbuild_path(kernel_cfg).parent / "sysforge.config"
    if stale.exists():
        try:
            stale.unlink()
            _log.info(f"Removed stale kconfig fragment: {stale}")
        except OSError as exc:
            _log.warn(f"Could not remove stale kconfig fragment {stale}: {exc}")


def write_kconfig_fragment(
    kernel_cfg, sysforge_config, dry_run, provenance=None, state_dir=None, extra_kconfig=None
):
    """
    Build and write the sysforge.config fragment to the PKGBUILD directory.

    Sources (in merge order, later wins):
      1. hardware_profile.toml [kconfig_devices] — device-driven (tree-derived
         map ∪ curated table), set by hardware stage; gated by kernel.toml
         ``device_kconfig`` (default true)
      2. hardware_profile.toml [kconfig]         — hardware-driven, set by hardware stage
      3. ``extra_kconfig``                       — feature-driven (e.g. the kernel
         FDO ``CONFIG_AUTOFDO_CLANG``/``CONFIG_PROPELLER_CLANG`` entries supplied
         by the stage for an ``--autofdo`` build); labeled ``fdo`` in the fragment
      4. kernel.toml [[kconfig]]                 — manual overrides, validated

    Under ``kernel.toml hardening = true`` (3.4.0-F3), ``HARDENING_KCONFIG``
    sits below all four, labeled ``hardening``; any source that sets one of its
    tokens to a different value wins with a WARN. ``kconfig_merge = false``
    with ``hardening = true`` raises, since the set could not apply.

    Manual-vs-hardware conflicts are logged as WARN; manual wins. Device
    entries are machine-derived advisories — a hardware/manual entry overrides
    them silently. If no entries exist from any source, no fragment is written.

    The whole merge is gated by ``kernel.toml kconfig_merge`` (default true);
    set false to disable the fragment entirely (and skip the post-build drift
    check, which keys off the fragment's existence). When disabled, a stale
    ``sysforge.config`` from a prior run is removed so "off" means off — the
    PKGBUILD won't merge a leftover fragment.

    ``provenance`` (optional) is a one-line toolchain trail (e.g.
    "toolchain variant: stock_llvm  cc: /usr/bin/clang") stamped into the
    fragment header so a ``.config`` diff between two builds carries the
    toolchain identity that produced it.

    Returns ``(path | None, hw_count, manual_count, device_count, fdo_count)`` —
    path is None when no fragment was written (no entries, or dry-run).
    """
    extra_kconfig = extra_kconfig or {}
    if kernel_cfg.hardening and not kernel_cfg.kconfig_merge:
        raise RuntimeError(
            "[KERNEL] kernel.toml hardening = true needs the kconfig fragment to "
            "apply the hardening set, but kconfig_merge = false disables it. Set "
            "kconfig_merge = true, or hardening = false."
        )
    # Master gate: kconfig_merge = false disables the fragment outright. Remove
    # any stale fragment so a prior run's sysforge.config isn't merged by the
    # PKGBUILD — "off" must mean off.
    if not kernel_cfg.kconfig_merge:
        _log.info("kconfig_merge = false: skipping kconfig fragment merge")
        _remove_stale_fragment(kernel_cfg, dry_run)
        return None, 0, 0, 0, 0

    # Load and validate the sources
    hw_kconfig, device_kconfig = load_hardware_kconfig(sysforge_config, state_dir)
    if device_kconfig and not kernel_cfg.device_kconfig:
        _log.info(
            f"device_kconfig = false: skipping {len(device_kconfig)} "
            "device-driven kconfig entry/entries",
        )
        device_kconfig = {}
    manual_entries = list(kernel_cfg.manual_kconfig)
    manual_kconfig = validate_manual_kconfig(manual_entries) if manual_entries else {}

    # Detect conflicts (manual wins over hardware and over feature-driven fdo)
    for option, manual_val in manual_kconfig.items():
        if option in hw_kconfig and hw_kconfig[option] != manual_val:
            _log.warn(
                f"kconfig conflict on {option}: hardware_profile={hw_kconfig[option]!r}, "
                f"kernel.toml={manual_val!r}; manual override wins",
            )
        if option in extra_kconfig and extra_kconfig[option] != manual_val:
            _log.warn(
                f"kconfig conflict on {option}: feature(fdo)={extra_kconfig[option]!r}, "
                f"kernel.toml={manual_val!r}; manual override wins (this may "
                "disable the requested optimization)",
            )

    # Hardening (3.4.0-F3) is the floor: every other source overrides it, and
    # each override is said, since it switches off a protection the user opted in to.
    hardening_kconfig = dict(HARDENING_KCONFIG) if kernel_cfg.hardening else {}
    for label, source_kconfig in (("device", device_kconfig), ("hardware_profile", hw_kconfig),
                                  ("feature(fdo)", extra_kconfig), ("kernel.toml", manual_kconfig)):
        for option, value in source_kconfig.items():
            if option in hardening_kconfig and hardening_kconfig[option] != value:
                _log.warn(
                    f"kconfig conflict on {option}: hardening={hardening_kconfig[option]!r}, "
                    f"{label}={value!r}; {label} wins over the hardening set",
                )

    # Merge: hardening floor, device base, hardware, feature(fdo), manual on top
    merged = {**hardening_kconfig, **device_kconfig, **hw_kconfig,
              **extra_kconfig, **manual_kconfig}

    if not merged:
        # prepare() merges any sysforge.config it finds, so a fragment left
        # from a run that had entries would keep applying, ungated (3.5.0-B52).
        _log.info("No kconfig entries from any source: skipping fragment")
        _remove_stale_fragment(kernel_cfg, dry_run)
        return None, 0, 0, 0, 0

    pkgbuild = config.pkgbuild_path(kernel_cfg)
    fragment_path = pkgbuild.parent / "sysforge.config"

    lines = [
        "# Generated by SysForge: do not edit manually",
        "# Merged into .config by the PKGBUILD's prepare() via merge_config.sh",
    ]
    if provenance:
        lines.append(f"# {provenance}")
    lines.append("")
    hw_count = 0
    manual_count = 0
    device_count = 0
    fdo_count = 0
    hardening_count = 0
    for option, value in merged.items():
        if option in manual_kconfig:
            source = "manual"
            manual_count += 1
        elif option in extra_kconfig:
            source = "fdo"
            fdo_count += 1
        elif option in hw_kconfig:
            source = "hardware"
            hw_count += 1
        elif option in device_kconfig:
            source = "device"
            device_count += 1
        else:
            source = "hardening"
            hardening_count += 1
        lines.append(f"# source: {source}")
        lines.append(format_kconfig_line(option, value))

    counts = f"{hw_count} hardware, {device_count} device, {manual_count} manual"
    if fdo_count:
        counts += f", {fdo_count} fdo"
    if hardening_count:
        counts += f", {hardening_count} hardening"
    if dry_run:
        _log.ui(
            f"[dry-run] would write kconfig fragment ({counts}): {fragment_path}",
        )
        for line in lines:
            _log.ui(f"  {line}")
        return None, hw_count, manual_count, device_count, fdo_count

    fragment_path.write_text("\n".join(lines) + "\n")
    _log.ui(
        f"Wrote kconfig fragment: {fragment_path} ({counts})",
    )
    return fragment_path, hw_count, manual_count, device_count, fdo_count


def resolve_base_config(kernel_cfg, options=None):
    """Resolve the base ``.config`` text to seed before the fragment merge.

    The base config selects where the build's *starting* ``.config`` comes from
    (the ``sysforge.config`` fragment is overlaid on top of it). Resolution
    order: ``--base-config`` CLI flag (``options.base_config``) > ``kernel.toml
    base_config`` > the ``"pkgbuild"`` default. The resolved value is one of:

      * ``"pkgbuild"`` (default) — no seeding; the PKGBUILD provides its own base.
      * ``"running"``            — the running kernel's config (``/proc/config.gz``
                                   then ``/boot/config-$(uname -r)``).
      * ``<path>``               — read the base config from that file.

    Returns ``(source_label, text)`` where ``text`` is ``None`` for the
    ``"pkgbuild"`` default or when a ``"running"`` source is unavailable (warned).
    Unknown non-path values raise.
    """
    cli = getattr(options, "base_config", None)
    raw = cli or kernel_cfg.base_config
    src = "--base-config" if cli else "kernel.toml base_config"
    if not isinstance(raw, str) or not raw:
        raise RuntimeError(
            f"[KERNEL] invalid {src} {raw!r}: expected "
            '"pkgbuild", "running", or a path to a kernel .config file'
        )
    if raw == "pkgbuild":
        return raw, None
    if raw == "running":
        from sysforge.primitives.dep_analysis import read_running_kconfig_text

        text = read_running_kconfig_text()
        if text is None:
            _log.warn(
                'base_config = "running" but no running-kernel config found '
                "(/proc/config.gz or /boot/config-$(uname -r)); falling back to "
                "the PKGBUILD's own base config"
            )
        return raw, text
    # Anything else is treated as a path to a .config file.
    path = Path(raw).expanduser()
    if not path.is_file():
        raise RuntimeError(
            f"[KERNEL] {src} path does not exist: {path}"
        )
    return raw, path.read_text()


BASE_CONFIG_MERGE_MODES = ("replace", "overlay")


def resolve_base_config_merge(kernel_cfg, options=None) -> str:
    """``--base-config-merge`` > ``kernel.toml base_config_merge`` > ``"replace"``.

    ``replace`` keeps ``base_config = "running"`` meaning *exactly my config*;
    ``overlay`` (3.2.0-F17) keeps the base's choices but lets the PKGBUILD
    decide symbols the base never mentions — e.g. ones new in this kernel,
    which ``replace`` leaves to upstream Kconfig defaults. Known edge: a symbol
    absent from the base because its dependencies were off (not because it was
    disabled) takes the PKGBUILD's value once those dependencies are on.
    """
    cli = getattr(options, "base_config_merge", None)
    mode = cli or kernel_cfg.base_config_merge
    if mode not in BASE_CONFIG_MERGE_MODES:
        src = "--base-config-merge" if cli else "kernel.toml base_config_merge"
        raise RuntimeError(
            f"[KERNEL] invalid {src} {mode!r}: expected "
            + " or ".join(f'"{m}"' for m in BASE_CONFIG_MERGE_MODES)
        )
    return mode


def write_base_config(kernel_cfg, dry_run, options=None):
    """Resolve ``base_config`` and, when not ``"pkgbuild"``, write the chosen base
    ``.config`` next to the PKGBUILD.

    Mirrors the ``sysforge.config`` fragment contract: sysforge writes the file
    and the PKGBUILD's ``prepare()`` consumes it *before* merging
    ``sysforge.config``, so sysforge never mutates tracked source files. The
    file name carries ``base_config_merge``: ``sysforge.base.config`` is copied
    over ``.config`` (``replace``), ``sysforge.base.overlay.config`` is merged
    onto it (``overlay``); the other one is removed so a stale seed from an
    earlier run can never apply. Returns the label for the resolution summary,
    which says when a cooperating PKGBUILD (one running its own
    ``merge_config.sh``) makes the base inert. ``options`` carries the
    ``--base-config`` / ``--base-config-merge`` CLI overrides.
    """
    source_label, text = resolve_base_config(kernel_cfg, options)
    mode = resolve_base_config_merge(kernel_cfg, options)
    names = {
        "replace": kconfig_plan.BASE_CONFIG_FILE,
        "overlay": kconfig_plan.BASE_OVERLAY_FILE,
    }
    if text is None:
        # No base this run ("pkgbuild", or "running" with nothing to read):
        # the file-guarded seed would still apply a seed an earlier run left,
        # so remove both — the same rule the hotplug fragment follows
        # (3.3.0-B1). Best-effort: a checkout that cannot be located has no
        # stale seed to worry about, and must not fail a run that needs none.
        if not dry_run:
            try:
                base_dir = config.pkgbuild_path(kernel_cfg).parent
            except Exception:  # noqa: BLE001
                return source_label
            for name in names.values():
                stale = base_dir / name
                if stale.exists():
                    stale.unlink()
                    _log.info(f"Removed stale base kernel config: {stale}")
        return source_label
    pkgbuild = config.pkgbuild_path(kernel_cfg)
    base_path = pkgbuild.parent / names[mode]
    label = source_label if mode == "replace" else f"{source_label} ({mode})"
    try:
        cooperating = kconfig_plan.pkgbuild_applies_own_fragment(pkgbuild.read_text())
    except OSError:
        cooperating = False
    if cooperating:
        label += "; inert: the PKGBUILD runs its own merge_config.sh"
    if dry_run:
        _log.ui(f"[dry-run] would write base kernel config ({label}): {base_path}")
        return label
    for other in names.values():
        if other != base_path.name:
            (pkgbuild.parent / other).unlink(missing_ok=True)
    base_path.write_text(text if text.endswith("\n") else text + "\n")
    _log.info(f"Wrote base kernel config ({label}): {base_path}")
    return label


# ---------------------------------------------------------------------------

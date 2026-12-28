# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""
graphics_probe.py — system-state graphics/windowing health checks

Complements sysforge/doctor.py's per-package ABI walk with pure system
probes: kernel params, module parameters, driver-version skew, Wayland
compositor protocol advertisement, multilib, session type, Steam client
config. These are the classes of breakage that don't show up in
`ldconfig -p` / NEEDED-symbol checks but are high-likelihood causes of
black windows, XWayland render failures, and "works under X11, broken
under Wayland" bugs on NVIDIA.

All checks are read-only and safe on systems where the probe target is
absent — missing files, missing commands, and unsupported vendor
combinations short-circuit silently rather than erroring.

Public API:
    check_system_graphics(config, *, gpu_vendors=None) -> diag.AxisResult
"""
from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from sysforge.primitives import diagnostics as diag
from sysforge.primitives import pacman
from sysforge.primitives.profile import is_mesa_family
from sysforge.primitives import run


SEV_ERROR = "error"
SEV_WARN = "warn"
SEV_INFO = "info"

#: Skip reason for every NVIDIA-only check on a host without an NVIDIA GPU.
NO_NVIDIA = "no NVIDIA GPU detected"

#: The 32-bit OpenGL and Vulkan loaders. A 32-bit program that draws depends on
#: one of them, so with neither installed nothing needs a 32-bit driver.
LIB32_GRAPHICS_LOADERS = ("lib32-libglvnd", "lib32-vulkan-icd-loader")


@dataclass(frozen=True)
class GraphicsFinding:
    severity: str       # SEV_ERROR | SEV_WARN | SEV_INFO
    check_id: str       # short stable id, e.g. "nvidia_modeset"
    message: str
    remediation: str = ""


# ---------------------------------------------------------------------------
# Individual checks
# ---------------------------------------------------------------------------

def _read_text(path: Path) -> str | None:
    """Read a small file; return None on permission error or missing."""
    try:
        return path.read_text(encoding="utf-8")
    except (FileNotFoundError, PermissionError, IsADirectoryError, OSError):
        return None


def _run(cmd: list[str]) -> subprocess.CompletedProcess | None:
    """Run a command; return None if binary is missing."""
    return run.capture(cmd)  # None when the binary is missing


def _kernel_major_minor() -> tuple[int, int] | None:
    """Parse `uname -r` leading X.Y. Return None on failure."""
    r = _run(["uname", "-r"])
    if not r or r.returncode != 0:
        return None
    m = re.match(r"^(\d+)\.(\d+)", r.stdout.strip())
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)))


def _check_nvidia_modeset() -> GraphicsFinding | None:
    """
    Verify `nvidia-drm.modeset=1`. Either kernel cmdline OR modprobe.d must
    enable it. We probe both the runtime parameter (/sys) and the cmdline
    (fallback when sysfs is restricted, which happens on some hardened
    kernels).
    """
    sys_path = Path("/sys/module/nvidia_drm/parameters/modeset")
    sys_val = _read_text(sys_path)
    if sys_val is not None:
        if sys_val.strip() in ("Y", "1", "y"):
            return None
        return GraphicsFinding(
            SEV_ERROR, "nvidia_modeset",
            "nvidia-drm modeset disabled: Wayland compositors cannot present "
            "through NVIDIA GBM. Games render black or hang on first frame.",
            "Add `options nvidia-drm modeset=1` to /etc/modprobe.d/nvidia.conf "
            "and regenerate initramfs (e.g. `sudo mkinitcpio -P`). Reboot.",
        )

    # sysfs unreadable — fall back to /proc/cmdline.
    cmdline = _read_text(Path("/proc/cmdline")) or ""
    if "nvidia-drm.modeset=1" in cmdline or "nvidia_drm.modeset=1" in cmdline:
        return None
    return GraphicsFinding(
        SEV_WARN, "nvidia_modeset",
        "cannot confirm nvidia-drm.modeset=1: /sys unreadable and "
        "kernel cmdline does not contain the flag.",
        "Add `nvidia-drm.modeset=1` to kernel cmdline or "
        "`options nvidia-drm modeset=1` to /etc/modprobe.d/nvidia.conf.",
    )


def _check_nvidia_fbdev() -> GraphicsFinding | diag.Skip | None:
    """
    Recommend nvidia-drm.fbdev=1 on kernel >= 6.11. Only emits a finding when
    the fbdev parameter exists in /sys (i.e. the installed driver supports
    it) and is off. Older drivers silently lack the parameter — not a
    failure.
    """
    kver = _kernel_major_minor()
    if kver is None:
        return diag.Skip("kernel version unreadable")
    if kver < (6, 11):
        return diag.Skip("kernel older than 6.11")
    sys_path = Path("/sys/module/nvidia_drm/parameters/fbdev")
    if not sys_path.exists():
        return diag.Skip("driver has no fbdev parameter")
    val = _read_text(sys_path)
    if val is None:
        return diag.Skip("fbdev parameter unreadable")
    if val.strip() in ("Y", "1", "y"):
        return None
    return GraphicsFinding(
        SEV_WARN, "nvidia_fbdev",
        "nvidia-drm fbdev disabled on kernel >= 6.11: NVIDIA recommends "
        "fbdev=1 for Wayland presentation with recent kernels.",
        "Add `options nvidia-drm fbdev=1` alongside `modeset=1` in "
        "/etc/modprobe.d/nvidia.conf and regenerate initramfs.",
    )


_NVIDIA_PKG_CANDIDATES = (
    "nvidia", "nvidia-dkms", "nvidia-open", "nvidia-open-dkms",
)


def _installed_version(pkgname: str) -> str | None:
    """Return the installed version of pkgname (stripped of any -git suffix)."""
    installed = pacman.get_all_installed_packages()
    ver = installed.get(pkgname)
    if ver is None:
        return None
    # Drop pkgrel when comparing user-visible driver versions — upstream
    # rev is what matters for skew, not Arch packaging rev.
    return ver.split("-", 1)[0]


def _check_nvidia_driver_skew() -> GraphicsFinding | diag.Skip | None:
    """
    NVIDIA's kernel module, userspace utils, and 32-bit userspace utils must
    all be the same upstream driver version. A mismatch here is the single
    most common cause of sudden-onset "Steam worked yesterday, black today"
    reports after a partial upgrade.
    """
    kmod = None
    for name in _NVIDIA_PKG_CANDIDATES:
        v = _installed_version(name)
        if v is not None:
            kmod = (name, v)
            break
    utils = _installed_version("nvidia-utils")
    lib32 = _installed_version("lib32-nvidia-utils")

    if kmod is None and utils is None:
        return diag.Skip("no NVIDIA driver packages installed")

    versions: list[tuple[str, str]] = []
    if kmod is not None:
        versions.append(kmod)
    if utils is not None:
        versions.append(("nvidia-utils", utils))
    if lib32 is not None:
        versions.append(("lib32-nvidia-utils", lib32))

    distinct = {v for _, v in versions}
    if len(distinct) <= 1:
        return None

    joined = ", ".join(f"{n}={v}" for n, v in versions)
    return GraphicsFinding(
        SEV_ERROR, "nvidia_driver_skew",
        f"NVIDIA driver packages are on different versions: {joined}. "
        "Kernel module and userspace must match.",
        "Run `sudo pacman -Syu` to resynchronize. If one of them is pinned, "
        "unpin it or align the rest to match.",
    )


def _check_nvidia_module_loaded(gpu_vendors: list[str]) -> GraphicsFinding | diag.Skip | None:
    """NVIDIA GPU detected but kernel module not loaded."""
    if "nvidia" not in gpu_vendors:
        return diag.Skip(NO_NVIDIA)
    r = _run(["lsmod"])
    if r is None or r.returncode != 0:
        return diag.Skip("lsmod unavailable")
    for line in r.stdout.splitlines():
        if line.startswith("nvidia "):
            return None
    return GraphicsFinding(
        SEV_ERROR, "nvidia_module_loaded",
        "NVIDIA GPU present but nvidia kernel module is not loaded.",
        "Check `dmesg | grep -i nvidia` for load failures; typically a "
        "DKMS rebuild against the running kernel is needed.",
    )


def _check_multilib_enabled(
    gpu_vendors: list[str], installed: dict[str, str],
) -> GraphicsFinding | diag.Skip | None:
    """
    32-bit programs draw through lib32-* Vulkan/GL drivers, which come from
    [multilib]. Flagged only when one of the 32-bit loaders is installed: a
    system with no 32-bit graphics program has no use for the repo (4.2.0-B7).
    """
    if not any(v in gpu_vendors for v in ("nvidia", "amd", "intel")):
        return diag.Skip("no NVIDIA/AMD/Intel GPU detected")
    if not any(n in installed for n in LIB32_GRAPHICS_LOADERS):
        return diag.Skip("nothing installed needs 32-bit graphics drivers")
    conf = _read_text(Path("/etc/pacman.conf"))
    if conf is None:
        return diag.Skip("/etc/pacman.conf unreadable")
    # [multilib] section header, not commented out
    if re.search(r"^\s*\[multilib\]", conf, re.MULTILINE):
        return None
    return GraphicsFinding(
        SEV_ERROR, "multilib_enabled",
        "32-bit graphics libraries are installed, but [multilib] is not enabled "
        "in /etc/pacman.conf: their drivers no longer get updates and will stop "
        "matching the 64-bit ones.",
        "Uncomment the `[multilib]` section and its `Include` line in "
        "/etc/pacman.conf, then run `sudo pacman -Sy`.",
    )


def _check_session_type() -> GraphicsFinding | diag.Skip | None:
    """Always-info — attaches session context so the report is self-contained."""
    sess = os.environ.get("XDG_SESSION_TYPE", "")
    desktop = os.environ.get("XDG_CURRENT_DESKTOP", "")
    if not sess and not desktop:
        return diag.Skip("no XDG session variables set")
    return GraphicsFinding(
        SEV_INFO, "session_type",
        f"session: XDG_SESSION_TYPE={sess or '(unset)'} "
        f"XDG_CURRENT_DESKTOP={desktop or '(unset)'}",
    )


def _check_xwayland_present(installed: dict[str, str]) -> GraphicsFinding | diag.Skip | None:
    """
    On a Wayland session, Steam and most games still render through
    XWayland. If xwayland is missing the black-window failure is trivial.
    """
    if os.environ.get("XDG_SESSION_TYPE") != "wayland":
        return diag.Skip("not a Wayland session")
    candidates = ("xwayland", "xwayland-git", "xorg-xwayland", "xorg-xwayland-git")
    if any(c in installed for c in candidates):
        return None
    return GraphicsFinding(
        SEV_ERROR, "xwayland_present",
        "session is Wayland but xwayland is not installed. X11-only games "
        "(most Steam titles) will fail to present.",
        "Install `xorg-xwayland`.",
    )


def _check_explicit_sync_protocol(
    gpu_vendors: list[str],
) -> GraphicsFinding | diag.Skip | None:
    """
    NVIDIA + Wayland XWayland rendering requires the compositor to
    advertise the `linux-drm-syncobj-v1` protocol — the actual
    wl_registry global is `wp_linux_drm_syncobj_manager_v1` — or the
    older `zwp_linux_explicit_synchronization_v1`. Without it XWayland
    falls back to implicit sync, which is known-broken on NVIDIA —
    producing black windows for most Steam games.

    We probe via `wayland-info`, which reads the compositor's advertised
    globals. If the tool isn't installed we can't check — emit nothing
    rather than a false positive. The substring match has to be the
    *registry* global name, not the protocol-document name: a probe for
    the bare `wp_linux_drm_syncobj_v1` string never matches because no
    such global exists.
    """
    if "nvidia" not in gpu_vendors:
        return diag.Skip(NO_NVIDIA)
    if os.environ.get("XDG_SESSION_TYPE") != "wayland":
        return diag.Skip("not a Wayland session")
    r = _run(["wayland-info"])
    if r is None or r.returncode != 0:
        return diag.Skip("wayland-info unavailable")
    text = r.stdout
    if ("wp_linux_drm_syncobj_manager_v1" in text
            or "zwp_linux_explicit_synchronization_v1" in text):
        return None
    return GraphicsFinding(
        SEV_ERROR, "explicit_sync_protocol",
        "Wayland compositor does not advertise wp_linux_drm_syncobj_manager_v1 "
        "(nor the legacy zwp_linux_explicit_synchronization_v1). On NVIDIA, "
        "XWayland clients (Steam games) render black without explicit sync. "
        "This is the single most common cause of Steam black-window on "
        "NVIDIA+Wayland.",
        "Update the compositor to a version that supports the explicit-sync "
        "protocol, or run games via gamescope "
        "(`gamescope -w W -h H -- %command%` in Steam launch options) to "
        "bypass the compositor's XWayland path.",
    )


_STEAM_CONFIG_PATHS = (
    Path.home() / ".local/share/Steam/config/config.vdf",
    Path.home() / ".steam/steam/config/config.vdf",
)


def _check_steam_gpu_accel() -> GraphicsFinding | diag.Skip | None:
    """
    Steam client web views (store, library, friends) render black on
    NVIDIA+Wayland in Steam 1.0.0.85+ when GPUAccelerationEnabled is on.
    Orthogonal to game rendering — games can be fine while the store is
    black, and vice versa. Informational; we don't know the user's exact
    build, but flag when enabled so it's a testable lever.
    """
    for path in _STEAM_CONFIG_PATHS:
        text = _read_text(path)
        if text is None:
            continue
        m = re.search(r'"GPUAccelerationEnabled"\s+"(\d)"', text)
        if not m:
            return None
        if m.group(1) != "1":
            return None
        return GraphicsFinding(
            SEV_WARN, "steam_gpu_accel",
            "Steam client GPU-accelerated web views are enabled. Known to "
            "render black on NVIDIA+Wayland in recent Steam builds (client "
            "store/library only: separate from game-window rendering).",
            "Steam → Settings → Interface → uncheck "
            "'Enable GPU accelerated rendering in web views', then restart "
            "Steam.",
        )
    return diag.Skip("Steam config not found")


def _check_mesa_llvm_symbols() -> GraphicsFinding | None:
    """
    mesa's libgallium (and other libLLVM consumers) must resolve every
    `LLVMInitialize*@LLVM_x.y` symbol against the installed libLLVM. A
    self-built libLLVM rebuilt with a reduced LLVM_TARGETS_TO_BUILD that dropped
    a backend mesa links unconditionally (AMDGPU/radeonsi, host-CPU/llvmpipe)
    leaves those references dangling → mesa EGL/GL fails to load → the whole
    desktop black-screens even though the kernel/KMS are healthy.

    Reuses the toolchain stage's post-install symbol fact
    (`toolchain_safety.check_installed_consumer_symbols`) so there is exactly one
    symbol differ. Read-only; returns None when no consumer links libLLVM or all
    resolve. This is the one-line self-diagnosis for the
    "rebuilt toolchain, now black screen" failure mode.
    """
    from sysforge.primitives import toolchain_safety

    # Graphics consumers only (brick-class). Since 3.5.0-B14 the fact also
    # covers non-graphics consumers (lldb, bpftool, …), which `doctor
    # --toolchain` reports instead; a broken debugger is not a black screen.
    findings = [
        f for f in toolchain_safety.check_installed_consumer_symbols() if f.is_brick
    ]
    if not findings:
        return None
    f = findings[0]
    extra = f" ({len(findings)} consumers affected)" if len(findings) > 1 else ""
    return GraphicsFinding(SEV_ERROR, "mesa_llvm_symbols", f.message + extra, f.remediation)


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------

def check_system_graphics(
    config,
    *,
    gpu_vendors: list[str] | None = None,
) -> diag.AxisResult:
    """
    Run all system graphics probes and return their findings plus the
    ran/skipped roster (3.1.0-F1). `gpu_vendors` should be passed by the
    caller (doctor.py already has the detected list from `_read_gpu_vendors`);
    if None, vendor-gated checks are recorded as skipped.

    Findings are returned in a stable order — callers render them verbatim.
    """
    del config  # reserved for future, e.g. user-configured skips
    gvendors = gpu_vendors or []
    installed = pacman.get_all_installed_packages()

    roster = diag.Roster()
    findings: list[GraphicsFinding] = []

    def _add(check_id: str, result) -> None:
        f = diag.record(roster, check_id, result)
        if f is not None:
            findings.append(f)

    _add("session_type", _check_session_type())
    _add("xwayland_present", _check_xwayland_present(installed))
    _add("multilib_enabled", _check_multilib_enabled(gvendors, installed))
    # GPU-agnostic: mesa's libgallium links libLLVM regardless of vendor, so a
    # broken system libLLVM after a toolchain rebuild bricks the desktop on any
    # GPU. Self-diagnoses the "rebuilt toolchain → black screen" failure mode.
    _add("mesa_llvm_symbols", _check_mesa_llvm_symbols())

    nvidia = "nvidia" in gvendors
    _add("nvidia_module_loaded",
         _check_nvidia_module_loaded(gvendors) if nvidia else diag.Skip(NO_NVIDIA))
    _add("nvidia_modeset", _check_nvidia_modeset() if nvidia else diag.Skip(NO_NVIDIA))
    _add("nvidia_fbdev", _check_nvidia_fbdev() if nvidia else diag.Skip(NO_NVIDIA))
    _add("nvidia_driver_skew",
         _check_nvidia_driver_skew() if nvidia else diag.Skip(NO_NVIDIA))
    _add("explicit_sync_protocol",
         _check_explicit_sync_protocol(gvendors) if nvidia else diag.Skip(NO_NVIDIA))

    _add("steam_gpu_accel", _check_steam_gpu_accel())

    # 3.2.0-F10: on demand, the same mesa smoke probes the post-install path
    # runs — ungated by the install trigger, since the user asked.
    if any(is_mesa_family(n) and not n.startswith("lib32-") for n in installed):
        from sysforge.primitives import mesa_smoke
        smoke = mesa_smoke.run_smoke()
        findings.extend(smoke.findings)
        if smoke.roster is not None:
            roster.merge(smoke.roster)

    return diag.AxisResult(findings, roster)

# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""
extras.py — which installed packages this machine does not need, and which
optional ones are useful (4.1.0-F7, 4.1.0-F8).

The rules behind ``sysforge extras``. Each stack (graphics, desktop, toolchain,
kernel) turns the local package data into one :class:`StackExtras` with three
groups:

* **not needed**: a fact rules the package out (the hardware, the config, what
  is installed) and removing it breaks no dependency. Never a guess, so the
  desktop has none.
* **optional**: installed, and nothing installed stops working without it.
* **suggested**: not installed, and fits this machine.

Vulkan drivers are judged by their manifest's file name, never the package
name, so ``-git`` builds classify the same, and a mesa build that bundles every
driver is never listed: it holds the one in use.

"Required by" is not the test for removable: ``steam`` depends on
``vulkan-driver``, which every Vulkan driver provides, so it "requires" all of
them. :func:`removable` asks whether each dependency still holds once the whole
set is gone, and :func:`plan_removal` has pacman confirm it (print only).

The rules are pure functions over :class:`PackageData` and what was read;
only ``read_*`` and :func:`plan_removal` touch the system, all read-only.

Public API:
    PackageData, Hardware, KernelFacts, Extra, Removal, StackExtras
    read_packages() -> PackageData
    read_hardware() -> Hardware
    removable(candidates, data) -> set[str]
    plan_removal(names) -> Removal
    graphics_extras(data, hw) -> StackExtras
    desktop_extras(data, *, current, groups, root) -> StackExtras
    read_sync_groups() -> dict[str, set[str]]
    toolchain_extras(data, *, builds_llvm) -> StackExtras
    read_builds_llvm() -> bool | None
    kernel_extras(data, facts) -> StackExtras
    read_kernel_facts() -> KernelFacts
"""
from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from sysforge.primitives import config, pacman, paths, run
from sysforge.primitives.build_state import BuildState
from sysforge.primitives.graphics_stack import graphics_packages
from sysforge.primitives.hardware_probe import detect_host_arch, parse_gpu_vendors

_FIELDS = ("%BASE%", "%DEPENDS%", "%PROVIDES%", "%OPTDEPENDS%", "%DESC%")
_DEP_SPLIT = re.compile(r"[<>=]")


# ---------------------------------------------------------------------------
# Inputs
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class PackageData:
    """The installed packages, as the local DB describes them."""

    fields: dict[str, dict[str, list[str]]]
    files: dict[str, list[str]]
    versions: dict[str, str]

    def depends(self, name: str) -> list[str]:
        return [_bare(d) for d in self.fields.get(name, {}).get("%DEPENDS%", [])]

    def satisfiers(self) -> dict[str, set[str]]:
        """``{dependency name: installed packages that satisfy it}``."""
        out: dict[str, set[str]] = {}
        for name, info in self.fields.items():
            for key in (name, *map(_bare, info.get("%PROVIDES%", []))):
                out.setdefault(key, set()).add(name)
        return out

    def closure(self, name: str) -> set[str]:
        """*name* and every installed package it requires, directly or not."""
        sat = self.satisfiers()
        seen, todo = {name}, [name]
        while todo:
            for dep in self.depends(todo.pop()):
                new = sat.get(dep, set()) - seen
                seen |= new
                todo += new
        return seen


@dataclass(frozen=True)
class Hardware:
    """What the rules need to know about the machine."""

    arch: str
    gpus: tuple[str, ...]          # hardware_probe vendor tags; empty when none found
    virtual: bool | None           # None: could not tell


def _bare(dep: str) -> str:
    return _DEP_SPLIT.split(dep, maxsplit=1)[0].strip()


def read_packages() -> PackageData:
    return PackageData(pacman.get_all_package_fields(*_FIELDS),
                       pacman.get_all_package_files(),
                       pacman.get_all_installed_packages())


def read_hardware() -> Hardware:
    """The GPUs, architecture and virtualization as they are now. The recorded
    hardware profile is not used: it goes stale when a card is swapped."""
    lspci = run.probe(["lspci", "-nn"])
    gpus = tuple(parse_gpu_vendors(lspci.stdout)) if lspci.returncode == 0 else ()
    # Prints "none" (and exits 1) on real hardware.
    virt = run.probe(["systemd-detect-virt"]).stdout.strip()
    return Hardware(detect_host_arch(), gpus, virt != "none" if virt else None)


def read_sync_groups() -> dict[str, set[str]]:
    """``{group: member names}`` from the downloaded sync databases."""
    out: dict[str, set[str]] = {}
    for line in run.probe(["pacman", "-Sgg"]).stdout.splitlines():
        group, _, member = line.partition(" ")
        if member:
            out.setdefault(group, set()).add(member.strip())
    return out


# ---------------------------------------------------------------------------
# Results
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Extra:
    name: str
    reason: str


@dataclass(frozen=True)
class Removal:
    """What ``pacman -Rs`` on the not-needed set would do. ``blocked`` is
    pacman's reason when it refuses, and then nothing else is set."""

    names: tuple[str, ...]
    also_removed: tuple[str, ...] = ()
    size: int = 0
    blocked: str | None = None


@dataclass(frozen=True)
class StackExtras:
    stack: str
    subject: str                               # what was found: the GPUs, the desktop
    not_needed: tuple[Extra, ...] = ()
    undecided: str | None = None               # why nothing could be ruled out
    optional: tuple[Extra, ...] = ()
    suggested: tuple[Extra, ...] = ()
    notes: tuple[str, ...] = field(default=())


# ---------------------------------------------------------------------------
# Removal
# ---------------------------------------------------------------------------

def removable(candidates: set[str], data: PackageData) -> set[str]:
    """The *candidates* that can go together without breaking a dependency of
    any package that stays."""
    sat = data.satisfiers()
    gone = set(candidates)
    while True:
        needed = set()
        for name in data.fields.keys() - gone:
            for dep in data.depends(name):
                have = sat.get(dep, set())
                if have and have <= gone:
                    needed |= have
        if not needed:
            return gone
        gone -= needed


def plan_removal(names: list[str]) -> Removal:
    """Ask pacman what ``-Rs`` on *names* would remove. Print only: no root, no
    change."""
    names = sorted(names)
    result = run.probe(["pacman", "-Rsp", "--print-format", "%n %s", *names])
    if result.returncode != 0:
        lines = [ln.strip() for ln in result.stderr.splitlines() + result.stdout.splitlines()]
        detail = next((ln[3:] for ln in lines if ln.startswith(":: ")),
                      next((ln for ln in lines if ln), "pacman gave no reason"))
        return Removal(tuple(names), blocked=detail)
    sizes = {m[1]: int(m[2]) for m in re.finditer(r"(?m)^(\S+) (\d+)$", result.stdout)}
    return Removal(tuple(names), tuple(sorted(sizes.keys() - set(names))), sum(sizes.values()))


# ---------------------------------------------------------------------------
# Graphics
# ---------------------------------------------------------------------------

_ICD = re.compile(r"usr/share/vulkan/icd\.d/(?P<driver>[^/]+?)_icd(?:\.[^/]+)?\.json")

_ARM_ONLY = {
    "asahi": "Apple GPUs (ARM only)",
    "broadcom": "Raspberry Pi GPUs (ARM only)",
    "freedreno": "Qualcomm Adreno GPUs (ARM only)",
    "panfrost": "ARM Mali GPUs (ARM only)",
    "powervr_mesa": "PowerVR GPUs (not on x86_64)",
}
_VENDOR = {
    "radeon": ("amd", "AMD GPUs; none found"),
    "intel": ("intel", "Intel GPUs; none found"),
    "intel_hasvk": ("intel", "Intel GPUs; none found"),
    "nouveau": ("nvidia", "NVIDIA GPUs; none found"),
}
_GUEST_ONLY = {
    "virtio": "only inside a virtual machine",
    "gfxstream_vk": "only inside a virtual machine",
    "dzn": "only inside Windows (WSL)",
}

#: Installed optional graphics packages, by official name (a ``-git`` build
#: matches through its provides, a ``lib32-`` build through its 64-bit name).
GRAPHICS_OPTIONAL = {
    "gamescope": "runs a game in its own compositor, for scaling and frame limiting",
    "mangohud": "shows frame rate and temperatures over a game",
    "opencl-mesa": "OpenCL through mesa, for AMD and Intel GPUs",
    "vulkan-mesa-layers": "mesa's own Vulkan overlay and device-selection layers",
    "vulkan-validation-layers": "for developing Vulkan programs",
}
#: Extras to suggest: official name -> (GPU vendor, reason).
GRAPHICS_SUGGESTED = {
    "libva-nvidia-driver": ("nvidia", "video decoding on the GPU in programs that use VA-API"),
    "intel-media-driver": ("intel", "video decoding on Intel GPUs from Broadwell on"),
}


def _vulkan_drivers(paths: list[str]) -> set[str]:
    """The drivers whose manifests are among *paths*. One the pattern cannot
    name comes back as its path, so it counts as unknown, never as absent."""
    out = set()
    for path in paths:
        if path.startswith("usr/share/vulkan/icd.d/"):
            m = _ICD.fullmatch(path)
            out.add(m["driver"] if m else path)
    return out


def _ruled_out(driver: str, hw: Hardware) -> str | None:
    """Why this machine cannot use *driver*, or ``None`` when it may."""
    if driver in _ARM_ONLY:
        return _ARM_ONLY[driver] if hw.arch == "x86_64" else None
    if driver in _VENDOR:
        vendor, reason = _VENDOR[driver]
        return reason if vendor not in hw.gpus else None
    if driver in _GUEST_ONLY:
        return _GUEST_ONLY[driver] if hw.virtual is False else None
    return None


def _undecided(hw: Hardware) -> str | None:
    if not hw.gpus:
        return "no GPU was found (lspci), so no driver can be ruled out"
    if "other" in hw.gpus:
        return "a GPU of an unknown vendor was found, so no driver can be ruled out"
    return None


def _named(name: str, data: PackageData, table) -> str | None:
    """The *table* key that installed package *name* is, or stands in for; a
    ``lib32-`` build matches the 64-bit name."""
    provides = [_bare(p) for p in data.fields.get(name, {}).get("%PROVIDES%", [])]
    plain = (n.removeprefix("lib32-") for n in (name, *provides))
    return next((n for n in plain if n in table), None)


def graphics_extras(data: PackageData, hw: Hardware) -> StackExtras:
    stack = graphics_packages(files=data.files, fields=data.fields, versions=data.versions)
    drivers = {n: _vulkan_drivers(data.files.get(n, [])) for n in stack}
    installed_drivers = set().union(*drivers.values()) if drivers else set()

    undecided = _undecided(hw)
    ruled: dict[str, str] = {}
    if undecided is None:
        for name, own in drivers.items():
            reasons = [_ruled_out(d, hw) for d in sorted(own)]
            only_vulkan = all(r.startswith("Vulkan driver") for r in stack[name].roles)
            if own and only_vulkan and all(reasons):
                ruled[name] = "; ".join(dict.fromkeys(r for r in reasons if r))
    not_needed = removable(set(ruled), data)

    optional: dict[str, str] = {}
    for name in stack:
        if name in ruled:
            continue
        reason = None
        if drivers[name] == {"lvp"}:
            reason = "software Vulkan, a fallback when the GPU driver fails"
        elif drivers[name] == {"nouveau"} and "nvidia" in installed_drivers:
            reason = "open-source NVIDIA driver; unused while NVIDIA's own driver is loaded"
        elif key := _named(name, data, GRAPHICS_OPTIONAL):
            reason = GRAPHICS_OPTIONAL[key]
        if reason and removable({name}, data):
            optional[name] = reason + (" (32-bit)" if stack[name].lib32 else "")

    have = data.satisfiers()
    suggested = {
        name: reason for name, (vendor, reason) in GRAPHICS_SUGGESTED.items()
        if vendor in hw.gpus and name not in have
        # libva-nvidia-driver runs on NVIDIA's own driver, not on nouveau.
        and (vendor != "nvidia" or "nvidia" in installed_drivers)}

    notes = ()
    if not_needed:
        notes = ("Keep a driver if you move this disk between machines or attach "
                 "an external GPU.",)
    return StackExtras(
        "graphics", f"GPU: {', '.join(hw.gpus) or 'none found'}",
        _rows({n: ruled[n] for n in not_needed}), undecided,
        _rows(optional), _rows(suggested), notes)


def _rows(found: dict[str, str]) -> tuple[Extra, ...]:
    return tuple(Extra(n, found[n]) for n in sorted(found))


# ---------------------------------------------------------------------------
# Desktop
# ---------------------------------------------------------------------------

_SESSION = re.compile(r"usr/share/(?:wayland-sessions|xsessions)/(?P<stem>[^/]+)\.desktop")


def _sessions(data: PackageData, root: Path) -> dict[str, list[tuple[str, ...]]]:
    """``{package: desktop names of each session file it installs}``. A file
    without ``DesktopNames`` goes by its own name."""
    out: dict[str, list[tuple[str, ...]]] = {}
    for name, listed in data.files.items():
        for path in listed:
            m = _SESSION.fullmatch(path)
            if not m:
                continue
            try:
                text = (root / path).read_text(encoding="utf-8", errors="replace")
            except OSError:
                text = ""
            found = re.search(r"(?m)^DesktopNames\s*=\s*(.+)$", text)
            names = found[1].split(";") if found else [m["stem"]]
            out.setdefault(name, []).append(
                tuple(n.strip() for n in names if n.strip()))
    return out


def _current_sessions(sessions: dict[str, list[tuple[str, ...]]], current: str) -> list[str]:
    """The packages whose session is running: an exact match on the desktop
    names, else one that shares a name (GNOME Classic also calls itself GNOME)."""
    want = tuple(n.lower() for n in current.split(":") if n)
    if not want:
        return []
    lowered = {pkg: [tuple(n.lower() for n in names) for names in files]
               for pkg, files in sessions.items()}
    exact = sorted(p for p, files in lowered.items() if want in files)
    return exact or sorted(p for p, files in lowered.items()
                           if any(set(want) & set(names) for names in files))


def desktop_extras(data: PackageData, *, current: str, groups: dict[str, set[str]],
                   root: Path = Path("/")) -> StackExtras:
    """*current* is ``$XDG_CURRENT_DESKTOP``; *groups* is
    :func:`read_sync_groups`."""
    sessions = _sessions(data, root)
    if not sessions:
        return StackExtras("desktop", "no desktop session is installed")
    running = _current_sessions(sessions, current)
    chosen = running or sorted(sessions)
    notes = ()
    if not running and len(chosen) > 1:
        notes = ("Could not tell which desktop is in use, so all of them count as needed.",)

    sat = data.satisfiers()
    core = set().union(*(data.closure(p) for p in chosen))
    graphics = set(graphics_packages(files=data.files, fields=data.fields,
                                     versions=data.versions))
    optional: dict[str, str] = {}
    suggested: dict[str, str] = {}

    for pkg in chosen:
        for line in data.fields[pkg].get("%OPTDEPENDS%", []):
            dep, _, reason = line.partition(":")
            dep, reason = _bare(dep), reason.strip() or f"optional for {pkg}"
            if dep not in sat:
                suggested.setdefault(dep, reason)
            for name in sat.get(dep, ()):
                optional.setdefault(name, reason)

        # The desktop's own group in the repos holds the members its session
        # package does not mention at all.
        own = {pkg, *(_bare(p) for p in data.fields[pkg].get("%PROVIDES%", []))}
        for members in groups.values():
            if not own & members:
                continue
            for member in members:
                for name in sat.get(member, ()):
                    desc = data.fields[name].get("%DESC%") or [f"part of {pkg}'s group"]
                    optional.setdefault(name, desc[0])

    if running:
        for pkg in sessions.keys() - core:
            optional[pkg] = "another desktop session; not the one you are using"

    # Graphics packages have their own section; the rest must be removable.
    optional = {n: r for n, r in optional.items()
                if n not in core and (n in sessions or n not in graphics)
                and removable({n}, data)}
    label = ", ".join(dict.fromkeys(
        names[0] for p in chosen for names in sessions[p] if names))
    return StackExtras("desktop", f"{label} ({', '.join(chosen)})",
                       optional=_rows(optional), suggested=_rows(suggested), notes=notes)


# ---------------------------------------------------------------------------
# Toolchain
# ---------------------------------------------------------------------------

#: Installed optional toolchain packages, by official name.
TOOLCHAIN_OPTIONAL = {
    "libc++": "for programs built with clang's -stdlib=libc++",
    "lldb": "LLVM's debugger, the counterpart of gdb",
    "llvm-bolt": "optimizes a finished program from a profile; nothing runs it for you",
    "offload": "runs OpenMP code on a GPU, for programs built with -fopenmp-targets",
    "openmp": "runs programs clang builds with -fopenmp",
    "polly": "extra loop optimizations in clang, used only when a build asks for them",
    "wasi-compiler-rt": "for compiling C to WebAssembly with clang",
    "wasi-libc++": "for compiling C++ to WebAssembly with clang",
}
#: What only an LLVM build uses: official name -> (the package that gives it
#: another use, reason).
TOOLCHAIN_LEFTOVERS = {
    "llvm-pgo-data": (None, "only used to build LLVM, which is not built here"),
    # clang links a WebAssembly program with wasi-compiler-rt.
    "wasi-libc": ("wasi-compiler-rt",
                  "left from building LLVM; compiling for WebAssembly also needs wasi-compiler-rt"),
}


def _load(path: Path) -> dict:
    return tomllib.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def read_builds_llvm() -> bool | None:
    """Whether LLVM is built on this machine: by the toolchain stage, or by
    ``update`` because a source build of it is tracked. ``None`` when a file
    that says so cannot be read."""
    try:
        toolchain = _load(paths.TOOLCHAIN_PATH)
        repo_mode = config.resolve_repo_mode(_load(paths.PACKAGES_PATH).get("build"))
        tracked = BuildState(paths.resolve_state_dir(provision=False)[0]).all_packages()
    except (OSError, ValueError, RuntimeError):
        return None
    stage = (toolchain.get("enabled", False) and toolchain.get("compiler") == "llvm"
             and not toolchain.get("skip_build", False)
             and (toolchain.get("pgo", True) or repo_mode == config.REPO_MODE_SOURCE))
    return bool(stage) or any(
        e.get("pkgbase") in ("llvm", "llvm-git") and e.get("build_mode") != "pacman"
        for e in tracked.values())


def toolchain_extras(data: PackageData, *, builds_llvm: bool | None) -> StackExtras:
    """*builds_llvm* is :func:`read_builds_llvm`."""
    sat = data.satisfiers()
    compilers = [f"{n} {data.versions[n]}" for c in ("clang", "gcc")
                 for n in sorted(sat.get(c, ())) if n in data.versions]
    ruled: dict[str, str] = {}
    optional: dict[str, str] = {}
    for name in data.fields:
        if key := _named(name, data, TOOLCHAIN_LEFTOVERS):
            other_use, reason = TOOLCHAIN_LEFTOVERS[key]
            if builds_llvm is False and other_use not in sat:
                ruled[name] = reason
        elif (key := _named(name, data, TOOLCHAIN_OPTIONAL)) and removable({name}, data):
            optional[name] = TOOLCHAIN_OPTIONAL[key]
    left = any(_named(n, data, TOOLCHAIN_LEFTOVERS) for n in data.fields)
    undecided = ("sysforge's config or state could not be read, so what an LLVM build "
                 "left behind can't be told" if builds_llvm is None and left else None)
    return StackExtras(
        "toolchain", ", ".join(compilers) or "no compiler is installed",
        _rows({n: ruled[n] for n in removable(set(ruled), data)}), undecided,
        _rows(optional))


# ---------------------------------------------------------------------------
# Kernel
# ---------------------------------------------------------------------------

#: Named here, judged in :func:`kernel_extras`.
KERNEL_OPTIONAL = ("scx-scheds", "wireless-regdb")
_REGDB = "sets the Wi-Fi channels and power your country allows"

_KERNEL_IMAGE = re.compile(r"usr/lib/modules/(?P<release>[^/]+)/vmlinuz")
_KERNEL_HEADERS = re.compile(r"usr/lib/modules/(?P<release>[^/]+)/build/Makefile")


@dataclass(frozen=True)
class KernelFacts:
    releases: frozenset[str]       # kernels on the disk, and the running one
    dkms: bool                     # a DKMS module's source is installed
    sched_ext: bool                # the running kernel can load CPU schedulers
    wifi: bool


def read_kernel_facts(root: Path = Path("/"), running: str | None = None) -> KernelFacts:
    """Read from the disk, not the package files, so a kernel or a DKMS module
    installed by hand counts too."""
    modules = root / "usr/lib/modules"
    found = {p.parent.name for pattern in ("*/vmlinuz", "*/kernel")
             for p in modules.glob(pattern)}
    if found:
        found.add(running or os.uname().release)
    return KernelFacts(
        frozenset(found),
        dkms=any((root / "usr/src").glob("*/dkms.conf")),
        sched_ext=(root / "sys/kernel/sched_ext").is_dir(),
        wifi=any((root / "sys/class/net").glob("*/phy80211")))


def _releases(data: PackageData, pattern: re.Pattern[str]) -> dict[str, set[str]]:
    """``{package: the kernel releases its files match *pattern* for}``."""
    out: dict[str, set[str]] = {}
    for name, files in data.files.items():
        for path in files:
            if path.startswith("usr/lib/modules/") and (m := pattern.fullmatch(path)):
                out.setdefault(name, set()).add(m["release"])
    return out


def kernel_extras(data: PackageData, facts: KernelFacts) -> StackExtras:
    """*facts* is :func:`read_kernel_facts`."""
    kernels = sorted(_releases(data, _KERNEL_IMAGE))
    headers = _releases(data, _KERNEL_HEADERS)
    ruled: dict[str, str] = {}
    optional: dict[str, str] = {}
    for name, releases in headers.items():
        if not releases & facts.releases:
            ruled[name] = f"headers for {', '.join(sorted(releases))}, which is not installed"
        elif not facts.dkms:
            optional[name] = ("for building kernel modules yourself; no DKMS module that "
                              "needs it is installed")
    undecided = None
    if not facts.releases:
        ruled = {}
        if headers:
            undecided = "no kernel was found, so no headers can be ruled out"

    for name in data.fields:
        key = _named(name, data, KERNEL_OPTIONAL)
        if key == "scx-scheds":
            optional[name] = "CPU schedulers you can load at run time" + (
                "" if facts.sched_ext else "; the running kernel does not support them")
        elif key == "wireless-regdb" and not facts.wifi:
            optional[name] = f"{_REGDB}; no Wi-Fi device was found"
    suggested = {}
    if facts.wifi and "wireless-regdb" not in data.satisfiers():
        suggested["wireless-regdb"] = _REGDB
    return StackExtras(
        "kernel", ", ".join(kernels) or "no kernel package is installed",
        _rows({n: ruled[n] for n in removable(set(ruled), data)}), undecided,
        _rows({n: r for n, r in optional.items() if removable({n}, data)}), _rows(suggested))

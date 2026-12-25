# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""
advise.py — which installed packages this machine does not need, and which
optional ones are useful (4.1.0-F7).

The rules behind ``sysforge advise``. Each stack (graphics, desktop) turns the
local package data into one :class:`StackAdvice` with three groups:

* **not needed**: the hardware rules the package out and removing it breaks no
  dependency. Never a guess, so the desktop has none.
* **optional**: installed, and nothing installed stops working without it.
* **suggested**: not installed, and fits this machine.

Vulkan drivers are judged by their manifest's file name, never the package
name, so ``-git`` builds classify the same, and a mesa build that bundles every
driver is never listed: it holds the one in use.

"Required by" is not the test for removable: ``steam`` depends on
``vulkan-driver``, which every Vulkan driver provides, so it "requires" all of
them. :func:`removable` asks whether each dependency still holds once the whole
set is gone, and :func:`plan_removal` has pacman confirm it (print only).

The rules are pure functions over :class:`PackageData` and :class:`Hardware`;
only ``read_*`` and :func:`plan_removal` touch the system, all read-only.

Public API:
    PackageData, Hardware, Advice, Removal, StackAdvice
    read_packages() -> PackageData
    read_hardware() -> Hardware
    removable(candidates, data) -> set[str]
    plan_removal(names) -> Removal
    graphics_advice(data, hw) -> StackAdvice
    desktop_advice(data, *, current, groups, root) -> StackAdvice
    read_sync_groups() -> dict[str, set[str]]
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from sysforge.primitives import pacman, run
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
class Advice:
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
class StackAdvice:
    stack: str
    subject: str                               # what was found: the GPUs, the desktop
    not_needed: tuple[Advice, ...] = ()
    undecided: str | None = None               # why nothing could be ruled out
    optional: tuple[Advice, ...] = ()
    suggested: tuple[Advice, ...] = ()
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


def graphics_advice(data: PackageData, hw: Hardware) -> StackAdvice:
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
    return StackAdvice(
        "graphics", f"GPU: {', '.join(hw.gpus) or 'none found'}",
        _rows({n: ruled[n] for n in not_needed}), undecided,
        _rows(optional), _rows(suggested), notes)


def _rows(found: dict[str, str]) -> tuple[Advice, ...]:
    return tuple(Advice(n, found[n]) for n in sorted(found))


# ---------------------------------------------------------------------------
# Desktop
# ---------------------------------------------------------------------------

_SESSION = re.compile(r"usr/share/(?:wayland-sessions|xsessions)/(?P<stem>[^/]+)\.desktop")


def _sessions(data: PackageData, root: Path) -> dict[str, list[tuple[str, ...]]]:
    """``{package: desktop names of each session file it installs}``. A file
    without ``DesktopNames`` goes by its own name."""
    out: dict[str, list[tuple[str, ...]]] = {}
    for name, paths in data.files.items():
        for path in paths:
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


def desktop_advice(data: PackageData, *, current: str, groups: dict[str, set[str]],
                   root: Path = Path("/")) -> StackAdvice:
    """*current* is ``$XDG_CURRENT_DESKTOP``; *groups* is
    :func:`read_sync_groups`."""
    sessions = _sessions(data, root)
    if not sessions:
        return StackAdvice("desktop", "no desktop session is installed")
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
    return StackAdvice("desktop", f"{label} ({', '.join(chosen)})",
                       optional=_rows(optional), suggested=_rows(suggested), notes=notes)

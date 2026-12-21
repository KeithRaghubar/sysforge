# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""
graphics_stack.py — which installed packages are the graphics stack, and what
each one does (4.1.0-F2).

The one definition of "the graphics stack", shared by ``sysforge graphics``,
``doctor pkg --graphics`` and the mesa smoke hint. A package is in it only when
it has a graphics *role*; a library mesa merely links (LLVM, zstd, glibc) has
none, so reverting graphics never touches the compiler.

Roles come from what a package installs, never from a list of package names,
so ``-git``, ``-sysforge``-renamed and third-party builds classify the same as
the repo packages:

* **Path rules** (``_PATH_RULES``): a Vulkan ICD manifest makes a Vulkan
  driver, ``libvulkan.so.1`` the loader, a ``*_dri.so`` or ``libgallium`` an
  OpenGL/EGL driver, and so on. ``usr/lib`` and ``usr/lib32`` share one rule.
* **Kernel driver**: a package whose kernel modules are *all* GPU modules
  (``nvidia-open``), or a DKMS source tree under ``usr/src/nvidia-*``. The
  stock kernel also ships ``amdgpu.ko``, but next to thousands of others.
* **Compositor**: a package that ships a ``usr/bin`` program and either needs
  ``libinput`` plus a seat or display library (``libseat``/``seatd``,
  ``libdisplay-info``), or builds on a library that does (wlroots,
  aquamarine). Only something that drives outputs and input devices itself
  needs both; a Wayland client that reads input devices (``qt6-base``,
  an on-screen display) needs only ``libinput``. A Rust compositor need not
  link ``libwayland-server`` at all, so that is not the test.
* **lib32 twin**: ``lib32-X`` with no role file of its own (``lib32-egl-wayland``
  ships only the library; the manifest is in ``egl-wayland``) takes X's roles.
* **Split sibling**: a package sharing ``%BASE%`` with a graphics package
  (``wayland-docs``) rides along as ``part of <base>``, so a revert never
  strands half a split set.

A package is ``lib32`` when it is named ``lib32-*`` or all its role files are
under ``usr/lib32``; its roles then read ``"<role> (32-bit)"``.

Public API:
    ROLE_ORDER: tuple[str, ...]
    GraphicsPackage(name, version, roles, lib32)
    graphics_packages(*, files=None, fields=None, versions=None) -> dict[str, GraphicsPackage]
    graphics_stack_names() -> set[str]
    sort_key(pkg) -> tuple[int, str]
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from sysforge.primitives import pacman

ROLE_ORDER: tuple[str, ...] = (
    "compositor", "Wayland session", "XWayland", "X server", "Wayland",
    "OpenGL/EGL driver", "EGL vendor", "EGL platform", "GL dispatch (glvnd)", "GBM",
    "Vulkan driver", "Vulkan loader", "Vulkan layer", "VA-API driver", "VA-API runtime",
    "VDPAU driver", "VDPAU runtime", "DRM", "Kernel driver",
)
_RANK = {role: i for i, role in enumerate(ROLE_ORDER)}
_LIB32_SUFFIX = " (32-bit)"
_SIBLING_PREFIX = "part of "

# One pattern covers usr/lib and usr/lib32; the path's prefix says which.
_LIB = r"usr/lib(?:32)?/"
_PATH_RULES: tuple[tuple[str, str], ...] = (
    ("Wayland session", r"usr/share/wayland-sessions/[^/]+\.desktop"),
    ("XWayland", r"usr/bin/Xwayland"),
    ("X server", r"usr/bin/Xorg|usr/lib/Xorg"),
    ("Wayland", _LIB + r"libwayland-client\.so\.0"),
    ("OpenGL/EGL driver",
     _LIB + r"(?:libgallium-[^/]*\.so|dri/[^/]+_dri\.so|libGLX_(?:mesa|nvidia)\.so\.0)"),
    ("EGL vendor", r"usr/share/glvnd/egl_vendor\.d/[^/]+\.json"),
    ("EGL platform", r"usr/share/egl/egl_external_platform\.d/[^/]+\.json"),
    ("GL dispatch (glvnd)", _LIB + r"lib(?:EGL\.so\.1|GL\.so\.1|GLX\.so\.0|OpenGL\.so\.0)"),
    ("GBM", _LIB + r"(?:libgbm\.so\.1|gbm/[^/]+_gbm\.so)"),
    ("Vulkan driver", r"usr/share/vulkan/icd\.d/[^/]+\.json"),
    ("Vulkan loader", _LIB + r"libvulkan\.so\.1"),
    ("Vulkan layer", r"usr/share/vulkan/(?:implicit|explicit)_layer\.d/[^/]+\.json"),
    ("VA-API driver", _LIB + r"dri/[^/]+_drv_video\.so"),
    ("VA-API runtime", _LIB + r"libva\.so\.2"),
    # libvdpau_trace is libvdpau's own call tracer, not a driver.
    ("VDPAU driver", _LIB + r"vdpau/libvdpau_(?!trace)[^/]+\.so[^/]*"),
    ("VDPAU runtime", _LIB + r"libvdpau\.so\.1"),
    ("DRM", _LIB + r"libdrm\.so\.2"),
    ("Kernel driver", r"usr/src/nvidia-[^/]+/.+"),
)
# A whole system owns ~800k paths; the prefix test discards nearly all of them
# before the one combined match. Every rule's path starts with one of these.
_PREFIXES = (
    "usr/lib/lib", "usr/lib32/lib", "usr/lib/dri/", "usr/lib32/dri/", "usr/lib/gbm/",
    "usr/lib32/gbm/", "usr/lib/vdpau/", "usr/lib32/vdpau/", "usr/lib/Xorg", "usr/lib/modules/",
    "usr/share/vulkan/", "usr/share/glvnd/", "usr/share/egl/", "usr/share/wayland-sessions/",
    "usr/bin/X", "usr/src/nvidia-",
)
_PATH_RE = re.compile("|".join(
    f"(?P<r{i}>{pattern})" for i, (_, pattern) in enumerate(_PATH_RULES)))
_ROLE_OF_GROUP = {f"r{i}": role for i, (role, _) in enumerate(_PATH_RULES)}

_KERNEL_MODULE = re.compile(r"usr/lib/modules/[^/]+/.+/(?P<base>[^/]+\.ko(?:\.[^/]+)?)")
_GPU_MODULE = re.compile(r"(?:nvidia|amdgpu|i915|xe|nouveau|radeon)(?:[-_][^/]*)?\.ko(?:\.[^/]+)?")

_DEP_SPLIT = re.compile(r"[<>=]")
_SEAT_OR_DISPLAY = frozenset({"libdisplay-info", "libseat", "seatd"})


@dataclass(frozen=True)
class GraphicsPackage:
    name: str
    version: str
    roles: tuple[str, ...]  # ordered by ROLE_ORDER, deduped, suffixed when lib32
    lib32: bool


def _bare(dep: str) -> str:
    """``libseat.so=1-64`` -> ``libseat.so``."""
    return _DEP_SPLIT.split(dep, maxsplit=1)[0].strip()


def _unso(name: str) -> str:
    """``libseat.so`` -> ``libseat``: a soname dep names its library."""
    return name[:-3] if name.endswith(".so") else name


def _path_roles(paths: list[str]) -> tuple[set[str], bool]:
    """Roles from the path rules plus the kernel-module rule, and whether every
    hit was under ``usr/lib32``."""
    roles: set[str] = set()
    hits = lib32_hits = 0
    modules: list[str] = []
    for path in paths:
        if not path.startswith(_PREFIXES):
            continue
        m = _KERNEL_MODULE.fullmatch(path)
        if m:
            modules.append(m.group("base"))
            continue
        hit = _PATH_RE.fullmatch(path)
        if hit and hit.lastgroup:
            roles.add(_ROLE_OF_GROUP[hit.lastgroup])
            hits += 1
            lib32_hits += path.startswith("usr/lib32/")
    if modules and all(_GPU_MODULE.fullmatch(base) for base in modules):
        roles.add("Kernel driver")
        hits += 1
    return roles, bool(hits) and hits == lib32_hits


def _ordered(roles: set[str], lib32: bool) -> tuple[str, ...]:
    suffix = _LIB32_SUFFIX if lib32 else ""
    return tuple(r + suffix for r in sorted(roles, key=_RANK.__getitem__))


def graphics_packages(
    *,
    files: dict[str, list[str]] | None = None,
    fields: dict[str, dict[str, list[str]]] | None = None,
    versions: dict[str, str] | None = None,
) -> dict[str, GraphicsPackage]:
    """Every installed package with a graphics role, keyed by name.

    *files*, *fields* and *versions* are :func:`pacman.get_all_package_files`,
    :func:`pacman.get_all_package_fields` (``%BASE%``, ``%DEPENDS%``,
    ``%PROVIDES%``) and :func:`pacman.get_all_installed_packages` output, read
    from the local DB when omitted.
    """
    if files is None:
        files = pacman.get_all_package_files()
    if fields is None:
        fields = pacman.get_all_package_fields("%BASE%", "%DEPENDS%", "%PROVIDES%")
    if versions is None:
        versions = pacman.get_all_installed_packages()

    providers: dict[str, str] = {}
    for name in sorted(fields):
        for prov in fields[name].get("%PROVIDES%", []):
            providers.setdefault(_bare(prov), name)

    def _satisfiers(name: str) -> set[str]:
        out: set[str] = set()
        for dep in fields.get(name, {}).get("%DEPENDS%", []):
            raw = _bare(dep)
            sat = raw if raw in fields else providers.get(raw)
            if sat:
                out.add(sat)
        return out

    reach_memo: dict[str, set[str]] = {}

    def _reach(name: str) -> set[str]:
        """Names *name*'s direct depends satisfy, sonames reduced to the library."""
        if name in reach_memo:
            return reach_memo[name]
        out = {_unso(_bare(d)) for d in fields.get(name, {}).get("%DEPENDS%", [])}
        for sat in _satisfiers(name):
            out.add(sat)
            out.update(_unso(_bare(p)) for p in fields[sat].get("%PROVIDES%", []))
        reach_memo[name] = out
        return out

    def _has_bin(name: str) -> bool:
        return any(p.startswith("usr/bin/") for p in files.get(name, ()))

    def _drives_outputs(name: str) -> bool:
        reach = _reach(name)
        return "libinput" in reach and bool(reach & _SEAT_OR_DISPLAY)

    def _is_compositor(name: str) -> bool:
        # Dependency test first: it rules out nearly every package without
        # scanning its file list for a program.
        backed = _drives_outputs(name) or any(
            _drives_outputs(s) and not _has_bin(s) for s in _satisfiers(name))
        return backed and _has_bin(name)

    base_roles: dict[str, set[str]] = {}
    lib32: dict[str, bool] = {}
    for name in set(files) | set(fields):
        roles, all_lib32 = _path_roles(files.get(name, []))
        if _is_compositor(name):
            roles.add("compositor")
        if roles:
            base_roles[name] = roles
            lib32[name] = name.startswith("lib32-") or all_lib32

    for name in set(files) | set(fields):
        if name in base_roles or not name.startswith("lib32-"):
            continue
        rest = name.removeprefix("lib32-")
        twin = rest if rest in base_roles else providers.get(rest)
        if twin in base_roles and not lib32[twin]:
            base_roles[name] = set(base_roles[twin])
            lib32[name] = True

    out = {
        name: GraphicsPackage(name, versions.get(name, ""), _ordered(roles, lib32[name]),
                              lib32[name])
        for name, roles in base_roles.items()
    }

    def _base(name: str) -> str:
        base = fields.get(name, {}).get("%BASE%") or []
        return base[0] if base else name

    graphics_bases = {_base(name) for name in out}
    for name in set(files) | set(fields):
        if name not in out and _base(name) in graphics_bases:
            out[name] = GraphicsPackage(name, versions.get(name, ""),
                                        (_SIBLING_PREFIX + _base(name),),
                                        name.startswith("lib32-"))
    return out


def graphics_stack_names() -> set[str]:
    """Names of every installed package with a graphics role."""
    return set(graphics_packages())


def sort_key(pkg: GraphicsPackage) -> tuple[int, str]:
    """Display order: first role's place in :data:`ROLE_ORDER`, then name.
    Split siblings (``part of …``) sort last."""
    first = pkg.roles[0].removesuffix(_LIB32_SUFFIX) if pkg.roles else ""
    return _RANK.get(first, len(ROLE_ORDER)), pkg.name

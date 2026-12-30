# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""graphics_cmd.py — ``sysforge graphics list | check | drivers | revert-to-stock`` (4.1.0-F2, F3).

The graphics stack is every installed package with a graphics role, as
``primitives/graphics_stack.py`` finds it from the files each one installs. This
namespace puts the three things a user does with it in one place:

* ``list`` — the inventory: each package, its version, whether sysforge built it
  and what it does (compositor, Vulkan driver, …).
* ``check`` — graphics health: doctor's ``graphics`` axis (plus ``gfxperf`` with
  ``--perf``) and the depends + ABI walk over the stack, through
  ``doctor.run_graphics_check``; no checks of its own.
* ``drivers`` — the mesa gallium/Vulkan drivers the next mesa build keeps
  under ``[mesa] filter_drivers``, where each list comes from, and how the
  installed source-built mesa's recorded lists differ (4.1.0-F3). Read-only:
  the decision is ``mesa_drivers.explain_mesa_drivers``, the same resolution
  the build uses.
* ``revert-to-stock`` — every source-built package in the stack back to the
  repo build. Only target selection is new: planning, the prompt and the
  revert itself are ``revert-to-stock``'s own, from ``verbs/shared.py``.
"""
from __future__ import annotations

from pathlib import Path

from sysforge import doctor, log
from sysforge.primitives.paths import resolve_state_dir
from sysforge.primitives import config, journal, json_out, mesa_drivers, pacman, render
from sysforge.primitives.build_state import BuildState
from sysforge.primitives.graphics_stack import GraphicsPackage, graphics_packages, sort_key
from sysforge.primitives.paths import SYSFORGE_TOML_PATH
from sysforge.primitives.profile import is_mesa_pkgbase
from sysforge.verbs.base import ExecResult, PreCheckResult, Verb, VerbGroup
from sysforge.verbs.shared import (
    plan_revert,
    resolve_repo_stock,
    revert_recovery,
    run_revert,
    skip_blocked_reverts,
)

_log = log.get_logger("GRAPHICS")

_STOCK = "stock"


def _build_mode(entries: dict, name: str) -> str:
    """The recorded build mode, or ``stock`` for an untracked / pacman package."""
    mode = (entries.get(name) or {}).get("build_mode")
    return mode if mode and mode != "pacman" else _STOCK


def source_built_graphics(bs: BuildState, pkgs: dict[str, GraphicsPackage]) -> list[str]:
    """Names in *pkgs* that sysforge built (``build_mode`` set and not
    ``pacman``), sorted."""
    entries = bs.all_packages()
    return sorted(n for n in pkgs if _build_mode(entries, n) != _STOCK)


# ---------------------------------------------------------------------------
# graphics list
# ---------------------------------------------------------------------------

def cmd_graphics_list(args) -> int:
    state_dir, _ = resolve_state_dir(getattr(args, "state_dir", None))
    entries = BuildState(state_dir).all_packages()
    pkgs = sorted(graphics_packages().values(), key=sort_key)
    rows = [(p, _build_mode(entries, p.name)) for p in pkgs]
    built = sum(mode != _STOCK for _, mode in rows)
    if getattr(args, "source_built", False):
        rows = [(p, mode) for p, mode in rows if mode != _STOCK]

    if json_out.requested(args):
        json_out.emit("graphics-list", {"packages": [
            {"name": p.name, "version": p.version, "build_mode": mode,
             "roles": list(p.roles), "lib32": p.lib32}
            for p, mode in rows]})
        return 0

    table = [("PACKAGE", "VERSION", "BUILD", "ROLE")]
    table += [(p.name, p.version, mode, ", ".join(p.roles)) for p, mode in rows]
    widths = [max(len(r[i]) for r in table) for i in range(3)]
    for i, row in enumerate(table):
        if i == 0:
            _log.ui(log.bold("  ".join(
                c.ljust(widths[j]) if j < 3 else c for j, c in enumerate(row))))
            continue
        name, version, mode, roles = row
        _log.ui(f"{name:<{widths[0]}}  {version:<{widths[1]}}  "
                f"{render.status(mode, widths[2])}  {roles}")
    footer = f"graphics: {len(pkgs)} package(s), {built} source-built."
    if built:
        footer += " `sysforge graphics revert-to-stock` reverts the source-built ones."
    _log.newline()
    _log.ui(footer)
    return 0


class GraphicsListVerb(Verb):
    """``graphics list`` — the installed graphics stack and each package's roles."""

    name = "graphics list"

    @classmethod
    def add_parser(cls, sub):
        p = sub.add_parser(
            "list",
            help="List the installed graphics packages: version, whether sysforge "
                 "built them, and the role each plays (compositor, OpenGL/EGL or "
                 "Vulkan driver, kernel driver, ...).")
        p.add_argument("--source-built", action="store_true", dest="source_built",
            help="Show only the packages sysforge built from source.")
        p.add_argument("--json", action="store_true", dest="json",
            help="Print one JSON document (schema 1) on stdout instead of the "
                 "table: each package's name, version, build mode, roles and "
                 "whether it is a 32-bit (lib32) build.")
        p.add_argument("--state-dir", metavar="DIR", dest="state_dir",
            help="Override state directory.")
        p.set_defaults(verb_cls=cls)
        return p

    def pre_check(self, args) -> PreCheckResult:
        return PreCheckResult()

    def execute(self, args, pre: PreCheckResult) -> ExecResult:
        return ExecResult(exit_code=cmd_graphics_list(args))


# ---------------------------------------------------------------------------
# graphics check
# ---------------------------------------------------------------------------

class GraphicsCheckVerb(Verb):
    """``graphics check`` — doctor's graphics checks plus the package walk over
    the graphics stack, as one report."""

    name = "graphics check"
    wants_run_log = True

    @classmethod
    def run_log_name(cls) -> str | None:
        return "doctor"  # it is doctor's report; shared with `doctor system`/`pkg`

    @classmethod
    def add_parser(cls, sub):
        p = sub.add_parser(
            "check",
            help="Check graphics health in one report: doctor's graphics checks, "
                 "then the depends + ABI linkage of every graphics package and "
                 "its direct depends (`doctor system --graphics` plus `doctor pkg "
                 "--graphics --shallow`).")
        p.add_argument("--perf", action="store_true", dest="perf",
            help="Also run the advisory graphics-performance checks "
                 "(`doctor system --gfxperf`).")
        p.add_argument("--findings-only", action="store_true", dest="findings_only",
            help="Print only warnings and errors; a clean check shows its "
                 "header alone.")
        p.add_argument("--json", action="store_true", dest="json",
            help="Print one doctor JSON document (schema 1, scope \"graphics\") "
                 "on stdout instead of the report. The exit code is unchanged.")
        p.add_argument("--no-queue", action="store_true", dest="no_queue",
            help="Don't queue the broken packages found for the next `sysforge "
                 "update`. --json never queues them.")
        p.set_defaults(verb_cls=cls, packages=[])
        return p

    def pre_check(self, args) -> PreCheckResult:
        if getattr(args, "config", None) is None:
            args.config = doctor._load_config() or {}
        return PreCheckResult()

    def execute(self, args, pre: PreCheckResult) -> ExecResult:
        return ExecResult(exit_code=doctor.run_graphics_check(
            args, perf=bool(getattr(args, "perf", False))))


# ---------------------------------------------------------------------------
# graphics drivers
# ---------------------------------------------------------------------------

_AXES = ("gallium", "vulkan")


def recorded_mesa_builds(bs: BuildState) -> list[dict]:
    """Each source-built mesa pkgbase with the driver lists its build recorded.

    ``gallium``/``vulkan`` are ``None`` when the build recorded none, which is
    a build with every driver (filtering was off for it).
    """
    out = []
    for name, entry in sorted(bs.all_packages().items()):
        if entry.get("pkgbase", name) != name or not is_mesa_pkgbase(name):
            continue
        if _build_mode({name: entry}, name) == _STOCK:
            continue
        raw: str = entry.get("build_inputs") or ""
        inputs: dict[str, str] = {}
        for line in raw.splitlines():
            key, sep, value = line.partition("=")
            if sep:
                inputs[key] = value
        version = f"{entry.get('pkgver', '?')}-{entry.get('pkgrel', '?')}"
        out.append({"pkgbase": name, "version": version, **{
            axis: (inputs[f"mesa_{axis}"].split(",") if inputs.get(f"mesa_{axis}") else None)
            for axis in _AXES}})
    return out


_SOURCE_TEXT = {
    mesa_drivers.SOURCE_OVERRIDE: "[mesa] {axis} override",
    mesa_drivers.SOURCE_PROFILE: "the GPUs the hardware stage recorded",
    mesa_drivers.SOURCE_DETECTED: "the GPUs detected now",
}


def _difference(recorded: list[str] | None, planned: tuple[str, ...] | None) -> str:
    """How the next build differs from a recorded build, on one axis."""
    if recorded is None and planned is None:
        return "every driver, as the next build"
    if recorded is None:
        return "built with every driver; the next build keeps only the list above"
    if planned is None:
        return f"{', '.join(recorded)}; the next build has every driver"
    gone = [d for d in recorded if d not in planned]
    new = [d for d in planned if d not in recorded]
    if not gone and not new:
        return "the same as the next build"
    parts = []
    if new:
        parts.append(f"next build adds {', '.join(new)}")
    if gone:
        parts.append(f"drops {', '.join(gone)}")
    return f"{', '.join(recorded)} ({'; '.join(parts)})"


def cmd_graphics_drivers(args) -> int:
    state_dir, _ = resolve_state_dir(getattr(args, "state_dir", None))
    plan = mesa_drivers.explain_mesa_drivers(
        SYSFORGE_TOML_PATH, Path(state_dir) / "hardware_profile.toml")
    installed = recorded_mesa_builds(BuildState(state_dir))

    if json_out.requested(args):
        def _axis(axis):
            if not plan.enabled:
                return None
            return {"drivers": list(getattr(plan, axis)),
                    "source": getattr(plan, f"{axis}_source"),
                    "baseline": list(getattr(plan, f"baseline_{axis}"))}
        json_out.emit("graphics-drivers", {
            "filter_drivers": plan.enabled,
            "gallium": _axis("gallium"), "vulkan": _axis("vulkan"),
            "installed": installed})
        return 0

    if not plan.enabled:
        _log.ui("mesa driver filtering is off ([mesa] filter_drivers): "
                "a mesa build keeps every gallium and Vulkan driver.")
    else:
        _log.ui("mesa driver filtering is on: the next mesa build keeps")
        for axis in _AXES:
            baseline = getattr(plan, f"baseline_{axis}")
            drivers = ", ".join(f"{d}*" if d in baseline else d
                                for d in getattr(plan, axis))
            source = _SOURCE_TEXT[getattr(plan, f"{axis}_source")].format(axis=axis)
            _log.ui(f"  {axis + ':':<9}{drivers}  (from {source})")
        _log.ui("  * software baseline, always kept")
    for build in installed:
        _log.newline()
        _log.ui(f"installed {build['pkgbase']} {build['version']} (source-built) was built with")
        for axis in _AXES:
            planned = getattr(plan, axis) if plan.enabled else None
            _log.ui(f"  {axis + ':':<9}{_difference(build[axis], planned)}")
    return 0


class GraphicsDriversVerb(Verb):
    """``graphics drivers`` — the mesa driver selection, read-only (4.1.0-F3)."""

    name = "graphics drivers"

    @classmethod
    def add_parser(cls, sub):
        p = sub.add_parser(
            "drivers",
            help="Show the gallium and Vulkan drivers the next mesa build keeps "
                 "under [mesa] filter_drivers, where each list comes from, and how "
                 "the installed source-built mesa's drivers differ.")
        p.add_argument("--json", action="store_true", dest="json",
            help="Print one JSON document (schema 1) on stdout instead of the "
                 "report: whether filtering is on, each axis's drivers, source "
                 "and software baseline, and the installed builds' recorded lists.")
        p.add_argument("--state-dir", metavar="DIR", dest="state_dir",
            help="Override state directory.")
        p.set_defaults(verb_cls=cls)
        return p

    def pre_check(self, args) -> PreCheckResult:
        return PreCheckResult()

    def execute(self, args, pre: PreCheckResult) -> ExecResult:
        return ExecResult(exit_code=cmd_graphics_drivers(args))


# ---------------------------------------------------------------------------
# graphics revert-to-stock
# ---------------------------------------------------------------------------

class GraphicsRevertVerb(Verb):
    """``graphics revert-to-stock`` — every source-built graphics package back
    to stock. Selects the targets, then runs ``revert-to-stock``'s own flow
    (``shared.run_revert``), so the sentinel recovery, prompt and revert behave
    the same."""

    name = "graphics revert-to-stock"
    wants_run_log = True
    requires_sentinel = True

    @classmethod
    def run_log_name(cls) -> str | None:
        return "graphics-revert-to-stock"

    @classmethod
    def add_parser(cls, sub):
        p = sub.add_parser(
            "revert-to-stock",
            help="Revert every source-built graphics package (lib32 builds "
                 "included) to the repo version; `graphics list --source-built` "
                 "shows which. Packages without a graphics role are untouched.")
        p.add_argument("--yes", action="store_true", dest="yes",
            help="Skip the confirmation prompt.")
        p.add_argument("--dry-run", action="store_true", dest="dry_run",
            help="Show the planned revert without making changes.")
        p.add_argument("--state-dir", metavar="DIR", dest="state_dir",
            help="Override state directory.")
        p.set_defaults(verb_cls=cls)
        return p

    def journal_target(self, args) -> str | None:
        return journal.pkg_target(getattr(args, "graphics_targets", []))

    def sentinel_recovery(self, args, pre: PreCheckResult):
        del args
        return revert_recovery(pre.ctx.get("plans", []))

    def pre_check(self, args) -> PreCheckResult:
        state_dir, _ = resolve_state_dir(getattr(args, "state_dir", None))
        bs = BuildState(state_dir)
        entries = bs.all_packages()
        # lib32 twins first: a lib32 -git build often pins its 64-bit sibling's
        # exact version, so pacman refuses the sibling's swap while it stays.
        # Then a pkgbase before its members: its plan reverts every installed
        # member of the split set in one pacman -S, and the members ride along.
        targets = sorted(source_built_graphics(bs, graphics_packages()),
                         key=lambda n: (not n.startswith("lib32-"),
                                        entries.get(n, {}).get("pkgbase") != n, n))
        args.graphics_targets = targets
        plans = []
        if targets:
            depends = {name: f.get("%DEPENDS%", [])
                       for name, f in pacman.get_all_package_fields("%DEPENDS%").items()}
            plans = skip_blocked_reverts(resolve_repo_stock(plan_revert(bs, targets)), depends)
        single = config.revert_transaction(config.load_sysforge_toml()) == config.REVERT_SINGLE
        return PreCheckResult(ctx={"plans": plans, "state_dir": state_dir, "single": single})

    def execute(self, args, pre: PreCheckResult) -> ExecResult:
        if not pre.ctx["plans"]:
            _log.ui("[revert] no source-built graphics packages; nothing to do")
            return ExecResult(exit_code=0)
        return ExecResult(exit_code=run_revert(
            pre.ctx["plans"], pre.ctx["state_dir"],
            dry_run=bool(getattr(args, "dry_run", False)),
            yes=bool(getattr(args, "yes", False)),
            single=pre.ctx.get("single", False)))


#: `sysforge graphics`: list / check / drivers / revert-to-stock. Bare `graphics` lists.
GRAPHICS_GROUP = VerbGroup(
    name="graphics",
    help="List, check, or revert the installed graphics stack (compositor, mesa, "
         "Vulkan, EGL, drivers).",
    dest="graphics_cmd",
    members=(GraphicsListVerb, GraphicsCheckVerb, GraphicsDriversVerb, GraphicsRevertVerb),
    default=GraphicsListVerb,
    defaults={"graphics_cmd": "list", "source_built": False, "json": False,
              "state_dir": None},
)

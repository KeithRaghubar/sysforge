# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""extras_cmd.py — ``sysforge extras [STACK]`` (4.1.0-F7, 4.1.0-F8).

Prints what ``primitives/extras.py`` works out: the packages this machine does
not need with the command that removes them, the optional ones installed and
when each is useful, and extras worth adding. Read-only, and not a health
check: nothing here is a fault, so it always exits 0 unless the package
database cannot be read. ``doctor`` reports faults.
"""
from __future__ import annotations

import os
import shlex

from sysforge import log
from sysforge.primitives import extras, json_out
from sysforge.primitives.extras import Extra, Removal, StackExtras
from sysforge.primitives.privilege import privileged_argv
from sysforge.verbs.base import ExecResult, PreCheckResult, Verb

_log = log.get_logger("EXTRAS")

STACKS = ("graphics", "desktop", "toolchain", "kernel")


def _removal_argv(removal: Removal) -> list[str]:
    # Only displayed, never run.
    return privileged_argv(["pacman", "-Rs", *removal.names], mutates=False)


def _collect(stacks: tuple[str, ...], data: extras.PackageData,
             ) -> list[tuple[StackExtras, Removal | None]]:
    out = []
    for stack in stacks:
        if stack == "graphics":
            found = extras.graphics_extras(data, extras.read_hardware())
        elif stack == "desktop":
            found = extras.desktop_extras(
                data, current=os.environ.get("XDG_CURRENT_DESKTOP", ""),
                groups=extras.read_sync_groups())
        elif stack == "toolchain":
            found = extras.toolchain_extras(data, builds_llvm=extras.read_builds_llvm())
        else:
            found = extras.kernel_extras(data, extras.read_kernel_facts())
        removal = (extras.plan_removal([a.name for a in found.not_needed])
                   if found.not_needed else None)
        out.append((found, removal))
    return out


def _group(title: str, rows: tuple[Extra, ...]) -> None:
    _log.ui(log.bold(title))
    width = max(len(r.name) for r in rows)
    for row in rows:
        _log.ui(f"  {row.name.ljust(width)}  {log.dim(row.reason)}")


def _render(found: StackExtras, removal: Removal | None) -> None:
    _log.ui(log.bold(f"{found.stack.upper()}   {found.subject}"))
    if found.undecided:
        _log.ui(f"Not needed on this machine: {found.undecided}.")
    if removal:
        _group("Not needed on this machine", found.not_needed)
        if removal.blocked:
            _log.ui(f"  pacman would not remove these together: {removal.blocked}")
        else:
            _log.ui(f"  Frees {removal.size / 1024 ** 2:.0f} MiB:  "
                    f"{log.cyan(shlex.join(_removal_argv(removal)))}")
            if removal.also_removed:
                _log.ui("  That also removes, as nothing else needs them: "
                        f"{', '.join(removal.also_removed)}")
    for note in found.notes:
        _log.ui(f"  {note}")
    if found.optional:
        _group("Optional, installed", found.optional)
    if found.suggested:
        _group("Worth considering, not installed", found.suggested)
    if not (removal or found.undecided or found.optional or found.suggested):
        _log.ui("nothing to suggest")


def _rows_json(rows: tuple[Extra, ...]) -> list[dict]:
    return [{"name": r.name, "reason": r.reason} for r in rows]


def _stack_json(found: StackExtras, removal: Removal | None) -> dict:
    return {
        "stack": found.stack, "subject": found.subject,
        "not_needed": _rows_json(found.not_needed), "undecided": found.undecided,
        "removal": None if removal is None else {
            "command": None if removal.blocked else _removal_argv(removal),
            "size": removal.size, "also_removed": list(removal.also_removed),
            "blocked": removal.blocked},
        "optional": _rows_json(found.optional),
        "suggested": _rows_json(found.suggested),
        "notes": list(found.notes)}


def cmd_extras(args) -> int:
    data = extras.read_packages()
    if not data.fields:
        _log.error("the pacman package database could not be read")
        return 1
    stacks = (args.stack,) if args.stack else STACKS
    results = _collect(stacks, data)
    if json_out.requested(args):
        json_out.emit("extras", {"stacks": [_stack_json(f, r) for f, r in results]})
        return 0
    for i, (found, removal) in enumerate(results):
        if i:
            _log.newline()
        _render(found, removal)
    return 0


class ExtrasVerb(Verb):
    """``extras`` — packages this machine does not need, and useful extras."""

    name = "extras"

    @classmethod
    def add_parser(cls, sub):
        p = sub.add_parser(
            "extras",
            help="Report the optional packages: which ones this machine does not "
                 "need, which are useful and when, and extras worth adding. "
                 "Changes nothing.")
        p.add_argument("stack", nargs="?", choices=STACKS, metavar="STACK",
            help="Report on one stack only: graphics (drivers, layers and tools, "
                 "against the GPUs found), desktop (the extras of the desktop in "
                 "use), toolchain (LLVM's tools and runtimes, and what building "
                 "LLVM left behind) or kernel (headers, schedulers and Wi-Fi "
                 "rules, against the kernels installed). Default: all of them.")
        p.add_argument("--json", action="store_true", dest="json",
            help="Print one JSON document (schema 1) on stdout instead of the "
                 "report: each stack's groups with a reason per package, and the "
                 "removal command.")
        p.set_defaults(verb_cls=cls)
        return p

    def pre_check(self, args) -> PreCheckResult:
        return PreCheckResult()

    def execute(self, args, pre: PreCheckResult) -> ExecResult:
        return ExecResult(exit_code=cmd_extras(args))

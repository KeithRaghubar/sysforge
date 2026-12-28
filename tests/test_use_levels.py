# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""
test_use_levels.py — a lower level of use never depends on a higher one.

DESIGN §Philosophy "Levels of use" names three: the passive check (the linkage
hook), repair and diagnose, and the full suite. Someone who uses only the first
two must be able to: a fault in ``update`` or in a pipeline stage may not break
``doctor``, and the hook, which runs as root in every pacman transaction, loads
nothing it has no use for.

What imports can show is checked here. What they can't, such as a command that
needs a setting, is the end-to-end scenario's job (``15-no-setup``).

``_KNOWN_VIOLATIONS`` is a **shrinking** list: an entry that is no longer
imported fails the suite until it is deleted, and a new edge is a regression to
fix by moving the code down, not by adding a line.
"""
from __future__ import annotations

import ast
from functools import cache
from pathlib import Path

import pytest

from sysforge.verbs.base import VerbGroup
from sysforge.verbs.registry import COMMANDS

ROOT = Path(__file__).resolve().parent.parent

#: Every command's level, or None for a supporting command that belongs to no
#: level. ``build`` counts as 2 because ``build --rebuild`` repairs a package.
COMMAND_LEVELS: dict[str, int | None] = {
    "build": 2,
    "doctor pkg": 2,
    "doctor system": 2,
    "extras": 2,
    "graphics check": 2,
    "graphics drivers": 2,
    "graphics list": 2,
    "graphics revert-to-stock": 2,
    "revert-to-stock": 2,

    "bench-package": 3,
    "bench-toolchain": 3,
    "fetch": 3,
    "packages-add": 3,
    "packages-add-group": 3,
    "packages-list": 3,
    "packages-remove": 3,
    "resolve": 3,
    "run-hardware": 3,
    "run-kernel": 3,
    "run-packages": 3,
    "run-pipeline": 3,
    "run-reconfigure": 3,
    "run-toolchain": 3,
    "update": 3,

    "artifact-adopt": None,
    "artifact-deploy": None,
    "artifact-edit": None,
    "artifact-list": None,
    "artifact-remove": None,
    "artifact-review": None,
    "completions": None,
    "config-check": None,
    "config-clean": None,
    "config-merge": None,
    "config-reset": None,
    "env": None,
    "help": None,
    "log": None,
    "search": None,
    "self-uninstall": None,
    "setup": None,
    "state-boot-entries": None,
    "state-failed": None,
    "state-forget": None,
    "state-list": None,
    "state-orphans": None,
    "state-profiles": None,
    "state-repair": None,
    "uninstall": None,
}

#: Level 3 code: ``update`` with its helper modules, and the pipeline.
#: ``sysforge.pipeline.state`` only re-exports a primitive.
_LEVEL_3 = ("sysforge.update", "sysforge.pipeline.stages", "sysforge.pipeline.runner")

#: (importing module, level 3 module) edges a level 2 command still reaches.
_KNOWN_VIOLATIONS: frozenset[tuple[str, str]] = frozenset({
    ("sysforge.doctor", "sysforge.update"),
    ("sysforge.doctor", "sysforge.pipeline.stages"),
    ("sysforge.state_cmd", "sysforge.pipeline.stages"),
    ("sysforge.bench_core", "sysforge.pipeline.stages"),
})

#: Everything importing ``primitives/linkage.py`` may load.
_HOOK_MODULES = frozenset({
    "sysforge",
    "sysforge.log",
    "sysforge.primitives.abi_check",
    "sysforge.primitives.aur",
    "sysforge.primitives.aur_resolve",
    "sysforge.primitives.build_prep",
    "sysforge.primitives.config",
    "sysforge.primitives.git_ops",
    "sysforge.primitives.linkage",
    "sysforge.primitives.makepkg_flags",
    "sysforge.primitives.net_policy",
    "sysforge.primitives.pacman",
    "sysforge.primitives.paths",
    "sysforge.primitives.pkgbuild_meta",
    "sysforge.primitives.privilege",
    "sysforge.primitives.progress_hooks",
    "sysforge.primitives.prompt",
    "sysforge.primitives.pty_runner",
    "sysforge.primitives.resource_guard",
    "sysforge.primitives.run",
})


def _source(module: str) -> Path | None:
    path = ROOT.joinpath(*module.split("."))
    for candidate in (path / "__init__.py", path.with_suffix(".py")):
        if candidate.is_file():
            return candidate
    return None


def _with_parents(module: str) -> list[str]:
    """Importing ``a.b.c`` runs ``a`` and ``a.b`` first."""
    parts = module.split(".")
    return [".".join(parts[:i]) for i in range(1, len(parts) + 1)]


def _is_type_checking(node: ast.If) -> bool:
    test = node.test
    return (test.attr if isinstance(test, ast.Attribute)
            else getattr(test, "id", "")) == "TYPE_CHECKING"


@cache
def _imports(module: str, at_load_only: bool = False) -> frozenset[str]:
    """The sysforge modules *module* imports; with *at_load_only*, not the ones
    a function imports when it runs."""
    source = _source(module)
    assert source is not None, module
    found: set[str] = set()
    todo: list[ast.AST] = [ast.parse(source.read_text(encoding="utf-8"))]
    while todo:
        node = todo.pop()
        if at_load_only and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if isinstance(node, ast.If) and _is_type_checking(node):
            todo.extend(node.orelse)
            continue
        names: list[str] = []
        if isinstance(node, ast.Import):
            names = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            assert not node.level, f"{module}: relative import"
            base = node.module or ""
            names = [base, *(f"{base}.{a.name}" for a in node.names)]
        for name in names:
            if name.split(".")[0] == "sysforge" and _source(name):
                found.update(p for p in _with_parents(name) if _source(p))
        todo.extend(ast.iter_child_nodes(node))
    return frozenset(found)


def _level_3(module: str) -> str | None:
    """The ``_LEVEL_3`` entry *module* falls under."""
    for prefix in _LEVEL_3:
        if module == prefix or module.startswith((f"{prefix}.", f"{prefix}_")):
            return prefix
    return None


def _crossings(entry: str) -> dict[tuple[str, str], str]:
    """Each edge from what *entry* reaches into level 3 code, with the import
    chain that leads there. The walk stops at the edge."""
    chain = {entry: entry}
    queue = [entry]
    crossings: dict[tuple[str, str], str] = {}
    while queue:
        module = queue.pop(0)
        for name in sorted(_imports(module)):
            if (target := _level_3(name)) is not None:
                crossings.setdefault((module, target), f"{chain[module]} -> {name}")
            elif name not in chain:
                chain[name] = f"{chain[module]} -> {name}"
                queue.append(name)
    return crossings


def _verbs() -> list:
    return [v for entry in COMMANDS
            for v in (entry.members if isinstance(entry, VerbGroup) else (entry,))]


def _level_2_modules() -> list[str]:
    return sorted({v.__module__ for v in _verbs() if COMMAND_LEVELS.get(v.name) == 2})


def test_every_command_names_its_level():
    """A new command states whether it checks and repairs (2), belongs to the
    full suite (3), or supports both (None)."""
    assert {v.name for v in _verbs()} == set(COMMAND_LEVELS)


@pytest.mark.parametrize("module", _level_2_modules())
def test_level_2_command_does_not_reach_level_3(module):
    new = {edge: chain for edge, chain in _crossings(module).items()
           if edge not in _KNOWN_VIOLATIONS}
    assert not new, (
        "a level 2 command depends on level 3 code; move what it needs down "
        "(§Philosophy \"Levels of use\"):\n  " + "\n  ".join(new.values()))


def test_known_violations_are_still_there():
    """A fixed violation comes off the list, so it can't come back unnoticed."""
    reached = {edge for module in _level_2_modules() for edge in _crossings(module)}
    fixed = _KNOWN_VIOLATIONS - reached
    assert not fixed, f"delete from _KNOWN_VIOLATIONS: {sorted(fixed)}"


def test_linkage_hook_loads_only_its_own_modules():
    """The hook runs as root in every transaction: each module it loads is one
    more that can fail there. A new one is added here on purpose."""
    seen: set[str] = set()
    queue = ["sysforge.primitives.linkage", "sysforge"]
    while queue:
        module = queue.pop()
        if module not in seen:
            seen.add(module)
            queue += _imports(module, at_load_only=True)
    # The scan's own deferred imports run in the hook too.
    seen |= _imports("sysforge.primitives.linkage")
    assert seen == _HOOK_MODULES


def test_the_walk_sees_function_level_imports():
    """The guard is worth nothing if a deferred import hides an edge."""
    assert "sysforge.primitives.linkage" in _imports("sysforge.update")
    assert "sysforge.primitives.linkage" not in _imports("sysforge.update", at_load_only=True)

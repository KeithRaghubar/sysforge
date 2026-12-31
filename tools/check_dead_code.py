#!/usr/bin/env python3

# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""check_dead_code.py -- module-level names nothing outside the tests uses.

A helper whose last caller goes away keeps its own tests, so it looks used and
counts as covered: 4.0.1-F8 left six, and every gate passed (4.2.0-DEV10). This
gate lists each function, class and constant defined at the top level of a
module in sysforge/ that no code in sysforge/ or tools/ refers to.

What counts as a use, anywhere but in the name's own definition:
  - the name itself, or an attribute of that name (`module.name`)
  - an import that renames it, when the new name is used
  - a string that is a name or a dotted path (`getattr`, a registry, a lazy
    `"package.module:name"`)
A plain import is not one, nor is a mention in `__all__`: a re-export nobody
calls is as dead as what it exports.

It matches names, not definitions, so two modules' same-named helpers hide each
other. That misses some dead code and reports nothing that is used, which is the
right way round for a gate.

A name that is meant to have no caller goes in tools/dead_code_allow.toml with
the reason. An entry that is no longer needed fails too.
"""
from __future__ import annotations

import argparse
import ast
import re
import sys
import tomllib
from collections import defaultdict
from collections.abc import Iterator
from pathlib import Path

ALLOW_FILE = "tools/dead_code_allow.toml"
_DOTTED_RE = re.compile(r"[A-Za-z_]\w*(?:[.:][A-Za-z_]\w*)*")


def _defined(stmt: ast.stmt) -> list[str]:
    """The names a top-level statement defines."""
    if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return [stmt.name]
    targets = (stmt.targets if isinstance(stmt, ast.Assign)
               else [stmt.target] if isinstance(stmt, ast.AnnAssign) else [])
    out = []
    for t in targets:
        out += [e.id for e in ast.walk(t) if isinstance(e, ast.Name)]
    return out


def _is_dunder(name: str) -> bool:
    return name.startswith("__") and name.endswith("__")


def _uses(stmt: ast.stmt) -> Iterator[str]:
    """The names a statement refers to, by any of the ways listed above."""
    for node in ast.walk(stmt):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            yield node.id
        elif isinstance(node, ast.Attribute):
            yield node.attr
        elif (isinstance(node, ast.Constant) and isinstance(node.value, str)
              and _DOTTED_RE.fullmatch(node.value)):
            yield from re.split(r"[.:]", node.value)


def _renames(tree: ast.Module) -> list[tuple[str, str]]:
    """(original, local name) of each import that renames what it imports."""
    return [(a.name, a.asname) for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)
            for a in n.names if a.asname and a.asname != a.name]


def _body(stmts: list[ast.stmt]) -> Iterator[ast.stmt]:
    """Top-level statements, looking inside top-level `if` and `try`."""
    for s in stmts:
        if isinstance(s, (ast.If, ast.Try)):
            for part in ("body", "orelse", "finalbody"):
                yield from _body(getattr(s, part, []))
            for h in getattr(s, "handlers", []):
                yield from _body(h.body)
            if isinstance(s, ast.If):
                yield ast.copy_location(ast.Expr(s.test), s)
        else:
            yield s


def find_unused(repo: Path) -> dict[str, int]:
    """`path::name` -> line of every unused top-level name under sysforge/."""
    defs: list[tuple[str, str, int, int]] = []        # path, name, line, statement id
    used_in: dict[str, set[int]] = defaultdict(set)   # name -> statement ids
    count = 0
    for top in ("sysforge", "tools"):
        for path in sorted((repo / top).rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"), str(path))
            rel = path.relative_to(repo).as_posix()
            local: dict[str, set[int]] = defaultdict(set)
            for stmt in _body(tree.body):
                count += 1
                names = [n for n in _defined(stmt) if not _is_dunder(n)]
                if top == "sysforge":
                    defs += [(rel, n, stmt.lineno, count) for n in names if n != "_"]
                if "__all__" in _defined(stmt):
                    continue
                for name in _uses(stmt):
                    local[name].add(count)
            for original, alias in _renames(tree):
                local[original] |= local.get(alias, set())
            for name, where in local.items():
                used_in[name] |= where
    return {f"{path}::{name}": line for path, name, line, stmt in defs
            if not used_in[name] - {stmt}}


def load_allowed(repo: Path) -> dict[str, str]:
    """`path::name` -> why it may have no caller."""
    path = repo / ALLOW_FILE
    if not path.exists():
        return {}
    out: dict[str, str] = {}
    for row in tomllib.loads(path.read_text(encoding="utf-8")).get("allow", []):
        for name in row["names"]:
            out[name] = row.get("reason", "")
    return out


def problems(repo: Path) -> list[str]:
    unused, allowed = find_unused(repo), load_allowed(repo)
    out = [f"{key.split('::')[0]}:{line}: {key.split('::')[1]} is used by nothing in "
           "sysforge/ or tools/: remove it with its tests, or give the reason it stays "
           f"in {ALLOW_FILE}"
           for key, line in unused.items() if key not in allowed]
    for key, reason in allowed.items():
        if key not in unused:
            out.append(f"{ALLOW_FILE}: {key} is used now, or gone: drop the entry")
        elif not reason.strip():
            out.append(f"{ALLOW_FILE}: {key} has no reason")
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--repo", type=Path, default=Path(__file__).resolve().parent.parent)
    found = problems(ap.parse_args(argv).repo)
    for line in found:
        print(line, file=sys.stderr)
    print(f"check-dead-code: {len(found)} problem(s)" if found
          else "[OK]   every top-level name in sysforge/ has a user or a stated reason")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())

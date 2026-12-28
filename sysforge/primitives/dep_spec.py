# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""
dep_spec.py — the package name in a dependency string such as ``cmake>=3.16``.

Pure string handling with no sysforge imports, because ``pacman.py`` needs it
and the linkage hook loads ``pacman.py`` in every transaction (4.2.0-B11).
"""
from __future__ import annotations

# Version constraint operators, longest first so >= matches before >
_VERSION_OPS = (">=", "<=", "!=", "=", ">", "<")


def strip_version(dep: str) -> str:
    """Strip version constraints: 'cmake>=3.16' -> 'cmake'."""
    for op in _VERSION_OPS:
        idx = dep.find(op)
        if idx != -1:
            return dep[:idx]
    return dep


def looks_unresolved(dep: str) -> bool:
    """True if a dep token still carries un-evaluated shell syntax.

    The static parser resolves brace, array, and scalar expansions, but
    constructs it cannot evaluate (command substitution, conditionals, unknown
    variables) leave a residual token such as ``${_pydeps[@]/#/python-}`` or
    ``$(uname -m)``.  These are not real package names: they must never reach
    ``pacman``/AUR queries, and their presence signals that discovery should
    fall back to authoritative AUR RPC metadata.
    """
    return any(c in dep for c in "${}`(")


def dep_name(spec: str) -> str | None:
    """The package *spec* names, or None when the name itself is unresolved.

    A version the static parser cannot evaluate does not hide the name:
    Arch's llvm needs ``llvm-pgo-data>=${pkgver%%.*}`` (4.0.1-B25).
    """
    name = strip_version(spec)
    return None if not name or looks_unresolved(name) else name

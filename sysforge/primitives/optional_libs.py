# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""
optional_libs.py — a missing library that only an optional dependency brings (4.2.0-B14).

A package may ship a program or plugin for a library it lists as optional:
glibc's ``memusagestat`` needs ``libgd.so.3``, from ``gd``. Without ``gd`` that
program can't start, and nothing is broken.

The files database says which package has the library, and ``pacman -Sp`` what
installing an optional dependency would bring. On a system without a files
database (a fresh one) the caller may accept a guess instead: the package has
optional dependencies that aren't installed, and no version of the library is.
A soname bump, the break that matters, leaves another version behind.

Public API:
    OptionalLibraries(installed_files).look_up([(pkgname, soname), ...])
    OptionalLibraries(installed_files).source(pkgname, soname, guess=...)
        -> OptionalSource | None
"""
from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from functools import cached_property

from sysforge.primitives import pacman, run
from sysforge.primitives.provides_lookup import files_db_present, packages_with_libraries

_BARE_RE = re.compile(r"[<>=].*")


@dataclass(frozen=True)
class OptionalSource:
    """The optional dependencies that bring a library, each as the package
    describes it (``gd: for memusagestat``). When *certain*, any one of them
    is enough; otherwise it is a guess and one of them may be."""
    entries: tuple[str, ...]
    certain: bool

    @property
    def packages(self) -> list[str]:
        return [e.partition(":")[0].strip() for e in self.entries]

    def message(self, name: str, sonames: Sequence[str]) -> str:
        """What to say about the file *name*, which needs *sonames*."""
        if len(sonames) > 1:
            what = f"{sonames[0]} and {len(sonames) - 1} more are not installed; they"
            come, belong = "come", "belong"
        else:
            what, come, belong = f"{sonames[0]} is not installed; it", "comes", "belongs"
        if not self.certain:
            return (f"{name}: {what} probably {belong} to an optional "
                    f"dependency that isn't installed ({', '.join(self.packages)})")
        reason = self.entries[0].partition(":")[2].strip() if len(self.entries) == 1 else ""
        return (f"{name}: {what} {come} with the optional dependency "
                f"{' or '.join(self.packages)}{f' ({reason})' if reason else ''}")


def _stem(soname: str) -> str:
    """``libdb`` for ``libdb-6.2.so`` and ``libicuuc`` for ``libicuuc.so.78``."""
    return re.sub(r"[-.\d]+$", "", soname.partition(".so")[0])


class OptionalLibraries:
    """One run's lookups. *installed_files* returns the base names of every
    installed package file."""

    def __init__(self, installed_files: Callable[[], set[str]]):
        self._installed_files = installed_files
        self._brought: dict[str, set[str]] = {}
        self._owners: dict[tuple[str, bool], set[str]] = {}

    @cached_property
    def _fields(self) -> dict[str, dict[str, list[str]]]:
        return pacman.get_all_package_fields("%OPTDEPENDS%", "%PROVIDES%")

    @cached_property
    def _satisfied(self) -> set[str]:
        return {_BARE_RE.sub("", n) for pkg, f in self._fields.items()
                for n in (pkg, *f.get("%PROVIDES%", []))}

    @cached_property
    def _stems(self) -> set[str]:
        return {_stem(f) for f in self._installed_files() if ".so" in f}

    def _not_installed(self, pkgname: str) -> list[str]:
        entries = self._fields.get(pkgname, {}).get("%OPTDEPENDS%", [])
        return [e for e in entries
                if _BARE_RE.sub("", e.partition(":")[0].strip()) not in self._satisfied]

    def _brings(self, dep: str) -> set[str]:
        """*dep* and what installing it would add."""
        if dep not in self._brought:
            r = run.probe(["pacman", "-Sp", "--print-format", "%n", "--noconfirm", "--", dep])
            self._brought[dep] = {dep, *(r.stdout.split() if r.returncode == 0 else ())}
        return self._brought[dep]

    def look_up(self, needs: Iterable[tuple[str, str]]) -> None:
        """Search the files database once for every ``(pkgname, soname)`` that
        :meth:`source` will be asked about."""
        wanted = {(soname, pkgname.startswith("lib32-")) for pkgname, soname in needs
                  if self._not_installed(pkgname)} - self._owners.keys()
        if wanted and files_db_present():
            found = packages_with_libraries(wanted)
            self._owners.update((key, found.get(key, set())) for key in wanted)

    def _packages_with(self, pkgname: str, soname: str) -> set[str]:
        self.look_up([(pkgname, soname)])
        return self._owners.get((soname, pkgname.startswith("lib32-")), set())

    def source(self, pkgname: str, soname: str, *, guess: bool) -> OptionalSource | None:
        """The optional dependencies of *pkgname* that bring *soname*, or None
        when its absence can't be put down to them."""
        absent = self._not_installed(pkgname)
        if not absent:
            return None
        owners = self._packages_with(pkgname, soname)
        if owners & self._fields.keys():
            # Its owner is installed without it: the files database is older
            # than an upgrade that dropped the library, which is a real break.
            return None
        if owners:
            named = {e: e.partition(":")[0].strip() for e in absent}
            # The package that has the library, before one that depends on it.
            entries = ([e for e, n in named.items() if n in owners]
                       or [e for e, n in named.items() if owners & self._brings(n)])
            return OptionalSource(tuple(entries), certain=True) if entries else None
        if not guess or _stem(soname) in self._stems:
            return None
        return OptionalSource(tuple(absent), certain=False)

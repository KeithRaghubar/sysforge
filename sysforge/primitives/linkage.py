# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""
linkage.py — which of sysforge's own builds need a library that is gone (4.1.0-F6).

A repo upgrade that bumps a library's soname removes the old one, and pacman
has no reason to object: a local build that depends on the library by name
(``libdisplay-info``), not on the soname (``libdisplay-info.so=3-64``), still
satisfies its dependency. The build then fails the next time it starts. On
2026-12-20 that was ``cosmic-comp``, and the next boot had no desktop.

``broken_packages(pkgnames)`` runs ``abi_check.find_missing_needed`` over every
ELF file the named packages own, reading the local DB once.
``scope_packages()`` is what sysforge can rebuild: foreign packages plus the
members of the ``sf-build`` group.

``forecast(new_files)`` answers the same question before the upgrade runs
(4.1.0-F9), from the repos' file lists instead of the files on disk, so
``update`` can review and list the rebuilds first. It matches file names, so
it can miss a break; ``broken_packages`` still decides after the upgrade.

Two consumers of ``broken_packages``:

  - ``sysforge-linkage.hook`` (PostTransaction) runs
    ``pacman-hook-helper.sh linkage``, which runs :func:`hook_main` as root. It
    prints the report on stderr, which pacman shows under the transaction, and
    the broken package names on stdout, which the helper appends to the
    ``linkage`` sentinel through its symlink-safe path. It never fails the
    transaction.
  - ``sysforge update`` reads the sentinel (``install_reconcile.linkage_targets``),
    checks those packages again, and promotes the ones still broken to rebuilds
    (``update._promote_broken_linkage``).
"""
from __future__ import annotations

import re
import sys
import tempfile
from collections.abc import Iterable, Set
from dataclasses import dataclass
from pathlib import Path

from sysforge.primitives import abi_check, pacman, run


def scope_packages() -> set[str]:
    """The installed packages sysforge can rebuild: foreign packages (AUR or
    locally built) and every ``sf-build`` member (repo packages it builds from
    source)."""
    return set(pacman.get_foreign_packages()) | pacman.get_group_members(pacman.IGNORE_GROUP)


def broken_packages(pkgnames, *, files_by_pkg: dict[str, list[str]] | None = None,
                    file_root: Path = Path("/"), symbols: bool = False,
                    ) -> dict[str, list[abi_check.AbiFinding]]:
    """``{pkgname: findings}`` for each of *pkgnames* with an ELF file whose
    NEEDED library the loader cannot find. *files_by_pkg* defaults to one pass
    over the local DB, which also answers which libraries some installed
    package ships (``find_missing_needed``'s ``installed_names``).

    *symbols* also reports a library needing a versioned symbol that its
    dependency dropped. That runs ``nm`` and ``readelf`` per library, so the
    hook leaves it out. Only its symbol findings count: its own view of missing
    libraries is coarser (a bundled library outside the loader's path).
    """
    files = files_by_pkg if files_by_pkg is not None else pacman.get_all_package_files()
    names_memo: list[set[str]] = []

    def installed_names() -> set[str]:
        if not names_memo:
            names_memo.append({p.rsplit("/", 1)[-1] for fs in files.values() for p in fs})
        return names_memo[0]

    ldconfig_map = abi_check.build_ldconfig_map()
    out: dict[str, list[abi_check.AbiFinding]] = {}
    for name in sorted(pkgnames):
        if abi_check.is_abi_check_skipped_package(name):
            continue
        elfs = abi_check.package_elf_files(files.get(name, []), file_root)
        found = abi_check.find_missing_needed(elfs, ldconfig_map=ldconfig_map,
                                              installed_names=installed_names)
        if symbols:
            libs = [p for p in elfs if ".so" in p.name]
            found = found + [f for f in abi_check.find_abi_issues(libs)
                             if f.kind == "symbol"]
        if found:
            out[name] = found
    return out


def broken_archives(archives: Iterable[Path]) -> dict[str, list[abi_check.AbiFinding]]:
    """:func:`broken_packages` for built package files, as if installed over
    what is on the system now (4.2.0-F5). One that can't be unpacked counts as
    broken."""
    files = pacman.get_all_package_files()
    names: list[str] = []
    with tempfile.TemporaryDirectory(prefix="sysforge-fit-") as tmp:
        for archive in archives:
            name = pacman.read_pkgname_from_file(archive) or archive.name
            listing = run.probe(["bsdtar", "-tf", str(archive)])
            unpacked = run.probe(["bsdtar", "-xf", str(archive), "-C", tmp])
            if listing.returncode or unpacked.returncode:
                return {name: [abi_check.AbiFinding(
                    so=str(archive), kind="missing_needed", message="cannot be unpacked")]}
            files[name] = [m for m in listing.stdout.splitlines() if not m.endswith("/")]
            names.append(name)
        return broken_packages(names, files_by_pkg=files, file_root=Path(tmp), symbols=True)


_SONAME_RE = re.compile(r"(?P<stem>.+\.so)\.(?P<ver>\d[\w.]*)")

# A library as the loader tells them apart: (is 32-bit, file name). icu and
# lib32-icu ship the same names.
_LibKey = tuple[bool, str]


@dataclass(frozen=True)
class LibChange:
    """A library a package links that the upgrade removes: ``libicuuc.so``,
    ``78``, and the version that replaces it (``None``: nothing does)."""
    stem: str
    old: str
    new: str | None


def _libs(paths) -> set[_LibKey]:
    return {("/lib32/" in f"/{p}", p.rsplit("/", 1)[-1]) for p in paths
            if ".so" in p.rsplit("/", 1)[-1]}


def _replacement(is32: bool, stem: str, old: str, arriving: set[_LibKey]) -> str | None:
    """The version of *stem* that arrives in place of *old*. A package ships
    ``.so.79`` and ``.so.79.1``: the one shaped like *old* is the soname."""
    found = [m["ver"] for is32_, name in arriving
             if is32_ == is32 and (m := _SONAME_RE.fullmatch(name)) and m["stem"] == stem]
    if not found:
        return None
    return min(found, key=lambda v: (abs(v.count(".") - old.count(".")), len(v), v))


def forecast(new_files: dict[str, list[str]], *, pkgnames=None,
             files_by_pkg: dict[str, list[str]] | None = None,
             file_root: Path = Path("/")) -> dict[str, list[LibChange]]:
    """``{pkgname: changes}`` for each of *pkgnames* (default:
    :func:`scope_packages`) that links a library which installing *new_files*
    (``pacman.sysupgrade_file_lists``) removes, and so needs a rebuild.

    A library is going when an upgraded package owns it now, its new version
    does not, and no other package will. Libraries the upgrade does not touch
    are never reported, broken or not: that is ``broken_packages``' job.
    """
    files = files_by_pkg if files_by_pkg is not None else pacman.get_all_package_files()
    leaving = _libs(p for n in new_files for p in files.get(n, []))
    arriving = _libs(p for ps in new_files.values() for p in ps)
    going = leaving - arriving
    if going:
        going -= _libs(p for n, ps in files.items() if n not in new_files for p in ps)
    if not going:
        return {}
    # Only names that were not there before can be a replacement.
    fresh = arriving - leaving
    out: dict[str, list[LibChange]] = {}
    for name in sorted(scope_packages() if pkgnames is None else pkgnames):
        if name in new_files or abi_check.is_abi_check_skipped_package(name):
            continue
        hit: set[_LibKey] = set()
        for elf in abi_check.package_elf_files(files.get(name, []), file_root):
            dyn = abi_check.read_elf_dynamic(elf)
            if dyn is not None:
                hit |= {(dyn.elf_class == "ELF32", s) for s in dyn.needed} & going
        changes = []
        for is32, soname in sorted(hit):
            m = _SONAME_RE.fullmatch(soname)
            stem, old = (m["stem"], m["ver"]) if m else (soname, "")
            changes.append(LibChange(stem, old, _replacement(is32, stem, old, fresh)))
        if changes:
            out[name] = changes
    return out


def rebuild_command(pkgnames) -> str:
    """The command that rebuilds *pkgnames* as sysforge builds, broken or not.

    ``--rebuild`` because the version hasn't changed: without it ``build``
    takes the package file of the earlier build again. ``-si`` because
    ``build`` alone doesn't install (4.2.0-B3).
    """
    return f"sysforge build {' '.join(pkgnames)} --rebuild -si"


def repair_command(pkgnames=()) -> str:
    """The command that repairs broken packages, for every message that names
    one (4.2.0-F3); with no *pkgnames*, everything found broken."""
    return " ".join(["sysforge repair", *pkgnames])


def format_report(broken: dict[str, list[abi_check.AbiFinding]],
                  own_builds: Set[str] = frozenset()) -> list[str]:
    """The hook's report: what is broken, then how to fix it. *own_builds* are
    the packages sysforge built, which ``update`` rebuilds by itself."""
    if not broken:
        return []
    lines = [f"sysforge: {len(broken)} package(s) need a library that is no longer "
             "installed, and will fail to start:"]
    for name, findings in broken.items():
        for f in findings:
            lines.append(f"  {name}: {f.so} needs {f.soname}")
    lines.append(f"sysforge: repair before you reboot: {repair_command()}")
    if own := sorted(own_builds & broken.keys()):
        lines.append(f"sysforge: (the next `sysforge update` also rebuilds {', '.join(own)})")
    return lines


def hook_main() -> int:
    """The hook's entry point. Always returns 0: a PostTransaction hook that
    fails cannot undo the transaction, only add noise to it."""
    try:
        broken = broken_packages(scope_packages())
        own = pacman.get_group_members(pacman.IGNORE_GROUP) if broken else set()
    except Exception as e:  # never fail the transaction
        sys.stderr.write(f"sysforge: linkage check skipped ({e})\n")
        return 0
    for line in format_report(broken, own):
        sys.stderr.write(line + "\n")
    for name in broken:
        sys.stdout.write(name + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(hook_main())

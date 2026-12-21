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

Two consumers:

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

import sys
from pathlib import Path

from sysforge.primitives import abi_check, pacman


def scope_packages() -> set[str]:
    """The installed packages sysforge can rebuild: foreign packages (AUR or
    locally built) and every ``sf-build`` member (repo packages it builds from
    source)."""
    return set(pacman.get_foreign_packages()) | pacman.get_group_members(pacman.IGNORE_GROUP)


def broken_packages(pkgnames, *, files_by_pkg: dict[str, list[str]] | None = None,
                    file_root: Path = Path("/"),
                    ) -> dict[str, list[abi_check.AbiFinding]]:
    """``{pkgname: findings}`` for each of *pkgnames* with an ELF file whose
    NEEDED library the loader cannot find. *files_by_pkg* defaults to one pass
    over the local DB, which also answers which libraries some installed
    package ships (``find_missing_needed``'s ``installed_names``)."""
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
        if found:
            out[name] = found
    return out


def format_report(broken: dict[str, list[abi_check.AbiFinding]]) -> list[str]:
    """The hook's report: what is broken, then how to fix it."""
    if not broken:
        return []
    lines = [f"sysforge: {len(broken)} package(s) need a library that is no longer "
             "installed, and will fail to start:"]
    for name, findings in broken.items():
        for f in findings:
            lines.append(f"  {name}: {f.so} needs {f.soname}")
    lines.append(f"sysforge: rebuild before you reboot: sysforge build {' '.join(broken)}")
    lines.append("sysforge: (the next `sysforge update` rebuilds the ones it tracks)")
    return lines


def hook_main() -> int:
    """The hook's entry point. Always returns 0: a PostTransaction hook that
    fails cannot undo the transaction, only add noise to it."""
    try:
        broken = broken_packages(scope_packages())
    except Exception as e:  # never fail the transaction
        sys.stderr.write(f"sysforge: linkage check skipped ({e})\n")
        return 0
    for line in format_report(broken):
        sys.stderr.write(line + "\n")
    for name in broken:
        sys.stdout.write(name + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(hook_main())

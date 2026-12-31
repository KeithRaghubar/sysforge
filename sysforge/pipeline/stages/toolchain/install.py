# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""
toolchain/install.py — find what the build produced, and install it as one set.

A split LLVM build leaves more packages than anyone asked for. This picks the
wanted ones plus the built members they depend on, and installs them in a
single ``pacman -U``: a half-installed LLVM is worse than no new LLVM.
"""
from pathlib import Path

from sysforge.primitives import pacman, run
from sysforge.primitives.privilege import privileged_argv

from sysforge import log

_log = log.get_logger("TOOLCHAIN")


def collect_packages(pkgbuild_map: dict[str, Path]) -> list[Path]:
    """The package files on disk for each unique PKGBUILD of ``pkgbuild_map``.

    From ``makepkg --packagelist``, without ``.sig`` files and without the
    packages the build did not actually leave.
    """
    seen_dirs: set[Path] = set()
    packages: list[Path] = []
    for pkgbuild_path in pkgbuild_map.values():
        build_dir = pkgbuild_path.parent
        if build_dir in seen_dirs:
            continue
        seen_dirs.add(build_dir)
        result = run.probe(["makepkg", "--packagelist"], cwd=build_dir)
        if result.returncode != 0:
            _log.warn(f"makepkg --packagelist failed in {build_dir}: {result.stderr.strip()}")
            continue
        for line in result.stdout.splitlines():
            p = Path(line.strip())
            if p.exists() and not p.name.endswith(".sig"):
                packages.append(p)
    return packages


def select_install_members(pkg_files: list[Path], wanted: set[str]) -> list[Path]:
    """The built packages to install: ``wanted`` plus the members they depend on.

    3.5.0-F2. A split build produces members nobody asked for; install only the
    wanted ones, then close over ``depend`` edges between the built members
    (``clang`` → ``clang-libs=<ver>``), so a selected package never resolves an
    exact-version dependency from the repos instead of from this build. A file
    whose pkgname cannot be read is kept, which installs too much rather than
    silently dropping a package. Order follows ``pkg_files``.
    """
    name_of = {p: pacman.read_pkgname_from_file(p) for p in pkg_files}
    built = {n for n in name_of.values() if n}
    selected = {n for n in built if n in wanted}
    queue = list(selected)
    while queue:
        name = queue.pop()
        for p, n in name_of.items():
            if n != name:
                continue
            for dep in pacman.read_pkginfo_relations(p)["depend"]:
                if dep in built and dep not in selected:
                    selected.add(dep)
                    queue.append(dep)
    return [p for p, n in name_of.items() if n is None or n in selected]


def install_suite(pkgbuild_map: dict[str, Path], members: set[str]) -> None:
    """Install the built ``members`` in one ``sudo pacman -U``.

    Reached only after Gate 2 cleared the packages, inside the sentinel. A
    failure raises, so the caller can roll back to the snapshot.
    """
    pkgs = collect_packages(pkgbuild_map)
    if not pkgs:
        raise RuntimeError("[TOOLCHAIN] No built packages found: "
                           "check that the build completed successfully")
    pkgs = select_install_members(pkgs, members)
    _log.info(f"Installing {len(pkgs)} package(s):")
    for p in pkgs:
        _log.info(f"  {p.name}")
    # On a pty, teeing into the run log (4.0.0-B18): with the TTY inherited,
    # pacman's reason (a file conflict, a failed hook) reached the terminal only
    # and the log said just "exit 1". Same seam as install_built_packages.
    returncode, tail = pacman.run_logged_transaction(
        privileged_argv(["pacman", "-U", "--noconfirm"]) + [str(p) for p in pkgs])
    if returncode != 0:
        msg = f"[TOOLCHAIN] pacman -U failed (exit {returncode})"
        if tail:
            msg += "; last output:\n  " + "\n  ".join(tail)
        raise RuntimeError(msg)
    pacman.record_installed_artifacts(pkgs)

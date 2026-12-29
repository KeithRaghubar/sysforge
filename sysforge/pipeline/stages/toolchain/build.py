# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""
toolchain/build.py — build the LLVM suite from source, once, installing nothing.

One plain build of each PKGBUILD in the suite, for ``repo_mode =
"build_from_source"``. The caller audits and installs what it leaves in
PKGDEST, so a build that fails has changed nothing on the live ``/usr``.
"""
from pathlib import Path

from sysforge import build_core
from sysforge.build_core import make_build_options
from sysforge.primitives.already_built import resolve_already_built
from sysforge.primitives.build_lock import build_lock
from sysforge.primitives.makepkg_flags import INSTALL_FLAGS, SYNC_FLAGS
from sysforge.primitives.makepkg_invoke import AlreadyBuilt
from sysforge.build.makepkg_wrapper import run as makepkg_run
from sysforge.ui import progress

from sysforge.pipeline.stages.toolchain import constants

from sysforge import log

_log = log.get_logger("TOOLCHAIN")


def suite_lock(state_dir: Path):
    """The advisory lock a from-source run holds from build to install, so two
    runs cannot build the same trees or install over each other."""
    return build_lock(Path(state_dir) / "toolchain-build.lock",
                      label="toolchain", noun="build")


def build_pkg(name: str, pkgbuild_path: Path, options, *, init_session: bool = False) -> None:
    """Build one PKGBUILD through ``makepkg_wrapper.run()``.

    Recorded as ``stock_llvm`` with ``owner_stage = "toolchain"``, the marker
    that makes ``sysforge update`` skip these packages and point the user at
    ``sysforge run toolchain`` instead.
    """
    if options.dry_run:
        _log.ui(f"[dry-run] would build {name}")
        return
    # --force: without it a same-version package already in PKGDEST (built with
    # other [llvm] targets) makes makepkg exit 13 and is installed as this
    # build (3.5.0-B49). The user's own -i never applies: the stage installs.
    flags = ["--force"] + [f for f in options.makepkg_flags if f not in INSTALL_FLAGS]
    try:
        makepkg_run(pkgbuild_path, options=make_build_options(
            "toolchain", options,
            extra_flags=flags,
            init_session=init_session,
            update=not options.no_update,
            strip_flags=SYNC_FLAGS,
            toolchain_variant=constants.VARIANT,
            owner_stage="toolchain",
        ))
    except AlreadyBuilt:
        # The install collects from PKGDEST, so the existing artifact is the
        # product (2.5.1-F2).
        resolve_already_built("reuse", interactive=False, tag="TOOLCHAIN")
        _log.info(f"{name}: package already built; reusing existing artifact in PKGDEST")


def build_suite(pkgbuild_map: dict[str, Path], options) -> None:
    """Build every PKGBUILD of the suite once, installing nothing.

    Split packages share a PKGBUILD (llvm, clang, lld, …), so each directory
    is built and counted once. Missing repo dependencies are installed first by
    sysforge, never by makepkg ``--syncdeps``: a sudo prompt inside the build's
    forwarded output could not pause the progress bar (3.4.0-F1).
    """
    by_dir: dict[Path, tuple[str, Path]] = {}
    for name, path in pkgbuild_map.items():
        if path.parent in by_dir:
            _log.info(f"  {name} (split: built with {path.parent.name})")
        else:
            by_dir[path.parent] = (name, path)
    label = f"build · {', '.join(sorted(d.name for d in by_dir))}"
    _log.ui(f"─── {label} ──────────────────────────────────────────")
    if not options.dry_run:
        build_core.install_missing_repo_deps(
            sorted({path for _, path in by_dir.values()}), exclude=frozenset(pkgbuild_map))
    with progress.tracker(len(by_dir), label) as tick:
        for i, (name, path) in enumerate(by_dir.values()):
            tick(name)
            build_pkg(name, path, options, init_session=i == 0)

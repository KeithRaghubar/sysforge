# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""The official packages sysforge names, against the real repos (4.1.0-DEV3).

Every other unit test stubs the repo, so it checks sysforge against the layout
sysforge assumes. These read the sync databases pacman last downloaded (offline)
and fail when Arch splits, merges, moves or drops a package sysforge handles.
Skipped where there is no Arch sync database; the multilib packages are skipped
where [multilib] is off, as in CI.

A failure here is about the repos, not the change under test: update what the
message names, then ``make repo-layout``. If it reports the reverse of a change
already in the snapshot, the local databases are old: ``pacman -Syu``.
"""
import json
import re
import sys

import pytest

from conftest import REPO_ROOT

sys.path.insert(0, str(REPO_ROOT / "tools"))
import repo_layout  # noqa: E402

from sysforge import bench_core  # noqa: E402
from sysforge.pipeline.stages.toolchain import constants, gates  # noqa: E402
from sysforge.primitives import (  # noqa: E402
    archinstall_config,
    build_sandbox,
    dep_analysis,
    extras,
    graphics_probe,
    pacman_hooks,
    pkg_catalog,
    pkgbuild_meta,
    toolchain_preflight,
)


def _toolchain_hook_targets() -> list:
    hook = next(a for a in pacman_hooks.shipped_sources()
                if a.name == "sysforge-toolchain.hook")
    text = hook.content.decode() if isinstance(hook.content, bytes) else hook.content
    return re.findall(r"(?m)^Target = (\S+)$", text)


def _opt_in_lib32_suite() -> list:
    text = (REPO_ROOT / "etc/sysforge/toolchain.toml").read_text(encoding="utf-8")
    return re.findall(r'"([^"]+)"', re.search(r"(?m)^#?lib32\s*=\s*\[(.*)\]", text)[1])


def _own_dependencies() -> list:
    text = (REPO_ROOT / "PKGBUILD").read_text(encoding="utf-8")
    arrays = re.findall(r"(?ms)^(?:make|opt)?depends=\((.*?)^\)", text)
    return [m for a in arrays for m in re.findall(r"(?m)^\s*'([\w.+-]+)", a)]


# Every list of official package names in sysforge. A new one gets a row.
NAMED = {
    "toolchain_preflight.LLVM_LOCKSTEP_SUITE": toolchain_preflight.LLVM_LOCKSTEP_SUITE,
    "toolchain constants (pgo, non_pgo)":
        constants.DEFAULT_LLVM_PGO + constants.DEFAULT_LLVM_NON_PGO,
    "toolchain gates._BOOTSTRAP_PKG_FOR": gates._BOOTSTRAP_PKG_FOR.values(),
    "toolchain.toml lib32": _opt_in_lib32_suite(),
    "bench_core stock packages": (*bench_core._STOCK_PKGS, *bench_core._STOCK_OPTIONAL),
    "build_sandbox._TOOLCHAIN_PACKAGE": build_sandbox._TOOLCHAIN_PACKAGE.values(),
    "build_sandbox.MULTILIB_DEVEL": (build_sandbox.MULTILIB_DEVEL,),
    "build_sandbox.SPLIT_REPO_PACKAGES":
        [n for new in build_sandbox.SPLIT_REPO_PACKAGES.values() for n in new],
    "sysforge-toolchain.hook": _toolchain_hook_targets(),
    "dep_analysis._PROBED_MAKEDEPS": dep_analysis._PROBED_MAKEDEPS,
    "pkgbuild_meta._MUSL_MAKEDEPENDS": pkgbuild_meta._MUSL_MAKEDEPENDS,
    "archinstall_config._BASE_PACKAGES": archinstall_config._BASE_PACKAGES,
    "pkg_catalog.DESKTOP_CATALOG":
        [p for e in pkg_catalog.DESKTOP_CATALOG.values() if e.defaults.get("source") == "repo"
         for p in e.packages],
    "extras graphics tables": [*extras.GRAPHICS_OPTIONAL, *extras.GRAPHICS_SUGGESTED],
    "extras toolchain tables": [
        *extras.TOOLCHAIN_OPTIONAL, *extras.TOOLCHAIN_LEFTOVERS,
        *(use for use, _ in extras.TOOLCHAIN_LEFTOVERS.values() if use)],
    "extras kernel names": extras.KERNEL_OPTIONAL,
    "graphics_probe.LIB32_GRAPHICS_LOADERS": graphics_probe.LIB32_GRAPHICS_LOADERS,
    "PKGBUILD depends": _own_dependencies(),
}


@pytest.fixture(scope="module")
def layout():
    live = repo_layout.read()
    if not {"core", "extra"} <= live.repos:
        pytest.skip("no Arch sync databases")
    return live


@pytest.mark.parametrize("where", NAMED)
def test_every_official_package_sysforge_names_exists(layout, where):
    names = set(NAMED[where])
    assert names, f"{where} yielded no names: its parser or the list is broken"
    gone = names - layout.names - layout.groups
    if "multilib" not in layout.repos:
        gone = {n for n in gone if not n.startswith(("lib32-", "multilib-"))}
    assert not gone, f"{where} names packages no official repo has: {', '.join(sorted(gone))}"


def test_watched_pkgbases_have_the_members_sysforge_expects(layout):
    expected = json.loads(repo_layout.SNAPSHOT.read_text(encoding="utf-8"))
    changes = []
    for key, members in repo_layout.watched(layout).items():
        old, new = set(expected.get(key, ())), set(members)
        changes += [f"{key} no longer builds {n}" for n in sorted(old - new)]
        changes += [f"{key} now builds {n}" for n in sorted(new - old)]
    assert not changes, (
        "Arch changed packages sysforge handles:\n  " + "\n  ".join(changes)
        + "\nCheck each name with `git grep -w`, fix what assumed the old layout, "
        "then run `make repo-layout`.")


def _write_db(sync_dir, repo, *packages):
    import io
    import tarfile
    with tarfile.open(sync_dir / f"{repo}.db", "w:gz") as tar:
        for name, base in packages:
            data = (f"%FILENAME%\n{name}-1-1-any.pkg.tar.zst\n\n%NAME%\n{name}\n\n"
                    f"%BASE%\n{base}\n\n%PROVIDES%\n{name}-virtual=1\n\n").encode()
            info = tarfile.TarInfo(f"{name}-1-1/desc")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))


def test_a_split_and_a_removal_both_show(tmp_path):
    """The two shapes this exists for: clang-libs appearing, gcc-libs going."""
    _write_db(tmp_path, "core", ("gcc", "gcc"), ("libgcc", "gcc"))
    _write_db(tmp_path, "extra", ("clang", "llvm"), ("clang-libs", "llvm"))
    live = repo_layout.read(tmp_path)
    assert live.repos == {"core", "extra"}
    assert "gcc-virtual" in live.provides
    with pytest.raises(AssertionError) as exc:
        test_watched_pkgbases_have_the_members_sysforge_expects(live)
    assert "core/gcc no longer builds gcc-libs" in str(exc.value)
    assert "multilib/" not in str(exc.value)

    snapshot = json.loads(repo_layout.SNAPSHOT.read_text(encoding="utf-8"))
    assert "clang-libs" in snapshot["extra/llvm"]
    _write_db(tmp_path, "extra", ("clang-headers", "llvm"))
    with pytest.raises(AssertionError, match="extra/llvm now builds clang-headers"):
        test_watched_pkgbases_have_the_members_sysforge_expects(repo_layout.read(tmp_path))

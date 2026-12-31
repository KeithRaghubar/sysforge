# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""toolchain/build.py: the suite is built once, and building installs nothing."""
from unittest.mock import patch

import pytest

from sysforge import build_core
from sysforge.pipeline.stages.toolchain import build
from sysforge.primitives.makepkg_flags import SYNC_FLAGS
from tests.toolchain_helpers import (  # noqa: F401 — autouse fixture
    _toolchain_gates_clean,
    make_options,
    make_pkgbuild,
)

RUN = "sysforge.pipeline.stages.toolchain.build.makepkg_run"


@pytest.fixture
def built(tmp_path):
    """``built(map, **options)`` → the BuildOptions of each makepkg run."""
    def go(pkgbuild_map, **options):
        seen = []
        with patch(RUN, side_effect=lambda pb, options=None: seen.append((pb, options))):
            build.build_suite(pkgbuild_map, make_options(
                state_dir=tmp_path / "state", **{"makepkg_flags": [], **options}))
        return seen
    return go


def test_a_build_is_marked_as_the_stages_own(tmp_path, built):
    """``owner_stage`` is what makes ``sysforge update`` skip the suite."""
    [(_, opts)] = built({"llvm": make_pkgbuild(tmp_path, "llvm")})
    assert opts.owner_stage == "toolchain" and opts.toolchain_variant == "stock_llvm"
    assert opts.force_batch


def test_a_build_is_forced_and_never_installs(tmp_path, built):
    """3.5.0-B49: without --force a same-version package in PKGDEST makes
    makepkg exit 13 and is installed as this build."""
    [(_, opts)] = built({"llvm": make_pkgbuild(tmp_path, "llvm")},
                        makepkg_flags=["-i", "--install", "--noextract"])
    assert opts.extra_flags == ["--force", "--noextract"]


def test_split_members_share_one_build(tmp_path, built):
    pb, other = make_pkgbuild(tmp_path, "llvm"), make_pkgbuild(tmp_path, "spirv-llvm-translator")
    seen = built({"llvm": pb, "clang": pb, "lld": pb, "spirv-llvm-translator": other})
    assert [p for p, _ in seen] == [pb, other]
    assert [o.init_session for _, o in seen] == [True, False]


def test_missing_repo_deps_are_installed_by_sysforge_first(tmp_path, monkeypatch):
    """3.4.0-F1: makepkg never runs sudo, so --syncdeps is stripped and a
    member of the suite is never pulled from the repos as a dependency."""
    pb = make_pkgbuild(tmp_path, "llvm")
    order = []
    monkeypatch.setattr(build_core, "install_missing_repo_deps",
                        lambda paths, **k: order.append(("deps", paths, k["exclude"])))
    with patch(RUN, side_effect=lambda pb, options=None: order.append(
            ("build", options.strip_flags))):
        build.build_suite({"llvm": pb, "llvm-libs": pb}, make_options(
            makepkg_flags=["--syncdeps"], state_dir=tmp_path / "state"))
    assert order == [("deps", [pb], frozenset({"llvm", "llvm-libs"})), ("build", SYNC_FLAGS)]


def test_a_dry_run_builds_and_installs_nothing(tmp_path, built, monkeypatch, capsys):
    monkeypatch.setattr(build_core, "install_missing_repo_deps",
                        lambda *a, **k: pytest.fail("dry run installed dependencies"))
    assert built({"llvm": make_pkgbuild(tmp_path, "llvm")}, dry_run=True) == []
    assert "would build llvm" in "".join(capsys.readouterr())


def test_two_runs_cannot_build_at_once(tmp_path):
    with build.suite_lock(tmp_path), pytest.raises(RuntimeError, match="toolchain"), \
         build.suite_lock(tmp_path):
        pass

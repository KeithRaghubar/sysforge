# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""The deprecated PGO toolchain build (4.0.1-F7): what warns, what an unset
``pgo`` does, and ``pgo = false`` really putting the stock LLVM back."""

from unittest.mock import patch

import pytest

from sysforge.pipeline.stages.toolchain import ToolchainStage, pgo
from sysforge.pipeline.stages.toolchain import config as tconfig
from sysforge.pipeline.state import PipelineState
from sysforge.primitives import deprecations as dep
from sysforge.primitives import pacman, sudo_session
from sysforge.primitives.build_state import BuildState
from tests.toolchain_helpers import (  # noqa: F401 — autouse fixture
    _toolchain_gates_clean,
    _write_packages_repo_mode,
    make_options,
)

T = "sysforge.pipeline.stages.toolchain."
BOOTSTRAPPED = (
    "pkgname=llvm\npkgver=23.1.7\npkgrel=3\narch=(x86_64)\n"
    "_build_stage1() {\n  cmake -S llvm -B build-stage1\n}\n"
    'build() {\n  _build_stage1\n  cmake -S llvm -B build "${cmake_args[@]}"\n}\n')


@pytest.fixture
def warned(monkeypatch):
    seen = []
    dep._reset_warned()
    monkeypatch.setattr(dep.log, "warn", lambda tag, msg: seen.append(msg))
    yield seen
    dep._reset_warned()


@pytest.fixture
def stage(tmp_path, monkeypatch):
    """``run(toml, repo_mode=..., **options)`` → names handed to pacman, or None."""
    src = tmp_path / "src" / "llvm"
    src.mkdir(parents=True)
    (src / "PKGBUILD").write_text(BOOTSTRAPPED)
    monkeypatch.setattr(sudo_session, "authenticate", lambda: True)
    monkeypatch.setattr(pacman, "get_all_installed_packages",
                        lambda: {"llvm": "23.1.7-3", "clang": "23.1.7-3", "clang-libs": "23.1.7-3"})

    def run(toml, *, repo_mode="pacman", fails=False, **options):
        path = tmp_path / "toolchain.toml"
        path.write_text(f'enabled = true\ncompiler = "llvm"\npgo_store = "{tmp_path / "store"}"\n'
                        + toml + '\n[packages]\npgo = ["llvm"]\nnon_pgo = []\nlib32 = []\n')
        state = PipelineState(tmp_path / "state")
        cfg = {"paths": {"pkgbuild_src_dir": str(tmp_path / "src")},
               "packages_file": _write_packages_repo_mode(tmp_path, repo_mode)}
        with patch(T + "config.TOOLCHAIN_PATH", path), \
             patch(T + "pkgbuilds.sync_pkgbuild_dirs"), \
             patch(T + "identity.propagate_default_toolchain"), \
             patch("sysforge.primitives.pacman.install_repo_pkgs",
                   side_effect=RuntimeError("repo install failed") if fails else None) as install:
            ToolchainStage().run(cfg, state, make_options(
                state_dir=tmp_path / "state", no_update=True, **options))
        run.variant = state.get_stage_result("toolchain")["variant"]
        return install.call_args
    run.state_dir = tmp_path / "state"
    run.store = tmp_path / "store"
    return run


def _record(state_dir, name, *, mode="source_built", owner="toolchain"):
    bs = BuildState(state_dir)
    bs.record(name, "23.1.7", "3", "0", "llvm", state_dir, build_mode=mode, owner_stage=owner)
    bs.save()


def test_unset_pgo_installs_stock_when_nothing_can_be_trained(stage, warned):
    call = stage("", dry_run=False)
    assert call.args[0] == ["llvm"] and call.kwargs == {"needed": True}
    assert stage.variant == "stock_llvm"
    assert warned == []


def test_unset_pgo_builds_once_under_build_from_source(stage, warned):
    assert stage("", repo_mode="build_from_source", dry_run=True) is None
    assert stage.variant == "stock_llvm"
    assert warned == []


@pytest.mark.parametrize("toml, options", [
    ("pgo = true", {}), ("", {"rebuild_profdata": True}), ("", {"bolt": True}),
])
def test_asking_for_pgo_keeps_the_pgo_path(stage, warned, toml, options):
    assert stage(toml, dry_run=True, **options) is None
    assert stage.variant == "pgo_llvm"
    assert any("`toolchain.pgo` is deprecated" in w and "5.0.0" in w for w in warned)


def test_unset_pgo_still_reuses_a_saved_profile_and_warns(stage, warned):
    stage.store.mkdir()
    (stage.store / "clang.profdata").write_bytes(b"x")
    (stage.store / "clang.profdata.version").write_text("23\n")
    assert stage("", dry_run=True) is None
    assert stage.variant == "pgo_llvm"
    assert any("`toolchain.pgo` is deprecated" in w for w in warned)


def test_a_recipe_that_can_be_trained_on_is_not_affected(tmp_path):
    pb = tmp_path / "PKGBUILD"
    pb.write_text("pkgname=llvm\npkgver=23.1.7\nbuild() {\n  cmake -S llvm -B build\n}\n")
    assert not pgo.cannot_train({"llvm": pb}, tmp_path / "store")
    pb.write_text(BOOTSTRAPPED)
    assert pgo.cannot_train({"llvm": pb}, tmp_path / "store")


def test_pgo_off_is_quiet_whatever_else_is_set(stage, warned):
    stage('pgo = false\nreuse_unchanged = true\nreuse_dep_match = "loose"\n[bolt]\nenabled = true',
          dry_run=True)
    assert warned == []


def test_pgo_off_replaces_every_sysforge_build_and_forgets_it(stage, warned):
    _record(stage.state_dir, "llvm")
    _record(stage.state_dir, "clang-libs", mode="bolt_llvm")  # not in [packages]
    _record(stage.state_dir, "lldb")                          # recorded, not installed
    _record(stage.state_dir, "htop", owner=None)              # not the toolchain's
    call = stage("pgo = false", dry_run=False)
    assert sorted(call.args[0]) == ["clang-libs", "llvm"]
    assert call.kwargs == {"needed": False}
    assert set(BuildState(stage.state_dir).all_packages()) == {"htop"}


def test_pgo_off_dry_run_keeps_the_records(stage):
    _record(stage.state_dir, "llvm")
    assert stage("pgo = false", dry_run=True) is None
    assert "llvm" in BuildState(stage.state_dir).all_packages()


def test_a_failed_stock_install_keeps_the_records(stage):
    _record(stage.state_dir, "llvm")
    with pytest.raises(RuntimeError, match="repo install failed"):
        stage("pgo = false", dry_run=False, fails=True)
    assert "llvm" in BuildState(stage.state_dir).all_packages()


@pytest.mark.parametrize("option, value, flag", [
    ("rebuild_profdata", True, "--rebuild-profdata"),
    ("reuse_built", True, "--reuse-built"), ("reuse_built", False, "--reuse-built"),
    ("bolt", True, "--bolt"), ("bolt", False, "--bolt"),
    ("build_docs", False, "--docs"),
    ("bolt_only", True, "--bolt-only"), ("install_only", True, "--install-only"),
])
def test_each_flag_warns_in_either_spelling(warned, option, value, flag):
    tconfig.warn_deprecated_flags(make_options(**{option: value}))
    assert len(warned) == 1 and f"`run toolchain {flag}`" in warned[0]


def test_no_flag_no_warning(warned):
    tconfig.warn_deprecated_flags(make_options())
    assert warned == []


def test_each_pgo_only_key_in_use_warns(warned):
    raw = {"compiler": "llvm", "pgo": True, "pgo_store": "/x", "pgo_staging3": "/y",
           "reuse_unchanged": True, "reuse_dep_match": "loose", "build_docs": True,
           "bolt": {"enabled": True}, "packages": {"training_corpus": ["llvm", "mesa"]}}
    tcfg = tconfig.ToolchainConfig.from_toml(raw)
    assert tcfg is not None
    tconfig.warn_deprecated_keys(tcfg)
    named = {w.split("`")[1] for w in warned}
    assert named == {d.surface for d in dep._REGISTRY if d.surface.startswith("toolchain.")}


def test_a_setting_the_flag_decided_is_not_blamed_on_the_key(warned):
    tcfg = tconfig.ToolchainConfig.from_toml({"compiler": "llvm", "pgo": True})
    assert tcfg is not None
    tconfig.warn_deprecated_keys(tcfg.with_run_overrides(make_options(bolt=True)))
    assert len(warned) == 1


def test_install_repo_pkgs_needed_flag():
    with patch("sysforge.primitives.pacman.subprocess.run") as run, \
         patch("sysforge.primitives.pacman.ensure_credentials"):
        run.return_value.returncode = 0
        pacman.install_repo_pkgs(["llvm"])
        pacman.install_repo_pkgs(["llvm"], needed=False)
    assert "--needed" in run.call_args_list[0].args[0]
    assert "--needed" not in run.call_args_list[1].args[0]

# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""``run toolchain`` under repo_mode = "pacman": the repos' LLVM goes in, and
replaces whatever the stage built before, the removed PGO build included."""
from unittest.mock import patch

import pytest

from sysforge.pipeline.stages.toolchain import ToolchainStage, identity
from sysforge.pipeline.state import PipelineState
from sysforge.primitives import pacman, sudo_session
from sysforge.primitives.build_state import BuildState
from tests.toolchain_helpers import (  # noqa: F401 — autouse fixture
    _toolchain_gates_clean,
    _write_packages_repo_mode,
    make_options,
)

T = "sysforge.pipeline.stages.toolchain."


@pytest.fixture
def stage(tmp_path, monkeypatch):
    """``run(toml, packages=…, **options)`` → the call handed to pacman, or None."""
    monkeypatch.setattr(sudo_session, "authenticate", lambda: True)
    monkeypatch.setattr(pacman, "get_all_installed_packages",
                        lambda: {"llvm": "23.1.7-3", "clang": "23.1.7-3", "clang-libs": "23.1.7-3"})

    def run(toml="", *, packages='suite = ["llvm"]', fails=False, **options):
        path = tmp_path / "toolchain.toml"
        path.write_text('enabled = true\ncompiler = "llvm"\n' + toml
                        + f"\n[packages]\n{packages}\nlib32 = []\n")
        state = PipelineState(tmp_path / "state")
        with patch(T + "config.TOOLCHAIN_PATH", path), \
             patch("sysforge.primitives.pacman.install_repo_pkgs",
                   side_effect=RuntimeError("repo install failed") if fails else None) as install:
            ToolchainStage().run(
                {"packages_file": _write_packages_repo_mode(tmp_path, "pacman")}, state,
                make_options(state_dir=tmp_path / "state", no_update=True, **options))
        run.variant = state.get_stage_result("toolchain")["variant"]
        return install.call_args
    run.state_dir = tmp_path / "state"
    return run


def _record(state_dir, name, *, mode="source_built", owner="toolchain", variant="stock_llvm"):
    bs = BuildState(state_dir)
    bs.record(name, "23.1.7", "3", "0", "llvm", state_dir, build_mode=mode, owner_stage=owner,
              toolchain_variant=variant)
    bs.save()


def test_nothing_built_before_installs_what_is_missing(stage):
    call = stage(dry_run=False)
    assert call.args[0] == ["llvm"] and call.kwargs == {"needed": True}
    assert stage.variant == "stock_llvm"


def test_every_earlier_build_is_replaced_and_forgotten(stage):
    _record(stage.state_dir, "llvm", variant="pgo_llvm")
    _record(stage.state_dir, "clang-libs", mode="bolt_llvm", variant="pgo_llvm")
    _record(stage.state_dir, "lldb")              # recorded, not installed
    _record(stage.state_dir, "htop", owner=None)  # not the toolchain's
    call = stage(dry_run=False)
    assert sorted(call.args[0]) == ["clang-libs", "llvm"]
    assert call.kwargs == {"needed": False}
    assert set(BuildState(stage.state_dir).all_packages()) == {"htop"}


def test_settings_of_the_removed_pgo_build_do_not_stop_the_install(stage, capsys, monkeypatch):
    from sysforge import log
    monkeypatch.setattr(log, "_verbosity", 3, raising=False)
    call = stage('pgo = true\nreuse_unchanged = true\n[bolt]\nenabled = true', dry_run=False)
    assert call.args[0] == ["llvm"]
    assert stage.variant == "stock_llvm"
    err = "".join(capsys.readouterr())
    assert "pgo, reuse_unchanged, [bolt]" in err and "sysforge config clean" in err


def test_a_dry_run_keeps_the_records(stage):
    _record(stage.state_dir, "llvm")
    assert stage(dry_run=True) is None
    assert "llvm" in BuildState(stage.state_dir).all_packages()


def test_a_failed_install_keeps_the_records(stage):
    _record(stage.state_dir, "llvm")
    with pytest.raises(RuntimeError, match="repo install failed"):
        stage(dry_run=False, fails=True)
    assert "llvm" in BuildState(stage.state_dir).all_packages()


@pytest.mark.parametrize("mode, variant, expected", [
    ("source_built", "pgo_llvm", "pgo_llvm"),
    ("bolt_llvm", "pgo_llvm", "pgo_llvm"),
    ("source_built", "stock_llvm", "stock_llvm"),
    ("pacman", "pgo_llvm", "stock_llvm"),   # pacman replaced the old build
])
def test_skip_build_registers_the_variant_clang_was_recorded_with(stage, mode, variant, expected):
    _record(stage.state_dir, "clang", mode=mode, variant=variant)
    assert identity.installed_variant(stage.state_dir) == expected
    stage("skip_build = true", dry_run=False)
    assert stage.variant == expected


def test_skip_build_without_a_record_is_the_stock_clang(tmp_path):
    assert identity.installed_variant(tmp_path) == "stock_llvm"


def test_install_repo_pkgs_needed_flag():
    with patch("sysforge.primitives.pacman.subprocess.run") as run, \
         patch("sysforge.primitives.pacman.ensure_credentials"):
        run.return_value.returncode = 0
        pacman.install_repo_pkgs(["llvm"])
        pacman.install_repo_pkgs(["llvm"], needed=False)
    assert "--needed" in run.call_args_list[0].args[0]
    assert "--needed" not in run.call_args_list[1].args[0]


@pytest.mark.parametrize("toml, said", [("pgo = true\n", True), ("", False)])
def test_a_retired_setting_is_named_without_v(stage, quiet_at_default, toml, said):
    """``pgo = true`` used to mean an hours-long build: a default run says why
    it installed the repos' suite instead (4.0.1-F8)."""
    out, _ = quiet_at_default(lambda: stage(toml))
    assert ("toolchain.toml still sets pgo" in out) is said
    assert ("sysforge config clean" in out) is said


def test_the_old_package_lists_stop_the_run_before_anything_changes(stage):
    """4.3.0-F1: ignoring a shortened list would install the whole suite."""
    _record(stage.state_dir, "llvm")
    with pytest.raises(RuntimeError, match=r"\[packages\] pgo.*sysforge config clean"):
        stage(packages='pgo = ["llvm"]', dry_run=False)
    assert "llvm" in BuildState(stage.state_dir).all_packages()


def test_a_run_that_never_reads_the_lists_is_not_stopped(stage):
    assert stage("skip_build = true", packages='pgo = ["llvm"]', dry_run=False) is None
    assert stage.variant == "stock_llvm"

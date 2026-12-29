# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""
test_stage_toolchain.py — ToolchainStage.run() end to end.

Whole-stage behaviour: the GCC register-only path, the LLVM single pass,
the PGO 4-pass, skip_build, repo-install mode, and the sequencing between
gates, build and install. The per-module unit tests live in the sibling
test_toolchain_*.py files (3.2.0-F2).

Mocks makepkg_wrapper.run() and subprocess so nothing real is built.
"""
from pathlib import Path
from sysforge.pipeline.stages.toolchain.constants import DEFAULT_LLVM_LIB32
from sysforge.pipeline.stages.toolchain.constants import DEFAULT_LLVM_SUITE
from sysforge.pipeline.stages.toolchain.stage import ToolchainStage
from sysforge.pipeline.state import PipelineState
from unittest.mock import MagicMock
from unittest.mock import patch
import pytest

from tests.toolchain_helpers import (  # noqa: F401 — autouse fixture
    _bootstrap_missing,
    _sentinel_exists,
    _source_build_setup,
    _toolchain_gates_clean,
    _write_packages_repo_mode,
    make_options,
    make_pkgbuild,
)


def test_toolchain_stage_noop_when_absent(tmp_path):
    state = PipelineState(tmp_path / "state")
    options = make_options()
    config = {}

    with patch("sysforge.pipeline.stages.toolchain.config.TOOLCHAIN_PATH",
               tmp_path / "nonexistent.toml"):
        ToolchainStage().run(config, state, options)

    # No result written
    assert state.get_stage_result("toolchain") == {}

def test_toolchain_stage_gcc_registers_paths_without_building(tmp_path):
    """compiler="gcc" writes /usr/bin/gcc paths into state and returns
    without resolving PKGBUILDs, syncing sources, or invoking makepkg."""
    toml_path = tmp_path / "toolchain.toml"
    toml_path.write_text('enabled = true\ncompiler = "gcc"\n')

    state = PipelineState(tmp_path / "state")
    # Empty pkgbuild dir on purpose: if the stage tries to resolve any
    # PKGBUILD, the resolver will raise — proving no build path runs.
    config = {"paths": {"pkgbuild_src_dir": str(tmp_path / "empty")}}
    options = make_options(dry_run=False)

    with patch("sysforge.pipeline.stages.toolchain.config.TOOLCHAIN_PATH", toml_path), \
         patch("sysforge.pipeline.stages.toolchain.build.makepkg_run") as makepkg_mock, \
         patch("sysforge.pipeline.stages.toolchain.pkgbuilds"
               ".resolve_all_pkgbuilds") as resolve_mock:
        ToolchainStage().run(config, state, options)

    result = state.get_stage_result("toolchain")
    assert result["cc"] == "/usr/bin/gcc"
    assert result["cxx"] == "/usr/bin/g++"
    assert "ld" not in result
    assert result["variant"] == "gcc"
    makepkg_mock.assert_not_called()
    resolve_mock.assert_not_called()

def test_toolchain_stage_default_compiler_is_gcc_register_only(tmp_path):
    """Implicit default (no 'compiler' key) resolves to gcc and registers
    system paths without building."""
    toml_path = tmp_path / "toolchain.toml"
    toml_path.write_text('enabled = true\n')

    state = PipelineState(tmp_path / "state")
    config = {"paths": {"pkgbuild_src_dir": str(tmp_path / "empty")}}
    options = make_options(dry_run=False)

    with patch("sysforge.pipeline.stages.toolchain.config.TOOLCHAIN_PATH", toml_path), \
         patch("sysforge.pipeline.stages.toolchain.build.makepkg_run") as makepkg_mock:
        ToolchainStage().run(config, state, options)

    result = state.get_stage_result("toolchain")
    assert result["cc"] == "/usr/bin/gcc"
    assert result["cxx"] == "/usr/bin/g++"
    assert "ld" not in result
    assert result["variant"] == "gcc"
    makepkg_mock.assert_not_called()

def test_toolchain_stage_llvm_dry_run(tmp_path):
    toml_path = tmp_path / "toolchain.toml"
    toml_path.write_text('enabled = true\ncompiler = "llvm"\n')

    pkgbuild_dir = tmp_path / "builds"
    for name in DEFAULT_LLVM_SUITE + DEFAULT_LLVM_LIB32:
        make_pkgbuild(pkgbuild_dir, name)

    state = PipelineState(tmp_path / "state")
    config = {"paths": {"pkgbuild_src_dir": str(pkgbuild_dir)}}
    options = make_options(dry_run=True)

    with patch("sysforge.pipeline.stages.toolchain.config.TOOLCHAIN_PATH", toml_path):
        ToolchainStage().run(config, state, options)

    result = state.get_stage_result("toolchain")
    assert result["cc"] == "/usr/bin/clang"
    assert result["cxx"] == "/usr/bin/clang++"
    assert result["ld"] == "lld"
    assert result["variant"] == "stock_llvm"

def test_toolchain_stage_llvm_pacman_installs_from_repo(tmp_path):
    """compiler=llvm, repo_mode=pacman → install the LLVM suite from
    the repos via install_repo_pkgs; never resolve PKGBUILDs or build."""
    toml_path = tmp_path / "toolchain.toml"
    toml_path.write_text('enabled = true\ncompiler = "llvm"\n')

    state = PipelineState(tmp_path / "state")
    # Empty pkgbuild dir: any build path would raise on resolution.
    config = {
        "paths": {"pkgbuild_src_dir": str(tmp_path / "empty")},
        "packages_file": _write_packages_repo_mode(tmp_path, "pacman"),
    }
    options = make_options(dry_run=False, state_dir=str(tmp_path / "sdir"))

    with patch("sysforge.pipeline.stages.toolchain.config.TOOLCHAIN_PATH", toml_path), \
         patch("sysforge.primitives.pacman.install_repo_pkgs") as install_mock, \
         patch("sysforge.pipeline.stages.toolchain.pkgbuilds"
               ".resolve_all_pkgbuilds") as resolve_mock:
        ToolchainStage().run(config, state, options)

    install_mock.assert_called_once()
    installed = install_mock.call_args.args[0]
    assert set(DEFAULT_LLVM_SUITE).issubset(set(installed))
    resolve_mock.assert_not_called()

    result = state.get_stage_result("toolchain")
    assert result["cc"] == "/usr/bin/clang"
    assert result["cxx"] == "/usr/bin/clang++"
    assert result["ld"] == "lld"
    assert result["variant"] == "stock_llvm"

def test_toolchain_stage_llvm_pacman_dry_run_skips_install(tmp_path):
    """Dry-run repo-install: log intent, write state, but never call pacman."""
    toml_path = tmp_path / "toolchain.toml"
    toml_path.write_text('enabled = true\ncompiler = "llvm"\n')

    state = PipelineState(tmp_path / "state")
    config = {
        "paths": {"pkgbuild_src_dir": str(tmp_path / "empty")},
        "packages_file": _write_packages_repo_mode(tmp_path, "pacman"),
    }
    options = make_options(dry_run=True, state_dir=str(tmp_path / "sdir"))

    with patch("sysforge.pipeline.stages.toolchain.config.TOOLCHAIN_PATH", toml_path), \
         patch("sysforge.primitives.pacman.install_repo_pkgs") as install_mock:
        ToolchainStage().run(config, state, options)

    install_mock.assert_not_called()
    result = state.get_stage_result("toolchain")
    assert result["variant"] == "stock_llvm"

def test_toolchain_stage_llvm_source_mode_builds(tmp_path):
    """compiler=llvm, repo_mode=build_from_source → single-pass build
    (no repo install)."""
    toml_path = tmp_path / "toolchain.toml"
    toml_path.write_text('enabled = true\ncompiler = "llvm"\n')

    pkgbuild_dir = tmp_path / "builds"
    for name in DEFAULT_LLVM_SUITE + DEFAULT_LLVM_LIB32:
        make_pkgbuild(pkgbuild_dir, name)

    state = PipelineState(tmp_path / "state")
    config = {
        "paths": {"pkgbuild_src_dir": str(pkgbuild_dir)},
        "packages_file": _write_packages_repo_mode(tmp_path, "build_from_source"),
    }
    options = make_options(dry_run=True)

    with patch("sysforge.pipeline.stages.toolchain.config.TOOLCHAIN_PATH", toml_path), \
         patch("sysforge.primitives.pacman.install_repo_pkgs") as install_mock:
        ToolchainStage().run(config, state, options)

    install_mock.assert_not_called()
    result = state.get_stage_result("toolchain")
    assert result["variant"] == "stock_llvm"

def test_toolchain_stage_custom_packages(tmp_path):
    toml_path = tmp_path / "toolchain.toml"
    toml_path.write_text(
        'enabled = true\ncompiler = "llvm"\n'
        '[packages]\npgo = ["llvm", "clang"]\nnon_pgo = []\nlib32 = []\n'
    )

    pkgbuild_dir = tmp_path / "builds"
    make_pkgbuild(pkgbuild_dir, "llvm")
    make_pkgbuild(pkgbuild_dir, "clang")

    state = PipelineState(tmp_path / "state")
    config = {"paths": {"pkgbuild_src_dir": str(pkgbuild_dir)}}
    options = make_options(dry_run=True)

    with patch("sysforge.pipeline.stages.toolchain.config.TOOLCHAIN_PATH", toml_path):
        ToolchainStage().run(config, state, options)

    result = state.get_stage_result("toolchain")
    assert result["cc"] == "/usr/bin/clang"

def test_toolchain_skip_build_gcc(tmp_path):
    """skip_build=true registers gcc paths in state without building anything."""
    toml_path = tmp_path / "toolchain.toml"
    toml_path.write_text('enabled = true\ncompiler = "gcc"\nskip_build = true\n')
    state = PipelineState(tmp_path / "state")

    with patch("sysforge.pipeline.stages.toolchain.config.TOOLCHAIN_PATH", toml_path):
        ToolchainStage().run({}, state, make_options())

    result = state.get_stage_result("toolchain")
    assert result["cc"] == "/usr/bin/gcc"
    assert result["cxx"] == "/usr/bin/g++"
    assert "ld" not in result

def test_toolchain_skip_build_llvm(tmp_path):
    """skip_build=true registers clang paths in state without building anything."""
    toml_path = tmp_path / "toolchain.toml"
    toml_path.write_text('enabled = true\ncompiler = "llvm"\nskip_build = true\n')
    state = PipelineState(tmp_path / "state")

    with patch("sysforge.pipeline.stages.toolchain.config.TOOLCHAIN_PATH", toml_path):
        ToolchainStage().run({}, state, make_options())

    result = state.get_stage_result("toolchain")
    assert result["cc"] == "/usr/bin/clang"
    assert result["cxx"] == "/usr/bin/clang++"
    assert result["ld"] == "lld"

def test_toolchain_state_overwrites_on_llvm_to_gcc_switch(tmp_path):
    """llvm→gcc switch must drop the stale 'ld' key from pipeline state.

    The state-write at run() end uses set_stage_result(), which replaces
    the result dict wholesale (state.py:324). A future refactor that
    switched to partial-update semantics would leak ld=lld into the gcc
    run; this test pins the structural overwrite invariant."""
    state = PipelineState(tmp_path / "state")
    toml_path = tmp_path / "toolchain.toml"

    # Run 1: llvm skip_build (no real makepkg)
    toml_path.write_text('enabled = true\ncompiler = "llvm"\nskip_build = true\n')
    with patch("sysforge.pipeline.stages.toolchain.config.TOOLCHAIN_PATH", toml_path):
        ToolchainStage().run({}, state, make_options())
    r1 = state.get_stage_result("toolchain")
    assert r1.get("ld") == "lld"
    assert r1.get("cc") == "/usr/bin/clang"

    # Run 2: switch to gcc — same state object
    toml_path.write_text('enabled = true\ncompiler = "gcc"\n')
    with patch("sysforge.pipeline.stages.toolchain.config.TOOLCHAIN_PATH", toml_path):
        ToolchainStage().run({}, state, make_options())
    r2 = state.get_stage_result("toolchain")
    assert r2.get("cc") == "/usr/bin/gcc"
    assert "ld" not in r2  # stale 'ld' must not leak across the switch

def test_toolchain_state_overwrites_on_gcc_to_llvm_switch(tmp_path):
    """gcc→llvm switch must populate the 'ld' key (lld)."""
    state = PipelineState(tmp_path / "state")
    toml_path = tmp_path / "toolchain.toml"

    toml_path.write_text('enabled = true\ncompiler = "gcc"\n')
    with patch("sysforge.pipeline.stages.toolchain.config.TOOLCHAIN_PATH", toml_path):
        ToolchainStage().run({}, state, make_options())
    r1 = state.get_stage_result("toolchain")
    assert r1.get("cc") == "/usr/bin/gcc"
    assert "ld" not in r1

    toml_path.write_text('enabled = true\ncompiler = "llvm"\nskip_build = true\n')
    with patch("sysforge.pipeline.stages.toolchain.config.TOOLCHAIN_PATH", toml_path):
        ToolchainStage().run({}, state, make_options())
    r2 = state.get_stage_result("toolchain")
    assert r2.get("cc") == "/usr/bin/clang"
    assert r2.get("ld") == "lld"

def test_toolchain_disabled_clears_prior_state(tmp_path):
    """enabled=false must wipe any prior cc/cxx/ld result from state.

    Without this, disabling the stage after a prior llvm run would leave
    clang/lld as the propagated CC/LD for the packages and kernel stages
    even though the user opted out."""
    state = PipelineState(tmp_path / "state")
    state.set_stage_result("toolchain", {
        "cc": "/usr/bin/clang", "cxx": "/usr/bin/clang++", "ld": "lld",
    })
    toml_path = tmp_path / "toolchain.toml"
    toml_path.write_text('enabled = false\n')

    with patch("sysforge.pipeline.stages.toolchain.config.TOOLCHAIN_PATH", toml_path):
        ToolchainStage().run({}, state, make_options())

    assert state.get_stage_result("toolchain") == {}

def test_toolchain_absent_clears_prior_state(tmp_path):
    """toolchain.toml deleted between runs — same wipe behavior."""
    state = PipelineState(tmp_path / "state")
    state.set_stage_result("toolchain", {"cc": "/usr/bin/clang"})

    with patch("sysforge.pipeline.stages.toolchain.config.TOOLCHAIN_PATH",
               tmp_path / "nonexistent.toml"):
        ToolchainStage().run({}, state, make_options())

    assert state.get_stage_result("toolchain") == {}

def test_toolchain_disabled_no_op_when_no_prior_state(tmp_path):
    """enabled=false with no prior state must not write to state."""
    state = PipelineState(tmp_path / "state")
    state.save = MagicMock(wraps=state.save)
    toml_path = tmp_path / "toolchain.toml"
    toml_path.write_text('enabled = false\n')

    with patch("sysforge.pipeline.stages.toolchain.config.TOOLCHAIN_PATH", toml_path):
        ToolchainStage().run({}, state, make_options())

    state.save.assert_not_called()

def test_toolchain_stage_missing_pkgbuild_raises(tmp_path):
    """LLVM path raises when PKGBUILDs can't be resolved.

    (The GCC path is register-only and never resolves PKGBUILDs, so this
    failure mode only applies to compiler="llvm".)"""
    toml_path = tmp_path / "toolchain.toml"
    toml_path.write_text('enabled = true\ncompiler = "llvm"\n')

    state = PipelineState(tmp_path / "state")
    config = {"paths": {"pkgbuild_src_dir": str(tmp_path / "empty")}}
    options = make_options()

    with patch("sysforge.pipeline.stages.toolchain.config.TOOLCHAIN_PATH", toml_path), \
         patch("sysforge.primitives.aur.is_repo_package", return_value=False), \
         patch("sysforge.primitives.aur.aur_info", return_value={}):
        with pytest.raises(RuntimeError, match="Could not resolve PKGBUILDs"):
            ToolchainStage().run(config, state, options)

def test_gate1_version_skew_aborts_before_build(tmp_path, monkeypatch):
    """A Gate-1 pkgver-skew brick raises before any makepkg call, no sentinel."""
    from sysforge.primitives import toolchain_safety as _ts
    toml_path, state, config, options = _source_build_setup(tmp_path)

    skew = _ts.ToolchainFinding(
        "error", "pkgver_lockstep", "LLVM PKGBUILD pkgver skew", is_brick=True,
    )
    monkeypatch.setattr(_ts, "check_pkgver_lockstep", lambda pv: skew)

    with patch("sysforge.pipeline.stages.toolchain.config.TOOLCHAIN_PATH", toml_path), \
         patch("sysforge.pipeline.stages.toolchain.build.makepkg_run") as makepkg_mock, \
         patch("sysforge.pipeline.stages.toolchain.pkgbuilds.sync_pkgbuild_dirs"), \
         patch("sys.stdin.isatty", return_value=False):
        with pytest.raises(RuntimeError, match="Gate 1 .pkgver_lockstep."):
            ToolchainStage().run(config, state, options)

    makepkg_mock.assert_not_called()
    assert not _sentinel_exists(tmp_path / "state")

def test_gate1_build_space_aborts_overridable(tmp_path, monkeypatch):
    """A build-space brick aborts; --allow-low-build-space bypasses it."""
    from sysforge.primitives import toolchain_safety as _ts
    toml_path, state, config, options = _source_build_setup(tmp_path)

    short = _ts.ToolchainFinding(
        "error", "build_space", "only 5 GiB free", is_brick=True,
    )
    monkeypatch.setattr(_ts, "check_build_space", lambda *a, **k: short)

    with patch("sysforge.pipeline.stages.toolchain.config.TOOLCHAIN_PATH", toml_path), \
         patch("sysforge.pipeline.stages.toolchain.build.makepkg_run"), \
         patch("sysforge.pipeline.stages.toolchain.pkgbuilds.sync_pkgbuild_dirs"), \
         patch("sysforge.pipeline.stages.toolchain.install.install_suite"), \
         patch("sysforge.pipeline.stages.toolchain.verify.verify_llvm_install", return_value=[]), \
         patch("sys.stdin.isatty", return_value=False):
        with pytest.raises(RuntimeError, match="Gate 1 .build_space."):
            ToolchainStage().run(config, state, options)

        # Override → the brick is skipped and the run proceeds.
        options.allow_low_build_space = True
        ToolchainStage().run(config, state, options)
    assert state.get_stage_result("toolchain")["variant"] == "stock_llvm"

def test_gate1_dry_run_downgrades_brick_to_warning(tmp_path, monkeypatch):
    """In dry-run a Gate-1 brick warns instead of aborting."""
    from sysforge.primitives import toolchain_safety as _ts
    toml_path, state, config, options = _source_build_setup(tmp_path)
    options.dry_run = True

    short = _ts.ToolchainFinding(
        "error", "build_space", "only 5 GiB free", is_brick=True,
    )
    monkeypatch.setattr(_ts, "check_build_space", lambda *a, **k: short)

    with patch("sysforge.pipeline.stages.toolchain.config.TOOLCHAIN_PATH", toml_path), \
         patch("sysforge.pipeline.stages.toolchain.pkgbuilds.sync_pkgbuild_dirs"):
        ToolchainStage().run(config, state, options)  # must not raise

def test_gate1_auto_installs_missing_bootstrap_clang(tmp_path, monkeypatch):
    """A clean machine with no clang/lld gets the bootstrap suite installed
    by Gate 1 rather than being bricked — the Pass-1 compiler is a build
    prerequisite the pipeline can satisfy itself."""
    from sysforge.primitives import toolchain_safety as _ts
    toml_path, state, config, options = _source_build_setup(tmp_path)

    calls = iter([_bootstrap_missing("smoke:clang_missing", "smoke:lld_missing"), []])
    monkeypatch.setattr(_ts, "smoke_test_compilers", lambda: next(calls))

    with patch("sysforge.pipeline.stages.toolchain.config.TOOLCHAIN_PATH", toml_path), \
         patch("sysforge.primitives.pacman.install_repo_pkgs") as install_mock, \
         patch("sysforge.pipeline.stages.toolchain.build.makepkg_run"), \
         patch("sysforge.pipeline.stages.toolchain.pkgbuilds.sync_pkgbuild_dirs"), \
         patch("sysforge.pipeline.stages.toolchain.install.install_suite"), \
         patch("sysforge.pipeline.stages.toolchain.verify.verify_llvm_install", return_value=[]), \
         patch("sys.stdin.isatty", return_value=False):
        ToolchainStage().run(config, state, options)  # must not raise

    install_mock.assert_called_once_with(["clang", "lld"])
    assert state.get_stage_result("toolchain")["variant"] == "stock_llvm"

def test_gate1_bricks_when_bootstrap_install_does_not_help(tmp_path, monkeypatch):
    """If the re-probe still fails after the install, the brick stands."""
    from sysforge.primitives import toolchain_safety as _ts
    toml_path, state, config, options = _source_build_setup(tmp_path)

    calls = iter([
        _bootstrap_missing("smoke:clang_missing"),
        _bootstrap_missing("smoke:clang_missing"),
    ])
    monkeypatch.setattr(_ts, "smoke_test_compilers", lambda: next(calls))

    with patch("sysforge.pipeline.stages.toolchain.config.TOOLCHAIN_PATH", toml_path), \
         patch("sysforge.primitives.pacman.install_repo_pkgs"), \
         patch("sysforge.pipeline.stages.toolchain.build.makepkg_run") as makepkg_mock, \
         patch("sysforge.pipeline.stages.toolchain.pkgbuilds.sync_pkgbuild_dirs"), \
         patch("sys.stdin.isatty", return_value=False):
        with pytest.raises(RuntimeError, match="Gate 1 .smoke:clang_missing."):
            ToolchainStage().run(config, state, options)

    makepkg_mock.assert_not_called()

def test_gate1_broken_clang_is_not_auto_installed(tmp_path, monkeypatch):
    """A *broken* clang is a mismatched-package problem, not a missing one —
    reinstalling it blindly is not the remediation, so it bricks directly."""
    from sysforge.primitives import toolchain_safety as _ts
    toml_path, state, config, options = _source_build_setup(tmp_path)

    monkeypatch.setattr(
        _ts, "smoke_test_compilers", lambda: _bootstrap_missing("smoke:clang_broken")
    )

    with patch("sysforge.pipeline.stages.toolchain.config.TOOLCHAIN_PATH", toml_path), \
         patch("sysforge.primitives.pacman.install_repo_pkgs") as install_mock, \
         patch("sysforge.pipeline.stages.toolchain.pkgbuilds.sync_pkgbuild_dirs"), \
         patch("sys.stdin.isatty", return_value=False):
        with pytest.raises(RuntimeError, match="Gate 1 .smoke:clang_broken."):
            ToolchainStage().run(config, state, options)

    install_mock.assert_not_called()

def test_gate1_dry_run_previews_bootstrap_install(tmp_path, monkeypatch):
    """Dry-run never mutates: the bootstrap install is previewed, not run."""
    from sysforge.primitives import toolchain_safety as _ts
    toml_path, state, config, options = _source_build_setup(tmp_path)
    options.dry_run = True

    monkeypatch.setattr(
        _ts, "smoke_test_compilers", lambda: _bootstrap_missing("smoke:clang_missing")
    )

    with patch("sysforge.pipeline.stages.toolchain.config.TOOLCHAIN_PATH", toml_path), \
         patch("sysforge.primitives.pacman.install_repo_pkgs") as install_mock, \
         patch("sysforge.pipeline.stages.toolchain.pkgbuilds.sync_pkgbuild_dirs"):
        ToolchainStage().run(config, state, options)  # must not raise

    install_mock.assert_not_called()

def test_single_pass_builds_without_install_then_batches(tmp_path, monkeypatch):
    """The non-PGO path builds with install=False, audits (Gate 2), then
    installs via pgo_install inside the sentinel — no per-package install."""
    toml_path, state, config, options = _source_build_setup(tmp_path)

    build_calls = []

    def fake_run(pkgbuild_path, options=None):
        build_calls.append({
            "install": "--install" in list(options.extra_flags or []) if options else False,
            "owner_stage": options.owner_stage if options else None,
        })

    install_calls = []
    with patch("sysforge.pipeline.stages.toolchain.config.TOOLCHAIN_PATH", toml_path), \
         patch("sysforge.pipeline.stages.toolchain.build.makepkg_run", side_effect=fake_run), \
         patch("sysforge.pipeline.stages.toolchain.pkgbuilds.sync_pkgbuild_dirs"), \
         patch("sysforge.pipeline.stages.toolchain.install.install_suite",
               side_effect=lambda *a, **k: install_calls.append(a)), \
         patch("sysforge.pipeline.stages.toolchain.verify.verify_llvm_install", return_value=[]), \
         patch("sys.stdin.isatty", return_value=False):
        ToolchainStage().run(config, state, options)

    # Build passes never carry --install (split: install is the caller's job).
    assert build_calls and all(not c["install"] for c in build_calls)
    assert all(c["owner_stage"] == "toolchain" for c in build_calls)
    # Exactly one install step (batched), reached after the build.
    assert len(install_calls) == 1
    assert not _sentinel_exists(tmp_path / "state")  # cleared on success

def test_gate3_failure_auto_restores_and_clears_sentinel(tmp_path, monkeypatch):
    """Gate-3 verify failure → snapshot rollback succeeds → sentinel cleared, raise."""
    toml_path, state, config, options = _source_build_setup(tmp_path)

    # A complete snapshot (every member cached) so rollback can run.
    cached = tmp_path / "cache" / "llvm-22.1.5-1-x86_64.pkg.tar.zst"
    cached.parent.mkdir(parents=True)
    cached.touch()
    monkeypatch.setattr(
        "sysforge.primitives.pacman.cached_pkg_files_for",
        lambda names: {n: cached for n in names},
    )
    # The snapshot keeps only installed names (3.5.0-B76); pin "installed"
    # rather than read the host's pacman DB, which a CI container lacks.
    monkeypatch.setattr("sysforge.primitives.pacman.get_installed_version",
                        lambda name: "1")

    restored = {}
    with patch("sysforge.pipeline.stages.toolchain.config.TOOLCHAIN_PATH", toml_path), \
         patch("sysforge.pipeline.stages.toolchain.build.makepkg_run"), \
         patch("sysforge.pipeline.stages.toolchain.pkgbuilds.sync_pkgbuild_dirs"), \
         patch("sysforge.pipeline.stages.toolchain.install.install_suite"), \
         patch("sysforge.pipeline.stages.toolchain.verify.verify_llvm_install",
               return_value=["clang --version: exit 127"]), \
         patch("sysforge.primitives.pacman.batch_install_pkgs",
               side_effect=lambda files: restored.setdefault("files", files) or True), \
         patch("sys.stdin.isatty", return_value=False):
        with pytest.raises(RuntimeError, match="prior toolchain was restored"):
            ToolchainStage().run(config, state, options)

    assert restored.get("files")  # rollback ran
    assert not _sentinel_exists(tmp_path / "state")  # system whole → cleared

def test_gate3_expected_targets_sourced_from_resolved_set(tmp_path, monkeypatch):
    """Gate 3 verifies against the *resolved* LLVM targets (resolve_or_detect),
    not just toolchain.toml [llvm] targets — so check #3 runs on autodetect
    hosts where that key is unset (the previously-skipped, unverified gap)."""
    toml_path, state, config, options = _source_build_setup(tmp_path)
    monkeypatch.setattr(
        "sysforge.pipeline.stages.toolchain.stage.resolve_or_detect_llvm_targets",
        lambda tc, hw: ["X86", "RISCV", "AMDGPU"],
    )
    seen = {}

    def spy_verify(expected_targets=None):
        seen["targets"] = expected_targets
        return []

    with patch("sysforge.pipeline.stages.toolchain.config.TOOLCHAIN_PATH", toml_path), \
         patch("sysforge.pipeline.stages.toolchain.build.makepkg_run"), \
         patch("sysforge.pipeline.stages.toolchain.pkgbuilds.sync_pkgbuild_dirs"), \
         patch("sysforge.pipeline.stages.toolchain.install.install_suite"), \
         patch("sysforge.pipeline.stages.toolchain.verify.verify_llvm_install",
               side_effect=spy_verify), \
         patch("sys.stdin.isatty", return_value=False):
        ToolchainStage().run(config, state, options)

    assert seen["targets"] == ["X86", "RISCV", "AMDGPU"]

def test_gate3_consumer_symbol_brick_triggers_rollback(tmp_path, monkeypatch):
    """A post-install graphics-consumer symbol brick is folded into Gate-3
    issues → snapshot rollback fires even though verify_llvm_install is clean.
    This is the post-install safety net for a target-reduced libLLVM."""
    toml_path, state, config, options = _source_build_setup(tmp_path)
    cached = tmp_path / "cache" / "llvm-22.1.5-1-x86_64.pkg.tar.zst"
    cached.parent.mkdir(parents=True)
    cached.touch()
    monkeypatch.setattr(
        "sysforge.primitives.pacman.cached_pkg_files_for",
        lambda names: {n: cached for n in names},
    )
    # The snapshot keeps only installed names (3.5.0-B76); pin "installed"
    # rather than read the host's pacman DB, which a CI container lacks.
    monkeypatch.setattr("sysforge.primitives.pacman.get_installed_version",
                        lambda name: "1")
    monkeypatch.setattr(
        "sysforge.pipeline.stages.toolchain.stage.resolve_or_detect_llvm_targets",
        lambda tc, hw: ["X86", "AMDGPU"],
    )
    from sysforge.primitives import toolchain_safety as _ts
    brick = [_ts.ToolchainFinding(
        "error", "libllvm_consumer_symbols",
        "libgallium-26.so: dropped LLVM target(s): AMDGPU", "rebuild",
        is_brick=True,
    )]
    monkeypatch.setattr(_ts, "check_installed_consumer_symbols", lambda **kw: brick)

    restored = {}
    with patch("sysforge.pipeline.stages.toolchain.config.TOOLCHAIN_PATH", toml_path), \
         patch("sysforge.pipeline.stages.toolchain.build.makepkg_run"), \
         patch("sysforge.pipeline.stages.toolchain.pkgbuilds.sync_pkgbuild_dirs"), \
         patch("sysforge.pipeline.stages.toolchain.install.install_suite"), \
         patch("sysforge.pipeline.stages.toolchain.verify.verify_llvm_install",
               return_value=[]), \
         patch("sysforge.primitives.pacman.batch_install_pkgs",
               side_effect=lambda files: restored.setdefault("files", files) or True), \
         patch("sys.stdin.isatty", return_value=False):
        with pytest.raises(RuntimeError, match="prior toolchain was restored"):
            ToolchainStage().run(config, state, options)

    assert restored.get("files")  # rollback ran because the consumer arm bricked
    assert not _sentinel_exists(tmp_path / "state")

def test_gate3_consumer_check_excludes_what_the_batch_ships(tmp_path, monkeypatch):
    """3.5.0-B20: the post-install consumer gate skips every pkgname the built
    batch ships (lldb, libclc, ... from the llvm pkgbase): the stage just
    replaced those, so the installed copies are not stale consumers."""
    toml_path, state, config, options = _source_build_setup(tmp_path)
    from sysforge.primitives import toolchain_safety as _ts
    built = [tmp_path / "llvm-libs.pkg.tar.zst", tmp_path / "lldb.pkg.tar.zst"]
    monkeypatch.setattr(
        "sysforge.pipeline.stages.toolchain.install.collect_packages",
        lambda m: built,
    )
    monkeypatch.setattr(_ts, "shipped_pkgnames",
                        lambda files: {"llvm-libs", "lldb"} if files == built else set())
    seen = {}
    monkeypatch.setattr(_ts, "check_installed_consumer_symbols",
                        lambda **kw: seen.update(exclude=kw.get("exclude")) or [])
    monkeypatch.setattr(_ts, "check_system_consumer_symbols", lambda pkgs: [])
    monkeypatch.setattr(_ts, "scan_abi_hazards", lambda pkgs: [])

    with patch("sysforge.pipeline.stages.toolchain.config.TOOLCHAIN_PATH", toml_path), \
         patch("sysforge.pipeline.stages.toolchain.build.makepkg_run"), \
         patch("sysforge.pipeline.stages.toolchain.pkgbuilds.sync_pkgbuild_dirs"), \
         patch("sysforge.pipeline.stages.toolchain.install.install_suite"), \
         patch("sysforge.pipeline.stages.toolchain.verify.verify_llvm_install",
               return_value=[]), \
         patch("sys.stdin.isatty", return_value=False):
        ToolchainStage().run(config, state, options)

    assert seen["exclude"] == {"llvm-libs", "lldb"}

def test_gate3_failure_restore_fails_keeps_sentinel(tmp_path, monkeypatch):
    """Gate-3 fails AND rollback fails → sentinel left in place for next-run recovery."""
    toml_path, state, config, options = _source_build_setup(tmp_path)

    cached = tmp_path / "cache" / "llvm-22.1.5-1-x86_64.pkg.tar.zst"
    cached.parent.mkdir(parents=True)
    cached.touch()
    monkeypatch.setattr(
        "sysforge.primitives.pacman.cached_pkg_files_for",
        lambda names: {n: cached for n in names},
    )
    # The snapshot keeps only installed names (3.5.0-B76); pin "installed"
    # rather than read the host's pacman DB, which a CI container lacks.
    monkeypatch.setattr("sysforge.primitives.pacman.get_installed_version",
                        lambda name: "1")

    with patch("sysforge.pipeline.stages.toolchain.config.TOOLCHAIN_PATH", toml_path), \
         patch("sysforge.pipeline.stages.toolchain.build.makepkg_run"), \
         patch("sysforge.pipeline.stages.toolchain.pkgbuilds.sync_pkgbuild_dirs"), \
         patch("sysforge.pipeline.stages.toolchain.install.install_suite"), \
         patch("sysforge.pipeline.stages.toolchain.verify.verify_llvm_install",
               return_value=["clang --version: exit 127"]), \
         patch("sysforge.primitives.pacman.batch_install_pkgs",
               return_value=False), \
         patch("sys.stdin.isatty", return_value=False):
        with pytest.raises(RuntimeError, match="rollback could not complete"):
            ToolchainStage().run(config, state, options)

    assert _sentinel_exists(tmp_path / "state")  # kept for recovery

def test_build_failure_leaves_no_sentinel(tmp_path, monkeypatch):
    """A build-pass failure raises before the sentinel scope — none left behind."""
    toml_path, state, config, options = _source_build_setup(tmp_path)

    with patch("sysforge.pipeline.stages.toolchain.config.TOOLCHAIN_PATH", toml_path), \
         patch("sysforge.pipeline.stages.toolchain.build.makepkg_run",
               side_effect=RuntimeError("build blew up")), \
         patch("sysforge.pipeline.stages.toolchain.pkgbuilds.sync_pkgbuild_dirs"), \
         patch("sys.stdin.isatty", return_value=False):
        with pytest.raises(RuntimeError, match="build blew up"):
            ToolchainStage().run(config, state, options)

    assert not _sentinel_exists(tmp_path / "state")

def test_gcc_register_only_skips_all_gates(tmp_path, monkeypatch):
    """The gcc path registers paths and returns — no Gate 1, no smoke test, no build."""
    from sysforge.primitives import toolchain_safety as _ts
    toml_path = tmp_path / "toolchain.toml"
    toml_path.write_text('enabled = true\ncompiler = "gcc"\n')
    state = PipelineState(tmp_path / "state")
    config = {"paths": {"pkgbuild_src_dir": str(tmp_path / "empty")}}
    options = make_options(dry_run=False, state_dir=tmp_path / "state")

    gate_calls = []
    monkeypatch.setattr(_ts, "smoke_test_compilers",
                        lambda: gate_calls.append("smoke") or [])
    monkeypatch.setattr(_ts, "check_build_space",
                        lambda *a, **k: gate_calls.append("space"))

    with patch("sysforge.pipeline.stages.toolchain.config.TOOLCHAIN_PATH", toml_path), \
         patch("sysforge.pipeline.stages.toolchain.build.makepkg_run") as makepkg_mock:
        ToolchainStage().run(config, state, options)

    assert state.get_stage_result("toolchain")["variant"] == "gcc"
    assert gate_calls == []  # no gate ran on the register-only path
    makepkg_mock.assert_not_called()

def test_toolchain_stage_gcc_never_assesses_soname(tmp_path, monkeypatch):
    toml_path = tmp_path / "toolchain.toml"
    toml_path.write_text('enabled = true\ncompiler = "gcc"\n')

    def _boom(*a, **k):
        raise AssertionError("gcc path must not assess libLLVM soname")

    monkeypatch.setattr(
        "sysforge.primitives.toolchain_safety.assess_libllvm_soname_impact", _boom
    )
    state = PipelineState(tmp_path / "state")
    config = {"paths": {"pkgbuild_src_dir": str(tmp_path / "empty")}}
    options = make_options(dry_run=False)

    with patch("sysforge.pipeline.stages.toolchain.config.TOOLCHAIN_PATH", toml_path):
        ToolchainStage().run(config, state, options)

    assert state.get_stage_result("toolchain")["variant"] == "gcc"

def test_change_extras_returns_empty_before_run():
    """Without a captured before-state there is nothing honest to report."""
    stage = ToolchainStage()
    stage._identity_before = None
    assert stage.change_extras({}, MagicMock(), MagicMock()) == []

def test_change_extras_labels_the_block(tmp_path):
    """The block carries the Toolchain: label the renderer indents under."""
    from sysforge.pipeline.stages.toolchain import ToolchainIdentity

    stage = ToolchainStage()
    stage._identity_before = ToolchainIdentity(variant="system")
    state = MagicMock()
    state.get_stage_result.return_value = {"variant": "gcc"}
    blocks = stage.change_extras({}, state, MagicMock(state_dir=tmp_path))
    assert len(blocks) == 1
    assert blocks[0].label == "Toolchain:"
    assert "variant: system → gcc" in blocks[0].lines


def test_gcc_register_only_path_never_hands_off_to_the_bench(tmp_path, monkeypatch):
    """3.4.0-F11, gcc path: nothing was built, so there is nothing to measure."""
    from sysforge.pipeline.stages.toolchain import measure

    calls = []
    monkeypatch.setattr(measure, "after_install", lambda *a: calls.append(a))
    toml_path = tmp_path / "toolchain.toml"
    toml_path.write_text('enabled = true\ncompiler = "gcc"\n[bench]\nafter_build = true\n')
    state = PipelineState(tmp_path / "state")
    config = {"paths": {"pkgbuild_src_dir": str(tmp_path / "empty")}}
    with patch("sysforge.pipeline.stages.toolchain.config.TOOLCHAIN_PATH", toml_path):
        ToolchainStage().run(config, state, make_options(dry_run=False))
    assert calls == []


# ---------------------------------------------------------------------------
# 3.5.0-F2: upstream's single llvm pkgbase
# ---------------------------------------------------------------------------

def _merge_into_llvm(pkgbuild_dir, members):
    """Rewrite the fixture llvm PKGBUILD as the merged pkgbase and drop the
    per-package dirs of the members it now builds."""
    import shutil
    (pkgbuild_dir / "llvm" / "PKGBUILD").write_text(
        f"pkgbase=llvm\npkgname=({' '.join(repr(m) for m in members)})\n"
        "pkgver=23.1.3\npkgrel=4\n"
    )
    for m in members:
        if m != "llvm" and (pkgbuild_dir / m).exists():
            shutil.rmtree(pkgbuild_dir / m)


def test_install_and_snapshot_cover_installed_pkgbase_members(tmp_path, monkeypatch):
    """lldb comes from the llvm pkgbase and is installed: the toolchain must
    install its new build (and be able to roll it back); wasi-libc++ is
    built but was never installed, so it is left out."""
    from sysforge.primitives import pacman
    toml_path, state, config, options = _source_build_setup(tmp_path, pkgs=("llvm", "clang"))
    pkgbuild_dir = Path(config["paths"]["pkgbuild_src_dir"])
    _merge_into_llvm(pkgbuild_dir, ["llvm", "llvm-libs", "clang", "lldb", "wasi-libc++"])
    installed = {"llvm": "1", "clang": "1", "lldb": "1"}
    monkeypatch.setattr(pacman, "get_all_installed_packages", lambda: installed)
    monkeypatch.setattr(pacman, "get_installed_version", installed.get)
    snap_names = []
    monkeypatch.setattr(pacman, "cached_pkg_files_for",
                        lambda names: snap_names.extend(names) or {n: None for n in names})
    installs = []
    with patch("sysforge.pipeline.stages.toolchain.config.TOOLCHAIN_PATH", toml_path), \
         patch("sysforge.pipeline.stages.toolchain.build.makepkg_run"), \
         patch("sysforge.pipeline.stages.toolchain.pkgbuilds.sync_pkgbuild_dirs"), \
         patch("sysforge.pipeline.stages.toolchain.install.install_suite",
               side_effect=lambda built, members: installs.append(members)), \
         patch("sysforge.pipeline.stages.toolchain.verify.verify_llvm_install", return_value=[]), \
         patch("sys.stdin.isatty", return_value=False):
        ToolchainStage().run(config, state, options)
    assert installs and installs[0] == {"llvm", "clang", "lldb"}
    assert "lldb" in snap_names and "wasi-libc++" not in snap_names


# ---------------------------------------------------------------------------
# 3.5.0-B30: sudo is authorized before the install sentinel goes down
# ---------------------------------------------------------------------------

def test_unauthorized_sudo_installs_nothing_and_leaves_no_sentinel(tmp_path, monkeypatch):
    """An unanswered sudo prompt means nothing ran: no install attempt, and no
    sentinel, whose recovery would replace the live toolchain."""
    from sysforge.primitives import sudo_session
    toml_path, state, config, options = _source_build_setup(tmp_path, ("llvm", "llvm-libs"))
    monkeypatch.setattr(sudo_session, "authenticate", lambda: False)
    T = "sysforge.pipeline.stages.toolchain."
    with patch(T + "config.TOOLCHAIN_PATH", toml_path), \
         patch(T + "pkgbuilds.sync_pkgbuild_dirs"), \
         patch(T + "build.makepkg_run"), \
         patch(T + "gates.gate2_audit", return_value=[]), \
         patch(T + "install.install_suite", side_effect=AssertionError("installed")), \
         patch("sys.stdin.isatty", return_value=False), \
         pytest.raises(RuntimeError, match="nothing was installed; rerun: sysforge run toolchain"):
        ToolchainStage().run(config, state, options)
    assert not _sentinel_exists(tmp_path / "state")


def test_declining_a_standalone_run_names_no_pipeline_resume(monkeypatch, capsys):
    """3.5.0-B33: `run toolchain` alone is not inside the bootstrap, so a no
    at its prompt must not send the user to `run pipeline --resume`; inside
    `run pipeline` that hint is still the way back."""
    from sysforge.pipeline.stages.toolchain import pkgbuilds
    monkeypatch.setattr(pkgbuilds.prompt, "prompt_choice", lambda text, **kw: "n")
    with pytest.raises(RuntimeError, match="nothing was built or installed"):
        pkgbuilds.confirm_or_abort(None, standalone=True)
    assert "run pipeline" not in "".join(capsys.readouterr())
    with pytest.raises(RuntimeError, match="resume command"):
        pkgbuilds.confirm_or_abort(None)
    assert "sysforge run pipeline --resume" in "".join(capsys.readouterr())


# ---------------------------------------------------------------------------
# 3.5.0-B74 / B75: no sentinel for a dry run or an unauthorized repo install
# ---------------------------------------------------------------------------

def test_dry_run_writes_no_install_sentinel(tmp_path, monkeypatch):
    toml_path, state, config, _options = _source_build_setup(tmp_path)
    options = make_options(dry_run=True, state_dir=tmp_path / "state")
    import sysforge.pipeline.stages.toolchain.stage as stage_mod
    monkeypatch.setattr(stage_mod, "sentinel_scope",
                        lambda *a, **k: pytest.fail("dry run entered the sentinel"))
    with patch("sysforge.pipeline.stages.toolchain.config.TOOLCHAIN_PATH", toml_path), \
         patch("sysforge.pipeline.stages.toolchain.pkgbuilds.sync_pkgbuild_dirs"):
        ToolchainStage().run(config, state, options)
    assert not _sentinel_exists(tmp_path / "state")


def test_repo_install_unauthorized_sudo_leaves_no_sentinel(tmp_path, monkeypatch):
    from sysforge.primitives import sudo_session
    toml_path = tmp_path / "toolchain.toml"
    toml_path.write_text('enabled = true\ncompiler = "llvm"\n')
    state = PipelineState(tmp_path / "state")
    config = {"paths": {"pkgbuild_src_dir": str(tmp_path / "empty")},
              "packages_file": _write_packages_repo_mode(tmp_path, "pacman")}
    options = make_options(dry_run=False, state_dir=str(tmp_path / "sdir"))
    monkeypatch.setattr(sudo_session, "authenticate", lambda: False)
    with patch("sysforge.pipeline.stages.toolchain.config.TOOLCHAIN_PATH", toml_path), \
         patch("sysforge.primitives.pacman.install_repo_pkgs",
               side_effect=AssertionError("installed")), \
         pytest.raises(RuntimeError, match="sudo was not authorized"):
        ToolchainStage().run(config, state, options)
    assert not _sentinel_exists(tmp_path / "sdir")


def test_gate1_bootstrap_install_unauthorized_sudo_leaves_no_sentinel(tmp_path, monkeypatch):
    from sysforge.primitives import sudo_session
    from sysforge.primitives import toolchain_safety as _ts
    toml_path, state, config, options = _source_build_setup(tmp_path)
    options.state_dir = tmp_path / "state"
    monkeypatch.setattr(_ts, "smoke_test_compilers",
                        lambda: _bootstrap_missing("smoke:clang_missing"))
    monkeypatch.setattr(sudo_session, "authenticate", lambda: False)
    with patch("sysforge.pipeline.stages.toolchain.config.TOOLCHAIN_PATH", toml_path), \
         patch("sysforge.primitives.pacman.install_repo_pkgs",
               side_effect=AssertionError("installed")), \
         patch("sysforge.pipeline.stages.toolchain.pkgbuilds.sync_pkgbuild_dirs"), \
         patch("sys.stdin.isatty", return_value=False), \
         pytest.raises(RuntimeError, match="sudo was not authorized"):
        ToolchainStage().run(config, state, options)
    assert not _sentinel_exists(tmp_path / "state")


def test_healable_drift_line_names_the_manual_rebuild_when_nothing_is_queued():
    """3.5.0-B98: rebuild_soname_consumers = off queues nothing."""
    from sysforge.pipeline.stages.toolchain.stage import healable_drift_line
    assert "queued consumer rebuild" in healable_drift_line("m", queued=True)
    off = healable_drift_line("m", queued=False)
    assert "no consumer rebuild is queued" in off and "sysforge build" in off


def _gate3_fails_with_added_member(tmp_path, monkeypatch, *, restore_ok):
    """Gate 3 fails after an install that added clang-libs (3.5.0-B146)."""
    toml_path, state, config, options = _source_build_setup(tmp_path)
    cached = tmp_path / "cache" / "clang-23.1.3-3-x86_64.pkg.tar.zst"
    cached.parent.mkdir(parents=True)
    cached.touch()
    monkeypatch.setattr("sysforge.primitives.pacman.cached_pkg_files_for",
                        lambda names: {n: cached for n in names})
    monkeypatch.setattr("sysforge.primitives.pacman.get_installed_version",
                        lambda name: "1")
    monkeypatch.setattr("sysforge.pipeline.stages.toolchain.gates.install_adds",
                        lambda built_map, install_set: ("clang-libs",))
    calls = []
    with patch("sysforge.pipeline.stages.toolchain.config.TOOLCHAIN_PATH", toml_path), \
         patch("sysforge.pipeline.stages.toolchain.build.makepkg_run"), \
         patch("sysforge.pipeline.stages.toolchain.pkgbuilds.sync_pkgbuild_dirs"), \
         patch("sysforge.pipeline.stages.toolchain.install.install_suite"), \
         patch("sysforge.pipeline.stages.toolchain.verify.verify_llvm_install",
               return_value=["clang --version: exit 127"]), \
         patch("sysforge.primitives.pacman.remove_pkgs",
               side_effect=lambda names, nodeps=False: calls.append(("remove", names, nodeps))), \
         patch("sysforge.primitives.pacman.batch_install_pkgs",
               side_effect=lambda files: calls.append(("install",)) or restore_ok), \
         patch("sys.stdin.isatty", return_value=False):
        with pytest.raises(RuntimeError) as exc:
            ToolchainStage().run(config, state, options)
    return calls, str(exc.value)


def test_gate3_rollback_removes_a_member_the_install_added(tmp_path, monkeypatch):
    calls, msg = _gate3_fails_with_added_member(tmp_path, monkeypatch, restore_ok=True)
    assert "prior toolchain was restored" in msg
    assert calls == [("remove", ["clang-libs"], True), ("install",)]
    assert not _sentinel_exists(tmp_path / "state")


def test_failed_rollback_with_an_added_member_stores_the_online_recovery(
        tmp_path, monkeypatch):
    from sysforge.primitives.stage_sentinel import StageSentinel
    _, msg = _gate3_fails_with_added_member(tmp_path, monkeypatch, restore_ok=False)
    record = StageSentinel(tmp_path / "state").get_active()
    assert record["recovery_kind"] == "pacman_sync"
    assert "clang-libs" in record["recovery_args"]
    assert "pacman -S" in msg and "clang-libs" in msg


# ---------------------------------------------------------------------------
# 4.0.0-B10: the whole build sequence runs with the sandbox suppressed
# ---------------------------------------------------------------------------

@pytest.fixture
def _sandbox_on(tmp_path):
    """Sandbox policy on for the run, the way [security] sandbox_builds = true
    leaves it; reset afterwards so no other test inherits it."""
    from sysforge.primitives import build_sandbox
    build_sandbox.set_policy(build_sandbox.SandboxPolicy(
        enabled=True, chroot_dir=tmp_path / "chroot"))
    yield build_sandbox
    build_sandbox.reset_policy()


def test_the_build_runs_with_sandbox_suppressed(tmp_path, _sandbox_on):
    toml_path, state, config, options = _source_build_setup(tmp_path)
    seen = {}

    def fake(*a, **k):
        seen["enabled"] = _sandbox_on.get_policy().enabled
        raise RuntimeError("stop after build")

    with patch("sysforge.pipeline.stages.toolchain.config.TOOLCHAIN_PATH", toml_path), \
         patch("sysforge.pipeline.stages.toolchain.build.build_suite", side_effect=fake), \
         pytest.raises(RuntimeError, match="stop after build"):
        ToolchainStage().run(config, state, options)
    assert seen["enabled"] is False
    assert _sandbox_on.get_policy().enabled is True


@pytest.mark.parametrize("flag, row", [(None, "bench=off"), (True, "bench=on (--bench)"),
                                       (False, "bench=off (--no-bench)")])
def test_the_plan_names_the_builds_and_the_flag_that_decided_the_bench(tmp_path, capsys, flag, row):
    from sysforge.pipeline.stages.toolchain import gates
    from tests.toolchain_helpers import toolchain_cfg
    options = make_options(bench_after_build=flag)
    llvm = make_pkgbuild(tmp_path, "llvm")
    gates.log_toolchain_resolution_summary(
        compiler="llvm", variant="stock_llvm", pkgbuild_map={"llvm": llvm, "clang": llvm},
        tcfg=toolchain_cfg(compiler="llvm").with_run_overrides(options), options=options,
        snapshot={"llvm": None})
    text = "".join(capsys.readouterr())
    assert "2 from 1 PKGBUILD(s): llvm" in text
    assert row in text and "PGO" not in text


@pytest.mark.parametrize("interactive, yes, asked", [
    (True, False, True), (True, True, False), (False, False, False)])
def test_yes_answers_the_build_confirmation(tmp_path, monkeypatch, interactive, yes, asked):
    from sysforge.pipeline.stages.toolchain import pkgbuilds
    from sysforge.primitives import prompt
    toml_path, state, config, options = _source_build_setup(tmp_path)
    options.yes = yes
    asks = []
    monkeypatch.setattr(prompt, "is_interactive", lambda: interactive)
    monkeypatch.setattr(pkgbuilds, "confirm_or_abort", lambda *a, **k: asks.append(1))
    monkeypatch.setattr(pkgbuilds, "run_llvm_preflight", lambda *a, **k: None)
    with patch("sysforge.pipeline.stages.toolchain.config.TOOLCHAIN_PATH", toml_path), \
         patch("sysforge.pipeline.stages.toolchain.pkgbuilds.sync_pkgbuild_dirs"), \
         patch("sysforge.pipeline.stages.toolchain.build.build_suite",
               side_effect=RuntimeError("stop at the build")), \
         pytest.raises(RuntimeError, match="stop at the build"):
        ToolchainStage().run(config, state, options)
    assert bool(asks) is asked


@pytest.mark.parametrize("kw, bench, expected", [
    ({}, False, ["preflight", "build", "audit", "install", "verify"]),
    ({"consumers": True}, True,
     ["preflight", "build", "audit", "install", "verify", "consumers", "bench"]),
])
def test_planned_steps(kw, bench, expected):
    from sysforge.pipeline.stages.toolchain.stage import planned_steps
    from tests.toolchain_helpers import toolchain_cfg
    tcfg = toolchain_cfg(bench={"after_build": bench})
    assert planned_steps(tcfg, make_options(), **kw) == expected
    assert "bench" not in planned_steps(tcfg, make_options(dry_run=True))


def test_a_run_counts_its_steps_and_records_their_durations(tmp_path):
    from sysforge.primitives import stage_timings
    toml_path, state, config, options = _source_build_setup(tmp_path)
    T = "sysforge.pipeline.stages.toolchain."
    with patch(T + "config.TOOLCHAIN_PATH", toml_path), \
         patch(T + "pkgbuilds.sync_pkgbuild_dirs"), patch(T + "build.makepkg_run"), \
         patch(T + "install.install_suite"), \
         patch(T + "verify.verify_llvm_install", return_value=[]), \
         patch("sys.stdin.isatty", return_value=False):
        ToolchainStage().run(config, state, options)
    assert {"preflight", "build", "audit", "install", "verify"} <= set(
        stage_timings.expected(tmp_path / "state", "toolchain"))

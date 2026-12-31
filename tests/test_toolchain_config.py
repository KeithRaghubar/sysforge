# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""
toolchain/config.py + constants.py — toolchain.toml parsing and defaults.
"""
import dataclasses
from pathlib import Path
from sysforge.pipeline.stages.toolchain import config as toolchain_config
from sysforge.pipeline.stages.toolchain.config import ToolchainConfig
from sysforge.pipeline.stages.toolchain.config import load_toolchain_config
from sysforge.pipeline.stages.toolchain.config import package_lists
from sysforge.pipeline.stages.toolchain.constants import DEFAULT_LLVM_LIB32
from sysforge.pipeline.stages.toolchain.constants import DEFAULT_LLVM_SUITE
from unittest.mock import patch
import pytest

from tests.toolchain_helpers import (  # noqa: F401 — autouse fixture
    _toolchain_gates_clean,
)


def test_load_toolchain_config_absent_returns_none(tmp_path):
    with patch("sysforge.pipeline.stages.toolchain.config.TOOLCHAIN_PATH",
               tmp_path / "nonexistent.toml"):
        result = load_toolchain_config()
    assert result is None

def test_load_toolchain_config_reads_toml(tmp_path):
    p = tmp_path / "toolchain.toml"
    p.write_text('compiler = "llvm"\nskip_build = true\n')
    with patch("sysforge.pipeline.stages.toolchain.config.TOOLCHAIN_PATH", p):
        result = load_toolchain_config()
    assert result == {"compiler": "llvm", "skip_build": True}

def test_load_toolchain_config_bad_toml_raises(tmp_path):
    p = tmp_path / "toolchain.toml"
    p.write_text("compiler = [[[bad toml")
    with patch("sysforge.pipeline.stages.toolchain.config.TOOLCHAIN_PATH", p):
        with pytest.raises(RuntimeError, match="Failed to parse"):
            load_toolchain_config()

def test_resolve_profile_store_root_default(monkeypatch):
    from sysforge.primitives.profile_store import resolve_profile_store_root
    monkeypatch.delenv("SYSFORGE_PROFILE_STORE", raising=False)
    assert resolve_profile_store_root(None) == Path("/var/cache/sysforge")

def test_resolve_profile_store_root_env_then_config(monkeypatch):
    from sysforge.primitives.profile_store import resolve_profile_store_root
    monkeypatch.setenv("SYSFORGE_PROFILE_STORE", "/tmp/env-prof")
    assert resolve_profile_store_root(None) == Path("/tmp/env-prof")
    # config wins over env
    assert resolve_profile_store_root({"profile_store": "/cfg/prof"}) == Path("/cfg/prof")

def test_the_removed_builds_store_is_still_found_where_it_was():
    """An old pgo_store key says where `state profiles` finds the leftover."""
    from sysforge.primitives import profile_store
    assert profile_store.resolve_method_store(None, "instr-pgo") == Path(
        profile_store._OLD_TOOLCHAIN_STORE)
    assert profile_store.resolve_method_store({"pgo_store": "/x"}, "instr-pgo") == Path("/x")

def test_resolve_method_store_sibling_subdirs(monkeypatch):
    from sysforge.primitives.profile_store import resolve_method_store
    monkeypatch.delenv("SYSFORGE_PROFILE_STORE", raising=False)
    assert resolve_method_store(None, "autofdo") == Path("/var/cache/sysforge/autofdo")
    assert resolve_method_store(None, "bolt") == Path("/var/cache/sysforge/bolt")

def test_resolve_method_store_target_namespacing(monkeypatch):
    from sysforge.primitives.profile_store import resolve_method_store
    monkeypatch.delenv("SYSFORGE_PROFILE_STORE", raising=False)
    assert resolve_method_store(None, "propeller", "linux-sysforge") == Path(
        "/var/cache/sysforge/propeller/linux-sysforge"
    )

def test_resolve_method_store_rejects_unknown_method():
    from sysforge.primitives.profile_store import resolve_method_store
    with pytest.raises(ValueError, match="unknown profile method"):
        resolve_method_store(None, "nonsense")

def test_package_lists_llvm_defaults():
    suite, lib32 = package_lists({"compiler": "llvm"})
    assert suite == DEFAULT_LLVM_SUITE and "spirv-llvm-translator" in suite
    assert lib32 == DEFAULT_LLVM_LIB32

def test_package_lists_reads_suite_and_lib32():
    """A name listed twice counts once."""
    suite, lib32 = package_lists({"packages": {
        "suite": ["llvm", "clang", "clang"], "lib32": ["lib32-llvm"]}})
    assert suite == ["llvm", "clang"] and lib32 == ["lib32-llvm"]


@pytest.mark.parametrize("packages, unmerged, ignored", [
    ({"pgo": ["llvm"]}, ("[packages] pgo",), ()),
    ({"pgo": ["llvm"], "non_pgo": []}, ("[packages] pgo", "[packages] non_pgo"), ()),
    ({"pgo": ["llvm"], "suite": ["llvm"]}, (), ("[packages] pgo",)),
    ({"suite": ["llvm"]}, (), ()),
])
def test_the_old_package_lists_stop_a_run_unless_suite_is_set(packages, unmerged, ignored):
    """4.3.0-F1: a shortened list must not turn into the whole default suite."""
    cfg = ToolchainConfig.from_toml({"compiler": "llvm", "packages": packages})
    assert (cfg.unmerged_keys, cfg.retired_keys) == (unmerged, ignored)
    if unmerged:
        with pytest.raises(RuntimeError, match="`suite`.*sysforge config clean"):
            toolchain_config.require_merged_lists(cfg)
    else:
        toolchain_config.require_merged_lists(cfg)


# ---------------------------------------------------------------------------
# ToolchainConfig — one home for every default (3.2.0-F6)
# ---------------------------------------------------------------------------

def test_from_toml_none_is_none():
    """No toolchain.toml keeps meaning 'stage is a clean no-op'."""
    assert ToolchainConfig.from_toml(None) is None


def test_empty_toml_gets_documented_defaults():
    cfg = ToolchainConfig.from_toml({})
    assert cfg.enabled is False          # opt-in
    assert cfg.compiler == "gcc"         # register-only path
    assert cfg.skip_build is False
    assert cfg.require_multilib is True
    assert cfg.min_build_free_gb == 40.0
    assert cfg.rebuild_soname_consumers == "prompt"
    assert cfg.suite == tuple(DEFAULT_LLVM_SUITE)
    assert cfg.lib32_pkgs == ()          # lib32 is opt-in
    assert cfg.retired_keys == ()


def test_compiler_default_is_the_same_everywhere():
    """The regression 3.2.0-F6 was written to prevent.

    ``compiler`` used to be defaulted independently at each read: the stage body
    fell back to "gcc" while Gate 1's sentinel fell back to "llvm". A config
    with no ``compiler`` key therefore ran the gcc path but stamped its sentinel
    "llvm". With one parse site there is one answer, and this pins it.
    """
    cfg = ToolchainConfig.from_toml({"enabled": True})
    assert cfg.compiler == "gcc"


def test_unknown_soname_mode_warns_and_falls_back_to_prompt(capsys):
    """A typo'd advisory knob warns; it does not abort a toolchain build."""
    cfg = ToolchainConfig.from_toml({"rebuild_soname_consumers": "of"})
    assert cfg.rebuild_soname_consumers == "prompt"
    assert "Unknown rebuild_soname_consumers" in capsys.readouterr().err


def test_soname_mode_accepts_each_documented_value():
    for mode in ("prompt", "auto", "off"):
        cfg = ToolchainConfig.from_toml({"rebuild_soname_consumers": mode})
        assert cfg.rebuild_soname_consumers == mode


def test_config_is_frozen():
    """A stage's configuration is decided at entry and cannot drift mid-run."""
    cfg = ToolchainConfig.from_toml({})
    with pytest.raises(dataclasses.FrozenInstanceError):
        cfg.compiler = "llvm"


def test_bench_corpus_parsed_and_defaulted():
    """`[bench] corpus` (3.4.0-F6): parsed once at entry, list or bare string."""
    assert ToolchainConfig.from_toml({}).bench_corpus == ()
    tc = ToolchainConfig.from_toml({"bench": {"corpus": ["~/c", "/x.cpp"]}})
    assert tc.bench_corpus == ("~/c", "/x.cpp")
    assert ToolchainConfig.from_toml({"bench": {"corpus": "/one"}}).bench_corpus == ("/one",)


@pytest.mark.parametrize("data", [
    {"bench": {"corpus": 5}},
    {"bench": {"corpus": [1]}},
    {"bench": {"corpus": ["/ok", 2]}},
    {"bench": "x"},
])
def test_mistyped_bench_table_warns_and_falls_back(data, capsys):
    """3.4.0-B17: `[bench]` configures no build, so a typo in it must not take
    down every verb that loads toolchain.toml — warn and use the built-in
    workload, the way `_soname_mode` handles its advisory knob."""
    cfg = ToolchainConfig.from_toml(data)
    assert cfg.bench_corpus == ()
    assert cfg.bench_after_build is False
    assert "[bench]" in capsys.readouterr().err


def test_valid_bench_corpus_list_is_not_warned_about(capsys):
    cfg = ToolchainConfig.from_toml({"bench": {"corpus": ["/a", "/b"]}})
    assert cfg.bench_corpus == ("/a", "/b")
    assert capsys.readouterr().err == ""


def _opts(**kw):
    from sysforge.pipeline.stages.base import RunOptions
    return RunOptions(**kw)


def test_run_overrides_absent_return_the_same_config():
    cfg = ToolchainConfig.from_toml({"compiler": "llvm"})
    assert cfg.with_run_overrides(_opts()) is cfg


@pytest.mark.parametrize("value, flag", [(True, "--bench"), (False, "--no-bench")])
def test_run_overrides_apply_the_bench_flag(value, flag):
    cfg = ToolchainConfig.from_toml({"compiler": "llvm", "bench": {"after_build": not value}})
    out = cfg.with_run_overrides(_opts(bench_after_build=value))
    assert out.bench_after_build is value and out.bench_flag == flag
    assert cfg.bench_after_build is (not value) and cfg.bench_flag == ""


def test_retired_keys_are_named_and_change_nothing():
    """4.0.1-F8: an old file still loads; pgo_store is read, so it is not listed."""
    old = {"compiler": "llvm", "pgo": True, "pgo_store": "/x", "pgo_staging1": "/y",
           "bolt": {"enabled": True}, "packages": {"training_corpus": ["llvm", "mesa"]}}
    cfg = ToolchainConfig.from_toml(old)
    assert set(cfg.retired_keys) == {"pgo", "pgo_staging1", "[bolt]", "[packages] training_corpus"}
    assert dataclasses.replace(cfg, retired_keys=()) == ToolchainConfig.from_toml(
        {"compiler": "llvm"})


def test_bench_after_build_is_opt_in():
    """`[bench] after_build` (3.4.0-F11): off unless set."""
    assert ToolchainConfig.from_toml({}).bench_after_build is False
    assert ToolchainConfig.from_toml({"bench": {"after_build": True}}).bench_after_build is True

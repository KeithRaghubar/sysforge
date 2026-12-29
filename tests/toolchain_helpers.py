# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""
toolchain_helpers.py — shared builders and fixtures for the toolchain tests.

The toolchain stage became a package in 3.2.0-F2 and its 4945-line test file
split along the same seams. These helpers were shared across those sections,
so they live here rather than being copied into each file — a duplicated
fixture is how two test files quietly stop testing the same thing.

``_toolchain_gates_clean`` is autouse: import it into a test module and it
applies there. Every toolchain test module needs it, because the gates hit the
real system otherwise.
"""
from pathlib import Path
from sysforge.pipeline.stages.toolchain.config import ToolchainConfig
from sysforge.pipeline.stages.base import RunOptions
from sysforge.pipeline.state import PipelineState
from unittest.mock import MagicMock
import pytest


def make_options(**kwargs):
    opts = RunOptions(no_pkg_log=True)
    for k, v in kwargs.items():
        setattr(opts, k, v)
    return opts

def write_toolchain_toml(path: Path, content: str) -> Path:
    path.write_text(content)
    return path

def make_pkgbuild(pkgbuild_dir: Path, name: str) -> Path:
    d = pkgbuild_dir / name
    d.mkdir(parents=True, exist_ok=True)
    pb = d / "PKGBUILD"
    pb.write_text(f"pkgname={name}\npkgver=1.0\npkgrel=1\n")
    return pb

@pytest.fixture(autouse=True)
def _toolchain_gates_clean(monkeypatch, tmp_path):
    """Make the host-dependent toolchain-safety facts inert by default.

    Gate 1 (build-space / compiler smoke / multilib) and the install-time
    snapshot read the real machine — free disk, /usr/bin/clang, /etc/pacman.conf,
    the pacman cache — none of which a test controls. Mirroring the kernel
    suite's clean-axis convention, this autouse fixture stubs each pure fact to
    its no-finding result and the snapshot to "nothing cached" so the existing
    full-flow tests exercise the build/install plumbing without tripping a gate.
    Dedicated gate tests re-patch the specific function they target to inject a
    finding (monkeypatch lets a test override the same attribute).
    """
    from sysforge.primitives import toolchain_safety as _ts

    monkeypatch.setattr(_ts, "smoke_test_compilers", lambda: [], raising=True)
    # 3.5.0-B13: PKGBUILD resolution asks the host sync DB for each name's
    # pkgbase. Default to "not in any repo" so resolution sees only the
    # fixture tree; pkgbase tests re-patch it.
    from sysforge.primitives import pacman as _pacman
    monkeypatch.setattr(_pacman, "get_sync_pkgbase", lambda name: None, raising=True)
    # 3.5.0-DEV4: the host's foreign packages (sandbox host-only set, the LLVM
    # preflight) and the sync-DB lookup that labels each synced toolchain
    # PKGBUILD repo vs AUR, and what is installed (the version table, the LLVM
    # preflight, the install set, the snapshot). Answered as the clean CI
    # container answers: nothing foreign, nothing of the suite installed, every
    # toolchain pkgbase in the repos. Tests of any of them re-patch.
    monkeypatch.setattr(_pacman, "get_foreign_packages", lambda: {}, raising=True)
    monkeypatch.setattr(_pacman, "get_installed_version", lambda name: None, raising=True)
    monkeypatch.setattr(_pacman, "get_all_installed_packages", lambda: {}, raising=True)
    from sysforge.primitives import aur as _aur
    monkeypatch.setattr(_aur, "repo_packages", lambda names: set(names), raising=True)
    # 3.4.0-F1: the build installs missing repo deps itself first (pacman -T
    # against the host, then sudo pacman -S). Never from a test; tests of that
    # step re-patch it.
    from sysforge import build_core as _bc
    monkeypatch.setattr(_bc, "install_missing_repo_deps", lambda *a, **k: None, raising=True)
    monkeypatch.setattr(_ts, "check_build_space", lambda *a, **k: None, raising=True)
    monkeypatch.setattr(_ts, "check_multilib_enabled", lambda *a, **k: None, raising=True)
    monkeypatch.setattr(_ts, "check_pkgver_lockstep", lambda *a, **k: None, raising=True)
    monkeypatch.setattr(_ts, "scan_abi_hazards", lambda pkgs: [], raising=True)
    monkeypatch.setattr(_ts, "scan_stray_profiles", lambda pkgs: [], raising=True)
    monkeypatch.setattr(
        _ts, "check_system_consumer_symbols", lambda pkgs: [], raising=True)
    monkeypatch.setattr(
        _ts, "check_installed_consumer_symbols", lambda **kw: [], raising=True)
    # 3.5.0-F4: the advisory parity check extracts real archives; tests use
    # touch()ed ones. Tests of the report re-patch it.
    monkeypatch.setattr(
        _ts, "check_std_export_parity",
        lambda pkgs: _ts.StdParity(None, "stubbed"), raising=True)
    # On a successful llvm build the stage propagates profiles.toml [defaults]
    # toolchain via set_default_toolchain — which writes SYSFORGE_CONFIG_DIR,
    # pointed by conftest at the git-tracked fixture. Neutralise it so toolchain
    # tests never mutate tests/data/etc/sysforge/profiles.toml (no test asserts
    # propagation; set_default_toolchain has its own unit coverage).
    monkeypatch.setattr(
        "sysforge.pipeline.stages.toolchain.identity.propagate_default_toolchain",
        lambda compiler, options: None, raising=True)
    # Snapshot: no suite package resolves to a cached file (offline-undo
    # unavailable). Tests that exercise rollback patch this explicitly.
    monkeypatch.setattr(
        "sysforge.primitives.pacman.cached_pkg_files_for",
        lambda names: {n: None for n in names},
        raising=True,
    )


def _write_packages_repo_mode(tmp_path: Path, mode: str) -> str:
    """Write a packages.toml with the given [build] repo_mode; return its path."""
    p = tmp_path / "packages.toml"
    p.write_text(f'[build]\nrepo_mode = "{mode}"\n')
    return str(p)

def _g2_opts(rebuild_soname_consumers=None):
    """Minimal options stand-in for gate2_audit (only the heal path reads it)."""
    import types
    return types.SimpleNamespace(rebuild_soname_consumers=rebuild_soname_consumers)

def _make_so(base, name):
    libdir = base / "usr/lib"
    libdir.mkdir(parents=True, exist_ok=True)
    (libdir / name).touch()

def _source_build_setup(tmp_path, pkgs=("llvm", "clang")):
    """An LLVM toolchain built from source: config + built package fixtures."""
    toml_path = tmp_path / "toolchain.toml"
    import json as _json
    toml_path.write_text(
        'enabled = true\ncompiler = "llvm"\n'
        f"[packages]\npgo = {_json.dumps(list(pkgs))}\nnon_pgo = []\nlib32 = []\n"
    )
    pkgbuild_dir = tmp_path / "builds"
    for name in pkgs:
        pb = make_pkgbuild(pkgbuild_dir, name)
        (pb.parent / f"{name}-22.1.5-1-x86_64.pkg.tar.zst").touch()
    state = PipelineState(tmp_path / "state")
    config = {"paths": {"pkgbuild_src_dir": str(pkgbuild_dir),
                        "packages_file": _write_packages_repo_mode(
                            tmp_path, "build_from_source")}}
    options = make_options(dry_run=False, state_dir=tmp_path / "state")
    return toml_path, state, config, options

def _sentinel_exists(state_dir):
    from sysforge.primitives.stage_sentinel import StageSentinel
    return StageSentinel(state_dir).get_active() is not None

def _bootstrap_missing(*check_ids):
    """Build a smoke_test_compilers stub returning bricks for ``check_ids``."""
    from sysforge.primitives import toolchain_safety as _ts

    msgs = {
        "smoke:clang_missing": "/usr/bin/clang not found",
        "smoke:lld_missing": "lld not found on PATH",
        "smoke:clang_broken": "/usr/bin/clang is not functional",
    }
    return [
        _ts.ToolchainFinding("error", cid, msgs[cid], "install it", is_brick=True)
        for cid in check_ids
    ]

def _impact(consumers=("mesa",)):
    from sysforge.primitives.toolchain_safety import SonameImpact
    return SonameImpact("libLLVM.so.22.1", "libLLVM.so.23.0", list(consumers))

def _gate_map(tmp_path):
    """A pkgbuild_map whose 'llvm' parses to a real pkgver."""
    return {"llvm": make_pkgbuild(tmp_path, "llvm")}

def _patch_rebuild(monkeypatch, outcome, *, resolve_fail=()):
    from sysforge import build_core

    def fake_find(pkg, config):
        if pkg in resolve_fail:
            raise FileNotFoundError(pkg)
        return Path(f"/src/{pkg}/PKGBUILD")

    monkeypatch.setattr("sysforge.primitives.config.find_pkgbuild", fake_find)
    monkeypatch.setattr(
        build_core, "target_from_pkgbuild",
        lambda p: MagicMock(pkgbase=p.parent.name),
    )
    monkeypatch.setattr(build_core, "build_and_install", lambda *a, **k: outcome)
    monkeypatch.setattr("sysforge.pipeline.state.get_toolchain_variant", lambda s: "stock_llvm")

def _identity(**kw):
    from sysforge.pipeline.stages.toolchain import ToolchainIdentity

    return ToolchainIdentity(**kw)


def toolchain_cfg(**toml) -> ToolchainConfig:
    """Build a :class:`ToolchainConfig` from toolchain.toml-shaped kwargs.

    Tests keep expressing intent in the TOML keys a user actually writes
    (``toolchain_cfg(bench={"after_build": True})``) while exercising the same
    ``from_toml`` path the stage uses — so a defaulting bug cannot pass here and
    fail in production, which a hand-built dataclass would allow (3.2.0-F6).
    """
    return ToolchainConfig.from_toml(dict(toml))

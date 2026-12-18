# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""
toolchain/passes.py + reuse.py — one package, one pass, and Pass-4 reuse.
"""
from types import SimpleNamespace

import pytest

from sysforge.pipeline.stages.toolchain.passes import build_pass
from sysforge.pipeline.stages.toolchain.pgo import build_llvm_single
from sysforge.pipeline.stages.toolchain.reuse import pkg_fingerprint
from sysforge.primitives import build_fingerprint as bf
from unittest.mock import patch

from tests.toolchain_helpers import (  # noqa: F401 — autouse fixture
    _DEPS_AFTER_INSTALL,
    _DEPS_BEFORE_INSTALL,
    _clang_pkgbuild,
    _fake_clang,
    _make_artifact,
    _reuse_ctx,
    _toolchain_gates_clean,
    make_options,
    make_pkgbuild,
)


def test_build_llvm_single_stamps_owner_stage(tmp_path):
    """The non-PGO single-pass install path stamps owner_stage='toolchain' so
    `sysforge update` skips the LLVM suite by default."""
    pkgbuild_dir = tmp_path / "builds"
    pb = make_pkgbuild(pkgbuild_dir, "llvm")
    options = make_options(dry_run=False, makepkg_flags=[], state_dir=tmp_path / "state")

    captured = {}

    def fake_run(pkgbuild_path, options=None):
        captured["owner_stage"] = options.owner_stage if options else None
        captured["variant"] = options.toolchain_variant if options else None

    with patch("sysforge.pipeline.stages.toolchain.passes.makepkg_run", side_effect=fake_run):
        build_llvm_single({"llvm": pb}, {}, {}, options)

    assert captured["owner_stage"] == "toolchain"
    assert captured["variant"] == "stock_llvm"

def test_build_pass_pgo_drops_disallowed_flags(tmp_path):
    """pgo_build=True: only -f/--force pass through from user makepkg_flags."""
    pkgbuild = make_pkgbuild(tmp_path, "llvm")
    pkgbuild_map = {"llvm": pkgbuild}

    captured = []
    def fake_run(pb, options=None):
        captured.append(list(options.extra_flags or []) if options else [])

    # Simulate user passing -m '-f --noextract --noprepare'
    options = make_options(dry_run=False,
                           makepkg_flags=["-f", "--noextract", "--noprepare"])

    with patch("sysforge.pipeline.stages.toolchain.passes.makepkg_run", side_effect=fake_run):
        build_pass("test pass", pkgbuild_map, options,
                    install=False, pgo_build=True)

    # Only -f should survive; --noextract and --noprepare dropped
    flags = captured[0]
    assert "-f" in flags
    assert "--noextract" not in flags
    assert "--noprepare" not in flags

def test_build_pass_non_pgo_passes_all_flags(tmp_path):
    """pgo_build=False (default): all user flags pass through unchanged."""
    pkgbuild = make_pkgbuild(tmp_path, "llvm")
    pkgbuild_map = {"llvm": pkgbuild}

    captured = []
    def fake_run(pb, options=None):
        captured.append(list(options.extra_flags or []) if options else [])

    options = make_options(dry_run=False,
                           makepkg_flags=["-f", "--noextract"])

    with patch("sysforge.pipeline.stages.toolchain.passes.makepkg_run", side_effect=fake_run):
        build_pass("test pass", pkgbuild_map, options, install=False)

    flags = captured[0]
    assert "-f" in flags
    assert "--noextract" in flags

def test_build_pass_staged_deps_adds_nodeps_and_strips_syncdeps(tmp_path):
    """staged_deps=True: --nodeps added; --syncdeps/-s stripped via strip_flags.

    Reproduces the failure mode that motivated F1: with --syncdeps in the
    profile flags, Pass 2's clang build asks pacman to install llvm=<ver>
    against repos that don't have it. The fix is to make Pass 2/3/4 set
    staged_deps=True so makepkg never consults pacman for the staged deps.
    """
    pkgbuild = make_pkgbuild(tmp_path, "clang")
    pkgbuild_map = {"clang": pkgbuild}

    captured = []
    def fake_run(pb, options=None):
        captured.append({
            "extra_flags": list(options.extra_flags or []) if options else [],
            "strip_flags": options.strip_flags if options else None,
        })

    options = make_options(dry_run=False,
                           makepkg_flags=["--syncdeps", "-s", "--noconfirm"])

    with patch("sysforge.pipeline.stages.toolchain.passes.makepkg_run", side_effect=fake_run):
        build_pass(
            "PGO 2/4 · bootstrap clang/lld against stage1",
            pkgbuild_map, options,
            install=False, pgo_build=True, staged_deps=True,
        )

    rec = captured[0]
    assert "--nodeps" in rec["extra_flags"]
    assert rec["strip_flags"] is not None
    assert "--syncdeps" in rec["strip_flags"]
    assert "-s" in rec["strip_flags"]

def test_build_pass_live_pass_strips_syncdeps_and_installs_deps_itself(tmp_path, monkeypatch):
    """staged_deps=False (Pass 1, the single pass): makepkg never runs sudo
    (3.4.0-F1). --syncdeps is stripped, no --nodeps is added, and sysforge
    installs the missing repo deps itself first — never a pass member."""
    from sysforge import build_core
    from sysforge.primitives.makepkg_flags import SYNC_FLAGS
    pkgbuild = make_pkgbuild(tmp_path, "llvm")
    pkgbuild_map = {"llvm": pkgbuild, "llvm-libs": pkgbuild}
    order = []
    monkeypatch.setattr(build_core, "install_missing_repo_deps",
                        lambda paths, **k: order.append(("deps", paths, k["exclude"])))

    def fake_run(pb, options=None):
        order.append(("build", list(options.extra_flags or []), options.strip_flags))

    options = make_options(dry_run=False,
                           makepkg_flags=["--syncdeps", "--noconfirm"])
    with patch("sysforge.pipeline.stages.toolchain.passes.makepkg_run", side_effect=fake_run):
        build_pass("PGO 1/4 · instrument llvm", pkgbuild_map, options,
                   install=False, pgo_build=True)

    (kind, paths, exclude), (bkind, flags, strip) = order
    assert (kind, bkind) == ("deps", "build")
    assert paths == [pkgbuild] and exclude == frozenset({"llvm", "llvm-libs"})
    assert "--nodeps" not in flags and "--install" not in flags
    assert strip == SYNC_FLAGS


def test_build_pass_install_goes_through_sysforge_not_makepkg(tmp_path, monkeypatch):
    """install=True: makepkg gets no --install; sysforge installs after the build."""
    from sysforge.pipeline.stages.toolchain import passes
    pkgbuild = make_pkgbuild(tmp_path, "llvm")
    seen = []
    monkeypatch.setattr(passes, "install_built_packages",
                        lambda d, **k: seen.append(("install", d, k)))
    with patch("sysforge.pipeline.stages.toolchain.passes.makepkg_run",
               side_effect=lambda pb, options=None: seen.append(
                   ("build", list(options.extra_flags or [])))):
        build_pass("x", {"llvm": pkgbuild}, make_options(dry_run=False, makepkg_flags=[]),
                   install=True, staged_deps=True)
    assert seen[0][0] == "build" and "--install" not in seen[0][1]
    assert seen[1] == ("install", pkgbuild.parent, {"noconfirm": True})


def test_build_pass_without_reuse_returns_empty_and_builds(tmp_path):
    """No reuse ctx (passes 1/2/3, single-pass, gcc path): unchanged behavior."""
    pkgbuild = make_pkgbuild(tmp_path, "llvm")
    calls = []
    with patch("sysforge.pipeline.stages.toolchain.passes.makepkg_run",
               side_effect=lambda pb, options=None: calls.append(pb)):
        result = build_pass("p", {"llvm": pkgbuild}, make_options(dry_run=False),
                             install=False, pgo_build=True)
    assert result == {}
    assert len(calls) == 1
    assert not (tmp_path / "build_cache.json").exists()  # no cache I/O

def test_build_pass_records_cache_without_consulting(tmp_path):
    """consult=False still populates the cache (so a later resume can use it)."""
    pkgbuild = make_pkgbuild(tmp_path, "llvm")
    _make_artifact(tmp_path / "llvm", "llvm")
    ctx = _reuse_ctx(tmp_path, consult=False)
    calls = []
    with patch("sysforge.pipeline.stages.toolchain.passes.makepkg_run",
               side_effect=lambda pb, options=None: calls.append(pb)):
        result = build_pass("p", {"llvm": pkgbuild}, make_options(dry_run=False),
                             install=False, pgo_build=True, reuse_ctx=ctx)
    assert len(calls) == 1               # built
    assert "llvm" in result              # fingerprint returned
    cache = bf.load_cache(tmp_path / "build_cache.json")
    assert bf.cache_key("build-pgo", "llvm") in cache  # recorded for next run

def test_build_pass_skips_build_on_cache_hit(tmp_path):
    """consult=True with a matching, present artifact: makepkg is NOT invoked."""
    pkgbuild = make_pkgbuild(tmp_path, "llvm")
    _make_artifact(tmp_path / "llvm", "llvm")

    # First run populates the cache (not opted in).
    ctx1 = _reuse_ctx(tmp_path, consult=False)
    with patch("sysforge.pipeline.stages.toolchain.passes.makepkg_run",
               side_effect=lambda pb, options=None: None):
        build_pass("p", {"llvm": pkgbuild}, make_options(dry_run=False),
                    install=False, pgo_build=True, reuse_ctx=ctx1)

    # Resume opted in: identical inputs → cache hit → no rebuild.
    ctx2 = _reuse_ctx(tmp_path, consult=True)
    calls = []
    with patch("sysforge.pipeline.stages.toolchain.passes.makepkg_run",
               side_effect=lambda pb, options=None: calls.append(pb)):
        result = build_pass("p", {"llvm": pkgbuild}, make_options(dry_run=False),
                             install=False, pgo_build=True, reuse_ctx=ctx2)
    assert calls == []          # build skipped
    assert "llvm" in result     # fingerprint still reported (for Merkle chain)

def test_build_pass_rebuilds_when_input_changes(tmp_path):
    """consult=True but a changed input (config_digest) → fingerprint miss → build."""
    pkgbuild = make_pkgbuild(tmp_path, "llvm")
    _make_artifact(tmp_path / "llvm", "llvm")

    ctx1 = _reuse_ctx(tmp_path, consult=False, config_digest="OLD")
    with patch("sysforge.pipeline.stages.toolchain.passes.makepkg_run",
               side_effect=lambda pb, options=None: None):
        build_pass("p", {"llvm": pkgbuild}, make_options(dry_run=False),
                    install=False, pgo_build=True, reuse_ctx=ctx1)

    ctx2 = _reuse_ctx(tmp_path, consult=True, config_digest="NEW")  # config changed
    calls = []
    with patch("sysforge.pipeline.stages.toolchain.passes.makepkg_run",
               side_effect=lambda pb, options=None: calls.append(pb)):
        build_pass("p", {"llvm": pkgbuild}, make_options(dry_run=False),
                    install=False, pgo_build=True, reuse_ctx=ctx2)
    assert len(calls) == 1  # rebuilt — never reuses across a config change

def _reuse_run(tmp_path, pkgbuild, **ctx):
    calls = []
    with patch("sysforge.pipeline.stages.toolchain.passes.makepkg_run",
               side_effect=lambda pb, options=None: calls.append(pb)):
        build_pass("p", {"llvm": pkgbuild}, make_options(dry_run=False),
                   install=False, pgo_build=True, reuse_ctx=_reuse_ctx(tmp_path, **ctx))
    return calls


def test_build_pass_says_why_it_rebuilds(tmp_path, monkeypatch):
    """4.0.1-F3: a reuse miss names the inputs that changed, at info level."""
    from sysforge.pipeline.stages.toolchain import passes
    pkgbuild = make_pkgbuild(tmp_path, "llvm")
    _make_artifact(tmp_path / "llvm", "llvm")
    lines = []
    monkeypatch.setattr(passes, "_log", SimpleNamespace(
        info=lines.append, ui=lambda *a: None, warn=lambda *a: None))
    _reuse_run(tmp_path, pkgbuild, consult=False, config_digest="OLD")
    assert not [ln for ln in lines if "rebuilding" in ln]  # reuse is off
    assert _reuse_run(tmp_path, pkgbuild, consult=True, config_digest="NEW")
    assert [ln for ln in lines if "rebuilding" in ln] == [
        "  [PGO] llvm: rebuilding, inputs changed: config_digest"]


def test_build_pass_hit_fills_in_an_older_entrys_inputs(tmp_path):
    """A cache from before 4.0.1-F3 still hits (no schema bump: that would cost
    an LLVM rebuild), and the hit records the inputs for the next miss."""
    pkgbuild = make_pkgbuild(tmp_path, "llvm")
    _make_artifact(tmp_path / "llvm", "llvm")
    _reuse_run(tmp_path, pkgbuild, consult=False)
    path = tmp_path / "build_cache.json"
    cache = bf.load_cache(path)
    key = bf.cache_key("build-pgo", "llvm")
    del cache[key]["inputs"]
    bf.save_cache(path, cache)
    assert _reuse_run(tmp_path, pkgbuild, consult=True) == []
    assert bf.load_cache(path)[key]["inputs"]["config_digest"] == "d"


def test_build_pass_dry_run_does_no_cache_io(tmp_path):
    """dry-run never consults or writes the cache (no artifacts to validate)."""
    pkgbuild = make_pkgbuild(tmp_path, "llvm")
    ctx = _reuse_ctx(tmp_path, consult=True)
    calls = []
    with patch("sysforge.pipeline.stages.toolchain.passes.makepkg_run",
               side_effect=lambda pb, options=None: calls.append(pb)):
        result = build_pass("p", {"llvm": pkgbuild}, make_options(dry_run=True),
                             install=False, pgo_build=True, reuse_ctx=ctx)
    assert calls == []
    assert result == {}
    assert not (tmp_path / "build_cache.json").exists()

def test_pkg_fingerprint_merkle_chain_changes(tmp_path):
    """A consumer's fingerprint shifts when a staged dep's fingerprint shifts."""
    pkgbuild = make_pkgbuild(tmp_path, "clang")
    ctx_v1 = _reuse_ctx(tmp_path, pass_id="build-nonpgo", staged_dep_fps={"llvm": "fp-llvm-v1"})
    ctx_v2 = _reuse_ctx(tmp_path, pass_id="build-nonpgo", staged_dep_fps={"llvm": "fp-llvm-v2"})
    _, fp1, _ = pkg_fingerprint(ctx_v1, "clang", pkgbuild, None, "-fp=/p", None, None, [])
    _, fp2, _ = pkg_fingerprint(ctx_v2, "clang", pkgbuild, None, "-fp=/p", None, None, [])
    assert fp1 != fp2

def test_pkg_fingerprint_changes_with_llvm_pgo(tmp_path):
    """4.0.0-B12: the cmake-option PGO request is a build input. With Pass 4a's
    profile out of compiler_flags_extra, only this keeps --reuse-built from
    reusing a build made with another profile, or with none."""
    pkgbuild = make_pkgbuild(tmp_path, "llvm")
    ctx = _reuse_ctx(tmp_path, pass_id="build-pgo")
    fps = {
        pkg_fingerprint(ctx, "llvm", pkgbuild, None, None, None, None, [],
                        llvm_pgo=req)[1]
        for req in (None, ("use", "/p/clang.profdata"), ("use", "/q/clang.profdata"))
    }
    assert len(fps) == 3


def test_fingerprint_schema_bumped_for_llvm_pgo():
    """4.0.0-B12: a CFLAGS-era cache entry must not match the cmake-option build."""
    from sysforge.primitives import build_fingerprint
    assert build_fingerprint._SCHEMA >= 5


def test_pkg_fingerprint_stable_across_staged_vs_system_clang(tmp_path):
    """Pass-4 reuse must survive the staged→installed compiler swap (2.1.0-B14).

    A profgen run records Pass-4 fingerprints under the staged stage-2 clang; a
    profdata-reuse resume recomputes them under /usr/bin/clang. Both report the
    same compiler --version line, so the fingerprint must match — otherwise the
    resume never hits the cache the profgen run populated, defeating reuse.
    """
    pkgbuild = make_pkgbuild(tmp_path, "llvm")
    staged = _fake_clang(tmp_path / "stage2" / "clang", "clang version 19.1.0", "staged")
    system = _fake_clang(tmp_path / "usr" / "clang", "clang version 19.1.0",
                         "installed-bytes-differ")
    ctx = _reuse_ctx(tmp_path)
    _, fp_staged, _ = pkg_fingerprint(ctx, "llvm", pkgbuild, staged, None, None, None, [])
    _, fp_system, _ = pkg_fingerprint(ctx, "llvm", pkgbuild, system, None, None, None, [])
    assert fp_staged == fp_system

def test_pkg_fingerprint_changes_across_compiler_version(tmp_path):
    """The version line still guards a genuine compiler-version bump: a major
    version change must invalidate the cache even though the reuse dimension no
    longer folds in path/size/mtime."""
    pkgbuild = make_pkgbuild(tmp_path, "llvm")
    v19 = _fake_clang(tmp_path / "a" / "clang", "clang version 19.1.0")
    v20 = _fake_clang(tmp_path / "b" / "clang", "clang version 20.0.0")
    ctx = _reuse_ctx(tmp_path)
    _, fp19, _ = pkg_fingerprint(ctx, "llvm", pkgbuild, v19, None, None, None, [])
    _, fp20, _ = pkg_fingerprint(ctx, "llvm", pkgbuild, v20, None, None, None, [])
    assert fp19 != fp20

def test_dep_versions_excludes_build_set_members(monkeypatch):
    """2.5.1-B2: build-set members (llvm/llvm-libs/…) are satisfied from the
    staging prefix during Pass 4 (--nodeps), so their *installed* version is not
    a build input and must be excluded from makedep_versions. External build deps
    (cmake/…) come from the live /usr and stay."""
    from sysforge.pipeline.stages import toolchain

    # The owning module: reuse calls verify.query_pacman_versions, so a patch
    # of the package re-export never applied and the host answered (3.5.0-DEV4).
    monkeypatch.setattr(
        toolchain.verify, "query_pacman_versions",
        lambda names: {n: "9.9-9" for n in names},
    )
    globals_ = {
        "makedepends": ["cmake", "llvm=1.0", "ninja"],
        "depends": ["llvm-libs"],
    }
    result = toolchain.reuse._dep_versions_from_globals(
        globals_, exclude={"llvm", "llvm-libs"},
    )
    assert result == {"cmake": "9.9-9", "ninja": "9.9-9"}  # build-set members dropped

def test_pkg_fingerprint_stable_across_build_set_member_install(tmp_path, monkeypatch):
    """2.5.1-B2: a sanity re-run after installing the built suite must still hit
    the cache. Pass 4 links the *staged* libLLVM (captured by staged_dep_fps), so
    the bumped *installed* llvm-libs version must not move the fingerprint."""
    from sysforge.pipeline.stages import toolchain

    pb = _clang_pkgbuild(tmp_path)
    ctx = _reuse_ctx(tmp_path, pass_id="build-nonpgo", staged_dep_fps={"llvm": "fp-llvm"})
    ctx.exclude_deps = frozenset({"llvm", "llvm-libs", "clang"})

    monkeypatch.setattr(toolchain.verify, "query_pacman_versions",
                        lambda names: {n: _DEPS_BEFORE_INSTALL[n] for n in names})
    _, fp_before, _ = pkg_fingerprint(ctx, "clang", pb, None, None, None, None, [])
    monkeypatch.setattr(toolchain.verify, "query_pacman_versions",
                        lambda names: {n: _DEPS_AFTER_INSTALL[n] for n in names})
    _, fp_after, _ = pkg_fingerprint(ctx, "clang", pb, None, None, None, None, [])
    assert fp_before == fp_after

def test_pkg_fingerprint_changes_when_external_dep_bumps(tmp_path, monkeypatch):
    """The exclusion is surgical: an external build dep (cmake) bumping still
    invalidates the fingerprint — only build-set members are exempted."""
    from sysforge.pipeline.stages import toolchain

    pb = _clang_pkgbuild(tmp_path)
    ctx = _reuse_ctx(tmp_path, pass_id="build-nonpgo", staged_dep_fps={"llvm": "fp-llvm"})
    ctx.exclude_deps = frozenset({"llvm", "llvm-libs", "clang"})

    monkeypatch.setattr(toolchain.verify, "query_pacman_versions",
                        lambda names: {n: {"cmake": "3.0-1"}.get(n, "0") for n in names})
    _, fp_old, _ = pkg_fingerprint(ctx, "clang", pb, None, None, None, None, [])
    monkeypatch.setattr(toolchain.verify, "query_pacman_versions",
                        lambda names: {n: {"cmake": "3.1-1"}.get(n, "0") for n in names})
    _, fp_new, _ = pkg_fingerprint(ctx, "clang", pb, None, None, None, None, [])
    assert fp_old != fp_new

def _fp_with_deps(tmp_path, monkeypatch, *, match, versions, sonames):
    """Fingerprint clang's PKGBUILD under ``reuse_dep_match = match`` with the
    given installed dep versions and soname provides (4.0.1-F4)."""
    from sysforge.pipeline.stages import toolchain

    pb = tmp_path / "clang" / "PKGBUILD"
    pb.parent.mkdir(parents=True, exist_ok=True)
    pb.write_text("pkgname=clang\npkgver=1.0\npkgrel=1\n"
                  "depends=('llvm-libs' 'libffi')\nmakedepends=('cmake' 'llvm')\n")
    ctx = _reuse_ctx(tmp_path, pass_id="build-nonpgo", staged_dep_fps={"llvm": "fp-llvm"})
    ctx.exclude_deps = frozenset({"llvm", "llvm-libs", "clang"})
    ctx.dep_match = match
    monkeypatch.setattr(toolchain.verify, "query_pacman_versions",
                        lambda names: {n: versions.get(n, "0-1") for n in names})
    monkeypatch.setattr(toolchain.reuse.pacman, "installed_soname_provides",
                        lambda names: {n: sonames.get(n, []) for n in names})
    return pkg_fingerprint(ctx, "clang", pb, None, None, None, None, [])[1]


@pytest.mark.parametrize("match", ["strict", "loose"])
def test_reuse_dep_match_pkgrel_bump_of_a_soname_dep(tmp_path, monkeypatch, match):
    """4.0.1-F4: a same-soname libffi rebuild misses under strict, hits under loose."""
    sonames = {"libffi": ["libffi.so=8-64"]}
    before = _fp_with_deps(tmp_path, monkeypatch, match=match,
                           versions={"libffi": "3.8.1-1"}, sonames=sonames)
    after = _fp_with_deps(tmp_path, monkeypatch, match=match,
                          versions={"libffi": "3.8.3-1"}, sonames=sonames)
    assert (before == after) is (match == "loose")


def test_reuse_dep_match_loose_misses_on_a_soname_change(tmp_path, monkeypatch):
    before = _fp_with_deps(tmp_path, monkeypatch, match="loose",
                           versions={"libffi": "3.8.3-1"},
                           sonames={"libffi": ["libffi.so=8-64"]})
    after = _fp_with_deps(tmp_path, monkeypatch, match="loose",
                          versions={"libffi": "3.9.0-1"},
                          sonames={"libffi": ["libffi.so=9-64"]})
    assert before != after


def test_reuse_dep_match_loose_keeps_the_version_of_a_build_tool(tmp_path, monkeypatch):
    """A dep with no soname provides (cmake) keys on its exact version, pkgrel
    included, in loose mode too."""
    before = _fp_with_deps(tmp_path, monkeypatch, match="loose",
                           versions={"cmake": "4.1.0-1"}, sonames={})
    after = _fp_with_deps(tmp_path, monkeypatch, match="loose",
                          versions={"cmake": "4.1.0-2"}, sonames={})
    assert before != after


def test_reuse_dep_match_loose_falls_back_to_versions_when_query_fails(monkeypatch):
    from sysforge.pipeline.stages import toolchain

    monkeypatch.setattr(toolchain.verify, "query_pacman_versions",
                        lambda names: {n: "1.0-1" for n in names})
    monkeypatch.setattr(toolchain.reuse.pacman, "installed_soname_provides",
                        lambda names: {})
    got = toolchain.reuse._dep_versions_from_globals(
        {"depends": ["libffi"]}, match="loose")
    assert got == {"libffi": "1.0-1"}


def test_reuse_cache_path_survives_pgo_store_purge(tmp_path):
    """The reuse cache must live outside pgo_store so a fresh 4-pass run's
    startup purge (empty_dir_contents) can't wipe a prior run's cache (2.1.0-B14)."""
    from sysforge.pipeline.stages.toolchain import reuse_cache_path
    from sysforge.primitives import fs_provision

    pgo_store = tmp_path / "llvm-pgo"
    pgo_store.mkdir()
    cache_path = reuse_cache_path(pgo_store)
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text("{}")

    fs_provision.empty_dir_contents(pgo_store)  # the fresh-run purge

    assert cache_path.exists(), "reuse cache must survive the pgo_store purge"
    assert pgo_store not in cache_path.parents


# 3.3.0-B12: a caller-supplied tick counts on the caller's tracker.
def test_build_pass_with_tick_reuses_callers_tracker(tmp_path):
    from sysforge.ui import progress
    maps = {"llvm": make_pkgbuild(tmp_path, "llvm"),
            "llvm-libs": make_pkgbuild(tmp_path, "llvm"),   # split: same dir
            "clang": make_pkgbuild(tmp_path, "clang")}
    ticked = []

    def no_tracker(*a, **k):
        raise AssertionError("build_pass opened its own tracker despite tick=")

    options = make_options(dry_run=False, makepkg_flags=[])
    with patch("sysforge.pipeline.stages.toolchain.passes.makepkg_run"), \
         patch.object(progress, "tracker", no_tracker):
        build_pass("sub-pass", maps, options, install=False, tick=ticked.append)
    assert ticked == ["llvm", "clang"]


def test_pass_size_counts_unique_dirs_across_maps(tmp_path):
    from sysforge.pipeline.stages.toolchain.passes import pass_size
    a = {"llvm": make_pkgbuild(tmp_path, "llvm"), "llvm-libs": make_pkgbuild(tmp_path, "llvm")}
    b = {"clang": make_pkgbuild(tmp_path, "clang")}
    assert pass_size(a, b, {}) == 2


def test_pkg_fingerprint_changes_with_the_std_export_table(tmp_path, monkeypatch):
    """3.5.0-F4: the parity block reaches only the patched PKGBUILD, so pkgbuild_sha
    never sees a table edit; the fingerprint must change on its own."""
    from sysforge.primitives import llvm_std_exports
    pkgbuild = make_pkgbuild(tmp_path, "llvm")
    ctx = _reuse_ctx(tmp_path, pass_id="build-pgo")
    _, before, _ = pkg_fingerprint(ctx, "llvm", pkgbuild, None, None, None, None, [])
    monkeypatch.setattr(llvm_std_exports, "STD_EXPORTS", llvm_std_exports.STD_EXPORTS[:-1])
    _, after, _ = pkg_fingerprint(ctx, "llvm", pkgbuild, None, None, None, None, [])
    assert before != after


def test_build_pass_collects_each_dirs_build_root(tmp_path):
    """3.5.0-B22: the root makepkg_run reports (profile BUILDDIR first) is kept
    per PKGBUILD dir, once per split pkgbase, so BOLT can find the tree."""
    pb = make_pkgbuild(tmp_path / "src", "llvm")
    options = make_options(dry_run=False, makepkg_flags=[], state_dir=tmp_path / "state")
    roots: dict = {}
    with patch("sysforge.pipeline.stages.toolchain.passes.makepkg_run",
               return_value=tmp_path / "builds/llvm"):
        build_pass("4a", {"llvm": pb, "clang": pb}, options, staged_deps=True,
                   build_roots=roots)
    assert roots == {pb.parent: tmp_path / "builds/llvm"}


def test_build_llvm_single_forces_a_rebuild(tmp_path):
    """3.5.0-B49: without --force a same-version package in PKGDEST makes
    makepkg exit 13 and is installed as this build, unfingerprinted."""
    pb = make_pkgbuild(tmp_path / "builds", "llvm")
    options = make_options(dry_run=False, makepkg_flags=[], state_dir=tmp_path / "state")
    captured = []

    def fake_run(pkgbuild_path, options=None):
        captured.append(list(options.extra_flags or []))

    with patch("sysforge.pipeline.stages.toolchain.passes.makepkg_run", side_effect=fake_run):
        build_llvm_single({"llvm": pb}, {}, {}, options)

    assert "--force" in captured[0]

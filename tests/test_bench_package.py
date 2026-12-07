# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""`sysforge bench package <pkg>`: resolution, jobs, flow, record (3.5.0-F24)."""
import argparse
from pathlib import Path

import pytest

from sysforge import bench_cmd, bench_core
from sysforge.primitives import bench_harness as bh
from sysforge.primitives import bench_state as bs
from sysforge.primitives import build_sandbox
from sysforge.primitives import stock_pkg as sp


def _pkgbuild(tmp_path, name="foo", body="") -> Path:
    d = tmp_path / "src" / name
    d.mkdir(parents=True, exist_ok=True)
    pb = d / "PKGBUILD"
    pb.write_text(f"pkgname={name}\npkgver=1.2\npkgrel=3\n{body}")
    return pb


@pytest.fixture
def target_env(tmp_path, monkeypatch):
    """A resolvable installed package `foo` built with clang."""
    pb = _pkgbuild(tmp_path)
    env = {"installed": {"foo": "1.2-3"}, "profile": {"CC": "clang", "CXX": "clang++",
                                                      "CFLAGS": "-O3"},
           "build_mode": None, "kernel_compiler": None}
    monkeypatch.setattr(bench_core, "installed_version",
                        lambda name: env["installed"].get(name))
    monkeypatch.setattr("sysforge.primitives.config.find_pkgbuild", lambda pkg, cfg: pb)
    monkeypatch.setattr("sysforge.primitives.profile.resolve_profile",
                        lambda *a, **k: dict(env["profile"]))
    monkeypatch.setattr("sysforge.primitives.profile.get_build_mode",
                        lambda matched, cfg: env["build_mode"])
    monkeypatch.setattr(bench_core, "_kernel_compiler", lambda: env["kernel_compiler"])
    monkeypatch.setattr(build_sandbox, "_policy", build_sandbox.SandboxPolicy(enabled=False))
    env["pkgbuild"] = pb
    return env


def _resolve(env, fail=None):
    return bench_core.resolve_package("foo", fail or (lambda m: env.setdefault("msg", m)),
                                      config={})


def test_resolves_an_installed_clang_package(target_env):
    t = _resolve(target_env)
    assert isinstance(t, bench_core.PackageTarget)
    assert (t.pkgbase, t.version, t.kernel, t.lib32) == ("foo", "1.2-3", False, False)


@pytest.mark.parametrize("tweak, words", [
    (lambda e: e["installed"].pop("foo"), "not installed"),
    (lambda e: e["profile"].update(CC="gcc"), "builds with gcc"),
    (lambda e: (e.update(build_mode="kernel"), e.update(kernel_compiler="gcc")),
     "builds with gcc"),
])
def test_refusals_exit_2(target_env, tweak, words):
    tweak(target_env)
    assert _resolve(target_env) == 2
    assert words in target_env["msg"]


def test_missing_pkgbuild_points_at_fetch(target_env, monkeypatch):
    def missing(pkg, cfg):
        raise FileNotFoundError(pkg)
    monkeypatch.setattr("sysforge.primitives.config.find_pkgbuild", missing)
    assert _resolve(target_env) == 2
    assert "sysforge fetch foo" in target_env["msg"]


def test_a_sandboxed_package_is_refused_in_this_first_cut(target_env, monkeypatch):
    monkeypatch.setattr(build_sandbox, "_policy", build_sandbox.SandboxPolicy(enabled=True))
    assert _resolve(target_env) == 2
    assert "sandbox" in target_env["msg"]


def test_a_kernel_package_builds_with_the_kernel_stage_compiler(target_env):
    target_env.update(build_mode="kernel", kernel_compiler="llvm")
    target_env["profile"]["CC"] = "gcc"  # the kernel stage's compiler wins
    t = _resolve(target_env)
    assert isinstance(t, bench_core.PackageTarget) and t.kernel


def test_fingerprint_follows_the_flags(target_env):
    before = _resolve(target_env).fingerprint
    target_env["profile"]["CFLAGS"] = "-O2"
    assert _resolve(target_env).fingerprint != before


# --- the jobs --------------------------------------------------------------

def _target(tmp_path, kernel=False):
    return bench_core.PackageTarget("foo", _pkgbuild(tmp_path), "1.2-3",
                                    {"CC": "clang", "CFLAGS": "-O3"}, kernel, False, "fp")


@pytest.fixture
def no_conf(monkeypatch):
    monkeypatch.setattr(bench_core, "_write_conf",
                        lambda target, cc, cxx, dest: dest.write_text("x\n"))


def test_jobs_change_only_the_compiler(tmp_path, monkeypatch, no_conf):
    monkeypatch.setenv("PATH", "/usr/lib/ccache/bin:/usr/bin")
    monkeypatch.setenv("RUSTC_WRAPPER", "sccache")
    monkeypatch.delenv("LD_LIBRARY_PATH", raising=False)
    work = tmp_path / "work"
    work.mkdir()
    jobs = bench_core._package_jobs(_target(tmp_path), work, tmp_path / "prefix")
    stock, mine = jobs["stock"], jobs["sysforge"]
    assert stock.env["CC"] == str(work / "stock-bin/clang")
    assert stock.env["PATH"].split(":")[0] == str(work / "stock-bin")
    assert mine.env["CC"] == "/usr/bin/clang" and mine.env["PATH"] == "/usr/bin"
    for job in (stock, mine):
        assert "RUSTC_WRAPPER" not in job.env and job.env["CCACHE_DISABLE"] == "1"
        assert "LD_LIBRARY_PATH" not in job.env  # the wrapper carries it, not the build
        assert job.setup[0][:2] == ("rm", "-rf") and job.setup[1][:2] == ("cp", "-a")
        argv = job.argvs[0]
        assert argv[:3] == ("env", "-C", str(tmp_path / "src/foo"))
        assert {"--noextract", "--noarchive", "--nocheck"} <= set(argv)


def test_kernel_jobs_set_llvm(tmp_path, no_conf):
    work = tmp_path / "work"
    work.mkdir()
    jobs = bench_core._package_jobs(_target(tmp_path, kernel=True), work, tmp_path / "p")
    assert jobs["stock"].env["LLVM"] == "1" and jobs["sysforge"].env["LLVM_IAS"] == "1"


def test_wrapper_execs_the_stock_clang_with_its_libs(tmp_path):
    bench_core._write_wrappers(tmp_path / "prefix", tmp_path / "bin")
    text = (tmp_path / "bin/clang++").read_text()
    assert f'"{tmp_path}/prefix/usr/bin/clang++"' in text
    assert f"{tmp_path}/prefix/usr/lib" in text and "exec" in text


def test_conf_turns_ccache_off(tmp_path, monkeypatch):
    from contextlib import contextmanager

    @contextmanager
    def fake_emit(resolved, **kw):
        p = tmp_path / "emitted.conf"
        p.write_text("BUILDENV=(ccache check)\n")
        yield str(p)
    monkeypatch.setattr("sysforge.primitives.makepkg_conf.emit_makepkg_conf", fake_emit)
    dest = tmp_path / "out.conf"
    bench_core._write_conf(_target(tmp_path), "clang", "clang++", dest)
    assert dest.read_text().endswith(bench_core._NO_CCACHE)


# --- the flow --------------------------------------------------------------

@pytest.fixture
def flow(tmp_path, monkeypatch):
    env = {"samples": {"stock": [10.0, 11.0], "sysforge": [8.0, 9.0]}, "kw": None}
    monkeypatch.setattr(bench_core, "_sysforge_clang",
                        lambda sd, fail, verb: ({"built_at": "2026-12-01T00:00:00Z"},
                                                "23.1.1-1"))
    monkeypatch.setattr(bench_core, "resolve_package",
                        lambda pkg, fail: _target(tmp_path))
    work = tmp_path / "work"
    monkeypatch.setattr(bench_core, "_work_root",
                        lambda pkgbase: (work.mkdir(exist_ok=True), work)[1])
    monkeypatch.setattr(bench_core, "_stock_prefix",
                        lambda tmp, offline, verb: (tmp / "stock", "23.1.1-1"))
    monkeypatch.setattr(bench_core, "_package_jobs", lambda t, w, p: {
        "stock": bh.Job((("true",),), {}), "sysforge": bh.Job((("true",),), {})})
    monkeypatch.setattr(bench_core, "_prepare", lambda t, w, e: None)

    def fake_run(jobs, runs, **kw):
        env["kw"] = kw
        return env["samples"]
    monkeypatch.setattr(bench_core.bh, "run_interleaved", fake_run)
    env["work"] = work
    return env


def _pkg_args(tmp_path, runs=2):
    return argparse.Namespace(pkg="foo", runs=runs, offline=False, state_dir=str(tmp_path))


def test_success_reports_and_records_by_package(tmp_path, flow, capsys):
    assert bench_cmd.cmd_bench_package(_pkg_args(tmp_path)) == 0
    assert "stock/sysforge: 1.24x" in capsys.readouterr().err
    r = bs.load(tmp_path, bench_core.package_target("foo"))
    assert r.corpus == "foo 1.2-3 build()" and r.runs == 2 and r.fingerprint == "fp"
    assert bs.load(tmp_path, "toolchain") is None  # its own table
    assert flow["kw"]["warmup"] is False
    assert not flow["work"].exists()  # the work tree is removed


def test_a_failed_build_exits_1_records_nothing_and_cleans_up(tmp_path, flow, monkeypatch):
    def boom(jobs, runs, **kw):
        raise bh.BenchFailed("stock", ["makepkg"], "error", "build")
    monkeypatch.setattr(bench_core.bh, "run_interleaved", boom)
    assert bench_cmd.cmd_bench_package(_pkg_args(tmp_path)) == 1
    assert bs.load(tmp_path, bench_core.package_target("foo")) is None
    assert not flow["work"].exists()


def test_no_stock_clang_exits_1(tmp_path, flow, monkeypatch):
    def unavailable(tmp, offline, verb):
        raise sp.StockUnavailable("not in cache")
    monkeypatch.setattr(bench_core, "_stock_prefix", unavailable)
    assert bench_cmd.cmd_bench_package(_pkg_args(tmp_path)) == 1


def test_default_verbosity_is_quiet(tmp_path, flow, quiet_at_default):
    err_v0, _ = quiet_at_default(lambda: bench_cmd.cmd_bench_package(_pkg_args(tmp_path)))
    assert "stock/sysforge" in err_v0


def test_parser_defaults_and_registration():
    from sysforge.cli import _build_parser
    args = _build_parser().parse_args(["bench", "package", "mesa"])
    assert args.verb_cls is bench_cmd.BenchPackageVerb
    assert args.runs == bench_core.PACKAGE_RUNS < bench_core.DEFAULT_RUNS

# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""
bench_core.py — the shared bench engine behind ``bench toolchain``,
``bench package``, ``state profiles`` and the toolchain stage (3.4.0-F6,
3.4.0-F11, 3.5.0-F24).

``run_toolchain_bench`` times the installed sysforge-built clang against the
stock repo clang of the repo version, on the bench's own workload
(``primitives/bench_workload.py``), and reports the median, spread and
stock/sysforge ratio. Report only: no verdict and no threshold, because a
cutoff tuned on one host means nothing on another. Read-only: the stock build
is extracted into a temp prefix by ``primitives/stock_pkg.py`` and nothing is
installed or escalated. The last result is recorded through
``primitives/bench_state.py`` for ``state profiles``.

``run_package_bench`` times one installed package's ``build()`` with its
resolved profile, once with each clang, from a pristine copy of its prepared
source tree (see the function). Same report and record, keyed
``package:<pkgbase>``.

This is the one home, like ``build_core`` for ``build``/``update``: verb
modules are peers and may not import each other, so ``bench_cmd`` (the
argparse surface), ``state_cmd`` (the GAIN column) and the toolchain stage
(``[bench] after_build``) all call in here.
"""
from __future__ import annotations

import os
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from sysforge import log
from sysforge.primitives import bench_harness as bh
from sysforge.primitives import bench_state, bench_workload, run, stock_pkg

_log = log.get_logger("BENCH")

TARGET = "toolchain"
_STOCK_PKGS = ("clang", "llvm-libs")
# Split out of clang in 23.1.3-4 (resource dir, libclang-cpp); a sync DB from
# before the split has no such package (3.5.0-B146).
_STOCK_OPTIONAL = ("clang-libs",)
_INSTALLED_CC = "/usr/bin/clang"
_INSTALLED_CXX = "/usr/bin/clang++"
DEFAULT_RUNS = 5


def installed_version(name: str) -> str | None:
    """``pacman -Q`` version of *name*, or ``None`` when not installed."""
    res = run.probe(["pacman", "-Q", name])
    parts = res.stdout.split() if res.returncode == 0 else []
    return parts[1] if len(parts) == 2 else None


def _recorded_version(entry: dict) -> str:
    """The ``[epoch:]pkgver-pkgrel`` a build_state entry recorded (pacman -Q shape)."""
    epoch = str(entry.get("epoch") or "0")
    ver = f"{entry.get('pkgver')}-{entry.get('pkgrel')}"
    return ver if epoch == "0" else f"{epoch}:{ver}"


def _clang_present() -> bool:
    return Path(_INSTALLED_CC).exists() and Path(_INSTALLED_CXX).exists()


def _build_entry(state_dir: Path) -> dict | None:
    from sysforge.primitives.build_state import BuildState
    return BuildState(state_dir).get("clang")


def recorded_built_at(state_dir: Path) -> str | None:
    """build_state's ``built_at`` for clang: what dates the build a result measured."""
    entry = _build_entry(Path(state_dir)) or {}
    value = entry.get("built_at")
    return str(value) if value else None


def load_tcfg():
    """The typed toolchain.toml, or ``None`` (absent or unparseable: the defaults)."""
    from sysforge.pipeline.stages.toolchain import config as tconfig
    try:
        return tconfig.load()
    except RuntimeError as exc:
        _log.warn(str(exc))
        return None


def _corpus(tcfg) -> tuple[str, ...]:
    return tuple(getattr(tcfg, "bench_corpus", ()) or ())


def _workload(tcfg, tmp: Path) -> bench_workload.Workload:
    corpus = _corpus(tcfg)
    if corpus:
        return bench_workload.configured_workload(corpus)
    return bench_workload.default_workload(tmp)


def current_fingerprint(tcfg, recorded: bench_state.BenchResult | None = None) -> str | None:
    """The fingerprint the bench would measure today (``state profiles`` staleness).

    ``None`` when the configured corpus no longer resolves: no current workload
    can match a stored result, so the caller treats it as stale. With a
    *recorded* result whose ``corpus_key`` still matches the corpus's paths,
    sizes and mtimes, its fingerprint is returned without reading the sources.
    """
    corpus = _corpus(tcfg)
    if not corpus:
        return bench_workload.default_fingerprint()
    try:
        files = bench_workload.corpus_files(corpus)
        if recorded and recorded.corpus_key and \
                bench_workload.stat_key(files) == recorded.corpus_key:
            return recorded.fingerprint
        return bench_workload.fingerprint(files)
    except (ValueError, OSError):
        return None


def _stock_env(prefix: Path) -> dict[str, str]:
    # Without this the stock binary resolves libLLVM/libclang-cpp from the host,
    # which is the sysforge build: the comparison would silently be ~1.00x.
    env = dict(os.environ)
    env["LD_LIBRARY_PATH"] = str(prefix / "usr/lib")
    return env


def _probe_stock(prefix: Path) -> None:
    stock_pkg.check_complete(prefix)
    res = run.probe([str(prefix / "usr/bin/clang"), "--version"], env=_stock_env(prefix))
    if res.returncode != 0:
        raise stock_pkg.StockUnavailable(
            f"the extracted stock clang does not run: {(res.stderr or '').strip()}")


def _jobs(workload: bench_workload.Workload, prefix: Path, objdir: Path) -> dict[str, bh.Job]:
    def argvs(cc: str, cxx: str, tag: str) -> tuple[tuple[str, ...], ...]:
        return tuple(
            tuple(bench_workload.compile_argv(cc, cxx, src, objdir / f"{tag}-{i}.o"))
            for i, src in enumerate(workload.files)
        )
    stock_cc = str(prefix / "usr/bin/clang")
    stock_cxx = str(prefix / "usr/bin/clang++")
    return {
        "stock": bh.Job(argvs(stock_cc, stock_cxx, "stock"), _stock_env(prefix)),
        "sysforge": bh.Job(argvs(_INSTALLED_CC, _INSTALLED_CXX, "sysforge")),
    }


def _run_jobs(jobs: dict[str, bh.Job], runs: int,
              on_round: Callable[[str], None] | None = None) -> dict[str, list[float]]:
    return bh.run_interleaved(jobs, runs, on_round=on_round)


def _phase(label: str | None, verb: str = "bench toolchain") -> None:
    """Show *label* on the progress line (3.4.0-F9); ``None`` clears it.

    Without it the verb is silent from launch to report: a ~105 MB download,
    the extraction and every timed round read as a hang. The narration at
    ``info()`` stays as it was; this is the display, not the log.
    """
    from sysforge.ui import progress
    progress.phase(None if label is None else f"{verb}: {label}")


def _fmt(stat: bh.Stat) -> str:
    return f"median {stat.median:.2f}s  ({stat.low:.2f}-{stat.high:.2f})"


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def _report(workload, runs, stock_ver, inst_ver, s_stat, i_stat, relation, ratio) -> None:
    _log.ui(f"corpus: {workload.label} ({_plural(len(workload.files), 'file')}) · "
            f"{_plural(runs, 'run')}, interleaved")
    _log.ui(f"stock     clang {stock_ver}  {_fmt(s_stat)}")
    _log.ui(f"sysforge  clang {inst_ver}  {_fmt(i_stat)}")
    if relation == bh.DIFFERS:
        _log.ui(f"versions differ (stock {stock_ver}, installed {inst_ver}): "
                "the ratio includes upstream changes, not only the optimization")
    if ratio is None:
        _log.ui(f"no ratio: stock {stock_ver} and installed {inst_ver} are different "
                "major versions, so the comparison would not isolate the optimization")
    else:
        _log.ui(f"stock/sysforge: {ratio:.2f}x")


def _obtain_all(pkgs, tmp: Path, offline: bool, verb: str = "bench toolchain") -> list[Path]:
    """Every archive of *pkgs*; on failure, drop what this attempt downloaded."""
    archives: list[Path] = []
    try:
        for p in pkgs:
            _phase(f"fetching stock {p.name} {p.version}", verb)
            archives.append(stock_pkg.obtain(p, tmp, offline=offline))
    except stock_pkg.StockUnavailable:
        for a in archives:
            if a.parent == tmp:
                a.unlink(missing_ok=True)  # $TMPDIR is usually a tmpfs
        raise
    return archives


def _fetch_stock(tmp: Path, offline: bool, verb: str = "bench toolchain"):
    """``(pkgs, archives)`` for the stock build, past a stale sync DB (3.5.0-F1).

    When no mirror serves what the system sync DB names, the DB is behind the
    repo: retry once against a private fresh copy. ``--offline`` never gets
    here, because an offline miss is not a download failure.
    """
    pkgs = stock_pkg.resolve(list(_STOCK_PKGS), optional=list(_STOCK_OPTIONAL))
    try:
        return pkgs, _obtain_all(pkgs, tmp, offline, verb)
    except stock_pkg.StockDownloadFailed as exc:
        _log.info(f"{exc}: the sync database looks stale; refreshing a private copy")
        _phase("refreshing a private copy of the sync database", verb)
        try:
            dbpath = stock_pkg.private_sync(tmp)
        except stock_pkg.StockUnavailable as sync_exc:
            raise stock_pkg.StockUnavailable(
                f"{exc}; {sync_exc}. The sync database is probably stale: "
                "run `pacman -Syu`, then bench again") from exc
        pkgs = stock_pkg.resolve(list(_STOCK_PKGS), optional=list(_STOCK_OPTIONAL),
                                 dbpath=dbpath)
        return pkgs, _obtain_all(pkgs, tmp, offline, verb)


def _stock_prefix(tmp: Path, offline: bool, verb: str) -> tuple[Path, str]:
    """Fetch, unpack and probe stock clang under *tmp*: ``(prefix, version)``.

    Raises ``stock_pkg.StockUnavailable``.
    """
    pkgs, archives = _fetch_stock(tmp, offline, verb)
    prefix = tmp / "stock"
    _phase("unpacking stock clang", verb)
    stock_pkg.extract(archives, prefix, downloaded_in=tmp)
    _probe_stock(prefix)
    return prefix, next(p.version for p in pkgs if p.name == "clang")


def _measure(tcfg, runs: int, offline: bool, fail: Callable[[str], None]):
    """Fetch and unpack stock clang, then time both compilers.

    Returns ``(workload, stock_version, samples)``, or the exit code when a
    step fails (the failure already reported through *fail*).
    """
    with tempfile.TemporaryDirectory(prefix="sysforge-bench-") as td:
        tmp = Path(td)
        try:
            workload = _workload(tcfg, tmp)
        except ValueError as exc:
            fail(f"bench toolchain: {exc}")
            return 1
        try:
            prefix, stock_ver = _stock_prefix(tmp, offline, "bench toolchain")
        except stock_pkg.StockUnavailable as exc:
            fail(f"bench toolchain: no stock clang to compare against: {exc}")
            return 1

        objdir = tmp / "obj"
        objdir.mkdir()
        _log.info(f"timing {_plural(len(workload.files), 'file')} x "
                  f"{_plural(runs, 'run')} per compiler")
        try:
            samples = _run_jobs(_jobs(workload, prefix, objdir), runs, on_round=_phase)
        except bh.BenchFailed as exc:
            fail(f"bench toolchain: {exc}")
            return 1
    return workload, stock_ver, samples


def _sysforge_clang(state_dir: Path, fail: Callable[[str], None],
                    verb: str) -> tuple[dict, str] | int:
    """``(build_state entry, version)`` of the installed sysforge clang, or exit 2.

    Shared by both bench targets: each needs a sysforge-built clang that is
    still the installed one to compare against stock.
    """
    if not _clang_present():
        fail(f"{verb}: clang is not installed; nothing to measure")
        return 2
    entry = _build_entry(state_dir)
    if not entry or entry.get("build_mode") == "pacman":
        fail(f"{verb}: the installed clang is the stock build, so there "
             "is nothing to compare (build one with `sysforge run toolchain`)")
        return 2
    inst_ver = installed_version("clang")
    if inst_ver is None:
        fail(f"{verb}: could not read the installed clang version")
        return 2
    recorded = _recorded_version(entry)
    if recorded != inst_ver:
        # Stage-owned entries are never auto-demoted, so a stock clang put back
        # by `pacman -S`/`-Syu` still has a sysforge record: timing it would
        # report stock against stock as the measured gain.
        fail(f"{verb}: the installed clang {inst_ver} is not the build "
             f"sysforge recorded ({recorded}); it was replaced outside sysforge. "
             "Rebuild it with `sysforge run toolchain` before benchmarking")
        return 2
    return entry, inst_ver


def run_toolchain_bench(state_dir: Path, *, runs: int = DEFAULT_RUNS,
                        offline: bool = False, tcfg=None,
                        fail: Callable[[str], None] | None = None) -> int:
    """Measure, report and record; return the exit code (0, 1 or 2).

    *tcfg* is the typed toolchain config (``None`` = defaults: built-in
    workload). *fail* receives each failure message; it defaults to
    ``error()``, and the toolchain stage passes its own so a bench that cannot
    run never reads as a failed toolchain install.
    """
    fail = fail or _log.error
    state_dir = Path(state_dir)

    checked = _sysforge_clang(state_dir, fail, "bench toolchain")
    if isinstance(checked, int):
        return checked
    entry, inst_ver = checked

    try:
        measured = _measure(tcfg, runs, offline, fail)
    finally:
        _phase(None)  # the report replaces the phase line, on every exit path
    if isinstance(measured, int):
        return measured
    workload, stock_ver, samples = measured

    s_stat = bh.summarize(samples["stock"])
    i_stat = bh.summarize(samples["sysforge"])
    relation = bh.version_relation(stock_ver, inst_ver)
    ratio = bh.ratio(s_stat, i_stat, relation)
    _report(workload, runs, stock_ver, inst_ver, s_stat, i_stat, relation, ratio)

    try:
        bench_state.save(state_dir, TARGET, bench_state.BenchResult(
            installed_version=inst_ver, stock_version=stock_ver,
            corpus=workload.label, fingerprint=workload.fingerprint, runs=runs,
            stock_median_s=round(s_stat.median, 4),
            installed_median_s=round(i_stat.median, 4),
            ratio=None if ratio is None else round(ratio, 4),
            measured_at=bench_state.now_iso(),
            built_at=str(entry.get("built_at") or ""),
            corpus_key=workload.stat_key,
        ))
    except OSError as exc:
        _log.warn(f"could not record the result in {state_dir}: {exc}")
    return 0


# ---------------------------------------------------------------------------
# bench package <pkg> (3.5.0-F24)
# ---------------------------------------------------------------------------

PACKAGE_RUNS = 3  # each run is a full build(), so fewer than bench toolchain's

# The stock clang reaches its own libLLVM/libclang-cpp through this wrapper,
# not through the build's environment: an LD_LIBRARY_PATH there would make
# cmake, meson and rustc load the stock libraries too.
_WRAPPER = ('#!/bin/sh\n'
            'LD_LIBRARY_PATH="{lib}${{LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}}" '
            'exec "{bin}" "$@"\n')
# makepkg's BUILDENV ccache entry, turned off for both sides: a cache hit would
# time a copy, not a compile.
_NO_CCACHE = 'BUILDENV=("${BUILDENV[@]/#ccache/!ccache}")\n'


@dataclass(frozen=True)
class PackageTarget:
    """What ``bench package`` builds: one PKGBUILD under its resolved profile."""

    pkgbase: str
    pkgbuild: Path
    version: str                    # the PKGBUILD's [epoch:]pkgver-pkgrel
    resolved: dict
    kernel: bool
    lib32: bool
    fingerprint: str


def _pkg_version(globals_: dict) -> str:
    ver = f"{globals_.get('pkgver', '?')}-{globals_.get('pkgrel', '?')}"
    epoch = str(globals_.get("epoch") or "0")
    return ver if epoch == "0" else f"{epoch}:{ver}"


def _kernel_compiler() -> str | None:
    """kernel.toml ``compiler`` (``gcc``/``llvm``), or ``None`` when unset."""
    from sysforge.pipeline.stages.kernel import config as kconfig
    try:
        kcfg = kconfig.load()
    except RuntimeError:
        return None
    return getattr(kcfg, "compiler", None) if kcfg is not None else None


def resolve_package(pkg: str, fail: Callable[[str], None],
                    config: dict | None = None) -> PackageTarget | int:
    """The installed package *pkg* as ``bench package`` would build it, or exit 2.

    Resolution is ``sysforge resolve``'s: the PKGBUILD under
    ``pkgbuild_src_dir``, its matched rules, its resolved profile. A package the
    profile builds with gcc, or one it would build in the sandbox, is refused.
    """
    from sysforge.primitives import build_fingerprint, build_sandbox
    from sysforge.primitives.config import find_pkgbuild, load_config, load_conflict_groups
    from sysforge.primitives.pkgbuild_meta import parse_pkgbuild
    from sysforge.primitives.profile import (
        get_build_mode, match_rules, resolve_profile, serialize_flags,
    )

    verb = "bench package"
    if installed_version(pkg) is None:
        fail(f"{verb}: {pkg} is not installed")
        return 2
    config = config if config is not None else (load_config() or {})
    try:
        pkgbuild = find_pkgbuild(pkg, config)
    except FileNotFoundError:
        fail(f"{verb}: no PKGBUILD for {pkg}; run `sysforge fetch {pkg}` first")
        return 2
    except RuntimeError as exc:
        fail(f"{verb}: {exc}")
        return 2
    try:
        pkgmeta = parse_pkgbuild(pkgbuild)
    except Exception as exc:  # noqa: BLE001 — any parse failure is a refusal here
        fail(f"{verb}: could not parse {pkgbuild}: {exc}")
        return 2
    globals_ = pkgmeta.get("globals", {})
    pkgbase = globals_.get("pkgbase") or (pkgmeta.get("pkgnames") or [pkg])[0]
    matched = match_rules(pkgmeta, config.get("rules", []))
    kernel = get_build_mode(matched, config) == "kernel"
    resolved = resolve_profile(pkgmeta, matched, config, load_conflict_groups())

    cc = resolved.get("CC") or os.environ.get("CC", "")
    if kernel:
        compiler = _kernel_compiler()
        cc = "clang" if compiler == "llvm" else ("gcc" if compiler == "gcc" else cc)
    if not Path(cc or "cc").name.startswith("clang"):
        fail(f"{verb}: {pkgbase} builds with {cc or 'the system default compiler'}, "
             "not clang, so there is no clang to compare")
        return 2
    if not kernel and build_sandbox.for_profile(build_sandbox.get_policy(), resolved).enabled:
        fail(f"{verb}: {pkgbase} builds in the build sandbox, and bench package "
             "runs its builds on the host; it does not support the sandbox yet")
        return 2
    lib32 = pkgbase.startswith("lib32-")
    fingerprint = build_fingerprint.hash_obj({
        "pkgbuild": build_fingerprint.hash_file(pkgbuild),
        "flags": serialize_flags(resolved),
        "kernel": kernel,
    })
    return PackageTarget(pkgbase, pkgbuild, _pkg_version(globals_), resolved,
                         kernel, lib32, fingerprint)


def _clean_path(path: str) -> str:
    """``PATH`` without the ccache/sccache compiler-masquerade directories."""
    return os.pathsep.join(p for p in path.split(os.pathsep)
                           if p and "ccache" not in p)


def _write_wrappers(prefix: Path, bindir: Path) -> None:
    bindir.mkdir(parents=True, exist_ok=True)
    for name in ("clang", "clang++"):
        w = bindir / name
        w.write_text(_WRAPPER.format(lib=prefix / "usr/lib", bin=prefix / "usr/bin" / name))
        w.chmod(0o755)


def _side_env(target: PackageTarget, cc: str, cxx: str, builddir: Path,
              pkgdest: Path, path_front: Path | None) -> dict[str, str]:
    from sysforge.primitives.makepkg_env import resolve_env_vars
    env = dict(os.environ)
    env.pop("RUSTC_WRAPPER", None)  # sccache: a hit would time a copy
    env["CCACHE_DISABLE"] = "1"
    env["PATH"] = _clean_path(env.get("PATH", ""))
    if path_front is not None:
        env["PATH"] = f"{path_front}{os.pathsep}{env['PATH']}"
    env.update(resolve_env_vars(target.resolved) or {})
    env.update({"CC": cc, "CXX": cxx, "BUILDDIR": str(builddir), "PKGDEST": str(pkgdest)})
    if target.kernel:
        env.update({"LLVM": "1", "LLVM_IAS": "1"})  # as the kernel build does
    return env


def _write_conf(target: PackageTarget, cc: str, cxx: str, dest: Path) -> None:
    from sysforge.primitives.makepkg_conf import emit_makepkg_conf
    with emit_makepkg_conf(target.resolved, cc_override=cc, cxx_override=cxx,
                           kernel_build=target.kernel, is_lib32=target.lib32) as conf:
        dest.write_text(Path(conf).read_text(encoding="utf-8") + _NO_CCACHE,
                        encoding="utf-8")


def _package_jobs(target: PackageTarget, work: Path, prefix: Path) -> dict[str, bh.Job]:
    """Both sides' jobs: the same timed makepkg, from the same restored tree."""
    srcdir = work / "build" / target.pkgbase / "src"
    pristine = work / "pristine"
    reset = (("rm", "-rf", str(srcdir), str(srcdir.parent / "pkg")),
             ("cp", "-a", "--reflink=auto", str(pristine), str(srcdir)))
    jobs = {}
    for label, cc, cxx, front in (
        ("stock", str(work / "stock-bin/clang"), str(work / "stock-bin/clang++"),
         work / "stock-bin"),
        ("sysforge", _INSTALLED_CC, _INSTALLED_CXX, None),
    ):
        conf = work / f"makepkg-{label}.conf"
        _write_conf(target, cc, cxx, conf)
        # makepkg's startdir is its working directory; the harness runs argv
        # without one, so `env -C` sets it.
        build = ("env", "-C", str(target.pkgbuild.parent),
                 "makepkg", "--noextract", "--noarchive", "--nocheck", "--nodeps",
                 "--holdver", "--force", "--config", str(conf),
                 "-p", target.pkgbuild.name)
        jobs[label] = bh.Job((build,), _side_env(target, cc, cxx, work / "build",
                                                 work / "pkg", front), setup=reset)
    return jobs


def _prepare(target: PackageTarget, work: Path, env: dict[str, str]) -> None:
    """Download, extract and ``prepare()`` once, then keep a pristine copy.

    Every timed round restores that copy to the same path, so a path
    ``prepare()`` baked in (a configure run there) still points at the tree.
    """
    conf = work / "makepkg-sysforge.conf"
    res = run.probe(["makepkg", "--nobuild", "--nodeps", "--holdver", "--noconfirm",
                     "--config", str(conf), "-p", target.pkgbuild.name],
                    env=env, cwd=str(target.pkgbuild.parent))
    if res.returncode != 0:
        tail = " / ".join((res.stderr or res.stdout or "").strip().splitlines()[-3:])
        raise bh.BenchFailed(target.pkgbase, ["makepkg", "--nobuild"],
                             tail or f"exit {res.returncode}", "prepare")
    srcdir = work / "build" / target.pkgbase / "src"
    copied = run.probe(["cp", "-a", "--reflink=auto", str(srcdir), str(work / "pristine")])
    if copied.returncode != 0:
        raise bh.BenchFailed(target.pkgbase, ["cp", "-a"], (copied.stderr or "").strip(),
                             "pristine copy")


def _work_root(pkgbase: str) -> Path:
    """Under makepkg's BUILDDIR, which is sized for builds; /tmp is often a tmpfs."""
    from sysforge.primitives import pacman
    base = pacman.get_builddir() or Path(tempfile.gettempdir())
    base.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix=f"sysforge-bench-{pkgbase}-", dir=base))


def run_package_bench(pkg: str, state_dir: Path, *, runs: int = PACKAGE_RUNS,
                      offline: bool = False,
                      fail: Callable[[str], None] | None = None) -> int:
    """Time *pkg*'s build with the stock and the sysforge clang (3.5.0-F24).

    Same preconditions, report and record as :func:`run_toolchain_bench`; the
    workload is the package's own ``build()`` (and ``package()``, without the
    archive), interleaved ABBA, ``--nocheck``, no download, no ccache. Nothing
    is installed; the work tree is removed afterwards.
    """
    import shutil

    fail = fail or _log.error
    verb = "bench package"
    state_dir = Path(state_dir)
    checked = _sysforge_clang(state_dir, fail, verb)
    if isinstance(checked, int):
        return checked
    entry, inst_ver = checked
    target = resolve_package(pkg, fail)
    if isinstance(target, int):
        return target

    work = _work_root(target.pkgbase)
    try:
        try:
            prefix, stock_ver = _stock_prefix(work, offline, verb)
        except stock_pkg.StockUnavailable as exc:
            fail(f"{verb}: no stock clang to compare against: {exc}")
            return 1
        _write_wrappers(prefix, work / "stock-bin")
        try:
            jobs = _package_jobs(target, work, prefix)
            _phase(f"preparing {target.pkgbase} {target.version}", verb)
            _prepare(target, work, jobs["sysforge"].env or {})
            _log.info(f"timing {target.pkgbase} build() x {_plural(runs, 'run')} per compiler")
            samples = bh.run_interleaved(jobs, runs, warmup=False,
                                         on_round=lambda label: _phase(label, verb))
        except bh.BenchFailed as exc:
            fail(f"{verb}: {exc}")
            return 1
    finally:
        _phase(None)
        shutil.rmtree(work, ignore_errors=True)

    s_stat = bh.summarize(samples["stock"])
    i_stat = bh.summarize(samples["sysforge"])
    relation = bh.version_relation(stock_ver, inst_ver)
    ratio = bh.ratio(s_stat, i_stat, relation)
    _log.ui(f"package: {target.pkgbase} {target.version} build() · "
            f"{_plural(runs, 'run')}, interleaved")
    _log.ui(f"stock     clang {stock_ver}  {_fmt(s_stat)}")
    _log.ui(f"sysforge  clang {inst_ver}  {_fmt(i_stat)}")
    if relation == bh.DIFFERS:
        _log.ui(f"versions differ (stock {stock_ver}, installed {inst_ver}): "
                "the ratio includes upstream changes, not only the optimization")
    if ratio is None:
        _log.ui(f"no ratio: stock {stock_ver} and installed {inst_ver} are different "
                "major versions, so the comparison would not isolate the optimization")
    else:
        _log.ui(f"stock/sysforge: {ratio:.2f}x")

    try:
        bench_state.save(state_dir, package_target(target.pkgbase), bench_state.BenchResult(
            installed_version=inst_ver, stock_version=stock_ver,
            corpus=f"{target.pkgbase} {target.version} build()",
            fingerprint=target.fingerprint, runs=runs,
            stock_median_s=round(s_stat.median, 4),
            installed_median_s=round(i_stat.median, 4),
            ratio=None if ratio is None else round(ratio, 4),
            measured_at=bench_state.now_iso(),
            built_at=str(entry.get("built_at") or ""),
        ))
    except OSError as exc:
        _log.warn(f"could not record the result in {state_dir}: {exc}")
    return 0


def package_target(pkgbase: str) -> str:
    """``bench.toml`` table name for a package result."""
    return f"package:{pkgbase}"

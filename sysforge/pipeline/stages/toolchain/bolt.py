# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""
toolchain/bolt.py — BOLT the PGO toolchain inside the llvm build (3.5.0-F3).

Runs right after Pass 4a, between the build and the install. Upstream builds
clang and BOLT in the same tree as llvm, so after 4a the build directory holds
unstripped, relocation-carrying ``libclang-cpp.so``/``libLLVM.so`` and the
in-tree ``llvm-bolt``. This step instruments those libraries, trains them by
replaying a sample of the tree's own compile commands with the new clang,
rewrites them with the merged profile, smoke-tests the result, swaps it into
the tree keeping the original mtime, and has makepkg repackage. The facts and
why each is needed are in ``primitives/bolt.py``.

Strictly optional: any failure before the repackage restores the tree and
leaves the 4a packages exactly as built, so the PGO toolchain still installs. A
failed repackage stops the stage before install, since the 4a packages may be
half-rewritten by then.

Separate from ``pgo.py`` because it is a different tool with a different
failure mode — the four PGO passes are one interdependent sequence, while this
either improves the result or is skipped.
"""
import contextlib
import dataclasses
import os
import shutil
from collections import Counter
from collections.abc import Callable, Generator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from sysforge.pipeline.stages.toolchain import config

from sysforge import log
from sysforge.primitives import bolt as _bolt
from sysforge.primitives import build_throttle
from sysforge.primitives import fs_provision
from sysforge.primitives import run

_log = log.get_logger("TOOLCHAIN")

# Compile commands replayed to train the instrumented libraries. Enough of
# clang's own front-end sources to cover parsing, Sema and codegen; the cost is
# a few minutes of instrumented compiles on top of a multi-hour build.
TRAINING_UNITS = 400

# Fewer successful training compiles than this share of the attempted ones
# means the instrumented libraries are not working: do not trust the profile.
_MIN_TRAINING_SHARE = 0.5

# Inside the build tree's lib/: the un-BOLTed libraries, kept so a rerun on the
# same tree starts from them (3.5.0-F7). Not matched by bolt_targets' glob.
PREBOLT_DIR = ".sysforge-prebolt"


def _store(tcfg: "config.ToolchainConfig") -> Path:
    return _bolt.resolve_store(tcfg.raw)


def _run_training(cmds: list[list[str]], *, env: dict, cwd: Path,
                  workers: int | None = None) -> tuple[int, Counter[str]]:
    """Run the training compiles in parallel.

    Returns how many succeeded and, for the rest, how often each failure
    reason (``bolt.failure_detail`` of its output) came up, so a failed
    training names why instead of only how many (4.0.1-B3).
    """
    def one(argv: list[str]) -> str | None:
        result = run.probe(argv, env=env, cwd=cwd)
        if result.returncode == 0:
            return None
        return _bolt.failure_detail(result.stderr or result.stdout or "") or (
            f"exit {result.returncode}")

    with ThreadPoolExecutor(max_workers=workers or os.cpu_count() or 1) as pool:
        outcomes = list(pool.map(one, cmds))
    return outcomes.count(None), Counter(o for o in outcomes if o is not None)


def _mirror_symlinks(lib_dir: Path, target: Path, into: Path) -> None:
    """Give ``into`` the soname symlinks ``lib_dir`` has for ``target``, so the
    dynamic loader finds the rewritten copy under every name it is asked for."""
    for link in lib_dir.iterdir():
        if link.is_symlink() and link.readlink() == Path(target.name):
            with contextlib.suppress(FileExistsError):
                (into / link.name).symlink_to(target.name)


@dataclasses.dataclass(frozen=True)
class _Throttle:
    prefix: list[str]
    workers: int | None


@contextlib.contextmanager
def _throttled() -> Generator[_Throttle]:
    """The ``[build]`` throttle for the BOLT cycle's own subprocesses.

    makepkg gets the throttle through its wrapper, but the cycle runs
    ``llvm-bolt``, ``merge-fdata`` and the training compiles itself, so they
    ran at full priority with one compile per CPU (4.0.1-B4). Since 4.0.1-F1
    they inherit the process's nice/ionice/cpu_quota; here whatever the
    process could not take prefixes every command (``nice``/``ionice``),
    ``jobs`` sets how many training
    compiles run at once, and the hard ceilings (``cpu_quota``,
    ``mem_limit``) go on one transient ``--user`` slice that each command's
    scope joins, so they bound the cycle as a whole rather than each compile.
    Best-effort like the rest of the throttle: a ceiling that cannot be set
    warns and the cycle runs under nice/ionice alone.
    """
    throttle = build_throttle.resolve_throttle(None)
    front = build_throttle.wrapper_argv(throttle, scope=False)
    # What the process already runs under is inherited (4.0.1-F1): only a
    # ceiling it lacks (mem_limit, or a cpu_quota it could not take) needs the
    # slice, which then carries every ceiling, since it is not inside the
    # process's scope.
    props = (build_throttle.cgroup_properties(throttle)
             if build_throttle.cgroup_properties(build_throttle.child_throttle(throttle))
             else [])
    if not props:
        yield _Throttle(front, throttle.jobs)
        return
    slice_name = f"sysforge-bolt-{os.getpid()}.slice"
    tools = shutil.which("systemd-run") and shutil.which("systemctl")
    result = run.probe(["systemctl", "--user", "set-property", "--runtime", slice_name,
                        *props]) if tools else None
    if result is None or result.returncode != 0:
        why = (result.stderr or "").strip() if result is not None else "systemd-run not found"
        _log.warn(f"[BOLT] could not apply {' '.join(props)} ({why}): the cycle runs "
                  "under nice/ionice only")
        yield _Throttle(front, throttle.jobs)
        return
    _log.info(f"[BOLT] throttled: {' '.join(props)} on {slice_name}")
    try:
        yield _Throttle(["systemd-run", "--user", "--scope", "--quiet",
                         f"--slice={slice_name}", *front], throttle.jobs)
    finally:
        run.probe(["systemctl", "--user", "stop", slice_name])
        run.probe(["systemctl", "--user", "revert", slice_name])


def _cycle(build: Path, targets: list[Path], workload: str, td: Path,
           throttle: "_Throttle | None" = None) -> dict[Path, Path]:
    """Instrument → train → merge → optimize → smoke-test. Returns
    ``{build-tree lib: rewritten copy}``; raises :class:`BoltError`.

    Every subprocess runs behind ``throttle.prefix`` and training runs
    ``throttle.workers`` compiles at a time (:func:`_throttled`)."""
    pre = throttle.prefix if throttle else []
    workers = throttle.workers if throttle else None
    llvm_bolt = _bolt.tree_tool(build, "llvm-bolt")
    merge_fdata = _bolt.tree_tool(build, "merge-fdata")
    runtime = _bolt.tree_tool(build, "libbolt_rt_instr.a")
    clangxx = _bolt.tree_tool(build, "clang++")
    missing = [p.name for p in (llvm_bolt, merge_fdata, runtime, clangxx) if not p.exists()]
    if missing:
        raise _bolt.BoltError(
            f"the build tree has no {', '.join(missing)}: upstream's llvm PKGBUILD "
            "builds bolt in-tree since 23.1.3-3; an older pin does not")
    if not _bolt.runtime_linkable(runtime):
        raise _bolt.BoltError(
            f"{runtime} calls memset through the GOT (built by GCC with -fno-plt), "
            "which llvm-bolt's linker rejects for every input")
    for lib in targets:
        if not _bolt.has_relocations(lib):
            raise _bolt.BoltError(
                f"{lib.name} has no relocations: it was not linked with "
                f"{_bolt.EMIT_RELOCS_LDFLAG}")

    inst, prof, opt, obj = (td / d for d in ("inst", "prof", "opt", "obj"))
    for d in (inst, prof, opt, obj):
        d.mkdir()
    for lib in targets:
        _bolt.run_step(
            [*pre, *_bolt.instrument_cmd(llvm_bolt, lib, inst / lib.name,
                                         prof / f"{lib.name}.fdata", runtime)],
            what=f"instrument {lib.name}")
        _mirror_symlinks(lib.parent, lib, inst)

    if workload:
        src = Path(workload).expanduser()
        if not src.is_file():
            raise _bolt.BoltError(f"[bolt] training_workload {src} not found")
        cmds = [_bolt.compile_workload_argv(clangxx, src, obj / "w.o")]
    else:
        cmds = _bolt.training_commands(
            build, clangxx, obj, target=f"lib/{targets[0].name}", limit=TRAINING_UNITS)
        if not cmds:
            src = _bolt.write_default_workload(td)
            cmds = [_bolt.compile_workload_argv(clangxx, src, obj / "w.o")]
    lib_path = f"{inst}:{build / 'lib'}"
    _log.ui(f"[BOLT] training: {len(cmds)} compile(s) with the instrumented libraries")
    ok, failures = _run_training(
        [[*pre, *c] for c in cmds], env={**os.environ, "LD_LIBRARY_PATH": lib_path},
        cwd=build, workers=workers)
    if ok < max(1, int(len(cmds) * _MIN_TRAINING_SHARE)):
        reason, count = failures.most_common(1)[0] if failures else ("", 0)
        raise _bolt.BoltError(
            f"only {ok} of {len(cmds)} training compiles succeeded with the "
            "instrumented libraries"
            + (f"; {count} failed with: {reason}" if reason else ""))

    rewritten: dict[Path, Path] = {}
    for lib in targets:
        profiles = sorted(prof.glob(f"{lib.name}.fdata.*.fdata"))
        if not profiles:
            raise _bolt.BoltError(f"training wrote no profile for {lib.name}")
        merged = td / f"{lib.name}.merged.fdata"
        _bolt.run_step([*pre, *_bolt.merge_cmd(merge_fdata, profiles, merged)],
                       what=f"merge {len(profiles)} profile(s) for {lib.name}")
        _bolt.run_step([*pre, *_bolt.optimize_cmd(llvm_bolt, lib, merged, opt / lib.name)],
                       what=f"optimize {lib.name}")
        _mirror_symlinks(lib.parent, lib, opt)
        rewritten[lib] = opt / lib.name

    _bolt.run_step(
        [*pre, *cmds[0]], what="smoke test (compile with the rewritten libraries)",
        env={**os.environ, "LD_LIBRARY_PATH": f"{opt}:{build / 'lib'}"}, cwd=build)
    return rewritten


def _keep_profiles(tcfg: "config.ToolchainConfig", td: Path, targets: list[Path]) -> None:
    """Copy the merged profiles into the BOLT store, for the record."""
    store = _store(tcfg)
    try:
        fs_provision.ensure_writable_dir(store)
        for lib in targets:
            merged = td / f"{lib.name}.merged.fdata"
            if merged.is_file():
                shutil.copy2(merged, store / f"{lib.name}.fdata")
    except (OSError, fs_provision.FsProvisionError) as e:
        _log.warn(f"[BOLT] could not keep the profiles in {store}: {e}")


def check_bolt_only_tree(pgo_map: dict, entry: dict | None, *, libllvm: bool,
                         flag: str = "--bolt-only") -> Path | None:
    """Refuse ``--bolt-only`` unless the tree is the last Pass-4a build (3.5.0-F7).

    Also the check before BOLTing the tree a reused Pass 4a left (4.0.1-B1),
    which names itself through *flag* in the messages.

    ``entry`` is llvm's ``build_state`` record. Returns the ``$BUILDDIR/<pkgbase>``
    the tree sits under (from the recorded ``BUILDDIR``; ``None`` falls back to
    the system one), for :func:`optimize_in_build`. Raises ``RuntimeError``
    naming the first mismatch:

    * the record must say llvm was last built as ``pgo_llvm`` at the PKGBUILD's
      own version, so the tree is not from another version or a stock build;
    * ``libclang-cpp`` must carry relocations: only Pass 4 links with
      ``--emit-relocs``, so a tree an aborted run left in Passes 1-3 has none;
    * llvm's built packages for that version must be in PKGDEST and no older
      than the tree's ``libclang-cpp``, i.e. packaged from this tree.
    """
    from sysforge.build import makepkg_wrapper
    from sysforge.pipeline.stages.toolchain import pkgbuilds
    from sysforge.primitives import build_state

    pkgbuild, pkgbase, want_label = pkgbuilds.check_last_pgo_build(
        pgo_map, entry, flag=flag, tag="BOLT")
    # check_last_pgo_build refused a missing record; `or {}` is for the checker.
    recorded = build_state.recorded_builddir(entry or {})
    root = recorded / pkgbase if recorded else None
    build = _bolt.build_tree_for(pkgbuild, build_root=root)
    if build is None:
        raise RuntimeError(f"[BOLT] {flag}: no llvm build tree found for {pkgbuild}")
    # Repackaging reruns package(), whose install targets rebuild every object
    # ninja finds out of date, with the compiler CMake recorded: refuse here,
    # before minutes of BOLT, not in package(). The compiler being gone is the
    # clearest case (4.0.1-B5); ninja's own dry run catches the rest, such as
    # an install replacing the headers of the clang a reused profile built
    # Pass 4a with (4.0.1-B9).
    rebuild = ("rebuild the optimized llvm instead (`sysforge run toolchain "
               "--no-reuse-built --bolt`)")
    compiler = _bolt.tree_compiler(build)
    if compiler is not None and not compiler.exists():
        raise RuntimeError(
            f"[BOLT] {flag}: {build} was built by {compiler}, which is gone (an "
            "install with [bolt] off removes the PGO staging), so repackaging it "
            f"would rebuild the whole tree; {rebuild}")
    stale_tree = _bolt.tree_rebuild_reason(build)
    if stale_tree is not None:
        raise RuntimeError(
            f"[BOLT] {flag}: repackaging {build} would rebuild it ({stale_tree}); "
            f"{rebuild}")
    targets = _bolt.bolt_targets(build, libllvm=libllvm)
    if not targets:
        raise RuntimeError(f"[BOLT] {flag}: no libclang-cpp in {build / 'lib'}")
    lib = targets[0]
    # A tree a full run already BOLTed holds BOLT output, which has no
    # relocations; optimize_in_build restores the kept original before it
    # starts, so that is the library to judge (4.0.1-B10).
    kept = lib.parent / PREBOLT_DIR / lib.name
    unbolted = kept if kept.is_file() else lib
    if not _bolt.has_relocations(unbolted):
        raise RuntimeError(
            f"[BOLT] {flag}: {unbolted} has no relocations, so {build} is not a "
            "Pass-4a tree (an interrupted full run leaves an earlier pass's); "
            "run `sysforge run toolchain` to rebuild it")
    artifacts = makepkg_wrapper._artifacts_for_pkgbuild(pkgbuild.parent)
    if not artifacts:
        raise RuntimeError(
            f"[BOLT] {flag}: no built llvm package for {want_label} in "
            "PKGDEST to repackage and install")
    lib_mtime = lib.stat().st_mtime
    stale = [a.name for a in artifacts if Path(a).stat().st_mtime < lib_mtime]
    if stale:
        raise RuntimeError(
            f"[BOLT] {flag}: {', '.join(stale)} is older than {lib.name}, so "
            f"the tree was rebuilt after packaging; run `sysforge run toolchain`")
    return root


def _restore_originals(targets: list[Path]) -> None:
    """Put back each library's saved un-BOLTed original, mtime included."""
    for lib in targets:
        saved = lib.parent / PREBOLT_DIR / lib.name
        if saved.is_file():
            shutil.copy2(saved, lib)


def _save_originals(targets: list[Path]) -> Path:
    """Keep each un-BOLTed library beside the tree before it is replaced."""
    keep = targets[0].parent / PREBOLT_DIR
    keep.mkdir(exist_ok=True)
    for lib in targets:
        if not (keep / lib.name).exists():
            shutil.copy2(lib, keep / lib.name)
    return keep


# What this run's BOLT step did, for the stage's end-of-run summary
# (4.0.1-B9): its own lines are logged when it runs, often an hour before the
# summary, and nothing at the end said whether it applied. Reset by
# ToolchainStage.run; None when BOLT did not come up (off, dry run, gcc).
_outcome: str | None = None


def reset_outcome() -> None:
    global _outcome
    _outcome = None


def record_outcome(text: str) -> None:
    global _outcome
    _outcome = text


def outcome() -> str | None:
    return _outcome


def optimize_in_build(
    pgo_map: dict, tcfg: "config.ToolchainConfig", options, *,
    repackage: Callable[[], None], build_root: Path | None = None,
    strict: bool = False,
) -> bool:
    """BOLT the Pass-4a build tree and repackage; True when the packages changed.

    No-op unless ``[bolt] enabled`` (and not a dry run). ``repackage`` reruns
    makepkg's ``package()`` for the llvm PKGBUILD (``--repackage``) with the
    same settings 4a used; the caller owns those. ``build_root`` is the
    ``$BUILDDIR/<pkgbase>`` Pass 4a reported building in (3.5.0-B22).

    The un-BOLTed libraries are kept in ``lib/PREBOLT_DIR`` and restored before
    every cycle, so a rerun on the same tree starts from them; a library that
    is BOLT output with no kept original is refused. A Pass-4a rebuild clears
    ``src``, so a kept original never outlives its tree (3.5.0-F7).

    ``strict`` (``--bolt-only``, which has nothing to install without BOLT)
    turns every skip into a ``RuntimeError`` instead of a warning.
    """
    def skip(reason: str) -> bool:
        record_outcome(f"skipped: {reason}")
        if strict:
            raise RuntimeError(f"[BOLT] {reason}; nothing was installed.")
        _log.warn(f"[BOLT] skipped: {reason}. The PGO toolchain installs un-BOLTed.")
        return False

    bcfg = tcfg.bolt
    if not bcfg.enabled:
        return False
    if options.dry_run:
        _log.ui("[dry-run] would BOLT libclang-cpp"
                f"{' and libLLVM' if bcfg.libllvm else ''} in the llvm build tree")
        return False
    pkgbuild = pgo_map.get("clang")
    if pkgbuild is None:
        return skip(
            "clang is not built by the PGO PKGBUILD, so its libraries are not "
            "in the Pass-4a build tree (BOLT needs upstream's single llvm package)")
    build = _bolt.build_tree_for(Path(pkgbuild), build_root=build_root)
    if build is None:
        return skip(f"no llvm build tree found for {pkgbuild}")
    targets = _bolt.bolt_targets(build, libllvm=bcfg.libllvm)
    if not targets:
        return skip(f"no libclang-cpp in {build / 'lib'}")
    _restore_originals(targets)
    for lib in targets:
        if _bolt.is_bolted(lib):
            return skip(
                f"{lib.name} is already BOLT output and its original was not kept; "
                "rebuild llvm (`sysforge run toolchain`) for an un-BOLTed tree")

    names = ", ".join(t.name for t in targets)
    _log.ui(f"[BOLT] optimizing {names} in {build}")
    with _work_dir(build) as td:
        try:
            with _throttled() as throttle:
                rewritten = _cycle(build, targets, bcfg.training_workload, td, throttle)
        except _bolt.BoltError as e:
            return skip(str(e))

        keep = _save_originals(targets)
        for lib, new in rewritten.items():
            _bolt.replace_keep_mtime(new, lib)
        try:
            repackage()
        except Exception as e:
            for lib in targets:
                _bolt.replace_keep_mtime(keep / lib.name, lib)
            raise RuntimeError(
                f"[BOLT] repackaging llvm after BOLT failed ({e}); the Pass-4a "
                "packages may be partly rewritten, so nothing was installed. "
                "Rerun with [bolt] enabled = false to install the PGO toolchain "
                "without BOLT.") from e
        _keep_profiles(tcfg, td, targets)
    stamped = _record_bolted(Path(pkgbuild), targets, options)
    record_outcome(f"{names} rewritten"
                   + (f" ({', '.join(stamped)} recorded {_bolt.BUILD_MODE})" if stamped else ""))
    _log.ui(f"[BOLT] {names} rewritten and repackaged"
            + (f"; recorded build_mode {_bolt.BUILD_MODE} for {', '.join(stamped)}"
               if stamped else ""))
    return True


# The BOLT cycle's scratch space, inside the llvm build tree (4.0.1-B1).
WORK_DIR = "sysforge-bolt"


@contextlib.contextmanager
def _work_dir(build: Path) -> Generator[Path]:
    """A scratch dir for one BOLT cycle, on the build tree's filesystem.

    Never ``/tmp``: the cycle holds the instrumented libraries and one
    ``.fdata`` profile per training process, more than the per-user quota
    systemd mounts a tmpfs ``/tmp`` with (``usrquota``), so the last profiles
    were cut short and the merged one could not be written (4.0.1-B1). The
    build tree's filesystem is the one Gate 1's ``min_build_free_gb`` checked.
    A dir an interrupted run left behind is cleared first, and the dir is
    removed when the cycle ends, however it ends.
    """
    td = build / WORK_DIR
    shutil.rmtree(td, ignore_errors=True)
    td.mkdir()
    try:
        yield td
    finally:
        shutil.rmtree(td, ignore_errors=True)


def _package_contents(artifact: Path) -> tuple[str | None, list[str]]:
    """A built package's ``pkgname`` (from ``.PKGINFO``) and its file list."""
    info = run.probe(["bsdtar", "-xOqf", str(artifact), ".PKGINFO"])
    name = next((line.split("=", 1)[1].strip() for line in info.stdout.splitlines()
                 if line.startswith("pkgname")), None) if info.returncode == 0 else None
    listing = run.probe(["bsdtar", "-tf", str(artifact)])
    return name, listing.stdout.splitlines() if listing.returncode == 0 else []


def _record_bolted(pkgbuild: Path, targets: list[Path], options) -> list[str]:
    """Stamp ``build_mode = bolt_llvm`` on the packages carrying a rewritten library.

    The repackage's makepkg record wrote every member as ``source_built``; only
    the members whose package holds one of *targets* (``clang`` for
    ``libclang-cpp``, ``llvm-libs`` for ``libLLVM``) are BOLT output, so only
    they are restamped, found from the packages themselves rather than an
    assumed layout (3.5.0-B31). Best-effort: the packages are already right, so
    a failure to record warns and the run goes on. Returns the names stamped.
    """
    from sysforge.build import makepkg_wrapper
    from sysforge.pipeline.state import resolve_state_dir
    from sysforge.primitives.build_state import BuildState

    libs = {t.name for t in targets}
    try:
        members = []
        for art in makepkg_wrapper._artifacts_for_pkgbuild(pkgbuild.parent):
            name, files = _package_contents(Path(art))
            if name and any(Path(f).name in libs for f in files):
                members.append(name)
        if not members:
            return []
        state_dir, _ = resolve_state_dir(options.state_dir)
        bs = BuildState(state_dir)
        stamped = sorted(m for m in set(members) if bs.set_build_mode(m, _bolt.BUILD_MODE))
        bs.save()
        return stamped
    except Exception as e:  # noqa: BLE001 — the record is advisory; never fail the install
        _log.warn(f"[BOLT] could not record build_mode {_bolt.BUILD_MODE}: {e}")
        return []

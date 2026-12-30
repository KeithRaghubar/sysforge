#!/usr/bin/env python3
"""
Tests for sysforge.build_core — the shared build engine behind ``build`` and
``update``.

Focus areas:
  - prepare_deps: pre-installs missing repo makedeps and builds AUR/local deps,
    excluding the packages we are about to build ourselves.
  - build_and_install: invokes makepkg with -s/-i stripped (BATCH_STRIP_FLAGS)
    and force_batch so makepkg never resolves deps via pacman; snapshots built
    artifacts; bulk-installs; records failures.
  - target_from_pkgbuild: derives pkgbase/pkgnames (incl. split packages).
"""
import contextlib
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sysforge import build_core
from sysforge.build_core import BuildTarget
from sysforge.primitives import progress_hooks
from sysforge.primitives.aur_resolve import ResolvedDep
from sysforge.primitives.pacman import BATCH_STRIP_FLAGS


def _touch_future(path: Path) -> None:
    """Create an artifact whose mtime is safely after the loop's build_start,
    so the ``snapshot_pkg_dir`` mtime filter keeps it (no wall-clock race)."""
    path.touch()
    future = time.time() + 100
    os.utime(path, (future, future))


def _make_target(tmp_path, pkgbase="foo", pkgnames=None):
    pkgdir = tmp_path / pkgbase
    pkgdir.mkdir(exist_ok=True)
    (pkgdir / "PKGBUILD").write_text(f"pkgname={pkgbase}\n")
    return BuildTarget(
        pkgbase=pkgbase,
        pkgnames=pkgnames or [pkgbase],
        pkgbuild_path=pkgdir / "PKGBUILD",
    )


# ---------------------------------------------------------------------------
# resolve_cleanbuild_flags — the build-flag seam (F24)
# ---------------------------------------------------------------------------

def test_cleanbuild_default_adds_C_and_keeps_strip():
    batch, strip = build_core.resolve_cleanbuild_flags(
        no_cleanbuild=False, extra_flags=None, pgo_mode=None)
    assert batch == ["-C"]
    assert strip == BATCH_STRIP_FLAGS


def test_cleanbuild_opt_out_drops_C_and_strips_it():
    batch, strip = build_core.resolve_cleanbuild_flags(
        no_cleanbuild=True, extra_flags=["-f"], pgo_mode=None)
    assert batch == ["-f"]  # no -C when opted out
    assert "-C" in strip and "--cleanbuild" in strip


def test_pgo_record_forces_clean_build_even_when_opted_out():
    # PGO must never reuse stale objects from a differently-instrumented run,
    # so --pgo overrides --no-cleanbuild: both -C and -c are forced and never
    # stripped.
    batch, strip = build_core.resolve_cleanbuild_flags(
        no_cleanbuild=True, extra_flags=["-f"], pgo_mode="record")
    assert batch[:2] == ["-C", "-c"]
    assert "-f" in batch
    assert strip == BATCH_STRIP_FLAGS
    assert "-C" not in strip and "-c" not in strip


def test_pgo_use_forces_clean_build():
    batch, strip = build_core.resolve_cleanbuild_flags(
        no_cleanbuild=False, extra_flags=None, pgo_mode="use")
    assert batch == ["-C", "-c"]
    assert strip == BATCH_STRIP_FLAGS


# ---------------------------------------------------------------------------
# target_from_pkgbuild
# ---------------------------------------------------------------------------

def test_target_from_pkgbuild_single(tmp_path):
    pkgdir = tmp_path / "htop"
    pkgdir.mkdir()
    (pkgdir / "PKGBUILD").write_text("pkgname=htop\npkgver=3.4.1\n")
    t = build_core.target_from_pkgbuild(pkgdir / "PKGBUILD")
    assert t.pkgbase == "htop"
    assert t.pkgnames == ["htop"]


def test_target_from_pkgbuild_split(tmp_path):
    pkgdir = tmp_path / "pipewire-full-git"
    pkgdir.mkdir()
    (pkgdir / "PKGBUILD").write_text(
        "pkgbase=pipewire-full-git\n"
        "pkgname=('pipewire-full-git' 'libpipewire-full-git')\n"
    )
    t = build_core.target_from_pkgbuild(pkgdir / "PKGBUILD")
    assert t.pkgbase == "pipewire-full-git"
    assert set(t.pkgnames) == {"pipewire-full-git", "libpipewire-full-git"}


# ---------------------------------------------------------------------------
# prepare_deps
# ---------------------------------------------------------------------------

def test_prepare_deps_preinstalls_makedeps_and_builds_aur(tmp_path):
    target = _make_target(tmp_path, "proton-cachyos")
    aur_deps = [
        ResolvedDep(name="proton-cachyos", source="aur"),  # excluded (self)
        ResolvedDep(name="python-ufonormalizer", source="aur"),
    ]
    with (
        patch("sysforge.build_core.collect_builddeps",
              return_value=["lib32-foo", "python-ufonormalizer"]),
        patch("sysforge.build_core.filter_missing_deps",
              return_value=["lib32-foo", "python-ufonormalizer"]),
        # Only lib32-foo is in a sync repo; python-ufonormalizer is AUR-only.
        patch("sysforge.build_core.repo_packages", return_value={"lib32-foo"}),
        patch("sysforge.build_core.batch_install_makedeps") as mk_install,
        patch("sysforge.primitives.aur_resolve.resolve_aur_deps_batch",
              return_value=aur_deps),
        patch("sysforge.build.aur_deps.build_resolved_deps") as build_aur,
    ):
        build_core.prepare_deps(
            [target.pkgbuild_path], {},
            building_names={"proton-cachyos"},
        )

    # The AUR-only makedep must NOT reach pacman -S — only the repo subset does.
    mk_install.assert_called_once_with(["lib32-foo"])
    build_aur.assert_called_once()
    # The package we are building is excluded; the AUR-only dep is built.
    passed = build_aur.call_args.args[0]
    assert [d.name for d in passed] == ["python-ufonormalizer"]


def test_prepare_deps_threads_interactive_to_aur_dep_build(tmp_path):
    """``--interactive`` must reach AUR *dependency* builds, not just the main
    target. A package like ``gamescope-nvidia`` that pulls AUR deps otherwise
    appears non-interactive even when the user asked for interactive output."""
    target = _make_target(tmp_path, "gamescope-nvidia")
    aur_deps = [ResolvedDep(name="some-aur-lib", source="aur")]
    with (
        patch("sysforge.build_core.collect_builddeps", return_value=["some-aur-lib"]),
        patch("sysforge.build_core.filter_missing_deps", return_value=["some-aur-lib"]),
        patch("sysforge.build_core.repo_packages", return_value=set()),
        patch("sysforge.build_core.batch_install_makedeps"),
        patch("sysforge.primitives.aur_resolve.resolve_aur_deps_batch",
              return_value=aur_deps),
        patch("sysforge.build.aur_deps.build_resolved_deps") as build_aur,
    ):
        build_core.prepare_deps(
            [target.pkgbuild_path], {},
            building_names={"gamescope-nvidia"},
            interactive=True,
        )
    assert build_aur.call_args.kwargs.get("interactive") is True


def test_prepare_deps_says_the_aur_is_unreachable(tmp_path, quiet_at_default, capsys):
    """Shown without -v: makepkg's "missing dependencies" gives no cause (4.2.0-B27)."""
    target = _make_target(tmp_path, "app")
    dep = ResolvedDep(name="some-aur-lib", source="unknown",
                      aur_error="the AUR could not be reached: no route")
    with (
        patch("sysforge.build_core.install_missing_repo_deps"),
        patch("sysforge.primitives.aur_resolve.resolve_aur_deps_batch", return_value=[dep]),
        patch("sysforge.build.aur_deps.build_resolved_deps", return_value=[]),
    ):
        build_core.prepare_deps([target.pkgbuild_path], {}, building_names={"app"})
    assert ("dependency some-aur-lib is not in the repos, and the AUR could not be "
            "reached: no route") in capsys.readouterr().err


def test_prepare_deps_defaults_dep_build_noninteractive(tmp_path):
    """Default (no ``--interactive``) keeps AUR dep builds non-interactive."""
    target = _make_target(tmp_path, "gamescope-nvidia")
    aur_deps = [ResolvedDep(name="some-aur-lib", source="aur")]
    with (
        patch("sysforge.build_core.collect_builddeps", return_value=["some-aur-lib"]),
        patch("sysforge.build_core.filter_missing_deps", return_value=["some-aur-lib"]),
        patch("sysforge.build_core.repo_packages", return_value=set()),
        patch("sysforge.build_core.batch_install_makedeps"),
        patch("sysforge.primitives.aur_resolve.resolve_aur_deps_batch",
              return_value=aur_deps),
        patch("sysforge.build.aur_deps.build_resolved_deps") as build_aur,
    ):
        build_core.prepare_deps(
            [target.pkgbuild_path], {},
            building_names={"gamescope-nvidia"},
        )
    assert build_aur.call_args.kwargs.get("interactive") is False


def test_build_resolved_deps_threads_interactive_into_build_options(tmp_path):
    """``build_resolved_deps(interactive=True)`` must set ``interactive`` on the
    per-dep BuildOptions handed to makepkg_wrapper.run."""
    from sysforge.build import aur_deps as aur_deps_mod

    dep_dir = tmp_path / "some-aur-lib"
    dep_dir.mkdir()
    (dep_dir / "PKGBUILD").write_text("pkgname=some-aur-lib\n")
    deps = [ResolvedDep(
        name="some-aur-lib", source="aur",
        pkgbuild_path=dep_dir / "PKGBUILD",
        required_by=["gamescope-nvidia"],
    )]
    seen = {}

    def fake_run(pkgbuild_path, options=None):
        seen["options"] = options

    installs = []
    with patch("sysforge.build.makepkg_wrapper.run", side_effect=fake_run), \
         patch("sysforge.build.makepkg_wrapper.install_built_packages",
               side_effect=lambda d, **k: installs.append((d, k))):
        aur_deps_mod.build_resolved_deps(deps, interactive=True)
    assert seen["options"].interactive is True
    # 3.4.0-F1: makepkg never installs; sysforge does, honouring interactive.
    assert "-i" not in (seen["options"].extra_flags or [])
    assert installs == [(dep_dir, {"noconfirm": False})]


def test_build_resolved_deps_installs_an_already_built_dependency(tmp_path):
    """A dependency PKGDEST already holds is installed, not left missing."""
    from sysforge.build import aur_deps as aur_deps_mod
    from sysforge.build.makepkg_wrapper import AlreadyBuilt
    dep_dir = tmp_path / "lib"
    dep_dir.mkdir()
    (dep_dir / "PKGBUILD").write_text("pkgname=lib\n")
    deps = [ResolvedDep(name="lib", source="aur", pkgbuild_path=dep_dir / "PKGBUILD",
                            required_by=["app"])]
    installs = []

    def already(pb, options=None):
        raise AlreadyBuilt(pb)

    with patch("sysforge.build.makepkg_wrapper.run", side_effect=already), \
         patch("sysforge.build.makepkg_wrapper.install_built_packages",
               side_effect=lambda d, **k: installs.append(d)):
        assert aur_deps_mod.build_resolved_deps(deps) == ["lib"]
    assert installs == [dep_dir]


def test_build_resolved_deps_builds_split_members_once(tmp_path):
    """3.5.0-B85: two members of one pkgbase share a PKGBUILD."""
    from sysforge.build import aur_deps as aur_deps_mod
    dep_dir = tmp_path / "foo-git"
    dep_dir.mkdir()
    (dep_dir / "PKGBUILD").write_text("pkgbase=foo-git\n")
    deps = [ResolvedDep(name=n, source="aur", pkgbuild_path=dep_dir / "PKGBUILD",
                            required_by=["app"]) for n in ("foo-git", "foo-libs-git")]
    builds, installs = [], []
    with patch("sysforge.build.makepkg_wrapper.run",
               side_effect=lambda pb, options=None: builds.append(pb)), \
         patch("sysforge.build.makepkg_wrapper.install_built_packages",
               side_effect=lambda d, **k: installs.append(d)):
        assert aur_deps_mod.build_resolved_deps(deps) == ["foo-git", "foo-libs-git"]
    assert len(builds) == 1 and installs == [dep_dir]


def test_build_resolved_deps_reports_a_running_tally(tmp_path):
    """4.0.0-F2: the `AUR dep` tracker shows the tally too, one count per
    PKGBUILD (a split pkgbase is one step), reported as each one installs."""
    from sysforge.build import aur_deps as aur_deps_mod
    from sysforge.ui import progress as ui_progress
    deps = []
    for name in ("liba", "libb"):
        d = tmp_path / name
        d.mkdir()
        (d / "PKGBUILD").write_text(f"pkgname={name}\n")
        deps.append(ResolvedDep(name=name, source="aur", pkgbuild_path=d / "PKGBUILD",
                                    required_by=["app"]))
    events = []

    class SpyTick:
        def __call__(self, label):
            events.append(("tick", label))

        def note(self, text):
            pass

        def resume(self):
            pass

        def tally(self, ok, failed):
            events.append(("tally", ok, failed))

    @contextlib.contextmanager
    def spy_tracker(total, prefix, expected=None):
        yield SpyTick()

    with patch.object(ui_progress, "tracker", spy_tracker), \
         patch("sysforge.build.makepkg_wrapper.run"), \
         patch("sysforge.build.makepkg_wrapper.install_built_packages"):
        aur_deps_mod.build_resolved_deps(deps)
    assert events == [("tick", "liba"), ("tally", 1, 0),
                      ("tick", "libb"), ("tally", 2, 0)]


def test_prepare_deps_excludes_aur_makedeps_from_pacman(tmp_path):
    """Regression for the proton-cachyos exit-8 failure: AUR-only makedeps must
    never be passed to ``pacman -S`` — mixing them in makes pacman abort the
    whole transaction with "target not found", installing none of the repo
    makedeps either. Only sync-repo packages reach batch_install_makedeps."""
    target = _make_target(tmp_path, "proton-cachyos")
    # As seen in the real failure: 4 repo makedeps + 2 AUR makedeps.
    missing = [
        "afdko", "fontforge", "mingw-w64-tools",
        "python-pefile", "python-setuptools-scm", "xorg-util-macros",
    ]
    repo_subset = {
        "fontforge", "python-pefile", "python-setuptools-scm", "xorg-util-macros",
    }
    with (
        patch("sysforge.build_core.collect_builddeps", return_value=missing),
        patch("sysforge.build_core.filter_missing_deps", return_value=missing),
        patch("sysforge.build_core.repo_packages", return_value=repo_subset),
        patch("sysforge.build_core.batch_install_makedeps") as mk_install,
        patch("sysforge.primitives.aur_resolve.resolve_aur_deps_batch",
              return_value=[]),
        patch("sysforge.build.aur_deps.build_resolved_deps"),
    ):
        build_core.prepare_deps([target.pkgbuild_path], {})

    mk_install.assert_called_once_with(sorted(repo_subset))
    # No AUR name leaked into the pacman -S transaction.
    passed = mk_install.call_args.args[0]
    assert "afdko" not in passed and "mingw-w64-tools" not in passed


def test_prepare_deps_preinstalls_repo_runtime_depends(tmp_path):
    """Regression for the pyside6/proton-cachyos failure: the repo arm must
    pre-install repo *runtime* depends, not only makedepends. The per-package
    makepkg call runs with -s stripped, and makepkg checks runtime ``depends``
    before building (exit 8 if missing), so a repo runtime dep like ``pyside6``
    must reach ``pacman -S``. collect_builddeps returns depends+makedepends+
    checkdepends; an AUR runtime dep must still be left to the AUR arm."""
    target = _make_target(tmp_path, "proton-cachyos")
    # A repo runtime dep (pyside6) + a repo makedep (cmake) + an AUR runtime dep.
    build_deps = ["pyside6", "cmake", "python-ufonormalizer"]
    with (
        patch("sysforge.build_core.collect_builddeps", return_value=build_deps),
        patch("sysforge.build_core.filter_missing_deps", return_value=build_deps),
        # pyside6 + cmake are in sync repos; python-ufonormalizer is AUR-only.
        patch("sysforge.build_core.repo_packages",
              return_value={"pyside6", "cmake"}),
        patch("sysforge.build_core.batch_install_makedeps") as mk_install,
        patch("sysforge.primitives.aur_resolve.resolve_aur_deps_batch",
              return_value=[]),
        patch("sysforge.build.aur_deps.build_resolved_deps"),
    ):
        build_core.prepare_deps([target.pkgbuild_path], {})

    # The repo runtime dep is pre-installed alongside the repo makedep; the
    # AUR-only dep is not in the pacman -S transaction.
    mk_install.assert_called_once_with(["cmake", "pyside6"])
    passed = mk_install.call_args.args[0]
    assert "python-ufonormalizer" not in passed


def test_prepare_deps_makedep_failure_is_nonfatal(tmp_path):
    """A failed makedep pre-install warns and still resolves AUR deps —
    it must not abort the batch."""
    target = _make_target(tmp_path)
    with (
        patch("sysforge.build_core.collect_builddeps", return_value=["x"]),
        patch("sysforge.build_core.filter_missing_deps", return_value=["x"]),
        patch("sysforge.build_core.repo_packages", return_value={"x"}),
        patch("sysforge.build_core.batch_install_makedeps",
              side_effect=RuntimeError("boom")),
        patch("sysforge.primitives.aur_resolve.resolve_aur_deps_batch",
              return_value=[]) as resolve,
        patch("sysforge.build.aur_deps.build_resolved_deps"),
    ):
        build_core.prepare_deps([target.pkgbuild_path], {})
    resolve.assert_called_once()  # reached despite the makedep failure


def test_prepare_deps_noop_on_empty():
    with patch("sysforge.build_core.collect_builddeps") as cm:
        assert build_core.prepare_deps([], {}) is True
    cm.assert_not_called()


# ---------------------------------------------------------------------------
# prepare_deps — dependency review gate
# ---------------------------------------------------------------------------

def _dep_gate_patches(aur_deps):
    """Patch stack for the dep-gate tests: no repo deps, canned AUR deps."""
    return [
        patch("sysforge.build_core.collect_builddeps", return_value=[]),
        patch("sysforge.build_core.filter_missing_deps", return_value=[]),
        patch("sysforge.primitives.aur_resolve.resolve_aur_deps_batch",
              return_value=aur_deps),
    ]


def test_prepare_deps_review_abort_returns_false(tmp_path):
    """A dep-gate abort stops before any dep build and reports False."""
    target = _make_target(tmp_path)
    dep = ResolvedDep(
        name="libdep", source="aur",
        pkgbuild_path=tmp_path / "libdep" / "PKGBUILD",
    )
    with contextlib.ExitStack() as stack:
        for p in _dep_gate_patches([dep]):
            stack.enter_context(p)
        build_aur = stack.enter_context(
            patch("sysforge.build.aur_deps.build_resolved_deps"))
        rd = stack.enter_context(
            patch("sysforge.build_core.review_deps",
                  return_value=build_core.DECISION_ABORT))
        proceed = build_core.prepare_deps(
            [target.pkgbuild_path], {},
            state_dir=tmp_path / "state", review="prompt",
        )
    assert proceed is False
    rd.assert_called_once()
    build_aur.assert_not_called()


def test_prepare_deps_review_accept_builds_deps(tmp_path):
    """Accept (or clean) proceeds to build_resolved_deps; the gate sees the
    recorded reviewed_commit and the prompt-mode interactive flag."""
    from sysforge.primitives.build_state import BuildState
    state_dir = tmp_path / "state"
    bs = BuildState(state_dir)
    bs.record(pkgname="libdep", pkgver="1", pkgrel="1", epoch="0",
              pkgbase="libdep", pkgbuild_dir=tmp_path / "libdep",
              build_mode="source_built", reviewed_commit="dep123")
    bs.save()
    target = _make_target(tmp_path)
    dep = ResolvedDep(
        name="libdep", source="aur",
        pkgbuild_path=tmp_path / "libdep" / "PKGBUILD",
    )
    with contextlib.ExitStack() as stack:
        for p in _dep_gate_patches([dep]):
            stack.enter_context(p)
        build_aur = stack.enter_context(
            patch("sysforge.build.aur_deps.build_resolved_deps"))
        rd = stack.enter_context(
            patch("sysforge.build_core.review_deps", return_value="accept"))
        proceed = build_core.prepare_deps(
            [target.pkgbuild_path], {},
            state_dir=state_dir, review="prompt",
        )
    assert proceed is True
    build_aur.assert_called_once()
    (entries,), kwargs = rd.call_args
    assert entries == [("libdep", tmp_path / "libdep", "dep123")]
    assert kwargs["mode"] == "prompt" and kwargs["trusted"] is False


def test_prepare_deps_review_accept_saves_each_dep_head(tmp_path):
    """3.5.0-B8: a batched accept saves every reviewed dep's HEAD before any
    dep builds, keyed by its clone's pkgbase; a refusal saves none."""
    from sysforge.primitives.build_state import BuildState
    state_dir = tmp_path / "state"
    target = _make_target(tmp_path)
    deps = [ResolvedDep(name=n, source="aur",
                            pkgbuild_path=tmp_path / b / "PKGBUILD")
            for n, b in (("libdep", "libdep"), ("lib32-libx", "libx"))]

    def _gate(decision):
        with contextlib.ExitStack() as stack:
            for p in _dep_gate_patches(deps):
                stack.enter_context(p)
            stack.enter_context(
                patch("sysforge.build.aur_deps.build_resolved_deps", return_value=[]))
            stack.enter_context(
                patch("sysforge.build_core.review_deps", return_value=decision))
            stack.enter_context(patch("sysforge.build_core.head_commit",
                                      side_effect=lambda d: f"head-{Path(d).name}"))
            build_core.prepare_deps([target.pkgbuild_path], {},
                                    state_dir=state_dir, review="prompt",
                                    refused_out={})
        return BuildState(state_dir)

    bs = _gate(build_core.DECISION_REFUSED)
    assert bs.reviewed_commit("libdep") is None
    bs = _gate("accept")
    assert bs.reviewed_commit("libdep") == "head-libdep"
    assert bs.reviewed_commit("libx") == "head-libx"


def test_prepare_deps_review_reads_reviewed_namespace(tmp_path):
    from sysforge.primitives.build_state import BuildState
    state_dir = tmp_path / "state"
    bs = BuildState(state_dir)
    bs.set_reviewed("libx", "accepted")
    bs.save()
    target = _make_target(tmp_path)
    dep = ResolvedDep(name="lib32-libx", source="aur",
                          pkgbuild_path=tmp_path / "libx" / "PKGBUILD")
    with contextlib.ExitStack() as stack:
        for p in _dep_gate_patches([dep]):
            stack.enter_context(p)
        stack.enter_context(patch("sysforge.build.aur_deps.build_resolved_deps"))
        rd = stack.enter_context(
            patch("sysforge.build_core.review_deps", return_value="clean"))
        build_core.prepare_deps([target.pkgbuild_path], {},
                                state_dir=state_dir, review="prompt")
    (entries,), _ = rd.call_args
    assert entries == [("lib32-libx", tmp_path / "libx", "accepted")]


def test_prepare_deps_refusal_refuses_every_dependent(tmp_path):
    """Two targets share a changed AUR dep; a third needs nothing changed.
    The sharers are refused, the third's deps still build."""
    target = _make_target(tmp_path)
    shared = ResolvedDep(name="libdep", source="aur", required_by=["a", "b"],
                             pkgbuild_path=tmp_path / "libdep" / "PKGBUILD")
    inner = ResolvedDep(name="libinner", source="aur", required_by=["libdep"],
                            pkgbuild_path=tmp_path / "libinner" / "PKGBUILD")
    other = ResolvedDep(name="libother", source="aur", required_by=["c"],
                            pkgbuild_path=tmp_path / "libother" / "PKGBUILD")

    def _refuse(rows, *, mode, trusted=False, changed_out=None):
        changed_out.append("libinner")
        return build_core.DECISION_REFUSED

    refused: dict[str, str] = {}
    with contextlib.ExitStack() as stack:
        for p in _dep_gate_patches([inner, shared, other]):
            stack.enter_context(p)
        build_aur = stack.enter_context(
            patch("sysforge.build.aur_deps.build_resolved_deps", return_value=[]))
        stack.enter_context(patch("sysforge.build_core.review_deps", side_effect=_refuse))
        proceed = build_core.prepare_deps(
            [target.pkgbuild_path], {}, state_dir=tmp_path / "state",
            review="prompt", refused_out=refused,
        )
    assert proceed is True
    assert set(refused) == {"libinner", "libdep", "a", "b"}
    assert refused["a"] == "needs libinner, whose source changed"
    (built,), _ = build_aur.call_args
    assert [d.name for d in built] == ["libother"]


def _aur_dep(tmp_path, name, *required_by):
    d = tmp_path / "deps" / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "PKGBUILD").write_text(f"pkgname={name}\n")
    return ResolvedDep(name=name, source="aur", required_by=list(required_by),
                           pkgbuild_path=d / "PKGBUILD")


def _failing_dep_run(bad, built):
    def run(pkgbuild_path, options=None):
        name = Path(pkgbuild_path).parent.name
        if name == bad:
            raise RuntimeError("[build_failed] makepkg exited 4")
        built.append(name)
    return run


def test_build_resolved_deps_failure_names_what_was_built(tmp_path):
    """4.0.1-B13: the caller needs the failed dep and the ones already in."""
    from sysforge.build import aur_deps as aur_deps_mod
    deps = [_aur_dep(tmp_path, n, "app") for n in ("liba", "libb", "libc")]
    with patch("sysforge.build.makepkg_wrapper.run",
               side_effect=_failing_dep_run("libb", [])), \
         patch("sysforge.build.makepkg_wrapper.install_built_packages"), \
         pytest.raises(aur_deps_mod.DepBuildError) as ei:
        aur_deps_mod.build_resolved_deps(deps)
    assert ei.value.built == ["liba"]
    assert ei.value.failed == ["libb"]
    assert ei.value.unreached == ["libc"]
    assert "makepkg exited 4" in str(ei.value)


def test_build_resolved_deps_install_failure_is_a_dep_failure(tmp_path):
    from sysforge.build import aur_deps as aur_deps_mod
    with patch("sysforge.build.makepkg_wrapper.run"), \
         patch("sysforge.build.makepkg_wrapper.install_built_packages",
               side_effect=RuntimeError("pacman -U failed")), \
         pytest.raises(aur_deps_mod.DepBuildError) as ei:
        aur_deps_mod.build_resolved_deps([_aur_dep(tmp_path, "liba", "app")])
    assert ei.value.failed == ["liba"] and ei.value.built == []


def test_prepare_deps_failed_dep_fails_every_dependent(tmp_path):
    """The failed dep's requirers and those of deps never reached are named;
    a target above a *missing batch member* is too; the rest is not."""
    target = _make_target(tmp_path)
    deps = [
        _aur_dep(tmp_path, "libok", "fine"),
        _aur_dep(tmp_path, "libbad", "member"),
        _aur_dep(tmp_path, "member", "above"),     # itself a target, not installed
        _aur_dep(tmp_path, "liblate", "late"),
    ]
    failed, installed, built = {}, [], []
    with contextlib.ExitStack() as stack:
        for p in _dep_gate_patches(deps):
            stack.enter_context(p)
        stack.enter_context(patch("sysforge.build.makepkg_wrapper.run",
                                  side_effect=_failing_dep_run("libbad", built)))
        stack.enter_context(patch("sysforge.build.makepkg_wrapper.install_built_packages"))
        proceed = build_core.prepare_deps(
            [target.pkgbuild_path], {}, building_names={"fine", "member", "above", "late"},
            installed_deps_out=installed, dep_failed_out=failed,
        )
    assert proceed is True
    assert built == ["libok"] and installed == ["libok"]
    assert "fine" not in failed and "libok" not in failed
    assert failed["member"] == failed["above"] == "needs libbad, which failed to build"
    assert failed["late"] == "needs liblate, not built because libbad failed to build"


def test_failed_dep_skips_its_target_and_builds_the_rest(tmp_path):
    """4.0.1-B13: lib32-imlib2 was built an hour after its dependency failed."""
    from sysforge.primitives.build_state import BuildState
    needs, free = _make_target(tmp_path, "needs"), _make_target(tmp_path, "free")
    runs = []

    def fake_deps(*a, dep_failed_out=None, **k):
        dep_failed_out.update({"libbad": "x", "needs": "needs libbad, which failed to build"})
        return True

    with contextlib.ExitStack() as stack:
        for p in _patch_build_env(
                run_side_effect=lambda pb, options=None: runs.append(
                    (pb, options.init_session)),
                snapshot_return=frozenset(), install_capture=lambda *a, **k: True):
            stack.enter_context(p)
        stack.enter_context(patch("sysforge.build_core.prepare_deps", side_effect=fake_deps))
        outcome = build_core.build_and_install(
            [needs, free], config={}, sync_source=False, state_dir=tmp_path / "state")
    assert runs == [(free.pkgbuild_path, True)]
    assert outcome.built_pkgs == ["free"]
    assert outcome.failed_pkgs == ["needs"]
    assert outcome.dep_failed == {"needs": "needs libbad, which failed to build"}
    rec = BuildState(tmp_path / "state").all_failures()
    assert rec["needs"]["error"] == "needs libbad, which failed to build"
    assert "kind" not in rec["needs"]


def test_failed_dep_of_the_only_target_builds_nothing(tmp_path):
    needs = _make_target(tmp_path, "needs")
    runs = []

    def fake_deps(*a, dep_failed_out=None, **k):
        dep_failed_out["needs"] = "needs libbad, which failed to build"
        return True

    with contextlib.ExitStack() as stack:
        for p in _patch_build_env(
                run_side_effect=lambda pb, options=None: runs.append(pb),
                snapshot_return=frozenset(), install_capture=lambda *a, **k: True):
            stack.enter_context(p)
        stack.enter_context(patch("sysforge.build_core.prepare_deps", side_effect=fake_deps))
        outcome = build_core.build_and_install(
            [needs], config={}, sync_source=False, state_dir=tmp_path / "state")
    assert runs == [] and outcome.failed_pkgs == ["needs"]


def test_prepare_deps_review_off_never_consults_gate(tmp_path):
    target = _make_target(tmp_path)
    dep = ResolvedDep(
        name="libdep", source="aur",
        pkgbuild_path=tmp_path / "libdep" / "PKGBUILD",
    )
    with contextlib.ExitStack() as stack:
        for p in _dep_gate_patches([dep]):
            stack.enter_context(p)
        stack.enter_context(
            patch("sysforge.build.aur_deps.build_resolved_deps"))
        rd = stack.enter_context(patch("sysforge.build_core.review_deps"))
        proceed = build_core.prepare_deps(
            [target.pkgbuild_path], {},
            state_dir=tmp_path / "state",  # review defaults to "off"
        )
    assert proceed is True
    rd.assert_not_called()


def test_build_outcome_has_installed_deps_field():
    o = build_core.BuildOutcome()
    assert o.installed_deps == []


def test_prepare_deps_records_installed_repo_deps(tmp_path):
    """prepare_deps appends repo makedeps it installs onto the collector."""
    target = _make_target(tmp_path)
    with (
        patch("sysforge.build_core.collect_builddeps", return_value=["libfoo"]),
        patch("sysforge.build_core.filter_missing_deps", return_value=["libfoo"]),
        patch("sysforge.build_core.repo_packages", return_value={"libfoo"}),
        patch("sysforge.build_core.batch_install_makedeps"),
        patch("sysforge.primitives.aur_resolve.resolve_aur_deps_batch",
              return_value=[]),
    ):
        collector: list[str] = []
        ok = build_core.prepare_deps(
            [target.pkgbuild_path], config={}, installed_deps_out=collector,
        )
    assert ok is True
    assert "libfoo" in collector


def test_prepare_deps_records_installed_aur_deps(tmp_path):
    """AUR arm records only the names build_resolved_deps actually built."""
    target = _make_target(tmp_path)
    aur_deps = [ResolvedDep(
        name="libaurdep", source="aur",
        pkgbuild_path=tmp_path / "libaurdep" / "PKGBUILD",
    )]
    with (
        patch("sysforge.build_core.collect_builddeps", return_value=[]),
        patch("sysforge.build_core.filter_missing_deps", return_value=[]),
        patch("sysforge.build_core.repo_packages", return_value=set()),
        patch("sysforge.build_core.batch_install_makedeps"),
        patch("sysforge.primitives.aur_resolve.resolve_aur_deps_batch",
              return_value=aur_deps),
        patch("sysforge.build.aur_deps.build_resolved_deps",
              return_value=["libaurdep"]),
    ):
        collector: list[str] = []
        ok = build_core.prepare_deps(
            [target.pkgbuild_path], config={}, installed_deps_out=collector,
        )
    assert ok is True
    assert collector == ["libaurdep"]


def test_build_and_install_dep_review_abort_propagates(tmp_path):
    """A False from prepare_deps surfaces as outcome.aborted with nothing
    built or installed — same clean-return contract as the target gate."""
    target = _make_target(tmp_path)
    with contextlib.ExitStack() as stack:
        for p in _patch_build_env(
            run_side_effect=lambda *a, **k: None,
            snapshot_return=[],
            install_capture=lambda files: True,
        ):
            stack.enter_context(p)
        stack.enter_context(
            patch("sysforge.build_core.prepare_deps", return_value=False))
        outcome = build_core.build_and_install(
            [target], config={}, sync_source=False,
            review="accept", state_dir=tmp_path / "state",
        )
    assert outcome.aborted
    assert outcome.built_pkgs == [] and outcome.built_pkg_files == []


# ---------------------------------------------------------------------------
# build_and_install
# ---------------------------------------------------------------------------

def _patch_build_env(*, run_side_effect, snapshot_return, install_capture):
    """Common patch stack for build_and_install. Returns a context manager
    list to splat into ``with``."""
    return [
        patch("sysforge.build_core.prepare_deps"),
        patch("sysforge.build.makepkg_wrapper.run", side_effect=run_side_effect),
        patch("sysforge.build_core.snapshot_pkg_dir", return_value=snapshot_return),
        patch("sysforge.build_core.get_all_installed_packages", return_value={}),
        patch("sysforge.build_core.filter_pkgs_to_installed",
              side_effect=lambda files, inst: (list(files), [])),
        patch("sysforge.build_core.batch_install_pkgs", side_effect=install_capture),
        # Isolate from the host's makepkg.conf — a real PKGDEST would
        # redirect every search_dir away from the tmp_path PKGBUILD dirs.
        patch("sysforge.build_core.get_pkgdest", return_value=None),
        patch("sysforge.primitives.cache_probe.reset_session"),
        patch("sysforge.primitives.cache_probe.emit_session_report"),
        # Reads the host's local DB and /usr/lib; exercised by its own tests.
        patch("sysforge.build_core._post_install_libllvm_check", return_value=[]),
    ]


def test_build_and_install_empty_targets_skips_snapshot(monkeypatch):
    """Empty target list hits the early return before any wiring — the
    pre-build snapshot must never be invoked."""
    from sysforge.primitives import snapshot
    seen = {"snap": 0}
    monkeypatch.setattr(snapshot, "reset_guard", lambda: None)
    monkeypatch.setattr(
        snapshot, "ensure_pre_build_snapshot",
        lambda *a, **k: seen.__setitem__("snap", seen["snap"] + 1),
    )
    build_core.build_and_install([], config={"build": {}}, sync_source=False)
    assert seen["snap"] == 0


@pytest.mark.parametrize("show", [True, False])
def test_build_and_install_invokes_snapshot_and_estimate(tmp_path, monkeypatch, show):
    """A non-empty target list must trigger exactly one pre-build snapshot
    call and emit the estimate line via ``_log.ui``, unless the caller's own
    list gave the times (4.2.0-F8)."""
    from sysforge.primitives import snapshot, build_estimate

    target = _make_target(tmp_path)
    artifact = target.pkgbuild_path.parent / "foo-1-1-x86_64.pkg.tar.zst"

    seen = {"snap": 0}
    monkeypatch.setattr(snapshot, "reset_guard", lambda: None)
    monkeypatch.setattr(
        snapshot, "ensure_pre_build_snapshot",
        lambda *a, **k: seen.__setitem__("snap", seen["snap"] + 1),
    )
    monkeypatch.setattr(
        build_estimate, "per_target_seconds", lambda targets, bs: [60]
    )
    monkeypatch.setattr(
        build_estimate, "format_estimate_vs_actual",
        lambda est, actual: f"est {est} actual {actual}",
    )

    ui_lines = []
    with contextlib.ExitStack() as stack:
        for p in _patch_build_env(
            run_side_effect=lambda *a, **k: _touch_future(artifact),
            snapshot_return=frozenset({artifact}),
            install_capture=lambda paths, **_kw: True,
        ):
            stack.enter_context(p)
        stack.enter_context(patch("sysforge.log.ui",
                                   side_effect=lambda tag, msg: ui_lines.append(msg)))
        outcome = build_core.build_and_install(
            [target], config={"build": {}}, sync_source=False,
            review="off", state_dir=tmp_path / "state", show_estimate=show,
        )

    assert seen["snap"] == 1
    assert outcome.built_pkgs == ["foo"]
    assert any("Estimated build time: ~1m" in line for line in ui_lines) is show
    assert any("est 60 actual" in line for line in ui_lines)


def test_build_and_install_strips_syncdeps_and_install_flags(tmp_path):
    """The whole point: makepkg runs with -s/--syncdeps/-i stripped and
    force_batch on, so makepkg never resolves deps via pacman itself."""
    target = _make_target(tmp_path)
    artifact = target.pkgbuild_path.parent / "foo-1-1-x86_64.pkg.tar.zst"
    seen = {}

    def fake_run(pkgbuild_path, options=None):
        seen["options"] = options
        _touch_future(artifact)

    installs = []
    with _ctx(_patch_build_env(
        run_side_effect=fake_run,
        snapshot_return=frozenset({artifact}),
        install_capture=lambda paths, **_kw: installs.append(list(paths)) or True,
    )):
        outcome = build_core.build_and_install(
            [target], config={}, sync_source=True,
        )

    opts = seen["options"]
    assert opts.strip_flags == BATCH_STRIP_FLAGS
    assert "-s" in opts.strip_flags and "-i" in opts.strip_flags
    assert opts.force_batch is True       # non-interactive
    assert opts.update is True            # sync_source threaded through
    assert outcome.built_pkgs == ["foo"]
    assert installs == [[artifact]]       # bulk install of the built artifact


def test_build_and_install_interactive_disables_force_batch(tmp_path):
    target = _make_target(tmp_path)
    artifact = target.pkgbuild_path.parent / "foo-1-1-x86_64.pkg.tar.zst"
    seen = {}

    def fake_run(pkgbuild_path, options=None):
        seen["options"] = options
        _touch_future(artifact)

    with _ctx(_patch_build_env(
        run_side_effect=fake_run,
        snapshot_return=frozenset({artifact}),
        install_capture=lambda paths, **_kw: True,
    )):
        build_core.build_and_install(
            [target], config={}, sync_source=False, interactive=True,
        )
    assert seen["options"].force_batch is False
    assert seen["options"].update is False


def test_build_and_install_records_failure(tmp_path):
    target = _make_target(tmp_path)

    def fake_run(pkgbuild_path, options=None):
        raise RuntimeError("compile blew up")

    recorded = {}
    with _ctx(_patch_build_env(
        run_side_effect=fake_run,
        snapshot_return=frozenset(),
        install_capture=lambda paths, **_kw: True,
    ) + [
        patch("sysforge.build_core._record_build_failure",
              side_effect=lambda sd, t, e: recorded.update(pkgbase=t.pkgbase)),
    ]):
        outcome = build_core.build_and_install(
            [target], config={}, sync_source=False,
        )
    assert outcome.failed_pkgs == ["foo"]
    assert outcome.built_pkgs == []
    assert recorded["pkgbase"] == "foo"


def test_build_and_install_pgo_skip(tmp_path):
    from sysforge.build.makepkg_wrapper import PGOBuildSkipped
    target = _make_target(tmp_path)

    def fake_run(pkgbuild_path, options=None):
        raise PGOBuildSkipped("no profdata")

    with _ctx(_patch_build_env(
        run_side_effect=fake_run,
        snapshot_return=frozenset(),
        install_capture=lambda paths, **_kw: True,
    )):
        outcome = build_core.build_and_install(
            [target], config={}, sync_source=False,
        )
    assert outcome.pgo_skipped_pkgs == ["foo"]
    assert outcome.failed_pkgs == []


def test_build_and_install_emits_cache_report_when_requested(tmp_path):
    target = _make_target(tmp_path)
    artifact = target.pkgbuild_path.parent / "foo-1-1-x86_64.pkg.tar.zst"

    def fake_run(pkgbuild_path, options=None):
        _touch_future(artifact)

    with (
        patch("sysforge.build_core.prepare_deps"),
        patch("sysforge.build.makepkg_wrapper.run", side_effect=fake_run),
        patch("sysforge.build_core.snapshot_pkg_dir", return_value=frozenset({artifact})),
        patch("sysforge.build_core.get_all_installed_packages", return_value={}),
        patch("sysforge.build_core.filter_pkgs_to_installed",
              side_effect=lambda files, inst: (list(files), [])),
        patch("sysforge.build_core.batch_install_pkgs", return_value=True),
        patch("sysforge.primitives.cache_probe.reset_session"),
        patch("sysforge.primitives.cache_probe.emit_session_report") as emit,
    ):
        build_core.build_and_install(
            [target], config={}, sync_source=False, cache_report=True,
        )
    emit.assert_called_once()


def test_build_and_install_empty_targets_is_noop():
    with patch("sysforge.build_core.prepare_deps") as pd:
        outcome = build_core.build_and_install([], config={}, sync_source=False)
    pd.assert_not_called()
    assert outcome.built_pkgs == []


def test_build_and_install_records_phase_timings(tmp_path):
    """The outcome carries dep-prep / per-package / install phase records."""
    target = _make_target(tmp_path)
    artifact = target.pkgbuild_path.parent / "foo-1-1-x86_64.pkg.tar.zst"

    def fake_run(pkgbuild_path, options=None):
        _touch_future(artifact)

    with _ctx(_patch_build_env(
        run_side_effect=fake_run,
        snapshot_return=frozenset({artifact}),
        install_capture=lambda paths, **_kw: True,
    )):
        outcome = build_core.build_and_install(
            [target], config={}, sync_source=False,
        )

    assert [r.name for r in outcome.phase_records] == [
        "dep prep", "build: foo", "install",
    ]
    assert all(r.duration_ms >= 0 for r in outcome.phase_records)


def test_build_and_install_lists_chroot_upkeep_apart_from_the_first_package(tmp_path):
    from sysforge.primitives import build_sandbox
    from sysforge.primitives.timing import PhaseRecord
    target = _make_target(tmp_path)
    artifact = target.pkgbuild_path.parent / "foo-1-1-x86_64.pkg.tar.zst"

    def fake_run(pkgbuild_path, options=None):
        build_sandbox._session.upkeep.append(
            PhaseRecord(build_sandbox.UPKEEP_PHASE, 0))
        _touch_future(artifact)

    with _ctx(_patch_build_env(
        run_side_effect=fake_run,
        snapshot_return=frozenset({artifact}),
        install_capture=lambda paths, **_kw: True,
    )):
        outcome = build_core.build_and_install(
            [target], config={}, sync_source=False,
        )
    assert [r.name for r in outcome.phase_records] == [
        "dep prep", build_sandbox.UPKEEP_PHASE, "build: foo", "install",
    ]


def test_build_and_install_accumulates_on_caller_timer(tmp_path):
    """A caller-supplied PhaseTimer (the update path) collects the records."""
    from sysforge.primitives.timing import PhaseRecord, PhaseTimer

    target = _make_target(tmp_path)
    artifact = target.pkgbuild_path.parent / "foo-1-1-x86_64.pkg.tar.zst"

    def fake_run(pkgbuild_path, options=None):
        _touch_future(artifact)

    timer = PhaseTimer(records=[PhaseRecord("source sync", 5)])
    with _ctx(_patch_build_env(
        run_side_effect=fake_run,
        snapshot_return=frozenset({artifact}),
        install_capture=lambda paths, **_kw: True,
    )):
        outcome = build_core.build_and_install(
            [target], config={}, sync_source=False, timer=timer,
        )

    assert [r.name for r in timer.records] == [
        "source sync", "dep prep", "build: foo", "install",
    ]
    # outcome aliases the same records list
    assert outcome.phase_records is timer.records


# ---------------------------------------------------------------------------
# Intra-batch dependency ordering + just-in-time install
# ---------------------------------------------------------------------------

def _write_target(tmp_path, pkgbase, body):
    """Target whose PKGBUILD has real depends/provides content — the ordering
    pass re-parses the file, so the text must carry the arrays."""
    pkgdir = tmp_path / pkgbase
    pkgdir.mkdir(exist_ok=True)
    (pkgdir / "PKGBUILD").write_text(body)
    return build_core.target_from_pkgbuild(pkgdir / "PKGBUILD")


def _ordered_build_env(events):
    """Patch stack that records ("build", pkgbase) / ("install", [filenames])
    events in execution order, with per-target artifact dirs (no shared
    snapshot, unlike _patch_build_env)."""
    def fake_run(pkgbuild_path, options=None):
        base = Path(pkgbuild_path).parent.name
        events.append(("build", base))
        _touch_future(
            Path(pkgbuild_path).parent / f"{base}-1-1-x86_64.pkg.tar.zst"
        )

    def fake_install(paths, **_kw):
        events.append(("install", sorted(p.name for p in paths)))
        return True

    return [
        patch("sysforge.build_core.prepare_deps"),
        patch("sysforge.build.makepkg_wrapper.run", side_effect=fake_run),
        patch("sysforge.build_core.snapshot_pkg_dir",
              side_effect=lambda d: frozenset(Path(d).glob("*.pkg.tar*"))),
        patch("sysforge.build_core.get_all_installed_packages", return_value={}),
        patch("sysforge.build_core.filter_pkgs_to_installed",
              side_effect=lambda files, inst: (list(files), [])),
        patch("sysforge.build_core.batch_install_pkgs", side_effect=fake_install),
        patch("sysforge.build_core.get_pkgdest", return_value=None),
        patch("sysforge.primitives.cache_probe.reset_session"),
        patch("sysforge.primitives.cache_probe.emit_session_report"),
    ]


def test_intra_batch_dep_builds_and_installs_before_dependent(tmp_path):
    """Alphabetical-adversarial: 'aa-loader' makedepends on 'zz-headers',
    which sorts after it. The dep must build first AND be installed before
    the dependent's build starts (the Vulkan 1.4.354 stale-headers failure:
    deferred bulk install left the sibling configuring against the old
    installed version)."""
    loader = _write_target(
        tmp_path, "aa-loader",
        "pkgname=aa-loader\nmakedepends=('zz-headers' 'cmake')\n",
    )
    headers = _write_target(tmp_path, "zz-headers", "pkgname=zz-headers\n")

    events = []
    with _ctx(_ordered_build_env(events)):
        outcome = build_core.build_and_install(
            [loader, headers], config={}, sync_source=False,
        )

    assert events == [
        ("build", "zz-headers"),
        ("install", ["zz-headers-1-1-x86_64.pkg.tar.zst"]),
        ("build", "aa-loader"),
        ("install", ["aa-loader-1-1-x86_64.pkg.tar.zst"]),
    ]
    assert outcome.built_pkgs == ["zz-headers", "aa-loader"]
    assert outcome.install_failed is False
    # Each artifact reported exactly once (JIT-installed files are not
    # re-installed by the final bulk pass).
    assert sorted(p.name for p in outcome.built_pkg_files) == [
        "aa-loader-1-1-x86_64.pkg.tar.zst",
        "zz-headers-1-1-x86_64.pkg.tar.zst",
    ]


def test_intra_batch_edge_via_provides_with_version_constraint(tmp_path):
    """The dep name usually targets a *provides* of the sibling (vulkan-headers
    is provided by vulkan-headers-git), and carries a version constraint."""
    loader = _write_target(
        tmp_path, "aa-loader-git",
        "pkgname=aa-loader-git\nmakedepends=('vulkan-headers>=1.4.354')\n",
    )
    headers = _write_target(
        tmp_path, "zz-headers-git",
        "pkgname=zz-headers-git\nprovides=('vulkan-headers=1.4.354')\n",
    )

    events = []
    with _ctx(_ordered_build_env(events)):
        outcome = build_core.build_and_install(
            [loader, headers], config={}, sync_source=False,
        )

    assert [e for e in events if e[0] == "build"] == [
        ("build", "zz-headers-git"), ("build", "aa-loader-git"),
    ]
    assert outcome.built_pkgs == ["zz-headers-git", "aa-loader-git"]


def test_intra_batch_edge_via_soname_provides(tmp_path):
    """Soname deps (libvulkan.so) match a sibling's soname provides — the
    vulkan-validation-layers → vulkan-icd-loader edge."""
    layers = _write_target(
        tmp_path, "aa-layers-git",
        "pkgname=aa-layers-git\ndepends=('libvulkan.so')\n",
    )
    icd = _write_target(
        tmp_path, "zz-icd-git",
        "pkgname=zz-icd-git\nprovides=('libvulkan.so')\n",
    )

    events = []
    with _ctx(_ordered_build_env(events)):
        outcome = build_core.build_and_install(
            [layers, icd], config={}, sync_source=False,
        )

    assert outcome.built_pkgs == ["zz-icd-git", "aa-layers-git"]


def test_intra_batch_cycle_warns_and_keeps_original_order(tmp_path):
    a = _write_target(
        tmp_path, "aa-pkg", "pkgname=aa-pkg\ndepends=('zz-pkg')\n",
    )
    z = _write_target(
        tmp_path, "zz-pkg", "pkgname=zz-pkg\ndepends=('aa-pkg')\n",
    )

    events = []
    with _ctx(_ordered_build_env(events)):
        outcome = build_core.build_and_install(
            [a, z], config={}, sync_source=False,
        )

    # Original order preserved on a cycle; both still build.
    assert [e for e in events if e[0] == "build"] == [
        ("build", "aa-pkg"), ("build", "zz-pkg"),
    ]
    assert outcome.built_pkgs == ["aa-pkg", "zz-pkg"]


def test_intra_batch_no_edges_keeps_order_and_single_install(tmp_path):
    """Regression guard: unrelated targets keep their order and get exactly
    one (final) bulk install — no JIT churn."""
    targets = [
        _write_target(tmp_path, name, f"pkgname={name}\n")
        for name in ("ccc", "aaa", "bbb")
    ]

    events = []
    with _ctx(_ordered_build_env(events)):
        outcome = build_core.build_and_install(
            targets, config={}, sync_source=False,
        )

    assert events == [
        ("build", "ccc"),
        ("build", "aaa"),
        ("build", "bbb"),
        ("install", [
            "aaa-1-1-x86_64.pkg.tar.zst",
            "bbb-1-1-x86_64.pkg.tar.zst",
            "ccc-1-1-x86_64.pkg.tar.zst",
        ]),
    ]
    assert outcome.built_pkgs == ["ccc", "aaa", "bbb"]


def test_intra_batch_failed_dep_dependent_still_builds(tmp_path):
    """A failed intra-batch dep only warns — the dependent builds against the
    installed version and any failure of its own is recorded normally."""
    loader = _write_target(
        tmp_path, "aa-loader",
        "pkgname=aa-loader\nmakedepends=('zz-headers')\n",
    )
    headers = _write_target(tmp_path, "zz-headers", "pkgname=zz-headers\n")

    events = []
    env = _ordered_build_env(events)

    def failing_run(pkgbuild_path, options=None):
        base = Path(pkgbuild_path).parent.name
        events.append(("build", base))
        if base == "zz-headers":
            raise RuntimeError("compile blew up")
        _touch_future(
            Path(pkgbuild_path).parent / f"{base}-1-1-x86_64.pkg.tar.zst"
        )

    env[1] = patch(
        "sysforge.build.makepkg_wrapper.run", side_effect=failing_run
    )
    with _ctx(env + [
        patch("sysforge.build_core._record_build_failure"),
    ]):
        outcome = build_core.build_and_install(
            [loader, headers], config={}, sync_source=False,
        )

    assert outcome.failed_pkgs == ["zz-headers"]
    assert outcome.built_pkgs == ["aa-loader"]
    # No artifact from the failed dep: only the dependent's final install.
    assert events == [
        ("build", "zz-headers"),
        ("build", "aa-loader"),
        ("install", ["aa-loader-1-1-x86_64.pkg.tar.zst"]),
    ]


def test_build_and_install_resolves_system_pkgdest(tmp_path):
    """When the system makepkg.conf sets PKGDEST, artifacts land there — the
    snapshot (and hence JIT + final install) must search it even when the
    caller doesn't pass ``pkgdest`` (the `build` verb doesn't; only `update`
    resolved it, so `sysforge build` silently installed nothing)."""
    target = _make_target(tmp_path, "foo")
    pkgdest = tmp_path / "pkgdest"
    pkgdest.mkdir()
    artifact = pkgdest / "foo-1-1-x86_64.pkg.tar.zst"

    snapshot_dirs = []

    def fake_run(pkgbuild_path, options=None):
        _touch_future(artifact)

    installs = []
    with _ctx([
        patch("sysforge.build_core.prepare_deps"),
        patch("sysforge.build.makepkg_wrapper.run", side_effect=fake_run),
        patch("sysforge.build_core.snapshot_pkg_dir",
              side_effect=lambda d: snapshot_dirs.append(Path(d))
              or frozenset(Path(d).glob("*.pkg.tar*"))),
        patch("sysforge.build_core.get_all_installed_packages", return_value={}),
        patch("sysforge.build_core.filter_pkgs_to_installed",
              side_effect=lambda files, inst: (list(files), [])),
        patch("sysforge.build_core.batch_install_pkgs",
              side_effect=lambda paths, **_kw: installs.append(list(paths)) or True),
        patch("sysforge.build_core.get_pkgdest", return_value=pkgdest),
        patch("sysforge.primitives.cache_probe.reset_session"),
        patch("sysforge.primitives.cache_probe.emit_session_report"),
    ]):
        outcome = build_core.build_and_install(
            [target], config={}, sync_source=False,
        )

    assert snapshot_dirs == [pkgdest]          # searched PKGDEST, not srcdir
    assert installs == [[artifact]]
    assert outcome.built_pkgs == ["foo"]


# ---------------------------------------------------------------------------
# install_built
# ---------------------------------------------------------------------------

def test_install_built_dedupes_and_filters(tmp_path):
    a = tmp_path / "a-1-1-x86_64.pkg.tar.zst"
    b = tmp_path / "b-1-1-x86_64.pkg.tar.zst"
    installs = []
    with (
        patch("sysforge.build_core.get_all_installed_packages", return_value={"a": "1-1"}),
        patch("sysforge.build_core.filter_pkgs_to_installed",
              side_effect=lambda files, inst: ([a], [(b, "b")])),
        patch("sysforge.build_core.batch_install_pkgs",
              side_effect=lambda paths, **_kw: installs.append(list(paths)) or True),
    ):
        kept, failed = build_core.install_built([a, b, a])  # duplicate a
    assert kept == [a]               # b filtered out, a deduped
    assert failed == {}
    assert installs == [[a]]


def _record(bs, pkgname, pkgbase):
    bs.record(pkgname=pkgname, pkgver="1", pkgrel="1", epoch="0",
              pkgbase=pkgbase, pkgbuild_dir=Path("/src") / pkgbase,
              build_mode="source_built")


def test_install_built_forgets_dropped_split_members(tmp_path):
    """3.2.0-B31: makepkg_wrapper records every PKGBUILD pkgname after a
    build, but only the installed members get installed. A dropped member
    must not linger in build_state as a source-built phantom — that phantom is
    what makes a replaced split member read as still tracked."""
    from sysforge.primitives.build_state import BuildState

    bs = BuildState(tmp_path)
    _record(bs, "adwaita-icon-theme-git", "adwaita-icon-theme-git")
    _record(bs, "adwaita-cursors-git", "adwaita-icon-theme-git")
    bs.save()
    theme = tmp_path / "adwaita-icon-theme-git-1-1-any.pkg.tar.zst"
    cursors = tmp_path / "adwaita-cursors-git-1-1-any.pkg.tar.zst"
    with (
        patch("sysforge.build_core.get_all_installed_packages",
              return_value={"adwaita-cursors-git": "1-1",
                            "adwaita-icon-theme": "50.0-1"}),
        patch("sysforge.build_core.filter_pkgs_to_installed",
              side_effect=lambda files, inst: (
                  [cursors], [(theme, "adwaita-icon-theme-git")])),
        patch("sysforge.build_core.batch_install_pkgs", return_value=True),
    ):
        kept, _ = build_core.install_built([theme, cursors], state_dir=tmp_path)
    assert kept == [cursors]
    after = BuildState(tmp_path)
    assert after.get("adwaita-icon-theme-git") is None
    assert after.get("adwaita-cursors-git") is not None


def test_install_built_keeps_dropped_member_still_installed(tmp_path):
    """A dropped name that *is* installed (filter kept it out for another
    reason) keeps its record — only uninstalled phantoms are forgotten."""
    from sysforge.primitives.build_state import BuildState

    bs = BuildState(tmp_path)
    _record(bs, "foo-docs", "foo")
    bs.save()
    docs = tmp_path / "foo-docs-1-1-any.pkg.tar.zst"
    with (
        patch("sysforge.build_core.get_all_installed_packages",
              return_value={"foo-docs": "1-1"}),
        patch("sysforge.build_core.filter_pkgs_to_installed",
              side_effect=lambda files, inst: ([], [(docs, "foo-docs")])),
        patch("sysforge.build_core.batch_install_pkgs", return_value=True),
    ):
        build_core.install_built([docs], state_dir=tmp_path)
    assert BuildState(tmp_path).get("foo-docs") is not None


def test_install_built_reports_install_failure(tmp_path):
    a = tmp_path / "a-1-1-x86_64.pkg.tar.zst"
    with (
        patch("sysforge.build_core.get_all_installed_packages", return_value={"a": "1-1"}),
        patch("sysforge.build_core.filter_pkgs_to_installed",
              side_effect=lambda files, inst: (list(files), [])),
        patch("sysforge.build_core.batch_install_pkgs", return_value=False),
    ):
        kept, failed = build_core.install_built([a])
    assert kept == []
    assert failed == {a: build_core.INSTALL_REFUSED_REASON}


def _conflict_install(outcomes):
    """``batch_install_pkgs`` fake: pop one ``(ok, conflicts)`` per call and
    record each call's file list."""
    calls = []

    def fake(paths, *, conflicts_out=None, **_kw):
        calls.append(list(paths))
        ok, conflicts = outcomes.pop(0)
        if conflicts_out is not None:
            conflicts_out.update(conflicts)
        return ok
    return fake, calls


def _install_patches(fake, names):
    return [
        patch("sysforge.build_core.get_all_installed_packages",
              return_value={n: "1-1" for n in names.values()}),
        patch("sysforge.build_core.filter_pkgs_to_installed",
              side_effect=lambda files, inst: (list(files), [])),
        patch("sysforge.build_core.batch_install_pkgs", side_effect=fake),
        patch("sysforge.build_core.read_pkgname_from_file",
              side_effect=lambda path: names.get(path)),
    ]


def test_install_built_retries_without_file_conflict_culprit(tmp_path):
    """3.2.0-B33: one package tripping a file conflict (an untracked
    /etc/pam.d file a new build now ships) no longer strands every other
    artifact in the batch — the transaction is retried without it."""
    a, b, c = (tmp_path / f"{n}-1-1-x86_64.pkg.tar.zst" for n in "abc")
    names = {a: "a", b: "b", c: "c"}
    fake, calls = _conflict_install([
        (False, {"b": ["/etc/pam.d/b exists in filesystem"]}),
        (True, {}),
    ])
    with _ctx(_install_patches(fake, names)):
        kept, failed = build_core.install_built([a, b, c])
    assert calls == [[a, b, c], [a, c]]
    assert kept == [a, c]
    assert failed == {b: "/etc/pam.d/b exists in filesystem"}


def test_install_built_retry_failure_fails_the_rest(tmp_path):
    """The retry is still one transaction: if it fails for a reason that
    names no culprit, everything left is reported not installed."""
    a, b = (tmp_path / f"{n}-1-1-x86_64.pkg.tar.zst" for n in "ab")
    names = {a: "a", b: "b"}
    fake, calls = _conflict_install([
        (False, {"b": ["/etc/b exists in filesystem"]}),
        (False, {}),
    ])
    with _ctx(_install_patches(fake, names)):
        kept, failed = build_core.install_built([a, b])
    assert calls == [[a, b], [a]]
    assert kept == []
    assert failed == {
        b: "/etc/b exists in filesystem",
        a: build_core.INSTALL_REFUSED_REASON,
    }


def test_install_built_no_retry_when_culprit_not_in_batch(tmp_path):
    """A conflict pinned on a name no artifact carries gives nothing to drop;
    retrying the identical transaction would only fail again."""
    a = tmp_path / "a-1-1-x86_64.pkg.tar.zst"
    fake, calls = _conflict_install([
        (False, {"zzz": ["/x exists in filesystem"]}),
    ])
    with _ctx(_install_patches(fake, {a: "a"})):
        kept, failed = build_core.install_built([a])
    assert calls == [[a]]
    assert kept == []
    assert failed == {a: build_core.INSTALL_REFUSED_REASON}


def test_install_built_installs_requested_fresh_pkg(tmp_path):
    """Regression for ``build`` not installing a freshly-built package: a
    pkgname the user explicitly asked to build must be installed even when it is
    not yet on the system. With a real filter_pkgs_to_installed and nothing
    installed, the artifact is dropped by default but kept via always_install."""
    from sysforge.primitives.pacman import filter_pkgs_to_installed

    art = tmp_path / "proton-cachyos-1-1-x86_64.pkg.tar.zst"
    art.touch()
    installs = []
    patches = [
        patch("sysforge.build_core.get_all_installed_packages", return_value={}),
        patch("sysforge.build_core.filter_pkgs_to_installed", filter_pkgs_to_installed),
        patch("sysforge.primitives.pacman.read_pkgname_from_file", return_value="proton-cachyos"),
        patch("sysforge.build_core.batch_install_pkgs",
              side_effect=lambda paths, **_kw: installs.append(list(paths)) or True),
    ]
    # Default: a not-yet-installed package is dropped (split-pkgbase safety).
    with _ctx(patches):
        kept, _ = build_core.install_built([art])
    assert kept == [] and installs == []

    # Explicitly requested: installed even though not on the system.
    installs.clear()
    with _ctx(patches):
        kept, _ = build_core.install_built(
            [art], always_install={"proton-cachyos"},
        )
    assert kept == [art] and installs == [[art]]


# ---------------------------------------------------------------------------
# Helper: context-manager fan-out (splat a list of patches into one `with`)
# ---------------------------------------------------------------------------



@contextlib.contextmanager
def _ctx(patches):
    with contextlib.ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        yield


# ---------------------------------------------------------------------------
# make_build_options — shared BuildOptions factory for pipeline stages (P1b)
# ---------------------------------------------------------------------------
#
# These lock in field-for-field parity with the BuildOptions each stage used to
# hand-assemble, so the factory extraction stays behavior-preserving and a
# future field move is caught here rather than at runtime.

from sysforge.build_core import make_build_options  # noqa: E402
from sysforge.pipeline.stages.base import RunOptions  # noqa: E402


def _run_options(**kw):
    """A RunOptions with distinctive non-default values for the four fields the
    factory maps, so a dropped/renamed mapping shows up as a wrong value."""
    base = dict(
        no_pkg_log=True,            # → pkg_log=False
        persist_log=True,
        state_dir=Path("/tmp/sf-state-parity"),
        abi_check=True,
        log_dir=Path("/tmp/sf-logs"),
    )
    base.update(kw)
    return RunOptions(**base)


def test_make_build_options_kernel_parity():
    opts = _run_options()
    bo = make_build_options(
        "kernel", opts,
        log_dir=opts.log_dir,
        profile_conf="prof.toml",
        update=False,
        interactive=True,
        cc_override="/usr/bin/clang",
        cxx_override="/usr/bin/clang++",
        source="local",
        toolchain_variant="pgo_llvm",
    )
    # Common mapping
    assert bo.pkg_log is False          # not no_pkg_log (True)
    assert bo.persist_log is True
    assert bo.state_dir == Path("/tmp/sf-state-parity")
    assert bo.abi_check is True
    # Kernel stage constants
    assert bo.owner_stage == "kernel"
    assert bo.no_install is True
    # Per-call overrides
    assert bo.update is False
    assert bo.interactive is True
    assert bo.cc_override == "/usr/bin/clang"
    assert bo.source == "local"
    assert bo.toolchain_variant == "pgo_llvm"
    assert bo.log_dir == Path("/tmp/sf-logs")
    assert bo.profile_conf == "prof.toml"


def test_make_build_options_toolchain_parity():
    opts = _run_options()
    bo = make_build_options(
        "toolchain", opts,
        extra_flags=["-x"],
        compiler_flags_extra="-O3",
        linker_flags_extra="-fuse-ld=lld",
        cc_override="cc",
        cxx_override="cxx",
        init_session=False,
        update=True,
        strip_full_lto=True,
        extra_env={"K": "V"},
        strip_flags=frozenset({"-i"}),
        toolchain_variant="pgo_llvm",
        owner_stage="toolchain",
    )
    assert bo.pkg_log is False
    assert bo.persist_log is True
    assert bo.state_dir == Path("/tmp/sf-state-parity")
    assert bo.abi_check is True
    # Toolchain stage constant
    assert bo.pgo_managed is True
    # Toolchain does NOT set log_dir / profile_conf / source / no_install —
    # they must keep their BuildOptions defaults.
    assert bo.log_dir is None
    assert bo.profile_conf is None
    assert bo.source is None
    assert bo.no_install is False
    # owner_stage override wins
    assert bo.owner_stage == "toolchain"
    assert bo.pgo_managed is True
    assert bo.strip_full_lto is True
    assert bo.extra_env == {"K": "V"}


def test_make_build_options_packages_parity():
    opts = _run_options()
    bo = make_build_options(
        "packages", opts,
        log_dir=opts.log_dir,
        profile_conf="p.toml",
        update=True,
        cc_override="cc",
        cxx_override="cxx",
        ld_override="ld",
        source="aur",
        toolchain_variant="gcc",
    )
    assert bo.pkg_log is False
    assert bo.persist_log is True
    assert bo.state_dir == Path("/tmp/sf-state-parity")
    assert bo.abi_check is True
    # packages has no stage constants — these stay default
    assert bo.owner_stage is None
    assert bo.no_install is False
    assert bo.pgo_managed is False
    assert bo.init_session is True      # not set → default
    assert bo.ld_override == "ld"
    assert bo.source == "aur"


def test_make_build_options_toolchain_never_offers_recovery_menu():
    """A failed toolchain pass aborts the stage: no retry / edit-PKGBUILD /
    swap-compiler menu. A hand-patched PKGBUILD or swapped compiler mid-run
    would leave the PGO passes built from different inputs. Other stages keep
    the interactive menu."""
    opts = _run_options()
    assert make_build_options("toolchain", opts).force_batch is True
    assert make_build_options("packages", opts).force_batch is False
    assert make_build_options("kernel", opts).force_batch is False


def test_make_build_options_override_wins_over_stage_default():
    """An explicit override beats the stage constant (e.g. kernel building a
    package it does install, or stamping a different owner)."""
    opts = _run_options()
    bo = make_build_options("kernel", opts, no_install=False, owner_stage="other")
    assert bo.no_install is False
    assert bo.owner_stage == "other"



def test_make_build_options_unknown_stage_raises():
    opts = _run_options()
    try:
        make_build_options("nonesuch", opts)
    except ValueError as e:
        assert "nonesuch" in str(e)
    else:
        raise AssertionError("expected ValueError for unknown stage")


# ---------------------------------------------------------------------------
# build_and_install — PKGBUILD review gate
# ---------------------------------------------------------------------------

from sysforge.build_core import DECISION_ABORT, DECISION_SKIP  # noqa: E402
from sysforge.primitives.build_state import BuildState  # noqa: E402


def _run_gated(targets, *, decisions=None, review="prompt", state_dir=None,
               run_capture=None, review_trusted=frozenset(), run_fails=False):
    """Drive build_and_install with the gate decision function stubbed and
    the build/install externals from _patch_build_env neutralised."""
    calls = []

    def _fake_run(pkgbuild_path, options=None):
        calls.append(Path(pkgbuild_path))
        if run_fails:
            raise RuntimeError("makepkg failed")

    def _decide(pkgbase, pkgbuild_dir, reviewed_commit, *, mode, trusted=False):
        if run_capture is not None:
            run_capture.append((pkgbase, reviewed_commit, mode, trusted))
        return decisions[pkgbase]

    with contextlib.ExitStack() as stack:
        for p in _patch_build_env(
            run_side_effect=_fake_run,
            snapshot_return=[],
            install_capture=lambda files: True,
        ):
            stack.enter_context(p)
        rt = stack.enter_context(
            patch("sysforge.build_core.review_target",
                  side_effect=_decide if decisions is not None else None))
        outcome = build_core.build_and_install(
            targets, config={}, sync_source=False,
            review=review, state_dir=state_dir, review_trusted=review_trusted,
        )
    return outcome, calls, rt


def test_review_gate_skip_drops_target_keeps_rest(tmp_path):
    foo = _make_target(tmp_path, "foo")
    bar = _make_target(tmp_path, "bar")
    outcome, calls, _ = _run_gated(
        [foo, bar],
        decisions={"foo": DECISION_SKIP, "bar": "accept"},
        state_dir=tmp_path / "state",
    )
    assert outcome.review_skipped == ["foo"]
    assert not outcome.aborted
    assert calls == [bar.pkgbuild_path]  # only bar reached makepkg


def test_review_gate_abort_builds_nothing(tmp_path):
    foo = _make_target(tmp_path, "foo")
    bar = _make_target(tmp_path, "bar")
    outcome, calls, _ = _run_gated(
        [foo, bar],
        decisions={"foo": DECISION_ABORT, "bar": "accept"},
        state_dir=tmp_path / "state",
    )
    assert outcome.aborted
    assert calls == []  # nothing built
    assert outcome.built_pkgs == [] and outcome.built_pkg_files == []


def test_review_gate_all_skipped_short_circuits(tmp_path):
    foo = _make_target(tmp_path, "foo")
    outcome, calls, _ = _run_gated(
        [foo],
        decisions={"foo": DECISION_SKIP},
        state_dir=tmp_path / "state",
    )
    assert outcome.review_skipped == ["foo"]
    assert calls == []


def test_review_disabled_never_consults_gate(tmp_path):
    foo = _make_target(tmp_path, "foo")
    outcome, calls, rt = _run_gated(
        [foo], decisions=None, review="off", state_dir=tmp_path / "state",
    )
    rt.assert_not_called()
    assert calls == [foo.pkgbuild_path]


def test_review_accept_mode_lists_accepted(tmp_path):
    foo = _make_target(tmp_path, "foo")
    seen = []
    outcome, calls, _ = _run_gated(
        [foo], decisions={"foo": "accept"}, review="accept",
        state_dir=tmp_path / "state", run_capture=seen,
    )
    assert seen == [("foo", None, "accept", False)]
    assert outcome.review_accepted == ["foo"]
    assert calls == [foo.pkgbuild_path]


def test_review_refused_target_dropped_rest_build(tmp_path, monkeypatch):
    monkeypatch.setattr(build_core, "change_summary",
                        lambda d, rc: "unreviewed source change (a → b)")
    foo = _make_target(tmp_path, "foo")
    bar = _make_target(tmp_path, "bar")
    outcome, calls, _ = _run_gated(
        [foo, bar], decisions={"foo": build_core.DECISION_REFUSED, "bar": "accept"},
        state_dir=tmp_path / "state",
    )
    assert outcome.review_refused == {"foo": "unreviewed source change (a → b)"}
    assert not outcome.aborted
    assert calls == [bar.pkgbuild_path]
    # 3.5.0-F23: the refusal outlives the run, for `sysforge build --failed`.
    from sysforge.primitives.build_state import BuildState
    rec = BuildState(tmp_path / "state").all_failures()
    assert rec["foo"]["kind"] == "review"
    assert "a → b" in rec["foo"]["error"]
    assert "bar" not in rec


def test_review_trusted_source_passes_trusted_true(tmp_path):
    foo = _make_target(tmp_path, "foo")
    foo.source = "repo"
    seen = []
    _run_gated([foo], decisions={"foo": "accept"}, state_dir=tmp_path / "state",
               review_trusted=frozenset({"repo"}), run_capture=seen)
    assert seen == [("foo", None, "prompt", True)]


def test_review_gate_passes_recorded_reviewed_commit(tmp_path):
    """The gate looks up reviewed_commit from build_state by pkgname."""
    state_dir = tmp_path / "state"
    bs = BuildState(state_dir)
    bs.record(pkgname="foo", pkgver="1", pkgrel="1", epoch="0",
              pkgbase="foo", pkgbuild_dir=tmp_path / "foo",
              build_mode="source_built", reviewed_commit="abc123")
    bs.save()
    seen = []
    _run_gated(
        [_make_target(tmp_path, "foo")],
        decisions={"foo": "accept"},
        state_dir=state_dir,
        run_capture=seen,
    )
    assert seen == [("foo", "abc123", "prompt", False)]


def test_review_gate_reads_reviewed_namespace_by_pkgbase(tmp_path):
    """3.5.0-B8: the baseline lives in [reviewed], keyed by pkgbase."""
    state_dir = tmp_path / "state"
    bs = BuildState(state_dir)
    bs.set_reviewed("foo", "fromaccept")
    bs.save()
    seen = []
    _run_gated([_make_target(tmp_path, "foo")], decisions={"foo": "accept"},
               state_dir=state_dir, run_capture=seen)
    assert seen == [("foo", "fromaccept", "prompt", False)]


# 3.5.0-B8: the review baseline is saved when the change is accepted, not when
# the build succeeds, so a failed build never re-presents an accepted diff.

def _gated_with_head(tmp_path, decisions, *, review="prompt", run_fails=False,
                     review_trusted=frozenset()):
    state_dir = tmp_path / "state"
    targets = [_make_target(tmp_path, name) for name in decisions]
    with patch("sysforge.build_core.head_commit",
               side_effect=lambda d: f"head-{Path(d).name}"):
        outcome, _, _ = _run_gated(targets, decisions=decisions, review=review,
                                   state_dir=state_dir, run_fails=run_fails,
                                   review_trusted=review_trusted)
    return outcome, BuildState(state_dir)


def test_review_accept_saves_head_before_the_build(tmp_path):
    seen_at_build = []

    def _fake_run(pkgbuild_path, options=None):
        seen_at_build.append(
            BuildState(tmp_path / "state").reviewed_commit("foo"))

    with patch("sysforge.build_core.head_commit", return_value="newhead"):
        foo = _make_target(tmp_path, "foo")
        with contextlib.ExitStack() as stack:
            for p in _patch_build_env(run_side_effect=_fake_run,
                                      snapshot_return=[],
                                      install_capture=lambda files: True):
                stack.enter_context(p)
            stack.enter_context(patch("sysforge.build_core.review_target",
                                      return_value="accept"))
            build_core.build_and_install([foo], config={}, sync_source=False,
                                         review="prompt",
                                         state_dir=tmp_path / "state")
    assert seen_at_build == ["newhead"]


def test_review_accept_baseline_survives_a_failed_build(tmp_path):
    outcome, bs = _gated_with_head(tmp_path, {"foo": "accept"}, run_fails=True)
    assert outcome.failed_pkgs
    assert bs.reviewed_commit("foo") == "head-foo"


def test_review_skip_and_refusal_save_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(build_core, "change_summary", lambda d, rc: "changed")
    _, bs = _gated_with_head(
        tmp_path, {"foo": DECISION_SKIP, "bar": build_core.DECISION_REFUSED,
                   "baz": "accept"})
    assert bs.reviewed_commit("foo") is None
    assert bs.reviewed_commit("bar") is None
    assert bs.reviewed_commit("baz") == "head-baz"


def test_review_accepts_before_an_abort_are_kept(tmp_path):
    """Each accept is consent on its own; a later abort in the same run does
    not withdraw it."""
    outcome, bs = _gated_with_head(tmp_path, {"foo": "accept", "bar": DECISION_ABORT})
    assert outcome.aborted
    assert bs.reviewed_commit("foo") == "head-foo"
    assert bs.reviewed_commit("bar") is None


def test_review_accept_mode_and_trusted_source_save_baseline(tmp_path):
    _, bs = _gated_with_head(tmp_path, {"foo": "accept"}, review="accept")
    assert bs.reviewed_commit("foo") == "head-foo"
    other = tmp_path / "other"
    other.mkdir()
    _, bs = _gated_with_head(other, {"bar": "accept"},
                             review_trusted=frozenset({"aur"}))
    assert bs.reviewed_commit("bar") == "head-bar"


def test_review_off_saves_no_baseline(tmp_path):
    state_dir = tmp_path / "state"
    with patch("sysforge.build_core.head_commit", return_value="h"):
        _run_gated([_make_target(tmp_path, "foo")], decisions=None,
                   review="off", state_dir=state_dir)
    assert BuildState(state_dir).reviewed_commit("foo") is None


def test_review_clean_and_no_git_save_nothing(tmp_path):
    from sysforge.primitives.pkgbuild_review import DECISION_CLEAN, DECISION_NO_GIT
    _, bs = _gated_with_head(tmp_path, {"foo": DECISION_CLEAN,
                                        "bar": DECISION_NO_GIT})
    assert bs.reviewed_commit("foo") is None
    assert bs.reviewed_commit("bar") is None


# ---------------------------------------------------------------------------
# 3.0.0-B9 — per-target force rebuild (-f)
# ---------------------------------------------------------------------------

def _run_one(target, artifact=None, run_side_effect=None, snapshot=None):
    """Drive build_and_install over a single target, returning the recorded
    BuildOptions plus the outcome."""
    seen = {}

    def fake_run(pkgbuild_path, options=None):
        seen["options"] = options
        if run_side_effect is not None:
            run_side_effect()
        elif artifact is not None:
            _touch_future(artifact)

    with _ctx(_patch_build_env(
        run_side_effect=fake_run,
        snapshot_return=snapshot if snapshot is not None else frozenset(
            {artifact} if artifact else ()),
        install_capture=lambda paths, **_kw: True,
    )):
        outcome = build_core.build_and_install(
            [target], config={}, sync_source=False,
        )
    return seen.get("options"), outcome


def test_force_rebuild_target_appends_f_to_its_own_flags(tmp_path):
    """A drift-promoted (or `build --rebuild`) target must reach makepkg with
    -f, or makepkg skips it outright at an unchanged pkgver (B9)."""
    target = _make_target(tmp_path)
    target.force_rebuild = True
    artifact = target.pkgbuild_path.parent / "foo-1-1-x86_64.pkg.tar.zst"
    opts, outcome = _run_one(target, artifact)
    assert "-f" in opts.extra_flags
    assert "-C" in opts.extra_flags       # batch cleanbuild policy preserved
    assert outcome.built_pkgs == ["foo"]


def test_force_rebuild_is_per_target_not_batch_wide(tmp_path):
    """Only the promoted target gets -f; an ordinary sibling in the same batch
    keeps the batch flags untouched."""
    forced = _make_target(tmp_path, pkgbase="forced")
    forced.force_rebuild = True
    plain = _make_target(tmp_path, pkgbase="plain")
    seen = {}

    def fake_run(pkgbuild_path, options=None):
        seen[Path(pkgbuild_path).parent.name] = list(options.extra_flags)

    with _ctx(_patch_build_env(
        run_side_effect=fake_run,
        snapshot_return=frozenset(),
        install_capture=lambda paths, **_kw: True,
    )):
        build_core.build_and_install(
            [forced, plain], config={}, sync_source=False,
        )
    assert "-f" in seen["forced"]
    assert "-f" not in seen["plain"]


def test_force_rebuild_does_not_duplicate_an_explicit_f(tmp_path):
    target = _make_target(tmp_path)
    target.force_rebuild = True
    seen = {}

    def fake_run(pkgbuild_path, options=None):
        seen["flags"] = list(options.extra_flags)

    with _ctx(_patch_build_env(
        run_side_effect=fake_run,
        snapshot_return=frozenset(),
        install_capture=lambda paths, **_kw: True,
    )):
        build_core.build_and_install(
            [target], config={}, sync_source=False, extra_flags=["-f"],
        )
    assert seen["flags"].count("-f") == 1


def test_already_built_on_forced_target_is_a_hard_failure(tmp_path):
    """With -f passed, makepkg cannot legitimately report exit 13 — reusing the
    stale artifact is what B9 was. Fail loudly instead."""
    from sysforge.primitives.makepkg_invoke import AlreadyBuilt
    target = _make_target(tmp_path, pkgbase="foo")
    target.force_rebuild = True
    artifact = target.pkgbuild_path.parent / "foo-1-1-x86_64.pkg.tar.zst"
    artifact.touch()

    def boom():
        raise AlreadyBuilt(target.pkgbuild_path)

    with patch("sysforge.build_core._record_build_failure"):
        _opts, outcome = _run_one(target, run_side_effect=boom)
    assert outcome.failed_pkgs == ["foo"]
    assert outcome.built_pkgs == []


def test_already_built_without_force_still_reuses_artifact(tmp_path):
    """The resume case is load-bearing: an unforced target that makepkg skips
    still installs the existing artifact."""
    from sysforge.primitives.makepkg_invoke import AlreadyBuilt
    target = _make_target(tmp_path, pkgbase="foo")
    target.pkgbuild_ver = "1-1"
    artifact = target.pkgbuild_path.parent / "foo-1-1-x86_64.pkg.tar.zst"
    artifact.touch()

    def boom():
        raise AlreadyBuilt(target.pkgbuild_path)

    _opts, outcome = _run_one(target, run_side_effect=boom)
    assert outcome.built_pkgs == ["foo"]
    assert outcome.failed_pkgs == []


def test_already_built_renamed_artifact_is_found_by_its_manifest(tmp_path, monkeypatch):
    """3.5.0-B60: a renamed build's artifacts are named by the manifest; the
    stock-named leftover of the same version is not installed."""
    from sysforge.primitives.makepkg_invoke import AlreadyBuilt
    from sysforge.primitives import pacman
    monkeypatch.setattr(pacman, "get_pkgdest", lambda: None)
    target = _make_target(tmp_path, pkgbase="foo")
    target.pkgbuild_ver = "1-1"
    d = target.pkgbuild_path.parent
    (d / "foo-1-1-x86_64.pkg.tar.zst").touch()          # stock leftover
    renamed = d / "foo-sysforge-1-1-x86_64.pkg.tar.zst"
    renamed.touch()
    (d / ".sysforge-built.list").write_text(renamed.name + "\n")

    def boom():
        raise AlreadyBuilt(target.pkgbuild_path)

    _opts, outcome = _run_one(target, run_side_effect=boom)
    assert outcome.built_pkgs == ["foo"]
    assert [p.name for p in outcome.built_pkg_files] == [renamed.name]


def test_already_built_manifest_naming_missing_files_does_not_fall_back(tmp_path, monkeypatch):
    from sysforge.primitives.makepkg_invoke import AlreadyBuilt
    from sysforge.primitives import pacman
    monkeypatch.setattr(pacman, "get_pkgdest", lambda: None)
    target = _make_target(tmp_path, pkgbase="foo")
    target.pkgbuild_ver = "1-1"
    d = target.pkgbuild_path.parent
    (d / "foo-1-1-x86_64.pkg.tar.zst").touch()
    (d / ".sysforge-built.list").write_text("foo-sysforge-1-1-x86_64.pkg.tar.zst\n")

    def boom():
        raise AlreadyBuilt(target.pkgbuild_path)

    with patch("sysforge.build_core._record_build_failure"):
        _opts, outcome = _run_one(target, run_side_effect=boom)
    assert outcome.failed_pkgs == ["foo"]


# ---------------------------------------------------------------------------
# Intra-batch exact-pin breakage (3.1.0-B14)
# ---------------------------------------------------------------------------

def test_jit_install_may_break_pins_held_by_later_batch_members(tmp_path):
    """A batch member pinning a sibling by exact version (``foo=$pkgver``)
    deadlocks the JIT install: pacman refuses to upgrade the sibling while the
    installed dependent still pins the old version, and the only package that
    would satisfy the new pin is the artifact not yet built. The JIT install
    hands pacman the pkgnames of the *later* batch members so that stale pin
    may be broken — they are about to be replaced in this same run."""
    egl = _write_target(tmp_path, "egl-wayland-git", "pkgname=egl-wayland-git\n")
    lib32 = _write_target(
        tmp_path, "lib32-egl-wayland-git",
        "pkgname=lib32-egl-wayland-git\n"
        "pkgver=1.1.21.r12.g5f743e6\n"
        'depends=("egl-wayland-git=${pkgver}")\n',
    )

    events = []
    env = _ordered_build_env(events)
    allowed = []

    def recording_install(paths, **kw):
        allowed.append(kw.get("allow_break_deps"))
        events.append(("install", sorted(p.name for p in paths)))
        return True

    env[5] = patch("sysforge.build_core.batch_install_pkgs",
                   side_effect=recording_install)
    with _ctx(env):
        outcome = build_core.build_and_install(
            [lib32, egl], config={}, sync_source=False,
        )

    assert outcome.built_pkgs == ["egl-wayland-git", "lib32-egl-wayland-git"]
    # Two installs: the JIT one for egl, then the final bulk one for lib32.
    assert len(allowed) == 2
    # The JIT install may break the stale pin held by the later member...
    assert allowed[0] == frozenset({"lib32-egl-wayland-git"})
    # ...but the final bulk install has no later member to license, so it
    # keeps dependency enforcement fully on.
    assert not allowed[1]


def test_jit_allowlist_excludes_already_built_earlier_members(tmp_path):
    """Only members not yet built license a broken pin — the target currently
    being built included, since it is the usual pin holder. A member already
    built and installed this run is no longer about to be replaced, so breaking
    a pin it holds would leave the system inconsistent."""
    a = _write_target(tmp_path, "aa-base", "pkgname=aa-base\n")
    b = _write_target(tmp_path, "bb-mid",
                      "pkgname=bb-mid\ndepends=('aa-base')\n")
    c = _write_target(tmp_path, "cc-top",
                      "pkgname=cc-top\ndepends=('bb-mid')\n")

    allowed = []
    env = _ordered_build_env([])
    env[5] = patch(
        "sysforge.build_core.batch_install_pkgs",
        side_effect=lambda paths, **kw: allowed.append(kw.get("allow_break_deps"))
        or True,
    )
    with _ctx(env):
        build_core.build_and_install([c, b, a], config={}, sync_source=False)

    # JIT before bb-mid: bb-mid (about to be built) and cc-top are still
    # unbuilt; aa-base was just installed, so a pin it holds stays enforced.
    assert allowed[0] == frozenset({"bb-mid", "cc-top"})


# ---------------------------------------------------------------------------
# Pre-install ABI skew gate (3.2.0-B20)
# ---------------------------------------------------------------------------

def _skew_finding():
    from sysforge.primitives.abi_check import AbiFinding
    return AbiFinding(
        so="libgallium.so", kind="symbol",
        message="libgallium.so: undefined versioned symbol … @LLVM_22.1",
        libs=("/usr/lib/libLLVM.so.22.1",),
    )


def _run_with_gate(tmp_path, *, fake_run, findings, existing=None):
    target = _make_target(tmp_path)
    artifact = target.pkgbuild_path.parent / "foo-1-1-x86_64.pkg.tar.zst"
    installs, recorded, gated = [], {}, []

    def gate(pkg_files, source_built):
        gated.append((list(pkg_files), set(source_built)))
        return findings

    extra = [
        patch("sysforge.primitives.build_sandbox.source_built_packages",
              return_value={"llvm-libs"}),
        patch("sysforge.primitives.abi_check.source_built_skew_findings",
              side_effect=gate),
        patch("sysforge.build_core._record_build_failure",
              side_effect=lambda sd, t, e: recorded.update(msg=str(e))),
    ]
    if existing is not None:
        extra.append(patch("sysforge.build_core._find_existing_artifacts",
                           return_value=[artifact]))
    with _ctx(_patch_build_env(
        run_side_effect=lambda p, options=None: fake_run(artifact),
        snapshot_return=frozenset({artifact}),
        install_capture=lambda paths, **_kw: installs.append(list(paths)) or True,
    ) + extra):
        outcome = build_core.build_and_install([target], config={}, sync_source=False)
    return outcome, artifact, installs, recorded, gated


def test_build_and_install_refuses_to_install_on_source_built_abi_skew(tmp_path):
    outcome, artifact, installs, recorded, gated = _run_with_gate(
        tmp_path, fake_run=_touch_future, findings=[_skew_finding()])
    assert gated == [([artifact], {"llvm-libs"})]
    assert outcome.failed_pkgs == ["foo"]
    assert outcome.built_pkgs == []
    assert not any(artifact in batch for batch in installs)
    assert "libLLVM.so.22.1" in recorded["msg"]


def test_build_and_install_installs_when_the_skew_gate_is_clean(tmp_path):
    outcome, artifact, installs, _rec, gated = _run_with_gate(
        tmp_path, fake_run=_touch_future, findings=[])
    assert gated
    assert outcome.built_pkgs == ["foo"]
    assert installs == [[artifact]]


def test_build_and_install_gates_a_reused_already_built_artifact(tmp_path):
    """The broken artifact from an earlier run is what "already built" reuses."""
    from sysforge.build.makepkg_wrapper import AlreadyBuilt

    def already_built(_artifact):
        raise AlreadyBuilt("foo")

    outcome, artifact, installs, _rec, gated = _run_with_gate(
        tmp_path, fake_run=already_built, findings=[_skew_finding()], existing=True)
    assert gated == [([artifact], {"llvm-libs"})]
    assert outcome.failed_pkgs == ["foo"]
    assert not any(artifact in batch for batch in installs)


def test_skew_gate_checker_failure_admits_the_install(tmp_path):
    target = _make_target(tmp_path)
    with patch("sysforge.primitives.build_sandbox.source_built_packages",
               return_value={"llvm-libs"}), \
         patch("sysforge.primitives.abi_check.source_built_skew_findings",
               side_effect=OSError("nm not found")):
        assert build_core._source_built_abi_skew(
            [target.pkgbuild_path.parent / "foo.pkg.tar"], None) == []


def test_build_and_install_isolates_conflict_and_reverts_its_state(tmp_path):
    """3.2.0-B32/B33/B34 end to end: two targets build; pacman refuses one on
    a file conflict. The other still installs, the outcome names the refused
    pkgbase with pacman's reason, and build_state stops claiming its new
    version (makepkg_wrapper recorded it at build time)."""
    from sysforge.primitives.build_state import BuildState

    state = tmp_path / "state"
    bs = BuildState(state)
    for base in ("aa", "bb"):
        bs.record(pkgname=base, pkgver="1", pkgrel="1", epoch="0", pkgbase=base,
                  pkgbuild_dir=tmp_path / base, build_mode="source_built")
    bs.save()
    aa = _write_target(tmp_path, "aa", "pkgname=aa\npkgver=2\npkgrel=1\n")
    bb = _write_target(tmp_path, "bb", "pkgname=bb\npkgver=2\npkgrel=1\n")

    def fake_run(pkgbuild_path, options=None):
        base = Path(pkgbuild_path).parent.name
        _touch_future(Path(pkgbuild_path).parent / f"{base}-2-1-x86_64.pkg.tar.zst")
        live = BuildState(state)   # what makepkg_wrapper does after a build
        live.record(pkgname=base, pkgver="2", pkgrel="1", epoch="0",
                    pkgbase=base, pkgbuild_dir=tmp_path / base,
                    build_mode="source_built")
        live.save()

    fake_install, calls = _conflict_install([
        (False, {"bb": ["/etc/bb.conf exists in filesystem"]}),
        (True, {}),
    ])
    env = [
        patch("sysforge.build_core.prepare_deps"),
        patch("sysforge.build.makepkg_wrapper.run", side_effect=fake_run),
        patch("sysforge.build_core.snapshot_pkg_dir",
              side_effect=lambda d: frozenset(Path(d).glob("*.pkg.tar*"))),
        patch("sysforge.build_core.get_all_installed_packages",
              return_value={"aa": "1-1", "bb": "1-1"}),
        patch("sysforge.build_core.filter_pkgs_to_installed",
              side_effect=lambda files, inst: (list(files), [])),
        patch("sysforge.build_core.batch_install_pkgs", side_effect=fake_install),
        patch("sysforge.build_core.read_pkgname_from_file",
              side_effect=lambda p: Path(p).name.split("-")[0]),
        patch("sysforge.build_core.get_pkgdest", return_value=None),
        patch("sysforge.primitives.cache_probe.reset_session"),
        patch("sysforge.primitives.cache_probe.emit_session_report"),
    ]
    with _ctx(env):
        outcome = build_core.build_and_install(
            [aa, bb], config={}, sync_source=False, state_dir=state,
            review="off",
        )

    assert [[p.name.split("-")[0] for p in c] for c in calls] == [
        ["aa", "bb"], ["aa"],
    ]
    assert outcome.built_pkgs == ["aa", "bb"]
    assert outcome.install_failed is True
    assert outcome.not_installed == {"bb": "/etc/bb.conf exists in filesystem"}
    assert [p.name for p in outcome.built_pkg_files] == ["aa-2-1-x86_64.pkg.tar.zst"]
    after = BuildState(state)
    assert after.get("aa")["pkgver"] == "2"
    assert after.get("bb")["pkgver"] == "1"


def test_reused_artifact_install_restores_its_reverted_record(tmp_path):
    """3.3.0-B2 end to end, the 09-26 wayland-git run: a fresh build records
    v2, its install is refused (sudo timed out) and the record reverts to v1.
    The rerun gets "already built", reuses the v2 artifact, and pacman installs
    it. The record must say v2 with that build's flags, not stay at v1."""
    from sysforge.primitives.build_state import BuildState
    from sysforge.build.makepkg_wrapper import AlreadyBuilt

    state = tmp_path / "state"
    bs = BuildState(state)
    bs.record(pkgname="ww", pkgver="1", pkgrel="1", epoch="0", pkgbase="ww",
              pkgbuild_dir=tmp_path / "ww", build_mode="source_built",
              flags_string="old")
    bs.save()
    ww = _write_target(tmp_path, "ww", "pkgname=ww\npkgver=2\npkgrel=1\n")
    artifact = tmp_path / "ww" / "ww-2-1-x86_64.pkg.tar.zst"

    def fresh_build(pkgbuild_path, options=None):
        _touch_future(artifact)
        live = BuildState(state)
        live.record(pkgname="ww", pkgver="2", pkgrel="1", epoch="0",
                    pkgbase="ww", pkgbuild_dir=tmp_path / "ww",
                    build_mode="source_built", flags_string="new")
        live.save()

    def already_built(pkgbuild_path, options=None):
        raise AlreadyBuilt("ww")

    def run(fake_run, install_ok):
        env = [
            patch("sysforge.build_core.prepare_deps"),
            patch("sysforge.build.makepkg_wrapper.run", side_effect=fake_run),
            patch("sysforge.build_core.snapshot_pkg_dir",
                  side_effect=lambda d: frozenset(Path(d).glob("*.pkg.tar*"))),
            patch("sysforge.build_core.get_all_installed_packages",
                  return_value={"ww": "1-1"}),
            patch("sysforge.build_core.filter_pkgs_to_installed",
                  side_effect=lambda files, inst: (list(files), [])),
            patch("sysforge.build_core.batch_install_pkgs", return_value=install_ok),
            patch("sysforge.build_core.read_pkgname_from_file",
                  side_effect=lambda p: Path(p).name.split("-")[0]),
            patch("sysforge.build_core.get_pkgdest", return_value=None),
            patch("sysforge.primitives.cache_probe.reset_session"),
            patch("sysforge.primitives.cache_probe.emit_session_report"),
        ]
        with _ctx(env):
            return build_core.build_and_install(
                [ww], config={}, sync_source=False, state_dir=state, review="off",
            )

    assert run(fresh_build, install_ok=False).install_failed is True
    assert BuildState(state).get("ww")["pkgver"] == "1"
    assert run(already_built, install_ok=False).install_failed is True
    assert BuildState(state).get("ww")["pkgver"] == "1"

    outcome = run(already_built, install_ok=True)
    assert outcome.install_failed is False
    entry = BuildState(state).get("ww")
    assert (entry["pkgver"], entry["flags_string"]) == ("2", "new")


# ---------------------------------------------------------------------------
# 3.2.0-B21 — post-install libLLVM consumer re-verification
# ---------------------------------------------------------------------------

def _libllvm_finding():
    from sysforge.primitives.toolchain_safety import SEV_ERROR, ToolchainFinding
    return ToolchainFinding(
        SEV_ERROR, "libllvm_consumer_symbols",
        "libgallium-26.2.2.so links libLLVM.so.22.1 but imports 3 symbol(s) …",
        "rebuild it", is_brick=True,
    )


def _libllvm_env(depends, findings, checked):
    def check():
        checked.append(True)
        return findings
    return [
        patch("sysforge.build_core.read_pkgname_from_file",
              side_effect=lambda f: Path(f).name.rsplit("-", 3)[0]),
        patch("sysforge.primitives.pacman.get_package_depends",
              side_effect=lambda name, root=None: depends.get(name, [])),
        patch("sysforge.primitives.toolchain_safety.check_installed_consumer_symbols",
              side_effect=check),
    ]


def test_post_install_libllvm_check_errors_on_a_broken_consumer(tmp_path, capsys):
    checked = []
    mesa = tmp_path / "mesa-1:26.2.2-1-x86_64.pkg.tar.zst"
    with _ctx(_libllvm_env({"mesa": ["libLLVM.so=22.1-64", "libdrm"]},
                           [_libllvm_finding()], checked)):
        found = build_core._post_install_libllvm_check([mesa])
    assert checked and len(found) == 1
    text = "".join(capsys.readouterr())
    assert "libgallium-26.2.2.so" in text
    assert "pacman -U" in text


def test_post_install_libllvm_check_clean_consumer_is_silent(tmp_path, capsys):
    checked = []
    mesa = tmp_path / "mesa-1:26.2.2-1-x86_64.pkg.tar.zst"
    with _ctx(_libllvm_env({"mesa": ["llvm-libs>=22"]}, [], checked)):
        assert build_core._post_install_libllvm_check([mesa]) == []
    assert checked and "post-install" not in "".join(capsys.readouterr())


def test_post_install_libllvm_check_skips_unrelated_packages(tmp_path):
    checked = []
    htop = tmp_path / "htop-3.4.1-1-x86_64.pkg.tar.zst"
    with _ctx(_libllvm_env({"htop": ["glibc", "ncurses"]}, [_libllvm_finding()],
                           checked)):
        assert build_core._post_install_libllvm_check([htop]) == []
    assert not checked


def test_post_install_libllvm_check_runs_for_libllvm_itself(tmp_path):
    checked = []
    libs = tmp_path / "llvm-libs-22.1.8-2-x86_64.pkg.tar.zst"
    with _ctx(_libllvm_env({}, [], checked)):
        build_core._post_install_libllvm_check([libs])
    assert checked


def test_build_and_install_rechecks_libllvm_consumers_after_install(tmp_path):
    target = _make_target(tmp_path)
    artifact = target.pkgbuild_path.parent / "foo-1-1-x86_64.pkg.tar.zst"
    seen = []
    with _ctx(_patch_build_env(
        run_side_effect=lambda p, options=None: _touch_future(artifact),
        snapshot_return=frozenset({artifact}),
        install_capture=lambda paths, **_kw: True,
    ) + [patch("sysforge.primitives.abi_check.source_built_skew_findings",
               return_value=[]),
         patch("sysforge.build_core._post_install_libllvm_check",
               side_effect=lambda files: seen.append(list(files)) or [])]):
        build_core.build_and_install([target], config={}, sync_source=False)
    assert seen == [[artifact]]


def test_build_and_install_carries_layout_findings_to_the_outcome(tmp_path):
    """3.2.0-F15: findings recorded during this run's builds reach the outcome
    (for the end-of-run summary); a previous run's never do."""
    from sysforge.primitives import payload_layout

    target = _make_target(tmp_path)
    artifact = target.pkgbuild_path.parent / "foo-1-1-x86_64.pkg.tar.zst"
    payload_layout._SESSION.append("stale, from a previous run")

    def fake_run(p, options=None):
        _touch_future(artifact)
        payload_layout._SESSION.append("foo.pkg: etc/pam.d/x/y is nested")

    with _ctx(_patch_build_env(
        run_side_effect=fake_run,
        snapshot_return=frozenset({artifact}),
        install_capture=lambda paths, **_kw: True,
    ) + [patch("sysforge.primitives.abi_check.source_built_skew_findings",
               return_value=[])]):
        outcome = build_core.build_and_install([target], config={}, sync_source=False)
    assert outcome.layout_findings == ["foo.pkg: etc/pam.d/x/y is nested"]


def test_build_and_install_passes_per_target_medians_in_build_order(tmp_path):
    """3.3.0-F1: the `building` tracker gets each target's own median, in the
    order the loop ticks them (after intra-batch ordering)."""
    from sysforge.primitives.build_state import BuildState
    state = tmp_path / "state"
    bs = BuildState(state)
    bs.record("big", "1", "1", "0", "big", tmp_path / "big", build_mode="source_built")
    bs.record("small", "1", "1", "0", "small", tmp_path / "small",
              build_mode="source_built")
    bs._data["big"]["build_seconds"] = "1200,1300"
    bs._data["small"]["build_seconds"] = "30"
    bs.save()
    targets = [_make_target(tmp_path, "big"), _make_target(tmp_path, "small"),
               _make_target(tmp_path, "new")]
    seen = {}

    @contextlib.contextmanager
    def spy_tracker(total, prefix, expected=None):
        seen.update(total=total, prefix=prefix, expected=expected)
        yield progress_hooks._NoOpTick()

    with contextlib.ExitStack() as stack:
        for p in _patch_build_env(run_side_effect=lambda *a, **k: None,
                                  snapshot_return=[], install_capture=lambda f: True):
            stack.enter_context(p)
        stack.enter_context(patch.object(build_core._ui_progress, "tracker", spy_tracker))
        build_core.build_and_install(targets, config={}, sync_source=False,
                                     review="accept", state_dir=state)
    assert seen == {"total": 3, "prefix": "building", "expected": [1250, 30, None]}


def test_build_and_install_reports_a_running_tally(tmp_path):
    """4.0.0-F2: the `building` tracker hears the absolute (ok, failed)
    counts once per item, so the bar shows a failure as soon as it happens."""
    targets = [_make_target(tmp_path, n) for n in ("aa", "bb", "cc")]

    def fake_run(pkgbuild_path, options=None):
        name = pkgbuild_path.parent.name
        if name == "bb":
            raise RuntimeError("compile blew up")
        _touch_future(pkgbuild_path.parent / f"{name}-1-1-x86_64.pkg.tar.zst")

    events = []

    class SpyTick:
        def __call__(self, label):
            events.append(("tick", label))

        def note(self, text):
            pass

        def resume(self):
            pass

        def tally(self, ok, failed):
            events.append(("tally", ok, failed))

    @contextlib.contextmanager
    def spy_tracker(total, prefix, expected=None):
        yield SpyTick()

    with contextlib.ExitStack() as stack:
        for p in _patch_build_env(run_side_effect=fake_run, snapshot_return=frozenset(),
                                  install_capture=lambda paths, **_kw: True):
            stack.enter_context(p)
        stack.enter_context(patch("sysforge.build_core._record_build_failure"))
        stack.enter_context(patch.object(build_core._ui_progress, "tracker", spy_tracker))
        outcome = build_core.build_and_install(targets, config={}, sync_source=False)
    assert outcome.failed_pkgs == ["bb"]
    assert events == [
        ("tick", "aa"), ("tally", 1, 0),
        ("tick", "bb"), ("tally", 1, 1),
        ("tick", "cc"), ("tally", 2, 1),
    ]


def test_merge_outcomes_merges_review_fields():
    a = build_core.BuildOutcome(review_refused={"x": "r"}, review_accepted=["y"])
    b = build_core.BuildOutcome(review_refused={"z": "r"}, review_accepted=["w"])
    m = build_core.merge_outcomes(a, b)
    assert m.review_refused == {"x": "r", "z": "r"} and m.review_accepted == ["y", "w"]
    m = build_core.merge_outcomes(build_core.BuildOutcome(dep_failed={"x": "r"}),
                                  build_core.BuildOutcome(dep_failed={"z": "r"}))
    assert m.dep_failed == {"x": "r", "z": "r"}


def test_merge_outcomes_concatenates_in_pass_order_and_shares_phase_records():
    """3.1.0-B12: two sequential passes report as one."""
    from sysforge.build_core import BuildOutcome, merge_outcomes
    shared = []
    a = BuildOutcome(built_pkgs=["llvm"], built_pkg_files=[Path("l.pkg")],
                     not_installed={"x": "why"}, phase_records=shared)
    b = BuildOutcome(built_pkgs=["foo"], failed_pkgs=["bar"], install_failed=True,
                     phase_records=shared)
    m = merge_outcomes(a, b)
    assert m.built_pkgs == ["llvm", "foo"] and m.failed_pkgs == ["bar"]
    assert m.built_pkg_files == [Path("l.pkg")] and m.not_installed == {"x": "why"}
    assert m.install_failed and not m.aborted and m.phase_records is shared


# ---------------------------------------------------------------------------
# 3.4.0-F1 — makepkg never escalates; sysforge holds sudo for the whole build
# ---------------------------------------------------------------------------

def test_install_missing_repo_deps_excludes_members_and_aur(tmp_path):
    deps = ["cmake", "llvm-libs", "aurthing"]
    with patch("sysforge.build_core.collect_builddeps", return_value=deps), \
         patch("sysforge.build_core.filter_missing_deps", side_effect=lambda d: list(d)), \
         patch("sysforge.build_core.repo_packages",
               side_effect=lambda d: {n for n in d if n != "aurthing"}), \
         patch("sysforge.build_core.batch_install_makedeps") as inst:
        build_core.install_missing_repo_deps(
            [tmp_path / "PKGBUILD"], exclude=frozenset({"llvm-libs"}))
    inst.assert_called_once_with(["cmake"])


def test_build_and_install_authenticates_once_and_keeps_sudo_warm(tmp_path, monkeypatch):
    from sysforge.primitives import sudo_session
    events = []
    monkeypatch.setattr(build_core.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(sudo_session, "authenticate", lambda: events.append("auth") or True)

    @contextlib.contextmanager
    def fake_keepalive(*, tag, enabled=True):
        events.append(f"keepalive+{tag}")
        yield
        events.append("keepalive-")

    monkeypatch.setattr(sudo_session, "keepalive", fake_keepalive)
    target = _make_target(tmp_path)
    with contextlib.ExitStack() as stack:
        for p in _patch_build_env(run_side_effect=lambda *a, **k: events.append("build"),
                                  snapshot_return=[], install_capture=lambda f: True):
            stack.enter_context(p)
        stack.enter_context(patch("sysforge.build_core.prepare_deps",
                                  side_effect=lambda *a, **k: events.append("deps") or True))
        build_core.build_and_install([target], config={}, sync_source=False,
                                     review="off", state_dir=tmp_path / "state")
    assert events[:3] == ["auth", "keepalive+BUILD", "deps"]
    assert "build" in events and events[-1] == "keepalive-"


def test_build_and_install_refused_sudo_builds_nothing(tmp_path, monkeypatch):
    from sysforge.primitives import sudo_session
    monkeypatch.setattr(build_core.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(sudo_session, "authenticate", lambda: False)
    built = []
    target = _make_target(tmp_path)
    with contextlib.ExitStack() as stack:
        for p in _patch_build_env(run_side_effect=lambda *a, **k: built.append(1),
                                  snapshot_return=[], install_capture=lambda f: True):
            stack.enter_context(p)
        with pytest.raises(RuntimeError, match="nothing was built or installed"):
            build_core.build_and_install([target], config={}, sync_source=False,
                                         review="off", state_dir=tmp_path / "state")
    assert built == []


def test_build_and_install_as_root_never_touches_sudo(tmp_path, monkeypatch):
    from sysforge.primitives import sudo_session
    monkeypatch.setattr(build_core.os, "geteuid", lambda: 0)
    monkeypatch.setattr(sudo_session, "authenticate",
                        lambda: (_ for _ in ()).throw(AssertionError("authenticated as root")))
    target = _make_target(tmp_path)
    with contextlib.ExitStack() as stack:
        for p in _patch_build_env(run_side_effect=lambda *a, **k: None,
                                  snapshot_return=[], install_capture=lambda f: True):
            stack.enter_context(p)
        build_core.build_and_install([target], config={}, sync_source=False,
                                     review="off", state_dir=tmp_path / "state")


def test_post_install_mesa_smoke_passes_installed_names(monkeypatch, tmp_path):
    from sysforge import build_core
    from sysforge.primitives import mesa_smoke
    seen = {}
    monkeypatch.setattr(build_core, "read_pkgname_from_file",
                        lambda f: {"a.pkg": "mesa", "b.pkg": "vulkan-swrast"}.get(f))
    monkeypatch.setattr(mesa_smoke, "post_install",
                        lambda changed, state_dir: seen.update(changed=changed, sd=state_dir))
    build_core._post_install_mesa_smoke(["a.pkg", "b.pkg"], tmp_path)
    assert seen == {"changed": {"mesa", "vulkan-swrast"}, "sd": tmp_path}


def test_post_install_mesa_smoke_noop_without_files(monkeypatch):
    from sysforge import build_core
    from sysforge.primitives import mesa_smoke
    monkeypatch.setattr(mesa_smoke, "post_install", lambda *a: pytest.fail("must not run"))
    build_core._post_install_mesa_smoke([], None)


def test_build_and_install_rejects_an_unknown_review_mode(tmp_path):
    """A stale caller passing the removed "auto" mode must fail loudly, not
    silently run with the gate off."""
    with pytest.raises(ValueError, match="review"):
        build_core.build_and_install(
            [_make_target(tmp_path)], config={}, sync_source=False, review="auto")


def test_record_build_failure_without_state_dir_uses_the_resolved_one(state_dir):
    """The toolchain's consumer rebuild passes no state_dir: the failure still
    lands in the resolved state dir instead of ``Path(None)`` raising."""
    from sysforge.primitives.build_state import BuildState
    target = SimpleNamespace(pkgbase="linux-tools", pkgbuild_ver="7.2.11-1")
    build_core._record_build_failure(None, target, RuntimeError("makepkg failed"))
    assert "linux-tools" in BuildState(state_dir).all_failures()


def test_stage_owned_target_builds_under_its_owner(tmp_path):
    """3.5.0-B63: an `update --include-stage-owned` rebuild records the owner,
    so drift replays it the way it was built."""
    target = _make_target(tmp_path, pkgbase="linux-custom")
    target.owner_stage = "kernel"
    opts, _outcome = _run_one(target)
    assert opts.owner_stage == "kernel"
    (tmp_path / "p").mkdir()
    plain = _make_target(tmp_path / "p", pkgbase="foo")
    opts, _outcome = _run_one(plain)
    assert opts.owner_stage is None

# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""
update's phases as functions of an ``UpdateRun`` (3.2.0-F3).

Each phase is exercised by constructing the run record directly — the point of
making the phases functions — instead of driving the whole verb through
``update_scenario``, which ``tests/test_update.py`` already does end to end.
"""
from argparse import Namespace
from pathlib import Path

import pytest

from sysforge.update import command as update
from sysforge.primitives import install_reconcile, linkage, pacman, repair_queue
from sysforge.primitives.abi_check import AbiFinding
from sysforge.primitives.build_state import BuildState
from sysforge.primitives.linkage import LibChange
from sysforge.update.command import UpdateRun
from sysforge.update.result import _UpdateResult


def _run(tmp_path, **args) -> UpdateRun:
    run = UpdateRun(args=Namespace(**args))
    run.state_dir = tmp_path
    run.bs = BuildState(tmp_path)
    run.unified_log_path = tmp_path / "sysforge-update.log"
    return run


def _result(pkgbase, action="UP_TO_DATE", path=Path("/x/PKGBUILD")):
    return _UpdateResult(pkgbase=pkgbase, pkgnames=[pkgbase], action=action,
                         installed_ver="1-1", pkgbuild_ver="1-1", pkgbuild_path=path)


def test_body_is_the_ordered_phase_list():
    assert [p.__name__ for p in update._PHASES] == [
        "_phase_init", "_phase_sysupgrade_preview", "_phase_assemble", "_phase_llvm_preflight",
        "_phase_source_sync", "_phase_version_check", "_phase_summary",
        "_phase_toolchain_drift", "_phase_flag_drift", "_phase_plan", "_phase_review",
        "_phase_confirm", "_phase_sysupgrade", "_phase_recheck", "_phase_build",
        "_phase_install_and_report",
    ]


def test_body_stops_at_the_first_phase_returning_an_exit_code(monkeypatch):
    seen = []

    def phase(rc):
        def _p(run):
            seen.append(rc)
            return rc
        return _p

    monkeypatch.setattr(update, "_PHASES", (phase(None), phase(3), phase(None)))
    assert update._cmd_update_body(Namespace()) == 3
    assert seen == [None, 3]


def test_summary_phase_resolves_drift_axes(tmp_path, monkeypatch):
    monkeypatch.setattr(update.summary, "_print_summary", lambda *a, **k: None)
    monkeypatch.setattr(update, "load_sysforge_toml", lambda: {})
    run = _run(tmp_path, rebuild_on_drift=True)
    assert update._phase_summary(run) is None
    assert run._rebuild_tc_drift and run._rebuild_fl_drift


def test_toolchain_drift_phase_flags_a_variant_change(tmp_path):
    run = _run(tmp_path)
    run.bs.record("foo", "1", "1", "0", "foo", tmp_path, build_mode="source_built",
                  toolchain_variant="stock_llvm")
    run.active_variant = "pgo_llvm"
    run.results = [_result("foo"), _result("bar")]
    assert update._phase_toolchain_drift(run) is None
    assert [(pb, rv) for pb, rv, _ in run.drifted] == [("foo", "stock_llvm")]


def test_toolchain_drift_phase_is_silent_without_a_toolchain_stage(tmp_path):
    run = _run(tmp_path)
    run.active_variant = "system"
    run.results = [_result("foo")]
    update._phase_toolchain_drift(run)
    assert run.drifted == []


def test_plan_phase_dry_run_gate_ends_the_run(tmp_path):
    run = _run(tmp_path, dry_run=True)
    assert update._phase_plan(run) == 0


def test_plan_phase_promotes_toolchain_drift_when_opted_in(tmp_path):
    run = _run(tmp_path)
    run._rebuild_tc_drift = True
    run.results = [_result("foo"), _result("bar")]
    run.drifted = [("foo", "stock_llvm", "different variant")]
    assert update._phase_plan(run) is None
    foo, bar = run.results
    assert (foo.action, foo.force_rebuild) == ("NEEDS_REBUILD", True)
    assert bar.action == "UP_TO_DATE"
    assert run.promoted == {"foo": "toolchain drifted"}
    assert [r.pkgbase for r in run.to_build] == ["foo"]


def test_dry_run_lists_flag_drift_promotions(tmp_path):
    """3.5.0-B5: --dry-run used to return before promotions."""
    run = _run(tmp_path, dry_run=True)
    run._rebuild_fl_drift = True
    run.results = [_result("foo")]
    run.flag_drifted = [("foo", ["  CFLAGS: a → b"])]
    assert update._phase_plan(run) == 0
    assert run.results[0].action == "NEEDS_REBUILD"
    assert run.promoted == {"foo": "flags drifted"}


def test_build_phase_nothing_to_rebuild_ends_the_run(tmp_path, capsys):
    run = _run(tmp_path)
    run.results = [_result("foo")]
    assert update._phase_plan(run) is None
    assert update._phase_build(run) == 0
    assert "Nothing to rebuild." in capsys.readouterr().out


def test_failure_exit_code_counts_review_refusals():
    assert update._failure_exit_code(failed_pkgs=[], review_refused={"x": "r"}) == 1
    assert update._failure_exit_code(failed_pkgs=[]) == 0


def _plan_run(tmp_path, monkeypatch, *, tty=True, **args):
    run = _run(tmp_path, **args)
    run.plan = update.plan.Plan(
        posture="P", rows=(update.plan.PlanRow("rebuild", "foo", "1 → 2"),))
    monkeypatch.setattr("sys.stdin.isatty", lambda: tty)
    monkeypatch.setattr("sys.stdout.isatty", lambda: tty)
    return run


def test_confirm_yes_continues(tmp_path, monkeypatch):
    run = _plan_run(tmp_path, monkeypatch)
    monkeypatch.setattr("builtins.input", lambda *a: "")
    assert update._phase_confirm(run) is None


def test_the_plan_has_build_times_and_confirm_remembers_whose(tmp_path, monkeypatch, capsys):
    """4.2.0-F8: the build step repeats the times only for a changed list."""
    run = _plan_run(tmp_path, monkeypatch)
    run.bs.record("foo", "1", "1", "0", "foo", tmp_path, build_mode="source_built",
                  build_seconds=150)
    run.to_build = [_result("foo", action="NEEDS_REBUILD")]
    run.plan = update._build_run_plan(run)
    monkeypatch.setattr("builtins.input", lambda *a: "")
    assert update._phase_confirm(run) is None
    assert "Estimated build time: ~2m" in "".join(capsys.readouterr())
    assert run.timed_bases == {"foo"}
    run.install_only = True  # nothing compiles
    assert update._build_run_plan(run).rows[0].seconds is None


def test_confirm_no_ends_with_nothing_changed(tmp_path, monkeypatch, capsys):
    run = _plan_run(tmp_path, monkeypatch)
    monkeypatch.setattr("builtins.input", lambda *a: "n")
    assert update._phase_confirm(run) == 0
    assert "Nothing changed." in capsys.readouterr().out


def test_confirm_eof_is_no(tmp_path, monkeypatch):
    run = _plan_run(tmp_path, monkeypatch)
    def _eof(*a):
        raise EOFError
    monkeypatch.setattr("builtins.input", _eof)
    assert update._phase_confirm(run) == 0


def _never_prompt(monkeypatch):
    monkeypatch.setattr("builtins.input",
                        lambda *a: (_ for _ in ()).throw(AssertionError("prompted")))


def test_confirm_skipped_without_terminal(tmp_path, monkeypatch):
    run = _plan_run(tmp_path, monkeypatch, tty=False)
    _never_prompt(monkeypatch)
    assert update._phase_confirm(run) is None


def test_confirm_skipped_when_stdout_piped(tmp_path, monkeypatch):
    run = _plan_run(tmp_path, monkeypatch)
    monkeypatch.setattr("sys.stdout.isatty", lambda: False)
    _never_prompt(monkeypatch)
    assert update._phase_confirm(run) is None


def test_confirm_skipped_by_yes_and_config(tmp_path, monkeypatch):
    _never_prompt(monkeypatch)
    assert update._phase_confirm(_plan_run(tmp_path, monkeypatch, yes=True)) is None
    run = _plan_run(tmp_path, monkeypatch)
    run.build_cfg = {"confirm_plan": False}
    assert update._phase_confirm(run) is None


def test_confirm_skipped_for_an_empty_plan(tmp_path, monkeypatch):
    run = _plan_run(tmp_path, monkeypatch)
    run.plan = update.plan.Plan(posture="P", rows=())
    _never_prompt(monkeypatch)
    assert update._phase_confirm(run) is None


def test_every_question_comes_before_the_first_change():
    """4.1.0-F9: review, then confirm, then the system upgrade, then builds."""
    names = [p.__name__ for p in update._PHASES]
    order = ["_phase_plan", "_phase_review", "_phase_confirm", "_phase_sysupgrade",
             "_phase_recheck", "_phase_build"]
    assert [n for n in names if n in order] == order


def test_source_sync_phase_picks_up_rpc_versions_recorded_this_run(tmp_path, monkeypatch):
    """3.5.0-B108: a split pkgbase first resolved by this run's RPC (through a
    member pkgname) is usable by the version check now, not one run later."""
    from types import SimpleNamespace
    run = _run(tmp_path)
    run.rpc_version_by_base = {"htop": "3.3-1"}
    cache = {"htop": {"rpc_version": "3.3-1"},
             "lib32-libdbusmenu": {"rpc_version": "16.04.0-6"}}
    monkeypatch.setattr(update.sync, "_sync_sources", lambda *a: {})
    monkeypatch.setattr(update, "get_scheduler",
                        lambda: SimpleNamespace(cache=SimpleNamespace(all=lambda: cache)))
    assert update._phase_source_sync(run) is None
    assert run.rpc_version_by_base == {"htop": "3.3-1", "lib32-libdbusmenu": "16.04.0-6"}


# 3.5.0-B125: a package built on the other family on purpose records that
# family's variant; drift skips it only while the config still picks it.

@pytest.mark.parametrize("recorded, active, wanted_cc, drifts", [
    ("gcc", "pgo_llvm", "gcc", False),         # row keeps it on gcc
    ("gcc", "pgo_llvm", "clang", True),        # one-off --toolchain gcc
    ("stock_llvm", "gcc", "clang", False),     # row keeps it on llvm
    ("stock_llvm", "gcc", "gcc", True),        # one-off --toolchain llvm
    ("stock_llvm", "pgo_llvm", "clang", True),  # same family, new toolchain
    ("gcc", "pgo_llvm", None, True),           # PKGBUILD gone: report as before
])
def test_toolchain_drift_phase_honours_a_deliberate_other_family(
        tmp_path, monkeypatch, recorded, active, wanted_cc, drifts):
    monkeypatch.setattr(update, "load_conflict_groups", lambda: {})
    monkeypatch.setattr(update, "current_compiler", lambda *a: wanted_cc)
    run = _run(tmp_path)
    run.bs.record("foo", "1", "1", "0", "foo", tmp_path, build_mode="source_built",
                  toolchain_variant=recorded)
    run.active_variant = active
    run.results = [_result("foo")]
    update._phase_toolchain_drift(run)
    assert bool(run.drifted) is drifts


# 3.5.0-B145: the sandbox builds a Rust package with Arch's rust, and so with
# the repo LLVM, and records that as a `sandbox|` fingerprint. While the next
# build would do the same, a host toolchain change cannot reach it: rebuilding
# would record the same thing, so it is not drift.

_SANDBOX_FP = "sandbox|clang|size=1|mtime=2|libllvm=3:4"


@pytest.mark.parametrize("fingerprint, active, repo_compiler, drifts", [
    (_SANDBOX_FP, "pgo_llvm", True, False),    # Rust in the sandbox, as before
    (_SANDBOX_FP, "stock_llvm", True, False),  # same variant, other fingerprint
    (_SANDBOX_FP, "pgo_llvm", False, True),    # sandbox off now / no repo rust
    (_SANDBOX_FP, "pgo_llvm", None, True),     # PKGBUILD gone: report as before
    ("/usr/bin/clang|size=9", "pgo_llvm", True, True),  # a host build: unchanged
])
def test_toolchain_drift_phase_skips_a_repo_compiler_sandbox_build(
        tmp_path, monkeypatch, fingerprint, active, repo_compiler, drifts):
    monkeypatch.setattr(update, "load_conflict_groups", lambda: {})
    monkeypatch.setattr(update, "current_compiler", lambda *a: "clang")
    monkeypatch.setattr(update, "builds_with_repo_compiler", lambda *a: repo_compiler)
    run = _run(tmp_path)
    run.bs.record("foo-git", "1", "1", "0", "foo-git", tmp_path,
                  build_mode="source_built", toolchain_variant="stock_llvm",
                  toolchain_fingerprint=fingerprint)
    run.active_variant = active
    run.active_fingerprint = "/usr/bin/clang|size=7"
    run.results = [_result("foo-git")]
    update._phase_toolchain_drift(run)
    assert bool(run.drifted) is drifts


# --- the library forecast (4.1.0-F9) ------------------------------------------

_CHANGE = LibChange("libfoo.so", "3", "4")


def test_forecast_rebuild_is_planned_and_names_the_library(tmp_path):
    run = _run(tmp_path)
    run.results = [_result("foo"), _result("bar")]
    run.lib_changes = {"foo": [_CHANGE]}
    assert update._phase_plan(run) is None
    assert [r.pkgbase for r in run.to_build] == ["foo"]
    text = "\n".join(update.plan.render_plan(run.plan))
    assert update.FORECAST_REASON in text and "libfoo.so 3" in text


def test_forecast_rebuilds_a_vcs_package_without_devel(tmp_path):
    """4.1.0-B15: its verdict is DEVEL, with no PKGBUILD path."""
    (tmp_path / "PKGBUILD").write_text("")
    run = _run(tmp_path)
    run.results = [_result("foo-git", action="DEVEL", path=None)]
    run.pkgbase_entry = {"foo-git": {"pkgbuild_dir": str(tmp_path)}}
    run.lib_changes = {"foo-git": [_CHANGE]}
    update._phase_plan(run)
    assert [r.pkgbuild_path for r in run.to_build] == [tmp_path / "PKGBUILD"]


@pytest.mark.parametrize("broken, built", [({"foo-git": []}, ["foo-git"]), ({}, [])])
def test_a_forecast_is_checked_after_the_upgrade(tmp_path, monkeypatch, broken, built):
    monkeypatch.setattr(linkage, "broken_packages", lambda names: broken)
    run = _run(tmp_path)
    r = _result("foo-git", action="NEEDS_REBUILD")
    run.results = run.to_build = [r]
    run.promoted = {"foo-git": update.FORECAST_REASON}
    run.forecast_bases = {"foo-git": "DEVEL"}
    update._phase_recheck(run)
    assert [x.pkgbase for x in run.to_build] == built
    assert r.action == ("NEEDS_REBUILD" if built else "DEVEL")


def test_recheck_does_not_bring_back_a_skipped_package(tmp_path):
    run = _run(tmp_path)
    run.results = [_result("foo", action="NEEDS_REBUILD")]
    run.to_build = []
    run.early_review.review_skipped = ["foo"]
    update._phase_recheck(run)
    assert run.to_build == []


def test_declining_keeps_the_linkage_flag(tmp_path, monkeypatch):
    """The pass before the confirmation reads the sentinel and leaves it."""
    (install_reconcile.SENTINEL_DIR).mkdir(parents=True, exist_ok=True)
    flag = install_reconcile.SENTINEL_DIR / "linkage"
    flag.write_text("2026-12-20T22:12:54Z\nfoo\n")
    monkeypatch.setattr(linkage, "broken_packages", lambda names, **k: {"foo": [AbiFinding(
        so="x", kind="missing_needed", message="m", soname="libgone.so.1")]})
    monkeypatch.setattr(pacman, "get_all_package_files", lambda: {"foo": []})
    run = _run(tmp_path)
    run.results = [_result("foo")]
    update._phase_plan(run)
    assert [r.pkgbase for r in run.to_build] == ["foo"] and flag.exists()
    update._phase_recheck(run)
    assert [r.pkgbase for r in run.to_build] == ["foo"] and not flag.exists()
    # The flag moved to the queue, which its working rebuild clears.
    assert repair_queue.pending(run.state_dir).keys() == {"foo"}

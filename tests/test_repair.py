# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""The shared repair, its command and its queue (4.2.0-F2, F3, F6)."""
from __future__ import annotations

from pathlib import Path

import pytest
from cli_args import cli_args

from sysforge import build_core, repair_core
from sysforge.build_core import BuildOutcome
from sysforge.primitives import deep_scan, install_reconcile, linkage, pacman, prompt, repair_queue
from sysforge.primitives.abi_check import AbiFinding
from sysforge.primitives.build_state import BuildState
from sysforge.repair_cmd import RepairVerb

_GONE = AbiFinding(so="/usr/bin/x", kind="missing_needed", message="m", soname="libgone.so.1")


@pytest.fixture
def system(tmp_path, monkeypatch):
    """Two foreign packages: ``ours`` sysforge built, ``theirs`` it did not.
    ``system.broken`` is what the scan finds."""
    class System:
        state = tmp_path / "state"
        broken: set[str] = {"ours", "theirs"}
        built: list = []
        outcome = BuildOutcome()
    s = System()
    s.built = []
    for name in ("ours", "theirs"):
        d = tmp_path / "src" / name
        d.mkdir(parents=True)
        (d / "PKGBUILD").write_text(f"pkgname={name}\npkgver=1\npkgrel=1\n")
    bs = BuildState(s.state)
    bs.record("ours", "1", "1", "0", "ours", tmp_path / "src/ours", build_mode="source_built")
    bs.save()
    monkeypatch.setattr(install_reconcile, "SENTINEL_DIR", tmp_path / "sentinels")
    monkeypatch.setattr(pacman, "get_all_package_files", lambda: {"ours": [], "theirs": []})
    monkeypatch.setattr(pacman, "get_all_package_fields", lambda *a: {
        n: {"%BASE%": [n]} for n in ("ours", "theirs")})
    monkeypatch.setattr(pacman, "get_all_installed_packages",
                        lambda: {"ours": "1-1", "theirs": "1-1"})
    monkeypatch.setattr(linkage, "scope_packages", lambda: {"ours", "theirs"})
    monkeypatch.setattr(linkage, "broken_packages", lambda names, **k: {
        n: [_GONE] for n in names if n in s.broken})
    monkeypatch.setattr("sysforge.primitives.config.find_pkgbuild",
                        lambda name, config: tmp_path / "src" / name / "PKGBUILD")

    def build(targets, **kwargs):
        s.built.append(({t.pkgbase: t for t in targets}, kwargs))
        s.broken = s.broken - {n for t in targets for n in t.pkgnames} | s.stay_broken
        return s.outcome
    s.stay_broken = set()
    monkeypatch.setattr(build_core, "build_and_install", build)
    return s


def _repair(system, *argv):
    verb = RepairVerb()
    args = cli_args("repair", *argv, state_dir=str(system.state))
    pre = verb.pre_check(args)
    if pre.blocker:
        return pre.exit_code
    return 0 if pre.skip_reason else verb.execute(args, pre).exit_code


def test_a_package_another_tool_installed_stays_with_it(system):
    assert _repair(system, "--yes") == 0
    [(targets, kwargs)] = system.built
    assert targets["ours"].adopt and not targets["theirs"].adopt
    # The version is unchanged, so only a forced build compiles.
    assert all(t.force_rebuild for t in targets.values())
    assert kwargs["sync_source"] is True


def test_only_the_named_package_is_repaired(system):
    assert _repair(system, "theirs", "--yes", "--no-update") == 0
    [(targets, kwargs)] = system.built
    assert set(targets) == {"theirs"} and kwargs["sync_source"] is False


def test_a_package_still_broken_after_the_rebuild_fails_the_run(system, capsys):
    system.stay_broken = {"theirs"}
    assert _repair(system, "--yes") == 1
    out = "".join(capsys.readouterr())
    assert "still broken: theirs: /usr/bin/x needs libgone.so.1" in out
    assert repair_queue.pending(system.state).keys() == {"theirs"}


def test_a_failed_build_fails_the_run(system):
    system.outcome = BuildOutcome(failed_pkgs=["ours"])
    assert _repair(system, "--yes") == 1


def test_dry_run_builds_nothing_and_keeps_the_queue(system):
    repair_queue.add(system.state, {"theirs": "why", "fixed": "why"})
    assert _repair(system, "--dry-run") == 1
    assert not system.built
    assert repair_queue.pending(system.state).keys() == {"theirs", "fixed"}


def test_nothing_broken_empties_the_queue(system, capsys):
    system.broken = set()
    repair_queue.add(system.state, {"theirs": "why"})
    assert _repair(system) == 0
    assert "No package sysforge can rebuild is broken" in "".join(capsys.readouterr())
    assert repair_queue.pending(system.state) == {}


def test_without_a_terminal_it_needs_yes(system, monkeypatch):
    monkeypatch.setattr(prompt, "is_interactive", lambda: False)
    assert _repair(system) == 2
    assert not system.built


def test_a_name_that_is_not_installed_is_refused(system):
    assert _repair(system, "nope", "--yes") == 1


def test_a_stage_s_package_is_left_to_the_stage(system, tmp_path):
    bs = BuildState(system.state)
    bs.record("ours", "1", "1", "0", "ours", tmp_path / "src/ours",
              build_mode="source_built", owner_stage="toolchain")
    bs.save()
    plan = repair_core.plan(["ours"], state_dir=system.state, config={})
    assert plan.targets == [] and "sysforge run toolchain" in plan.impossible["ours"]


def test_a_package_without_a_pkgbuild_is_named(system, monkeypatch):
    def missing(name, config):
        raise FileNotFoundError("searched everywhere")
    monkeypatch.setattr("sysforge.primitives.config.find_pkgbuild", missing)
    assert _repair(system, "theirs", "--yes") == 1
    assert not system.built


def test_a_repair_installs_only_the_split_members_present(system, tmp_path, monkeypatch):
    (tmp_path / "src/theirs/PKGBUILD").write_text(
        "pkgbase=theirs\npkgname=(theirs theirs-extra)\npkgver=1\npkgrel=1\n")
    plan = repair_core.plan(["theirs"], state_dir=system.state, config={})
    assert plan.targets[0].pkgnames == ["theirs"]


# -- the queue ---------------------------------------------------------------

def _flag(tmp_path, *names):
    d = tmp_path / "sentinels"
    d.mkdir(exist_ok=True)
    (d / "linkage").write_text("2026-12-27T00:00:00Z\n" + "\n".join(names) + "\n\n")


def test_the_queue_joins_the_hook_s_flags_and_doctor_s(system, tmp_path):
    _flag(tmp_path, "a")
    assert repair_queue.add(system.state, {"a": "x", "b": 'needs "q"\nz'}) == ["b"]
    assert repair_queue.pending(system.state) == {"a": "x", "b": 'needs "q" z'}


def test_settling_keeps_a_flag_the_check_did_not_cover(system, tmp_path):
    _flag(tmp_path, "a", "b", "c")
    repair_queue.settle(system.state, ["a", "b"], {"b": "still"})
    assert not (tmp_path / "sentinels/linkage").exists()
    assert repair_queue.pending(system.state) == {
        "b": "still", "c": repair_queue.HOOK_REASON}


def test_an_unwritable_queue_keeps_the_hook_s_flags(system, tmp_path, monkeypatch):
    _flag(tmp_path, "a")

    def refuse(*a):
        raise PermissionError("no")
    monkeypatch.setattr(repair_queue, "_save", refuse)
    # A flag still broken has to move to the file, which can't be written.
    repair_queue.settle(system.state, ["a"], {"a": "still"})
    assert (tmp_path / "sentinels/linkage").exists()


def test_a_corrupt_queue_counts_as_empty(system):
    system.state.mkdir(exist_ok=True)
    (system.state / repair_queue.FILE_NAME).write_text("[queued")
    assert repair_queue.pending(system.state) == {}


def test_build_takes_a_working_package_off_the_queue_and_names_the_rest(system, capsys):
    system.broken = {"theirs"}
    repair_queue.add(system.state, {"ours": "x", "theirs": "y"})
    repair_core.settle_after_build(system.state, ["ours"])
    assert repair_queue.pending(system.state).keys() == {"theirs"}
    assert "Still broken: theirs" in "".join(capsys.readouterr())


# -- the plain build ---------------------------------------------------------

@pytest.mark.parametrize("cc", ["gcc", "clang"])
def test_a_plain_build_gets_no_profile_group_or_record(tmp_path, monkeypatch, cc):
    from sysforge.build import makepkg_wrapper as mw
    pkgbuild = tmp_path / "foo" / "PKGBUILD"
    pkgbuild.parent.mkdir()
    pkgbuild.write_text("pkgname=foo\npkgver=1\npkgrel=1\narch=(any)\ngroups=(theirs)\n")
    monkeypatch.setattr(mw, "load_config", lambda config_paths=None: {
        "defaults": {"profile": "p", "append_groups": ["sf-build"]},
        "profiles": {"p": {"CC": cc, "CFLAGS": "-O3", "build_mode": "source_built"}},
        "rules": []})
    seen = {}

    def run_build(path, profile, config, groups, **kw):
        seen.update(profile=profile, groups=groups, **kw)
    monkeypatch.setattr(mw, "_run_build", run_build)
    recorded = []
    monkeypatch.setattr(mw, "_record_build_state", lambda *a, **k: recorded.append(a))
    for name in ("import_pgp_keys", "run_dep_analysis"):
        monkeypatch.setattr(mw, name, lambda *a, **k: None)
    mw.run(pkgbuild, options=mw.BuildOptions(update=False, pkg_log=False, adopt=False))
    assert seen["profile"] == {} and seen["groups"] == ["theirs"]
    assert seen["host_patches"] is False and recorded == []
    mw.run(pkgbuild, options=mw.BuildOptions(update=False, pkg_log=False))
    assert seen["profile"]["CC"] == cc and "sf-build" in seen["groups"] and len(recorded) == 1


def test_a_plain_build_s_failure_is_not_recorded(tmp_path):
    for adopt in (False, True):
        build_core._record_build_failure(
            tmp_path, build_core.BuildTarget("foo", ["foo"], Path("/x"), adopt=adopt), "boom")
        assert ("foo" in BuildState(tmp_path).all_failures()) is adopt


# --- the background build (4.2.0-F5) -------------------------------------------

@pytest.fixture
def background(system, tmp_path, monkeypatch):
    """``ours`` can be prepared: reviewed, unchanged, nothing missing. The
    engine stub writes the package file it would build."""
    from sysforge.primitives import build_sandbox, git_ops, pkgbuild_review, prepared_repairs
    from sysforge.primitives import flag_drift, vcs_pkgver
    system.broken = {"ours"}
    system.head = "a" * 40
    bs = BuildState(system.state)
    bs.set_reviewed("ours", system.head)
    bs.save()
    monkeypatch.setattr(prepared_repairs.paths, "USER_STATE_DIR", tmp_path / "user")
    monkeypatch.setattr(pkgbuild_review, "head_commit", lambda d: system.head)
    monkeypatch.setattr(git_ops, "has_uncommitted_edits", lambda d: False)
    monkeypatch.setattr(vcs_pkgver, "why_source_can_move", lambda d, sha: None)
    monkeypatch.setattr(flag_drift, "current_sandboxed", lambda *a: False)
    monkeypatch.setattr(build_sandbox, "get_policy",
                        lambda: build_sandbox.SandboxPolicy(enabled=False))
    monkeypatch.setattr(pacman, "filter_missing_deps", lambda deps: [])
    monkeypatch.setattr(pacman, "read_pkgname_from_file", lambda p: "ours")
    monkeypatch.setattr(pacman, "read_pkg_replaces_from_file", lambda p: set())
    monkeypatch.setattr(deep_scan, "broken_archives", lambda files: {})
    system.file = tmp_path / "ours-1-1-any.pkg.tar.zst"
    system.engine = {}

    def build(targets, **kwargs):
        system.engine = kwargs
        system.built.append(({t.pkgbase: t for t in targets}, kwargs))
        system.file.write_text("built")
        return BuildOutcome(built_pkgs=["ours"], built_pkg_files=[system.file])
    monkeypatch.setattr(build_core, "build_and_install", build)
    system.installed = []

    def install(files, **kwargs):
        system.installed += files
        system.broken = set()
        return files, {}
    monkeypatch.setattr(build_core, "install_built", install)
    return system


def _run(system, *flags) -> int:
    verb = RepairVerb()
    args = cli_args("repair", *flags, "--state-dir", str(system.state))
    pre = verb.pre_check(args)
    assert not pre.blocker, pre.blocker
    return verb.execute(args, pre).exit_code


def test_prepare_builds_and_repair_installs_it(background, monkeypatch):
    from sysforge.primitives import prepared_repairs
    assert _run(background, "--prepare") == 0
    assert background.installed == []
    assert background.engine["install"] is False and background.engine["sync_source"] is False
    assert background.engine["extra_flags"] == ["--holdver"]
    assert _run(background, "--yes") == 0
    assert background.installed == [background.file] and len(background.built) == 1
    assert prepared_repairs.load() == {}


def test_a_second_prepare_keeps_the_first_build(background):
    _run(background, "--prepare")
    assert _run(background, "--prepare") == 0 and len(background.built) == 1


@pytest.mark.parametrize("spoil", ["file", "version", "unfit"])
def test_a_prepared_build_that_no_longer_fits_is_built_again(background, monkeypatch, spoil):
    _run(background, "--prepare")
    if spoil == "file":
        background.file.write_text("replaced")
    elif spoil == "version":
        monkeypatch.setattr(pacman, "get_all_installed_packages", lambda: {"ours": "2-1"})
    else:
        monkeypatch.setattr(deep_scan, "broken_archives", lambda files: {"ours": [_GONE]})
    background.stay_broken = set()
    _run(background, "--yes")
    assert background.installed == [] and len(background.built) == 2


def _not_prepared(system) -> str:
    from sysforge.primitives import prepared_repairs
    assert _run(system, "--prepare") == 1
    assert system.installed == []
    [prep] = prepared_repairs.load().values()
    assert not prep.files
    return prep.why_not


def test_only_the_accepted_source_is_prepared(background, monkeypatch):
    from sysforge.primitives import git_ops, vcs_pkgver
    background.head = "b" * 40
    assert "changed since you last reviewed" in _not_prepared(background)
    background.head = "a" * 40
    with monkeypatch.context() as m:
        m.setattr(git_ops, "has_uncommitted_edits", lambda d: True)
        assert "uncommitted edits" in _not_prepared(background)
    monkeypatch.setattr(vcs_pkgver, "why_source_can_move", lambda d, sha: "it moved")
    assert _not_prepared(background) == "it moved"
    assert background.built == []


def test_what_needs_root_is_not_prepared(background, monkeypatch):
    from sysforge.primitives import flag_drift
    with monkeypatch.context() as m:
        m.setattr(pacman, "filter_missing_deps", lambda deps: ["cmake"])
        assert "cmake" in _not_prepared(background)
    monkeypatch.setattr(flag_drift, "current_sandboxed", lambda *a: True)
    assert "sandbox" in _not_prepared(background)
    assert background.built == []


def test_a_package_never_reviewed_is_not_prepared(background):
    background.broken = {"theirs"}
    assert "not reviewed" in _not_prepared(background)


def test_a_build_that_fails_or_goes_backwards_is_reported(background, monkeypatch):
    monkeypatch.setattr(pacman, "get_all_installed_packages", lambda: {"ours": "3-1"})
    assert "older than the installed 3-1" in _not_prepared(background)
    monkeypatch.setattr(build_core, "build_and_install",
                        lambda t, **k: BuildOutcome(failed_pkgs=["ours"]))
    assert "no longer builds" in _not_prepared(background)


def test_a_foreground_build_stops_the_background_one(tmp_path, monkeypatch):
    import subprocess

    from sysforge.primitives import build_lock, prepared_repairs
    monkeypatch.setattr(prepared_repairs.paths, "USER_STATE_DIR", tmp_path)
    stopped: list = []
    monkeypatch.setattr(prepared_repairs.time, "sleep", lambda s: None)
    prepared_repairs.stop_background_build()  # none running
    with build_lock.build_lock(prepared_repairs.lock_path(), label="a", noun="b"):
        monkeypatch.setattr(prepared_repairs.run, "probe", lambda argv, **k: (
            stopped.append(argv), subprocess.CompletedProcess(argv, 0, "", ""))[1])
        with pytest.raises(RuntimeError, match="still building"):
            prepared_repairs.stop_background_build()
    assert stopped == [["systemctl", "--user", "stop", prepared_repairs.UNIT]]


@pytest.mark.parametrize("source,sums,why", [
    ('"http://a/x.tgz"', "SKIP", "no checksum"),
    ('"http://a/x.tgz"', "abc", None),
    ('"x.patch"', "SKIP", None),
    ('"http://a/x.tgz.sig"', "SKIP", None),
    ('"git+https://a/b.git"', "SKIP", "upstream commit"),
    (f'"git+https://a/b.git#commit={"a" * 40}"', "SKIP", None),
    ('"git+https://a/b.git#commit=abc"', "SKIP", "upstream commit"),
    ('"svn+https://a/b"', "SKIP", "no recorded commit"),
])
def test_which_sources_can_move(tmp_path, source, sums, why):
    from sysforge.primitives.vcs_pkgver import why_source_can_move
    (tmp_path / "PKGBUILD").write_text(
        f"pkgname=x\npkgver=1\npkgrel=1\nsource=({source})\nsha256sums=({sums})\n")
    got = why_source_can_move(tmp_path, None)
    assert (got is None) if why is None else why in got


def test_a_git_source_held_at_the_built_commit_cannot_move(tmp_path, monkeypatch):
    import subprocess

    from sysforge.primitives.vcs_pkgver import why_source_can_move
    monkeypatch.setattr(pacman, "get_srcdest", lambda: None)
    (tmp_path / "PKGBUILD").write_text(
        'pkgname=x\npkgver=1\npkgrel=1\nsource=("git+https://a/b.git")\nsha256sums=(SKIP)\n')
    mirror = tmp_path / "b"
    git = ["git", "-C", str(mirror), "-c", "user.name=t", "-c", "user.email=t@t",
           "-c", "commit.gpgsign=false"]
    subprocess.run(["git", "init", "-q", str(mirror)], check=True)
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "a"], check=True)
    sha = subprocess.run([*git, "rev-parse", "HEAD"], check=True, capture_output=True,
                         text=True).stdout.strip()
    assert why_source_can_move(tmp_path, sha) is None
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "b"], check=True)
    assert "upstream commit" in why_source_can_move(tmp_path, sha)


def test_the_plan_gives_each_rebuild_its_time_and_the_total(system, capsys):
    """4.2.0-F8, and the build step doesn't repeat it."""
    bs = BuildState(system.state)
    bs.record("ours", "1", "1", "0", "ours", system.state.parent / "src/ours",
              build_mode="source_built", build_seconds=150)
    bs.save()
    assert _repair(system, "--yes") == 0
    lines = "".join(capsys.readouterr()).splitlines()
    assert any(line.endswith("rebuild ours    ~2m  with its profile") for line in lines)
    assert any(line.endswith("rebuild theirs    ?  with the system's flags") for line in lines)
    assert any("Estimated build time: ~2m, plus 1 package with no history (?)" in line
               for line in lines)
    [(_, kwargs)] = system.built
    assert kwargs["show_estimate"] is False

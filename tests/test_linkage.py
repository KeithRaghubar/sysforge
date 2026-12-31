# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""The post-transaction linkage check (4.1.0-F6): the scan, the hook helper's
`linkage` kind, the sentinel and update's promotion of what it flags."""

import os
import shutil
import subprocess
from argparse import Namespace
from pathlib import Path

import pytest

from sysforge.update import command as update
from sysforge.primitives import (
    abi_check, deep_scan, install_reconcile, linkage, pacman, repair_queue,
)
from sysforge.primitives.build_state import BuildState
from sysforge.update.command import UpdateRun
from sysforge.update.result import _UpdateResult
from tests.elf_fixture import write_elf

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture
def no_ldcache(monkeypatch):
    monkeypatch.setattr(abi_check, "_build_ldconfig_map", lambda: {})


# --- the scan ---------------------------------------------------------------

def test_broken_packages_names_the_build_whose_library_is_gone(tmp_path, no_ldcache):
    write_elf(tmp_path / "usr/bin/cosmic-comp", needed=["libdisplay-info-sf.so.3"])
    write_elf(tmp_path / "usr/lib/libdisplay-info-sf.so.4", executable=False)
    write_elf(tmp_path / "usr/bin/fine", needed=["libdisplay-info-sf.so.4"],
              runpath=str(tmp_path / "usr/lib"))
    files = {"cosmic-comp-git": ["usr/bin/cosmic-comp"],
             "fine-git": ["usr/bin/fine"],
             "libdisplay-info": ["usr/lib/libdisplay-info-sf.so.4"]}
    broken = linkage.broken_packages({"cosmic-comp-git", "fine-git"},
                                     files_by_pkg=files, file_root=tmp_path)
    assert list(broken) == ["cosmic-comp-git"]
    assert [f.soname for f in broken["cosmic-comp-git"]] == ["libdisplay-info-sf.so.3"]


def test_broken_packages_skips_vendored_binary_packages(tmp_path, no_ldcache):
    write_elf(tmp_path / "opt/steam/bin", needed=["libgone-sf.so.1"])
    skipped = next(iter(abi_check._ABI_CHECK_SKIP_PACKAGES))
    assert linkage.broken_packages({skipped}, files_by_pkg={skipped: ["opt/steam/bin"]},
                                   file_root=tmp_path) == {}


@pytest.fixture
def plugin(tmp_path, no_ldcache, monkeypatch):
    """viewer-git, whose plugin needs libgd-sf.so.3 and whose program needs
    *program_needs*. Returns the scan of it."""
    from sysforge.primitives import optional_libs

    def scan(*, installed=(), program_needs=(), owners=("gd-sf",), files_db=True):
        fields = {"viewer-git": {"%OPTDEPENDS%": ["gd-sf: thumbnails"], "%PROVIDES%": []},
                  **{n: {"%OPTDEPENDS%": [], "%PROVIDES%": []} for n in installed}}
        monkeypatch.setattr(pacman, "get_all_package_fields", lambda *keys: fields)
        monkeypatch.setattr(optional_libs, "files_db_present", lambda: files_db)
        monkeypatch.setattr(optional_libs, "packages_with_libraries", lambda wanted: {
            key: set(owners) for key in wanted if key[0] == "libgd-sf.so.3"})
        monkeypatch.setattr(optional_libs.run, "probe", lambda argv: subprocess.CompletedProcess(
            argv, 0, f"{argv[-1]}\nfoo-sf\n", ""))
        write_elf(tmp_path / "usr/lib/viewer/thumb.so", needed=["libgd-sf.so.3"],
                  executable=False)
        write_elf(tmp_path / "usr/bin/viewer", needed=list(program_needs))
        found = linkage.broken_packages(
            {"viewer-git"}, file_root=tmp_path,
            files_by_pkg={"viewer-git": ["usr/lib/viewer/thumb.so", "usr/bin/viewer"]})
        return {n: [f.soname for f in fs] for n, fs in found.items()}
    return scan


def test_a_library_only_an_optional_dependency_brings_is_not_a_break(plugin):
    """Rebuilding the package can't bring it (4.2.0-B16)."""
    assert plugin() == {}


def test_a_real_break_beside_an_optional_library_is_still_reported(plugin):
    assert plugin(program_needs=["libgone-sf.so.1"]) == {"viewer-git": ["libgone-sf.so.1"]}


def test_without_a_files_database_the_library_counts_as_missing(plugin):
    """A guess is not enough to call a package healthy here."""
    assert plugin(files_db=False) == {"viewer-git": ["libgd-sf.so.3"]}


def test_a_library_an_installed_package_used_to_have_is_a_break(plugin):
    """A files database older than the upgrade still lists the old soname, and
    the optional dependency would pull in the package that had it."""
    assert plugin(installed=["foo-sf"], owners=["foo-sf"]) == {"viewer-git": ["libgd-sf.so.3"]}


def test_a_failed_lookup_hides_no_break(plugin, monkeypatch):
    from sysforge.primitives import optional_libs

    def boom(self, needs):
        raise OSError("local db unreadable")
    monkeypatch.setattr(optional_libs.OptionalLibraries, "look_up", boom)
    assert plugin() == {"viewer-git": ["libgd-sf.so.3"]}


def test_scope_is_foreign_packages_and_the_sf_build_group(monkeypatch):
    monkeypatch.setattr(pacman, "get_foreign_packages", lambda: {"aur-git": "1"})
    monkeypatch.setattr(pacman, "get_group_members",
                        lambda group: {"mesa"} if group == "sf-build" else set())
    assert linkage.scope_packages() == {"aur-git", "mesa"}


def test_group_members_come_from_the_local_db(tmp_path):
    for name, groups in (("mesa-1:26.3-1", "sf-build"), ("vim-9.1-1", "editors")):
        d = tmp_path / name
        d.mkdir()
        (d / "desc").write_text(f"%NAME%\n{name.rsplit('-', 2)[0]}\n\n%GROUPS%\n{groups}\n\n")
    assert pacman.get_group_members("sf-build", root=tmp_path) == {"mesa"}


def test_report_names_each_file_and_the_rebuild_command():
    f = abi_check.AbiFinding(so="/usr/bin/cosmic-comp", kind="missing_needed",
                             message="m", soname="libdisplay-info.so.3")
    lines = linkage.format_report({"cosmic-comp-git": [f]})
    assert "  cosmic-comp-git: /usr/bin/cosmic-comp needs libdisplay-info.so.3" in lines
    assert lines[-1].endswith("sysforge repair")
    # `update` is mentioned only for a package sysforge built itself.
    lines = linkage.format_report({"cosmic-comp-git": [f]}, {"cosmic-comp-git", "mesa"})
    assert "sysforge update" in lines[-1] and "mesa" not in lines[-1]
    assert linkage.format_report({}) == []


def test_hook_main_reports_on_stderr_and_lists_names_on_stdout(monkeypatch, capsys):
    f = abi_check.AbiFinding(so="/usr/bin/x", kind="missing_needed", message="m", soname="l.so.1")
    monkeypatch.setattr(linkage, "scope_packages", lambda: {"x-git"})
    monkeypatch.setattr(linkage, "broken_packages", lambda names: {"x-git": [f]})
    monkeypatch.setattr(pacman, "get_group_members", lambda group: set())
    assert linkage.hook_main() == 0
    out, err = capsys.readouterr()
    assert out == "x-git\n"
    assert "/usr/bin/x needs l.so.1" in err


def test_hook_main_never_fails(monkeypatch, capsys):
    def boom():
        raise OSError("local db unreadable")
    monkeypatch.setattr(linkage, "scope_packages", boom)
    assert linkage.hook_main() == 0
    out, err = capsys.readouterr()
    assert out == "" and "linkage check skipped (local db unreadable)" in err


# --- the forecast (4.1.0-F9) --------------------------------------------------

def _forecast(tmp_path, new_files, files, names=("app-git",)):
    return linkage.forecast(new_files, pkgnames=names, files_by_pkg=files,
                            file_root=tmp_path)


def test_forecast_names_the_soname_a_package_is_about_to_lose(tmp_path):
    write_elf(tmp_path / "usr/bin/app", needed=["libfoo.so.3", "libc.so.6"])
    files = {"app-git": ["usr/bin/app"],
             "foo": ["usr/lib/libfoo.so", "usr/lib/libfoo.so.3", "usr/lib/libfoo.so.0.3.0"]}
    new = {"foo": ["usr/lib/libfoo.so", "usr/lib/libfoo.so.4", "usr/lib/libfoo.so.0.4.0"]}
    assert _forecast(tmp_path, new, files) == {
        "app-git": [linkage.LibChange("libfoo.so", "3", "4")]}


def test_forecast_is_empty_when_the_soname_stays(tmp_path):
    write_elf(tmp_path / "usr/bin/app", needed=["libfoo.so.3"])
    files = {"app-git": ["usr/bin/app"], "foo": ["usr/lib/libfoo.so.3", "usr/lib/libfoo.so.3.1"]}
    new = {"foo": ["usr/lib/libfoo.so.3", "usr/lib/libfoo.so.3.2"]}
    assert _forecast(tmp_path, new, files) == {}


def test_forecast_spares_a_soname_another_package_keeps(tmp_path):
    write_elf(tmp_path / "usr/bin/app", needed=["libfoo.so.3"])
    files = {"app-git": ["usr/bin/app"], "foo": ["usr/lib/libfoo.so.3"],
             "foo3-compat": ["usr/lib/libfoo.so.3"]}
    assert _forecast(tmp_path, {"foo": ["usr/lib/libfoo.so.4"]}, files) == {}


def test_forecast_keeps_lib32_apart(tmp_path):
    """lib32-foo's libfoo.so.3 does not keep a 64-bit program running."""
    write_elf(tmp_path / "usr/bin/app", needed=["libfoo.so.3"])
    files = {"app-git": ["usr/bin/app"], "foo": ["usr/lib/libfoo.so.3"],
             "lib32-foo": ["usr/lib32/libfoo.so.3"]}
    assert list(_forecast(tmp_path, {"foo": ["usr/lib/libfoo.so.4"]}, files)) == ["app-git"]


def test_forecast_says_when_nothing_replaces_the_library(tmp_path):
    write_elf(tmp_path / "usr/bin/app", needed=["libfoo.so.3"])
    files = {"app-git": ["usr/bin/app"], "foo": ["usr/lib/libfoo.so.3"]}
    assert _forecast(tmp_path, {"foo": ["usr/bin/foo"]}, files) == {
        "app-git": [linkage.LibChange("libfoo.so", "3", None)]}


# --- the helper's `linkage` kind ----------------------------------------------

def _fake_tree(tmp_path, body: str) -> Path:
    """A checkout-shaped tree whose sysforge.primitives.linkage is *body*, with
    a symlinked helper, as a dev install has it."""
    tree = tmp_path / "tree"
    (tree / "tools").mkdir(parents=True)
    shutil.copy(REPO / "tools/pacman-hook-helper.sh", tree / "tools/pacman-hook-helper.sh")
    prim = tree / "sysforge/primitives"
    prim.mkdir(parents=True)
    (tree / "sysforge/__init__.py").write_text("")
    (prim / "__init__.py").write_text("")
    (prim / "linkage.py").write_text(body)
    link = tmp_path / "pacman-hook-helper.sh"
    link.symlink_to(tree / "tools/pacman-hook-helper.sh")
    return link


def _run_helper(helper: Path, sentinels: Path):
    env = {**os.environ, "SYSFORGE_SENTINEL_DIR": str(sentinels)}
    return subprocess.run([str(helper), "linkage"], env=env, capture_output=True,
                          text=True, stdin=subprocess.DEVNULL, timeout=30)


_REPORTING = """
import sys
def hook_main():
    sys.stderr.write("sysforge: 1 package(s) need a library\\n")
    sys.stdout.write("cosmic-comp-git\\n")
    return 0
"""


@pytest.mark.skipif(not Path("/usr/bin/python3").exists(), reason="needs /usr/bin/python3")
def test_helper_writes_the_scan_s_names_and_passes_its_report_through(tmp_path):
    sentinels = tmp_path / "sentinels"
    res = _run_helper(_fake_tree(tmp_path, _REPORTING), sentinels)
    assert res.returncode == 0
    assert "need a library" in res.stderr
    assert install_reconcile.linkage_targets(sentinels) == {"cosmic-comp-git"}


@pytest.mark.skipif(not Path("/usr/bin/python3").exists(), reason="needs /usr/bin/python3")
def test_helper_writes_no_sentinel_when_nothing_is_broken(tmp_path):
    sentinels = tmp_path / "sentinels"
    quiet = "def hook_main():\n    return 0\n"
    assert _run_helper(_fake_tree(tmp_path, quiet), sentinels).returncode == 0
    assert not (sentinels / "linkage").exists()


@pytest.mark.skipif(not Path("/usr/bin/python3").exists(), reason="needs /usr/bin/python3")
def test_helper_is_silent_when_sysforge_cannot_be_imported(tmp_path):
    sentinels = tmp_path / "sentinels"
    res = _run_helper(_fake_tree(tmp_path, "raise ImportError('no')\n"), sentinels)
    assert (res.returncode, res.stdout, res.stderr) == (0, "", "")
    assert not (sentinels / "linkage").exists()


def test_shipped_linkage_hook_runs_after_every_transaction():
    text = (REPO / "etc/pacman.d/hooks/sysforge-linkage.hook").read_text()
    assert "When = PostTransaction" in text
    assert "Target = *" in text
    assert "Exec = /usr/lib/sysforge/pacman-hook-helper.sh linkage" in text
    assert "AbortOnFail" not in text


def test_a_built_archive_is_checked_as_if_installed(tmp_path, monkeypatch):
    """4.2.0-F5: against the system's libraries and its own."""
    monkeypatch.setattr(pacman, "get_all_package_files", lambda: {"app": ["usr/bin/app"]})
    monkeypatch.setattr(pacman, "read_pkgname_from_file", lambda p: "app")
    root = tmp_path / "pkg"
    write_elf(root / "usr/bin/app", needed=["libown-sf.so.1"])
    write_elf(root / "opt/app/libown-sf.so.1", executable=False)

    def pack() -> Path:
        archive = tmp_path / "app-1-1-any.pkg.tar"
        subprocess.run(["bsdtar", "-cf", str(archive), "-C", str(root), "."], check=True)
        return archive
    assert deep_scan.broken_archives([pack()]) == {}
    write_elf(root / "usr/bin/app", needed=["libgone-sf.so.1"])
    [finding] = deep_scan.broken_archives([pack()])["app"]
    assert finding.soname == "libgone-sf.so.1"
    bad = tmp_path / "bad.pkg.tar"
    bad.write_text("x")
    assert "app" in deep_scan.broken_archives([bad])


# --- update's promotion -------------------------------------------------------

@pytest.fixture(autouse=True)
def _installed(monkeypatch):
    monkeypatch.setattr(pacman, "get_all_package_files", lambda: dict.fromkeys(
        ("cosmic-comp-git", "fixed-git", "stray-aur"), []))


def _run(tmp_path, **args) -> UpdateRun:
    run = UpdateRun(args=Namespace(**args))
    run.state_dir = tmp_path
    run.bs = BuildState(tmp_path)
    return run


def _result(pkgbase, action="UP_TO_DATE", path=Path("/x/PKGBUILD")):
    return _UpdateResult(pkgbase=pkgbase, pkgnames=[pkgbase], action=action,
                         installed_ver="1-1", pkgbuild_ver="1-1", pkgbuild_path=path)


def _flag(*names):
    d = install_reconcile.SENTINEL_DIR
    d.mkdir(parents=True, exist_ok=True)
    (d / "linkage").write_text("2026-12-20T22:12:54Z\n" + "".join(n + "\n" for n in names) + "\n")


def _gone(soname="libgone.so.3"):
    return [abi_check.AbiFinding(so="/usr/bin/x", kind="missing_needed", message="m",
                                 soname=soname)]


def test_update_rebuilds_a_flagged_package_still_broken(tmp_path, monkeypatch):
    _flag("cosmic-comp-git", "fixed-git")
    monkeypatch.setattr(linkage, "broken_packages",
                        lambda names, **k: {n: _gone() for n in names if n == "cosmic-comp-git"})
    run = _run(tmp_path, dry_run=False)
    run.results = [_result("cosmic-comp-git"), _result("fixed-git")]
    update._promote_broken_linkage(run)
    comp, fixed = run.results
    assert (comp.action, comp.force_rebuild) == ("NEEDS_REBUILD", True)
    assert run.promoted == {"cosmic-comp-git": update.LINKAGE_REASON}
    assert fixed.action == "UP_TO_DATE"
    # Still broken stays queued until its rebuild works; fixed leaves.
    assert repair_queue.pending(tmp_path).keys() == {"cosmic-comp-git"}
    assert run.repairing == {"cosmic-comp-git"}


@pytest.mark.parametrize("fixed", [True, False])
def test_update_checks_what_it_repaired(tmp_path, monkeypatch, capsys, fixed):
    """4.2.0-F6: a rebuild that didn't help is named and fails the run."""
    _flag("cosmic-comp-git")
    monkeypatch.setattr(linkage, "broken_packages", lambda names, **k: (
        {} if fixed else {n: _gone() for n in names}))
    run = _run(tmp_path, dry_run=False)
    run.repairing = {"cosmic-comp-git"}
    assert update._check_repairs(run) == ([] if fixed else ["cosmic-comp-git"])
    assert ("still broken: cosmic-comp-git" in "".join(capsys.readouterr())) is not fixed
    assert bool(repair_queue.pending(tmp_path)) is not fixed


def test_dry_run_promotes_but_keeps_the_sentinel(tmp_path, monkeypatch):
    _flag("cosmic-comp-git")
    monkeypatch.setattr(linkage, "broken_packages", lambda names, **k: {"cosmic-comp-git": _gone()})
    run = _run(tmp_path, dry_run=True)
    run.results = [_result("cosmic-comp-git")]
    update._promote_broken_linkage(run)
    assert run.results[0].action == "NEEDS_REBUILD"
    assert (install_reconcile.SENTINEL_DIR / "linkage").exists()


def test_a_flagged_package_update_does_not_track_is_named_with_its_rebuild(
        tmp_path, monkeypatch, capsys):
    _flag("stray-aur")
    monkeypatch.setattr(linkage, "broken_packages", lambda names, **k: {"stray-aur": _gone()})
    run = _run(tmp_path, dry_run=False)
    run.results = [_result("other-git")]
    update._promote_broken_linkage(run)
    assert run.results[0].action == "UP_TO_DATE"
    out, err = capsys.readouterr()
    assert "sysforge repair stray-aur" in out + err


def test_no_sentinel_means_no_scan(tmp_path, monkeypatch):
    def fail(names):
        raise AssertionError("scanned without a sentinel")
    monkeypatch.setattr(linkage, "broken_packages", fail)
    run = _run(tmp_path, dry_run=False)
    run.results = [_result("a")]
    update._promote_broken_linkage(run)
    assert run.results[0].action == "UP_TO_DATE"


@pytest.mark.parametrize("has_checkout", [True, False])
def test_a_flagged_vcs_package_is_rebuilt_without_devel(tmp_path, monkeypatch, capsys,
                                                        has_checkout):
    """4.1.0-B15: its verdict is DEVEL, with no PKGBUILD path. With no checkout
    to build from it is named, not dropped."""
    if has_checkout:
        (tmp_path / "PKGBUILD").write_text("")
    _flag("cosmic-comp-git")
    monkeypatch.setattr(linkage, "broken_packages", lambda names, **k: {"cosmic-comp-git": _gone()})
    run = _run(tmp_path)
    r = _UpdateResult(pkgbase="cosmic-comp-git", pkgnames=["cosmic-comp-git"], action="DEVEL",
                      installed_ver="1-1", pkgbuild_ver=None, pkgbuild_path=None)
    run.results = [r]
    run.pkgbase_entry = {"cosmic-comp-git": {"pkgbuild_dir": str(tmp_path)}}
    update._promote_broken_linkage(run)
    if has_checkout:
        assert (r.action, r.force_rebuild) == ("NEEDS_REBUILD", True)
        assert r.pkgbuild_path == tmp_path / "PKGBUILD"
    else:
        assert r.action == "DEVEL"
        assert "sysforge repair cosmic-comp-git" in "".join(capsys.readouterr())

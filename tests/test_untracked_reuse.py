# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""4.2.0-B15: an existing package file is only used again when a record says how
it was built."""
from pathlib import Path

import pytest

from sysforge import build_core
from sysforge.build import makepkg_wrapper as mw
from sysforge.primitives.build_state import BuildState

FILE = "foo-1:2.0-3-x86_64.pkg.tar.zst"


def _record(state_dir, name="foo", *, pkgver="2.0", epoch="1", build_mode="source_built"):
    bs = BuildState(state_dir)
    bs.record(name, pkgver, "3", epoch, "foo", Path("/src/foo"), build_mode=build_mode,
              flags_string="CFLAGS=-O3")
    bs.save()


@pytest.fixture
def build(tmp_path, monkeypatch):
    """``mw.run`` with a makepkg that finds the package built unless it gets -f."""
    calls = []

    def once(pkgbuild_path, options):
        calls.append(options)
        if "-f" not in (options.extra_flags or []):
            exc = mw.AlreadyBuilt(Path(pkgbuild_path))
            exc.artifacts = [FILE]
            raise exc

    monkeypatch.setattr(mw, "_run_once", once)

    def run(**opts):
        mw.run(tmp_path / "foo" / "PKGBUILD",
               options=mw.BuildOptions(state_dir=tmp_path, extra_flags=["-C"], **opts))
        return calls
    return run


@pytest.mark.parametrize("cc", ["gcc", "clang"])
def test_a_file_without_a_record_is_compiled_again(build, capsys, cc):
    first, second = build(cc_override=cc)
    assert second.extra_flags == ["-C", "-f"] and second.cc_override == cc
    assert not second.update  # the source was synced a moment ago
    assert "no record" in "".join(capsys.readouterr())


@pytest.mark.parametrize("entry", [
    {"build_mode": "pacman"},      # another tool built and installed it
    {"pkgver": "1.9"},             # the record is of an older build
])
def test_a_record_of_something_else_does_not_count(build, tmp_path, entry):
    _record(tmp_path, **entry)
    assert len(build()) == 2


def test_a_recorded_file_is_used_again(build, tmp_path):
    _record(tmp_path)
    with pytest.raises(mw.AlreadyBuilt):
        build()


def test_the_record_a_refused_install_put_aside_counts(build, tmp_path):
    _record(tmp_path)
    bs = BuildState(tmp_path)
    bs.revert_record("foo", None, artifact=FILE)
    bs.save()
    with pytest.raises(mw.AlreadyBuilt):
        build()


@pytest.mark.parametrize("opts", [
    {"owner_stage": "kernel"}, {"pgo_managed": True}, {"adopt": False}])
def test_stages_and_unadopted_builds_decide_for_themselves(build, opts):
    """A toolchain staging pass has no owner_stage: it must not compile LLVM again."""
    with pytest.raises(mw.AlreadyBuilt):
        build(**opts)


def test_a_file_makepkg_could_not_name_is_used_as_before(tmp_path, monkeypatch):
    def once(path, options):
        raise mw.AlreadyBuilt(Path(path))
    monkeypatch.setattr(mw, "_run_once", once)
    with pytest.raises(mw.AlreadyBuilt):
        mw.run(tmp_path / "PKGBUILD", options=mw.BuildOptions(state_dir=tmp_path))


def test_a_split_member_installed_later_gets_its_sibling_s_record(tmp_path, monkeypatch):
    _record(tmp_path)
    docs = tmp_path / "foo-docs-1:2.0-3-any.pkg.tar.zst"
    other = tmp_path / "bar-1:2.0-3-any.pkg.tar.zst"
    monkeypatch.setattr(build_core, "read_pkgname_from_file", lambda p: p.name.split("-1:")[0])
    monkeypatch.setattr(build_core, "get_all_package_fields", lambda *s: {
        "foo-docs": {"%BASE%": ["foo"]}, "bar": {"%BASE%": ["bar"]}})
    build_core._restore_reverted_state(tmp_path, [docs, other])
    bs = BuildState(tmp_path)
    assert bs.get("foo-docs") == bs.get("foo")
    assert bs.get("bar") is None


def test_a_debug_package_never_takes_a_record(tmp_path, monkeypatch):
    """makepkg adds <pkgbase>-debug itself, so no later build refreshes a record
    of it: update picked that stale copy, or demoted the package because of it."""
    _record(tmp_path)
    debug = tmp_path / "foo-debug-1:2.0-3-any.pkg.tar.zst"
    monkeypatch.setattr(build_core, "read_pkgname_from_file", lambda p: "foo-debug")
    monkeypatch.setattr(build_core, "get_all_package_fields", lambda *s: {
        "foo-debug": {"%BASE%": ["foo"]}})
    build_core._restore_reverted_state(tmp_path, [debug])
    assert BuildState(tmp_path).get("foo-debug") is None


def test_the_file_names_come_from_makepkg(tmp_path, monkeypatch):
    from types import SimpleNamespace
    monkeypatch.setattr(mw.run_seam, "probe", lambda *a, **k: SimpleNamespace(
        returncode=0, stdout=f"/pkgs/{FILE}\n"))
    assert mw._packagelist(tmp_path / "PKGBUILD") == [FILE]

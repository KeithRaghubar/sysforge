# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""4.2.0-B14: a missing library that only an optional dependency brings."""
from types import SimpleNamespace

import pytest

from sysforge.primitives import optional_libs

_FIELDS = {
    "glibc": {"%OPTDEPENDS%": ["gd: for memusagestat", "perl: for mtrace"], "%PROVIDES%": []},
    "perl": {"%OPTDEPENDS%": [], "%PROVIDES%": []},
    "groff": {"%OPTDEPENDS%": ["libxaw: for gxditview", "sh: for scripts"], "%PROVIDES%": []},
    "bash": {"%OPTDEPENDS%": [], "%PROVIDES%": ["sh=5"]},
    "pinentry": {"%OPTDEPENDS%": ["gcr: GNOME backend", "gtk3: GTK backend",
                                  "kguiaddons: Qt6 backend", "kwindowsystem: Qt6 backend"],
                 "%PROVIDES%": []},
    "cairo": {"%OPTDEPENDS%": [], "%PROVIDES%": []},
}
_OWNERS = {"libgd.so.3": {"gd"}, "libX11.so.6": {"libx11"},
           "libgtk-3.so.0": {"gtk3"}, "libQt6Gui.so.6": {"qt6-base"},
           "libother.so.1": {"other"}}


@pytest.fixture
def libs(monkeypatch):
    def make(*, files_db=True, installed=()):
        monkeypatch.setattr(optional_libs.pacman, "get_all_package_fields", lambda *s: _FIELDS)
        monkeypatch.setattr(optional_libs, "files_db_present", lambda: files_db)
        monkeypatch.setattr(optional_libs, "packages_with_libraries", lambda wanted: {
            key: _OWNERS[key[0]] for key in wanted if key[0] in _OWNERS})
        brings = {"libxaw": "libx11\nlibxt\nlibxaw\n", "gd": "gd\n",
                  "gcr": "gtk3\ngcr\n", "gtk3": "gtk3\n",
                  "kguiaddons": "qt6-base\nkguiaddons\n",
                  "kwindowsystem": "qt6-base\nkwindowsystem\n"}
        monkeypatch.setattr(optional_libs.run, "probe", lambda argv: SimpleNamespace(
            returncode=0, stdout=brings[argv[-1]]))
        return optional_libs.OptionalLibraries(lambda: set(installed))
    return make


def test_the_files_database_names_the_optional_dependency(libs):
    found = libs().source("glibc", "libgd.so.3", guess=False)
    assert found.packages == ["gd"] and found.certain
    assert found.message("memusagestat", ["libgd.so.3"]) == (
        "memusagestat: libgd.so.3 is not installed; it comes with the optional dependency "
        "gd (for memusagestat)")


def test_a_library_the_optional_dependency_itself_needs_counts(libs):
    assert libs().source("groff", "libX11.so.6", guess=False).packages == ["libxaw"]


def test_the_package_that_has_the_library_comes_before_one_that_needs_it(libs):
    assert libs().source("pinentry", "libgtk-3.so.0", guess=False).packages == ["gtk3"]


def test_either_of_two_that_bring_it_will_do(libs):
    found = libs().source("pinentry", "libQt6Gui.so.6", guess=False)
    assert found.message("pinentry-qt", ["libQt6Gui.so.6"]).endswith(
        "optional dependency kguiaddons or kwindowsystem")


def test_a_library_some_other_package_has_is_not_optional(libs):
    """Known owner, not an optional dependency: no guess overrides that."""
    assert libs().source("glibc", "libother.so.1", guess=True) is None


@pytest.mark.parametrize("guess", [False, True])
def test_a_library_missing_from_an_installed_owner_is_not_optional(libs, monkeypatch, guess):
    """The files database is older than the upgrade that dropped it (4.2.0-B16)."""
    lib = libs()
    monkeypatch.setitem(_FIELDS, "libx11", {"%OPTDEPENDS%": [], "%PROVIDES%": []})
    assert lib.source("groff", "libX11.so.6", guess=guess) is None


def test_a_package_without_optional_dependencies_has_nothing_optional(libs):
    assert libs().source("cairo", "libgd.so.3", guess=True) is None


def test_without_a_files_database_it_is_a_guess_the_caller_must_accept(libs):
    lib = libs(files_db=False, installed=["libc.so.6"])
    assert lib.source("glibc", "libgd.so.3", guess=False) is None
    found = lib.source("glibc", "libgd.so.3", guess=True)
    assert found.packages == ["gd"] and not found.certain
    assert "probably" in found.message("memusagestat", ["libgd.so.3"])


@pytest.mark.parametrize("soname, installed", [
    ("libgd.so.3", "libgd.so.4"),
    ("libdb-6.2.so", "libdb-5.3.so"),
])
def test_another_version_installed_means_a_soname_bump_not_a_guess(libs, soname, installed):
    lib = libs(files_db=False, installed=[installed])
    assert lib.source("glibc", soname, guess=True) is None


def test_several_libraries_of_one_dependency_are_one_message(libs):
    """opencv's viz module needs 21 libraries of vtk."""
    found = libs().source("glibc", "libgd.so.3", guess=False)
    assert found.message("viz", ["libgd.so.3", "libgdextra.so.3", "libgdmore.so.3"]) == (
        "viz: libgd.so.3 and 2 more are not installed; they come with the optional dependency "
        "gd (for memusagestat)")


def test_one_search_answers_for_every_package(libs, monkeypatch):
    lib = libs()
    searches = []
    monkeypatch.setattr(optional_libs, "packages_with_libraries", lambda wanted: (
        searches.append(set(wanted)), {("libgd.so.3", False): {"gd"}})[1])
    lib.look_up([("glibc", "libgd.so.3"), ("groff", "libnowhere.so.1"), ("cairo", "libz.so.9")])
    assert lib.source("glibc", "libgd.so.3", guess=False).packages == ["gd"]
    assert lib.source("groff", "libnowhere.so.1", guess=False) is None
    # cairo has no optional dependencies, so its library isn't searched for.
    assert searches == [{("libgd.so.3", False), ("libnowhere.so.1", False)}]

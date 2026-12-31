"""
test_aur_resolve.py — tests for recursive AUR dependency resolution
"""
import textwrap

import pytest

from sysforge.primitives.aur_resolve import (
    _is_soname,
    _strip_version,
    resolve_aur_deps,
    resolve_all_deps,
)


# ---------------------------------------------------------------------------
# Unit tests — helpers
# ---------------------------------------------------------------------------

class TestStripVersion:
    def test_bare_name(self):
        assert _strip_version("cmake") == "cmake"

    def test_ge(self):
        assert _strip_version("cmake>=3.16") == "cmake"

    def test_le(self):
        assert _strip_version("python<=3.12") == "python"

    def test_eq(self):
        assert _strip_version("foo=1.0") == "foo"

    def test_gt(self):
        assert _strip_version("bar>2") == "bar"

    def test_lt(self):
        assert _strip_version("baz<5") == "baz"

    def test_ne(self):
        assert _strip_version("qux!=3") == "qux"


class TestIsSoname:
    def test_simple_soname(self):
        assert _is_soname("libfoo.so") is True

    def test_versioned_soname(self):
        assert _is_soname("libfoo.so=2") is True

    def test_regular_package(self):
        assert _is_soname("cmake") is False

    def test_package_with_dots(self):
        assert _is_soname("python3.12") is False


# ---------------------------------------------------------------------------
# Integration tests — resolution (mocked subprocess + network)
# ---------------------------------------------------------------------------

def _make_pkgbuild(tmp_path, name, depends=None, makedepends=None):
    """Create a minimal PKGBUILD in tmp_path/name/PKGBUILD."""
    d = tmp_path / name
    d.mkdir(parents=True, exist_ok=True)
    deps_str = " ".join(f"'{d}'" for d in (depends or []))
    makedeps_str = " ".join(f"'{d}'" for d in (makedepends or []))
    content = textwrap.dedent(f"""\
        pkgname={name}
        pkgver=1.0
        pkgrel=1
        depends=({deps_str})
        makedepends=({makedeps_str})

        build() {{
            true
        }}

        package() {{
            true
        }}
    """)
    (d / "PKGBUILD").write_text(content)
    return d / "PKGBUILD"


class TestResolveAurDeps:
    """Test the resolution algorithm with mocked externals."""

    def test_no_deps(self, tmp_path, monkeypatch):
        """Package with no deps returns empty list."""
        pkgbuild = _make_pkgbuild(tmp_path, "mypkg")
        monkeypatch.setattr(
            "sysforge.primitives.aur_resolve._get_missing_deps", lambda specs: []
        )
        result = resolve_aur_deps(pkgbuild, None)
        assert result == []

    def test_all_installed(self, tmp_path, monkeypatch):
        """All deps installed → empty list."""
        pkgbuild = _make_pkgbuild(tmp_path, "mypkg", depends=["foo", "bar"])
        monkeypatch.setattr(
            "sysforge.primitives.aur_resolve._get_missing_deps", lambda specs: []
        )
        result = resolve_aur_deps(pkgbuild, None)
        assert result == []

    def test_repo_deps_only(self, tmp_path, monkeypatch):
        """All missing deps are in repos → no AUR deps returned."""
        pkgbuild = _make_pkgbuild(tmp_path, "mypkg", depends=["cmake", "git"])
        monkeypatch.setattr(
            "sysforge.primitives.aur_resolve._get_missing_deps",
            lambda specs: ["cmake", "git"],
        )
        monkeypatch.setattr(
            "sysforge.primitives.aur_resolve.repo_packages",
            lambda names: set(names),
        )
        result = resolve_aur_deps(pkgbuild, None)
        assert result == []

    def test_single_aur_dep(self, tmp_path, monkeypatch):
        """One AUR dep → resolved and returned."""
        pkgbuild = _make_pkgbuild(tmp_path, "mypkg", depends=["aurpkg"])
        aur_pkgbuild = _make_pkgbuild(tmp_path, "aurpkg")

        monkeypatch.setattr(
            "sysforge.primitives.aur_resolve._get_missing_deps",
            lambda specs: [s for s in specs if _strip_version(s) == "aurpkg"],
        )
        monkeypatch.setattr(
            "sysforge.primitives.aur_resolve.repo_packages",
            lambda names: set(),
        )
        monkeypatch.setattr(
            "sysforge.primitives.aur_resolve.aur_info",
            lambda names, strict=False: {n: {"Name": n} for n in names if n == "aurpkg"},
        )
        monkeypatch.setattr(
            "sysforge.primitives.aur_resolve.find_pkgbuild",
            lambda name, cfg: aur_pkgbuild,
        )

        result = resolve_aur_deps(pkgbuild, None)
        assert len(result) == 1
        assert result[0].name == "aurpkg"
        assert result[0].source == "aur"
        assert result[0].depth == 0
        assert result[0].required_by == ["mypkg"]

    def test_transitive_aur_deps(self, tmp_path, monkeypatch):
        """A → B (AUR) → C (AUR): topo order is [C, B]."""
        pkg_a = _make_pkgbuild(tmp_path, "A", depends=["B"])
        _make_pkgbuild(tmp_path, "B", depends=["C"])  # created for find_pkgbuild
        _make_pkgbuild(tmp_path, "C")  # created for find_pkgbuild

        aur_set = {"B", "C"}

        monkeypatch.setattr(
            "sysforge.primitives.aur_resolve._get_missing_deps",
            lambda specs: [s for s in specs if _strip_version(s) in aur_set],
        )
        monkeypatch.setattr(
            "sysforge.primitives.aur_resolve.repo_packages",
            lambda names: set(),
        )
        monkeypatch.setattr(
            "sysforge.primitives.aur_resolve.aur_info",
            lambda names, strict=False: {n: {"Name": n} for n in names if n in aur_set},
        )
        monkeypatch.setattr(
            "sysforge.primitives.aur_resolve.find_pkgbuild",
            lambda name, cfg: tmp_path / name / "PKGBUILD",
        )

        result = resolve_aur_deps(pkg_a, None)
        names = [d.name for d in result]
        assert names == ["C", "B"]
        assert result[0].depth == 1
        assert result[0].required_by == ["B"]
        assert result[1].depth == 0
        assert result[1].required_by == ["A"]

    def test_cycle_detection(self, tmp_path, monkeypatch):
        """A → B → A cycle raises RuntimeError."""
        pkg_a = _make_pkgbuild(tmp_path, "A", depends=["B"])
        _make_pkgbuild(tmp_path, "B", depends=["A"])  # created for find_pkgbuild

        aur_set = {"A", "B"}

        monkeypatch.setattr(
            "sysforge.primitives.aur_resolve._get_missing_deps",
            lambda specs: [s for s in specs if _strip_version(s) in aur_set],
        )
        monkeypatch.setattr(
            "sysforge.primitives.aur_resolve.repo_packages",
            lambda names: set(),
        )
        monkeypatch.setattr(
            "sysforge.primitives.aur_resolve.aur_info",
            lambda names, strict=False: {n: {"Name": n} for n in names if n in aur_set},
        )
        monkeypatch.setattr(
            "sysforge.primitives.aur_resolve.find_pkgbuild",
            lambda name, cfg: tmp_path / name / "PKGBUILD",
        )

        with pytest.raises(RuntimeError, match="cycle"):
            resolve_aur_deps(pkg_a, None)

    def test_diamond_dedup(self, tmp_path, monkeypatch):
        """Diamond: A → {B, C}, B → D, C → D. D appears once."""
        _make_pkgbuild(tmp_path, "A", depends=["B", "C"])
        _make_pkgbuild(tmp_path, "B", depends=["D"])
        _make_pkgbuild(tmp_path, "C", depends=["D"])
        _make_pkgbuild(tmp_path, "D")

        aur_set = {"B", "C", "D"}

        monkeypatch.setattr(
            "sysforge.primitives.aur_resolve._get_missing_deps",
            lambda specs: [s for s in specs if _strip_version(s) in aur_set],
        )
        monkeypatch.setattr(
            "sysforge.primitives.aur_resolve.repo_packages",
            lambda names: set(),
        )
        monkeypatch.setattr(
            "sysforge.primitives.aur_resolve.aur_info",
            lambda names, strict=False: {n: {"Name": n} for n in names if n in aur_set},
        )
        monkeypatch.setattr(
            "sysforge.primitives.aur_resolve.find_pkgbuild",
            lambda name, cfg: tmp_path / name / "PKGBUILD",
        )

        pkg_a = tmp_path / "A" / "PKGBUILD"
        result = resolve_aur_deps(pkg_a, None)
        names = [d.name for d in result]

        # D must come before both B and C
        assert names.count("D") == 1
        assert names.index("D") < names.index("B")
        assert names.index("D") < names.index("C")

    def test_soname_deps_skipped(self, tmp_path, monkeypatch):
        """Soname deps like libfoo.so should not be queried as AUR packages."""
        pkgbuild = _make_pkgbuild(
            tmp_path, "mypkg", depends=["libfoo.so", "libbar.so=2", "realpackage"]
        )

        monkeypatch.setattr(
            "sysforge.primitives.aur_resolve._get_missing_deps",
            lambda specs: specs,  # all missing
        )
        monkeypatch.setattr(
            "sysforge.primitives.aur_resolve.repo_packages",
            lambda names: set(),
        )
        # Only "realpackage" should reach aur_info
        queried = []
        def mock_aur_info(names, strict=False):
            queried.extend(names)
            return {n: {"Name": n} for n in names}
        monkeypatch.setattr(
            "sysforge.primitives.aur_resolve.aur_info", mock_aur_info,
        )
        monkeypatch.setattr(
            "sysforge.primitives.aur_resolve.find_pkgbuild",
            lambda name, cfg: _make_pkgbuild(tmp_path, name),
        )

        result = resolve_aur_deps(pkgbuild, None)
        assert queried == ["realpackage"]
        assert len(result) == 1
        assert result[0].name == "realpackage"

    def test_version_constraints_stripped(self, tmp_path, monkeypatch):
        """Version constraints are stripped for classification."""
        pkgbuild = _make_pkgbuild(
            tmp_path, "mypkg", depends=["aurpkg>=2.0"]
        )
        aur_pkgbuild = _make_pkgbuild(tmp_path, "aurpkg")

        monkeypatch.setattr(
            "sysforge.primitives.aur_resolve._get_missing_deps",
            lambda specs: specs,
        )
        monkeypatch.setattr(
            "sysforge.primitives.aur_resolve.repo_packages",
            lambda names: set(),
        )
        monkeypatch.setattr(
            "sysforge.primitives.aur_resolve.aur_info",
            lambda names, strict=False: {n: {"Name": n} for n in names},
        )
        monkeypatch.setattr(
            "sysforge.primitives.aur_resolve.find_pkgbuild",
            lambda name, cfg: aur_pkgbuild,
        )

        result = resolve_aur_deps(pkgbuild, None)
        assert len(result) == 1
        assert result[0].name == "aurpkg"

    def test_unknown_dep_warned(self, tmp_path, monkeypatch):
        """Deps not in repos or AUR are marked unknown."""
        pkgbuild = _make_pkgbuild(tmp_path, "mypkg", depends=["ghost"])

        monkeypatch.setattr(
            "sysforge.primitives.aur_resolve._get_missing_deps",
            lambda specs: specs,
        )
        monkeypatch.setattr(
            "sysforge.primitives.aur_resolve.repo_packages",
            lambda names: set(),
        )
        monkeypatch.setattr(
            "sysforge.primitives.aur_resolve.aur_info",
            lambda names, strict=False: {},  # not found
        )

        result = resolve_aur_deps(pkgbuild, None)
        # Unknown deps are not returned by resolve_aur_deps (AUR-only)
        assert result == []

    def test_aur_rpc_fallback(self, tmp_path, monkeypatch):
        """When fetch=False, uses AUR RPC metadata instead of cloning."""
        pkgbuild = _make_pkgbuild(tmp_path, "mypkg", depends=["aurpkg"])

        monkeypatch.setattr(
            "sysforge.primitives.aur_resolve._get_missing_deps",
            lambda specs: specs,
        )
        monkeypatch.setattr(
            "sysforge.primitives.aur_resolve.repo_packages",
            lambda names: set(),
        )
        monkeypatch.setattr(
            "sysforge.primitives.aur_resolve.aur_info",
            lambda names, strict=False: {
                "aurpkg": {
                    "Name": "aurpkg",
                    "Depends": ["repodep"],
                    "MakeDepends": [],
                }
            },
        )

        # repodep should be classified as missing → repo
        call_count = {"repo_packages": 0}

        def mock_get_missing(specs):
            return specs  # all missing

        monkeypatch.setattr(
            "sysforge.primitives.aur_resolve._get_missing_deps",
            mock_get_missing,
        )

        def mock_repo_packages(names):
            call_count["repo_packages"] += 1
            if "repodep" in names:
                return {"repodep"}
            return set()

        monkeypatch.setattr(
            "sysforge.primitives.aur_resolve.repo_packages",
            mock_repo_packages,
        )

        result = resolve_aur_deps(pkgbuild, None, fetch=False)
        assert len(result) == 1
        assert result[0].name == "aurpkg"
        assert result[0].pkgbuild_path is None  # no fetch

    def test_rpc_rescue_on_unparseable_static_deps(self, tmp_path, monkeypatch):
        """When the cloned PKGBUILD's deps are un-evaluatable shell syntax, child
        discovery falls back to authoritative AUR RPC metadata — while the package
        is still built from its local clone.

        Mirrors afdko, whose ``depends=("${_pydeps[@]/#/python-}")`` (or any
        command-substitution dep) the static parser cannot fully expand; without
        the rescue the transitive AUR dep would be dropped and a later
        ``makepkg --syncdeps`` would abort on it.
        """
        _make_pkgbuild(tmp_path, "mypkg", depends=["B"])
        # B's static PKGBUILD carries a command-substitution dep — unparseable.
        _make_pkgbuild(tmp_path, "B", depends=["$(echo pydep)"])
        _make_pkgbuild(tmp_path, "pydep")

        aur_set = {"B", "pydep"}
        monkeypatch.setattr(
            "sysforge.primitives.aur_resolve._get_missing_deps",
            lambda specs: [s for s in specs if _strip_version(s) in aur_set],
        )
        monkeypatch.setattr(
            "sysforge.primitives.aur_resolve.repo_packages",
            lambda names: set(),
        )

        def mock_aur_info(names, strict=False):
            out = {}
            for n in names:
                if n == "B":
                    out[n] = {"Name": "B", "Depends": ["pydep"], "MakeDepends": []}
                elif n == "pydep":
                    out[n] = {"Name": "pydep"}
            return out

        monkeypatch.setattr(
            "sysforge.primitives.aur_resolve.aur_info", mock_aur_info
        )
        monkeypatch.setattr(
            "sysforge.primitives.aur_resolve.find_pkgbuild",
            lambda name, cfg: tmp_path / name / "PKGBUILD",
        )

        result = resolve_aur_deps(tmp_path / "mypkg" / "PKGBUILD", None)
        names = [d.name for d in result]
        # pydep is discoverable ONLY via the RPC rescue (static parse hid it).
        assert names == ["pydep", "B"]
        # B is still built from its local clone, not the RPC metadata.
        b = next(d for d in result if d.name == "B")
        assert b.pkgbuild_path == tmp_path / "B" / "PKGBUILD"

    def test_unresolved_token_guard(self, tmp_path, monkeypatch):
        """A residual ``${...}`` token (e.g. an unknown array ref the parser left
        verbatim) is never handed to pacman/AUR queries as a bogus package name."""
        pkgbuild = _make_pkgbuild(
            tmp_path, "mypkg", depends=["realpkg", "${_undefined[@]}"]
        )

        queried: list[str] = []

        def mock_repo_packages(names):
            queried.extend(names)
            return set()

        monkeypatch.setattr(
            "sysforge.primitives.aur_resolve._get_missing_deps",
            lambda specs: specs,
        )
        monkeypatch.setattr(
            "sysforge.primitives.aur_resolve.repo_packages", mock_repo_packages
        )
        monkeypatch.setattr(
            "sysforge.primitives.aur_resolve.aur_info",
            lambda names, strict=False: {n: {"Name": n} for n in names},
        )
        monkeypatch.setattr(
            "sysforge.primitives.aur_resolve.find_pkgbuild",
            lambda name, cfg: _make_pkgbuild(tmp_path, name),
        )

        result = resolve_aur_deps(pkgbuild, None)
        assert "${_undefined[@]}" not in queried
        assert queried == ["realpkg"]
        assert [d.name for d in result] == ["realpkg"]


class TestResolveAllDeps:
    """Test resolve_all_deps which returns all dep types."""

    def test_mixed_deps(self, tmp_path, monkeypatch):
        """Returns AUR, repo, and installed deps."""
        pkgbuild = _make_pkgbuild(
            tmp_path, "mypkg", depends=["aurpkg", "repopkg", "installedpkg"]
        )
        aur_pkgbuild = _make_pkgbuild(tmp_path, "aurpkg")

        def mock_missing(specs):
            return [s for s in specs if _strip_version(s) in {"aurpkg", "repopkg"}]

        monkeypatch.setattr(
            "sysforge.primitives.aur_resolve._get_missing_deps", mock_missing,
        )
        monkeypatch.setattr(
            "sysforge.primitives.aur_resolve.repo_packages",
            lambda names: {n for n in names if n == "repopkg"},
        )
        monkeypatch.setattr(
            "sysforge.primitives.aur_resolve.aur_info",
            lambda names, strict=False: {n: {"Name": n} for n in names if n == "aurpkg"},
        )
        monkeypatch.setattr(
            "sysforge.primitives.aur_resolve.find_pkgbuild",
            lambda name, cfg: aur_pkgbuild,
        )

        result = resolve_all_deps(pkgbuild, None)
        sources = {d.name: d.source for d in result}
        assert sources["aurpkg"] == "aur"
        assert sources["repopkg"] == "repo"
        assert sources["installedpkg"] == "installed"


def test_shared_dep_records_every_requirer():
    """A dep reached from a second target must name it too, or a refusal of
    that dep (3.0.0-F3) misses the second target."""
    from sysforge.primitives.aur_resolve import ResolvedDep, _resolve_deps
    visited = {"libdep": ResolvedDep(name="libdep", source="aur", required_by=["a"])}
    _resolve_deps(["libdep>=2"], None, False, visited, set(), [], depth=0,
                  required_by="b")
    assert visited["libdep"].required_by == ["a", "b"]
    _resolve_deps(["libdep"], None, False, visited, set(), [], depth=0,
                  required_by="b")
    assert visited["libdep"].required_by == ["a", "b"]  # no duplicates


@pytest.mark.parametrize(("spec", "name"), [
    ("cmake>=3.16", "cmake"),
    ("llvm-pgo-data>=${pkgver%%.*}", "llvm-pgo-data"),
    ("llvm-pgo-data<$((${pkgver%%.*} + 1))", "llvm-pgo-data"),
    ("${_pydeps[@]/#/python-}", None),
    ("lib-${foo}>=2", None),
    ("$(uname -m)", None),
    ("", None),
])
def test_dep_name(spec, name):
    from sysforge.primitives.aur_resolve import dep_name
    assert dep_name(spec) == name


def test_resolver_checks_the_bare_name_when_the_version_is_unresolved(monkeypatch):
    from sysforge.primitives import aur_resolve
    asked = []
    monkeypatch.setattr(aur_resolve, "_get_missing_deps",
                        lambda specs: asked.extend(specs) or [])
    aur_resolve._resolve_deps(
        ["cmake>=3", "llvm-pgo-data>=${pkgver%%.*}", "$(uname -m)"],
        None, False, {}, set(), [], 0, "llvm")
    assert asked == ["cmake>=3", "llvm-pgo-data"]

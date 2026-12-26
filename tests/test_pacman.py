"""
test_pacman.py — tests for pacman.py: collect_builddeps, filter_missing_deps,
get_installed_version, snapshot_pkg_dir.
"""
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch, MagicMock

import pytest

from sysforge.primitives import pacman
from sysforge.primitives.pacman import (
    cached_pkg_files_for,
    cached_repo_pkg_file,
    collect_builddeps,
    detect_orphan_artifacts,
    filter_missing_deps,
    filter_pkgs_to_installed,
    get_installed_version,
    get_all_installed_packages,
    get_foreign_packages,
    get_pacman_cache_dirs,
    get_pacman_sync_version,
    get_pkgbase,
    get_sync_pkgbase,
    is_installed_repo_pkgbase,
    pkg_supersedes_installed,
    read_pkg_replaces_from_file,
    read_pkginfo_relations,
    read_pkgname_from_file,
    snapshot_pkg_dir,
)


@pytest.fixture(autouse=True)
def _force_non_root(monkeypatch):
    monkeypatch.setattr("sysforge.primitives.privilege.os.geteuid", lambda: 1000)


# ---------------------------------------------------------------------------
# collect_builddeps over makedepends (version stripping, dedup, bad files)
# ---------------------------------------------------------------------------

class TestCollectBuilddepsMakedepends:

    def _write_pkgbuild(self, tmp_path, name, makedepends):
        d = tmp_path / name
        d.mkdir()
        p = d / "PKGBUILD"
        if isinstance(makedepends, list):
            deps_str = " ".join(f"'{d}'" for d in makedepends)
            p.write_text(f"pkgname={name}\nmakedepends=({deps_str})\n")
        else:
            p.write_text(f"pkgname={name}\nmakedepends=('{makedepends}')\n")
        return p

    def test_empty_input(self):
        assert collect_builddeps([]) == []

    def test_strips_version_constraints(self, tmp_path):
        p = self._write_pkgbuild(tmp_path, "foo", ["cmake>=3.16", "python>3.10", "git"])
        result = collect_builddeps([p])
        assert "cmake" in result
        assert "python" in result
        assert "git" in result
        # Version constraints stripped
        assert not any(">=" in d for d in result)

    def test_sorted_unique(self, tmp_path):
        p1 = self._write_pkgbuild(tmp_path, "a", ["cmake", "git"])
        p2 = self._write_pkgbuild(tmp_path, "b", ["cmake", "python"])
        result = collect_builddeps([p1, p2])
        assert result == sorted(set(result))
        assert result.count("cmake") == 1

    def test_bad_pkgbuild_skipped(self, tmp_path):
        bad = tmp_path / "bad" / "PKGBUILD"
        bad.parent.mkdir()
        bad.write_text("this is not valid\n")
        result = collect_builddeps([bad])
        assert result == []


# ---------------------------------------------------------------------------
# collect_builddeps — depends + makedepends + checkdepends (the full set
# makepkg requires present before a -s-stripped build)
# ---------------------------------------------------------------------------

class TestCollectBuilddeps:

    def _write(self, tmp_path, name, *, depends=(), makedepends=(), checkdepends=()):
        d = tmp_path / name
        d.mkdir()
        p = d / "PKGBUILD"

        def arr(key, vals):
            return f"{key}=({' '.join(repr(v) for v in vals)})\n" if vals else ""

        p.write_text(
            f"pkgname={name}\n"
            + arr("depends", depends)
            + arr("makedepends", makedepends)
            + arr("checkdepends", checkdepends)
        )
        return p

    def test_unions_all_three_arrays(self, tmp_path):
        p = self._write(
            tmp_path, "foo",
            depends=["pyside6", "glibc"],
            makedepends=["cmake"],
            checkdepends=["python-pytest"],
        )
        result = collect_builddeps([p])
        assert set(result) == {"pyside6", "glibc", "cmake", "python-pytest"}

    def test_includes_runtime_depends_unlike_makedeps(self, tmp_path):
        """The whole point of the pyside6 fix: a repo runtime dep is collected,
        not only makedepends."""
        p = self._write(tmp_path, "foo", depends=["pyside6"], makedepends=["cmake"])
        assert "pyside6" in collect_builddeps([p])

    def test_unreadable_pkgbuild_warns_and_is_skipped_by_default(self, tmp_path):
        assert collect_builddeps([tmp_path / "gone" / "PKGBUILD"]) == []

    def test_strict_reraises_an_unreadable_pkgbuild(self, tmp_path):
        """3.2.0-B19: the sandbox resolver must tell "no deps" from "unreadable"."""
        with pytest.raises(OSError):
            collect_builddeps([tmp_path / "gone" / "PKGBUILD"], strict=True)

    def test_strips_versions_and_skips_unresolved(self, tmp_path):
        p = self._write(
            tmp_path, "foo",
            depends=["glibc>=2.0", "${_pydeps[@]/#/python-}"],
            makedepends=["cmake>=3.16"],
        )
        result = collect_builddeps([p])
        assert "glibc" in result and "cmake" in result
        assert not any(">=" in d for d in result)
        # The un-evaluated shell token is dropped, never handed to pacman -S.
        assert not any("$" in d or "{" in d for d in result)


# ---------------------------------------------------------------------------
# filter_missing_deps (mocked subprocess)
# ---------------------------------------------------------------------------

class TestFilterMissingDeps:

    def test_empty_list(self):
        assert filter_missing_deps([]) == []

    @patch("sysforge.primitives.pacman.subprocess.run")
    def test_all_satisfied(self, mock_run):
        mock_run.return_value = MagicMock(stdout="", returncode=0)
        result = filter_missing_deps(["cmake", "git"])
        assert result == []

    @patch("sysforge.primitives.pacman.subprocess.run")
    def test_some_missing(self, mock_run):
        mock_run.return_value = MagicMock(stdout="cmake\n", returncode=127)
        result = filter_missing_deps(["cmake", "git"])
        assert result == ["cmake"]


# ---------------------------------------------------------------------------
# get_installed_version (mocked subprocess)
# ---------------------------------------------------------------------------

class TestGetInstalledVersion:

    @patch("sysforge.primitives.pacman.subprocess.run")
    def test_installed(self, mock_run):
        mock_run.return_value = MagicMock(
            stdout="htop 3.3.0-1\n", returncode=0
        )
        assert get_installed_version("htop") == "3.3.0-1"

    @patch("sysforge.primitives.pacman.subprocess.run")
    def test_not_installed(self, mock_run):
        mock_run.return_value = MagicMock(stdout="", returncode=1)
        assert get_installed_version("nonexistent") is None


# ---------------------------------------------------------------------------
# get_all_installed_packages (mocked subprocess)
# ---------------------------------------------------------------------------

class TestGetAllInstalledPackages:

    @patch("sysforge.primitives.pacman.subprocess.run")
    def test_parses_output(self, mock_run):
        mock_run.return_value = MagicMock(
            stdout="htop 3.3.0-1\nneovim 0.10.0-1\n", returncode=0
        )
        result = get_all_installed_packages()
        assert result == {"htop": "3.3.0-1", "neovim": "0.10.0-1"}

    @patch("sysforge.primitives.pacman.subprocess.run")
    def test_error_returns_empty(self, mock_run):
        mock_run.return_value = MagicMock(stdout="", returncode=1)
        assert get_all_installed_packages() == {}


# ---------------------------------------------------------------------------
# get_foreign_packages (mocked subprocess)
# ---------------------------------------------------------------------------

class TestGetForeignPackages:

    @patch("sysforge.primitives.pacman.subprocess.run")
    def test_parses_output(self, mock_run):
        mock_run.return_value = MagicMock(
            stdout="sysforge-git 0.2.0-1\nyay 12.4.2-1\n", returncode=0
        )
        result = get_foreign_packages()
        assert result == {"sysforge-git": "0.2.0-1", "yay": "12.4.2-1"}


# ---------------------------------------------------------------------------
# get_pacman_sync_version (mocked subprocess)
# ---------------------------------------------------------------------------

class TestGetPacmanSyncVersion:

    @patch("sysforge.primitives.pacman.subprocess.run")
    def test_found(self, mock_run):
        mock_run.return_value = MagicMock(
            stdout="Repository      : extra\nName            : htop\nVersion         : 3.3.0-1\n",
            returncode=0,
        )
        assert get_pacman_sync_version("htop") == "3.3.0-1"

    @patch("sysforge.primitives.pacman.subprocess.run")
    def test_not_found(self, mock_run):
        mock_run.return_value = MagicMock(stdout="", returncode=1)
        assert get_pacman_sync_version("nonexistent") is None


class TestGetSyncPkgbase:
    """3.5.0-B13: the sync DB's %BASE%, via pacman's own --print-format."""

    @patch("sysforge.primitives.pacman.subprocess.run")
    def test_split_member_reports_its_pkgbase(self, mock_run):
        mock_run.return_value = MagicMock(stdout="clang llvm\n", returncode=0)
        assert get_sync_pkgbase("clang") == "llvm"
        argv = mock_run.call_args.args[0]
        # -dd: print only the target, never the dependencies it would pull in.
        assert "-Sddp" in argv and "%n %e" in argv and argv[-1] == "clang"

    @patch("sysforge.primitives.pacman.subprocess.run")
    def test_not_in_any_repo_is_none(self, mock_run):
        mock_run.return_value = MagicMock(stdout="", returncode=1)
        assert get_sync_pkgbase("some-aur-pkg") is None

    @patch("sysforge.primitives.pacman.subprocess.run")
    def test_line_for_another_name_is_ignored(self, mock_run):
        mock_run.return_value = MagicMock(stdout="other llvm\n", returncode=0)
        assert get_sync_pkgbase("clang") is None


class TestIsInstalledRepoPkgbase:
    """3.5.0-B17: a split repo pkgbase (linux-tools) is no sync-DB pkgname, so
    it is recognised through an installed member whose sync %BASE% agrees."""

    def _local(self, monkeypatch, bases):
        from sysforge.primitives import pacman
        monkeypatch.setattr(
            pacman, "get_all_package_fields",
            lambda *s, **k: {n: {"%BASE%": [b]} for n, b in bases.items()})

    def test_installed_split_member_in_the_repo(self, monkeypatch):
        from sysforge.primitives import pacman
        self._local(monkeypatch, {"bpftool": "linux-tools", "perf": "linux-tools"})
        monkeypatch.setattr(pacman, "get_sync_pkgbase",
                            lambda n: "linux-tools" if n == "perf" else None)
        assert is_installed_repo_pkgbase("linux-tools")

    def test_local_build_whose_name_the_repo_files_elsewhere(self, monkeypatch):
        from sysforge.primitives import pacman
        self._local(monkeypatch, {"mytool": "mytool-git"})
        monkeypatch.setattr(pacman, "get_sync_pkgbase", lambda n: "mytool")
        assert not is_installed_repo_pkgbase("mytool-git")

    def test_no_installed_member(self, monkeypatch):
        from sysforge.primitives import pacman
        self._local(monkeypatch, {"other": "other"})
        monkeypatch.setattr(pacman, "get_sync_pkgbase", lambda n: n)
        assert not is_installed_repo_pkgbase("linux-tools")


# ---------------------------------------------------------------------------
# checkupdates_map
# ---------------------------------------------------------------------------

from sysforge.primitives.pacman import checkupdates_map as _checkupdates_map


class TestCheckupdatesMap:

    @patch("sysforge.primitives.pacman.subprocess.run")
    def test_parses_arrow_format(self, mock_run):
        mock_run.return_value = MagicMock(
            stdout="linux 6.1.0-1 -> 6.2.0-1\nfirefox 130.0-1 -> 131.0-1\n",
            stderr="",
            returncode=0,
        )
        assert _checkupdates_map() == {
            "linux": "6.2.0-1",
            "firefox": "131.0-1",
        }

    @patch("sysforge.primitives.pacman.subprocess.run")
    def test_exit_2_means_no_updates(self, mock_run):
        mock_run.return_value = MagicMock(
            stdout="", stderr="", returncode=2,
        )
        assert _checkupdates_map() == {}

    @patch("sysforge.primitives.pacman.subprocess.run")
    def test_missing_binary_returns_none(self, mock_run):
        mock_run.side_effect = FileNotFoundError
        assert _checkupdates_map() is None

    @patch("sysforge.primitives.pacman.subprocess.run")
    def test_error_exit_returns_none(self, mock_run):
        mock_run.return_value = MagicMock(
            stdout="", stderr="db not writable", returncode=1,
        )
        assert _checkupdates_map() is None

    @patch("sysforge.primitives.pacman.subprocess.run")
    def test_ignores_malformed_lines(self, mock_run):
        mock_run.return_value = MagicMock(
            stdout="linux 6.1.0-1 -> 6.2.0-1\n# comment\nbroken-line\n",
            stderr="",
            returncode=0,
        )
        assert _checkupdates_map() == {"linux": "6.2.0-1"}


# ---------------------------------------------------------------------------
# snapshot_pkg_dir
# ---------------------------------------------------------------------------

class TestSnapshotPkgDir:

    def test_nonexistent_dir(self, tmp_path):
        result = snapshot_pkg_dir(tmp_path / "nope")
        assert result == frozenset()

    def test_finds_packages(self, tmp_path):
        (tmp_path / "foo-1.0-1-x86_64.pkg.tar.zst").touch()
        (tmp_path / "bar-2.0-1-x86_64.pkg.tar.xz").touch()
        (tmp_path / "bar-2.0-1-x86_64.pkg.tar.zst.sig").touch()
        (tmp_path / "unrelated.txt").touch()
        result = snapshot_pkg_dir(tmp_path)
        names = {p.name for p in result}
        assert "foo-1.0-1-x86_64.pkg.tar.zst" in names
        assert "bar-2.0-1-x86_64.pkg.tar.xz" in names
        assert "bar-2.0-1-x86_64.pkg.tar.zst.sig" not in names
        assert "unrelated.txt" not in names

    def test_uncompressed_pkg_tar(self, tmp_path):
        (tmp_path / "foo-1.0-1-x86_64.pkg.tar").touch()
        result = snapshot_pkg_dir(tmp_path)
        assert len(result) == 1


# ---------------------------------------------------------------------------
# read_pkgname_from_file
# ---------------------------------------------------------------------------

class TestReadPkgnameFromFile:

    @patch("sysforge.primitives.pacman.subprocess.run")
    def test_reads_pkgname(self, mock_run):
        mock_run.return_value = MagicMock(
            stdout="pkgname = foo-bar-git\npkgver = 1.0.0\n",
            returncode=0,
        )
        pkg = "/tmp/foo-bar-git-1.0.0-1-x86_64.pkg.tar.zst"
        assert read_pkgname_from_file(pkg) == "foo-bar-git"

    @patch("sysforge.primitives.pacman.subprocess.run")
    def test_missing_pkgname_field(self, mock_run):
        mock_run.return_value = MagicMock(stdout="pkgver = 1.0.0\n", returncode=0)
        assert read_pkgname_from_file("/tmp/x.pkg.tar.zst") is None

    @patch("sysforge.primitives.pacman.subprocess.run")
    def test_bsdtar_failure(self, mock_run):
        mock_run.return_value = MagicMock(stdout="", returncode=1)
        assert read_pkgname_from_file("/tmp/x.pkg.tar.zst") is None

    @patch("sysforge.primitives.pacman.subprocess.run", side_effect=FileNotFoundError)
    def test_bsdtar_not_installed(self, _mock_run):
        assert read_pkgname_from_file("/tmp/x.pkg.tar.zst") is None


# ---------------------------------------------------------------------------
# read_pkginfo_relations
# ---------------------------------------------------------------------------

class TestReadPkginfoRelations:

    @patch("sysforge.primitives.pacman.subprocess.run")
    def test_reads_runtime_depends_and_provides(self, mock_run):
        """``depend`` is singular in .PKGINFO; makedepends are not runtime edges.
        A versioned provide keeps its exact form too, for soname deps."""
        mock_run.return_value = MagicMock(
            stdout=("pkgname = vulkan-headers-git\ndepend = glibc>=2.40\n"
                    "makedepend = cmake\nprovides = vulkan-headers=1:1.4.330\n"),
            returncode=0,
        )
        assert read_pkginfo_relations("/tmp/x.pkg.tar") == {
            "depend": {"glibc"},
            "provides": {"vulkan-headers", "vulkan-headers=1:1.4.330"},
        }

    @patch("sysforge.primitives.pacman.subprocess.run", side_effect=FileNotFoundError)
    def test_unreadable_is_empty(self, _mock_run):
        assert read_pkginfo_relations("/tmp/x.pkg.tar") == {
            "depend": set(), "provides": set(),
        }


# ---------------------------------------------------------------------------
# read_pkg_replaces_from_file
# ---------------------------------------------------------------------------

class TestReadPkgReplacesFromFile:

    @patch("sysforge.primitives.pacman.subprocess.run")
    def test_reads_replaces(self, mock_run):
        mock_run.return_value = MagicMock(
            stdout="pkgname = mesa-sysforge\nreplaces = mesa\nreplaces = mesa-libgl\n",
            returncode=0,
        )
        assert read_pkg_replaces_from_file("/tmp/mesa-sysforge.pkg.tar.zst") == {
            "mesa", "mesa-libgl",
        }

    @patch("sysforge.primitives.pacman.subprocess.run")
    def test_no_replaces_field(self, mock_run):
        mock_run.return_value = MagicMock(stdout="pkgname = foo\n", returncode=0)
        assert read_pkg_replaces_from_file("/tmp/x.pkg.tar.zst") == set()

    @patch("sysforge.primitives.pacman.subprocess.run", side_effect=FileNotFoundError)
    def test_bsdtar_not_installed(self, _mock_run):
        assert read_pkg_replaces_from_file("/tmp/x.pkg.tar.zst") == set()


# ---------------------------------------------------------------------------
# pkg_supersedes_installed
# ---------------------------------------------------------------------------

class TestPkgSupersedesInstalled:
    """The one home for "this built package deliberately displaces an installed
    one". Two idioms mean the same thing: an explicit ``replaces``, and the AUR
    ``-git`` drop-in pair (``conflict`` + ``provides`` naming the same package).
    Note .PKGINFO spells conflicts singular (``conflict = x``) but replaces
    plural — see makepkg's write_kv_pair calls."""

    def _pkginfo(self, text):
        return patch("sysforge.primitives.pacman.subprocess.run",
                     return_value=MagicMock(stdout=text, returncode=0))

    def test_explicit_replaces(self):
        with self._pkginfo("pkgname = mesa-sysforge\nreplaces = mesa\n"):
            assert pkg_supersedes_installed("/tmp/p.pkg.tar", {"mesa"}) == {"mesa"}

    def test_dropin_conflict_plus_provides(self):
        """wayland-git: `conflict = wayland` + `provides = wayland=<ver>` and no
        `replaces` at all — the canonical AUR -git drop-in declaration."""
        info = ("pkgname = wayland-git\n"
                "conflict = wayland\n"
                "provides = wayland=1.26.0.r3.g5a81983\n"
                "provides = libwayland-client.so=0-64\n")
        with self._pkginfo(info):
            assert pkg_supersedes_installed("/tmp/p.pkg.tar", {"wayland"}) == {"wayland"}

    def test_conflict_without_provides_is_not_a_dropin(self):
        """A bare conflict is an *unexpected* collision, not a drop-in — it must
        not be auto-confirmed, so the transaction still aborts for review."""
        with self._pkginfo("pkgname = foo\nconflict = bar\n"):
            assert pkg_supersedes_installed("/tmp/p.pkg.tar", {"bar"}) == set()

    def test_provides_without_conflict_is_not_a_dropin(self):
        with self._pkginfo("pkgname = foo\nprovides = bar=1\n"):
            assert pkg_supersedes_installed("/tmp/p.pkg.tar", {"bar"}) == set()

    def test_ignores_names_that_are_not_installed(self):
        info = "pkgname = wayland-git\nconflict = wayland\nprovides = wayland=1\n"
        with self._pkginfo(info):
            assert pkg_supersedes_installed("/tmp/p.pkg.tar", {"mesa"}) == set()

    def test_a_package_never_supersedes_itself(self):
        """AUR cbonsai declares `provides=(cbonsai) conflicts=(cbonsai)`.
        Reinstalling it is no drop-in, and counting it would put ``--ask=4`` on
        the whole batch, confirming any other conflict in it (4.0.0-B4)."""
        info = "pkgname = cbonsai\nconflict = cbonsai\nprovides = cbonsai\n"
        with self._pkginfo(info):
            assert pkg_supersedes_installed("/tmp/p.pkg.tar", {"cbonsai"}) == set()

    @patch("sysforge.primitives.pacman.subprocess.run", side_effect=FileNotFoundError)
    def test_unreadable_is_empty(self, _mock_run):
        assert pkg_supersedes_installed("/tmp/p.pkg.tar", {"wayland"}) == set()


# ---------------------------------------------------------------------------
# filter_pkgs_to_installed
# ---------------------------------------------------------------------------

class TestFilterPkgsToInstalled:
    """Split-pkgbase rebuilds emit a .pkg.tar per pkgname; only install
    files for pkgnames already on the system."""

    @patch("sysforge.primitives.pacman.read_pkgname_from_file")
    def test_keeps_only_installed(self, mock_read):
        pkg_map = {
            "/tmp/foo-1-1.pkg.tar.zst": "foo",
            "/tmp/foo-bar-1-1.pkg.tar.zst": "foo-bar",
            "/tmp/foo-dev-1-1.pkg.tar.zst": "foo-dev",
        }
        mock_read.side_effect = lambda p: pkg_map[str(p)]
        keep, dropped = filter_pkgs_to_installed(list(pkg_map), installed={"foo", "foo-dev"})
        expected = {"/tmp/foo-1-1.pkg.tar.zst", "/tmp/foo-dev-1-1.pkg.tar.zst"}
        assert set(str(p) for p in keep) == expected
        assert [pn for _, pn in dropped] == ["foo-bar"]

    @patch("sysforge.primitives.pacman.read_pkg_replaces_from_file")
    @patch("sysforge.primitives.pacman.read_pkgname_from_file")
    def test_keeps_renamed_pkg_that_replaces_installed(self, mock_name, mock_repl):
        # A conflict-mode `-sysforge` rebuild (mesa --pgo=use) emits
        # `mesa-sysforge`, whose pkgname is on neither the installed nor the
        # requested list — but it `replaces = mesa`, which IS installed, so it
        # must be kept, not dropped as a stray split sub-package.
        mock_name.return_value = "mesa-sysforge"
        mock_repl.return_value = {"mesa"}
        keep, dropped = filter_pkgs_to_installed(
            ["/tmp/mesa-sysforge-1-1.pkg.tar.zst"], installed={"mesa"},
        )
        assert [str(p) for p in keep] == ["/tmp/mesa-sysforge-1-1.pkg.tar.zst"]
        assert dropped == []

    @patch("sysforge.primitives.pacman.read_pkg_replaces_from_file", return_value=set())
    @patch("sysforge.primitives.pacman.read_pkgname_from_file", return_value=None)
    def test_unreadable_file_kept(self, _mock_read, _mock_repl):
        # If we can't determine pkgname, fall through to pacman to surface the error.
        keep, dropped = filter_pkgs_to_installed(["/tmp/x.pkg.tar.zst"], installed=set())
        assert keep == ["/tmp/x.pkg.tar.zst"]
        assert dropped == []

    @patch("sysforge.primitives.pacman.read_pkgname_from_file")
    def test_empty_input(self, _mock_read):
        keep, dropped = filter_pkgs_to_installed([], installed={"foo"})
        assert keep == []
        assert dropped == []


# ---------------------------------------------------------------------------
# batch_install_pkgs interactivity (B6)
# ---------------------------------------------------------------------------

from sysforge.primitives.pacman import batch_install_pkgs


class TestBatchInstallPkgsInteractive:
    """``--interactive`` must thread a real TTY prompt through the final
    ``pacman -U`` so a package-conflict question is put to the operator
    instead of being auto-answered ``N`` by ``--noconfirm`` (B6)."""

    def _make_pkg(self, tmp_path):
        p = tmp_path / "foo-1-1-x86_64.pkg.tar.zst"
        p.write_bytes(b"")
        return p

    @staticmethod
    def _pacman_call(mock_run):
        # read_pkgname_from_file (post-install marker) runs its own bsdtar
        # subprocess; the pacman -U call is the first invocation.
        return mock_run.call_args_list[0]

    @patch("sysforge.primitives.pacman.pkg_supersedes_installed",
           return_value=set())
    @patch("sysforge.primitives.pacman.get_all_installed_packages",
           return_value={})
    @patch("sysforge.primitives.pacman.read_pkgname_from_file", return_value="foo")
    @patch("sysforge.primitives.install_reconcile.record_self_install")
    @patch("sysforge.primitives.pacman.subprocess.run")
    def test_default_is_noconfirm(self, mock_run, _rec, _rd, _inst, _repl, tmp_path):
        mock_run.return_value = MagicMock(returncode=0, stderr="")
        assert batch_install_pkgs([self._make_pkg(tmp_path)]) is True
        call = self._pacman_call(mock_run)
        assert "--noconfirm" in call.args[0]

    @patch("sysforge.primitives.pacman.read_pkgname_from_file", return_value="foo")
    @patch("sysforge.primitives.install_reconcile.record_self_install")
    @patch("sysforge.primitives.pacman.run_logged_transaction", return_value=(0, []))
    def test_interactive_drops_noconfirm_and_runs_logged(
        self, mock_tx, _rec, _rd, tmp_path
    ):
        """The conflict prompt must reach the operator, and (3.3.0-B21) the
        output is kept: interactive installs go through the pty transaction,
        which leaves stdin inherited and tees into the run log."""
        assert batch_install_pkgs(
            [self._make_pkg(tmp_path)], interactive=True
        ) is True
        argv = mock_tx.call_args.args[0]
        assert "--noconfirm" not in argv and argv[-1].endswith(".pkg.tar.zst")

    def test_interactive_failure_logs_captured_tail(self, tmp_path, pacman_tx, capsys):
        pacman_tx.returncode = 1
        pacman_tx.tail = ["error: failed to commit transaction (conflicting files)"]
        assert batch_install_pkgs([self._make_pkg(tmp_path)], interactive=True) is False
        assert "conflicting files" in capsys.readouterr().err


class TestBatchInstallPkgsConflictRename:
    """A deliberate drop-in replacement — a conflict-mode ``-sysforge`` rename,
    or an AUR ``-git`` package conflicting with and providing the stock name —
    is not auto-processed by pacman on a local ``-U``, so under ``--noconfirm``
    the conflict prompt is declined (default N) and the transaction aborts.
    When a built pkg supersedes something installed, pass ``--ask=4``
    (ALPM_QUESTION_CONFLICT_PKG) to auto-confirm that intended removal;
    otherwise leave the prompt at its safe default. Which packages qualify is
    ``pkg_supersedes_installed``'s call (tested separately); these tests cover
    the wiring."""

    def _make_pkg(self, tmp_path, name="mesa-sysforge"):
        p = tmp_path / f"{name}-1-1-x86_64.pkg.tar.zst"
        p.write_bytes(b"")
        return p

    @patch("sysforge.primitives.pacman.batch_conflict_questions",
           return_value={"mesa"})
    @patch("sysforge.primitives.pacman.get_all_installed_packages",
           return_value={"mesa": "1:26.1.3-2"})
    @patch("sysforge.primitives.pacman.pkg_supersedes_installed",
           return_value={"mesa"})
    @patch("sysforge.primitives.pacman.read_pkgname_from_file",
           return_value="mesa-sysforge")
    @patch("sysforge.primitives.install_reconcile.record_self_install")
    @patch("sysforge.primitives.pacman.subprocess.run")
    def test_replaces_installed_auto_confirms_conflict(
        self, mock_run, _rec, _name, _repl, _inst, _q, tmp_path
    ):
        mock_run.return_value = MagicMock(returncode=0, stderr="")
        assert batch_install_pkgs([self._make_pkg(tmp_path)]) is True
        argv = mock_run.call_args_list[0].args[0]
        assert "--noconfirm" in argv
        assert "--ask=4" in argv

    @patch("sysforge.primitives.pacman.get_all_installed_packages",
           return_value={"some-other-pkg": "1-1"})
    @patch("sysforge.primitives.pacman.pkg_supersedes_installed",
           return_value=set())
    @patch("sysforge.primitives.pacman.read_pkgname_from_file",
           return_value="foo")
    @patch("sysforge.primitives.install_reconcile.record_self_install")
    @patch("sysforge.primitives.pacman.subprocess.run")
    def test_no_replaces_leaves_conflict_prompt_at_default(
        self, mock_run, _rec, _name, _repl, _inst, tmp_path
    ):
        mock_run.return_value = MagicMock(returncode=0, stderr="")
        assert batch_install_pkgs([self._make_pkg(tmp_path, "foo")]) is True
        argv = mock_run.call_args_list[0].args[0]
        assert not any(str(a).startswith("--ask") for a in argv)

    @patch("sysforge.primitives.pacman.get_all_installed_packages")
    @patch("sysforge.primitives.pacman.pkg_supersedes_installed",
           return_value={"mesa"})
    @patch("sysforge.primitives.pacman.read_pkgname_from_file",
           return_value="mesa-sysforge")
    @patch("sysforge.primitives.install_reconcile.record_self_install")
    def test_interactive_never_adds_ask(
        self, _rec, _name, _repl, mock_inst, tmp_path, pacman_tx
    ):
        # Interactive runs let the operator answer the prompt — no --ask, and
        # the installed-set query is never needed.
        assert batch_install_pkgs(
            [self._make_pkg(tmp_path)], interactive=True
        ) is True
        argv = pacman_tx.calls[0]
        assert not any(str(a).startswith("--ask") for a in argv)
        mock_inst.assert_not_called()


    @patch("sysforge.primitives.pacman.batch_conflict_questions",
           return_value={"wayland", "libfoo"})
    @patch("sysforge.primitives.pacman.get_all_installed_packages",
           return_value={"wayland": "1.24-1", "libfoo": "1-1"})
    @patch("sysforge.primitives.pacman.pkg_supersedes_installed",
           side_effect=lambda p, _i: {"wayland"} if "wayland-git" in str(p) else set())
    @patch("sysforge.primitives.install_reconcile.record_self_install")
    @patch("sysforge.primitives.pacman.subprocess.run")
    def test_drop_in_beside_an_unrelated_conflict_withholds_ask(
        self, mock_run, _rec, _sup, _inst, _q, tmp_path
    ):
        """4.0.0-B5: pacman applies --ask=4 to every conflict question, so a
        drop-in in the same batch as an unrelated conflict would remove the
        unrelated package unasked. The flag is withheld; pacman answers N."""
        mock_run.return_value = MagicMock(returncode=0, stderr="")
        batch_install_pkgs([self._make_pkg(tmp_path, "wayland-git"),
                            self._make_pkg(tmp_path, "bar")])
        argv = mock_run.call_args_list[0].args[0]
        assert "--noconfirm" in argv
        assert not any(str(a).startswith("--ask") for a in argv)

    @patch("sysforge.primitives.pacman.batch_conflict_questions",
           return_value={"wayland"})
    @patch("sysforge.primitives.pacman.get_all_installed_packages",
           return_value={"wayland": "1.24-1"})
    @patch("sysforge.primitives.pacman.pkg_supersedes_installed",
           return_value={"wayland"})
    @patch("sysforge.primitives.install_reconcile.record_self_install")
    @patch("sysforge.primitives.pacman.subprocess.run")
    def test_drop_in_whose_only_conflict_is_its_own_keeps_ask(
        self, mock_run, _rec, _sup, _inst, _q, tmp_path
    ):
        mock_run.return_value = MagicMock(returncode=0, stderr="")
        batch_install_pkgs([self._make_pkg(tmp_path, "wayland-git")])
        assert "--ask=4" in mock_run.call_args_list[0].args[0]

    @patch("sysforge.primitives.pacman.batch_conflict_questions")
    @patch("sysforge.primitives.pacman.get_all_installed_packages",
           return_value={"foo": "1-1"})
    @patch("sysforge.primitives.pacman.pkg_supersedes_installed",
           return_value=set())
    @patch("sysforge.primitives.install_reconcile.record_self_install")
    @patch("sysforge.primitives.pacman.subprocess.run")
    def test_no_drop_in_skips_the_conflict_prediction(
        self, mock_run, _rec, _sup, _inst, mock_q, tmp_path
    ):
        mock_run.return_value = MagicMock(returncode=0, stderr="")
        batch_install_pkgs([self._make_pkg(tmp_path, "foo")])
        mock_q.assert_not_called()


class TestConflictQuestions:
    """4.0.0-B5: which installed packages a -U would ask to remove."""

    def test_built_conflict_naming_an_installed_package(self):
        from sysforge.primitives.pacman import conflict_questions
        batch = [("wayland-git", ["wayland"], ["wayland=1.25"])]
        installed = [("wayland", [], []), ("htop", [], [])]
        assert conflict_questions(batch, installed) == {"wayland"}

    def test_built_conflict_matching_an_installed_provide(self):
        from sysforge.primitives.pacman import conflict_questions
        batch = [("bar", ["libfoo<2"], [])]
        installed = [("libfoo-git", [], ["libfoo=1.9"])]
        assert conflict_questions(batch, installed) == {"libfoo-git"}

    def test_installed_conflict_naming_a_built_package_or_provide(self):
        from sysforge.primitives.pacman import conflict_questions
        batch = [("mesa-git", [], ["mesa"])]
        installed = [("old-mesa-fork", ["mesa"], []), ("htop", [], [])]
        assert conflict_questions(batch, installed) == {"old-mesa-fork"}

    def test_a_package_the_batch_reinstalls_is_not_asked_about(self):
        from sysforge.primitives.pacman import conflict_questions
        batch = [("a", ["b"], []), ("b", [], [])]
        installed = [("b", [], []), ("a", ["c"], [])]
        assert conflict_questions(batch, installed) == set()

    def test_self_conflict_is_not_a_question(self):
        from sysforge.primitives.pacman import conflict_questions
        batch = [("cbonsai", ["cbonsai"], ["cbonsai"])]
        assert conflict_questions(batch, [("cbonsai", [], [])]) == set()

    def test_mixed_batch_names_both(self):
        from sysforge.primitives.pacman import conflict_questions
        batch = [("wayland-git", ["wayland"], ["wayland"]), ("bar", ["libfoo"], [])]
        installed = [("wayland", [], []), ("libfoo", [], []), ("htop", [], [])]
        assert conflict_questions(batch, installed) == {"wayland", "libfoo"}


# ---------------------------------------------------------------------------
# get_pkgbase
# ---------------------------------------------------------------------------

class TestGetPkgbase:

    def _make_db(self, tmp_path, pkgname, version, base=None, extra_fields=""):
        entry = tmp_path / f"{pkgname}-{version}"
        entry.mkdir()
        desc = f"%NAME%\n{pkgname}\n\n%VERSION%\n{version}\n"
        if base is not None:
            desc += f"\n%BASE%\n{base}\n"
        if extra_fields:
            desc += "\n" + extra_fields
        (entry / "desc").write_text(desc)
        return entry

    def test_split_package_returns_base(self, tmp_path):
        self._make_db(tmp_path, "linux-custom-headers", "6.19.12.arch1-1",
                      base="linux-custom")
        assert get_pkgbase("linux-custom-headers", root=tmp_path) == "linux-custom"

    def test_no_base_field_returns_none(self, tmp_path):
        self._make_db(tmp_path, "foo", "1.0-1", base=None)
        assert get_pkgbase("foo", root=tmp_path) is None

    def test_not_installed_returns_none(self, tmp_path):
        assert get_pkgbase("ghost", root=tmp_path) is None

    def test_missing_desc_returns_none(self, tmp_path):
        entry = tmp_path / "foo-1.0-1"
        entry.mkdir()
        assert get_pkgbase("foo", root=tmp_path) is None

    def test_base_equals_name_for_non_split(self, tmp_path):
        # Some packages record %BASE% even when pkgbase == pkgname.
        self._make_db(tmp_path, "vim", "9.1-1", base="vim")
        assert get_pkgbase("vim", root=tmp_path) == "vim"

    def test_only_first_value_after_base(self, tmp_path):
        # %BASE% is a single-value field; section ends at next blank or %TAG%.
        self._make_db(tmp_path, "linux-custom-headers", "6.19.12.arch1-1",
                      base="linux-custom",
                      extra_fields="%DESC%\nKernel headers\n")
        assert get_pkgbase("linux-custom-headers", root=tmp_path) == "linux-custom"


# ---------------------------------------------------------------------------
# detect_orphan_artifacts (C2)
# ---------------------------------------------------------------------------

class TestDetectOrphanArtifacts:
    def _mk_pkg(self, pkgdest, name: str, ver: str, rel: str = "1",
                arch: str = "x86_64", epoch: str = "0"):
        if epoch and epoch != "0":
            stem = f"{name}-{epoch}:{ver}-{rel}-{arch}.pkg.tar.zst"
        else:
            stem = f"{name}-{ver}-{rel}-{arch}.pkg.tar.zst"
        path = pkgdest / stem
        path.write_bytes(b"")
        return path

    def test_returns_empty_when_pkgdest_missing(self, tmp_path):
        result = detect_orphan_artifacts(tmp_path / "nope", {})
        assert result == {"superseded": []}

    def test_uninstalled_pkgname_is_not_classified(self, tmp_path):
        """Per spec: --prune wouldn't safely delete builds for
        not-installed packages (could be a kept-on-purpose kernel build, etc.),
        so don't list them as orphans."""
        self._mk_pkg(tmp_path, "ghostpkg", "1.0")
        with patch("sysforge.primitives.pacman.read_pkgname_from_file",
                   return_value="ghostpkg"):
            result = detect_orphan_artifacts(tmp_path, {})
        assert result == {"superseded": []}

    def test_classifies_superseded_when_artifact_older_than_installed(self, tmp_path):
        self._mk_pkg(tmp_path, "htop", "3.3.0")
        with patch("sysforge.primitives.pacman.read_pkgname_from_file",
                   return_value="htop"):
            result = detect_orphan_artifacts(tmp_path, {"htop": "3.4.0-1"})
        assert len(result["superseded"]) == 1

    def test_keeps_current_artifacts(self, tmp_path):
        """Same-version artifacts are not orphans — they are the current build."""
        self._mk_pkg(tmp_path, "htop", "3.4.0")
        with patch("sysforge.primitives.pacman.read_pkgname_from_file",
                   return_value="htop"):
            result = detect_orphan_artifacts(tmp_path, {"htop": "3.4.0-1"})
        assert result == {"superseded": []}

    def test_keeps_newer_artifacts(self, tmp_path):
        """Newer-than-installed = build hasn't been installed yet, not orphan."""
        self._mk_pkg(tmp_path, "htop", "3.5.0")
        with patch("sysforge.primitives.pacman.read_pkgname_from_file",
                   return_value="htop"):
            result = detect_orphan_artifacts(tmp_path, {"htop": "3.4.0-1"})
        assert result == {"superseded": []}

    def test_ignores_signature_files(self, tmp_path):
        (tmp_path / "ghostpkg-1.0-1-x86_64.pkg.tar.zst.sig").write_bytes(b"")
        with patch("sysforge.primitives.pacman.read_pkgname_from_file",
                   side_effect=AssertionError("must not scan .sig")):
            result = detect_orphan_artifacts(tmp_path, {})
        assert result == {"superseded": []}

    def test_unparseable_filename_is_skipped(self, tmp_path):
        """Filenames the parser can't decode pass through silently."""
        path = tmp_path / "weird-thing.pkg.tar.zst"
        path.write_bytes(b"")
        with patch("sysforge.primitives.pacman.read_pkgname_from_file",
                   return_value="otherpkg"):
            result = detect_orphan_artifacts(tmp_path, {"otherpkg": "1.0-1"})
        assert result == {"superseded": []}

    def test_pkginfo_unreadable_passes_through(self, tmp_path):
        """A package whose .PKGINFO can't be read isn't flagged."""
        self._mk_pkg(tmp_path, "broken", "1.0")
        with patch("sysforge.primitives.pacman.read_pkgname_from_file",
                   return_value=None):
            result = detect_orphan_artifacts(tmp_path, {"broken": "1.0-1"})
        assert result == {"superseded": []}

    def test_mixed_sweep_only_returns_superseded(self, tmp_path):
        """A mixed PKGDEST: untracked (kept-on-purpose) is filtered out,
        only the unambiguously-stale superseded files surface."""
        names = {
            (tmp_path / "kernel-custom-6.10.0-1-x86_64.pkg.tar.zst"): "kernel-custom",
            (tmp_path / "htop-3.3.0-1-x86_64.pkg.tar.zst"): "htop",
            (tmp_path / "htop-3.4.0-1-x86_64.pkg.tar.zst"): "htop",
        }
        for p in names:
            p.write_bytes(b"")

        def fake_read(path):
            return names[path]

        # kernel-custom is NOT in installed (the kept-on-purpose case).
        with patch("sysforge.primitives.pacman.read_pkgname_from_file",
                   side_effect=fake_read):
            result = detect_orphan_artifacts(tmp_path, {"htop": "3.4.0-1"})

        assert {p.name for p in result["superseded"]} == {
            "htop-3.3.0-1-x86_64.pkg.tar.zst"
        }
        # The kernel build is not in the result at all.
        assert all("kernel-custom" not in p.name for p in result["superseded"])


# ---------------------------------------------------------------------------
# get_pacman_cache_dirs / cached_pkg_files_for (offline rollback source)
# ---------------------------------------------------------------------------

class TestPacmanCache:
    def _cache(self, tmp_path, monkeypatch, files: dict[str, bool]):
        """files: archive name → whether a detached .sig sits beside it."""
        cache = tmp_path / "cache"
        cache.mkdir()
        for name, signed in files.items():
            (cache / name).touch()
            if signed:
                (cache / f"{name}.sig").touch()
        monkeypatch.setattr("sysforge.primitives.pacman.get_pacman_cache_dirs",
                            lambda: [tmp_path / "absent", cache])
        return cache

    def test_cached_repo_pkg_file_finds_signed_exact_version(self, tmp_path, monkeypatch):
        cache = self._cache(tmp_path, monkeypatch, {
            "llvm-libs-23.1.3-3-x86_64.pkg.tar.zst": True,
            "llvm-libs-23.1.3-2-x86_64.pkg.tar.zst": True,
        })
        assert cached_repo_pkg_file("llvm-libs", "23.1.3-3") == \
            cache / "llvm-libs-23.1.3-3-x86_64.pkg.tar.zst"

    def test_cached_repo_pkg_file_ignores_unsigned(self, tmp_path, monkeypatch):
        """A local build of the same version that reached the cache is not stock."""
        self._cache(tmp_path, monkeypatch, {"llvm-libs-23.1.3-3-x86_64.pkg.tar.zst": False})
        assert cached_repo_pkg_file("llvm-libs", "23.1.3-3") is None

    def test_cached_repo_pkg_file_prefix_collision(self, tmp_path, monkeypatch):
        self._cache(tmp_path, monkeypatch, {"llvm-libs-23.1.3-3-x86_64.pkg.tar.zst": True})
        assert cached_repo_pkg_file("llvm", "23.1.3-3") is None

    def test_cached_repo_pkg_file_epoch(self, tmp_path, monkeypatch):
        cache = self._cache(tmp_path, monkeypatch, {"mesa-1:26.2.5-1-x86_64.pkg.tar.zst": True})
        assert cached_repo_pkg_file("mesa", "1:26.2.5-1") == \
            cache / "mesa-1:26.2.5-1-x86_64.pkg.tar.zst"

    def test_cached_repo_pkg_file_absent(self, tmp_path, monkeypatch):
        self._cache(tmp_path, monkeypatch, {})
        assert cached_repo_pkg_file("llvm-libs", "23.1.3-3") is None

    def test_cache_dirs_default_when_no_conf(self, tmp_path, monkeypatch):
        monkeypatch.setattr("sysforge.primitives.pacman._PACMAN_CONF",
                            tmp_path / "absent.conf")
        assert get_pacman_cache_dirs() == [Path("/var/cache/pacman/pkg")]

    def test_cache_dirs_parsed_from_options(self, tmp_path, monkeypatch):
        conf = tmp_path / "pacman.conf"
        conf.write_text(
            "[options]\n"
            "CacheDir = /custom/cache /second/cache\n"
            "[core]\n"
            "CacheDir = /should/not/count\n"  # outside [options]
        )
        monkeypatch.setattr("sysforge.primitives.pacman._PACMAN_CONF", conf)
        dirs = get_pacman_cache_dirs()
        assert dirs == [Path("/custom/cache"), Path("/second/cache")]

    def test_cached_pkg_files_for_resolves_exact_version(self, tmp_path, monkeypatch):
        cache = tmp_path / "cache"
        cache.mkdir()
        # Two prefix-colliding names: llvm vs llvm-libs.
        (cache / "llvm-22.1.5-1-x86_64.pkg.tar.zst").touch()
        (cache / "llvm-libs-22.1.5-1-x86_64.pkg.tar.zst").touch()

        monkeypatch.setattr("sysforge.primitives.pacman.get_pacman_cache_dirs",
                            lambda: [cache])
        versions = {"llvm": "22.1.5-1", "llvm-libs": "22.1.5-1"}
        monkeypatch.setattr("sysforge.primitives.pacman.get_installed_version",
                            lambda n: versions.get(n))

        result = cached_pkg_files_for(["llvm", "llvm-libs"])
        assert result["llvm"].name == "llvm-22.1.5-1-x86_64.pkg.tar.zst"
        assert result["llvm-libs"].name == "llvm-libs-22.1.5-1-x86_64.pkg.tar.zst"

    def test_cached_pkg_files_for_missing_cache_is_none(self, tmp_path, monkeypatch):
        cache = tmp_path / "cache"
        cache.mkdir()
        # Installed but archive absent from the cache (e.g. paccache cleaned it).
        monkeypatch.setattr("sysforge.primitives.pacman.get_pacman_cache_dirs",
                            lambda: [cache])
        monkeypatch.setattr("sysforge.primitives.pacman.get_installed_version",
                            lambda n: "22.1.5-1")
        result = cached_pkg_files_for(["clang"])
        assert result["clang"] is None

    def test_cached_pkg_files_for_not_installed_is_none(self, tmp_path, monkeypatch):
        monkeypatch.setattr("sysforge.primitives.pacman.get_pacman_cache_dirs",
                            lambda: [tmp_path])
        monkeypatch.setattr("sysforge.primitives.pacman.get_installed_version",
                            lambda n: None)
        result = cached_pkg_files_for(["openmp"])
        assert result["openmp"] is None

    def test_cached_pkg_files_for_skips_wrong_version(self, tmp_path, monkeypatch):
        cache = tmp_path / "cache"
        cache.mkdir()
        # Only an older version is cached; the installed version isn't there.
        (cache / "lld-22.1.4-1-x86_64.pkg.tar.zst").touch()
        monkeypatch.setattr("sysforge.primitives.pacman.get_pacman_cache_dirs",
                            lambda: [cache])
        monkeypatch.setattr("sysforge.primitives.pacman.get_installed_version",
                            lambda n: "22.1.5-1")
        result = cached_pkg_files_for(["lld"])
        assert result["lld"] is None


# ---------------------------------------------------------------------------
# owners_of_paths (batched reverse owner lookup)
# ---------------------------------------------------------------------------



class TestOwnersOfPaths:

    def test_owners_of_paths_parses_batched_output(self, monkeypatch):
        calls = []

        def fake_run(argv, **kw):
            calls.append(argv)
            return SimpleNamespace(
                returncode=0,
                stdout=("/usr/bin/bash is owned by bash 5.3.15-1\n"
                        "/usr/bin/ls is owned by coreutils 9.11-2\n"),
                stderr="",
            )

        monkeypatch.setattr(pacman.subprocess, "run", fake_run)
        out = pacman.owners_of_paths(["/usr/bin/bash", "/usr/bin/ls"])
        assert out == {"/usr/bin/bash": "bash", "/usr/bin/ls": "coreutils"}
        # One subprocess for N paths — batching is the whole point.
        assert len(calls) == 1

    def test_owners_of_paths_omits_unowned(self, monkeypatch):
        def fake_run(argv, **kw):
            return SimpleNamespace(
                returncode=1,
                stdout="/usr/bin/bash is owned by bash 5.3.15-1\n",
                stderr="error: No package owns /usr/local/bin/custom\n",
            )

        monkeypatch.setattr(pacman.subprocess, "run", fake_run)
        out = pacman.owners_of_paths(["/usr/bin/bash", "/usr/local/bin/custom"])
        assert out == {"/usr/bin/bash": "bash"}

    def test_owners_of_paths_strips_trailing_slash_on_directory(self, monkeypatch):
        # pacman echoes directory paths with a trailing '/' even though the
        # query itself has none; the result must still key by the bare path.
        def fake_run(argv, **kw):
            return SimpleNamespace(
                returncode=0,
                stdout="/usr/lib/modules/6.1.0-arch1-1/ is owned by linux 6.1.0.arch1-1\n",
                stderr="",
            )

        monkeypatch.setattr(pacman.subprocess, "run", fake_run)
        out = pacman.owners_of_paths(["/usr/lib/modules/6.1.0-arch1-1"])
        assert out == {"/usr/lib/modules/6.1.0-arch1-1": "linux"}

    def test_owners_of_paths_empty_input_runs_nothing(self, monkeypatch):
        def boom(*a, **kw):
            raise AssertionError("should not run a subprocess for empty input")

        monkeypatch.setattr(pacman.subprocess, "run", boom)
        assert pacman.owners_of_paths([]) == {}


# ---------------------------------------------------------------------------
# owners_of (artifact-inventory ownership lookup: absent-vs-None contract)
# ---------------------------------------------------------------------------


class TestOwnersOf:

    def test_owners_of_batches_into_single_subprocess(self, monkeypatch):
        """The fallback must issue ONE `pacman -Qo` call, not one per file."""
        calls = []

        def fake_run(argv, **kw):
            calls.append(argv)
            return SimpleNamespace(
                returncode=1,
                stdout="/etc/a.hook is owned by pkg-a 1.0\n",
                stderr="error: No package owns /etc/b.hook\n",
            )

        monkeypatch.setattr(pacman.subprocess, "run", fake_run)
        out = pacman.owners_of([Path("/etc/a.hook"), Path("/etc/b.hook")])

        assert len(calls) == 1, "must batch, not loop per file"
        assert out[Path("/etc/a.hook")] == "pkg-a"
        assert out[Path("/etc/b.hook")] is None

    def test_owners_of_empty_input_makes_no_call(self, monkeypatch):
        def boom(*a, **kw):
            raise AssertionError("should not shell out for empty input")

        monkeypatch.setattr(pacman.subprocess, "run", boom)
        assert pacman.owners_of([]) == {}

    def test_owners_of_absent_on_command_failure(self, monkeypatch):
        """A wholesale lookup failure (DB locked/missing) must return {} —
        never a dict of Nones, which would misattribute system files as
        user artifacts."""
        def boom(*a, **kw):
            raise FileNotFoundError("pacman not found")

        monkeypatch.setattr(pacman.subprocess, "run", boom)
        out = pacman.owners_of([Path("/etc/a.hook"), Path("/etc/b.hook")])
        assert out == {}

    def test_owners_of_unrecognized_path_stays_absent(self, monkeypatch):
        """A path pacman says nothing about at all is absent, not None —
        e.g. when a batched query partially fails to enumerate a path."""
        def fake_run(argv, **kw):
            return SimpleNamespace(
                returncode=1,
                stdout="/etc/a.hook is owned by pkg-a 1.0\n",
                stderr="",
            )

        monkeypatch.setattr(pacman.subprocess, "run", fake_run)
        out = pacman.owners_of([Path("/etc/a.hook"), Path("/etc/mystery.hook")])
        assert out == {Path("/etc/a.hook"): "pkg-a"}
        assert Path("/etc/mystery.hook") not in out


# ---------------------------------------------------------------------------
# get_installed_facts / _parse_qi_facts (2.6.1-F24)
# ---------------------------------------------------------------------------

class TestGetInstalledFacts:

    def test_target_root_reads_its_own_local_db(self, tmp_path):
        """2.6.1-F27: a target root's DB is read from its desc files, never the
        live root's."""
        db = tmp_path / "var/lib/pacman/local"
        for name, ver, size in (("base", "3-2", "0"), ("linux", "7.2.7.arch1-1", "142000000")):
            entry = db / f"{name}-{ver}"
            entry.mkdir(parents=True)
            (entry / "desc").write_text(
                f"%NAME%\n{name}\n\n%VERSION%\n{ver}\n\n%DESC%\nx\n\n"
                f"%BUILDDATE%\n1766000000\n\n%SIZE%\n{size}\n\n")
        (db / "ALPM_DB_VERSION").write_text("9\n")
        assert pacman.get_installed_facts(root=tmp_path) == {
            "base": ("3-2", 0, 1766000000), "linux": ("7.2.7.arch1-1", 142000000, 1766000000)}

    def test_pyalpm_path_carries_the_build_date(self, monkeypatch):
        """4.0.1-B11: pyalpm's ``pkg.builddate`` rides along with isize."""
        pkg = SimpleNamespace(name="clang", version="23.1.7-3", isize=5, builddate=1766)
        db = SimpleNamespace(pkgcache=[pkg])
        monkeypatch.setattr(pacman, "_use_pyalpm", lambda: True)
        monkeypatch.setattr(pacman, "_get_alpm_handle",
                            lambda: SimpleNamespace(get_localdb=lambda: db))
        assert pacman.get_installed_facts() == {"clang": ("23.1.7-3", 5, 1766)}

    def test_qi_fallback_runs_under_the_c_locale(self, monkeypatch):
        """``Build Date`` is strftime("%c"): only the C locale gives a format
        the parser can read on every machine."""
        monkeypatch.setattr(pacman, "_use_pyalpm", lambda: False)
        seen = {}

        def fake_run(argv, **kw):
            seen["env"] = kw.get("env") or {}
            return SimpleNamespace(returncode=0, stderr="", stdout=(
                "Name            : htop\nVersion         : 3.3.0-1\n"
                "Build Date      : Sat Dec 20 17:47:10 2026\n"))

        monkeypatch.setattr(pacman.subprocess, "run", fake_run)
        facts = pacman.get_installed_facts()
        assert seen["env"].get("LC_ALL") == "C"
        assert facts["htop"][2] is not None

    def test_target_root_without_db_raises(self, tmp_path):
        """No DB is a read failure (→ UNKNOWN), never an empty "nothing installed"."""
        with pytest.raises(RuntimeError, match="no pacman local DB"):
            pacman.get_installed_facts(root=tmp_path)

    def test_qi_fallback_nonzero_exit_raises_not_empty_dict(self, monkeypatch):
        """A failed `pacman -Qi` fallback must raise, not return {}.

        {} is indistinguishable from "zero packages installed" to a caller
        diffing two snapshots (change_report.snapshot()/diff()/classify()),
        which would misreport a failed read as ChangeOutcome.NO_CHANGES —
        exactly the false claim UNKNOWN exists to prevent. Contrast with
        get_all_installed_packages(), whose {} fallback is intentionally kept
        as-is for its own (non-diffing) callers.
        """
        monkeypatch.setattr(pacman, "_use_pyalpm", lambda: False)

        def fake_run(argv, **kw):
            return SimpleNamespace(returncode=1, stdout="", stderr="error: could not lock db")

        monkeypatch.setattr(pacman.subprocess, "run", fake_run)
        with pytest.raises(RuntimeError):
            pacman.get_installed_facts()


class TestParseQiFacts:

    def test_parses_two_records_separated_by_blank_line(self):
        text = (
            "Name            : htop\n"
            "Version         : 3.3.0-1\n"
            "Installed Size  : 142.30 MiB\n"
            "\n"
            "Name            : neovim\n"
            "Version         : 0.10.0-1\n"
            "Installed Size  : 24.00 KiB\n"
        )
        facts = pacman._parse_qi_facts(text)
        assert facts == {
            "htop": ("3.3.0-1", int(142.30 * 1024**2), None),
            "neovim": ("0.10.0-1", int(24.00 * 1024), None),
        }

    def test_final_record_with_no_trailing_blank_line_is_captured(self):
        text = (
            "Name            : htop\n"
            "Version         : 3.3.0-1\n"
            "Installed Size  : 1.00 MiB\n"
        )
        facts = pacman._parse_qi_facts(text)
        assert facts == {"htop": ("3.3.0-1", 1024**2, None)}

    def test_record_with_no_installed_size_field_yields_none_isize(self):
        text = (
            "Name            : htop\n"
            "Version         : 3.3.0-1\n"
        )
        facts = pacman._parse_qi_facts(text)
        assert facts == {"htop": ("3.3.0-1", None, None)}

    def test_malformed_size_number_yields_none_isize(self):
        text = (
            "Name            : htop\n"
            "Version         : 3.3.0-1\n"
            "Installed Size  : notanumber MiB\n"
        )
        facts = pacman._parse_qi_facts(text)
        assert facts == {"htop": ("3.3.0-1", None, None)}

    def test_build_date_parses_to_epoch_seconds(self):
        """4.0.1-B11: the C-locale ``%c`` stamp, read as local time like pacman wrote it."""
        import time
        text = (
            "Name            : htop\n"
            "Version         : 3.3.0-1\n"
            "Build Date      : Sat Dec 20 17:47:10 2026\n"
        )
        stamp = time.strptime("Sat Dec 20 17:47:10 2026", "%a %b %d %H:%M:%S %Y")
        expected = int(time.mktime(stamp))
        assert pacman._parse_qi_facts(text) == {"htop": ("3.3.0-1", None, expected)}

    def test_unparseable_build_date_yields_none(self):
        text = "Name : htop\nVersion : 3.3.0-1\nBuild Date : samedi 20 décembre\n"
        assert pacman._parse_qi_facts(text) == {"htop": ("3.3.0-1", None, None)}

    def test_unrecognized_unit_yields_none_isize(self):
        text = (
            "Name            : htop\n"
            "Version         : 3.3.0-1\n"
            "Installed Size  : 142.30 XiB\n"
        )
        facts = pacman._parse_qi_facts(text)
        assert facts == {"htop": ("3.3.0-1", None, None)}


# ---------------------------------------------------------------------------
# Host-DB isolation (2.6.1-B22)
# ---------------------------------------------------------------------------

def test_local_pacman_db_is_isolated_from_the_host():
    """No test may read the machine's real /var/lib/pacman/local.

    Regression guard for 2.6.1-B22: `test_toolchain_stage_llvm_pgo_dry_run`
    reached the host DB through the stage's soname gate, so a "dry run" walked
    every installed package on the developer's machine — making the suite both
    machine-dependent and, at 2,349 packages, minutes slow. Reads must resolve
    against the isolated root the autouse fixture installs, not the host.
    """
    from sysforge.primitives import pacman
    assert pacman.get_all_package_depends() == {}
    assert pacman.get_local_db_entry("bash") is None


# ---------------------------------------------------------------------------
# get_repo_candidate_version (3.1.0-B3)
# ---------------------------------------------------------------------------

from sysforge.primitives import pacman as _pacman_mod


@pytest.fixture(autouse=True)
def _clear_candidate_cache():
    _pacman_mod.reset_repo_candidate_cache()
    yield
    _pacman_mod.reset_repo_candidate_cache()


class TestGetRepoCandidateVersion:

    def _patch(self, monkeypatch, sync, updates):
        monkeypatch.setattr(_pacman_mod, "get_pacman_sync_version", lambda n: sync)
        monkeypatch.setattr(_pacman_mod, "checkupdates_map", lambda **kw: updates)

    def test_stale_sync_db_yields_checkupdates_candidate(self, monkeypatch):
        # Local core.db is a day old and still says 7.1.8; checkupdates refreshed
        # a side-copy DB and sees 7.1.9. The newer one must win.
        self._patch(monkeypatch, "7.1.8.arch1-3", {"linux": "7.1.9.arch1-2"})
        assert _pacman_mod.get_repo_candidate_version("linux") == "7.1.9.arch1-2"

    def test_fresh_sync_db_wins_over_stale_checkupdates(self, monkeypatch):
        self._patch(monkeypatch, "7.1.9.arch1-2", {"linux": "7.1.8.arch1-3"})
        assert _pacman_mod.get_repo_candidate_version("linux") == "7.1.9.arch1-2"

    def test_package_absent_from_checkupdates_falls_back_to_sync(self, monkeypatch):
        self._patch(monkeypatch, "3.3.0-1", {"firefox": "131.0-1"})
        assert _pacman_mod.get_repo_candidate_version("htop") == "3.3.0-1"

    def test_checkupdates_unavailable_falls_back_to_sync(self, monkeypatch):
        self._patch(monkeypatch, "7.1.8.arch1-3", None)
        assert _pacman_mod.get_repo_candidate_version("linux") == "7.1.8.arch1-3"

    def test_no_sync_candidate_returns_none(self, monkeypatch):
        self._patch(monkeypatch, None, {"linux": "7.1.9.arch1-2"})
        assert _pacman_mod.get_repo_candidate_version("linux") is None

    def test_checkupdates_runs_once_per_process(self, monkeypatch):
        calls = []
        monkeypatch.setattr(_pacman_mod, "get_pacman_sync_version", lambda n: "1-1")

        def _cu(**kw):
            calls.append(1)
            return {}

        monkeypatch.setattr(_pacman_mod, "checkupdates_map", _cu)
        _pacman_mod.get_repo_candidate_version("a")
        _pacman_mod.get_repo_candidate_version("b")
        assert len(calls) == 1


# ---------------------------------------------------------------------------
# Intra-batch exact-pin breakage (3.1.0-B14)
# ---------------------------------------------------------------------------

from sysforge.primitives.pacman import deps_broken_by_install

# pacman splits this refusal across BOTH streams: the generic header goes to
# stderr, the actionable detail naming the dep and its holder goes to stdout.
# Parsing only one stream silently sees nothing (3.1.0-B16).
_BREAKS_STDERR = (
    "error: failed to prepare transaction (could not satisfy dependencies)\n"
)
_BREAKS_STDOUT = (
    ":: installing egl-wayland-git (1.1.21.r12.g5f743e6-1) breaks dependency "
    "'egl-wayland-git=1.1.21.r10.g9cb24d8' required by lib32-egl-wayland-git\n"
)


class TestDepsBrokenByInstall:
    """A dry-run ``pacman -U --print`` is the unprivileged probe for
    'this install would break an installed package's dependency'."""

    def _make_pkg(self, tmp_path, name="egl-wayland-git"):
        p = tmp_path / f"{name}-1-1-x86_64.pkg.tar.zst"
        p.write_bytes(b"")
        return p

    @patch("sysforge.primitives.pacman.subprocess.run")
    def test_parses_holder_and_dep_spec_from_stdout(self, mock_run, tmp_path):
        # The detail line lands on stdout, the header on stderr — the probe
        # must read both or it sees an empty transaction refusal.
        mock_run.return_value = MagicMock(
            returncode=1, stdout=_BREAKS_STDOUT, stderr=_BREAKS_STDERR,
        )
        broken = deps_broken_by_install([self._make_pkg(tmp_path)])
        assert broken == {
            "lib32-egl-wayland-git": {"egl-wayland-git=1.1.21.r10.g9cb24d8"}
        }

    @patch("sysforge.primitives.pacman.subprocess.run")
    def test_clean_dry_run_reports_nothing(self, mock_run, tmp_path):
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
        assert deps_broken_by_install([self._make_pkg(tmp_path)]) == {}

    @patch("sysforge.primitives.pacman.subprocess.run")
    def test_probe_is_unprivileged_and_side_effect_free(self, mock_run, tmp_path):
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
        deps_broken_by_install([self._make_pkg(tmp_path)])
        argv = mock_run.call_args_list[0].args[0]
        assert argv[0] == "pacman"          # no sudo: --print needs no root
        assert "--print" in argv


class TestBatchInstallBreaksIntraBatchPin:
    """An installed batch member pinning a sibling by exact version deadlocks
    the just-in-time install: the only package that would satisfy the new pin
    is the artifact this run has not built yet. Breaking the stale pin with
    ``--nodeps`` is correct *only* when its holder is itself a later member of
    the same batch, about to be replaced in this very run (3.1.0-B14)."""

    def _make_pkg(self, tmp_path, name="egl-wayland-git"):
        p = tmp_path / f"{name}-1-1-x86_64.pkg.tar.zst"
        p.write_bytes(b"")
        return p

    @patch("sysforge.primitives.pacman.deps_broken_by_install",
           return_value={"lib32-egl-wayland-git":
                         {"egl-wayland-git=1.1.21.r10.g9cb24d8"}})
    @patch("sysforge.primitives.pacman.pkg_supersedes_installed", return_value=set())
    @patch("sysforge.primitives.pacman.get_all_installed_packages", return_value={})
    @patch("sysforge.primitives.pacman.read_pkgname_from_file",
           return_value="egl-wayland-git")
    @patch("sysforge.primitives.install_reconcile.record_self_install")
    @patch("sysforge.primitives.pacman.subprocess.run")
    def test_holder_in_allowlist_breaks_the_pin(
        self, mock_run, _rec, _rd, _inst, _sup, _broken, tmp_path
    ):
        mock_run.return_value = MagicMock(returncode=0, stderr="")
        assert batch_install_pkgs(
            [self._make_pkg(tmp_path)],
            allow_break_deps=frozenset({"lib32-egl-wayland-git"}),
        ) is True
        assert "--nodeps" in mock_run.call_args_list[0].args[0]

    @patch("sysforge.primitives.pacman.deps_broken_by_install",
           return_value={"some-unrelated-pkg": {"egl-wayland-git=1.0"}})
    @patch("sysforge.primitives.pacman.pkg_supersedes_installed", return_value=set())
    @patch("sysforge.primitives.pacman.get_all_installed_packages", return_value={})
    @patch("sysforge.primitives.pacman.read_pkgname_from_file",
           return_value="egl-wayland-git")
    @patch("sysforge.primitives.install_reconcile.record_self_install")
    @patch("sysforge.primitives.pacman.subprocess.run")
    def test_holder_outside_allowlist_keeps_deps_enforced(
        self, mock_run, _rec, _rd, _inst, _sup, _broken, tmp_path
    ):
        mock_run.return_value = MagicMock(returncode=0, stderr="")
        batch_install_pkgs(
            [self._make_pkg(tmp_path)],
            allow_break_deps=frozenset({"lib32-egl-wayland-git"}),
        )
        assert "--nodeps" not in mock_run.call_args_list[0].args[0]

    @patch("sysforge.primitives.pacman.deps_broken_by_install")
    @patch("sysforge.primitives.pacman.pkg_supersedes_installed", return_value=set())
    @patch("sysforge.primitives.pacman.get_all_installed_packages", return_value={})
    @patch("sysforge.primitives.pacman.read_pkgname_from_file",
           return_value="egl-wayland-git")
    @patch("sysforge.primitives.install_reconcile.record_self_install")
    @patch("sysforge.primitives.pacman.subprocess.run")
    def test_empty_allowlist_never_probes(
        self, mock_run, _rec, _rd, _inst, _sup, mock_broken, tmp_path
    ):
        # The default install path must not pay for a dry run it can't act on.
        mock_run.return_value = MagicMock(returncode=0, stderr="")
        batch_install_pkgs([self._make_pkg(tmp_path)])
        mock_broken.assert_not_called()
        assert "--nodeps" not in mock_run.call_args_list[0].args[0]


class TestNodepsProbeAnswersLikeTheInstall:
    """3.5.0-B90: a superseding batch's probe must pass --ask=4 too, or it
    fails on the conflict and never reports the pin it would break."""

    @patch("sysforge.primitives.pacman.deps_broken_by_install",
           return_value={"lib32-x-git": {"x-git=1"}})
    @patch("sysforge.primitives.pacman.batch_conflict_questions", return_value={"x"})
    @patch("sysforge.primitives.pacman.pkg_supersedes_installed", return_value={"x"})
    @patch("sysforge.primitives.pacman.get_all_installed_packages", return_value={"x": "1"})
    @patch("sysforge.primitives.pacman.read_pkgname_from_file", return_value="x-git")
    @patch("sysforge.primitives.install_reconcile.record_self_install")
    @patch("sysforge.primitives.pacman.subprocess.run")
    def test_superseding_batch_probe_gets_ask4_and_nodeps(
        self, mock_run, _rec, _rd, _inst, _sup, _q, mock_broken, tmp_path
    ):
        pkg = tmp_path / "x-git-1-1-x86_64.pkg.tar.zst"
        pkg.write_bytes(b"")
        mock_run.return_value = MagicMock(returncode=0, stderr="")
        batch_install_pkgs([pkg], allow_break_deps=frozenset({"lib32-x-git"}))
        assert mock_broken.call_args.kwargs["answers"] == ["--ask=4"]
        argv = mock_run.call_args_list[0].args[0]
        assert "--ask=4" in argv and "--nodeps" in argv


def test_deps_broken_probe_passes_answers(tmp_path):
    with patch("sysforge.primitives.run.probe",
               return_value=MagicMock(returncode=0, stdout="", stderr="")) as probe:
        deps_broken_by_install([tmp_path / "a.pkg.tar.zst"], answers=["--ask=4"])
    assert probe.call_args.args[0][:4] == ["pacman", "-U", "--print", "--ask=4"]


class TestDependencyNamesNeverBecomeOptions:
    """3.5.0-B53: a PKGBUILD dependency starting with `-` must not reach a
    root pacman as an option."""

    def test_invalid_name_is_dropped(self, tmp_path):
        from sysforge.primitives.pacman import collect_builddeps
        pb = tmp_path / "PKGBUILD"
        pb.write_text("pkgname=x\npkgver=1\npkgrel=1\n"
                      "depends=('glibc' '--overwrite=*' 'libfoo.so=1-64')\n")
        assert collect_builddeps([pb]) == ["glibc", "libfoo.so"]

    def test_install_argvs_end_options_before_names(self):
        from sysforge.primitives.pacman import batch_install_makedeps, install_repo_pkgs
        with patch("sysforge.primitives.pacman.ensure_credentials"), \
             patch("sysforge.primitives.pacman.subprocess.run",
                   return_value=MagicMock(returncode=0)) as run_:
            batch_install_makedeps(["a"])
            install_repo_pkgs(["b"])
        for c in run_.call_args_list:
            argv = c.args[0]
            assert argv[argv.index("--") + 1:] in (["a"], ["b"])


class TestBatchInstallFailureIsDiagnosable:
    """A failed install must leave enough in the unified run-log to diagnose
    it. Non-interactive runs relay pacman's captured stderr; interactive runs
    inherit the streams (so the prompt works) and pacman's diagnostics reach
    only the terminal — the log must say so rather than end at a bare
    'install failed' (3.1.0-B14)."""

    def _make_pkg(self, tmp_path):
        p = tmp_path / "foo-1-1-x86_64.pkg.tar.zst"
        p.write_bytes(b"")
        return p

    @patch("sysforge.primitives.pacman.pkg_supersedes_installed", return_value=set())
    @patch("sysforge.primitives.pacman.get_all_installed_packages", return_value={})
    @patch("sysforge.primitives.pacman.subprocess.run")
    def test_noninteractive_relays_pacman_stderr(self, mock_run, _i, _s, tmp_path, capsys):
        mock_run.return_value = MagicMock(returncode=1, stderr=_BREAKS_STDERR)
        assert batch_install_pkgs([self._make_pkg(tmp_path)]) is False
        assert "failed to prepare transaction" in capsys.readouterr().err

    def test_interactive_failure_shows_the_captured_output(
        self, tmp_path, capsys, pacman_tx
    ):
        """3.3.0-B21 supersedes 3.1.0-B14's "went to the terminal" note: the
        interactive transaction is now captured, so the reason is in the log."""
        pacman_tx.returncode = 1
        pacman_tx.tail = ["error: failed to prepare transaction (could not satisfy dependencies)"]
        assert batch_install_pkgs(
            [self._make_pkg(tmp_path)], interactive=True
        ) is False
        assert "failed to prepare transaction" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# 3.0.0-F5: installed-state snapshot diff (system-upgrade reporting)
# ---------------------------------------------------------------------------

def test_diff_installed_reports_upgrades():
    before = {"mesa": "24.0-1", "firefox": "130.0-1"}
    after = {"mesa": "24.1-1", "firefox": "130.0-1"}
    assert pacman.diff_installed(before, after) == {"mesa": ("24.0-1", "24.1-1")}


def test_diff_installed_reports_downgrades_additions_and_removals():
    before = {"foo": "2-1", "gone": "1-1"}
    after = {"foo": "1-1", "new": "3-1"}
    assert pacman.diff_installed(before, after) == {
        "foo": ("2-1", "1-1"),
        "gone": ("1-1", None),
        "new": (None, "3-1"),
    }


def test_diff_installed_omits_unchanged_and_empty_diff():
    snap = {"a": "1-1", "b": "2-1"}
    assert pacman.diff_installed(snap, snap) == {}
    assert pacman.diff_installed({}, {}) == {}


class TestFileConflictCulprits:
    """3.2.0-B33: pacman's ``conflicting files`` refusal names the package that
    tripped it, so the caller can retry the batch without only that package
    instead of losing every built artifact to one stray file."""

    _STDERR = (
        "\x1b[1;31merror: \x1b[0mfailed to commit transaction (conflicting files)\n"
        "cosmic-greeter-git: /etc/pam.d/cosmic-greeter exists in filesystem\n"
        "foo-git: /usr/share/foo/a b.conf exists in filesystem (owned by foo)\n"
        "Errors occurred, no packages were upgraded.\n"
    )

    def test_parses_each_culprit_and_path(self):
        assert pacman.file_conflict_culprits(self._STDERR) == {
            "cosmic-greeter-git": ["/etc/pam.d/cosmic-greeter exists in filesystem"],
            "foo-git": ["/usr/share/foo/a b.conf exists in filesystem (owned by foo)"],
        }

    def test_other_failures_name_no_culprit(self):
        assert pacman.file_conflict_culprits(
            "error: failed to prepare transaction (could not satisfy dependencies)\n"
        ) == {}

    @patch("sysforge.primitives.pacman.pkg_supersedes_installed",
           return_value=set())
    @patch("sysforge.primitives.pacman.get_all_installed_packages",
           return_value={})
    @patch("sysforge.primitives.pacman.subprocess.run")
    def test_batch_install_reports_conflicts_out(
        self, mock_run, _inst, _repl, tmp_path
    ):
        p = tmp_path / "cosmic-greeter-git-1-1-x86_64.pkg.tar.zst"
        p.write_bytes(b"")
        mock_run.return_value = MagicMock(returncode=1, stderr=self._STDERR)
        conflicts: dict = {}
        assert batch_install_pkgs([p], conflicts_out=conflicts) is False
        assert set(conflicts) == {"cosmic-greeter-git", "foo-git"}


# ---------------------------------------------------------------------------
# get_package_dates (3.2.0-B22)
# ---------------------------------------------------------------------------

def test_get_package_dates_reads_build_and_install_dates(tmp_path):
    from sysforge.primitives.pacman import get_package_dates

    entry = tmp_path / "mesa-1:26.2.2-1"
    entry.mkdir()
    (entry / "desc").write_text(
        "%NAME%\nmesa\n\n%VERSION%\n1:26.2.2-1\n\n"
        "%BUILDDATE%\n1757000000\n\n%INSTALLDATE%\n1757100000\n"
    )
    assert get_package_dates("mesa", root=tmp_path) == (1757000000, 1757100000)


def test_get_package_dates_none_when_not_installed(tmp_path):
    from sysforge.primitives.pacman import get_package_dates

    assert get_package_dates("ghost", root=tmp_path) == (None, None)


# ---------------------------------------------------------------------------
# 3.3.0-B21: run_logged_transaction keeps pacman's output (real pty, fake pacman)
# ---------------------------------------------------------------------------

_FAKE_PACMAN = r"""
import sys
print(":: Proceed with installation? [Y/n] ", end="", flush=True)
answer = sys.stdin.readline().strip()
print(f"answered={answer}")
print("(1/2) Arming ConditionNeedsUpdate...")
print("==> dkms install --no-depmod nvidia/615.71.09 -k 7.2.8-sf")
print("Error! Bad return status for module build on kernel: 7.2.8-sf (x86_64)")
print("==> WARNING: `dkms install --no-depmod nvidia/615.71.09 -k 7.2.8-sf' exited 10")
sys.exit(int(sys.argv[1]))
"""


def _run_fake_pacman(tmp_path, monkeypatch, pacman_tx, rc):
    import sys as _sys
    from sysforge import log as _log_mod
    answer = tmp_path / "stdin"
    answer.write_text("y\n")
    fh = answer.open()
    monkeypatch.setattr(_sys, "stdin", fh)
    logged, warned = [], []
    monkeypatch.setattr(_log_mod, "_write_to_files", lambda line, raw=False: logged.append(line))
    monkeypatch.setattr(_log_mod, "warn", lambda tag, msg: warned.append(msg))
    try:
        out = pacman_tx.real([_sys.executable, "-c", _FAKE_PACMAN, str(rc)])
    finally:
        fh.close()
    return out, logged, warned


def test_logged_transaction_hook_failure_with_exit_zero_is_kept(
        tmp_path, monkeypatch, pacman_tx, capfd):
    (rc, tail), logged, warned = _run_fake_pacman(tmp_path, monkeypatch, pacman_tx, 0)
    assert rc == 0
    log_text = "".join(logged)
    assert "[SYSFORGE][OUT][PACMAN] ==> WARNING: `dkms install" in log_text
    assert any("exited 10" in w for w in warned)
    assert any(w.startswith("pacman hook reported a failure: Error!") for w in warned)
    assert "answered=y" in log_text          # stdin reached the child
    assert "answered=y" in capfd.readouterr().out   # and output was forwarded live


def test_logged_transaction_stops_the_clock_at_pacmans_question(monkeypatch, pacman_tx):
    """4.1.0-B16: the wait for an answer was recorded as install time. The
    pause itself is tested on a real pty in test_pty_runner.py."""
    from sysforge.primitives import pty_runner
    seen = {}
    monkeypatch.setattr(pty_runner, "run_with_pty", lambda argv, **kw: seen.update(kw) or 0)
    assert pacman_tx.real(["pacman", "-U", "x.pkg.tar"]) == (0, [])
    assert seen["prompt_re"].search(":: Proceed with installation? [Y/n] ")


def test_logged_transaction_nonzero_returns_tail(tmp_path, monkeypatch, pacman_tx):
    (rc, tail), _logged, _warned = _run_fake_pacman(tmp_path, monkeypatch, pacman_tx, 1)
    assert rc == 1
    assert tail[-1].endswith("exited 10")
    assert any("answered=y" in line for line in tail)


def test_get_provider_map_keys_bare_names_and_is_order_stable(tmp_path):
    """``vulkan-headers`` → the installed ``vulkan-headers-git``; on two
    providers of one name the lexically first pkgname wins."""
    from sysforge.primitives import pacman
    for name, provides in (("vulkan-headers-git", "vulkan-headers=1.4.365"),
                           ("zz-headers", "vulkan-headers"),
                           ("aa-icons", "icon-theme")):
        d = tmp_path / f"{name}-1-1"
        d.mkdir()
        (d / "desc").write_text(f"%NAME%\n{name}\n\n%PROVIDES%\n{provides}\n\n")
    assert pacman.get_provider_map(root=tmp_path) == {
        "vulkan-headers": "vulkan-headers-git", "icon-theme": "aa-icons",
        "vulkan-headers=1.4.365": "vulkan-headers-git"}


def test_get_provider_map_keys_versioned_provides_exactly(tmp_path):
    """A soname dep (``libvulkan.so=1-64``) names its ABI in the version, so
    the bare-name key alone hands a 64-bit consumer the 32-bit provider."""
    from sysforge.primitives import pacman
    for name, provides in (("lib32-vulkan-icd-loader-git", "libvulkan.so=1-32"),
                           ("vulkan-icd-loader-git", "libvulkan.so=1-64")):
        d = tmp_path / f"{name}-1-1"
        d.mkdir()
        (d / "desc").write_text(f"%NAME%\n{name}\n\n%PROVIDES%\n{provides}\n\n")
    out = pacman.get_provider_map(root=tmp_path)
    assert out["libvulkan.so=1-64"] == "vulkan-icd-loader-git"
    assert out["libvulkan.so=1-32"] == "lib32-vulkan-icd-loader-git"


def test_get_all_package_fields_one_pass(tmp_path):
    from sysforge.primitives import pacman
    d = tmp_path / "vulkan-swrast-1:26.2.4-1"
    d.mkdir()
    (d / "desc").write_text(
        "%NAME%\nvulkan-swrast\n\n%BASE%\nmesa\n\n"
        "%DEPENDS%\nllvm-libs\nlibdrm\n\n%PROVIDES%\nvulkan-driver\n\n")
    out = pacman.get_all_package_fields("%BASE%", "%DEPENDS%", "%PROVIDES%", root=tmp_path)
    assert out == {"vulkan-swrast": {"%BASE%": ["mesa"],
                                     "%DEPENDS%": ["llvm-libs", "libdrm"],
                                     "%PROVIDES%": ["vulkan-driver"]}}


def test_installed_soname_provides_keeps_only_library_provides(monkeypatch):
    """4.0.1-F4: only `lib*.so[=…]` provides count; other provides are dropped."""
    from types import SimpleNamespace
    from sysforge.primitives import pacman

    out = (
        "Name            : libffi\nVersion         : 3.8.3-1\n"
        "Provides        : libffi.so=8-64\nConflicts With  : None\nReplaces        : None\n\n"
        "Name            : cmake\nVersion         : 4.1.0-1\n"
        "Provides        : None\nConflicts With  : None\nReplaces        : None\n\n"
        "Name            : xz\nVersion         : 5.8.5-1\n"
        "Provides        : liblzma.so=5-64  lzma\n"
        "Conflicts With  : None\nReplaces        : None\n\n"
    )
    monkeypatch.setattr(pacman.run, "probe",
                        lambda argv, **kw: SimpleNamespace(returncode=0, stdout=out, stderr=""))
    assert pacman.installed_soname_provides(["libffi", "cmake", "xz"]) == {
        "libffi": ["libffi.so=8-64"], "cmake": [], "xz": ["liblzma.so=5-64"]}


def test_collect_builddeps_keeps_a_name_whose_version_is_unresolved(tmp_path):
    """4.0.1-B25: Arch's llvm computes the version of llvm-pgo-data, and the
    whole dependency was dropped, so the build died on the missing profile."""
    pb = tmp_path / "llvm" / "PKGBUILD"
    pb.parent.mkdir()
    pb.write_text(
        "pkgname=llvm\npkgver=23.1.7\nmakedepends=('cmake' \"$(uname -m)-x\" \"lib-${foo}>=2\")\n"
        "makedepends_x86_64=(\"llvm-pgo-data>=${pkgver%%.*}\" "
        "\"llvm-pgo-data<$((${pkgver%%.*} + 1))\")\n")
    assert collect_builddeps([pb]) == ["cmake", "llvm-pgo-data"]


# ---------------------------------------------------------------------------
# sysupgrade_preview (4.1.0-F5)
# ---------------------------------------------------------------------------

class TestSysupgradePreview:

    def _run(self, monkeypatch, tmp_path, *, sy_rc=0, up_rc=0, up_out=""):
        monkeypatch.setattr(pacman, "_sysupgrade_preview_db", lambda: tmp_path / "side-db")
        local = tmp_path / "local-db"
        local.mkdir()
        monkeypatch.setattr(pacman, "_LOCAL_DB_ROOT", local)
        calls = []

        def capture(argv, **kw):
            calls.append(argv)
            if "-Sy" in argv:
                return SimpleNamespace(returncode=sy_rc, stdout="", stderr="")
            return SimpleNamespace(returncode=up_rc, stdout=up_out, stderr="")

        monkeypatch.setattr(pacman.run, "capture", capture)
        return pacman.sysupgrade_preview(), calls

    def test_names_come_from_a_side_db_never_the_live_one(self, monkeypatch, tmp_path):
        names, calls = self._run(monkeypatch, tmp_path,
                                 up_out="libfoo\napp\n :: warning\nother\n")
        assert names == ["libfoo", "app", "other"]
        sy, up = calls
        assert sy[:3] == ["fakeroot", "--", "pacman"]
        for argv in (sy, up):
            db = argv[argv.index("--dbpath") + 1]
            assert db.startswith(str(tmp_path)) and "/var/lib/pacman" not in db
        assert (Path(sy[sy.index("--dbpath") + 1]) / "local").is_symlink()
        assert "--print-format" in up and "-Sup" in up

    def test_a_failed_refresh_is_no_preview(self, monkeypatch, tmp_path):
        names, _ = self._run(monkeypatch, tmp_path, sy_rc=1)
        assert names is None

    def test_a_failed_resolution_is_no_preview(self, monkeypatch, tmp_path):
        names, _ = self._run(monkeypatch, tmp_path, up_rc=1)
        assert names is None

    def test_nothing_to_do_is_an_empty_list(self, monkeypatch, tmp_path):
        names, _ = self._run(monkeypatch, tmp_path, up_out=" there is nothing to do\n")
        assert names == []

    def test_a_side_db_that_is_a_symlink_is_refused(self, monkeypatch, tmp_path):
        """A planted symlink (or someone else's dir) must not feed the preview."""
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        db = tmp_path / "side-db"
        db.symlink_to(elsewhere)
        monkeypatch.setattr(pacman, "_sysupgrade_preview_db", lambda: db)
        monkeypatch.setattr(pacman.run, "capture", lambda *a, **k: pytest.fail("ran pacman"))
        assert pacman.sysupgrade_preview() is None

    def test_the_side_db_is_private(self, monkeypatch, tmp_path):
        db = tmp_path / "side-db"
        db.mkdir(mode=0o755)
        db.chmod(0o755)
        self._run(monkeypatch, tmp_path, up_out="")
        assert db.stat().st_mode & 0o777 == 0o700


# ---------------------------------------------------------------------------
# sysupgrade_file_lists (4.1.0-F9)
# ---------------------------------------------------------------------------

class TestSysupgradeFileLists:

    def _run(self, monkeypatch, tmp_path, *, up="core/icu\nextra/app\n", fy_rc=0, fl=""):
        monkeypatch.setattr(pacman, "_sysupgrade_preview_db", lambda: tmp_path / "side-db")
        calls = []

        def capture(argv, **kw):
            calls.append(argv)
            if "-Sup" in argv:
                return SimpleNamespace(returncode=0, stdout=up, stderr="")
            if "-Fy" in argv:
                return SimpleNamespace(returncode=fy_rc, stdout="", stderr="")
            return SimpleNamespace(returncode=0, stdout=fl, stderr="")

        monkeypatch.setattr(pacman.run, "capture", capture)
        return pacman.sysupgrade_file_lists(), calls

    def test_lists_come_from_the_side_db(self, monkeypatch, tmp_path):
        got, calls = self._run(monkeypatch, tmp_path,
                               fl="icu usr/lib/\nicu usr/lib/libicuuc.so.79\napp usr/bin/a b\n")
        assert got == {"icu": ["usr/lib/libicuuc.so.79"], "app": ["usr/bin/a b"]}
        assert all(str(tmp_path / "side-db") in argv for argv in calls)
        assert calls[-1][-2:] == ["core/icu", "extra/app"]

    def test_a_failed_refresh_is_none(self, monkeypatch, tmp_path):
        assert self._run(monkeypatch, tmp_path, fy_rc=1)[0] is None

    def test_nothing_to_upgrade_downloads_nothing(self, monkeypatch, tmp_path):
        got, calls = self._run(monkeypatch, tmp_path, up="")
        assert got == {} and len(calls) == 1

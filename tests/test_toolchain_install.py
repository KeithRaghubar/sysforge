# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""toolchain/install.py: picking the built packages to install, and installing them."""
from unittest.mock import MagicMock, patch

import pytest

from sysforge.pipeline.stages.toolchain import install
from sysforge.pipeline.stages.toolchain.install import (
    collect_packages,
    install_suite,
    select_install_members,
)
from tests.toolchain_helpers import _toolchain_gates_clean  # noqa: F401 — autouse fixture


def test_collect_packages_uses_makepkg_packagelist(tmp_path):
    """collect_packages calls 'makepkg --packagelist' and returns existing paths."""
    pkg_dir = tmp_path / "llvm"
    pkg_dir.mkdir()
    fake_pkg = pkg_dir / "llvm-18.0.0-1-x86_64.pkg.tar.zst"
    fake_pkg.touch()
    pkgbuild_map = {"llvm": pkg_dir / "PKGBUILD"}

    def fake_packagelist(cmd, **kwargs):
        result = MagicMock()
        result.returncode = 0
        result.stdout = str(fake_pkg)
        result.stderr = ""
        return result

    with patch("subprocess.run", side_effect=fake_packagelist):
        pkgs = collect_packages(pkgbuild_map)

    assert pkgs == [fake_pkg]


def test_collect_packages_deduplicates_by_dir(tmp_path):
    """Split packages sharing a PKGBUILD dir are only queried once."""
    pkg_dir = tmp_path / "llvm"
    pkg_dir.mkdir()
    fake_pkg = pkg_dir / "llvm-18.0.0-1-x86_64.pkg.tar.zst"
    fake_pkg.touch()
    pkgbuild_map = {
        "llvm":      pkg_dir / "PKGBUILD",
        "llvm-libs": pkg_dir / "PKGBUILD",
    }

    call_count = []
    def fake_packagelist(cmd, **kwargs):
        call_count.append(1)
        result = MagicMock()
        result.returncode = 0
        result.stdout = str(fake_pkg)
        result.stderr = ""
        return result

    with patch("subprocess.run", side_effect=fake_packagelist):
        collect_packages(pkgbuild_map)

    assert len(call_count) == 1


def test_collect_packages_excludes_missing_and_sig(tmp_path):
    """Non-existent paths and .sig files are filtered out."""
    pkg_dir = tmp_path / "llvm"
    pkg_dir.mkdir()
    real_pkg = pkg_dir / "llvm-18.0.0-1-x86_64.pkg.tar.zst"
    real_pkg.touch()
    missing = pkg_dir / "llvm-missing-1-x86_64.pkg.tar.zst"
    sig = pkg_dir / "llvm-18.0.0-1-x86_64.pkg.tar.zst.sig"
    sig.touch()
    pkgbuild_map = {"llvm": pkg_dir / "PKGBUILD"}

    def fake_packagelist(cmd, **kwargs):
        result = MagicMock()
        result.returncode = 0
        result.stdout = "\n".join([str(real_pkg), str(missing), str(sig)])
        result.stderr = ""
        return result

    with patch("subprocess.run", side_effect=fake_packagelist):
        pkgs = collect_packages(pkgbuild_map)

    assert pkgs == [real_pkg]


def test_install_suite_calls_pacman_u(tmp_path, pacman_tx):
    """4.0.0-B18: through the logged transaction, so pacman's output reaches the
    run log (it used to go to the terminal only)."""
    pkg_dir = tmp_path / "llvm"
    pkg_dir.mkdir()
    fake_pkg = pkg_dir / "llvm-18.0.0-1-x86_64.pkg.tar.zst"
    fake_pkg.touch()
    pkgbuild_map = {"llvm": pkg_dir / "PKGBUILD"}
    listed = MagicMock(returncode=0, stdout=str(fake_pkg), stderr="")

    with patch("subprocess.run", return_value=listed):
        install_suite(pkgbuild_map, {"llvm"})

    [argv] = pacman_tx.calls
    assert "pacman" in argv and "-U" in argv and str(fake_pkg) in argv


def test_install_suite_records_a_self_install(tmp_path):
    """3.5.0-B64: every pacman -U of sysforge's own artifacts is recorded."""
    pkg_dir = tmp_path / "llvm"
    pkg_dir.mkdir()
    fake_pkg = pkg_dir / "llvm-18.0.0-1-x86_64.pkg.tar.zst"
    fake_pkg.touch()
    ok = MagicMock(returncode=0, stdout=str(fake_pkg), stderr="")
    with patch("subprocess.run", return_value=ok), \
            patch("sysforge.primitives.pacman.record_installed_artifacts") as rec:
        install_suite({"llvm": pkg_dir / "PKGBUILD"}, {"llvm"})
    rec.assert_called_once_with([fake_pkg])


def test_install_suite_raises_when_no_packages(tmp_path):
    pkg_dir = tmp_path / "llvm"
    pkg_dir.mkdir()
    pkgbuild_map = {"llvm": pkg_dir / "PKGBUILD"}

    def fake_packagelist(cmd, **kwargs):
        result = MagicMock()
        result.returncode = 0
        result.stdout = ""
        result.stderr = ""
        return result

    with patch("subprocess.run", side_effect=fake_packagelist):
        with pytest.raises(RuntimeError, match="No built packages"):
            install_suite(pkgbuild_map, {"llvm"})


def test_install_suite_raises_on_pacman_failure(tmp_path, pacman_tx):
    """4.0.0-B18: the error carries pacman's last lines (the conflict list), as
    ``install_built_packages`` does; before, it said only "exit 1"."""
    pkg_dir = tmp_path / "llvm"
    pkg_dir.mkdir()
    fake_pkg = pkg_dir / "llvm-18.0.0-1-x86_64.pkg.tar.zst"
    fake_pkg.touch()
    pkgbuild_map = {"llvm": pkg_dir / "PKGBUILD"}
    listed = MagicMock(returncode=0, stdout=str(fake_pkg), stderr="")
    pacman_tx.returncode = 1
    pacman_tx.tail = ["error: failed to commit transaction (conflicting files)",
                      "/default.profraw exists in both 'llvm' and 'polly'"]

    with patch("subprocess.run", return_value=listed), \
            pytest.raises(RuntimeError, match=r"(?s)pacman -U failed \(exit 1\).*"
                                              r"/default\.profraw exists in both"):
        install_suite(pkgbuild_map, {"llvm"})


def test_select_install_members_takes_wanted_plus_member_dependencies(tmp_path, monkeypatch):
    """3.5.0-F2: clang depends on clang-libs=<ver> (split out upstream in
    23.1.3-4), so selecting clang must bring the matching clang-libs along."""
    from sysforge.primitives import pacman
    files = {n: tmp_path / f"{n}-23.1.3-4-x86_64.pkg.tar.zst"
             for n in ("llvm", "clang", "clang-libs", "wasi-libc++", "libc++")}
    deps = {"clang": {"clang-libs", "llvm-libs", "gcc"}, "wasi-libc++": {"libc++"},
            "llvm": set(), "clang-libs": set(), "libc++": set()}
    by_path = {str(p): n for n, p in files.items()}
    monkeypatch.setattr(pacman, "read_pkgname_from_file", lambda p: by_path[str(p)])
    monkeypatch.setattr(pacman, "read_pkginfo_relations",
                        lambda p: {"depend": deps[by_path[str(p)]], "provides": set()})
    out = select_install_members(list(files.values()), {"llvm", "clang"})
    assert [by_path[str(p)] for p in out] == ["llvm", "clang", "clang-libs"]



def test_install_suite_installs_only_the_selected_members(tmp_path, monkeypatch, pacman_tx):
    from sysforge.primitives import pacman
    llvm = tmp_path / "llvm-1-1-x86_64.pkg.tar.zst"
    wasi = tmp_path / "wasi-libc++-1-1-x86_64.pkg.tar.zst"
    monkeypatch.setattr(install, "collect_packages", lambda m: [llvm, wasi])
    monkeypatch.setattr(install, "select_install_members", lambda files, wanted: [llvm])
    monkeypatch.setattr(pacman, "record_installed_artifacts", lambda pkgs: None)
    install_suite({"llvm": tmp_path / "PKGBUILD"}, {"llvm"})
    [argv] = pacman_tx.calls
    assert str(llvm) in argv and str(wasi) not in argv

"""
test_local_repo.py — the sandbox's local pacman repo (3.1.0-F10).

Covers:
  1. sync() reconciles [sysforge-local] to the installed source-built set:
     installed version (never the newest artifact), replace + remove converge,
     no tool run when nothing changed, pruned artifact warns, tool failure
     refuses, .sig never published, once per session.
  2. the chroot pacman.conf section: first among repos, idempotent, rewritten
     on a state-dir move, empty fallback db created, refusal on write failure.
  3. the 2026-09-11 regression: identical pkgver resolves from sysforge-local.
"""
import re
import os
import shutil
import subprocess  # noqa: TID251 — the regression test drives real pacman/makepkg
import tarfile
from pathlib import Path
from unittest.mock import patch

import pytest

from sysforge.primitives import build_sandbox as bs
from sysforge.primitives import local_repo as lr


@pytest.fixture(autouse=True)
def _reset():
    lr.reset_session()
    yield
    lr.reset_session()


@pytest.fixture(autouse=True)
def _no_host_foreign():
    """Keep sync's missing-artifact wording off this machine's real
    ``pacman -Qm``; tests that need a foreign package patch it explicitly."""
    with patch("sysforge.primitives.pacman.get_foreign_packages", return_value={}):
        yield


_PKGFILE_RE = re.compile(r"^(?P<name>.+)-(?P<ver>[^-]+-[^-]+)-[^-]+\.pkg\.tar(?:\.\w+)?$")


class FakeRepoTools:
    """Stands in for repo-add/repo-remove: keeps the db as a real tar of
    <name>-<ver>/desc entries, so sync's db reader is exercised for real."""

    def __init__(self):
        self.calls = []

    def __call__(self, argv, **_kw):
        self.calls.append(list(argv))
        tool, db, *rest = [a for a in argv if not a.startswith("-")]
        entries = lr._read_db(Path(db))
        if tool.endswith("repo-add"):
            for f in rest:
                m = _PKGFILE_RE.match(Path(f).name)
                name, ver = m.group("name"), m.group("ver")
                old = entries.get(name)
                if old and "-R" in argv:
                    (Path(db).parent / old[1]).unlink(missing_ok=True)
                entries[name] = (ver, Path(f).name)
        else:
            for name in rest:
                entries.pop(name, None)
        with tarfile.open(db, "w:gz") as t:
            for name, (ver, fname) in entries.items():
                data = f"%FILENAME%\n{fname}\n\n%NAME%\n{name}\n\n%VERSION%\n{ver}\n".encode()
                info = tarfile.TarInfo(f"{name}-{ver}/desc")
                info.size = len(data)
                import io
                t.addfile(info, io.BytesIO(data))


def _pkg(pkgdest: Path, name: str, ver: str) -> Path:
    pkgdest.mkdir(parents=True, exist_ok=True)
    p = pkgdest / f"{name}-{ver}-x86_64.pkg.tar.zst"
    p.write_bytes(f"{name}{ver}".encode())
    return p


def _sync(tmp_path, installed: dict, tools=None, *, source_built=(),
          cache_dir=None):
    tools = tools or FakeRepoTools()
    cache_dir = cache_dir or tmp_path / "pacman-cache"
    with patch.object(bs, "host_only_packages", return_value=set(installed)), \
            patch.object(bs, "_source_built_packages", return_value=set(source_built)), \
            patch("sysforge.primitives.pacman.get_pacman_cache_dirs",
                  return_value=[cache_dir]), \
            patch("sysforge.primitives.local_repo.pacman.get_installed_version",
                  side_effect=lambda n: installed.get(n)), \
            patch("sysforge.primitives.local_repo.run.run_or_raise", side_effect=tools):
        return lr.sync(tmp_path / "state", tmp_path / "pkgdest"), tools


def test_publishes_the_installed_version_not_the_newest(tmp_path):
    """Review Focus 4: PKGDEST is an archive of every build."""
    _pkg(tmp_path / "pkgdest", "llvm-libs", "22.1.8-2")
    _pkg(tmp_path / "pkgdest", "llvm-libs", "22.1.9-1")
    res, _ = _sync(tmp_path, {"llvm-libs": "22.1.8-2"})
    assert res.added == ["llvm-libs"]
    assert lr._read_db(lr.db_path(tmp_path / "state"))["llvm-libs"][0] == "22.1.8-2"


def test_replace_and_remove_converge_on_the_installed_set(tmp_path):
    _pkg(tmp_path / "pkgdest", "a", "1-1")
    _pkg(tmp_path / "pkgdest", "b", "1-1")
    _sync(tmp_path, {"a": "1-1", "b": "1-1"})
    lr.reset_session()
    _pkg(tmp_path / "pkgdest", "a", "2-1")
    res, tools = _sync(tmp_path, {"a": "2-1"})
    db = lr._read_db(lr.db_path(tmp_path / "state"))
    assert db == {"a": ("2-1", "a-2-1-x86_64.pkg.tar.zst")}
    assert res.added == ["a"] and res.removed == ["b"]
    assert not (lr.repo_dir(tmp_path / "state") / "b-1-1-x86_64.pkg.tar.zst").exists()
    # The superseded version's file goes too (deleted by sync, not repo-add -R,
    # which would also delete a same-version rebuild's new file).
    assert not (lr.repo_dir(tmp_path / "state") / "a-1-1-x86_64.pkg.tar.zst").exists()


def test_unchanged_set_runs_no_tool(tmp_path):
    _pkg(tmp_path / "pkgdest", "a", "1-1")
    _sync(tmp_path, {"a": "1-1"})
    lr.reset_session()
    res, tools = _sync(tmp_path, {"a": "1-1"})
    assert tools.calls == [] and res.added == res.removed == []


@pytest.fixture
def built_in_place(tmp_path, state_dir):
    """Package ``a`` 1-1 built beside its PKGBUILD (no PKGDEST) and installed.

    Returns ``(file, sync)``; ``sync()`` starts a new run."""
    from sysforge.primitives import pacman

    art = _pkg(tmp_path / "src" / "a", "a", "1-1")

    def sync():
        lr.reset_session()
        with patch.object(bs, "host_only_packages", return_value={"a"}), \
                patch.object(bs, "_source_built_packages", return_value={"a"}), \
                patch("sysforge.primitives.pacman.get_installed_version",
                      side_effect={"a": "1-1"}.get), \
                patch("sysforge.primitives.local_repo.run.run_or_raise",
                      side_effect=FakeRepoTools()):
            return lr.sync(state_dir, None)

    with patch.object(pacman, "get_pkgdest", return_value=None), \
            patch.object(pacman, "read_pkgname_from_file", return_value="a"):
        pacman.record_installed_artifacts([art])
        yield art, sync


def test_without_pkgdest_a_package_is_published_from_where_it_was_built(
        built_in_place, state_dir):
    """4.0.1-B21: Arch ships no PKGDEST, so makepkg leaves a package beside its
    PKGBUILD. Nothing was published, and a build needing one could not start."""
    art, sync = built_in_place
    _pkg(art.parent, "a", "2-1")  # built later, not installed
    res = sync()
    assert res.added == ["a"] and res.missing == []
    assert lr._read_db(lr.db_path(state_dir))["a"] == ("1-1", art.name)


@pytest.mark.parametrize("how", ["in place", "replaced", "symlink"])
def test_a_file_changed_after_the_install_is_never_published(
        built_in_place, state_dir, tmp_path, how):
    """The package's own directory is writable in its sandbox, so a later build
    the user declined can put other bytes under the installed version's name."""
    art, sync = built_in_place
    if how == "in place":
        art.write_bytes(b"evil")
    elif how == "replaced":
        art.unlink()
        art.write_bytes(b"evil")
    else:
        art.rename(tmp_path / "moved")
        art.symlink_to(tmp_path / "moved")
    res = sync()
    assert res.added == [] and res.missing == ["a"]


def test_a_published_package_does_not_change_with_the_file_it_came_from(
        built_in_place, state_dir):
    art, sync = built_in_place
    sync()
    published = lr.repo_dir(state_dir) / art.name
    good = published.read_bytes()
    with art.open("r+b") as f:
        f.write(b"evil")
    assert published.read_bytes() == good
    sync()
    assert published.read_bytes() == good


def test_pruned_installed_artifact_warns_and_continues(tmp_path, caplog):
    res, _ = _sync(tmp_path, {"gone": "1-1"})
    assert res.missing == ["gone"]


def test_repo_add_failure_refuses(tmp_path):
    _pkg(tmp_path / "pkgdest", "a", "1-1")
    with pytest.raises(bs.SandboxUnavailable, match="repo-add"):
        _sync(tmp_path, {"a": "1-1"}, tools=lambda *a, **k: (_ for _ in ()).throw(
            RuntimeError("boom")))


def test_signatures_are_not_published(tmp_path):
    p = _pkg(tmp_path / "pkgdest", "a", "1-1")
    Path(str(p) + ".sig").write_bytes(b"sig")
    _sync(tmp_path, {"a": "1-1"})
    assert not list(lr.repo_dir(tmp_path / "state").glob("*.sig"))


def test_runs_once_per_session(tmp_path):
    _pkg(tmp_path / "pkgdest", "a", "1-1")
    _sync(tmp_path, {"a": "1-1"})
    res, tools = _sync(tmp_path, {"a": "1-1", "b": "1-1"})
    assert tools.calls == [] and res.added == []


def test_repo_is_outside_any_pkgbuild_dir(tmp_path):
    assert lr.repo_dir(tmp_path / "state") == tmp_path / "state" / "local-repo"


# ---------------------------------------------------------------------------
# 2. The chroot pacman.conf section
# ---------------------------------------------------------------------------

_STOCK_CONF = "[options]\nArchitecture = auto\n\n[core]\nInclude = /etc/pacman.d/mirrorlist\n\n" \
              "[extra]\nInclude = /etc/pacman.d/mirrorlist\n"


def _root_conf(tmp_path, text=_STOCK_CONF):
    root = tmp_path / "chroot" / "root"
    (root / "etc").mkdir(parents=True, exist_ok=True)
    (root / "etc" / "pacman.conf").write_text(text)
    return bs.SandboxPolicy(enabled=True, chroot_dir=tmp_path / "chroot", local_repo=True)


def _ensure(pol, state):
    """ensure_chroot_section, counting conf rewrites (replace_file calls)."""
    real = lr.replace_file
    with patch("sysforge.primitives.local_repo.replace_file", side_effect=real) as rf:
        lr.ensure_chroot_section(pol, state)
    return rf


def test_section_is_inserted_before_the_first_repo(tmp_path):
    pol = _root_conf(tmp_path)
    _ensure(pol, tmp_path / "state")
    text = (pol.chroot_dir / "root/etc/pacman.conf").read_text()
    assert text.index("[sysforge-local]") < text.index("[core]")
    assert text.index("[options]") < text.index("[sysforge-local]")
    assert f"Server = file://{lr.repo_dir(tmp_path / 'state')}" in text
    assert "SigLevel = Never" in text


def test_section_is_idempotent(tmp_path):
    pol = _root_conf(tmp_path)
    _ensure(pol, tmp_path / "state")
    rp = _ensure(pol, tmp_path / "state")
    text = (pol.chroot_dir / "root/etc/pacman.conf").read_text()
    assert text.count("[sysforge-local]") == 1
    assert rp.call_count == 0  # nothing to write the second time


def test_section_rewritten_when_the_state_dir_moves(tmp_path):
    pol = _root_conf(tmp_path)
    _ensure(pol, tmp_path / "old")
    _ensure(pol, tmp_path / "new")
    text = (pol.chroot_dir / "root/etc/pacman.conf").read_text()
    assert str(tmp_path / "new") in text and str(tmp_path / "old") not in text
    assert text.count("[sysforge-local]") == 1


def test_conf_rewrite_keeps_the_existing_mode(tmp_path):
    """The root's pacman.conf is replaced through atomic_write.replace_file
    (mode/owner kept), not reinstalled at a fixed mode."""
    pol = _root_conf(tmp_path)
    conf = pol.chroot_dir / "root/etc/pacman.conf"
    conf.chmod(0o640)
    _ensure(pol, tmp_path / "state")
    assert conf.stat().st_mode & 0o777 == 0o640


def test_conf_replace_failure_refuses(tmp_path):
    pol = _root_conf(tmp_path)
    with patch("sysforge.primitives.local_repo.replace_file",
               side_effect=PermissionError("read-only")):
        with pytest.raises(bs.SandboxUnavailable, match="pacman.conf"):
            lr.ensure_chroot_section(pol, tmp_path / "state")


# ---------------------------------------------------------------------------
# 3. The 2026-09-11 regression
# ---------------------------------------------------------------------------

_real_tools = pytest.mark.skipif(
    not (shutil.which("pacman") and shutil.which("repo-add") and shutil.which("makepkg")),
    reason="needs pacman, repo-add and makepkg")


@_real_tools
def test_identical_pkgver_resolves_from_sysforge_local(tmp_path):
    """The 2026-09-11 break: the same llvm-libs pkgver in [sysforge-local] and
    [extra] must resolve to [sysforge-local] because it is listed first."""
    dbdir = tmp_path / "db" / "sync"
    dbdir.mkdir(parents=True)
    for repo, desc in (("sysforge-local", "host build"), ("extra", "repo build")):
        d = tmp_path / repo
        d.mkdir()
        (d / "PKGBUILD").write_text(
            f"pkgname=llvm-libs\npkgver=22.1.8\npkgrel=2\npkgdesc='{desc}'\narch=(any)\n"
            "package() { :; }\n")
        env = {k: v for k, v in os.environ.items() if k not in ("CC", "CXX", "MAKEPKG_CONF")}
        env.update(PKGDEST=str(d), BUILDDIR=str(d / "b"), SRCDEST=str(d / "s"))
        subprocess.run(["makepkg", "-d", "--nocheck", "-f"], cwd=d, check=True,
                       capture_output=True, env=env)
        pkg = next(d.glob("llvm-libs-*.pkg.tar*"))
        subprocess.run(["repo-add", "-q", str(d / f"{repo}.db.tar.gz"), str(pkg)],
                       check=True, capture_output=True)
        shutil.copy(d / f"{repo}.db.tar.gz", dbdir / f"{repo}.db")
    section = lr.section_text(tmp_path / "unused").replace(
        f"file://{lr.repo_dir(tmp_path / 'unused')}", f"file://{tmp_path / 'sysforge-local'}")
    conf = tmp_path / "pacman.conf"
    conf.write_text(
        "[options]\nArchitecture = auto\n\n" + section
        + f"\n[extra]\nSigLevel = Never\nServer = file://{tmp_path / 'extra'}\n")
    out = subprocess.run(
        ["pacman", "--config", str(conf), "--dbpath", str(tmp_path / "db"),
         "-Sp", "--print-format", "%r %v", "llvm-libs"],
        check=True, capture_output=True, text=True).stdout.strip()
    assert out == "sysforge-local 22.1.8-2"


# ---------------------------------------------------------------------------
# Final-review fixes
# ---------------------------------------------------------------------------

def test_same_version_rebuild_republishes_the_new_build(tmp_path):
    """Review #2: a reconverge/PGO rebuild keeps name-ver-rel-arch, and makepkg
    writes a new inode. The repo must serve the new bytes, not the old link."""
    p = _pkg(tmp_path / "pkgdest", "llvm-libs", "22.1.8-2")
    _sync(tmp_path, {"llvm-libs": "22.1.8-2"})
    lr.reset_session()
    p.unlink()
    p.write_bytes(b"rebuilt with new flags")
    res, tools = _sync(tmp_path, {"llvm-libs": "22.1.8-2"})
    published = lr.repo_dir(tmp_path / "state") / p.name
    assert published.read_bytes() == b"rebuilt with new flags"
    assert res.added == ["llvm-libs"]
    assert not any("-R" in c for c in tools.calls)  # -R would delete the new file


def test_pruned_installed_artifact_keeps_its_published_copy(tmp_path):
    """Review #3: the repo's hard link may be the last copy of the build the
    host runs; pruning PKGDEST must not make sync delete it."""
    p = _pkg(tmp_path / "pkgdest", "a", "1-1")
    _sync(tmp_path, {"a": "1-1"})
    lr.reset_session()
    p.unlink()
    res, _ = _sync(tmp_path, {"a": "1-1"})
    assert res.removed == [] and res.missing == []
    assert lr._read_db(lr.db_path(tmp_path / "state"))["a"][0] == "1-1"
    assert (lr.repo_dir(tmp_path / "state") / p.name).exists()


def test_section_names_only_the_host_repo(tmp_path):
    """Review #1: arch-nspawn bind-mounts every file:// Server from the HOST,
    so an in-root fallback path would make every container fail to start."""
    block = lr.section_text(tmp_path / "state")
    servers = [line for line in block.splitlines() if line.startswith("Server")]
    assert servers == [f"Server = file://{lr.repo_dir(tmp_path / 'state')}"]


def test_ensure_seeds_a_valid_repo_on_the_host_before_listing_it(tmp_path):
    """The bind source must exist before any arch-nspawn reads the block."""
    pol = _root_conf(tmp_path)
    state = tmp_path / "state"
    _ensure(pol, state)
    assert lr._read_db(lr.db_path(state)) == {}
    assert (lr.repo_dir(state) / f"{lr.REPO_NAME}.db").exists()  # what pacman fetches


def test_ensure_keeps_an_existing_repo(tmp_path):
    pol = _root_conf(tmp_path)
    _pkg(tmp_path / "pkgdest", "a", "1-1")
    _sync(tmp_path, {"a": "1-1"})
    _ensure(pol, tmp_path / "state")
    assert "a" in lr._read_db(lr.db_path(tmp_path / "state"))


def test_remove_section_drops_the_block(tmp_path):
    """Review #1a: a block left behind keeps the (stale) repo mounted."""
    pol = _root_conf(tmp_path)
    _ensure(pol, tmp_path / "state")
    lr.remove_chroot_section(pol)
    assert (pol.chroot_dir / "root/etc/pacman.conf").read_text() == _STOCK_CONF


def test_remove_section_without_a_block_writes_nothing(tmp_path):
    pol = _root_conf(tmp_path)
    with patch("sysforge.primitives.local_repo.replace_file") as rf:
        lr.remove_chroot_section(pol)
    assert not rf.called


def test_remove_section_failure_refuses(tmp_path):
    pol = _root_conf(tmp_path)
    _ensure(pol, tmp_path / "state")
    with patch("sysforge.primitives.local_repo.replace_file",
               side_effect=PermissionError("ro")):
        with pytest.raises(bs.SandboxUnavailable, match="pacman.conf"):
            lr.remove_chroot_section(pol)


# ---------------------------------------------------------------------------
# 2026-10-10: foreign packages and [multilib]
# ---------------------------------------------------------------------------

def test_publishes_foreign_packages_sysforge_did_not_build(tmp_path):
    """The repo carries the host-only set, not just what sysforge built: an AUR
    package from another tool is just as absent from the stock repos."""
    _pkg(tmp_path / "pkgdest", "pop-icon-theme-git", "1:3.5.1-2")
    with patch.object(bs, "_source_built_packages", return_value=set()), \
            patch("sysforge.primitives.pacman.get_foreign_packages",
                  return_value={"pop-icon-theme-git": "1:3.5.1-2"}), \
            patch("sysforge.primitives.local_repo.pacman.get_installed_version",
                  return_value="1:3.5.1-2"), \
            patch("sysforge.primitives.local_repo.run.run_or_raise",
                  side_effect=FakeRepoTools()):
        res = lr.sync(tmp_path / "state", tmp_path / "pkgdest")
    assert res.added == ["pop-icon-theme-git"]


def test_publishes_a_dropped_repo_package_from_the_pacman_cache(tmp_path):
    """4.0.0-B7: lib32-tdb left [multilib]; the host runs the last repo build,
    which survives only in pacman's cache. That exact file is published."""
    cached = _pkg(tmp_path / "pacman-cache", "lib32-tdb", "1.4.15-1")
    Path(str(cached) + ".sig").write_bytes(b"sig")
    res, _ = _sync(tmp_path, {"lib32-tdb": "1.4.15-1"})
    assert res.added == ["lib32-tdb"] and res.missing == []
    published = lr.repo_dir(tmp_path / "state") / cached.name
    assert published.read_bytes() == cached.read_bytes()


def test_never_publishes_a_source_built_package_from_the_pacman_cache(tmp_path):
    """The cache may hold the repo build at the version sysforge rebuilt —
    the 2026-09-11 skew this repo exists to prevent."""
    stock = _pkg(tmp_path / "pacman-cache", "llvm-libs", "22.1.8-2")
    Path(str(stock) + ".sig").write_bytes(b"sig")
    res, _ = _sync(tmp_path, {"llvm-libs": "22.1.8-2"}, source_built={"llvm-libs"})
    assert res.added == [] and res.missing == ["llvm-libs"]


def test_missing_foreign_package_does_not_promise_a_repo_version(tmp_path, capsys):
    """No stock repo carries a foreign package, so the old "the container will
    use the repo version" was false; say what will actually happen."""
    with patch("sysforge.primitives.local_repo.pacman.get_foreign_packages",
               return_value={"lib32-tdb": "1.4.15-1"}):
        res, _ = _sync(tmp_path, {"lib32-tdb": "1.4.15-1"})
    assert res.missing == ["lib32-tdb"]
    err = capsys.readouterr().err
    assert "no stock repo" in err and "sysforge build lib32-tdb" in err
    assert "will use the repo version" not in err


_MULTILIB_ON = _STOCK_CONF + "\n[multilib]\nInclude = /etc/pacman.d/mirrorlist\n"
_MULTILIB_COMMENTED = _STOCK_CONF + "\n#[multilib]\n#Include = /etc/pacman.d/mirrorlist\n"


def _host_conf(tmp_path, text):
    host = tmp_path / "host-pacman.conf"
    host.write_text(text)
    return host


def test_multilib_is_enabled_when_the_host_has_it(tmp_path):
    """lib32-* builds resolve lib32 deps from [multilib]; the stock chroot
    ships it commented out (lib32-vulkan-icd-loader-git, 2026-10-10)."""
    pol = _root_conf(tmp_path, _MULTILIB_COMMENTED)
    lr.ensure_chroot_multilib(pol, host_conf=_host_conf(tmp_path, _MULTILIB_ON))
    conf = (tmp_path / "chroot" / "root" / "etc" / "pacman.conf").read_text()
    assert "\n[multilib]\nInclude = /etc/pacman.d/mirrorlist\n" in conf
    assert "#[multilib]" not in conf


def test_multilib_is_appended_when_the_root_has_no_stanza(tmp_path):
    pol = _root_conf(tmp_path)
    lr.ensure_chroot_multilib(pol, host_conf=_host_conf(tmp_path, _MULTILIB_ON))
    conf = (tmp_path / "chroot" / "root" / "etc" / "pacman.conf").read_text()
    assert conf.rstrip().endswith("[multilib]\nInclude = /etc/pacman.d/mirrorlist")


def test_multilib_left_alone_when_the_host_lacks_it(tmp_path):
    pol = _root_conf(tmp_path, _MULTILIB_COMMENTED)
    with patch("sysforge.primitives.local_repo.replace_file") as rf:
        lr.ensure_chroot_multilib(pol, host_conf=_host_conf(tmp_path, _MULTILIB_COMMENTED))
    assert not rf.called


def test_multilib_already_on_writes_nothing(tmp_path):
    pol = _root_conf(tmp_path, _MULTILIB_ON)
    with patch("sysforge.primitives.local_repo.replace_file") as rf:
        lr.ensure_chroot_multilib(pol, host_conf=_host_conf(tmp_path, _MULTILIB_ON))
    assert not rf.called


def test_multilib_conf_failure_refuses(tmp_path):
    pol = _root_conf(tmp_path, _MULTILIB_COMMENTED)
    with patch("sysforge.primitives.local_repo.replace_file",
               side_effect=OSError("ro")):
        with pytest.raises(bs.SandboxUnavailable, match="multilib"):
            lr.ensure_chroot_multilib(pol, host_conf=_host_conf(tmp_path, _MULTILIB_ON))

# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""Tests for primitives/fs_provision.py — the one home for sysforge runtime
directory provisioning (root:sysforge 2775; usermod + per-run repair)."""

import os
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from sysforge.primitives import fs_provision
from sysforge.primitives.fs_provision import (
    SYSFORGE_DIR_MODE,
    SYSFORGE_GROUP,
    FsProvisionError,
    build_user,
    ensure_writable_dir,
)


# ---------------------------------------------------------------------------
# build_user
# ---------------------------------------------------------------------------


def test_build_user_prefers_sudo_user(monkeypatch):
    monkeypatch.setenv("SUDO_USER", "invoker")
    monkeypatch.setenv("USER", "root")
    assert build_user() == "invoker"


def test_build_user_falls_back_to_user(monkeypatch):
    monkeypatch.delenv("SUDO_USER", raising=False)
    monkeypatch.setenv("USER", "keith")
    assert build_user() == "keith"


# ---------------------------------------------------------------------------
# ensure_writable_dir — fast path (no sudo)
# ---------------------------------------------------------------------------


def test_ensure_writable_dir_user_path_no_sudo(tmp_path):
    """A user-writable target is created directly and never shells out."""
    target = tmp_path / "cache" / "llvm-pgo"
    with patch("subprocess.run") as mock_run:
        out = ensure_writable_dir(target)
    assert out == target
    assert target.is_dir()
    mock_run.assert_not_called()


def test_ensure_writable_dir_dry_run_noop(tmp_path):
    target = tmp_path / "cache" / "llvm-pgo"
    with patch("subprocess.run") as mock_run:
        ensure_writable_dir(target, dry_run=True)
    assert not target.exists()
    mock_run.assert_not_called()


# ---------------------------------------------------------------------------
# ensure_writable_dir — fast-path group/setgid self-heal (2.2.0-B6)
# ---------------------------------------------------------------------------


def test_fast_path_heals_group_and_setgid_when_owned_member(tmp_path):
    """A user-created (writable) dir landing user:user 0755 is self-healed to
    SYSFORGE_GROUP + setgid mode via a plain chgrp/chmod — no sudo — when we own
    it and hold the group. This closes the fast-path gap that left children
    unable to inherit the group."""
    target = tmp_path / "cache" / "sysforge" / "llvm-pgo"
    fake_gid = 6000  # differs from the test user's real gid → chgrp needed
    with patch("grp.getgrnam", return_value=SimpleNamespace(gr_gid=fake_gid, gr_mem=[])), \
         patch("os.getgroups", return_value=[fake_gid]), \
         patch("os.chown") as mock_chown, \
         patch("os.chmod") as mock_chmod, \
         patch("subprocess.run") as mock_run:
        out = ensure_writable_dir(target)

    assert out == target
    mock_run.assert_not_called()  # heal is sudo-free
    mock_chown.assert_called_once_with(target, -1, fake_gid)
    mock_chmod.assert_called_once_with(target, SYSFORGE_DIR_MODE, follow_symlinks=True)


def test_fast_path_skips_heal_when_not_group_member(tmp_path):
    """When the current process does not hold SYSFORGE_GROUP, no unprivileged
    chgrp/chmod is attempted (it would fail with EPERM)."""
    target = tmp_path / "cache" / "x"
    with patch("grp.getgrnam", return_value=SimpleNamespace(gr_gid=6000, gr_mem=[])), \
         patch("os.getgroups", return_value=[1000]), \
         patch("os.chown") as mock_chown, \
         patch("os.chmod") as mock_chmod:
        ensure_writable_dir(target)

    mock_chown.assert_not_called()
    mock_chmod.assert_not_called()


def test_fast_path_skips_heal_when_not_owner(tmp_path):
    """A writable-but-not-owned dir is left to the slow path (chgrp/chmod would
    need sudo); the fast-path heal only touches dirs we own."""
    target = tmp_path / "cache" / "y"
    with patch("grp.getgrnam", return_value=SimpleNamespace(gr_gid=6000, gr_mem=[])), \
         patch("os.getgroups", return_value=[6000]), \
         patch("os.geteuid", return_value=os.geteuid() + 12345), \
         patch("os.chown") as mock_chown, \
         patch("os.chmod") as mock_chmod:
        ensure_writable_dir(target)

    mock_chown.assert_not_called()
    mock_chmod.assert_not_called()


def test_fast_path_heal_is_best_effort(tmp_path):
    """A chgrp/chmod failure during heal is swallowed — the dir is already
    writable, so the call still succeeds."""
    target = tmp_path / "cache" / "z"
    with patch("grp.getgrnam", return_value=SimpleNamespace(gr_gid=6000, gr_mem=[])), \
         patch("os.getgroups", return_value=[6000]), \
         patch("os.chown", side_effect=PermissionError(1, "nope")):
        out = ensure_writable_dir(target)

    assert out == target


def test_fast_path_no_heal_when_group_unknown(tmp_path):
    """If SYSFORGE_GROUP does not exist yet, there is nothing to heal to and no
    chown/chmod is attempted."""
    target = tmp_path / "cache" / "w"
    with patch("grp.getgrnam", side_effect=KeyError("sysforge")), \
         patch("os.chown") as mock_chown, \
         patch("os.chmod") as mock_chmod:
        ensure_writable_dir(target)

    mock_chown.assert_not_called()
    mock_chmod.assert_not_called()


# ---------------------------------------------------------------------------
# ensure_writable_dir — slow path (sudo provisioning)
# ---------------------------------------------------------------------------


def test_ensure_writable_dir_root_owned_provisions_group(tmp_path, monkeypatch):
    """A root-owned ancestor (mkdir raises EACCES) provisions the group,
    adds the user, and installs/repairs the dir as root:sysforge 2775."""
    target = tmp_path / "var" / "cache" / "sysforge" / "llvm-pgo"
    monkeypatch.setenv("SUDO_USER", "buildbot")

    def raise_eacces(*a, **k):
        raise PermissionError(13, "Permission denied")

    with patch("pathlib.Path.mkdir", side_effect=raise_eacces), \
         patch.object(fs_provision, "_group_exists", return_value=False), \
         patch.object(fs_provision, "_user_in_group", return_value=False), \
         patch("subprocess.run", return_value=MagicMock(returncode=0)) as mock_run:
        ensure_writable_dir(target)

    calls = [c.args[0] for c in mock_run.call_args_list]
    mode = f"{SYSFORGE_DIR_MODE:o}"
    assert ["sudo", "groupadd", "-f", SYSFORGE_GROUP] in calls
    assert ["sudo", "usermod", "-aG", SYSFORGE_GROUP, "buildbot"] in calls
    assert ["sudo", "install", "-d", "-m", mode, "-g", SYSFORGE_GROUP, str(target)] in calls
    assert ["sudo", "chgrp", SYSFORGE_GROUP, str(target)] in calls
    assert ["sudo", "chmod", mode, str(target)] in calls


def test_ensure_writable_dir_existing_group_skips_usermod(tmp_path, monkeypatch):
    """When the group exists and the user is already a member, neither groupadd
    nor usermod runs — only the install/chgrp/chmod repair."""
    target = tmp_path / "var" / "lib" / "sysforge"
    monkeypatch.setenv("SUDO_USER", "keith")

    def raise_eacces(*a, **k):
        raise PermissionError(13, "Permission denied")

    with patch("pathlib.Path.mkdir", side_effect=raise_eacces), \
         patch.object(fs_provision, "_group_exists", return_value=True), \
         patch.object(fs_provision, "_user_in_group", return_value=True), \
         patch("subprocess.run", return_value=MagicMock(returncode=0)) as mock_run:
        ensure_writable_dir(target)

    flat = [c.args[0] for c in mock_run.call_args_list]
    assert not any(c[:2] == ["sudo", "groupadd"] for c in flat)
    assert not any(c[:2] == ["sudo", "usermod"] for c in flat)
    assert ["sudo", "chgrp", SYSFORGE_GROUP, str(target)] in flat


def _slow_path_calls(target, *, holds_group, user="buildbot", monkeypatch):
    monkeypatch.setenv("SUDO_USER", user)

    def raise_eacces(*a, **k):
        raise PermissionError(13, "Permission denied")

    with patch("pathlib.Path.mkdir", side_effect=raise_eacces), \
         patch.object(fs_provision, "_group_exists", return_value=True), \
         patch.object(fs_provision, "_user_in_group", return_value=False), \
         patch.object(fs_provision, "_process_holds_group", return_value=holds_group), \
         patch("subprocess.run", return_value=MagicMock(returncode=0)) as mock_run:
        ensure_writable_dir(target)
    return [c.args[0] for c in mock_run.call_args_list]


def test_slow_path_grants_an_acl_until_the_group_takes_effect(tmp_path, monkeypatch):
    """3.5.0-B134: `usermod -aG` only counts from the next login, and a
    group-writable dir is no use to a process outside the group, so the first
    session after install could not write the state dir at all: builds went
    unrecorded and `update` crashed. A per-user ACL (inherited by what is
    created below it) makes the dir writable in this session too."""
    target = tmp_path / "var" / "lib" / "sysforge"
    calls = _slow_path_calls(target, holds_group=False, monkeypatch=monkeypatch)
    assert ["sudo", "setfacl", "-R", "-m", "u:buildbot:rwX,d:u:buildbot:rwX",
            str(target)] in calls


def test_slow_path_needs_no_acl_once_the_group_is_held(tmp_path, monkeypatch):
    target = tmp_path / "var" / "lib" / "sysforge"
    calls = _slow_path_calls(target, holds_group=True, monkeypatch=monkeypatch)
    assert not any(c[:2] == ["sudo", "setfacl"] for c in calls)


def test_slow_path_grants_root_no_acl(tmp_path, monkeypatch):
    target = tmp_path / "var" / "lib" / "sysforge"
    calls = _slow_path_calls(target, holds_group=False, user="root", monkeypatch=monkeypatch)
    assert not any(c[:2] == ["sudo", "setfacl"] for c in calls)


def test_ensure_writable_dir_no_sudo_allowed_raises(tmp_path):
    """allow_sudo=False over a non-writable target raises FsProvisionError so
    callers (e.g. state-dir resolution) can fall back to an XDG location."""
    target = tmp_path / "var" / "lib" / "sysforge"
    with patch("pathlib.Path.mkdir", side_effect=PermissionError(13, "nope")):
        with pytest.raises(FsProvisionError):
            ensure_writable_dir(target, allow_sudo=False)


def test_ensure_writable_dir_sudo_missing_raises(tmp_path):
    """sudo not installed surfaces as FsProvisionError, not a raw FileNotFoundError."""
    target = tmp_path / "var" / "cache" / "sysforge"
    with patch("pathlib.Path.mkdir", side_effect=PermissionError(13, "nope")), \
         patch.object(fs_provision, "_group_exists", return_value=True), \
         patch.object(fs_provision, "_user_in_group", return_value=True), \
         patch("subprocess.run", side_effect=FileNotFoundError("sudo")):
        with pytest.raises(FsProvisionError):
            ensure_writable_dir(target)


# ---------------------------------------------------------------------------
# 3.5.0-B77: no sudo over a planted symlink
# ---------------------------------------------------------------------------

def _shared_tree(tmp_path):
    shared = tmp_path / "state"
    shared.mkdir()
    shared.chmod(0o2775)  # group-writable, like the provisioned state tree
    elsewhere = tmp_path / "victim"
    elsewhere.mkdir()
    return shared, elsewhere


def test_symlinked_target_is_refused_before_any_sudo(tmp_path):
    shared, elsewhere = _shared_tree(tmp_path)
    link = shared / "pgo-store"
    link.symlink_to(elsewhere)
    with patch.object(fs_provision.os, "access", return_value=False), \
         patch.object(fs_provision, "_run_priv", side_effect=AssertionError("sudo ran")), \
         patch.object(fs_provision, "_group_exists", side_effect=AssertionError("probed")):
        with pytest.raises(FsProvisionError, match="symlink"):
            ensure_writable_dir(link)


def test_symlinked_ancestor_in_a_shared_dir_is_refused(tmp_path):
    shared, elsewhere = _shared_tree(tmp_path)
    (shared / "a").symlink_to(elsewhere)
    with patch("pathlib.Path.mkdir", side_effect=PermissionError(13, "nope")), \
         patch.object(fs_provision, "_run_priv", side_effect=AssertionError("sudo ran")):
        with pytest.raises(FsProvisionError, match="symlink"):
            ensure_writable_dir(shared / "a" / "b")


def test_symlinked_ancestor_in_a_root_only_dir_is_fine(tmp_path):
    sysdir = tmp_path / "sys"
    sysdir.mkdir()
    sysdir.chmod(0o755)
    real = tmp_path / "real"
    real.mkdir()
    (sysdir / "home").symlink_to(real)
    fs_provision._refuse_planted_symlink(sysdir / "home" / "x" / "y")  # no raise


def test_remove_tree_never_follows_a_link(tmp_path):
    """4.2.0-B2: the stores are group-writable, so another member can plant one."""
    kept = tmp_path / "elsewhere" / "kept"
    kept.parent.mkdir()
    kept.touch()
    planted = tmp_path / "store"
    planted.symlink_to(kept.parent)
    with pytest.raises(FsProvisionError, match="refusing to delete"):
        fs_provision.remove_tree(planted)
    shared, elsewhere = _shared_tree(tmp_path)
    (elsewhere / "mesa").mkdir()
    (elsewhere / "mesa" / "mesa.profdata").touch()
    (shared / "pgo").symlink_to(elsewhere)
    with pytest.raises(FsProvisionError, match="refusing to delete"):
        fs_provision.remove_tree(shared / "pgo" / "mesa")
    assert (elsewhere / "mesa" / "mesa.profdata").exists()
    store = tmp_path / "real"
    store.mkdir()
    (store / "link").symlink_to(kept.parent)
    fs_provision.remove_tree(store)
    assert kept.exists() and not store.exists()

# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""
test_profile_store.py — inspection, reclamation and orphan notice for the
shared profile store (3.2.0-F11).
"""
from types import SimpleNamespace

import pytest

from sysforge.primitives import profile_store as mp


def _tcfg(tmp_path):
    return {"profile_store": str(tmp_path / "root"),
            "pgo_store": str(tmp_path / "root" / "llvm-pgo")}


def _file(path, size=10):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    return path


def test_list_profile_stores_reports_method_target_size(tmp_path):
    tc = _tcfg(tmp_path)
    root = tmp_path / "root"
    _file(root / "llvm-pgo" / "clang.profdata", 100)
    _file(root / "pgo" / "mesa" / "mesa.profdata", 50)
    (root / "pgo" / "mesa" / "mesa.profdata.version").write_text("1:26.1.3-2\n")
    _file(root / "pgo" / "htop" / "htop.profdata", 7)
    (root / "autofdo").mkdir(parents=True)  # seeded empty → not listed

    rows = {(r.method, r.target): r for r in mp.list_profile_stores(tc)}
    assert set(rows) == {("instr-pgo", None), ("pgo", "mesa"), ("pgo", "htop")}
    assert rows[("instr-pgo", None)].size_bytes == 100
    assert rows[("pgo", "mesa")].collected_version == "1:26.1.3-2"
    assert rows[("pgo", "htop")].path == root / "pgo" / "htop"


def test_list_profile_stores_reads_round_sidecar_version(tmp_path):
    tc = _tcfg(tmp_path)
    store = tmp_path / "root" / "autofdo" / "linux"
    _file(store / "kernel.afdo")
    (store / "round.toml").write_text('pkgver = "7.2.7.arch1-1"\n')
    rows = {(r.method, r.target): r for r in mp.list_profile_stores(tc)}
    assert rows[("autofdo", "linux")].collected_version == "7.2.7.arch1-1"


def test_list_profile_stores_reads_round_through_kernel_fdo(tmp_path, monkeypatch):
    """One reader for round.toml: kernel_fdo.read_round (no inline parse)."""
    from sysforge.primitives import kernel_fdo
    store = tmp_path / "root" / "autofdo" / "linux"
    _file(store / "kernel.afdo")
    (store / "round.toml").write_text('pkgver = "on-disk"\n')
    monkeypatch.setattr(kernel_fdo, "read_round",
                        lambda s: kernel_fdo.RoundInfo("via-read-round", None, None))
    rows = {(r.method, r.target): r for r in mp.list_profile_stores(_tcfg(tmp_path))}
    assert rows[("autofdo", "linux")].collected_version == "via-read-round"


@pytest.mark.parametrize("content", [b"not = [toml", b"pkgver = 7", b'pkgver = "\xff\xfe"\n'])
def test_list_profile_stores_malformed_sidecar_has_no_version(tmp_path, content):
    store = tmp_path / "root" / "autofdo" / "linux"
    _file(store / "kernel.afdo")
    (store / "round.toml").write_bytes(content)
    rows = {(r.method, r.target): r for r in mp.list_profile_stores(_tcfg(tmp_path))}
    assert rows[("autofdo", "linux")].collected_version is None


@pytest.mark.parametrize("sidecar", ["round.toml", "applied.toml"])
def test_list_profile_stores_age_ignores_sidecar_mtime(tmp_path, sidecar):
    """3.3.0-B16: a bookkeeping rewrite must not make an old profile read as new."""
    import os
    store = tmp_path / "root" / "autofdo" / "linux"
    profile = _file(store / "kernel.afdo")
    os.utime(profile, (1_000_000, 1_000_000))
    side = _file(store / sidecar)
    os.utime(side, (2_000_000, 2_000_000))
    rows = {(r.method, r.target): r for r in mp.list_profile_stores(_tcfg(tmp_path))}
    assert rows[("autofdo", "linux")].mtime == 1_000_000


def test_list_profile_stores_sidecar_only_store_still_dated(tmp_path):
    import os
    store = tmp_path / "root" / "autofdo" / "linux"
    side = _file(store / "round.toml")
    os.utime(side, (2_000_000, 2_000_000))
    rows = {(r.method, r.target): r for r in mp.list_profile_stores(_tcfg(tmp_path))}
    assert rows[("autofdo", "linux")].mtime == 2_000_000


def test_list_profile_stores_empty_when_nothing_collected(tmp_path):
    assert mp.list_profile_stores(_tcfg(tmp_path)) == []


def test_resolve_purge_target_parses_method_and_target(tmp_path):
    tc = _tcfg(tmp_path)
    assert mp.resolve_purge_target(tc, "pgo/htop") == tmp_path / "root" / "pgo" / "htop"
    assert mp.resolve_purge_target(tc, "pgo/mesa") == tmp_path / "root" / "pgo" / "mesa"


@pytest.mark.parametrize("spec", ["llvm-pgo", "pgo-mesa"])
def test_resolve_purge_target_refuses_an_unknown_method(tmp_path, spec):
    # pgo-mesa was retired in 4.0.0 (3.5.0-F17); its files move under pgo/.
    with pytest.raises(ValueError, match="unknown profile method"):
        mp.resolve_purge_target(_tcfg(tmp_path), spec)


def test_resolve_purge_target_refuses_path_escapes(tmp_path):
    with pytest.raises(ValueError):
        mp.resolve_purge_target(_tcfg(tmp_path), "pgo/../../etc")


def test_stores_for_package_finds_non_empty_stores(tmp_path):
    tc = _tcfg(tmp_path)
    root = tmp_path / "root"
    _file(root / "pgo" / "htop" / "htop.profdata")
    _file(root / "autofdo" / "linux-sysforge" / "kernel.afdo")
    (root / "propeller" / "linux-sysforge").mkdir(parents=True)  # empty
    assert mp.stores_for_package(tc, ["htop"]) == [root / "pgo" / "htop"]
    assert mp.stores_for_package(tc, ["linux-sysforge"]) == [
        root / "autofdo" / "linux-sysforge"]


def test_stores_for_package_maps_mesa_like_any_package(tmp_path):
    tc = _tcfg(tmp_path)
    _file(tmp_path / "root" / "pgo" / "mesa" / "mesa.profdata")
    assert mp.stores_for_package(tc, ["mesa"]) == [tmp_path / "root" / "pgo" / "mesa"]


# ---------------------------------------------------------------------------
# `sysforge state profiles`
# ---------------------------------------------------------------------------

def _args(**kw):
    base = dict(delete=None, yes=False, no_pager=True, state_dir=None)
    base.update(kw)
    return SimpleNamespace(**base)


def test_state_profiles_lists_the_store(tmp_path, monkeypatch, capsys):
    from sysforge import state_cmd

    tc = _tcfg(tmp_path)
    _file(tmp_path / "root" / "pgo" / "htop" / "htop.profdata", 2048)
    monkeypatch.setattr(mp, "load_toolchain_cfg", lambda: tc)
    assert state_cmd.cmd_state_profiles(_args()) == 0
    out = capsys.readouterr().out
    assert "pgo" in out and "htop" in out and "2.0 KiB" in out


def test_state_profiles_delete_needs_confirmation(tmp_path, monkeypatch):
    from sysforge import state_cmd

    tc = _tcfg(tmp_path)
    store = _file(tmp_path / "root" / "pgo" / "htop" / "htop.profdata").parent
    monkeypatch.setattr(mp, "load_toolchain_cfg", lambda: tc)
    monkeypatch.setattr("sysforge.primitives.prompt.is_interactive", lambda: True)
    monkeypatch.setattr("sysforge.primitives.prompt.prompt_choice", lambda *a, **k: "n")
    assert state_cmd.cmd_state_profiles(_args(delete="pgo/htop")) == 2
    assert store.is_dir()

    monkeypatch.setattr("sysforge.primitives.prompt.prompt_choice", lambda *a, **k: "y")
    assert state_cmd.cmd_state_profiles(_args(delete="pgo/htop")) == 0
    assert not store.exists()


def test_state_profiles_delete_refuses_without_a_tty(tmp_path, monkeypatch):
    from sysforge import state_cmd

    tc = _tcfg(tmp_path)
    store = _file(tmp_path / "root" / "pgo" / "mesa" / "mesa.profdata").parent
    monkeypatch.setattr(mp, "load_toolchain_cfg", lambda: tc)
    monkeypatch.setattr("sysforge.primitives.prompt.is_interactive", lambda: False)
    assert state_cmd.cmd_state_profiles(_args(delete="pgo/mesa")) == 2
    assert store.is_dir()


def test_state_profiles_delete_yes_skips_the_prompt_without_a_tty(tmp_path, monkeypatch):
    """F15: --yes is the one way to skip a confirmation, so a scripted run can
    delete a store as `state orphans --delete --yes` deletes artifacts."""
    from sysforge import state_cmd

    tc = _tcfg(tmp_path)
    store = _file(tmp_path / "root" / "pgo" / "htop" / "htop.profdata").parent
    monkeypatch.setattr(mp, "load_toolchain_cfg", lambda: tc)
    monkeypatch.setattr("sysforge.primitives.prompt.is_interactive", lambda: False)
    assert state_cmd.cmd_state_profiles(_args(delete="pgo/htop", yes=True)) == 0
    assert not store.exists()


@pytest.mark.parametrize("spec", ["pgo/htop", "pgo"])
def test_state_profiles_delete_under_a_parent_the_user_cannot_write(
        tmp_path, monkeypatch, capsys, spec):
    """4.2.0-B2: ``pgo/`` is root's, so removing the store's own directory failed
    with a traceback after its files were gone."""
    from sysforge import state_cmd

    tc = _tcfg(tmp_path)
    store = _file(tmp_path / "root" / "pgo" / "htop" / "htop.profdata").parent
    monkeypatch.setattr(mp, "load_toolchain_cfg", lambda: tc)
    store.parent.chmod(0o555)
    try:
        assert state_cmd.cmd_state_profiles(_args(delete=spec, yes=True)) == 0
        assert list(store.iterdir()) == []
        assert mp.list_profile_stores(tc) == []
        # A file that cannot go is an error, not a "Deleted".
        _file(store / "htop.profdata")
        store.chmod(0o555)
        capsys.readouterr()
        assert state_cmd.cmd_state_profiles(_args(delete=spec, yes=True)) == 1
        assert "Deleted" not in capsys.readouterr().out
    finally:
        store.parent.chmod(0o755)
        store.chmod(0o755)


def test_state_profiles_delete_rejects_unknown_method(tmp_path, monkeypatch):
    from sysforge import state_cmd

    monkeypatch.setattr(mp, "load_toolchain_cfg", lambda: _tcfg(tmp_path))
    assert state_cmd.cmd_state_profiles(_args(delete="bogus")) == 2


def test_cli_parses_state_profiles():
    from sysforge.cli import _build_parser

    args = _build_parser().parse_args(["state", "profiles", "--delete", "pgo/htop", "--yes"])
    assert (args.delete, args.yes) == ("pgo/htop", True)


# ---------------------------------------------------------------------------
# Orphan notice on revert / uninstall
# ---------------------------------------------------------------------------

def test_orphaned_profile_notice_names_the_path(tmp_path, monkeypatch):
    tc = _tcfg(tmp_path)
    store = _file(tmp_path / "root" / "pgo" / "htop" / "htop.profdata").parent
    monkeypatch.setattr(mp, "load_toolchain_cfg", lambda: tc)
    lines = mp.orphaned_profile_lines(["htop"])
    assert len(lines) == 1
    assert str(store) in lines[0] and "state profiles --delete pgo/htop" in lines[0]
    assert mp.orphaned_profile_lines(["ripgrep"]) == []


# --- 4.0.1-F8: what the removed toolchain PGO and BOLT build left behind ------

def _leftover_world(tmp_path, monkeypatch):
    root = tmp_path / "root"
    _file(root / "llvm-pgo" / "clang.profdata", 2048)
    _file(root / "bolt" / "llvm" / "merged.fdata", 2048)
    _file(root / "pgo" / "htop" / "htop.profdata", 2048)
    monkeypatch.setattr(mp, "load_toolchain_cfg", lambda: _tcfg(tmp_path))
    return root


def test_state_profiles_offers_to_clear_the_removed_builds_stores(tmp_path, monkeypatch, capsys):
    from sysforge import state_cmd
    root = _leftover_world(tmp_path, monkeypatch)
    assert state_cmd.cmd_state_profiles(_args()) == 0
    out = capsys.readouterr().out
    assert "which 5.0.0 removed" in out
    assert "state profiles --delete instr-pgo\n" in out
    assert "state profiles --delete bolt\n" in out
    for spec in ("instr-pgo", "bolt"):
        assert state_cmd.cmd_state_profiles(_args(delete=spec, yes=True)) == 0
    assert not (root / "llvm-pgo").exists() and not (root / "bolt").exists()
    capsys.readouterr()
    assert state_cmd.cmd_state_profiles(_args()) == 0
    out = capsys.readouterr().out
    assert "pgo/htop" in out and "5.0.0" not in out


def test_state_profiles_never_provisions_the_state_dir(tmp_path, monkeypatch, capsys):
    """3.4.0-B20: a read-only listing must not reach the sudo-capable
    provisioning path when /var/lib/sysforge is not writable."""
    from sysforge import state_cmd
    from sysforge.primitives import fs_provision
    from sysforge.primitives import paths

    _leftover_world(tmp_path, monkeypatch)
    monkeypatch.delenv("SYSFORGE_STATE_DIR")
    monkeypatch.setattr(paths, "_state_dir_is_writable", lambda p: False)

    def _provision(*a, **k):
        raise AssertionError("state profiles tried to provision the state dir")

    monkeypatch.setattr(fs_provision, "ensure_writable_dir", _provision)
    assert state_cmd.cmd_state_profiles(_args()) == 0


# --- 3.5.0-DEV2: loose store files, purge-target refusals, the profdata gate ---

def test_list_profile_stores_counts_loose_files_beside_the_targets(tmp_path):
    root = tmp_path / "root"
    _file(root / "autofdo" / "stray.afdo", 7)
    rows = {(r.method, r.target): r for r in mp.list_profile_stores(_tcfg(tmp_path))}
    assert rows[("autofdo", None)].size_bytes == 7


@pytest.mark.parametrize("spec", ["pgo/..", "pgo/.", "pgo/a/b", "pgo/ "])
def test_resolve_purge_target_refuses_a_path_outside_the_store(tmp_path, spec):
    with pytest.raises(ValueError, match="invalid profile store target"):
        mp.resolve_purge_target(_tcfg(tmp_path), spec)


def test_resolve_purge_target_maps_method_and_target(tmp_path):
    tc = _tcfg(tmp_path)
    assert mp.resolve_purge_target(tc, "pgo/htop") == mp.resolve_method_store(
        tc, "pgo", target="htop")


def test_try_load_toml_answers_none_on_bad_input(tmp_path):
    bad = tmp_path / "x.toml"
    bad.write_text("not [toml")
    assert mp._try_load_toml(bad) is None
    assert mp._try_load_toml(tmp_path / "missing.toml") is None

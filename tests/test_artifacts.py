# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT
import shutil
from pathlib import Path

import pytest

from sysforge.primitives import artifacts


def _reg(tmp_path):
    return artifacts.ArtifactRegistry(
        state_dir=tmp_path / "state", data_dir=tmp_path / "data"
    )


def test_registry_roundtrip_preserves_all_fields(tmp_path):
    reg = _reg(tmp_path)
    entry = artifacts.Artifact(
        name="backup.sh",
        dest=Path("/home/u/scripts/backup.sh"),
        cls="script",
        auth_hash="a" * 64,
        deployed_hash="b" * 64,
        deployed_at="2026-07-19T10:00:00Z",
    )
    reg.save({"backup.sh": entry})
    loaded = reg.load()
    assert loaded == {"backup.sh": entry}


def test_registry_load_missing_file_returns_empty(tmp_path):
    assert _reg(tmp_path).load() == {}


def test_rehash_updates_auth_hash_making_entry_pending(tmp_path):
    reg = _reg(tmp_path)
    src = tmp_path / "s.sh"
    src.write_text("original")
    artifacts.adopt(reg, src, cls=artifacts.CLASS_SCRIPT)

    reg.content_path("s.sh").write_text("edited")
    art = artifacts.rehash(reg, "s.sh")

    assert art.auth_hash == artifacts.hash_bytes(b"edited")
    assert art.deployed_hash == artifacts.hash_bytes(b"original")
    assert artifacts.status_of(reg, art) == artifacts.STATUS_PENDING


def test_rehash_unknown_name_raises(tmp_path):
    with pytest.raises(artifacts.ArtifactError, match="not managed"):
        artifacts.rehash(_reg(tmp_path), "nope")


def test_rehash_noop_leaves_status_ok(tmp_path):
    reg = _reg(tmp_path)
    src = tmp_path / "s.sh"
    src.write_text("original")
    artifacts.adopt(reg, src, cls=artifacts.CLASS_SCRIPT)

    art = artifacts.rehash(reg, "s.sh")

    assert artifacts.status_of(reg, art) == artifacts.STATUS_OK


def test_registry_roundtrip_never_deployed(tmp_path):
    reg = _reg(tmp_path)
    entry = artifacts.Artifact(
        name="x.hook",
        dest=Path("/etc/pacman.d/hooks/x.hook"),
        cls="pacman-hook",
        auth_hash="c" * 64,
        deployed_hash=None,
        deployed_at=None,
    )
    reg.save({"x.hook": entry})
    assert reg.load()["x.hook"].deployed_hash is None


def test_registry_escapes_quotes_and_backslashes_in_paths(tmp_path):
    reg = _reg(tmp_path)
    weird = Path('/home/u/scripts/we"ird\\name.sh')
    entry = artifacts.Artifact(
        name="weird", dest=weird, cls="script",
        auth_hash="d" * 64, deployed_hash=None, deployed_at=None,
    )
    reg.save({"weird": entry})
    assert reg.load()["weird"].dest == weird


def test_hash_file_returns_none_when_absent(tmp_path):
    assert artifacts.hash_file(tmp_path / "nope") is None


def test_hash_file_matches_hash_bytes(tmp_path):
    p = tmp_path / "f"
    p.write_bytes(b"hello")
    assert artifacts.hash_file(p) == artifacts.hash_bytes(b"hello")


def test_registry_roundtrip_survives_carriage_return_in_name_and_dest(tmp_path):
    reg = _reg(tmp_path)
    entry = artifacts.Artifact(
        name="weird\rname",
        dest=Path("/home/u/scripts/back\rup.sh"),
        cls="script",
        auth_hash="e" * 64,
        deployed_hash=None,
        deployed_at=None,
    )
    reg.save({"weird\rname": entry})
    loaded = reg.load()
    assert loaded == {"weird\rname": entry}


def test_registry_roundtrip_survives_other_c0_control_char(tmp_path):
    reg = _reg(tmp_path)
    entry = artifacts.Artifact(
        name="weird\x01name",
        dest=Path("/home/u/scripts/back\x01up.sh"),
        cls="script",
        auth_hash="f" * 64,
        deployed_hash=None,
        deployed_at=None,
    )
    reg.save({"weird\x01name": entry})
    loaded = reg.load()
    assert loaded == {"weird\x01name": entry}


def test_registry_load_corrupt_toml_raises(tmp_path):
    reg = _reg(tmp_path)
    reg.path.parent.mkdir(parents=True, exist_ok=True)
    reg.path.write_text("not [valid toml")
    try:
        reg.load()
    except artifacts.ArtifactRegistryError:
        pass
    else:
        raise AssertionError("expected ArtifactRegistryError")


def test_registry_load_missing_file_still_returns_empty(tmp_path):
    reg = _reg(tmp_path)
    assert not reg.path.exists()
    assert reg.load() == {}


@pytest.mark.parametrize(
    "name,expect_excluded",
    [
        ("real-unit.service", False),
        ("sshd.service.pacnew", True),
        ("thing.conf.pacsave", True),
        ("thing.conf.pacorig", True),
        ("backup.sh~", True),
        (".#locked.service", True),
    ],
)
def test_is_excluded_by_filename_rules(tmp_path, name, expect_excluded):
    p = tmp_path / name
    p.write_text("x")
    assert (artifacts.is_excluded(p) is not None) is expect_excluded


def test_scan_skips_wants_and_requires_dirs(tmp_path, monkeypatch):
    """systemctl-enable symlinks are systemd-owned enablement state, not
    user-authored artifacts."""
    root = tmp_path / "system"
    (root / "multi-user.target.wants").mkdir(parents=True)
    (root / "multi-user.target.wants" / "foo.service").write_text("link")
    (root / "sockets.target.requires").mkdir(parents=True)
    (root / "sockets.target.requires" / "bar.socket").write_text("link")
    (root / "mine.service").write_text("[Unit]\n")

    monkeypatch.setattr(
        artifacts.pacman, "owners_of",
        lambda c: {Path(p): None for p in c},
    )
    found = artifacts.scan([(str(root), artifacts.CLASS_UNIT)])
    assert [c.path.name for c in found] == ["mine.service"]


def test_scan_excludes_package_owned_files(tmp_path, monkeypatch):
    root = tmp_path / "hooks"
    root.mkdir()
    (root / "distro.hook").write_text("x")
    (root / "mine.hook").write_text("y")

    monkeypatch.setattr(
        artifacts.pacman, "owners_of",
        lambda c: {
            Path(p): ("somepkg" if Path(p).name == "distro.hook" else None)
            for p in c
        },
    )
    found = artifacts.scan([(str(root), artifacts.CLASS_HOOK)])
    assert [c.path.name for c in found] == ["mine.hook"]


def test_scan_labels_sysforge_hooks_rather_than_hiding_them(tmp_path, monkeypatch):
    from sysforge.primitives import pacman_hooks

    root = tmp_path / "hooks"
    root.mkdir()
    (root / pacman_hooks.HOOK_NAMES[0]).write_text("x")
    (root / "mine.hook").write_text("y")

    monkeypatch.setattr(
        artifacts.pacman, "owners_of",
        lambda c: {Path(p): None for p in c},
    )
    found = {c.path.name: c.owner for c in artifacts.scan(
        [(str(root), artifacts.CLASS_HOOK)]
    )}
    assert found[pacman_hooks.HOOK_NAMES[0]] == "sysforge"
    assert found["mine.hook"] == "you"


def test_scan_marks_unknown_when_ownership_lookup_fails(tmp_path, monkeypatch):
    """A failed lookup must never be presented as 'this is yours'."""
    root = tmp_path / "hooks"
    root.mkdir()
    (root / "mine.hook").write_text("y")

    monkeypatch.setattr(artifacts.pacman, "owners_of", lambda c: {})
    found = artifacts.scan([(str(root), artifacts.CLASS_HOOK)])
    assert [c.owner for c in found] == ["unknown"]


def test_scan_missing_root_is_not_an_error(tmp_path, monkeypatch):
    monkeypatch.setattr(artifacts.pacman, "owners_of", lambda c: {})
    assert artifacts.scan([(str(tmp_path / "absent"), artifacts.CLASS_SCRIPT)]) == []


def test_scan_does_not_label_sysforge_owned_basename_outside_hook_class(tmp_path, monkeypatch):
    """A user script sharing a basename with a sysforge hook, sitting in a
    script-class root, must never be labelled owner=sysforge — the basename
    guard exists only to bridge the hook scan-root/install-dir mismatch."""
    from sysforge.primitives import pacman_hooks

    root = tmp_path / "scripts"
    root.mkdir()
    (root / pacman_hooks.HOOK_NAMES[0]).write_text("mine, not sysforge's")

    monkeypatch.setattr(
        artifacts.pacman, "owners_of",
        lambda c: {Path(p): None for p in c},
    )
    found = {c.path.name: c.owner for c in artifacts.scan(
        [(str(root), artifacts.CLASS_SCRIPT)]
    )}
    assert found[pacman_hooks.HOOK_NAMES[0]] == "you"


def test_roots_from_config_uses_configured_table():
    cfg = {
        "artifacts": {
            "roots": [
                {"path": "/tmp/foo", "class": artifacts.CLASS_SCRIPT},
                {"path": "/tmp/bar", "class": artifacts.CLASS_HOOK},
            ]
        }
    }
    assert artifacts.roots_from_config(cfg) == (
        ("/tmp/foo", artifacts.CLASS_SCRIPT),
        ("/tmp/bar", artifacts.CLASS_HOOK),
    )


@pytest.mark.parametrize("cfg", [{}, {"artifacts": {}}, {"artifacts": {"roots": []}}])
def test_roots_from_config_falls_back_to_defaults_when_absent_or_empty(cfg):
    assert artifacts.roots_from_config(cfg) == artifacts.DEFAULT_ROOTS


def test_roots_from_config_skips_row_with_invalid_class(monkeypatch):
    warnings = []
    monkeypatch.setattr(artifacts.log, "warn", lambda tag, msg: warnings.append(msg))
    cfg = {
        "artifacts": {
            "roots": [
                {"path": "/tmp/foo", "class": "not-a-real-class"},
                {"path": "/tmp/bar", "class": artifacts.CLASS_SCRIPT},
            ]
        }
    }
    assert artifacts.roots_from_config(cfg) == (("/tmp/bar", artifacts.CLASS_SCRIPT),)
    assert warnings


def test_roots_from_config_skips_malformed_row_missing_key(monkeypatch):
    warnings = []
    monkeypatch.setattr(artifacts.log, "warn", lambda tag, msg: warnings.append(msg))
    cfg = {
        "artifacts": {
            "roots": [
                {"path": "/tmp/foo"},  # missing class
                {"path": "/tmp/bar", "class": artifacts.CLASS_SCRIPT},
            ]
        }
    }
    assert artifacts.roots_from_config(cfg) == (("/tmp/bar", artifacts.CLASS_SCRIPT),)
    assert warnings


AUTH = "a" * 64
DEPL = "b" * 64
OTHER = "c" * 64


def _art(tmp_path, auth, deployed):
    return artifacts.Artifact(
        name="f.sh", dest=tmp_path / "live" / "f.sh", cls=artifacts.CLASS_SCRIPT,
        auth_hash=auth, deployed_hash=deployed, deployed_at="2026-01-01T00:00:00Z",
    )


def _write_live(tmp_path, content: bytes | None):
    live = tmp_path / "live"
    live.mkdir(exist_ok=True)
    p = live / "f.sh"
    if content is None:
        p.unlink(missing_ok=True)
    else:
        p.write_bytes(content)
    return p


@pytest.mark.parametrize(
    "managed,deployed,live_bytes,expected",
    [
        # all three agree
        (b"same", True, b"same", "ok"),
        # managed copy edited, live still matches last deploy
        (b"edited", True, b"same", "pending"),
        # live changed outside sysforge
        (b"same", True, b"changed", "drifted"),
        # both sides moved
        (b"edited", True, b"changed", "conflict"),
        # live file deleted
        (b"same", True, None, "missing"),
        # taken away with `artifact remove`, which clears deployed_hash
        (b"same", False, None, "removed"),
        # managed copy deleted, with and without a live file
        (None, True, b"same", "lost"),
        (None, True, None, "lost"),
    ],
)
def test_status_of_three_way_matrix(tmp_path, managed, deployed, live_bytes, expected):
    """The registry always records b'same': status comes from the files, so an
    edited or deleted managed copy shows without a re-hash (4.2.0-B20)."""
    base = artifacts.hash_bytes(b"same")
    art = _art(tmp_path, base, base if deployed else None)
    _write_live(tmp_path, live_bytes)
    reg = _reg(tmp_path)
    if managed is not None:
        reg.content_dir.mkdir(parents=True)
        reg.content_path("f.sh").write_bytes(managed)
    assert artifacts.status_of(reg, art) == expected


def test_status_never_deployed_with_live_file_is_conflict(tmp_path):
    """Adopted but never deployed, yet something exists at dest that differs:
    we have no last-deployed anchor, so this needs a human."""
    art = _art(tmp_path, AUTH, None)
    art = artifacts.Artifact(**{**art.__dict__, "deployed_hash": None})
    _write_live(tmp_path, b"unexpected")
    reg = _reg(tmp_path)
    reg.content_dir.mkdir(parents=True)
    reg.content_path("f.sh").write_bytes(b"managed")
    assert artifacts.status_of(reg, art) == "conflict"


def test_script_root_on_path_true_when_present(tmp_path, monkeypatch):
    root = tmp_path / "scripts"
    root.mkdir()
    monkeypatch.delenv("SUDO_USER", raising=False)
    monkeypatch.setenv("PATH", f"/usr/bin:{root}")
    assert artifacts.script_root_on_path(root) is True


def test_script_root_on_path_false_when_absent(tmp_path, monkeypatch):
    root = tmp_path / "scripts"
    root.mkdir()
    monkeypatch.delenv("SUDO_USER", raising=False)
    monkeypatch.setenv("PATH", "/usr/bin:/usr/sbin")
    assert artifacts.script_root_on_path(root) is False


def test_script_root_on_path_ignores_trailing_slash(tmp_path, monkeypatch):
    root = tmp_path / "scripts"
    root.mkdir()
    monkeypatch.delenv("SUDO_USER", raising=False)
    monkeypatch.setenv("PATH", f"/usr/bin:{root}/")
    assert artifacts.script_root_on_path(root) is True


def test_script_root_on_path_matches_through_symlink(tmp_path, monkeypatch):
    real = tmp_path / "real-scripts"
    real.mkdir()
    link = tmp_path / "scripts"
    link.symlink_to(real)
    monkeypatch.delenv("SUDO_USER", raising=False)
    monkeypatch.setenv("PATH", f"/usr/bin:{real}")
    assert artifacts.script_root_on_path(link) is True


def test_script_root_on_path_abstains_under_sudo(tmp_path, monkeypatch):
    """sudo's secure_path replaces PATH — the process PATH is not the user's,
    so the check must not claim the root is missing."""
    root = tmp_path / "scripts"
    root.mkdir()
    monkeypatch.setenv("SUDO_USER", "keith")
    monkeypatch.setenv("PATH", "/usr/bin:/usr/sbin")
    assert artifacts.script_root_on_path(root) is None


def test_script_root_on_path_false_when_root_missing(tmp_path, monkeypatch):
    monkeypatch.delenv("SUDO_USER", raising=False)
    monkeypatch.setenv("PATH", "/usr/bin")
    assert artifacts.script_root_on_path(tmp_path / "absent") is False


def test_adopt_copies_content_and_records_entry(tmp_path):
    reg = _reg(tmp_path)
    src = tmp_path / "scripts" / "backup.sh"
    src.parent.mkdir(parents=True)
    src.write_text("#!/bin/sh\necho hi\n")

    art = artifacts.adopt(reg, src, cls=artifacts.CLASS_SCRIPT)

    assert reg.content_path("backup.sh").read_text() == "#!/bin/sh\necho hi\n"
    assert reg.load()["backup.sh"].dest == src
    assert art.auth_hash == art.deployed_hash
    assert art.deployed_at is not None


def test_adopt_leaves_source_in_place(tmp_path):
    reg = _reg(tmp_path)
    src = tmp_path / "scripts" / "s.sh"
    src.parent.mkdir(parents=True)
    src.write_text("x")
    artifacts.adopt(reg, src, cls=artifacts.CLASS_SCRIPT)
    assert src.exists(), "adopt must copy, never move"


def test_freshly_adopted_artifact_reads_ok(tmp_path):
    reg = _reg(tmp_path)
    src = tmp_path / "scripts" / "s.sh"
    src.parent.mkdir(parents=True)
    src.write_text("x")
    art = artifacts.adopt(reg, src, cls=artifacts.CLASS_SCRIPT)
    assert artifacts.status_of(reg, art) == artifacts.STATUS_OK


def test_adopt_rejects_unknown_class(tmp_path):
    reg = _reg(tmp_path)
    src = tmp_path / "s.sh"
    src.write_text("x")
    with pytest.raises(artifacts.ArtifactError, match="unknown class"):
        artifacts.adopt(reg, src, cls="nonsense")


def test_adopt_rejects_missing_source(tmp_path):
    reg = _reg(tmp_path)
    with pytest.raises(artifacts.ArtifactError, match="not found"):
        artifacts.adopt(reg, tmp_path / "absent.sh", cls=artifacts.CLASS_SCRIPT)


def test_adopt_rejects_duplicate_name(tmp_path):
    reg = _reg(tmp_path)
    src = tmp_path / "s.sh"
    src.write_text("x")
    artifacts.adopt(reg, src, cls=artifacts.CLASS_SCRIPT)
    with pytest.raises(artifacts.ArtifactError, match="already managed"):
        artifacts.adopt(reg, src, cls=artifacts.CLASS_SCRIPT)


def test_adopt_refuses_sysforge_owned_artifact(tmp_path):
    from sysforge.primitives import pacman_hooks
    reg = _reg(tmp_path)
    src = tmp_path / "hooks" / pacman_hooks.HOOK_NAMES[0]
    src.parent.mkdir(parents=True)
    src.write_text("x")
    with pytest.raises(artifacts.ArtifactError, match="sysforge"):
        artifacts.adopt(reg, src, cls=artifacts.CLASS_HOOK)


def test_adopt_does_not_refuse_non_hook_class_sharing_sysforge_basename(tmp_path):
    """The sysforge-owned basename guard is scoped to CLASS_HOOK — a script
    that happens to share a basename with a sysforge hook must stay
    adoptable (mirrors the scan()-side scoping)."""
    from sysforge.primitives import pacman_hooks
    reg = _reg(tmp_path)
    src = tmp_path / "scripts" / pacman_hooks.HOOK_NAMES[0]
    src.parent.mkdir(parents=True)
    src.write_text("x")
    art = artifacts.adopt(reg, src, cls=artifacts.CLASS_SCRIPT)
    assert art.name == pacman_hooks.HOOK_NAMES[0]


def test_class_for_path_infers_from_root(tmp_path):
    roots = ((str(tmp_path / "hooks"), artifacts.CLASS_HOOK),)
    assert artifacts.class_for_path(tmp_path / "hooks" / "a.hook", roots) == \
        artifacts.CLASS_HOOK
    assert artifacts.class_for_path(tmp_path / "elsewhere" / "a", roots) is None


# ---------------------------------------------------------------------------
# Per-class deploy/remove contracts (Task 11)
# ---------------------------------------------------------------------------


class _Done:
    returncode = 0
    stdout = ""
    stderr = ""


def _capture_priv(monkeypatch):
    calls = []
    monkeypatch.setattr(
        artifacts, "run_privileged",
        lambda argv, **kw: calls.append(argv) or _Done(),
    )
    return calls


def test_reload_after_change_is_for_units_only(monkeypatch, tmp_path):
    calls = _capture_priv(monkeypatch)
    unit = artifacts.Artifact("a.service", tmp_path / "a.service",
                              artifacts.CLASS_UNIT, AUTH, AUTH, None)
    script = artifacts.Artifact("a.sh", tmp_path / "a.sh",
                              artifacts.CLASS_SCRIPT, AUTH, AUTH, None)
    artifacts.reload_after_change(script)
    assert calls == [], "scripts need no post-action"
    artifacts.reload_after_change(unit)
    assert any("daemon-reload" in " ".join(c) for c in calls)


def test_pre_remove_disables_only_when_unit_enabled(monkeypatch, tmp_path):
    calls = _capture_priv(monkeypatch)
    monkeypatch.setattr(artifacts, "unit_is_enabled", lambda n: False)
    unit = artifacts.Artifact("a.service", tmp_path / "a.service",
                              artifacts.CLASS_UNIT, AUTH, AUTH, None)
    artifacts.pre_remove(unit)
    assert not any("disable" in " ".join(c) for c in calls)

    calls.clear()
    monkeypatch.setattr(artifacts, "unit_is_enabled", lambda n: True)
    artifacts.pre_remove(unit)
    assert any("disable" in " ".join(c) and "--now" in " ".join(c) for c in calls)


def test_write_live_script_is_unprivileged(monkeypatch, tmp_path):
    calls = _capture_priv(monkeypatch)
    dest = tmp_path / "scripts" / "s.sh"
    art = artifacts.Artifact("s.sh", dest, artifacts.CLASS_SCRIPT, AUTH, AUTH, None)
    artifacts.write_live(art, b"#!/bin/sh\n")
    assert dest.read_bytes() == b"#!/bin/sh\n"
    assert dest.stat().st_mode & 0o777 == 0o755
    assert calls == [], "user-owned scripts must not escalate"


def test_write_live_unit_is_privileged(monkeypatch, tmp_path):
    calls = _capture_priv(monkeypatch)
    dest = tmp_path / "etc" / "systemd" / "system" / "a.service"
    art = artifacts.Artifact("a.service", dest, artifacts.CLASS_UNIT, AUTH, AUTH, None)
    artifacts.write_live(art, b"[Unit]\n")
    assert len(calls) == 1
    argv = calls[0]
    assert argv[0] == "install"
    assert "0644" in " ".join(argv) or "644" in " ".join(argv)
    assert str(dest) in argv


def test_remove_live_script_unprivileged(tmp_path):
    calls_holder = []
    dest = tmp_path / "s.sh"
    dest.write_text("x")
    art = artifacts.Artifact("s.sh", dest, artifacts.CLASS_SCRIPT, AUTH, AUTH, None)
    artifacts.remove_live(art)
    assert not dest.exists()
    assert calls_holder == []


def test_remove_live_hook_privileged(monkeypatch, tmp_path):
    calls = _capture_priv(monkeypatch)
    dest = tmp_path / "hooks" / "a.hook"
    art = artifacts.Artifact("a.hook", dest, artifacts.CLASS_HOOK, AUTH, AUTH, None)
    artifacts.remove_live(art)
    assert any("rm" in c[0] and str(dest) in c for c in calls)


def test_unit_is_enabled_false_on_error(monkeypatch):
    def _boom(*a, **kw):
        raise OSError("no systemctl")
    from sysforge.primitives import run as run_seam
    monkeypatch.setattr(run_seam.subprocess, "run", _boom)
    assert artifacts.unit_is_enabled("a.service") is False


def _adopted(tmp_path, content=b"v1"):
    reg = _reg(tmp_path)
    src = tmp_path / "live" / "s.sh"
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_bytes(content)
    artifacts.adopt(reg, src, cls=artifacts.CLASS_SCRIPT)
    return reg, src


def test_deploy_pending_writes_and_clears_status(tmp_path):
    reg, src = _adopted(tmp_path)
    reg.content_path("s.sh").write_bytes(b"v2")
    artifacts.rehash(reg, "s.sh")

    assert artifacts.deploy(reg, "s.sh") == artifacts.STATUS_OK
    assert src.read_bytes() == b"v2"
    assert artifacts.status_of(reg, reg.load()["s.sh"]) == artifacts.STATUS_OK


def test_deploy_refuses_on_drift(tmp_path):
    reg, src = _adopted(tmp_path)
    src.write_bytes(b"hand-edited")
    with pytest.raises(artifacts.ArtifactError, match="drifted"):
        artifacts.deploy(reg, "s.sh")
    assert src.read_bytes() == b"hand-edited", "refusal must not write"


def test_deploy_force_overwrites_drift(tmp_path):
    reg, src = _adopted(tmp_path)
    src.write_bytes(b"hand-edited")
    assert artifacts.deploy(reg, "s.sh", force=True) == artifacts.STATUS_OK
    assert src.read_bytes() == b"v1"


def test_deploy_adopt_live_pulls_live_into_managed(tmp_path):
    reg, src = _adopted(tmp_path)
    src.write_bytes(b"hand-edited")
    assert artifacts.deploy(reg, "s.sh", adopt_live=True) == artifacts.STATUS_OK
    assert reg.content_path("s.sh").read_bytes() == b"hand-edited"
    assert src.read_bytes() == b"hand-edited"


def test_deploy_refuses_on_conflict(tmp_path):
    reg, src = _adopted(tmp_path)
    reg.content_path("s.sh").write_bytes(b"managed-edit")
    artifacts.rehash(reg, "s.sh")
    src.write_bytes(b"live-edit")
    with pytest.raises(artifacts.ArtifactError, match="conflict"):
        artifacts.deploy(reg, "s.sh")
    assert src.read_bytes() == b"live-edit", "refusal must not write the live file"


def test_deploy_missing_rewrites_the_file(tmp_path):
    reg, src = _adopted(tmp_path)
    src.unlink()
    assert artifacts.deploy(reg, "s.sh") == artifacts.STATUS_OK
    assert src.read_bytes() == b"v1"


def test_deploy_mutually_exclusive_force_and_adopt_live(tmp_path):
    reg, src = _adopted(tmp_path)
    with pytest.raises(artifacts.ArtifactError, match="mutually exclusive"):
        artifacts.deploy(reg, "s.sh", force=True, adopt_live=True)


def test_remove_unlinks_live_but_keeps_managed_copy(tmp_path):
    reg, src = _adopted(tmp_path)
    artifacts.remove(reg, "s.sh")
    assert not src.exists()
    assert reg.content_path("s.sh").exists(), "without --purge the copy survives"
    assert "s.sh" in reg.load(), "entry remains so it can be redeployed"


def test_remove_purge_drops_copy_and_registry_row(tmp_path):
    reg, src = _adopted(tmp_path)
    artifacts.remove(reg, "s.sh", purge=True)
    assert not src.exists()
    assert not reg.content_path("s.sh").exists()
    assert "s.sh" not in reg.load()


def test_remove_runs_pre_remove_before_unlink(tmp_path, monkeypatch):
    reg, src = _adopted(tmp_path)
    order = []
    monkeypatch.setattr(artifacts, "pre_remove", lambda a: order.append("pre"))
    real = artifacts.remove_live
    monkeypatch.setattr(
        artifacts, "remove_live",
        lambda a: (order.append("unlink"), real(a))[1],
    )
    artifacts.remove(reg, "s.sh")
    assert order == ["pre", "unlink"]


def test_remove_unknown_name_raises(tmp_path):
    with pytest.raises(artifacts.ArtifactError, match="not managed"):
        artifacts.remove(_reg(tmp_path), "nope")


# --- Whole-branch review fixes ---------------------------------------------


def test_deploy_adopt_live_refuses_on_missing_without_crashing(tmp_path):
    # A missing live file has nothing to adopt: --adopt-live must raise a
    # clean ArtifactError, not an unguarded FileNotFoundError traceback.
    reg, src = _adopted(tmp_path)
    src.unlink()
    with pytest.raises(artifacts.ArtifactError, match="absent"):
        artifacts.deploy(reg, "s.sh", adopt_live=True)


def test_deploy_adopt_live_refuses_on_pending_preserving_managed(tmp_path):
    # An undeployed managed edit (pending) must not be silently overwritten by
    # --adopt-live pulling back the older live content.
    reg, src = _adopted(tmp_path)
    reg.content_path("s.sh").write_bytes(b"managed-edit")
    artifacts.rehash(reg, "s.sh")
    assert artifacts.status_of(reg, reg.load()["s.sh"]) == artifacts.STATUS_PENDING

    with pytest.raises(artifacts.ArtifactError, match="pending"):
        artifacts.deploy(reg, "s.sh", adopt_live=True)
    assert reg.content_path("s.sh").read_bytes() == b"managed-edit", (
        "the pending managed edit must survive the refusal"
    )
    assert src.read_bytes() == b"v1", "refusal must not write the live file"


def test_remove_refuses_on_drift_without_force(tmp_path):
    reg, src = _adopted(tmp_path)
    src.write_bytes(b"hand-edited")
    with pytest.raises(artifacts.ArtifactError, match="drifted"):
        artifacts.remove(reg, "s.sh")
    assert src.read_bytes() == b"hand-edited", "refusal must not unlink the live file"
    assert "s.sh" in reg.load(), "refusal must not touch the registry"


def test_remove_force_removes_drifted(tmp_path):
    reg, src = _adopted(tmp_path)
    src.write_bytes(b"hand-edited")
    artifacts.remove(reg, "s.sh", force=True)
    assert not src.exists()


def test_remove_pending_removes_without_force(tmp_path):
    # Pending = managed edit not yet deployed; the live file still matches what
    # was deployed, so removing it loses nothing unrecoverable — no force needed.
    reg, src = _adopted(tmp_path)
    reg.content_path("s.sh").write_bytes(b"managed-edit")
    artifacts.rehash(reg, "s.sh")
    assert artifacts.status_of(reg, reg.load()["s.sh"]) == artifacts.STATUS_PENDING
    artifacts.remove(reg, "s.sh")
    assert not src.exists()
    assert "s.sh" in reg.load(), "non-purge keeps the redeployable entry"


def test_adopt_records_absolute_dest_from_relative_path(tmp_path, monkeypatch):
    reg = _reg(tmp_path)
    live = tmp_path / "live"
    live.mkdir()
    (live / "rel.sh").write_text("x")
    monkeypatch.chdir(live)

    art = artifacts.adopt(reg, Path("rel.sh"), cls=artifacts.CLASS_SCRIPT)
    assert art.dest.is_absolute(), "a relative adopt argument must be absolutized"
    assert art.dest == (live / "rel.sh").resolve()


def test_class_for_path_uses_configured_roots(tmp_path, monkeypatch):
    configured = ((str(tmp_path / "myhooks"), artifacts.CLASS_HOOK),)
    monkeypatch.setattr(artifacts, "roots_from_config", lambda: configured)
    (tmp_path / "myhooks").mkdir()
    assert artifacts.class_for_path(tmp_path / "myhooks" / "a.hook") == \
        artifacts.CLASS_HOOK


def test_default_script_root_reflects_configured_roots(tmp_path, monkeypatch):
    configured = ((str(tmp_path / "bin"), artifacts.CLASS_SCRIPT),)
    monkeypatch.setattr(artifacts, "roots_from_config", lambda: configured)
    assert artifacts.default_script_root() == tmp_path / "bin"


def test_scan_excludes_symlinks(tmp_path, monkeypatch):
    # Unowned, as any tmp path is (3.5.0-DEV4: not the host's answer).
    monkeypatch.setattr(artifacts.pacman, "owners_of",
                        lambda c: {p: None for p in c})
    root = tmp_path / "hooks"
    root.mkdir()
    (root / "real.hook").write_text("y")
    target = tmp_path / "target.hook"
    target.write_text("z")
    (root / "alias.hook").symlink_to(target)

    found = [c.path.name for c in artifacts.scan(
        [(str(root), artifacts.CLASS_HOOK)]
    )]
    assert found == ["real.hook"], "symlinked entries are enablement/alias state"


# ---------------------------------------------------------------------------
# Real-pacman integration tests (Task 14)
# ---------------------------------------------------------------------------

# Deliberately real (3.5.0-DEV4 opt-out): they pin pacman's own -Qo output
# format, asserting only what holds on any Arch host.
def pacman_required(fn):
    return pytest.mark.host_pacman(pytest.mark.skipif(
        shutil.which("pacman") is None, reason="requires a live pacman")(fn))


@pacman_required
def test_owners_of_against_real_pacman_classifies_both_directions(tmp_path):
    """Guards the real `pacman -Qo` output format: owned paths resolve to a
    package name, definitively-unowned paths map to None (not absent)."""
    from sysforge.primitives import pacman

    owned = Path("/etc/pacman.conf")
    if not owned.exists():
        pytest.skip("/etc/pacman.conf absent")
    unowned = tmp_path / "definitely-not-packaged.txt"
    unowned.write_text("x")

    result = pacman.owners_of([owned, unowned])

    assert result.get(owned), "an owned path must resolve to a package name"
    assert unowned in result, "an unowned path must be PRESENT, not absent"
    assert result[unowned] is None, "an unowned path must map to None"


@pacman_required
def test_scan_against_real_pacman_excludes_package_owned(tmp_path):
    """End-to-end discovery with no mocking of the ownership lookup."""
    root = tmp_path / "hooks"
    root.mkdir()
    (root / "mine.hook").write_text("y")

    found = [c.path.name for c in artifacts.scan(
        [(str(root), artifacts.CLASS_HOOK)]
    )]
    assert found == ["mine.hook"]
    assert all(c.owner == artifacts.OWNER_YOU for c in artifacts.scan(
        [(str(root), artifacts.CLASS_HOOK)]
    ))


# ---------------------------------------------------------------------------
# IgnoreList tests (Task 1)
# ---------------------------------------------------------------------------


def _ignore(tmp_path):
    return artifacts.IgnoreList(state_dir=tmp_path / "state")


def test_ignorelist_roundtrip(tmp_path):
    ig = _ignore(tmp_path)
    live = tmp_path / "u.sh"
    live.write_text("x")
    ig.save({live: "d" * 64})
    assert ig.load() == {live: "d" * 64}


def test_ignorelist_load_prunes_missing_file(tmp_path):
    ig = _ignore(tmp_path)
    present = tmp_path / "here.sh"
    present.write_text("x")
    gone = tmp_path / "gone.sh"
    ig.save({present: "a" * 64, gone: "b" * 64})
    # gone.sh never created — a deleted-then-recreated file must be re-offerable.
    assert ig.load() == {present: "a" * 64}


def test_ignorelist_keeps_entries_on_an_absent_filesystem(tmp_path):
    """3.5.0-B92: an unmounted path is not a deleted file; its decline survives
    a load-and-save."""
    ig = _ignore(tmp_path)
    mnt = tmp_path / "mnt" / "data"
    mnt.mkdir(parents=True)                 # the empty mount point
    at_root = mnt / "tool.sh"               # file at the filesystem's root
    deeper = mnt / "bin" / "run.sh"         # file in a directory that is gone
    ig.save({at_root: "a" * 64, deeper: "b" * 64})
    loaded = ig.load()
    ig.save(loaded)
    assert ig.load() == {at_root: "a" * 64, deeper: "b" * 64}


def test_ignorelist_corrupt_raises(tmp_path):
    ig = _ignore(tmp_path)
    ig.path.parent.mkdir(parents=True, exist_ok=True)
    ig.path.write_text("this is not [ valid toml")
    with pytest.raises(artifacts.ArtifactRegistryError, match="ignore-list"):
        ig.load()


# ---------------------------------------------------------------------------
# iter_offerable tests (Task 2)
# ---------------------------------------------------------------------------


def _cand(path, cls=artifacts.CLASS_SCRIPT, owner=artifacts.OWNER_YOU):
    return artifacts.Candidate(path=path, cls=cls, owner=owner)


def test_iter_offerable_excludes_managed_and_sysforge(tmp_path, monkeypatch):
    reg = _reg(tmp_path)
    managed = tmp_path / "managed.sh"
    managed.write_text("m")
    artifacts.adopt(reg, managed, cls=artifacts.CLASS_SCRIPT)

    free = tmp_path / "free.sh"
    free.write_text("f")
    owned = tmp_path / "sf.hook"
    owned.write_text("s")
    monkeypatch.setattr(artifacts, "scan", lambda roots=None: [
        _cand(managed),
        _cand(free),
        _cand(owned, cls=artifacts.CLASS_HOOK, owner=artifacts.OWNER_SYSFORGE),
    ])

    got = [c.path for c in artifacts.iter_offerable(reg)]
    assert got == [free]


def test_iter_offerable_drops_ignored_matching_hash(tmp_path, monkeypatch):
    reg = _reg(tmp_path)
    ig = _ignore(tmp_path)
    declined = tmp_path / "no.sh"
    declined.write_text("body")
    ig.save({declined: artifacts.hash_file(declined)})
    monkeypatch.setattr(artifacts, "scan", lambda roots=None: [_cand(declined)])

    assert artifacts.iter_offerable(reg, ig) == []


def test_iter_offerable_reoffers_when_content_changed(tmp_path, monkeypatch):
    reg = _reg(tmp_path)
    ig = _ignore(tmp_path)
    declined = tmp_path / "no.sh"
    declined.write_text("body")
    ig.save({declined: artifacts.hash_file(declined)})
    declined.write_text("body v2")  # content moved on
    monkeypatch.setattr(artifacts, "scan", lambda roots=None: [_cand(declined)])

    assert [c.path for c in artifacts.iter_offerable(reg, ig)] == [declined]


def test_iter_offerable_without_ignore_shows_declined(tmp_path, monkeypatch):
    # Parity with `list --unmanaged`: ignore=None means the ignore step is skipped.
    reg = _reg(tmp_path)
    ig = _ignore(tmp_path)
    declined = tmp_path / "no.sh"
    declined.write_text("body")
    ig.save({declined: artifacts.hash_file(declined)})
    monkeypatch.setattr(artifacts, "scan", lambda roots=None: [_cand(declined)])

    assert [c.path for c in artifacts.iter_offerable(reg)] == [declined]


def test_iter_drifted_includes_drifted_conflict_missing(tmp_path):
    reg = _reg(tmp_path)
    # Adopt + deploy so status starts ok, then mutate the live file → drifted.
    src = tmp_path / "d.sh"
    src.write_text("orig")
    art = artifacts.adopt(reg, src, cls=artifacts.CLASS_SCRIPT)
    artifacts.deploy(reg, "d.sh")           # live == deployed == auth → ok
    assert artifacts.status_of(reg, art) not in (
        artifacts.STATUS_DRIFTED, artifacts.STATUS_CONFLICT, artifacts.STATUS_MISSING
    )
    art.dest.write_text("changed-by-pacman")  # live moves → drifted
    drifted = artifacts.iter_drifted(reg)
    assert [a.name for a in drifted] == ["d.sh"]


def test_iter_drifted_excludes_ok_and_pending(tmp_path):
    reg = _reg(tmp_path)
    src = tmp_path / "p.sh"
    src.write_text("orig")
    artifacts.adopt(reg, src, cls=artifacts.CLASS_SCRIPT)
    artifacts.deploy(reg, "p.sh")            # ok
    # Edit managed copy only → pending, not drift.
    reg.content_path("p.sh").write_text("edited")
    artifacts.rehash(reg, "p.sh")
    assert artifacts.iter_drifted(reg) == []


def test_iter_drifted_missing_live_file_is_reported(tmp_path):
    reg = _reg(tmp_path)
    src = tmp_path / "m.sh"
    src.write_text("orig")
    art = artifacts.adopt(reg, src, cls=artifacts.CLASS_SCRIPT)
    artifacts.deploy(reg, "m.sh")
    art.dest.unlink()                        # pacman removed it → missing
    assert [a.name for a in artifacts.iter_drifted(reg)] == ["m.sh"]


def test_shipped_artifacts_hook_is_posttransaction_no_needstargets():
    hook = (
        Path(__file__).resolve().parents[1]
        / "etc/pacman.d/hooks/sysforge-artifacts.hook"
    )
    text = hook.read_text()
    assert "When = PostTransaction" in text
    assert "NeedsTargets" not in text          # re-scans; targets are moot
    assert "pacman-hook-helper.sh artifacts" in text


# --- 4.2.0-B20..B25, F10, F11 -----------------------------------------------


def test_a_hand_edited_managed_copy_is_pending_and_deploys(tmp_path):
    reg, src = _adopted(tmp_path)
    reg.content_path("s.sh").write_bytes(b"v2")  # no `artifact edit`, no rehash
    assert artifacts.status_of(reg, reg.load()["s.sh"]) == artifacts.STATUS_PENDING
    artifacts.deploy(reg, "s.sh")
    assert src.read_bytes() == b"v2"


@pytest.mark.parametrize("force", [False, True])
def test_deploy_refuses_when_the_managed_copy_is_gone(tmp_path, force):
    reg, src = _adopted(tmp_path)
    reg.content_path("s.sh").unlink()
    with pytest.raises(artifacts.ArtifactError, match="--adopt-live"):
        artifacts.deploy(reg, "s.sh", force=force)
    assert src.read_bytes() == b"v1"


def test_adopt_live_restores_a_lost_managed_copy(tmp_path):
    reg, _ = _adopted(tmp_path)
    reg.content_path("s.sh").unlink()
    artifacts.deploy(reg, "s.sh", adopt_live=True)
    assert reg.content_path("s.sh").read_bytes() == b"v1"
    assert artifacts.status_of(reg, reg.load()["s.sh"]) == artifacts.STATUS_OK


def test_with_both_copies_gone_only_unadopt_is_offered(tmp_path):
    reg, src = _adopted(tmp_path)
    reg.content_path("s.sh").unlink()
    src.unlink()
    for kw in ({}, {"adopt_live": True}):
        with pytest.raises(artifacts.ArtifactError, match="both gone.*unadopt"):
            artifacts.deploy(reg, "s.sh", **kw)
    artifacts.unadopt(reg, artifacts.IgnoreList(state_dir=tmp_path / "state"), "s.sh")
    assert reg.load() == {}


def test_remove_refuses_to_delete_the_only_copy_left(tmp_path):
    reg, src = _adopted(tmp_path)
    reg.content_path("s.sh").unlink()
    with pytest.raises(artifacts.ArtifactError, match="only one left"):
        artifacts.remove(reg, "s.sh")
    assert src.exists()
    artifacts.remove(reg, "s.sh", force=True)
    assert not src.exists()


def test_iter_drifted_reports_lost_but_not_removed(tmp_path):
    reg, _ = _adopted(tmp_path)
    artifacts.remove(reg, "s.sh")
    assert artifacts.iter_drifted(reg) == []
    reg.content_path("s.sh").unlink()
    assert [a.name for a in artifacts.iter_drifted(reg)] == ["s.sh"]


def test_adopt_live_does_not_write_the_live_file(tmp_path, monkeypatch):
    calls = _capture_priv(monkeypatch)
    reg = _reg(tmp_path)
    unit = tmp_path / "a.service"
    unit.write_bytes(b"v1")
    artifacts.adopt(reg, unit, cls=artifacts.CLASS_UNIT)
    unit.write_bytes(b"v2")
    artifacts.deploy(reg, "a.service", adopt_live=True)
    assert calls == [], "the live file already has the content: nothing needs sudo"
    assert reg.content_path("a.service").read_bytes() == b"v2"


def test_removing_a_unit_reloads_systemd_and_records_that_it_was_enabled(
        tmp_path, monkeypatch):
    calls = _capture_priv(monkeypatch)
    monkeypatch.setattr(artifacts, "unit_is_enabled", lambda u: True)
    monkeypatch.setattr(artifacts, "unit_was_enabled", lambda u: True)
    reg = _reg(tmp_path)
    unit = tmp_path / "a.service"
    unit.write_bytes(b"v1")
    artifacts.adopt(reg, unit, cls=artifacts.CLASS_UNIT)
    artifacts.remove(reg, "a.service")
    assert [c[:2] for c in calls] == [
        ["systemctl", "disable"], ["rm", "-f"], ["systemctl", "daemon-reload"]]
    assert reg.load()["a.service"].was_enabled is True


@pytest.mark.parametrize("stdout, expected", [
    ("enabled\n", True), ("enabled-runtime\n", True),
    ("static\n", False), ("alias\n", False), ("disabled\n", False), ("", False)])
def test_unit_was_enabled_excludes_units_nobody_enabled(monkeypatch, stdout, expected):
    from types import SimpleNamespace
    monkeypatch.setattr(artifacts.run, "capture",
                        lambda argv: SimpleNamespace(returncode=0, stdout=stdout))
    assert artifacts.unit_was_enabled("a.service") is expected


@pytest.mark.parametrize("mode", [0o700, 0o755, 0o644])
def test_a_deploy_keeps_the_files_permissions(tmp_path, mode):
    reg = _reg(tmp_path)
    src = tmp_path / "s.sh"
    src.write_bytes(b"v1")
    src.chmod(mode)
    artifacts.adopt(reg, src, cls=artifacts.CLASS_SCRIPT)
    assert reg.content_path("s.sh").stat().st_mode & 0o077 == mode & 0o044, (
        "a private script's managed copy is private too")
    reg.content_path("s.sh").write_bytes(b"v2")
    artifacts.deploy(reg, "s.sh")
    assert src.stat().st_mode & 0o777 == mode
    artifacts.remove(reg, "s.sh")
    artifacts.deploy(reg, "s.sh")
    assert src.read_bytes() == b"v2" and src.stat().st_mode & 0o777 == mode, (
        "the recorded permissions, when the file has to be created again")


def test_registry_roundtrips_mode_and_was_enabled(tmp_path):
    reg = _reg(tmp_path)
    art = artifacts.Artifact("a.sh", tmp_path / "a.sh", artifacts.CLASS_SCRIPT,
                             AUTH, None, None, mode=0o700, was_enabled=True)
    reg.save({"a.sh": art})
    assert reg.load() == {"a.sh": art}


def test_a_script_in_a_root_owned_directory_is_written_and_removed_with_sudo(
        tmp_path, monkeypatch):
    """os.access stubbed: the suite may run as root, which can write anywhere."""
    calls = _capture_priv(monkeypatch)
    monkeypatch.setattr(artifacts.os, "access", lambda p, m: False)
    dest = tmp_path / "s.sh"
    dest.write_bytes(b"v1")
    dest.chmod(0o755)
    art = artifacts.Artifact("s.sh", dest, artifacts.CLASS_SCRIPT, AUTH, AUTH, None)
    artifacts.write_live(art, b"v2")
    artifacts.remove_live(art)
    assert [c[0] for c in calls] == ["install", "rm"]
    assert calls[0][1:3] == ["-Dm", "755"]


def test_a_read_only_script_of_your_own_is_written_without_sudo(tmp_path, monkeypatch):
    calls = _capture_priv(monkeypatch)
    reg, src = _adopted(tmp_path)
    src.chmod(0o555)
    reg.content_path("s.sh").write_bytes(b"v2")
    artifacts.deploy(reg, "s.sh")
    assert src.read_bytes() == b"v2" and src.stat().st_mode & 0o777 == 0o555
    assert calls == []


def test_two_files_can_share_a_file_name(tmp_path):
    """4.2.0-F14: the second is named with its directory; the first keeps the
    name it already had."""
    reg, src = _adopted(tmp_path)
    other = tmp_path / "other" / "s.sh"
    other.parent.mkdir()
    other.write_bytes(b"other")
    assert artifacts.adopt(reg, other, cls=artifacts.CLASS_SCRIPT).name == "other/s.sh"
    assert {n: a.dest for n, a in reg.load().items()} == {"s.sh": src, "other/s.sh": other}
    assert reg.content_path("s.sh").read_bytes() == b"v1"
    with pytest.raises(artifacts.ArtifactError, match="already managed, as other/s.sh"):
        artifacts.adopt(reg, other, cls=artifacts.CLASS_SCRIPT)

    artifacts.remove(reg, "other/s.sh", purge=True)
    assert not reg.content_path("other").exists(), "an empty directory is left behind"


def test_a_name_never_needs_anothers_file_to_be_a_directory(tmp_path):
    reg = _reg(tmp_path)
    for rel in ("a/other", "a/s", "x/other/s"):
        f = tmp_path / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(rel)
        artifacts.adopt(reg, f, cls=artifacts.CLASS_SCRIPT)
    assert sorted(reg.load()) == ["other", "s", "x/other/s"]


def test_adopt_outside_the_scanned_directories_asks_for_the_class(tmp_path):
    f = tmp_path / "s.sh"
    f.write_bytes(b"x")
    with pytest.raises(artifacts.ArtifactError, match="pass --class"):
        artifacts.adopt(_reg(tmp_path), f)


@pytest.mark.parametrize("live, managed, expected", [
    (b"a\n", b"a\n", []),
    (b"a\n", b"a", ["only in line endings"]),
    (b"\xff", b"a", ["not text"]),
    (None, b"a\n", ["(absent)", "+a"]),
])
def test_diff_lines(tmp_path, live, managed, expected):
    reg, src = _adopted(tmp_path)
    src.unlink() if live is None else src.write_bytes(live)
    reg.content_path("s.sh").write_bytes(managed)
    lines = artifacts.diff(reg, "s.sh")
    assert bool(lines) == bool(expected)
    for want in expected:
        assert any(want in ln for ln in lines), lines


def test_diff_without_a_managed_copy_says_how_to_get_one(tmp_path):
    reg, _ = _adopted(tmp_path)
    reg.content_path("s.sh").unlink()
    with pytest.raises(artifacts.ArtifactError, match="--adopt-live"):
        artifacts.diff(reg, "s.sh")


def test_unadopt_leaves_the_live_file_and_is_not_offered_back(tmp_path, monkeypatch):
    reg, src = _adopted(tmp_path)
    ignore = artifacts.IgnoreList(state_dir=tmp_path / "state")
    artifacts.unadopt(reg, ignore, "s.sh")
    assert src.read_bytes() == b"v1"
    assert not reg.content_path("s.sh").exists() and reg.load() == {}
    monkeypatch.setattr(artifacts, "scan", lambda roots=None: [
        artifacts.Candidate(src, artifacts.CLASS_SCRIPT, artifacts.OWNER_YOU)])
    assert artifacts.iter_offerable(reg, ignore) == []


@pytest.mark.parametrize("live, match", [(b"other", "differs"), (None, "the only one")])
def test_unadopt_refuses_to_discard_a_managed_copy_that_differs(tmp_path, live, match):
    reg, src = _adopted(tmp_path)
    ignore = artifacts.IgnoreList(state_dir=tmp_path / "state")
    src.unlink() if live is None else src.write_bytes(live)
    with pytest.raises(artifacts.ArtifactError, match=match):
        artifacts.unadopt(reg, ignore, "s.sh")
    assert reg.content_path("s.sh").exists() and "s.sh" in reg.load()
    artifacts.unadopt(reg, ignore, "s.sh", force=True)
    assert reg.load() == {}


def test_a_failed_systemd_reload_leaves_the_registry_right(tmp_path, monkeypatch):
    """The reload fails where systemd isn't running, after the file changed."""
    def priv(argv, **kw):
        if argv[0] == "systemctl":
            raise RuntimeError("not booted with systemd")
        if argv[0] == "rm":
            Path(argv[-1]).unlink()
        else:
            Path(argv[-1]).write_bytes(Path(argv[-2]).read_bytes())
    monkeypatch.setattr(artifacts, "run_privileged", priv)
    monkeypatch.setattr(artifacts, "unit_is_enabled", lambda u: False)
    monkeypatch.setattr(artifacts, "unit_was_enabled", lambda u: False)
    reg = _reg(tmp_path)
    unit = tmp_path / "a.service"
    unit.write_bytes(b"v1")
    artifacts.adopt(reg, unit, cls=artifacts.CLASS_UNIT)
    for act, want in ((artifacts.remove, "removed"), (artifacts.deploy, "ok")):
        with pytest.raises(RuntimeError, match="not booted"):
            act(reg, "a.service")
        assert artifacts.status_of(reg, reg.load()["a.service"]) == want


# ---------------------------------------------------------------------------
# Systemd drop-ins (4.2.0-F14)
# ---------------------------------------------------------------------------

@pytest.fixture
def unit_root(tmp_path, monkeypatch):
    """A systemd root with two drop-ins of the same file name."""
    root = tmp_path / "system"
    for unit in ("bluetooth.service", "sshd.service"):
        d = root / f"{unit}.d"
        d.mkdir(parents=True)
        (d / "override.conf").write_text(f"[Service]\n# {unit}\n")
    monkeypatch.setattr(artifacts, "roots_from_config",
                        lambda config=None: ((str(root), artifacts.CLASS_UNIT),))
    monkeypatch.setattr(artifacts.pacman, "owners_of", lambda ps: {p: None for p in ps})
    return root


@pytest.mark.parametrize("path, expected", [
    ("/etc/systemd/system/a.service.d/x.conf", True),
    ("/etc/systemd/system/service.d/x.conf", True),
    ("/etc/systemd/system/getty@tty1.service.d/x.conf", True),
    ("/etc/systemd/system/a.service.d/notes.txt", False),
    ("/etc/systemd/system/a.service.wants/x.conf", False),
    ("/etc/systemd/system/a.service", False),
])
def test_is_drop_in(path, expected):
    assert artifacts.is_drop_in(path, artifacts.CLASS_UNIT) is expected
    assert artifacts.is_drop_in(path, artifacts.CLASS_SCRIPT) is False


def test_drop_ins_are_found_and_named_with_their_unit(tmp_path, unit_root):
    (unit_root / "bluetooth.service.d" / "notes.txt").write_text("no")
    (unit_root / "multi-user.target.wants").mkdir()
    (unit_root / "multi-user.target.wants" / "x.conf").write_text("no")
    found = [c.path for c in artifacts.scan()]
    assert found == [unit_root / "bluetooth.service.d/override.conf",
                     unit_root / "sshd.service.d/override.conf"]
    reg = _reg(tmp_path)
    names = [artifacts.adopt(reg, p).name for p in found]
    assert names == ["bluetooth.service.d/override.conf", "sshd.service.d/override.conf"]
    assert artifacts.iter_offerable(reg) == []


def test_removing_a_drop_in_reloads_systemd_but_leaves_the_unit_enabled(
        tmp_path, unit_root, monkeypatch):
    calls = _capture_priv(monkeypatch)
    asked = []
    monkeypatch.setattr(artifacts, "unit_is_enabled", lambda u: asked.append(u) or True)
    monkeypatch.setattr(artifacts, "unit_was_enabled", lambda u: asked.append(u) or True)
    reg = _reg(tmp_path)
    dest = unit_root / "sshd.service.d/override.conf"
    name = artifacts.adopt(reg, dest).name
    artifacts.remove(reg, name)
    assert calls == [["rm", "-f", str(dest)], ["systemctl", "daemon-reload"]]
    assert asked == [] and reg.load()[name].was_enabled is False


# ---------------------------------------------------------------------------
# The record beside the copies (4.2.0-F13)
# ---------------------------------------------------------------------------

def _reinstalled(tmp_path):
    """The registry of a new system over the same home directory."""
    return artifacts.ArtifactRegistry(state_dir=tmp_path / "state2",
                                      data_dir=_reg(tmp_path).content_dir.parent)


def test_a_reinstall_that_keeps_home_can_put_a_file_back(tmp_path):
    _, src = _adopted(tmp_path)
    src.chmod(0o700)
    reg = _reg(tmp_path)
    artifacts.unadopt(reg, artifacts.IgnoreList(state_dir=tmp_path / "state"), "s.sh")
    artifacts.adopt(reg, src, cls=artifacts.CLASS_SCRIPT)   # records mode 0700
    src.unlink()

    new = _reinstalled(tmp_path)
    art = new.load()["s.sh"]
    assert (art.dest, art.cls, art.saved) == (src, artifacts.CLASS_SCRIPT, True)
    assert artifacts.status_of(new, art) == artifacts.STATUS_SAVED
    assert artifacts.iter_drifted(new) == []
    artifacts.deploy(new, "s.sh")
    assert src.read_bytes() == b"v1" and src.stat().st_mode & 0o777 == 0o700
    art = new.load()["s.sh"]
    assert artifacts.status_of(new, art) == artifacts.STATUS_OK and not art.saved


def test_a_saved_copys_unreadable_live_file_is_not_called_absent(tmp_path, monkeypatch):
    """A deployed root-owned script need not be readable by the user. Purging
    then dropped the copy and left the live file."""
    _, src = _adopted(tmp_path)
    new = _reinstalled(tmp_path)
    real = artifacts.hash_file
    monkeypatch.setattr(artifacts, "hash_file",
                        lambda p: None if Path(p) == src else real(p))
    assert artifacts.status_of(new, new.load()["s.sh"]) == artifacts.STATUS_CONFLICT
    with pytest.raises(artifacts.ArtifactError, match="--force"):
        artifacts.remove(new, "s.sh", purge=True)
    artifacts.remove(new, "s.sh", purge=True, force=True)
    assert not src.exists() and new.load() == {}


def test_a_change_to_one_artifact_does_not_register_the_saved_ones(tmp_path):
    _, src = _adopted(tmp_path)
    src.unlink()
    new = _reinstalled(tmp_path)
    other = tmp_path / "other.sh"
    other.write_bytes(b"o")
    artifacts.adopt(new, other, cls=artifacts.CLASS_SCRIPT)
    entries = _reinstalled(tmp_path).load()
    assert artifacts.status_of(new, entries["s.sh"]) == artifacts.STATUS_SAVED
    assert entries["s.sh"].saved and not entries["other.sh"].saved


def test_a_saved_copy_is_never_overwritten_by_a_live_file(tmp_path):
    _, src = _adopted(tmp_path)
    src.write_bytes(b"new system's own")
    new = _reinstalled(tmp_path)
    assert artifacts.status_of(new, new.load()["s.sh"]) == artifacts.STATUS_CONFLICT
    with pytest.raises(artifacts.ArtifactError, match="--adopt-live"):
        artifacts.adopt(new, src, cls=artifacts.CLASS_SCRIPT)
    with pytest.raises(artifacts.ArtifactError):
        artifacts.deploy(new, "s.sh")
    assert new.content_path("s.sh").read_bytes() == b"v1"


@pytest.mark.parametrize("action", ["adopt", "deploy"])
def test_an_identical_live_file_joins_the_saved_copy(tmp_path, action):
    _, src = _adopted(tmp_path)
    new = _reinstalled(tmp_path)
    if action == "adopt":
        artifacts.adopt(new, src, cls=artifacts.CLASS_SCRIPT)
    else:
        artifacts.deploy(new, "s.sh")
    assert new.load()["s.sh"].saved is False


def test_a_copy_with_no_record_is_not_overwritten(tmp_path):
    """One left by a reinstall before the record existed."""
    reg, src = _adopted(tmp_path)
    reg.record_path.unlink()
    src.write_bytes(b"different")
    new = _reinstalled(tmp_path)
    assert new.load() == {}
    with pytest.raises(artifacts.ArtifactError, match="earlier installation"):
        artifacts.adopt(new, src, cls=artifacts.CLASS_SCRIPT)
    assert new.content_path("s.sh").read_bytes() == b"v1"


def test_ensure_record_covers_artifacts_adopted_before_it_existed(tmp_path):
    reg, _ = _adopted(tmp_path)
    before = reg.record_path.read_text()
    reg.record_path.unlink()
    reg.ensure_record()
    assert reg.record_path.read_text() == before


def test_removing_a_saved_copy_needs_purge(tmp_path):
    _, src = _adopted(tmp_path)
    src.unlink()
    new = _reinstalled(tmp_path)
    with pytest.raises(artifacts.ArtifactError, match="--purge"):
        artifacts.remove(new, "s.sh")
    artifacts.remove(new, "s.sh", purge=True)
    assert new.load() == {} and not new.content_path("s.sh").exists()


@pytest.mark.parametrize("name, row", [
    ("../../etc/x", 'dest = "/etc/x"\nclass = "script"'),
    ("s.sh", 'dest = "relative"\nclass = "script"'),
    ("s.sh", 'dest = "/etc/x"\nclass = "nonsense"'),
    ("gone", 'dest = "/etc/x"\nclass = "script"'),
])
def test_an_unusable_record_row_is_ignored(tmp_path, name, row):
    reg, _ = _adopted(tmp_path)
    reg.record_path.write_text(f'["{name}"]\n{row}\n')
    assert _reinstalled(tmp_path).load() == {}


def test_a_corrupt_record_is_not_overwritten(tmp_path):
    reg, src = _adopted(tmp_path)
    reg.record_path.write_text("[broken")
    with pytest.raises(artifacts.ArtifactRegistryError, match="could not be read"):
        reg.load()
    reg.ensure_record()
    assert reg.record_path.read_text() == "[broken"

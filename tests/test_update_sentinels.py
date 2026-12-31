"""
test_update_sentinels.py — pacman-hook sentinel consumption in cmd_update.

The libalpm hooks shipped under /usr/share/libalpm/hooks/ drop files at
/var/lib/sysforge/sentinels/{kernel,toolchain,buildstate} on relevant
package transactions. The first call to cmd_update reads them, surfaces
the kernel/toolchain reminders, and unlinks every sentinel.
"""
import os
import sys
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from sysforge.update import command as up
from sysforge.update.command import _consume_pacman_hook_sentinels
from sysforge.update.command import _consume_artifact_sentinel


def _stub_logger():
    """Replace update._log with a MagicMock for the duration of the test.

    The real Logger uses __slots__, so per-attribute patching fails.
    Replace the whole logger instead.
    """
    return patch("sysforge.update.command._log", MagicMock())


def test_no_sentinel_dir_is_silent(tmp_path):
    """Older installs that predate the libalpm hooks have no sentinels dir;
    the consumer must skip silently rather than fatal."""
    missing = tmp_path / "missing"
    with patch("sysforge.update.command._SENTINEL_DIR", missing), _stub_logger() as mock_log:
        _consume_pacman_hook_sentinels()
    mock_log.warn.assert_not_called()


def test_kernel_sentinel_warns_and_unlinks(tmp_path):
    sentinels = tmp_path / "sentinels"
    sentinels.mkdir()
    kernel = sentinels / "kernel"
    kernel.write_text("2026-05-07T18:00:00Z\nlinux\n")

    with patch("sysforge.update.command._SENTINEL_DIR", sentinels), _stub_logger() as mock_log:
        _consume_pacman_hook_sentinels()

    assert not kernel.exists()
    assert mock_log.warn.call_count == 1
    assert "Kernel" in mock_log.warn.call_args[0][0]


def test_toolchain_sentinel_warns_and_unlinks(tmp_path):
    sentinels = tmp_path / "sentinels"
    sentinels.mkdir()
    toolchain = sentinels / "toolchain"
    toolchain.write_text("2026-05-07T18:00:00Z\nllvm\n")

    with patch("sysforge.update.command._SENTINEL_DIR", sentinels), _stub_logger() as mock_log:
        _consume_pacman_hook_sentinels()

    assert not toolchain.exists()
    assert mock_log.warn.call_count == 1
    assert "Toolchain" in mock_log.warn.call_args[0][0]


def test_buildstate_sentinel_unlinked_silently(tmp_path):
    """The buildstate sentinel exists only to nudge the build_state.toml
    resync that already runs; consuming it must not produce user-facing
    output."""
    sentinels = tmp_path / "sentinels"
    sentinels.mkdir()
    buildstate = sentinels / "buildstate"
    buildstate.write_text("2026-05-07T18:00:00Z\n")

    with patch("sysforge.update.command._SENTINEL_DIR", sentinels), _stub_logger() as mock_log:
        _consume_pacman_hook_sentinels()

    assert not buildstate.exists()
    mock_log.warn.assert_not_called()


def test_all_sentinels_consumed_in_one_pass(tmp_path):
    sentinels = tmp_path / "sentinels"
    sentinels.mkdir()
    for name in ("kernel", "toolchain", "buildstate"):
        (sentinels / name).write_text("ts\n")

    with patch("sysforge.update.command._SENTINEL_DIR", sentinels), _stub_logger() as mock_log:
        _consume_pacman_hook_sentinels()

    for name in ("kernel", "toolchain", "buildstate"):
        assert not (sentinels / name).exists()
    # kernel + toolchain produce warns; buildstate is silent
    assert mock_log.warn.call_count == 2


def test_silent_consume_unlinks_without_warning(tmp_path):
    """Phase 5 / Phase 6.5 of cmd_update issue their own pacman transactions,
    which can drop fresh kernel/toolchain sentinels right before cmd_update
    returns. The end-of-update silent consume must unlink those without
    re-emitting warnings the Phase 5/6.5 output already covers."""
    sentinels = tmp_path / "sentinels"
    sentinels.mkdir()
    for name in ("kernel", "toolchain", "buildstate"):
        (sentinels / name).write_text("ts\n")

    with patch("sysforge.update.command._SENTINEL_DIR", sentinels), _stub_logger() as mock_log:
        _consume_pacman_hook_sentinels(silent=True)

    for name in ("kernel", "toolchain", "buildstate"):
        assert not (sentinels / name).exists()
    mock_log.warn.assert_not_called()


def test_silent_default_is_false(tmp_path):
    """Guard against accidentally inverting the default: the bare call form
    used at the start of cmd_update must keep producing warnings."""
    sentinels = tmp_path / "sentinels"
    sentinels.mkdir()
    (sentinels / "toolchain").write_text("ts\n")

    with patch("sysforge.update.command._SENTINEL_DIR", sentinels), _stub_logger() as mock_log:
        _consume_pacman_hook_sentinels()

    assert mock_log.warn.call_count == 1


# ---------------------------------------------------------------------------
# B1 — external-install reconcile must not demote packages absent from repos
# ---------------------------------------------------------------------------

def test_reconcile_skips_packages_absent_from_sync_repos(tmp_path):
    """B1: a source-built ``-git`` package sysforge installs via its own
    ``pacman -U`` lands in the buildstate sentinel; when the self-install
    sentinel is missing/incomplete it looks 'external'. Such a package has no
    repo counterpart, so it could not have been 'reinstalled from the repo' —
    the demotion must skip anything ``get_pacman_sync_version`` reports as not
    in a sync database."""
    sentinels = tmp_path / "sentinels"
    sentinels.mkdir()
    (sentinels / "buildstate").write_text(
        "2026-07-11T10:00:00Z\ncosmic-comp-git\nmesa\n\n")
    # No self-install file at all — the perms asymmetry on the real system.
    bs = MagicMock()
    bs.reconcile_external_installs.return_value = ["mesa"]

    def fake_sync_version(name):
        return "24.1-1" if name == "mesa" else None  # -git pkg not in repos

    with patch("sysforge.update.command._SENTINEL_DIR", sentinels), \
         patch("sysforge.primitives.pacman.get_pacman_sync_version",
               side_effect=fake_sync_version), _stub_logger():
        up._reconcile_external_demotions(bs)

    # Only the genuine repo package is offered to the build-state demotion.
    called = bs.reconcile_external_installs.call_args[0][0]
    assert called == {"mesa"}


# ---------------------------------------------------------------------------
# B2 — sysforge's own kernel/toolchain sentinel drops must be swallowed on
#      every exit path, not only the normal end-of-run.
# ---------------------------------------------------------------------------

def test_reminder_sentinels_swallowed_on_body_exception(tmp_path):
    """B2: if the update body raises after Phase 6.5 has dropped kernel/toolchain
    sentinels (sysforge's own ``pacman -Syu``), the finally must still swallow
    them so the next run doesn't surface sysforge's own change as an external
    'changed since last run' reminder."""
    sentinels = tmp_path / "sentinels"
    sentinels.mkdir()

    def boom(args):
        # Simulate Phase 6.5 dropping sysforge's own sentinels mid-run, then an
        # early failure before the normal end-of-run swallow.
        (sentinels / "kernel").write_text("ts\nlinux\n")
        (sentinels / "toolchain").write_text("ts\nllvm\n")
        raise RuntimeError("interrupted after Phase 6.5")

    with patch("sysforge.update.command._SENTINEL_DIR", sentinels), \
         patch("sysforge.update.command._cmd_update_body", side_effect=boom), \
         patch("sysforge.update.command._suppress_pagers_in_env"), _stub_logger():
        with pytest.raises(RuntimeError):
            up.cmd_update(MagicMock(interactive=False))

    assert not (sentinels / "kernel").exists()
    assert not (sentinels / "toolchain").exists()


# ---------------------------------------------------------------------------
# F4 — artifact-drift sentinel consumption
# ---------------------------------------------------------------------------

def _artifacts_sentinel(tmp_path):
    sentinels = tmp_path / "sentinels"
    sentinels.mkdir()
    (sentinels / "artifacts").write_text("2026-07-21T00:00:00Z\n")
    return sentinels


def test_artifact_sentinel_absent_is_noop(tmp_path):
    with patch("sysforge.update.command._SENTINEL_DIR", tmp_path / "none"), \
         _stub_logger() as mock_log:
        _consume_artifact_sentinel()
    mock_log.warn.assert_not_called()


def test_artifact_sentinel_clean_is_silent_and_unlinks(tmp_path):
    sentinels = _artifacts_sentinel(tmp_path)
    with patch("sysforge.update.command._SENTINEL_DIR", sentinels), \
         patch("sysforge.primitives.artifacts.iter_drifted", return_value=[]), \
         patch("sysforge.primitives.artifacts.iter_offerable", return_value=[]), \
         patch("sysforge.primitives.artifacts.ArtifactRegistry"), \
         patch("sysforge.primitives.artifacts.IgnoreList"), \
         _stub_logger() as mock_log:
        _consume_artifact_sentinel()
    mock_log.warn.assert_not_called()
    assert not (sentinels / "artifacts").exists()


def test_artifact_sentinel_drift_warns_with_counts(tmp_path):
    sentinels = _artifacts_sentinel(tmp_path)
    with patch("sysforge.update.command._SENTINEL_DIR", sentinels), \
         patch("sysforge.primitives.artifacts.iter_drifted",
               return_value=[object(), object()]), \
         patch("sysforge.primitives.artifacts.iter_offerable",
               return_value=[object()]), \
         patch("sysforge.primitives.artifacts.ArtifactRegistry"), \
         patch("sysforge.primitives.artifacts.IgnoreList"), \
         _stub_logger() as mock_log:
        _consume_artifact_sentinel()
    mock_log.warn.assert_called_once()
    msg = mock_log.warn.call_args[0][0]
    assert "2 managed artifact" in msg
    assert "1 new adoptable candidate" in msg
    # Each part names the command that shows it (4.2.0-B21): `review` offers
    # new files only, so it had nothing to say about a drifted one.
    drift, new = msg.split("; ")
    assert "sysforge artifact list" in drift and "review" not in drift
    assert "sysforge artifact review" in new
    assert not (sentinels / "artifacts").exists()


def test_artifact_sentinel_only_candidates_omits_drift_clause(tmp_path):
    sentinels = _artifacts_sentinel(tmp_path)
    with patch("sysforge.update.command._SENTINEL_DIR", sentinels), \
         patch("sysforge.primitives.artifacts.iter_drifted", return_value=[]), \
         patch("sysforge.primitives.artifacts.iter_offerable",
               return_value=[object()]), \
         patch("sysforge.primitives.artifacts.ArtifactRegistry"), \
         patch("sysforge.primitives.artifacts.IgnoreList"), \
         _stub_logger() as mock_log:
        _consume_artifact_sentinel()
    msg = mock_log.warn.call_args[0][0]
    assert "managed artifact" not in msg
    assert "1 new adoptable candidate" in msg


def test_artifact_sentinel_silent_flag_unlinks_without_warn(tmp_path):
    sentinels = _artifacts_sentinel(tmp_path)
    with patch("sysforge.update.command._SENTINEL_DIR", sentinels), _stub_logger() as mock_log:
        _consume_artifact_sentinel(silent=True)
    mock_log.warn.assert_not_called()
    assert not (sentinels / "artifacts").exists()


def test_artifact_sentinel_corrupt_registry_swallowed(tmp_path):
    sentinels = _artifacts_sentinel(tmp_path)
    from sysforge.primitives import artifacts as _a
    with patch("sysforge.update.command._SENTINEL_DIR", sentinels), \
         patch("sysforge.primitives.artifacts.ArtifactRegistry",
               side_effect=_a.ArtifactError("corrupt")), \
         _stub_logger() as mock_log:
        _consume_artifact_sentinel()
    mock_log.warn.assert_not_called()
    assert not (sentinels / "artifacts").exists()


def test_kernel_sentinel_prunes_managed_boot_entries(tmp_path):
    from sysforge.pipeline.stages.kernel import config as kconfig
    from sysforge.pipeline.stages.kernel import install as kinstall
    sentinels = tmp_path / "sentinels"
    sentinels.mkdir()
    (sentinels / "kernel").touch()
    calls = []
    with patch("sysforge.update.command._SENTINEL_DIR", sentinels), _stub_logger(), \
         patch.object(kconfig, "load", lambda: kconfig.KernelConfig.from_toml({"enabled": True})), \
         patch.object(kinstall, "prune_boot_entries", lambda **kw: calls.append(kw)):
        up._consume_pacman_hook_sentinels(reminders_only=True)
    assert calls == [{"manage": True, "dry_run": False}]
    assert not (sentinels / "kernel").exists()


def test_no_kernel_sentinel_no_prune(tmp_path):
    from sysforge.pipeline.stages.kernel import install as kinstall
    sentinels = tmp_path / "sentinels"
    sentinels.mkdir()
    calls = []
    with patch("sysforge.update.command._SENTINEL_DIR", sentinels), _stub_logger(), \
         patch.object(kinstall, "prune_boot_entries", lambda **kw: calls.append(kw)):
        up._consume_pacman_hook_sentinels(reminders_only=True)
    assert calls == []


def _kernel_sentinel_dir(tmp_path):
    sentinels = tmp_path / "sentinels"
    sentinels.mkdir()
    (sentinels / "kernel").touch()
    return sentinels


def test_kernel_sentinel_prune_failure_still_unlinks(tmp_path):
    from sysforge.pipeline.stages.kernel import config as kconfig
    from sysforge.pipeline.stages.kernel import install as kinstall
    sentinels = _kernel_sentinel_dir(tmp_path)

    def boom(**kw):
        raise RuntimeError("[KERNEL] boot entry x: rm failed")

    with patch("sysforge.update.command._SENTINEL_DIR", sentinels), _stub_logger(), \
         patch.object(kconfig, "load", lambda: kconfig.KernelConfig.from_toml({"enabled": True})), \
         patch.object(kinstall, "prune_boot_entries", boom):
        up._consume_pacman_hook_sentinels(reminders_only=True)
    assert not (sentinels / "kernel").exists()


def test_kernel_sentinel_prunes_when_silent(tmp_path):
    from sysforge.pipeline.stages.kernel import config as kconfig
    from sysforge.pipeline.stages.kernel import install as kinstall
    sentinels = _kernel_sentinel_dir(tmp_path)
    calls = []
    with patch("sysforge.update.command._SENTINEL_DIR", sentinels), _stub_logger(), \
         patch.object(kconfig, "load", lambda: kconfig.KernelConfig.from_toml({"enabled": True})), \
         patch.object(kinstall, "prune_boot_entries", lambda **kw: calls.append(kw)):
        up._consume_pacman_hook_sentinels(silent=True, reminders_only=True)
    assert len(calls) == 1


def test_kernel_sentinel_no_prune_when_disabled_but_still_unlinks(tmp_path):
    from sysforge.pipeline.stages.kernel import config as kconfig
    from sysforge.pipeline.stages.kernel import install as kinstall
    sentinels = _kernel_sentinel_dir(tmp_path)
    calls = []
    with patch("sysforge.update.command._SENTINEL_DIR", sentinels), _stub_logger() as mock_log, \
         patch.object(kconfig, "load", lambda: kconfig.KernelConfig.from_toml({"enabled": True})), \
         patch.object(kinstall, "prune_boot_entries", lambda **kw: calls.append(kw)):
        up._consume_pacman_hook_sentinels(reminders_only=True, prune_boot_entries=False)
    assert calls == []
    mock_log.warn.assert_called_once()  # reminder behaviour unchanged
    assert not (sentinels / "kernel").exists()


@pytest.mark.parametrize("flag,expect_prune", [
    ("dry_run", False), ("explain_drift", False), ("versions", False), (None, True),
])
def test_cmd_update_prunes_only_on_mutating_runs(tmp_path, flag, expect_prune):
    """cmd_update threads prune_boot_entries=False for --dry-run and read-only reports."""
    seen = []
    args = MagicMock(interactive=False, dry_run=False, explain_drift=False, versions=False)
    if flag:
        setattr(args, flag, True)
    with patch.object(up, "_consume_pacman_hook_sentinels",
                      lambda *a, **k: seen.append(k.get("prune_boot_entries", True))), \
         patch("sysforge.update.command._consume_artifact_sentinel"), \
         patch("sysforge.update.command._cmd_update_body", return_value=0), \
         patch("sysforge.update.command._suppress_pagers_in_env"), _stub_logger():
        up.cmd_update(args)
    assert seen and all(v is expect_prune for v in seen)

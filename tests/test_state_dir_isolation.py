"""
test_state_dir_isolation.py — no test may write to the developer's live state dir.

`SYSFORGE_STATE_DIR` is exported by the developer's shell (`~/sf-state` on this
workstation), so a test that reaches `BuildState` without opting into the
`state_dir` fixture writes to the real `build_state.toml`. That is not
hypothetical: `test_run_profile_override_kernel_derives_kernel_build` patches
`_run_build`, but `makepkg_wrapper.run` still falls through to
`_record_build_state`, which stamped a `linux-unruled` entry (pkgbuild_dir under
`/tmp/pytest-of-*`, `owner_stage = "kernel"`) into a live state file — where it
read as a real drifted kernel package and was exempt from demotion.

The `_isolate_state_dir` autouse fixture in conftest closes it. These tests pin
the guarantee itself, so removing the fixture fails here rather than silently
resuming writes to someone's home.
"""
import os
from pathlib import Path

from sysforge.pipeline.state import resolve_state_dir


def test_state_dir_env_is_isolated_without_opting_in():
    """No fixture requested — the env var must still point somewhere throwaway."""
    resolved = Path(os.environ["SYSFORGE_STATE_DIR"])
    assert not resolved.is_relative_to(Path.home()), (
        f"SYSFORGE_STATE_DIR={resolved} is inside the developer's home; "
        "the _isolate_state_dir autouse fixture is missing or broken"
    )


def test_resolved_state_dir_is_isolated_without_opting_in():
    """The resolver — what production code actually calls — sees the same tree."""
    resolved, _ = resolve_state_dir(None)
    assert not Path(resolved).is_relative_to(Path.home())


def test_explicit_state_dir_fixture_still_wins(state_dir):
    """The opt-in fixture overrides the autouse default and returns its Path."""
    assert Path(os.environ["SYSFORGE_STATE_DIR"]) == state_dir
    resolved, _ = resolve_state_dir(None)
    assert Path(resolved) == state_dir


def test_recording_a_build_cannot_touch_the_live_state_file(tmp_path):
    """The exact shape that leaked: run() with _run_build patched still records."""
    from unittest.mock import patch

    from sysforge.build import makepkg_wrapper as mw
    from sysforge.primitives.build_state import BuildState
    from sysforge.build.makepkg_wrapper import BuildOptions

    pkgbuild = tmp_path / "PKGBUILD"
    pkgbuild.write_text("pkgname=linux-isolation-probe\npkgver=1\npkgrel=1\n")

    with patch.object(mw, "_run_build", side_effect=lambda *a, **k: None):
        mw.run(pkgbuild, options=BuildOptions(
            update=False, pkg_log=False, profile_override="kernel"))

    live = Path.home() / "sf-state"
    if (live / "build_state.toml").exists():
        assert BuildState(live).get("linux-isolation-probe") is None


def test_profile_stores_are_isolated_without_opting_in():
    """3.3.0-B7: a test must never read or delete the machine's own profiles,
    those of the removed toolchain PGO build included."""
    from sysforge.primitives import profile_store

    for resolved in (profile_store.resolve_profile_store_root(None),
                     profile_store.resolve_method_store(None, "instr-pgo")):
        assert not resolved.is_relative_to("/var/cache"), (
            f"{resolved} is a live system store; the autouse profile-store "
            "isolation fixture is missing or broken")


# 3.3.0-DEV1: the source-sync scheduler is a per-process singleton whose
# request() caches results by pkgbase alone, so the first test to sync `llvm`
# decided every later test's `llvm` result regardless of directory. The pair
# below runs in file order: the first leaves a cached result behind, the
# second must start without it.

def test_scheduler_isolation_probe_leaves_a_cached_result(tmp_path):
    from sysforge.primitives import source_sync

    sched = source_sync.get_scheduler(state_dir=tmp_path)
    sched._results["isolation-probe"] = source_sync.SyncResult(
        pkgbase="isolation-probe", status=source_sync.STATUS_FAILED,
        error="leaked from the previous test",
    )


def test_scheduler_starts_clean_without_opting_in():
    from sysforge.primitives import source_sync

    assert source_sync._scheduler is None, (
        "a source-sync scheduler (and its per-pkgbase result cache) survived "
        "from an earlier test; the autouse scheduler-reset fixture is missing")

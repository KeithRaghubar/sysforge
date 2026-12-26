"""
test_stage_packages.py — unit tests for the packages stage.

Mocks out makepkg_wrapper.run() and subprocess (pacman) so nothing real
is installed. Uses a temp packages.toml and temp state dir.
"""
from pathlib import Path
from unittest.mock import patch, MagicMock

import pytest

from sysforge.pipeline.stages.packages import (
    PackagesStage,
    _enable_display_managers,
    _load_packages,
    _resolve_pkgbuild,
)
from sysforge.primitives.config import ConfigError
from sysforge.pipeline.state import PipelineState
from sysforge.pipeline.stages.base import RunOptions


@pytest.fixture(autouse=True)
def seam_installs(monkeypatch):
    """3.4.0-F1: the stage installs deps and built packages through the
    privilege seam itself. Record those steps instead of escalating."""
    from sysforge import build_core
    from sysforge.pipeline.stages import packages as _pkgs
    calls = {"deps": [], "installed": []}
    monkeypatch.setattr(build_core, "install_missing_repo_deps",
                        lambda paths, **k: calls["deps"].append((list(paths), k)))
    monkeypatch.setattr(_pkgs, "install_built_packages",
                        lambda d, **k: calls["installed"].append(Path(d)))
    return calls


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

PACKAGES_TOML = """
[build]
pkgbuild_src_dir = "{pkgbuild_src_dir}"

[[package]]
name = "llvm"
source = "aur"

[[package]]
name = "htop"
source = "repo"

[[package]]
name = "mesa-git"
source = "aur"
"""

def make_packages_toml(tmp_path, pkgbuild_src_dir=None):
    if pkgbuild_src_dir is None:
        pkgbuild_src_dir = tmp_path / "builds"
    p = tmp_path / "packages.toml"
    p.write_text(PACKAGES_TOML.format(pkgbuild_src_dir=pkgbuild_src_dir))
    return p

def make_pkgbuild(pkgbuild_src_dir, name):
    """Create a minimal PKGBUILD for a package."""
    d = pkgbuild_src_dir / name
    d.mkdir(parents=True, exist_ok=True)
    pb = d / "PKGBUILD"
    pb.write_text(f"pkgname={name}\npkgver=1.0\npkgrel=1\n")
    return pb

def make_options(**kwargs):
    defaults = dict(resume=False, start_from=None, retry_failed=False,
                    dry_run=False, state_dir=None)
    defaults.update(kwargs)
    return RunOptions(**defaults)


# ---------------------------------------------------------------------------
# _resolve_pkgbuild
# ---------------------------------------------------------------------------

def test_resolve_pkgbuild_finds_local(tmp_path):
    pb = make_pkgbuild(tmp_path, "htop")
    result = _resolve_pkgbuild("htop", {"pkgbuild_src_dir": str(tmp_path)}, {})
    assert result == pb.resolve()


def test_resolve_pkgbuild_aur_clone(tmp_path):
    """When not found locally, _resolve_pkgbuild triggers AUR clone via the scheduler."""
    from sysforge.primitives.source_sync import reset_scheduler
    reset_scheduler()

    def fake_clone(name, dest, **kw):
        dest.mkdir()
        (dest / "PKGBUILD").write_text("pkgname=mesa-git\n")

    try:
        with patch("sysforge.primitives.aur.is_repo_package", return_value=False), \
             patch("sysforge.primitives.aur.aur_info", return_value={"mesa-git": {}}), \
             patch("sysforge.primitives.source_sync.aur_clone", side_effect=fake_clone):
            result = _resolve_pkgbuild("mesa-git", {"pkgbuild_src_dir": str(tmp_path)}, {})
    finally:
        reset_scheduler()

    assert result == (tmp_path / "mesa-git" / "PKGBUILD").resolve()


def test_resolve_pkgbuild_not_found_raises(tmp_path):
    with patch("sysforge.primitives.aur.is_repo_package", return_value=False), \
         patch("sysforge.primitives.aur.aur_info", return_value={}):
        with pytest.raises(RuntimeError, match="PKGBUILD not found"):
            _resolve_pkgbuild("nonexistent", {"pkgbuild_src_dir": str(tmp_path)}, {})


def test_resolve_pkgbuild_falls_back_to_config_paths(tmp_path):
    """Falls back to flag_profiles [paths] pkgbuild_src_dir if build_cfg has none."""
    pb = make_pkgbuild(tmp_path, "htop")
    result = _resolve_pkgbuild("htop", {}, {"paths": {"pkgbuild_src_dir": str(tmp_path)}})
    assert result == pb.resolve()


# ---------------------------------------------------------------------------
# _load_packages
# ---------------------------------------------------------------------------

def test_load_packages_reads_toml(tmp_path):
    pb_dir = tmp_path / "builds"
    p = make_packages_toml(tmp_path, pb_dir)
    build_cfg, packages = _load_packages({"packages_file": str(p)})
    assert len(packages) == 3
    assert packages[0]["name"] == "llvm"

def test_load_packages_missing_raises(tmp_path):
    with pytest.raises(RuntimeError, match="packages.toml not found"):
        _load_packages({"packages_file": str(tmp_path / "nonexistent.toml")})


# ---------------------------------------------------------------------------
# F36 golden guard: at the shipped default verbosity (0), the packages stage
# emits no progress narration on stderr — the "Loaded N package(s)" line is
# INFO (-vv), not always-printed UI. This locks the re-levelling and guards
# against a future change re-leaking narration back into log.ui().
# ---------------------------------------------------------------------------

def test_load_packages_narration_suppressed_at_default_verbosity(tmp_path, quiet_at_default):
    p = make_packages_toml(tmp_path, tmp_path / "builds")
    err_v0, err_v2 = quiet_at_default(lambda: _load_packages({"packages_file": str(p)}))

    # Default output carries no narration; -vv surfaces it as an INFO line.
    assert "Loaded" not in err_v0
    assert "[SYSFORGE][INFO][PACKAGES] Loaded 3 package(s)" in err_v2


# ---------------------------------------------------------------------------
# PackagesStage.run() — happy path
# ---------------------------------------------------------------------------

def test_packages_stage_builds_all(tmp_path):
    builds_dir = tmp_path / "builds"
    for name in ("llvm", "mesa-git"):
        make_pkgbuild(builds_dir, name)
    pkg_file = make_packages_toml(tmp_path, builds_dir)

    state = PipelineState(tmp_path / "state")
    config = {"packages_file": str(pkg_file)}
    options = make_options(state_dir=tmp_path / "state")

    with patch("sysforge.pipeline.stages.packages.makepkg_run"), \
         patch("sysforge.pipeline.stages.packages.subprocess.run") as mock_pacman:
        mock_pacman.return_value = MagicMock(returncode=0)
        PackagesStage().run(config, state, options)

    p = state.get_package_progress()
    assert set(p["built"]) == {"llvm", "htop", "mesa-git"}
    assert p["failed"] == []

def test_packages_stage_checkpoints_after_each(tmp_path):
    builds_dir = tmp_path / "builds"
    make_pkgbuild(builds_dir, "llvm")
    make_pkgbuild(builds_dir, "mesa-git")
    pkg_file = make_packages_toml(tmp_path, builds_dir)

    state = PipelineState(tmp_path / "state")
    config = {"packages_file": str(pkg_file)}

    built_order = []

    def fake_run(path, **kwargs):
        name = Path(path).parent.name
        built_order.append(name)

    with patch("sysforge.pipeline.stages.packages.makepkg_run", side_effect=fake_run), \
         patch("sysforge.pipeline.stages.packages.subprocess.run") as mock_pacman:
        mock_pacman.return_value = MagicMock(returncode=0)
        PackagesStage().run(config, state, make_options())

    # llvm before mesa-git (manifest order)
    assert built_order.index("llvm") < built_order.index("mesa-git")


def test_packages_stage_invokes_pre_build_snapshot(tmp_path):
    """F21: PackagesStage.run wires the pre-build snapshot seam."""
    builds_dir = tmp_path / "builds"
    for name in ("llvm", "mesa-git"):
        make_pkgbuild(builds_dir, name)
    pkg_file = make_packages_toml(tmp_path, builds_dir)

    state = PipelineState(tmp_path / "state")
    config = {"packages_file": str(pkg_file)}
    options = make_options(state_dir=tmp_path / "state")

    with patch("sysforge.pipeline.stages.packages.makepkg_run"), \
         patch("sysforge.pipeline.stages.packages.subprocess.run") as mock_pacman, \
         patch("sysforge.primitives.snapshot.ensure_pre_build_snapshot") as mock_snap:
        mock_pacman.return_value = MagicMock(returncode=0)
        PackagesStage().run(config, state, options)

    mock_snap.assert_called_once_with(config, dry_run=options.dry_run)


# ---------------------------------------------------------------------------
# PackagesStage.run() — failure handling
# ---------------------------------------------------------------------------

def test_packages_stage_continues_after_failure(tmp_path):
    builds_dir = tmp_path / "builds"
    make_pkgbuild(builds_dir, "llvm")
    make_pkgbuild(builds_dir, "mesa-git")
    pkg_file = make_packages_toml(tmp_path, builds_dir)

    state = PipelineState(tmp_path / "state")

    def fail_llvm(path, **kwargs):
        if "llvm" in str(path):
            raise RuntimeError("llvm build failed")

    with patch("sysforge.pipeline.stages.packages.makepkg_run", side_effect=fail_llvm), \
         patch("sysforge.pipeline.stages.packages.subprocess.run") as mock_pacman:
        mock_pacman.return_value = MagicMock(returncode=0)
        with pytest.raises(RuntimeError, match=r"\[PACKAGES\] stage finished with failures"):
            PackagesStage().run(config={"packages_file": str(pkg_file)},
                                state=state, options=make_options())

    p = state.get_package_progress()
    assert "llvm" in p["failed"]
    assert "htop" in p["built"]   # continued after llvm failed
    assert "mesa-git" in p["built"]

def test_packages_stage_progress_verb_matches_action(tmp_path):
    """Progress label must say 'installing' for pacman repo pkgs and 'building'
    for source-built pkgs — not a blanket 'building' for everything."""
    builds_dir = tmp_path / "builds"
    for name in ("llvm", "mesa-git"):
        make_pkgbuild(builds_dir, name)
    pkg_file = make_packages_toml(tmp_path, builds_dir)

    state = PipelineState(tmp_path / "state")
    labels = []

    def capture(tag, msg):
        # Under pytest stderr is not a TTY, so the bar runs in plain mode and
        # every tick reaches log.ui() as one "[PROGRESS] [i/n] …" line.
        if tag == "[PROGRESS]":
            labels.append(msg)

    with patch("sysforge.pipeline.stages.packages.makepkg_run"), \
         patch("sysforge.pipeline.stages.packages.subprocess.run") as mock_pacman, \
         patch("sysforge.log.ui", side_effect=capture):
        mock_pacman.return_value = MagicMock(returncode=0)
        PackagesStage().run({"packages_file": str(pkg_file)}, state, make_options())

    joined = "\n".join(labels)
    # htop is source="repo" (pacman install), llvm/mesa-git are source builds
    assert any("installing" in lbl and "htop" in lbl for lbl in labels), joined
    assert any("building" in lbl and "llvm" in lbl for lbl in labels), joined
    # A pacman-installed package must never be narrated as "building"
    assert not any("building" in lbl and "htop" in lbl for lbl in labels), joined


def test_packages_stage_records_error_message(tmp_path):
    builds_dir = tmp_path / "builds"
    make_pkgbuild(builds_dir, "llvm")
    make_pkgbuild(builds_dir, "mesa-git")
    pkg_file = make_packages_toml(tmp_path, builds_dir)

    state = PipelineState(tmp_path / "state")

    with patch("sysforge.pipeline.stages.packages.makepkg_run",
               side_effect=RuntimeError("specific error message")), \
         patch("sysforge.pipeline.stages.packages.subprocess.run") as m:
        m.return_value = MagicMock(returncode=0)
        with pytest.raises(RuntimeError):
            PackagesStage().run({"packages_file": str(pkg_file)}, state, make_options())

    errors = state.get_package_errors()
    assert "specific error message" in errors.get("llvm", "")


# ---------------------------------------------------------------------------
# PackagesStage.run() — resume / skip
# ---------------------------------------------------------------------------

def test_packages_stage_skips_already_built(tmp_path):
    builds_dir = tmp_path / "builds"
    make_pkgbuild(builds_dir, "llvm")
    make_pkgbuild(builds_dir, "mesa-git")
    pkg_file = make_packages_toml(tmp_path, builds_dir)

    state = PipelineState(tmp_path / "state")
    state.init_package_list(["llvm", "htop", "mesa-git"])
    state.mark_package_built("llvm")  # already built
    state.save()

    called = []
    def track_run(path, **kwargs):
        called.append(Path(path).parent.name)

    with patch("sysforge.pipeline.stages.packages.makepkg_run", side_effect=track_run), \
         patch("sysforge.pipeline.stages.packages.subprocess.run") as m:
        m.return_value = MagicMock(returncode=0)
        PackagesStage().run({"packages_file": str(pkg_file)}, state, make_options())

    assert "llvm" not in called   # was already built
    assert "mesa-git" in called

def test_packages_stage_aur_auto_clone(tmp_path):
    """AUR package missing locally is cloned then built."""
    from sysforge.primitives.source_sync import reset_scheduler
    reset_scheduler()

    builds_dir = tmp_path / "builds"
    # Only create the repo PKGBUILD; llvm and mesa-git are missing (should be cloned)
    pkg_file = make_packages_toml(tmp_path, builds_dir)

    state = PipelineState(tmp_path / "state")
    config = {"packages_file": str(pkg_file)}

    def fake_clone(name, dest, **kw):
        dest.mkdir(parents=True)
        (dest / "PKGBUILD").write_text(f"pkgname={name}\npkgver=1.0\npkgrel=1\n")

    built = []
    def fake_makepkg(path, **kwargs):
        built.append(Path(path).parent.name)

    try:
        with patch("sysforge.pipeline.stages.packages.makepkg_run", side_effect=fake_makepkg), \
             patch("sysforge.pipeline.stages.packages.subprocess.run",
                   return_value=MagicMock(returncode=0)), \
             patch("sysforge.primitives.aur.is_repo_package", return_value=False), \
             patch("sysforge.primitives.aur.aur_info", return_value={"llvm": {}, "mesa-git": {}}), \
             patch("sysforge.primitives.source_sync.aur_clone", side_effect=fake_clone):
            PackagesStage().run(config, state, make_options(state_dir=tmp_path / "state"))
    finally:
        reset_scheduler()

    assert set(built) == {"llvm", "mesa-git"}
    p = state.get_package_progress()
    assert set(p["built"]) == {"llvm", "htop", "mesa-git"}


# ---------------------------------------------------------------------------
# repo_mode routing
# ---------------------------------------------------------------------------

PACKAGES_TOML_REPO_MODE = """
[build]
pkgbuild_src_dir = "{pkgbuild_src_dir}"
repo_mode = "build_from_source"

[[package]]
name = "htop"
source = "repo"

[[package]]
name = "mesa-git"
source = "aur"
"""

PACKAGES_TOML_PKGBUILD_PATCH_OVERRIDE = """
[build]
pkgbuild_src_dir = "{pkgbuild_src_dir}"

[[package]]
name = "htop"
source = "repo"
enable_build_from_source = true

[[package]]
name = "neovim"
source = "repo"
"""


def test_repo_mode_build_from_source_builds_repo_pkg_from_source(tmp_path):
    """repo_mode=build_from_source: repo packages are built via makepkg, not pacman."""
    builds_dir = tmp_path / "builds"
    make_pkgbuild(builds_dir, "htop")
    make_pkgbuild(builds_dir, "mesa-git")
    pkg_file = tmp_path / "packages.toml"
    pkg_file.write_text(PACKAGES_TOML_REPO_MODE.format(pkgbuild_src_dir=builds_dir))

    state = PipelineState(tmp_path / "state")

    built = []
    with patch("sysforge.pipeline.stages.packages.makepkg_run",
               side_effect=lambda path, **kw: built.append(Path(path).parent.name)), \
         patch("sysforge.pipeline.stages.packages.subprocess.run") as mock_pacman:
        PackagesStage().run({"packages_file": str(pkg_file)}, state, make_options())

    assert "htop" in built       # repo pkg routed to source build
    assert "mesa-git" in built   # aur pkg always built
    mock_pacman.assert_not_called()


def test_enable_build_from_source_overrides_pacman_repo_mode(tmp_path):
    """enable_build_from_source=true on a repo pkg forces a source build
    regardless of the global repo_mode."""
    builds_dir = tmp_path / "builds"
    make_pkgbuild(builds_dir, "htop")
    pkg_file = tmp_path / "packages.toml"
    pkg_file.write_text(PACKAGES_TOML_PKGBUILD_PATCH_OVERRIDE.format(pkgbuild_src_dir=builds_dir))

    state = PipelineState(tmp_path / "state")

    built = []
    pacman_installed = []
    with patch("sysforge.pipeline.stages.packages.makepkg_run",
               side_effect=lambda path, **kw: built.append(Path(path).parent.name)), \
         patch("sysforge.pipeline.stages.packages.subprocess.run",
               side_effect=lambda cmd, **kw: (pacman_installed.append(cmd[-1])
                                             or MagicMock(returncode=0))):
        PackagesStage().run({"packages_file": str(pkg_file)}, state, make_options())

    assert "htop" in built             # enable_build_from_source → source build
    assert "neovim" in pacman_installed  # no enable_build_from_source → pacman


def test_repo_mode_invalid_raises(tmp_path):
    """Invalid repo_mode value raises a clear error at load time.

    ConfigError (a RuntimeError subclass) rather than a bare ValueError, so the
    verb runner reports it as an error line instead of a traceback — 2.6.1-B3
    fixed this gate alongside resolve_repo_mode's, since they are the same
    failure about the same key reaching the same user.
    """
    pkg_file = tmp_path / "packages.toml"
    pkg_file.write_text(
        '[build]\nrepo_mode = "hybrid"\n\n[[package]]\nname = "htop"\nsource = "repo"\n')
    with pytest.raises(ConfigError, match="Invalid.*repo_mode"):
        _load_packages({"packages_file": str(pkg_file)})


def test_repo_mode_profiled_hard_fails(tmp_path):
    """3.0.0 removed the "profiled" alias — it must hard-fail at load time, not
    silently resolve to pacman (the whitelist hazard: see 2.6.1-F5)."""
    pkg_file = tmp_path / "packages.toml"
    pkg_file.write_text(
        '[build]\nrepo_mode = "profiled"\n\n[[package]]\nname = "htop"\nsource = "repo"\n'
    )
    with pytest.raises(ConfigError, match="Invalid.*repo_mode"):
        _load_packages({"packages_file": str(pkg_file)})


def test_packages_stage_dry_run_calls_nothing(tmp_path):
    builds_dir = tmp_path / "builds"
    make_pkgbuild(builds_dir, "llvm")
    make_pkgbuild(builds_dir, "mesa-git")
    pkg_file = make_packages_toml(tmp_path, builds_dir)

    state = PipelineState(tmp_path / "state")

    with patch("sysforge.pipeline.stages.packages.makepkg_run") as mock_run, \
         patch("sysforge.pipeline.stages.packages.subprocess.run") as mock_pacman:
        PackagesStage().run(
            {"packages_file": str(pkg_file)},
            state,
            make_options(dry_run=True),
        )
        mock_run.assert_not_called()
        mock_pacman.assert_not_called()


# ---------------------------------------------------------------------------
# Sentinel coverage (stage_in_progress.toml)
# ---------------------------------------------------------------------------


def test_packages_stage_writes_sentinel_during_build_and_clears_on_success(tmp_path):
    """Sentinel is present during the main build loop, cleared on clean exit.
    Closes the gap surfaced by the safeguards audit (PackagesStage previously
    ran pacman -S without any stage-level sentinel)."""
    from sysforge.primitives.stage_sentinel import StageSentinel

    builds_dir = tmp_path / "builds"
    for name in ("llvm", "mesa-git"):
        make_pkgbuild(builds_dir, name)
    pkg_file = make_packages_toml(tmp_path, builds_dir)

    state_dir = tmp_path / "state"
    state = PipelineState(state_dir)

    seen = {"present": False, "stage": None}

    def check_sentinel_during_build(*_a, **_kw):
        record = StageSentinel(state_dir).get_active()
        if record is not None:
            seen["present"] = True
            seen["stage"] = record.get("stage")

    with patch("sysforge.pipeline.stages.packages.makepkg_run",
               side_effect=check_sentinel_during_build), \
         patch("sysforge.pipeline.stages.packages.subprocess.run") as mock_pacman:
        mock_pacman.return_value = MagicMock(returncode=0)
        PackagesStage().run(
            {"packages_file": str(pkg_file)}, state,
            make_options(state_dir=state_dir),
        )

    assert seen["present"] is True
    assert seen["stage"] == "packages"
    # Cleared on clean exit
    assert StageSentinel(state_dir).get_active() is None


def test_packages_stage_clears_sentinel_even_when_some_packages_fail(tmp_path):
    """Per-package failures are caught by the inner try/except and reported via
    state. The stage's final RuntimeError is raised OUTSIDE the sentinel scope,
    so the sentinel is cleared. The sentinel only persists for interruptions
    (CleanExitRequested) or unexpected exceptions inside the scope."""
    from sysforge.primitives.stage_sentinel import StageSentinel

    builds_dir = tmp_path / "builds"
    make_pkgbuild(builds_dir, "llvm")
    make_pkgbuild(builds_dir, "mesa-git")
    pkg_file = make_packages_toml(tmp_path, builds_dir)

    state_dir = tmp_path / "state"
    state = PipelineState(state_dir)

    def fail_llvm(path, **kwargs):
        if "llvm" in str(path):
            raise RuntimeError("llvm build failed")

    with patch("sysforge.pipeline.stages.packages.makepkg_run",
               side_effect=fail_llvm), \
         patch("sysforge.pipeline.stages.packages.subprocess.run") as mock_pacman:
        mock_pacman.return_value = MagicMock(returncode=0)
        with pytest.raises(RuntimeError, match="stage finished with failures"):
            PackagesStage().run(
                {"packages_file": str(pkg_file)}, state,
                make_options(state_dir=state_dir),
            )

    # Sentinel should be cleared — the final raise is outside the scope.
    assert StageSentinel(state_dir).get_active() is None


def test_packages_stage_preserves_sentinel_on_unexpected_exception(tmp_path):
    """A non-RuntimeError leaking from inside the scope (e.g. KeyError from a
    code bug, or a SystemExit from an interrupt handler upstream) must leave
    the sentinel in place so the next sysforge run blocks for recovery."""
    from sysforge.primitives.stage_sentinel import StageSentinel

    builds_dir = tmp_path / "builds"
    make_pkgbuild(builds_dir, "llvm")
    make_pkgbuild(builds_dir, "mesa-git")
    pkg_file = make_packages_toml(tmp_path, builds_dir)

    state_dir = tmp_path / "state"
    state = PipelineState(state_dir)

    def boom(*_a, **_kw):
        raise KeyError("simulated upstream bug")

    with patch("sysforge.pipeline.stages.packages.makepkg_run", side_effect=boom), \
         patch("sysforge.pipeline.stages.packages.subprocess.run") as mock_pacman:
        mock_pacman.return_value = MagicMock(returncode=0)
        with pytest.raises(KeyError):
            PackagesStage().run(
                {"packages_file": str(pkg_file)}, state,
                make_options(state_dir=state_dir),
            )

    record = StageSentinel(state_dir).get_active()
    assert record is not None
    assert record["stage"] == "packages"


# ---------------------------------------------------------------------------
# Display-manager enablement (boot-into-desktop fix)
# ---------------------------------------------------------------------------


def _gnome_group_entries():
    """Synthetic expand_package_groups output for an installed GNOME group."""
    return [
        {"name": "gnome-shell", "group": "gnome"},
        {"name": "gdm", "group": "gnome"},
        {"name": "htop"},  # ungrouped — must be ignored
    ]


def test_enable_display_managers_enables_dm_when_built():
    built = {"gnome-shell", "gdm"}
    with patch("sysforge.pipeline.stages.packages.subprocess.run") as m:
        _enable_display_managers(_gnome_group_entries(), built, dry_run=False)
    calls = [c.args[0] for c in m.call_args_list]
    assert ["sudo", "systemctl", "enable", "gdm.service"] in calls


def test_enable_display_managers_skips_when_dm_not_built():
    # The group was selected but its DM package failed to build — don't enable.
    built = {"gnome-shell"}
    with patch("sysforge.pipeline.stages.packages.subprocess.run") as m:
        _enable_display_managers(_gnome_group_entries(), built, dry_run=False)
    m.assert_not_called()


def test_enable_display_managers_ignores_non_desktop_groups():
    entries = [{"name": "htop", "group": "tools"}, {"name": "vim", "group": "tools"}]
    with patch("sysforge.pipeline.stages.packages.subprocess.run") as m:
        _enable_display_managers(entries, {"htop", "vim"}, dry_run=False)
    m.assert_not_called()


def test_enable_display_managers_dry_run_does_nothing():
    with patch("sysforge.pipeline.stages.packages.subprocess.run") as m:
        _enable_display_managers(_gnome_group_entries(), {"gdm"}, dry_run=True)
    m.assert_not_called()


def test_enable_display_managers_enables_each_dm_once():
    entries = [
        {"name": "gdm", "group": "gnome"},
        {"name": "gnome-shell", "group": "gnome"},
    ]
    with patch("sysforge.pipeline.stages.packages.subprocess.run") as m:
        _enable_display_managers(entries, {"gdm", "gnome-shell"}, dry_run=False)
    enable_calls = [
        c.args[0] for c in m.call_args_list if "enable" in c.args[0]
    ]
    assert enable_calls.count(["sudo", "systemctl", "enable", "gdm.service"]) == 1



def test_aur_build_installs_through_the_seam_not_makepkg(tmp_path, seam_installs):
    """3.4.0-F1: --syncdeps/--install never reach makepkg; sysforge installs the
    deps before and the package after, through the privilege seam."""
    from sysforge.pipeline.stages import packages as _pkgs
    from sysforge.primitives.pacman import BATCH_STRIP_FLAGS
    pkg_dir = tmp_path / "foo"
    pkg_dir.mkdir()
    (pkg_dir / "PKGBUILD").write_text("pkgname=foo\npkgver=1\npkgrel=1\n")
    seen = {}
    with patch.object(_pkgs, "_resolve_pkgbuild", return_value=pkg_dir / "PKGBUILD"), \
         patch.object(_pkgs, "makepkg_run",
                      side_effect=lambda pb, options: seen.setdefault(
                          "strip", options.strip_flags)):
        _pkgs._build_aur({"name": "foo"}, {}, {}, make_options(state_dir=tmp_path), {})
    assert set(BATCH_STRIP_FLAGS) <= set(seen["strip"])
    assert seam_installs["deps"] == [([pkg_dir / "PKGBUILD"], {"exclude": frozenset({"foo"})})]
    assert seam_installs["installed"] == [pkg_dir]


def test_aur_build_already_built_still_installs(tmp_path, seam_installs):
    from sysforge.build.makepkg_wrapper import AlreadyBuilt
    from sysforge.pipeline.stages import packages as _pkgs
    pkg_dir = tmp_path / "foo"
    pkg_dir.mkdir()
    (pkg_dir / "PKGBUILD").write_text("pkgname=foo\n")

    def already(pb, options):
        raise AlreadyBuilt(pb)

    with patch.object(_pkgs, "_resolve_pkgbuild", return_value=pkg_dir / "PKGBUILD"), \
         patch.object(_pkgs, "makepkg_run", side_effect=already):
        _pkgs._build_aur({"name": "foo"}, {}, {}, make_options(state_dir=tmp_path), {})
    assert seam_installs["installed"] == [pkg_dir]


@pytest.mark.parametrize("first_exc", [KeyboardInterrupt, ValueError])
def test_packages_stage_resume_builds_a_package_interrupted_mid_build(tmp_path, first_exc):
    """3.5.0-B40: an exception the stage does not catch (Ctrl-C, or anything
    not a RuntimeError) left the package in no bucket, so --resume skipped it
    and reported success. It is built on resume."""
    builds_dir = tmp_path / "builds"
    make_pkgbuild(builds_dir, "llvm")
    make_pkgbuild(builds_dir, "mesa-git")
    pkg_file = make_packages_toml(tmp_path, builds_dir)
    state = PipelineState(tmp_path / "state")

    def interrupt_mesa(path, **kwargs):
        if "mesa-git" in str(path):
            raise first_exc()

    with patch("sysforge.pipeline.stages.packages.makepkg_run", side_effect=interrupt_mesa), \
         patch("sysforge.pipeline.stages.packages.subprocess.run") as m:
        m.return_value = MagicMock(returncode=0)
        with pytest.raises(first_exc):
            PackagesStage().run({"packages_file": str(pkg_file)}, state, make_options())

    # The CLI gate's recovery prompt runs before a real `--resume`; accept it
    # (it clears the packages sentinel the interrupt left, 3.5.0-B46).
    from sysforge.primitives.stage_sentinel import StageSentinel
    StageSentinel().clear()
    state = PipelineState(tmp_path / "state")   # re-read what the interrupted run saved
    called = []
    with patch("sysforge.pipeline.stages.packages.makepkg_run",
               side_effect=lambda path, **k: called.append(Path(path).parent.name)), \
         patch("sysforge.pipeline.stages.packages.subprocess.run") as m:
        m.return_value = MagicMock(returncode=0)
        PackagesStage().run({"packages_file": str(pkg_file)}, state,
                            make_options(resume=True))

    assert called == ["mesa-git"]
    assert "mesa-git" in state.get_package_progress()["built"]


def test_packages_stage_first_ctrl_c_stops_before_the_next_package(tmp_path):
    """3.5.0-B44: a Ctrl-C during one package's build stops the stage before
    the next one starts, with the clean-exit message and the sentinel kept."""
    import signal
    from sysforge.primitives.stage_sentinel import StageSentinel
    builds_dir = tmp_path / "builds"
    make_pkgbuild(builds_dir, "llvm")
    make_pkgbuild(builds_dir, "mesa-git")
    pkg_file = make_packages_toml(tmp_path, builds_dir)
    state_dir = tmp_path / "state"
    state = PipelineState(state_dir)
    built = []

    def ctrl_c_during_llvm(path, **kwargs):
        built.append(Path(path).parent.name)
        if "llvm" in str(path):
            signal.raise_signal(signal.SIGINT)

    with patch("sysforge.pipeline.stages.packages.makepkg_run",
               side_effect=ctrl_c_during_llvm), \
         patch("sysforge.pipeline.stages.packages.subprocess.run") as m:
        m.return_value = MagicMock(returncode=0)
        with pytest.raises(RuntimeError, match="interrupted by user"):
            PackagesStage().run({"packages_file": str(pkg_file)}, state,
                                make_options(state_dir=state_dir))
    assert built == ["llvm"]
    assert StageSentinel(state_dir).get_active()["stage"] == "packages"


# ---------------------------------------------------------------------------
# 3.5.0-DEV2: the resume prompt and the repo-install failure path
# ---------------------------------------------------------------------------

from sysforge.pipeline.stages import packages as _pkgs_mod  # noqa: E402


def _answers(monkeypatch, *answers):
    it = iter(answers)
    monkeypatch.setattr(_pkgs_mod, "prompt_choice", lambda *a, **k: next(it))


def test_resume_prompt_retry_failed_retries_everything(monkeypatch):
    monkeypatch.setattr(_pkgs_mod, "prompt_choice",
                        lambda *a, **k: pytest.fail("prompted under --retry-failed"))
    assert _pkgs_mod._prompt_failed_packages(
        ["a", "b"], {}, make_options(retry_failed=True)) == ({"a", "b"}, set())


@pytest.mark.parametrize("answer, expected", [
    ("r", ({"a", "b"}, set())),
    ("s", (set(), {"a", "b"})),
])
def test_resume_prompt_retry_or_skip_all(monkeypatch, answer, expected):
    _answers(monkeypatch, answer)
    assert _pkgs_mod._prompt_failed_packages(["a", "b"], {"a": "boom"}, make_options()) == expected


def test_resume_prompt_abort_raises(monkeypatch):
    _answers(monkeypatch, "a")
    with pytest.raises(RuntimeError, match="Aborted by user at failed-package prompt"):
        _pkgs_mod._prompt_failed_packages(["a"], {}, make_options())


def test_resume_prompt_per_package_choice(monkeypatch):
    _answers(monkeypatch, "c", "r", "s")
    assert _pkgs_mod._prompt_failed_packages(
        ["a", "b"], {}, make_options()) == ({"a"}, {"b"})


def test_resume_prompt_per_package_abort_raises(monkeypatch):
    _answers(monkeypatch, "c", "a")
    with pytest.raises(RuntimeError, match=r"\[PACKAGES\] Aborted by user"):
        _pkgs_mod._prompt_failed_packages(["a", "b"], {}, make_options())


def test_resume_retries_a_failed_package_and_skips_a_declined_one(tmp_path, monkeypatch):
    """A failed package the user retries goes back on the queue and builds; a
    skipped one is recorded skipped and never built."""
    builds_dir = tmp_path / "builds"
    for name in ("llvm", "mesa-git"):
        make_pkgbuild(builds_dir, name)
    pkg_file = make_packages_toml(tmp_path, builds_dir)
    state = PipelineState(tmp_path / "state")
    state.init_package_list(["llvm", "htop", "mesa-git"])
    state.mark_package_built("htop")
    state.mark_package_failed("llvm", "link error")
    state.mark_package_failed("mesa-git", "oom")
    state.save()
    _answers(monkeypatch, "c", "r", "s")

    called = []
    with patch("sysforge.pipeline.stages.packages.makepkg_run",
               side_effect=lambda path, **k: called.append(Path(path).parent.name)), \
         patch("sysforge.pipeline.stages.packages.subprocess.run") as m:
        m.return_value = MagicMock(returncode=0)
        PackagesStage().run({"packages_file": str(pkg_file)}, state, make_options())

    p = state.get_package_progress()
    assert called == ["llvm"]
    assert "llvm" in p["built"] and "llvm" not in p["failed"]
    assert "mesa-git" in p["skipped"]


def test_install_repo_failure_names_the_package(monkeypatch):
    monkeypatch.setattr(_pkgs_mod.subprocess, "run", lambda *a, **k: MagicMock(returncode=1))
    with pytest.raises(RuntimeError, match="pacman -S failed for 'htop' \\(exit 1\\)"):
        _pkgs_mod._install_repo({"name": "htop"}, make_options())


def test_toolchain_overrides_carry_only_what_the_stage_recorded():
    state = MagicMock()
    state.get_stage_result.return_value = {"cc": "clang", "ld": "lld"}
    assert _pkgs_mod._toolchain_overrides(state) == {
        "cc_override": "clang", "ld_override": "lld"}


@pytest.mark.parametrize("variant, cc", [("gcc", "/usr/bin/gcc"),
                                         ("stock_llvm", "/usr/bin/clang")])
def test_built_packages_record_the_toolchain_fingerprint(
        tmp_path, monkeypatch, variant, cc):
    """4.1.0-B17: `build` and `update` recorded it, `run packages` did not."""
    from sysforge.primitives import build_fingerprint
    monkeypatch.setattr(build_fingerprint, "toolchain_fingerprint",
                        lambda method, cc: f"fp:{cc}")
    make_pkgbuild(tmp_path, "htop-git")
    state = MagicMock()
    state.get_stage_result.return_value = {"cc": cc, "variant": variant}
    seen = []
    monkeypatch.setattr(_pkgs_mod, "makepkg_run",
                        lambda _p, options: seen.append(options))
    _pkgs_mod._build_aur({"name": "htop-git"}, {"pkgbuild_src_dir": str(tmp_path)}, {},
                         make_options(), _pkgs_mod._toolchain_overrides(state))
    assert [(o.toolchain_variant, o.toolchain_fingerprint) for o in seen] == [
        (variant, f"fp:{cc}")]

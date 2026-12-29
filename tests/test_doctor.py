"""
test_doctor.py — unit tests for sysforge doctor.

Uses a fake /var/lib/pacman/local/ tree under tmp_path and injects
it via the `root=` parameter on pacman local-db helpers. Subprocess
calls to pacman / ldconfig are patched at the module boundary.

Covers:
    _expand_graphics_targets — the role-based stack, filtered to installed
    _walk_closure            — BFS order, cycle dedup, --shallow cutoff
    _check_depends           — soname satisfied/missing, pacman -T path
    cmd_doctor               — clean pkg, missing depends, unsatisfied
                               ABI symbol, pkg-not-installed, exit codes
"""
import argparse
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).parent / ".."))

from sysforge import doctor
from sysforge.primitives import pacman as pacman_mod


# ---------------------------------------------------------------------------
# Fake pacman local-db helpers
# ---------------------------------------------------------------------------

def _write_desc(entry: Path, depends: list[str]) -> None:
    content = ""
    if depends:
        content += "%DEPENDS%\n" + "\n".join(depends) + "\n\n"
    content += "%NAME%\n" + entry.name.rsplit("-", 2)[0] + "\n"
    (entry / "desc").write_text(content)


def _write_files(entry: Path, paths: list[str]) -> None:
    content = "%FILES%\n" + "\n".join(paths) + "\n"
    (entry / "files").write_text(content)


def _mk_pkg(db_root: Path, name: str, version: str,
            depends: list[str] | None = None,
            files: list[str] | None = None) -> Path:
    entry = db_root / f"{name}-{version}"
    entry.mkdir()
    _write_desc(entry, depends or [])
    _write_files(entry, files or [])
    return entry


# ---------------------------------------------------------------------------
# _expand_graphics_targets
# ---------------------------------------------------------------------------

def test_expand_graphics_is_the_role_based_stack_that_is_installed(monkeypatch):
    """--graphics targets every installed package with a graphics role
    (4.1.0-F2), not a hand-written name list."""
    from sysforge.primitives import graphics_stack
    monkeypatch.setattr(graphics_stack, "graphics_stack_names",
                        lambda: {"wayland-git", "mesa", "cosmic-comp-git", "gone"})
    installed = {"mesa": "26.3", "wayland-git": "1.26", "cosmic-comp-git": "1.0", "zstd": "1"}
    assert doctor._expand_graphics_targets({}, installed) == [
        "cosmic-comp-git", "mesa", "wayland-git"]


# ---------------------------------------------------------------------------
# _walk_closure
# ---------------------------------------------------------------------------

def test_walk_closure_bfs_order(tmp_path, monkeypatch):
    db = tmp_path / "local"
    db.mkdir()
    _mk_pkg(db, "rootpkg", "1.0-1", depends=["childa", "childb"])
    _mk_pkg(db, "childa", "1.0-1", depends=["grandchild"])
    _mk_pkg(db, "childb", "1.0-1", depends=[])
    _mk_pkg(db, "grandchild", "1.0-1", depends=[])
    installed = {n: "1.0-1" for n in ("rootpkg", "childa", "childb", "grandchild")}

    monkeypatch.setattr(pacman_mod, "_LOCAL_DB_ROOT", db)
    monkeypatch.setattr(pacman_mod, "get_all_installed_packages", lambda: installed)

    order = doctor._walk_closure(["rootpkg"], shallow=False)
    # BFS: root, direct, grand
    assert order[0] == "rootpkg"
    assert set(order[1:3]) == {"childa", "childb"}
    assert order[3] == "grandchild"


def test_walk_closure_shallow_skips_grandchildren(tmp_path, monkeypatch):
    db = tmp_path / "local"
    db.mkdir()
    _mk_pkg(db, "rootpkg", "1.0-1", depends=["childa"])
    _mk_pkg(db, "childa", "1.0-1", depends=["grandchild"])
    _mk_pkg(db, "grandchild", "1.0-1", depends=[])
    installed = {"rootpkg": "1.0-1", "childa": "1.0-1", "grandchild": "1.0-1"}

    monkeypatch.setattr(pacman_mod, "_LOCAL_DB_ROOT", db)
    monkeypatch.setattr(pacman_mod, "get_all_installed_packages", lambda: installed)

    order = doctor._walk_closure(["rootpkg"], shallow=True)
    assert "rootpkg" in order
    assert "childa" in order
    assert "grandchild" not in order


def test_walk_closure_handles_cycle(tmp_path, monkeypatch):
    """A→B→A cycle must not hang; each package visited once."""
    db = tmp_path / "local"
    db.mkdir()
    _mk_pkg(db, "pkga", "1.0-1", depends=["pkgb"])
    _mk_pkg(db, "pkgb", "1.0-1", depends=["pkga"])
    installed = {"pkga": "1.0-1", "pkgb": "1.0-1"}

    monkeypatch.setattr(pacman_mod, "_LOCAL_DB_ROOT", db)
    monkeypatch.setattr(pacman_mod, "get_all_installed_packages", lambda: installed)

    order = doctor._walk_closure(["pkga"], shallow=False)
    assert sorted(order) == ["pkga", "pkgb"]


def test_walk_closure_unknown_root_included(tmp_path, monkeypatch):
    """A root that isn't installed still appears in the order (to be reported)."""
    db = tmp_path / "local"
    db.mkdir()
    monkeypatch.setattr(pacman_mod, "_LOCAL_DB_ROOT", db)
    monkeypatch.setattr(pacman_mod, "get_all_installed_packages", lambda: {})

    order = doctor._walk_closure(["ghostpkg"], shallow=False)
    assert order == ["ghostpkg"]


# ---------------------------------------------------------------------------
# _check_depends
# ---------------------------------------------------------------------------

def _pacman_t_mock(missing_lines: list[str], rc: int):
    def run(cmd, **_kw):
        r = MagicMock()
        r.stdout = "\n".join(missing_lines) + ("\n" if missing_lines else "")
        r.stderr = ""
        r.returncode = rc
        return r
    return run


def test_check_depends_soname_satisfied():
    issues = doctor._check_depends(
        ["libcap.so=2"],
        {"libcap.so.2", "libcap.so.2.69"},
    )
    assert issues == []


def test_check_depends_soname_missing():
    issues = doctor._check_depends(
        ["libmissing.so=3"],
        {"libcap.so.2"},
    )
    assert len(issues) == 1
    assert "libmissing.so=3" in issues[0]


def test_check_depends_pacman_t_reports_missing():
    with patch("sysforge.primitives.run.subprocess.run",
               side_effect=_pacman_t_mock(["glibc>=2.40"], 127)):
        issues = doctor._check_depends(["glibc>=2.40"], set())
    assert len(issues) == 1
    assert "glibc>=2.40" in issues[0]


def test_check_depends_pacman_t_all_satisfied():
    with patch("sysforge.primitives.run.subprocess.run",
               side_effect=_pacman_t_mock([], 0)):
        issues = doctor._check_depends(["glibc", "ncurses"], set())
    assert issues == []


# ---------------------------------------------------------------------------
# cmd_doctor — end-to-end (mocking abi_check + subprocess for pacman -T)
# ---------------------------------------------------------------------------

def _make_args(**overrides) -> SimpleNamespace:
    defaults = dict(
        packages=[], distro=False, graphics=False, hardware=False, toolchain=False,
        cache=False, gfxperf=False,
        pacman=False, state=False, boot=False, restart=False, storage=False, services=False,
        audio=False, network=False, integrity=False, all=False, repo=False,
        shallow=False, findings_only=False, suggest=False, config={},
        apply=False, yes=False, dry_run=False, state_dir=None,
        # 2.6.1-F1: `abi` is the package walk's axis flag; `derived_targets` is
        # the broad-selector target list DoctorPkgVerb.pre_check records.
        abi=False, derived_targets=[],
    )
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


def _walked(args) -> list[str]:
    """Package names the abi walk actually covered.

    2.6.1-F1: grouped rendering groups *findings*, so a clean package emits no
    per-package block. Scope-coverage tests therefore assert against the walk's
    structured results (the side-channel) rather than printed headers — a
    stronger check that does not re-break if the renderer changes again.
    """
    walk = getattr(args, "_abi_walk", None)
    assert walk is not None, "abi walk was never constructed"
    assert walk.results is not None, "abi walk did not run"
    return [r.pkgname for r in walk.results]


@pytest.fixture(autouse=True)
def _host_probing_axes_inert(monkeypatch):
    """The rust and integrity axes are opt-in, but a package walk runs both for
    its targets, and they probe the host: cargo/rustc/rustup with
    ``pacman -Qo``, and ``pacman -Qkk <pkg>`` (3.5.0-DEV4). Their behaviour is
    test_rust_probe's, test_pkgfiles_probe's and test_doctor_roster's; a test
    here re-patches either to inject a finding."""
    monkeypatch.setattr(doctor, "_collect_rust_findings", lambda config, args: [])
    monkeypatch.setattr(doctor.pkgfiles_probe, "collect_integrity_findings",
                        lambda packages=None: [])


def _patch_axes_clean(monkeypatch):
    """Neutralise the system-state axes so package-walk tests stay fast and
    deterministic (they otherwise probe real hardware/toolchain/graphics/
    pacman/state/boot/services)."""
    monkeypatch.setattr(doctor, "_collect_toolchain_findings", lambda config: [])
    monkeypatch.setattr(doctor, "_collect_cache_findings", lambda config: [])
    monkeypatch.setattr(doctor, "_collect_hardware_findings", lambda: [])
    monkeypatch.setattr(doctor, "_collect_graphics_findings", lambda config: [])
    monkeypatch.setattr(doctor, "_collect_gfxperf_findings", lambda config: [])
    monkeypatch.setattr(doctor, "_collect_pacman_findings", lambda: [])
    monkeypatch.setattr(doctor, "_collect_state_findings", lambda args: [])
    monkeypatch.setattr(doctor, "_collect_services_findings", lambda: [])
    monkeypatch.setattr(doctor, "_collect_audio_findings", lambda: [])
    monkeypatch.setattr(doctor, "_collect_network_findings", lambda: [])
    monkeypatch.setattr(doctor, "_collect_boot_findings", lambda: [])
    monkeypatch.setattr(doctor, "_collect_restart_findings", lambda: [])
    monkeypatch.setattr(doctor, "_collect_storage_findings", lambda config: [])


def test_cmd_doctor_bare_runs_full_system_sweep(monkeypatch, capsys):
    """Bare `doctor` (no args) runs every system axis — not a usage error."""
    monkeypatch.setattr(pacman_mod, "get_all_installed_packages", lambda: {})
    monkeypatch.setattr(pacman_mod, "get_foreign_packages", lambda: {})
    _patch_axes_clean(monkeypatch)

    rc = doctor.cmd_doctor_system(_make_args())
    err = capsys.readouterr().err
    assert "nothing to check" not in err
    # Every system-axis section renders (clean) — the full sweep.
    for label in ("toolchain checks", "hardware checks", "system graphics checks",
                  "pacman / system integrity", "sysforge state integrity",
                  "boot / kernel runtime", "pending restarts", "storage / filesystem",
                  "services / runtime health",
                  "audio / sound stack", "network / connectivity"):
        assert label in err, label
    assert rc == 0


def test_cmd_doctor_updates_progress_phase(monkeypatch):
    """B11: doctor overwrites the runner's generic 'starting…' phase with
    phase-accurate labels during the sweep."""
    monkeypatch.setattr(pacman_mod, "get_all_installed_packages", lambda: {})
    monkeypatch.setattr(pacman_mod, "get_foreign_packages", lambda: {})
    _patch_axes_clean(monkeypatch)

    calls: list = []
    from sysforge.ui import progress
    monkeypatch.setattr(progress, "phase", lambda label=None: calls.append(label))

    doctor.cmd_doctor_system(_make_args())
    labels = [c for c in calls if c]
    assert labels, "expected at least one progress.phase call"
    assert any(lbl.startswith("doctor:") and "starting" not in lbl
               for lbl in labels)


def test_cmd_doctor_repo_with_nothing_installed_exits_2(monkeypatch, capsys):
    """--repo with no installed packages selects no roots and no axes → usage."""
    monkeypatch.setattr(pacman_mod, "get_all_installed_packages", lambda: {})
    monkeypatch.setattr(pacman_mod, "get_foreign_packages", lambda: {})
    rc = doctor.cmd_doctor_pkg(_make_args(repo=True))
    assert rc == 2
    err = capsys.readouterr().err
    assert "nothing to check" in err


def test_gfxperf_selectable_by_flag(monkeypatch, capsys):
    monkeypatch.setattr(doctor, "_read_gpu_vendors", lambda config: [])
    monkeypatch.setattr(doctor, "_collect_gfxperf_findings", lambda config: [])
    args = _make_args(gfxperf=True)
    assert "gfxperf" in doctor._resolve_axis_names(args)


def test_gfxperf_excluded_from_default_sweep():
    args = _make_args()  # bare invocation
    assert "gfxperf" not in doctor._resolve_axis_names(args)
    assert "graphics" in doctor._resolve_axis_names(args)


def test_gfxperf_excluded_from_all():
    args = _make_args(all=True)
    assert "gfxperf" not in doctor._resolve_axis_names(args)


def test_integrity_selectable_by_flag(monkeypatch):
    monkeypatch.setattr(doctor, "_collect_integrity_findings", lambda args: [])
    args = _make_args(integrity=True)
    assert doctor._resolve_axis_names(args) == ["integrity"]


def test_integrity_excluded_from_default_sweep():
    assert "integrity" not in doctor._resolve_axis_names(_make_args())


def test_integrity_excluded_from_all():
    assert "integrity" not in doctor._resolve_axis_names(_make_args(all=True))


def test_integrity_is_opt_in_axis():
    assert "integrity" in doctor._OPT_IN_AXES
    assert "integrity" in doctor._SYSTEM_AXIS_ORDER


def test_integrity_producer_forwards_packages(monkeypatch):
    seen = {}
    monkeypatch.setattr(
        doctor.pkgfiles_probe, "collect_integrity_findings",
        lambda packages=None: seen.update(pkgs=packages) or [],
    )
    doctor._collect_integrity_findings(_make_args(packages=["pacman"]))
    assert seen["pkgs"] == ["pacman"]


def test_resolve_axis_names_single_new_flag():
    """A single new axis flag selects exactly that axis (no full sweep)."""
    assert doctor._resolve_axis_names(_make_args(state=True)) == ["state"]
    assert doctor._resolve_axis_names(_make_args(pacman=True)) == ["pacman"]
    # Two flags → both, in canonical order (boot precedes services).
    assert doctor._resolve_axis_names(
        _make_args(services=True, boot=True)) == ["boot", "services"]


def test_resolve_axis_names_bare_includes_new_axes():
    names = doctor._resolve_axis_names(_make_args())
    for n in ("toolchain", "hardware", "graphics", "pacman", "state",
              "boot", "storage", "services", "audio", "network"):
        assert n in names


def _set_cache_readiness(monkeypatch, rows):
    from sysforge.primitives import cache_probe
    monkeypatch.setattr(cache_probe, "check_cache_readiness", lambda: rows)


def test_collect_cache_findings_both_absent_is_info(monkeypatch):
    from sysforge.primitives import diagnostics as diag
    _set_cache_readiness(monkeypatch, [
        {"tool": "ccache", "installed": False, "state": "absent",
         "detail": "not installed", "remediation": None},
        {"tool": "sccache", "installed": False, "state": "absent",
         "detail": "not installed", "remediation": None},
    ])
    findings = doctor._collect_cache_findings(None).findings
    assert len(findings) == 1
    assert findings[0].severity == diag.SEV_INFO
    assert findings[0].category == "cache"
    assert not findings[0].is_error


def test_collect_cache_findings_misconfigured_is_warn(monkeypatch):
    from sysforge.primitives import diagnostics as diag
    _set_cache_readiness(monkeypatch, [
        {"tool": "ccache", "installed": True, "state": "misconfigured",
         "detail": "max cache size unset or zero (0)",
         "remediation": "set a cache size cap with `ccache -M <size>`"},
        {"tool": "sccache", "installed": False, "state": "absent",
         "detail": "not installed", "remediation": None},
    ])
    findings = doctor._collect_cache_findings(None).findings
    assert len(findings) == 1
    assert findings[0].severity == diag.SEV_WARN
    assert findings[0].remediation
    assert not findings[0].is_error  # a cache warning must never fail doctor


def test_collect_cache_findings_all_ok_is_clean(monkeypatch):
    _set_cache_readiness(monkeypatch, [
        {"tool": "ccache", "installed": True, "state": "ok",
         "detail": "cache dir /x, max size 20G", "remediation": None},
        {"tool": "sccache", "installed": True, "state": "ok",
         "detail": "cache dir /y, max size 10 GiB", "remediation": None},
    ])
    assert doctor._collect_cache_findings(None).findings == []


def test_cache_axis_registered_between_toolchain_and_hardware():
    order = doctor._SYSTEM_AXIS_ORDER
    assert "cache" in order
    # The provenance axes lead: toolchain, then the opt-in rust axis, then cache.
    assert order.index("rust") == order.index("toolchain") + 1
    assert order.index("cache") == order.index("rust") + 1
    assert order.index("cache") < order.index("hardware")
    assert doctor._AXIS_FLAGS.get("cache") == "cache"


def test_cache_axis_in_default_sweep():
    # Read-only + cheap → part of the default/--all sweep, not opt-in.
    assert "cache" in doctor._resolve_axis_names(_make_args())
    assert "cache" not in doctor._OPT_IN_AXES


def _patch_kernel_safety(monkeypatch, *, kernels, verify=None, space=None,
                         dkms=None):
    from sysforge.primitives import kernel_safety
    monkeypatch.setattr(kernel_safety, "find_fallback_kernels",
                        lambda *a, **k: list(kernels))
    monkeypatch.setattr(kernel_safety, "verify_boot_artifacts",
                        lambda suffix, *a, **k: (verify or {}).get(suffix, []))
    monkeypatch.setattr(kernel_safety, "check_boot_mount_space",
                        lambda *a, **k: space)
    monkeypatch.setattr(kernel_safety, "check_dkms_for_kernel",
                        lambda *a, **k: dkms or [])
    monkeypatch.setattr(kernel_safety, "running_kernel_release",
                        lambda: "6.0.0-test")
    monkeypatch.setattr(doctor, "_boot_entry_audit_findings", lambda: [])


def test_collect_boot_findings_adapts_brick_finding(monkeypatch):
    from sysforge.primitives import diagnostics as diag
    from sysforge.primitives import kernel_safety
    brick = kernel_safety.KernelFinding(
        diag.SEV_ERROR, "boot_vmlinuz_missing", "image gone", "reinstall",
        is_brick=True)
    _patch_kernel_safety(monkeypatch, kernels=["linux", "linux-lts"],
                         verify={"linux": [brick]})
    findings = doctor._collect_boot_findings().findings
    hit = [f for f in findings if f.check_id == "boot_vmlinuz_missing"]
    assert len(hit) == 1
    assert hit[0].is_brick and hit[0].is_error
    assert hit[0].category == "boot"


def test_collect_boot_findings_warns_on_single_kernel(monkeypatch):
    _patch_kernel_safety(monkeypatch, kernels=["linux"])
    findings = doctor._collect_boot_findings().findings
    assert any(f.check_id == "boot_no_fallback" for f in findings)


def test_collect_boot_findings_clean_with_fallback(monkeypatch):
    _patch_kernel_safety(monkeypatch, kernels=["linux", "linux-lts"])
    assert doctor._collect_boot_findings().findings == []


def test_with_reboot_hint_appends_and_selects():
    from sysforge.primitives import diagnostics as diag
    keep = diag.Finding("boot", diag.SEV_WARN, "boot_vmlinuz_missing",
                        "image gone", remediation="reinstall")
    tag = diag.Finding("boot", diag.SEV_WARN, "dkms:nvidia",
                       "not built", remediation="dkms install")
    out = doctor._with_reboot_hint([keep, tag],
                                   only=lambda f: f.check_id.startswith("dkms:"))
    by_id = {f.check_id: f for f in out}
    # Selected finding keeps its remediation and gains the caveat.
    assert by_id["dkms:nvidia"].remediation.startswith("dkms install (")
    assert "reboot" in by_id["dkms:nvidia"].remediation
    # Non-matching finding is untouched.
    assert by_id["boot_vmlinuz_missing"].remediation == "reinstall"


def test_with_reboot_hint_handles_empty_remediation():
    from sysforge.primitives import diagnostics as diag
    f = diag.Finding("hardware", diag.SEV_WARN, "missing_driver", "no driver")
    (out,) = doctor._with_reboot_hint([f])
    assert out.remediation == doctor._REBOOT_HINT


def test_collect_boot_findings_dkms_carries_reboot_hint(monkeypatch):
    from sysforge.primitives import kernel_safety
    dkms = kernel_safety.KernelFinding(
        kernel_safety.SEV_WARN, "dkms:nvidia",
        "DKMS module 'nvidia' is not built", "dkms install", is_brick=False)
    _patch_kernel_safety(monkeypatch, kernels=["linux", "linux-lts"], dkms=[dkms])
    findings = doctor._collect_boot_findings().findings
    hit = [f for f in findings if f.check_id == "dkms:nvidia"]
    assert len(hit) == 1
    assert "reboot" in hit[0].remediation


def test_collect_services_findings_firmware_carries_reboot_hint(monkeypatch):
    from sysforge.primitives import diagnostics as diag
    from sysforge.primitives import runtime_probe
    fw = diag.Finding("services", diag.SEV_WARN, "missing_firmware",
                      "firmware not loaded", remediation="install firmware")
    unit = diag.Finding("services", diag.SEV_ERROR, "failed_unit:foo.service",
                        "failed", remediation="inspect")
    monkeypatch.setattr(runtime_probe, "collect_runtime_result",
                        lambda: diag.AxisResult([fw, unit], diag.Roster()))
    out = {f.check_id: f for f in doctor._collect_services_findings().findings}
    assert "reboot" in out["missing_firmware"].remediation
    assert out["failed_unit:foo.service"].remediation == "inspect"


# ---------------------------------------------------------------------------
# cmd_doctor --hardware
# ---------------------------------------------------------------------------

def _patch_hw(monkeypatch, *, devices=None, unsupported=None,
              running_cfg=None, audit=None):
    from sysforge.primitives import device_probe, kernel_safety
    from sysforge.primitives import dep_analysis
    monkeypatch.setattr(device_probe, "enumerate_devices",
                        lambda *a, **k: devices or [])
    monkeypatch.setattr(device_probe, "check_unsupported_devices",
                        lambda *a, **k: unsupported or [])
    monkeypatch.setattr(dep_analysis, "_parse_kernel_config",
                        lambda: running_cfg)
    monkeypatch.setattr(kernel_safety, "audit_resolved_config",
                        lambda *a, **k: audit or [])


def test_cmd_doctor_hardware_standalone_bypasses_empty_roots(monkeypatch, capsys):
    from sysforge.primitives.device_probe import DeviceFinding, SEV_WARN
    monkeypatch.setattr(pacman_mod, "get_all_installed_packages", lambda: {})
    monkeypatch.setattr(pacman_mod, "get_foreign_packages", lambda: {})
    _patch_hw(monkeypatch, unsupported=[
        DeviceFinding(SEV_WARN, "unsupported_device",
                      "pci device 0000:0d:00.4 has no driver", "Enable CONFIG_X")])

    rc = doctor.cmd_doctor_system(_make_args(hardware=True))
    err = capsys.readouterr().err
    assert "no packages to check" not in err
    assert "hardware checks" in err
    assert "unsupported_device" in err
    # device-coverage findings are warnings → clean exit
    assert rc == 0


def test_cmd_doctor_hardware_brick_finding_nonzero_exit(monkeypatch, capsys):
    from sysforge.primitives.kernel_safety import KernelFinding, SEV_ERROR
    monkeypatch.setattr(pacman_mod, "get_all_installed_packages", lambda: {})
    monkeypatch.setattr(pacman_mod, "get_foreign_packages", lambda: {})
    _patch_hw(monkeypatch, running_cfg={"CONFIG_MODULES": "y"}, audit=[
        KernelFinding(SEV_ERROR, "boot_kconfig:CONFIG_EXT4_FS",
                      "CONFIG_EXT4_FS is not enabled", "Set CONFIG_EXT4_FS=y",
                      is_brick=True)])

    rc = doctor.cmd_doctor_system(_make_args(hardware=True))
    err = capsys.readouterr().err
    assert "boot_kconfig:CONFIG_EXT4_FS" in err
    assert rc == 1


def test_cmd_doctor_hardware_clean_exit_zero(monkeypatch, capsys):
    monkeypatch.setattr(pacman_mod, "get_all_installed_packages", lambda: {})
    monkeypatch.setattr(pacman_mod, "get_foreign_packages", lambda: {})
    _patch_hw(monkeypatch, running_cfg=None)
    rc = doctor.cmd_doctor_system(_make_args(hardware=True))
    err = capsys.readouterr().err
    assert "no unsupported devices or boot-config gaps detected" in err
    assert rc == 0


def test_cmd_doctor_clean_package(tmp_path, monkeypatch, capsys):
    db = tmp_path / "local"
    db.mkdir()
    _mk_pkg(db, "cleanpkg", "1.0-1", depends=[], files=["usr/bin/cleanpkg"])
    installed = {"cleanpkg": "1.0-1"}

    monkeypatch.setattr(pacman_mod, "_LOCAL_DB_ROOT", db)
    monkeypatch.setattr(pacman_mod, "get_all_installed_packages", lambda: installed)
    monkeypatch.setattr(pacman_mod, "get_foreign_packages", lambda: {})
    # No .so in files → check_so_files never walks; no ldconfig/subprocess needed.
    monkeypatch.setattr(doctor, "_default_ldconfig_fn", lambda: "")

    args = _make_args(packages=["cleanpkg"])
    rc = doctor.cmd_doctor_pkg(args)
    err = capsys.readouterr().err
    # 2.6.1-F1: a clean package emits no per-package block; the axis clean
    # message covers it and the walk's results record the coverage.
    assert _walked(args) == ["cleanpkg"]
    assert "every target's depends are satisfied" in err
    # No findings → no Affected: line
    assert "Affected:" not in err
    assert rc == 0


def test_cmd_doctor_reports_missing_dep(tmp_path, monkeypatch, capsys):
    db = tmp_path / "local"
    db.mkdir()
    _mk_pkg(db, "brokenpkg", "1.0-1",
            depends=["missinglib>=2.0"], files=[])
    installed = {"brokenpkg": "1.0-1"}

    monkeypatch.setattr(pacman_mod, "_LOCAL_DB_ROOT", db)
    monkeypatch.setattr(pacman_mod, "get_all_installed_packages", lambda: installed)
    monkeypatch.setattr(pacman_mod, "get_foreign_packages", lambda: {})
    monkeypatch.setattr(doctor, "_default_ldconfig_fn", lambda: "")

    with patch("sysforge.primitives.run.subprocess.run",
               side_effect=_pacman_t_mock(["missinglib>=2.0"], 127)):
        rc = doctor.cmd_doctor_pkg(_make_args(packages=["brokenpkg"]))

    err = capsys.readouterr().err
    assert "brokenpkg" in err
    assert "abi:depends:brokenpkg" in err
    assert "missinglib" in err
    assert "Affected: brokenpkg [repo] (1)" in err
    assert rc == 1


def test_cmd_doctor_not_installed(tmp_path, monkeypatch, capsys):
    db = tmp_path / "local"
    db.mkdir()
    monkeypatch.setattr(pacman_mod, "_LOCAL_DB_ROOT", db)
    monkeypatch.setattr(pacman_mod, "get_all_installed_packages", lambda: {})
    monkeypatch.setattr(pacman_mod, "get_foreign_packages", lambda: {})
    monkeypatch.setattr(doctor, "_default_ldconfig_fn", lambda: "")

    rc = doctor.cmd_doctor_pkg(_make_args(packages=["ghost"]))
    err = capsys.readouterr().err
    assert "ghost" in err
    assert "not installed" in err
    assert rc == 1


def test_cmd_doctor_findings_only_hides_clean(tmp_path, monkeypatch, capsys):
    db = tmp_path / "local"
    db.mkdir()
    _mk_pkg(db, "cleanpkg", "1.0-1", depends=[], files=[])
    installed = {"cleanpkg": "1.0-1"}

    monkeypatch.setattr(pacman_mod, "_LOCAL_DB_ROOT", db)
    monkeypatch.setattr(pacman_mod, "get_all_installed_packages", lambda: installed)
    monkeypatch.setattr(pacman_mod, "get_foreign_packages", lambda: {})
    monkeypatch.setattr(doctor, "_default_ldconfig_fn", lambda: "")

    rc = doctor.cmd_doctor_pkg(_make_args(packages=["cleanpkg"], findings_only=True))
    err = capsys.readouterr().err
    # Clean package header suppressed
    assert "cleanpkg 1.0-1" not in err
    # Summary line still prints
    assert "Scanned" in err
    # No findings → no Affected: line even in quiet mode
    assert "Affected:" not in err
    assert rc == 0


def test_cmd_doctor_affected_line_lists_multiple_packages(tmp_path, monkeypatch, capsys):
    """Two broken targets → summary lists both with per-package counts."""
    db = tmp_path / "local"
    db.mkdir()
    _mk_pkg(db, "pkga", "1.0-1", depends=["missinga>=1"], files=[])
    _mk_pkg(db, "pkgb", "1.0-1", depends=["missingb>=1"], files=[])
    installed = {"pkga": "1.0-1", "pkgb": "1.0-1"}

    monkeypatch.setattr(pacman_mod, "_LOCAL_DB_ROOT", db)
    monkeypatch.setattr(pacman_mod, "get_all_installed_packages", lambda: installed)
    monkeypatch.setattr(pacman_mod, "get_foreign_packages", lambda: {})
    monkeypatch.setattr(doctor, "_default_ldconfig_fn", lambda: "")

    def fake_pacman_t(cmd, **_kw):
        # cmd = ["pacman", "-T", *pkg_specs] — echo the spec back as "missing"
        r = MagicMock()
        r.stdout = "\n".join(cmd[2:]) + "\n"
        r.stderr = ""
        r.returncode = 127
        return r

    with patch("sysforge.primitives.run.subprocess.run", side_effect=fake_pacman_t):
        rc = doctor.cmd_doctor_pkg(_make_args(packages=["pkga", "pkgb"]))

    err = capsys.readouterr().err
    assert "Affected: pkga [repo] (1), pkgb [repo] (1)" in err
    assert rc == 1


def test_cmd_doctor_affected_line_tags_mixed_origins(tmp_path, monkeypatch, capsys):
    """
    Affected summary tags [aur] for foreign and [repo] for native packages.
    Foreign packages with build_state entries get [aur]; foreign without an
    entry get [aur][untracked] (C3).
    """
    db = tmp_path / "local"
    db.mkdir()
    _mk_pkg(db, "nativepkg", "1.0-1", depends=["missinga>=1"], files=[])
    _mk_pkg(db, "foreignpkg", "1.0-1", depends=["missingb>=1"], files=[])
    installed = {"nativepkg": "1.0-1", "foreignpkg": "1.0-1"}
    foreign = {"foreignpkg": "1.0-1"}

    monkeypatch.setattr(pacman_mod, "_LOCAL_DB_ROOT", db)
    monkeypatch.setattr(pacman_mod, "get_all_installed_packages", lambda: installed)
    monkeypatch.setattr(pacman_mod, "get_foreign_packages", lambda: foreign)
    monkeypatch.setattr(doctor, "_default_ldconfig_fn", lambda: "")
    # Treat foreignpkg as build_state-tracked so the [untracked] tag is suppressed.
    from sysforge.primitives import build_state as _bs_mod
    monkeypatch.setattr(_bs_mod.BuildState, "all_packages",
                        lambda self: {"foreignpkg": {}})

    def fake_pacman_t(cmd, **_kw):
        r = MagicMock()
        r.stdout = "\n".join(cmd[2:]) + "\n"
        r.returncode = 127
        return r

    with patch("sysforge.primitives.run.subprocess.run", side_effect=fake_pacman_t):
        doctor.cmd_doctor_pkg(_make_args(packages=["nativepkg", "foreignpkg"]))

    err = capsys.readouterr().err
    assert "nativepkg 1.0-1 [repo]" in err
    assert "foreignpkg 1.0-1 [aur]" in err
    assert "Affected: nativepkg [repo] (1), foreignpkg [aur] (1)" in err


def test_cmd_doctor_not_installed_header_has_no_tag(tmp_path, monkeypatch, capsys):
    """A not-installed root reads '(not installed)' with no origin tag."""
    db = tmp_path / "local"
    db.mkdir()
    monkeypatch.setattr(pacman_mod, "_LOCAL_DB_ROOT", db)
    monkeypatch.setattr(pacman_mod, "get_all_installed_packages", lambda: {})
    monkeypatch.setattr(pacman_mod, "get_foreign_packages", lambda: {})
    monkeypatch.setattr(doctor, "_default_ldconfig_fn", lambda: "")

    doctor.cmd_doctor_pkg(_make_args(packages=["ghost"]))
    err = capsys.readouterr().err
    assert "ghost (not installed)" in err
    assert "[repo]" not in err
    assert "[aur]" not in err


def test_cmd_doctor_output_goes_through_log_ui(tmp_path, monkeypatch, capsys):
    """Doctor report lines flow through log.ui → stderr, not stdout."""
    db = tmp_path / "local"
    db.mkdir()
    _mk_pkg(db, "cleanpkg", "1.0-1", depends=[], files=[])
    installed = {"cleanpkg": "1.0-1"}

    monkeypatch.setattr(pacman_mod, "_LOCAL_DB_ROOT", db)
    monkeypatch.setattr(pacman_mod, "get_all_installed_packages", lambda: installed)
    monkeypatch.setattr(pacman_mod, "get_foreign_packages", lambda: {})
    monkeypatch.setattr(doctor, "_default_ldconfig_fn", lambda: "")

    doctor.cmd_doctor_pkg(_make_args(packages=["cleanpkg"]))
    captured = capsys.readouterr()

    assert captured.out == ""
    # 2.6.1-F1: grouped rendering groups *findings*, so a clean package gets no
    # per-package block — the axis's clean message plus the scan count cover it.
    assert "every target's depends are satisfied" in captured.err
    # The name still appears in the progress line, which is not the report;
    # what must be absent is a per-package findings block.
    assert "cleanpkg 1.0-1" not in captured.err
    assert "Scanned 1 package(s)" in captured.err


# ---------------------------------------------------------------------------
# _suggestion_remediation — text for the "owner installed, no candidate" case
# (was _print_report's inline branch before the 2.6.1-F1 renderer split)
# ---------------------------------------------------------------------------

def test_installed_owner_remediation_does_not_advise_ldconfig():
    """When every owning package is already installed (empty candidate list),
    the soname is provably absent from every dir ldconfig scans, so `sudo
    ldconfig` cannot fix it (2.1.0-B18). The advice must name the real
    remedies (files-db refresh / rebuild), not ldconfig."""
    text = doctor._suggestion_remediation(doctor.SUGGEST_KIND_INSTALL, [])
    # The dep-issue label legitimately says "not found in ldconfig"; the defect
    # is advising the `sudo ldconfig` *command*, which cannot help here.
    assert "sudo ldconfig" not in text
    assert "pacman -Fy" in text
    assert "rebuild" in text


# ---------------------------------------------------------------------------
# _collect_suggestions — soname extraction from depends + ABI issues
# ---------------------------------------------------------------------------

def test_collect_suggestions_depends_soname(monkeypatch):
    calls: list[tuple[str, bool]] = []

    def fake_suggest(entry, *, lib32=False, run_fn=None, installed_names=None):
        calls.append((entry, lib32))
        return ["core/libcap"]

    monkeypatch.setattr(doctor, "suggest_for_soname", fake_suggest)

    issue = "soname not found in ldconfig: libcap.so=2"
    out = doctor._collect_suggestions("somepkg", [issue], [])

    assert out == {issue: (doctor.SUGGEST_KIND_INSTALL, ["core/libcap"])}
    assert calls == [("libcap.so=2", False)]


def test_collect_suggestions_lib32_context(monkeypatch):
    calls: list[tuple[str, bool]] = []

    def fake_suggest(entry, *, lib32=False, run_fn=None, installed_names=None):
        calls.append((entry, lib32))
        return ["multilib/lib32-foo"]

    monkeypatch.setattr(doctor, "suggest_for_soname", fake_suggest)

    issue = "soname not found in ldconfig: libfoo.so=3"
    out = doctor._collect_suggestions("lib32-somepkg", [issue], [])

    assert out == {issue: (doctor.SUGGEST_KIND_INSTALL, ["multilib/lib32-foo"])}
    assert calls == [("libfoo.so=3", True)]


def test_collect_suggestions_abi_missing_needed(monkeypatch):
    def fake_suggest(entry, *, lib32=False, run_fn=None, installed_names=None):
        assert entry == "libbar.so.5"
        return ["extra/bar"]

    monkeypatch.setattr(doctor, "suggest_for_soname", fake_suggest)

    issue = (
        "libsomething.so.1: NEEDED lib 'libbar.so.5' not found in "
        "ldconfig cache — may not be installed or ldconfig not yet run"
    )
    out = doctor._collect_suggestions("somepkg", [], [issue])
    assert out == {issue: (doctor.SUGGEST_KIND_INSTALL, ["extra/bar"])}


def test_collect_suggestions_skips_unparseable_issues(monkeypatch):
    """A plain `unsatisfied dep:` line isn't sent to pacman -F."""
    sent = []

    def fake_suggest(entry, *, lib32=False, run_fn=None, installed_names=None):
        sent.append(entry)
        return []

    monkeypatch.setattr(doctor, "suggest_for_soname", fake_suggest)

    dep_issue = "unsatisfied dep: glibc>=2.40"
    out = doctor._collect_suggestions("somepkg", [dep_issue], [])

    assert out == {}
    assert sent == []


def test_collect_suggestions_abi_undef_versioned_symbol(monkeypatch):
    """
    For an `undefined versioned symbol` issue, enumerate the broken .so's
    NEEDED sonames and return the packages owning them (deduped).
    """
    monkeypatch.setattr(
        doctor, "needed_sonames",
        lambda path: ["libstdc++.so.6", "libc.so.6"],
    )

    calls: list[tuple[str, bool]] = []

    def fake_suggest(entry, *, lib32=False, run_fn=None, installed_names=None):
        calls.append((entry, lib32))
        return {"libstdc++.so.6": ["core/gcc-libs"],
                "libc.so.6": ["core/glibc"]}[entry]

    monkeypatch.setattr(doctor, "suggest_for_soname", fake_suggest)

    issue = (
        "libbroken.so.1: undefined versioned symbol not found in any "
        "NEEDED lib: sym@FOO_2.0"
    )
    so_path = Path("/usr/lib/libbroken.so.1")
    out = doctor._collect_suggestions(
        "somepkg", [], [issue], so_paths=[so_path],
    )
    assert out == {
        issue: (doctor.SUGGEST_KIND_ABI_DRIFT, ["core/gcc-libs", "core/glibc"])
    }
    assert calls == [("libstdc++.so.6", False), ("libc.so.6", False)]


def test_collect_suggestions_abi_undef_no_so_path_skipped(monkeypatch):
    """If the broken .so isn't in so_paths we can't enumerate NEEDED libs."""
    monkeypatch.setattr(
        doctor, "needed_sonames",
        lambda path: (_ for _ in ()).throw(AssertionError("should not run")),
    )
    issue = (
        "libbroken.so.1: undefined versioned symbol not found in any "
        "NEEDED lib: sym@FOO_2.0"
    )
    out = doctor._collect_suggestions("somepkg", [], [issue], so_paths=[])
    assert out == {}


def test_collect_suggestions_cache_dedupes_repeat_sonames(monkeypatch):
    """
    When the same soname is referenced by multiple issues (and across
    multiple _collect_suggestions calls sharing a cache) it should only
    hit suggest_for_soname once per (soname, lib32, filter_installed) key.
    """
    monkeypatch.setattr(
        doctor, "needed_sonames",
        lambda path: ["libc.so.6", "libstdc++.so.6"],
    )

    calls: list[str] = []

    def fake_suggest(entry, *, lib32=False, run_fn=None, installed_names=None):
        calls.append(entry)
        return {
            "libfoo.so.1": ["core/foo"],
            "libc.so.6": ["core/glibc"],
            "libstdc++.so.6": ["core/gcc-libs"],
        }[entry]

    monkeypatch.setattr(doctor, "suggest_for_soname", fake_suggest)

    dep_issue = "libfoo.so.1: soname not found in ldconfig: libfoo.so.1"
    abi_needed = (
        "/usr/lib/libbroken.so.1: NEEDED lib 'libfoo.so.1' "
        "not found in ldconfig cache (…)"
    )
    abi_undef = (
        "libbroken.so.1: undefined versioned symbol not found in any "
        "NEEDED lib: sym@FOO_2.0"
    )
    so_path = Path("/usr/lib/libbroken.so.1")

    cache: dict[tuple[str, bool, bool], list[str]] = {}
    doctor._collect_suggestions(
        "pkg-a", [dep_issue], [abi_needed, abi_undef],
        so_paths=[so_path], cache=cache,
    )
    # Second package surfaces the same sonames — must not re-query.
    doctor._collect_suggestions(
        "pkg-b", [dep_issue], [abi_needed, abi_undef],
        so_paths=[so_path], cache=cache,
    )

    assert sorted(calls) == ["libc.so.6", "libfoo.so.1", "libstdc++.so.6"]
    # Install-kind lookups (dep_issue, abi_needed) get filter_installed=True;
    # abi_undef enumerates NEEDED libs with filter_installed=False.
    assert cache[("libfoo.so.1", False, True)] == ["core/foo"]
    assert cache[("libc.so.6", False, False)] == ["core/glibc"]
    assert cache[("libstdc++.so.6", False, False)] == ["core/gcc-libs"]


# ---------------------------------------------------------------------------
# A1: installed_names filter + abi_drift partition + FS fallback
# ---------------------------------------------------------------------------

def test_collect_suggestions_filters_installed_for_install_kind(monkeypatch):
    """An install candidate that's already installed should be filtered out."""
    seen_kwargs: dict[str, set[str] | None] = {}

    def fake_suggest(entry, *, lib32=False, run_fn=None, installed_names=None):
        seen_kwargs["installed_names"] = installed_names
        # Real suggest_for_soname would filter; mimic it here.
        cands = ["core/glib2"]
        if installed_names:
            cands = [c for c in cands
                     if c.split("/", 1)[-1] not in installed_names]
        return cands

    monkeypatch.setattr(doctor, "suggest_for_soname", fake_suggest)

    issue = "soname not found in ldconfig: libglib-2.0.so=0"
    out = doctor._collect_suggestions(
        "somepkg", [issue], [],
        installed_names={"glib2"},
    )

    assert seen_kwargs["installed_names"] == {"glib2"}
    assert out == {issue: (doctor.SUGGEST_KIND_INSTALL, [])}


def test_collect_suggestions_partitions_drift_into_rebuild(monkeypatch):
    """
    For an undefined-versioned-symbol finding, candidates that are already
    installed get the REBUILD kind; candidates not installed retain INSTALL
    kind on a separate dict key.
    """
    monkeypatch.setattr(
        doctor, "needed_sonames",
        lambda path: ["libfoo.so.1", "libnew.so.2"],
    )

    def fake_suggest(entry, *, lib32=False, run_fn=None, installed_names=None):
        return {
            "libfoo.so.1": ["core/foo"],   # installed → rebuild
            "libnew.so.2": ["extra/new"],  # not installed → install
        }[entry]

    monkeypatch.setattr(doctor, "suggest_for_soname", fake_suggest)

    issue = (
        "libbroken.so.1: undefined versioned symbol not found in any "
        "NEEDED lib: sym@FOO_2.0"
    )
    so_path = Path("/usr/lib/libbroken.so.1")
    out = doctor._collect_suggestions(
        "somepkg", [], [issue], so_paths=[so_path],
        installed_names={"foo"},
    )

    rebuild_key = issue
    install_key = f"{issue} [missing source]"
    assert out[rebuild_key] == (doctor.SUGGEST_KIND_REBUILD, ["core/foo"])
    assert out[install_key] == (doctor.SUGGEST_KIND_INSTALL, ["extra/new"])


def test_collect_suggestions_drift_all_installed_no_install_entry(monkeypatch):
    """When every drift candidate is installed, only a rebuild entry appears."""
    monkeypatch.setattr(doctor, "needed_sonames", lambda path: ["libfoo.so.1"])

    def fake_suggest(entry, *, lib32=False, run_fn=None, installed_names=None):
        return ["core/foo"]

    monkeypatch.setattr(doctor, "suggest_for_soname", fake_suggest)

    issue = (
        "libbroken.so.1: undefined versioned symbol not found in any "
        "NEEDED lib: sym@FOO_2.0"
    )
    out = doctor._collect_suggestions(
        "somepkg", [], [issue], so_paths=[Path("/usr/lib/libbroken.so.1")],
        installed_names={"foo"},
    )
    assert out == {issue: (doctor.SUGGEST_KIND_REBUILD, ["core/foo"])}


def test_check_depends_filesystem_fallback_when_ldconfig_stale(monkeypatch):
    """
    Soname missing from the ldconfig set but present in the filesystem set
    is treated as satisfied — masks /etc/ld.so.cache lag immediately after
    install. (Overrides conftest's empty-set patch.)
    """
    from sysforge.primitives import dep_analysis as da
    monkeypatch.setattr(
        da, "_filesystem_soname_set",
        lambda lib32=False: frozenset({"libfresh.so.1"}),
    )
    issues = doctor._check_depends(["libfresh.so=1"], set())
    assert issues == []


# ---------------------------------------------------------------------------
# cmd_doctor --suggest — end-to-end rendering + stale-db path
# ---------------------------------------------------------------------------

def test_cmd_doctor_suggest_renders_candidate_line(tmp_path, monkeypatch, capsys):
    db = tmp_path / "local"
    db.mkdir()
    _mk_pkg(db, "brokenpkg", "1.0-1",
            depends=["libmissing.so=3"], files=[])
    installed = {"brokenpkg": "1.0-1"}

    monkeypatch.setattr(pacman_mod, "_LOCAL_DB_ROOT", db)
    monkeypatch.setattr(pacman_mod, "get_all_installed_packages", lambda: installed)
    monkeypatch.setattr(pacman_mod, "get_foreign_packages", lambda: {})
    monkeypatch.setattr(doctor, "_default_ldconfig_fn", lambda: "")
    monkeypatch.setattr(doctor, "files_db_present", lambda: True)
    monkeypatch.setattr(
        doctor, "suggest_for_soname",
        lambda entry, *, lib32=False, run_fn=None, installed_names=None: ["core/missinglib"],
    )

    rc = doctor.cmd_doctor_pkg(_make_args(packages=["brokenpkg"], suggest=True))
    err = capsys.readouterr().err

    assert "soname not found in ldconfig: libmissing.so=3" in err
    assert "→ install candidate: core/missinglib" in err
    assert rc == 1


def test_cmd_doctor_suggest_no_candidate_line(tmp_path, monkeypatch, capsys):
    """
    Empty install candidate list — every plausible owner was filtered out
    by the installed_names check (the reported bug: doctor used to
    re-recommend installing already-installed packages). The user-facing
    line points at the files-db/rebuild remedies — never `sudo ldconfig`,
    which cannot help once the soname is off the search path (2.1.0-B18).
    """
    db = tmp_path / "local"
    db.mkdir()
    _mk_pkg(db, "brokenpkg", "1.0-1",
            depends=["libghost.so=99"], files=[])
    installed = {"brokenpkg": "1.0-1"}

    monkeypatch.setattr(pacman_mod, "_LOCAL_DB_ROOT", db)
    monkeypatch.setattr(pacman_mod, "get_all_installed_packages", lambda: installed)
    monkeypatch.setattr(pacman_mod, "get_foreign_packages", lambda: {})
    monkeypatch.setattr(doctor, "_default_ldconfig_fn", lambda: "")
    monkeypatch.setattr(doctor, "files_db_present", lambda: True)
    monkeypatch.setattr(
        doctor, "suggest_for_soname",
        lambda entry, *, lib32=False, run_fn=None, installed_names=None: [],
    )

    doctor.cmd_doctor_pkg(_make_args(packages=["brokenpkg"], suggest=True))
    err = capsys.readouterr().err

    assert "owner installed but soname absent" in err
    assert "sudo pacman -Fy" in err
    assert "sudo ldconfig" not in err


def test_cmd_doctor_suggest_warns_on_stale_files_db(tmp_path, monkeypatch, capsys):
    """--suggest without a synced files db warns and skips lookups."""
    db = tmp_path / "local"
    db.mkdir()
    _mk_pkg(db, "brokenpkg", "1.0-1",
            depends=["libmissing.so=3"], files=[])
    installed = {"brokenpkg": "1.0-1"}

    monkeypatch.setattr(pacman_mod, "_LOCAL_DB_ROOT", db)
    monkeypatch.setattr(pacman_mod, "get_all_installed_packages", lambda: installed)
    monkeypatch.setattr(pacman_mod, "get_foreign_packages", lambda: {})
    monkeypatch.setattr(doctor, "_default_ldconfig_fn", lambda: "")
    monkeypatch.setattr(doctor, "files_db_present", lambda: False)

    # Assert the lookup primitive is never called.
    def fail_if_called(*_a, **_kw):
        raise AssertionError("suggest_for_soname must not run when db is stale")
    monkeypatch.setattr(doctor, "suggest_for_soname", fail_if_called)

    rc = doctor.cmd_doctor_pkg(_make_args(packages=["brokenpkg"], suggest=True))
    err = capsys.readouterr().err

    # Issue still reported; no candidate line; exit code unchanged.
    assert "soname not found in ldconfig: libmissing.so=3" in err
    assert "→ install candidate" not in err
    assert "→ ABI-drift candidate" not in err
    assert rc == 1


def test_cmd_doctor_suggest_summary_rollup(tmp_path, monkeypatch, capsys):
    """--suggest emits a per-pkg group *and* a deduped global line at the end."""
    db = tmp_path / "local"
    db.mkdir()
    _mk_pkg(db, "pkga", "1.0-1", depends=["libshared.so=1"], files=[])
    _mk_pkg(db, "pkgb", "1.0-1", depends=["libshared.so=1", "libuniq.so=2"],
            files=[])
    installed = {"pkga": "1.0-1", "pkgb": "1.0-1"}

    monkeypatch.setattr(pacman_mod, "_LOCAL_DB_ROOT", db)
    monkeypatch.setattr(pacman_mod, "get_all_installed_packages", lambda: installed)
    monkeypatch.setattr(pacman_mod, "get_foreign_packages", lambda: {})
    monkeypatch.setattr(doctor, "_default_ldconfig_fn", lambda: "")
    monkeypatch.setattr(doctor, "files_db_present", lambda: True)
    monkeypatch.setattr(
        doctor, "suggest_for_soname",
        lambda entry, *, lib32=False, run_fn=None, installed_names=None: {
            "libshared.so=1": ["core/shared"],
            "libuniq.so=2": ["extra/uniq"],
        }.get(entry, []),
    )

    doctor.cmd_doctor_pkg(_make_args(packages=["pkga", "pkgb"], suggest=True))
    err = capsys.readouterr().err

    # Grouped per-pkg lines, preserving per-pkg order
    assert "Suggestions:" in err
    assert "  pkga: install: core/shared" in err
    assert "  pkgb: install: core/shared, extra/uniq" in err
    # Deduped global install line — core/shared appears once
    assert "Install candidates: core/shared, extra/uniq" in err
    # No ABI-drift findings in this test
    assert "ABI-drift candidates" not in err


def test_cmd_doctor_suggest_abi_drift_summary(tmp_path, monkeypatch, capsys):
    """
    An `undefined versioned symbol` finding whose candidate owner is an
    installed *repo* package lands in the REPO_REBUILD bucket — both per-issue
    and in the end-of-run summary — kept separate from install candidates and
    from the actionable foreign-rebuild list.
    """
    db = tmp_path / "local"
    db.mkdir()
    so_rel = "usr/lib/libbroken.so.1"
    _mk_pkg(db, "driftpkg", "1.0-1", depends=[], files=[so_rel])
    # glibc is installed — every real system has it. Since glibc is a repo
    # package (not foreign), the partition routes it to REPO_REBUILD.
    installed = {"driftpkg": "1.0-1", "glibc": "2.40-1"}

    abs_so = tmp_path / so_rel
    abs_so.parent.mkdir(parents=True, exist_ok=True)
    abs_so.write_bytes(b"")

    abi_issue = (
        "libbroken.so.1: undefined versioned symbol not found in any "
        "NEEDED lib: sym@FOO_2.0"
    )

    monkeypatch.setattr(pacman_mod, "_LOCAL_DB_ROOT", db)
    monkeypatch.setattr(pacman_mod, "get_all_installed_packages", lambda: installed)
    monkeypatch.setattr(pacman_mod, "get_foreign_packages", lambda: {})
    monkeypatch.setattr(doctor, "_default_ldconfig_fn", lambda: "")
    monkeypatch.setattr(doctor, "files_db_present", lambda: True)
    monkeypatch.setattr(doctor, "check_so_files", lambda so_paths, **_kw: [abi_issue])
    monkeypatch.setattr(doctor, "needed_sonames", lambda p: ["libc.so.6"])
    monkeypatch.setattr(
        doctor, "suggest_for_soname",
        lambda entry, *, lib32=False, run_fn=None, installed_names=None: ["core/glibc"],
    )
    # doctor uses file_root = Path("/"), so point _shared_libs at our fake.
    monkeypatch.setattr(
        doctor, "_shared_libs",
        lambda elfs: [abs_so],
    )

    rc = doctor.cmd_doctor_pkg(_make_args(packages=["driftpkg"], suggest=True))
    err = capsys.readouterr().err

    assert "→ repo rebuild candidate (await repo update): core/glibc" in err
    # End-of-run summary
    assert "driftpkg: repo-rebuild: core/glibc" in err
    assert (
        "Repo packages with ABI drift "
        "(await repo update or `sudo pacman -S` to reinstall): core/glibc"
        in err
    )
    # Repo packages must not show up in the actionable foreign-rebuild list.
    assert "Rebuild candidates (foreign; ABI drift):" not in err
    # No install line because the candidate was reclassified as repo-rebuild.
    assert "Install candidates:" not in err
    assert "ABI-drift candidates" not in err
    assert rc == 1


def test_cmd_doctor_suggest_abi_drift_foreign_stays_actionable(
    tmp_path, monkeypatch, capsys,
):
    """
    An `undefined versioned symbol` finding whose candidate owner is an
    installed *foreign* (locally built) package lands in the actionable
    REBUILD bucket — distinct from the REPO_REBUILD informational bucket.
    """
    db = tmp_path / "local"
    db.mkdir()
    so_rel = "usr/lib/libbroken.so.1"
    _mk_pkg(db, "driftpkg", "1.0-1", depends=[], files=[so_rel])
    _mk_pkg(db, "libfoo-git", "1.0-1", depends=[], files=[])
    installed = {"driftpkg": "1.0-1", "libfoo-git": "1.0-1"}

    abs_so = tmp_path / so_rel
    abs_so.parent.mkdir(parents=True, exist_ok=True)
    abs_so.write_bytes(b"")

    abi_issue = (
        "libbroken.so.1: undefined versioned symbol not found in any "
        "NEEDED lib: sym@FOO_2.0"
    )

    monkeypatch.setattr(pacman_mod, "_LOCAL_DB_ROOT", db)
    monkeypatch.setattr(pacman_mod, "get_all_installed_packages", lambda: installed)
    monkeypatch.setattr(
        pacman_mod, "get_foreign_packages",
        lambda: {"libfoo-git": "1.0-1"},
    )
    monkeypatch.setattr(doctor, "_default_ldconfig_fn", lambda: "")
    monkeypatch.setattr(doctor, "files_db_present", lambda: True)
    monkeypatch.setattr(doctor, "check_so_files", lambda so_paths, **_kw: [abi_issue])
    monkeypatch.setattr(doctor, "needed_sonames", lambda p: ["libfoo.so.1"])
    monkeypatch.setattr(
        doctor, "suggest_for_soname",
        lambda entry, *, lib32=False, run_fn=None, installed_names=None: ["libfoo-git"],
    )
    monkeypatch.setattr(
        doctor, "_shared_libs",
        lambda elfs: [abs_so],
    )

    rc = doctor.cmd_doctor_pkg(_make_args(packages=["driftpkg"], suggest=True))
    err = capsys.readouterr().err

    assert "→ rebuild candidate: libfoo-git" in err
    assert "driftpkg: rebuild: libfoo-git" in err
    assert "Rebuild candidates (foreign; ABI drift): libfoo-git" in err
    # The repo line must not appear when nothing is in that bucket.
    assert "Repo packages with ABI drift" not in err
    assert rc == 1


def test_collect_suggestions_partitions_foreign_vs_repo(monkeypatch):
    """
    When `foreign` is supplied, an undefined-symbol finding splits into:
      * installed AND foreign  → SUGGEST_KIND_REBUILD
      * installed AND non-foreign → SUGGEST_KIND_REPO_REBUILD
      * not installed → SUGGEST_KIND_INSTALL
    Each lands on a distinct dict key so all three render in the per-package
    suggestions output.
    """
    monkeypatch.setattr(
        doctor, "needed_sonames",
        lambda path: ["libfoo.so.1", "libglibc.so.6", "libnew.so.2"],
    )

    def fake_suggest(entry, *, lib32=False, run_fn=None, installed_names=None):
        return {
            "libfoo.so.1": ["aur/libfoo-git"],   # installed + foreign
            "libglibc.so.6": ["core/glibc"],     # installed + repo
            "libnew.so.2": ["extra/new"],        # not installed
        }[entry]

    monkeypatch.setattr(doctor, "suggest_for_soname", fake_suggest)

    issue = (
        "libbroken.so.1: undefined versioned symbol not found in any "
        "NEEDED lib: sym@FOO_2.0"
    )
    out = doctor._collect_suggestions(
        "somepkg", [], [issue], so_paths=[Path("/usr/lib/libbroken.so.1")],
        installed_names={"libfoo-git", "glibc"},
        foreign={"libfoo-git"},
    )

    rebuild_key = issue
    repo_key = f"{issue} [repo]"
    install_key = f"{issue} [missing source]"
    assert out[rebuild_key] == (
        doctor.SUGGEST_KIND_REBUILD, ["aur/libfoo-git"]
    )
    assert out[repo_key] == (
        doctor.SUGGEST_KIND_REPO_REBUILD, ["core/glibc"]
    )
    assert out[install_key] == (
        doctor.SUGGEST_KIND_INSTALL, ["extra/new"]
    )


def test_cmd_doctor_abi_check_skipped_for_vendored_package(
    tmp_path, monkeypatch, capsys,
):
    """
    Packages in abi_check's bundled-binary skip list (`steam` etc.) have
    their ABI pass suppressed with an explanatory one-liner. Depends check
    still runs, and a failing depends is still reported.
    """
    db = tmp_path / "local"
    db.mkdir()
    # Steam with a broken depends — depends issue must still surface.
    _mk_pkg(db, "steam", "1.0-1",
            depends=["libmissing.so=9"], files=["usr/lib/steam/libvendored.so"])
    installed = {"steam": "1.0-1"}

    monkeypatch.setattr(pacman_mod, "_LOCAL_DB_ROOT", db)
    monkeypatch.setattr(pacman_mod, "get_all_installed_packages", lambda: installed)
    monkeypatch.setattr(pacman_mod, "get_foreign_packages", lambda: {})
    monkeypatch.setattr(doctor, "_default_ldconfig_fn", lambda: "")

    # check_so_files must NOT be invoked for steam.
    def fail_if_called(*_a, **_kw):
        raise AssertionError("check_so_files must be skipped for steam")
    monkeypatch.setattr(doctor, "check_so_files", fail_if_called)

    rc = doctor.cmd_doctor_pkg(_make_args(packages=["steam"]))
    err = capsys.readouterr().err

    assert "ABI check skipped: vendored prebuilt binaries" in err
    assert "abi:depends:" in err
    assert "libmissing.so=9" in err
    assert rc == 1


def test_cmd_doctor_all_covers_repo_packages(tmp_path, monkeypatch, capsys):
    """--all scans every installed package (pacman -Q), not just foreign (pacman -Qm)."""
    db = tmp_path / "local"
    db.mkdir()
    # A repo package (not foreign) with a broken dep — must be scanned under --all.
    _mk_pkg(db, "steam", "1.0-1", depends=["missinglib>=1"], files=[])
    installed = {"steam": "1.0-1"}
    foreign: dict[str, str] = {}  # empty — steam is a repo package

    monkeypatch.setattr(pacman_mod, "_LOCAL_DB_ROOT", db)
    monkeypatch.setattr(pacman_mod, "get_all_installed_packages", lambda: installed)
    monkeypatch.setattr(pacman_mod, "get_foreign_packages", lambda: foreign)
    monkeypatch.setattr(doctor, "_default_ldconfig_fn", lambda: "")
    _patch_axes_clean(monkeypatch)  # --all also runs system axes; keep them quiet

    with patch("sysforge.primitives.run.subprocess.run",
               side_effect=_pacman_t_mock(["missinglib>=1"], 127)):
        rc = doctor.cmd_doctor_pkg(_make_args(all=True))

    err = capsys.readouterr().err
    assert "steam" in err
    assert "Affected: steam [repo] (1)" in err
    assert rc == 1


def test_cmd_doctor_untracked_foreign_gets_untracked_tag(tmp_path, monkeypatch, capsys):
    """C3: foreign package with no build_state entry → [aur][untracked] tag."""
    db = tmp_path / "local"
    db.mkdir()
    _mk_pkg(db, "wildpkg", "1.0-1", depends=[], files=[])
    installed = {"wildpkg": "1.0-1"}
    foreign = {"wildpkg": "1.0-1"}

    monkeypatch.setattr(pacman_mod, "_LOCAL_DB_ROOT", db)
    monkeypatch.setattr(pacman_mod, "get_all_installed_packages", lambda: installed)
    monkeypatch.setattr(pacman_mod, "get_foreign_packages", lambda: foreign)
    monkeypatch.setattr(doctor, "_default_ldconfig_fn", lambda: "")
    from sysforge.primitives import build_state as _bs_mod
    monkeypatch.setattr(_bs_mod.BuildState, "all_packages", lambda self: {})

    args = _make_args(packages=["wildpkg"])
    doctor.cmd_doctor_pkg(args)
    # wildpkg is clean, so it renders no block (2.6.1-F1) — assert the origin
    # tag on the walk's structured result instead.
    walk = args._abi_walk
    assert [r.origin for r in walk.results] == ["[aur][untracked]"]


def test_cmd_doctor_all_includes_foreign_and_native(tmp_path, monkeypatch, capsys):
    """--all includes both foreign and non-foreign packages."""
    db = tmp_path / "local"
    db.mkdir()
    _mk_pkg(db, "nativepkg", "1.0-1", depends=[], files=[])
    _mk_pkg(db, "foreignpkg", "1.0-1", depends=[], files=[])
    installed = {"nativepkg": "1.0-1", "foreignpkg": "1.0-1"}
    foreign = {"foreignpkg": "1.0-1"}

    monkeypatch.setattr(pacman_mod, "_LOCAL_DB_ROOT", db)
    monkeypatch.setattr(pacman_mod, "get_all_installed_packages", lambda: installed)
    monkeypatch.setattr(pacman_mod, "get_foreign_packages", lambda: foreign)
    monkeypatch.setattr(doctor, "_default_ldconfig_fn", lambda: "")
    _patch_axes_clean(monkeypatch)  # --all also runs system axes; keep them quiet
    # Treat foreignpkg as build_state-tracked so the bare [aur] tag survives.
    from sysforge.primitives import build_state as _bs_mod
    monkeypatch.setattr(_bs_mod.BuildState, "all_packages",
                        lambda self: {"foreignpkg": {}})

    args = _make_args(all=True)
    doctor.cmd_doctor_pkg(args)
    assert set(_walked(args)) == {"nativepkg", "foreignpkg"}


def test_cmd_doctor_repo_excludes_foreign(tmp_path, monkeypatch, capsys):
    """--repo walks only non-foreign packages; foreign pkgs must not appear."""
    db = tmp_path / "local"
    db.mkdir()
    _mk_pkg(db, "nativepkg", "1.0-1", depends=[], files=[])
    _mk_pkg(db, "foreignpkg", "1.0-1", depends=[], files=[])
    installed = {"nativepkg": "1.0-1", "foreignpkg": "1.0-1"}
    foreign = {"foreignpkg": "1.0-1"}

    monkeypatch.setattr(pacman_mod, "_LOCAL_DB_ROOT", db)
    monkeypatch.setattr(pacman_mod, "get_all_installed_packages", lambda: installed)
    monkeypatch.setattr(pacman_mod, "get_foreign_packages", lambda: foreign)
    monkeypatch.setattr(doctor, "_default_ldconfig_fn", lambda: "")

    args = _make_args(repo=True)
    doctor.cmd_doctor_pkg(args)
    assert _walked(args) == ["nativepkg"]


# ---------------------------------------------------------------------------
# pacman local-db helpers used by doctor
# ---------------------------------------------------------------------------

def test_collect_hook_findings_reports_missing_and_stale(monkeypatch):
    from sysforge.primitives import pacman_hooks

    a_missing = pacman_hooks.HookArtifact(
        pacman_hooks.HOOK_DEST_DIR / "sysforge-kernel.hook", b"k", 0o644)
    a_stale = pacman_hooks.HookArtifact(
        pacman_hooks.HOOK_DEST_DIR / "sysforge-buildstate.hook", b"b", 0o644)
    a_ok = pacman_hooks.HookArtifact(
        pacman_hooks.HOOK_DEST_DIR / "sysforge-toolchain.hook", b"t", 0o644)
    monkeypatch.setattr(pacman_hooks, "diff_status", lambda: [
        (a_missing, pacman_hooks.STATE_MISSING),
        (a_stale, pacman_hooks.STATE_STALE),
        (a_ok, pacman_hooks.STATE_OK),
    ])

    findings = doctor._collect_hook_findings()
    ids = {f.check_id for f in findings}
    assert ids == {"hook_missing:sysforge-kernel.hook",
                   "hook_stale:sysforge-buildstate.hook"}
    assert all(f.severity == "warn" for f in findings)
    assert all("sysforge setup" in f.remediation for f in findings)


def test_collect_hook_findings_clean(monkeypatch):
    from sysforge.primitives import pacman_hooks

    a_ok = pacman_hooks.HookArtifact(
        pacman_hooks.HOOK_DEST_DIR / "sysforge-kernel.hook", b"k", 0o644)
    monkeypatch.setattr(pacman_hooks, "diff_status",
                        lambda: [(a_ok, pacman_hooks.STATE_OK)])
    assert doctor._collect_hook_findings() == []


def test_pacman_get_package_files_filters_dirs(tmp_path):
    _mk_pkg(tmp_path, "foo", "1.0-1",
            files=["usr/", "usr/bin/", "usr/bin/foo", "usr/lib/libfoo.so.1"])
    files = pacman_mod.get_package_files("foo", root=tmp_path)
    assert "usr/bin/foo" in files
    assert "usr/lib/libfoo.so.1" in files
    # Directory entries dropped
    assert "usr/" not in files
    assert "usr/bin/" not in files


def test_pacman_get_package_depends_parses_section(tmp_path):
    _mk_pkg(tmp_path, "foo", "1.0-1",
            depends=["glibc>=2.40", "libcap.so=2"])
    deps = pacman_mod.get_package_depends("foo", root=tmp_path)
    assert deps == ["glibc>=2.40", "libcap.so=2"]


def test_pacman_get_local_db_entry_exact_match(tmp_path):
    """`llvm` must not match `llvm-libs-22-1`."""
    _mk_pkg(tmp_path, "llvm", "22.1-1")
    _mk_pkg(tmp_path, "llvm-libs", "22.1-1")
    entry = pacman_mod.get_local_db_entry("llvm", root=tmp_path)
    assert entry is not None
    assert entry.name == "llvm-22.1-1"


def test_pacman_get_local_db_entry_missing_returns_none(tmp_path):
    assert pacman_mod.get_local_db_entry("ghost", root=tmp_path) is None


# ---------------------------------------------------------------------------
# B1: doctor --apply bridge
# ---------------------------------------------------------------------------

def _apply_doctor_setup(tmp_path, monkeypatch, *, foreign=True):
    """Stage a single drift finding whose REBUILD candidate is a foreign pkg."""
    db = tmp_path / "local"
    db.mkdir()
    so_rel = "usr/lib/libbroken.so.1"
    _mk_pkg(db, "driftpkg", "1.0-1", depends=[], files=[so_rel])

    abs_so = tmp_path / so_rel
    abs_so.parent.mkdir(parents=True, exist_ok=True)
    abs_so.write_bytes(b"")

    target_pkg = "tracked-foreign"
    installed = {"driftpkg": "1.0-1", target_pkg: "5.0-1"}
    foreign_set = {target_pkg: "5.0-1"} if foreign else {}

    abi_issue = (
        "libbroken.so.1: undefined versioned symbol not found in any "
        "NEEDED lib: sym@FOO_2.0"
    )

    monkeypatch.setattr(pacman_mod, "_LOCAL_DB_ROOT", db)
    monkeypatch.setattr(pacman_mod, "get_all_installed_packages", lambda: installed)
    monkeypatch.setattr(pacman_mod, "get_foreign_packages", lambda: foreign_set)
    monkeypatch.setattr(doctor, "_default_ldconfig_fn", lambda: "")
    monkeypatch.setattr(doctor, "files_db_present", lambda: True)
    monkeypatch.setattr(doctor, "check_so_files", lambda so_paths, **_kw: [abi_issue])
    monkeypatch.setattr(doctor, "needed_sonames", lambda p: ["libtarget.so.5"])
    monkeypatch.setattr(
        doctor, "suggest_for_soname",
        lambda entry, *, lib32=False, run_fn=None, installed_names=None: [
            f"core/{target_pkg}",
        ],
    )
    monkeypatch.setattr(
        doctor, "_shared_libs",
        lambda elfs: [abs_so],
    )
    return target_pkg


def _stub_repair(monkeypatch, called):
    """Stand in for the shared repair: *called* gets each run's package names."""
    from sysforge import repair_core
    from sysforge.build_core import BuildOutcome, BuildTarget
    monkeypatch.setattr(repair_core, "plan", lambda names, **k: repair_core.RepairPlan(
        [BuildTarget(n, [n], Path("/x/PKGBUILD")) for n in names]))
    monkeypatch.setattr(repair_core, "run_plan", lambda plan, **k: (
        called.append([t.pkgbase for t in plan.targets]),
        repair_core.RepairResult(BuildOutcome()))[1])


def test_apply_dry_run_repairs_nothing(tmp_path, monkeypatch, capsys):
    target = _apply_doctor_setup(tmp_path, monkeypatch)
    called = []
    _stub_repair(monkeypatch, called)

    rc = doctor.cmd_doctor_pkg(_make_args(
        packages=["driftpkg"], apply=True, dry_run=True, yes=True,
    ))

    assert called == []
    assert rc == 0
    err = capsys.readouterr().err
    assert "would rebuild 1 package(s)" in err
    assert target in err
    assert "(--dry-run: nothing rebuilt)" in err


def test_apply_repairs_the_eligible_packages(tmp_path, monkeypatch, capsys):
    target = _apply_doctor_setup(tmp_path, monkeypatch)
    captured = []
    _stub_repair(monkeypatch, captured)

    rc = doctor.cmd_doctor_pkg(_make_args(
        packages=["driftpkg"], apply=True, yes=True,
    ))

    assert rc == 0
    assert captured == [[target]]
    err = capsys.readouterr().err
    assert "would rebuild 1 package(s)" in err


def test_apply_repo_candidate_only_suggests_pacman(tmp_path, monkeypatch, capsys):
    """
    A drift candidate that is NOT a foreign package is classified as
    REPO_REBUILD upstream — it never reaches the --apply rebuild bridge.
    The user gets the package name and the `sudo pacman -S` hint via the
    upstream "Repo packages with ABI drift" summary line.
    """
    target = _apply_doctor_setup(tmp_path, monkeypatch, foreign=False)
    called = []
    _stub_repair(monkeypatch, called)

    rc = doctor.cmd_doctor_pkg(_make_args(
        packages=["driftpkg"], apply=True, yes=True,
    ))

    # Update is never invoked — candidate is repo-not-foreign so it lands in
    # REPO_REBUILD, not the actionable REBUILD bucket --apply consumes.
    assert called == []
    assert rc == 0
    err = capsys.readouterr().err
    # Upstream summary names the package and points at pacman -S.
    assert (
        "Repo packages with ABI drift "
        "(await repo update or `sudo pacman -S` to reinstall): "
        f"{target}" in err
        or f"core/{target}" in err  # candidate may carry repo/ prefix
    )
    assert "sudo pacman -S" in err
    assert "No eligible rebuild candidates" in err


def test_apply_prompt_decline_skips_rebuild(tmp_path, monkeypatch, capsys):
    _apply_doctor_setup(tmp_path, monkeypatch)
    called = []
    _stub_repair(monkeypatch, called)
    monkeypatch.setattr("builtins.input", lambda _prompt="": "n")

    rc = doctor.cmd_doctor_pkg(_make_args(
        packages=["driftpkg"], apply=True, yes=False,
    ))

    assert called == []
    assert rc == 0
    err = capsys.readouterr().err
    assert "Aborted" in err


def test_apply_prompt_y_repairs(tmp_path, monkeypatch, capsys):
    _apply_doctor_setup(tmp_path, monkeypatch)
    called = []
    _stub_repair(monkeypatch, called)
    monkeypatch.setattr("builtins.input", lambda _prompt="": "y")

    rc = doctor.cmd_doctor_pkg(_make_args(
        packages=["driftpkg"], apply=True, yes=False,
    ))

    assert rc == 0
    assert len(called) == 1


def test_apply_implies_suggest(tmp_path, monkeypatch, capsys):
    """--apply without --suggest still surfaces classified candidates."""
    _apply_doctor_setup(tmp_path, monkeypatch)
    captured = []
    _stub_repair(monkeypatch, captured)

    rc = doctor.cmd_doctor_pkg(_make_args(
        packages=["driftpkg"], apply=True, yes=True, suggest=False,
    ))

    err = capsys.readouterr().err
    # The "rebuild candidate" line proves --suggest was effectively on.
    assert "rebuild candidate" in err
    assert rc == 0
    assert len(captured) == 1


# ---------------------------------------------------------------------------
# cmd_doctor --toolchain
# ---------------------------------------------------------------------------

def test_cmd_doctor_toolchain_mismatch_nonzero_exit(monkeypatch, capsys):
    from sysforge.primitives.llvm_state import ToolchainMismatchFinding
    monkeypatch.setattr(pacman_mod, "get_all_installed_packages", lambda: {})
    monkeypatch.setattr(pacman_mod, "get_foreign_packages", lambda: {})
    monkeypatch.setattr(
        "sysforge.primitives.llvm_state.detect_toolchain_config_mismatch",
        lambda *a, **k: (
            ToolchainMismatchFinding(
                "toolchain_stock_install", "error",
                "stock repo LLVM is installed", "run sysforge run toolchain"),
        ))

    rc = doctor.cmd_doctor_system(_make_args(toolchain=True))
    err = capsys.readouterr().err
    assert "no packages to check" not in err
    assert "toolchain checks" in err
    assert "toolchain_stock_install" in err
    assert rc == 1


def test_cmd_doctor_toolchain_clean_exit_zero(monkeypatch, capsys):
    monkeypatch.setattr(pacman_mod, "get_all_installed_packages", lambda: {})
    monkeypatch.setattr(pacman_mod, "get_foreign_packages", lambda: {})
    monkeypatch.setattr(
        "sysforge.primitives.llvm_state.detect_toolchain_config_mismatch",
        lambda *a, **k: ())

    rc = doctor.cmd_doctor_system(_make_args(toolchain=True))
    err = capsys.readouterr().err
    assert "toolchain config matches" in err
    assert rc == 0


# ---------------------------------------------------------------------------
# restart axis (2.4.0-F2)
# ---------------------------------------------------------------------------

def test_restart_axis_registered():
    axes = doctor._system_axes(None, args=None)
    assert "restart" in axes
    assert "restart" in doctor._SYSTEM_AXIS_ORDER
    assert doctor._AXIS_FLAGS["restart"] == "restart"


def test_restart_findings_warn_per_package(monkeypatch):
    from sysforge.primitives import restart_probe as rp

    rep = rp.StaleReport(
        entries=[rp.StaleEntry(pid=100, comm="NetworkManager",
                               tier=rp.TIER_RESTART_UNIT, package="libxau",
                               path="/usr/lib/libXau.so.6.0.0",
                               unit="NetworkManager.service", is_user_unit=False)],
        highest_tier=rp.TIER_RESTART_UNIT, partial=False)
    monkeypatch.setattr(doctor.restart_probe, "scan_stale_processes",
                        lambda **kw: rep)

    findings = doctor._collect_restart_findings().findings
    assert len(findings) == 1
    f = findings[0]
    assert f.severity == doctor.diag.SEV_WARN
    assert "libxau" in f.message
    assert "systemctl restart NetworkManager.service" in f.remediation


def test_restart_findings_user_unit_uses_user_flag(monkeypatch):
    from sysforge.primitives import restart_probe as rp

    rep = rp.StaleReport(
        entries=[rp.StaleEntry(pid=101, comm="wireplumber",
                               tier=rp.TIER_RESTART_UNIT, package="libxau",
                               path="/usr/lib/libXau.so.6.0.0",
                               unit="wireplumber.service", is_user_unit=True)],
        highest_tier=rp.TIER_RESTART_UNIT, partial=False)
    monkeypatch.setattr(doctor.restart_probe, "scan_stale_processes",
                        lambda **kw: rep)

    findings = doctor._collect_restart_findings().findings
    assert "systemctl --user restart wireplumber.service" in findings[0].remediation


def test_restart_findings_partial_adds_info(monkeypatch):
    from sysforge.primitives import restart_probe as rp

    rep = rp.StaleReport(entries=[], highest_tier=None, partial=True)
    monkeypatch.setattr(doctor.restart_probe, "scan_stale_processes",
                        lambda **kw: rep)

    findings = doctor._collect_restart_findings().findings
    assert len(findings) == 1
    assert findings[0].severity == doctor.diag.SEV_INFO
    assert "sudo" in findings[0].remediation


def test_restart_findings_clean_is_empty(monkeypatch):
    from sysforge.primitives import restart_probe as rp

    rep = rp.StaleReport(entries=[], highest_tier=None, partial=False)
    monkeypatch.setattr(doctor.restart_probe, "scan_stale_processes",
                        lambda **kw: rep)

    assert doctor._collect_restart_findings().findings == []


def test_restart_findings_kernel_reboot_names_kernel(monkeypatch):
    from sysforge.primitives import restart_probe as rp

    rep = rp.StaleReport(
        entries=[rp.StaleEntry(pid=0, comm="kernel", tier=rp.TIER_REBOOT,
                               package=None, path="/usr/lib/modules/6.19.1-arch1-1")],
        highest_tier=rp.TIER_REBOOT, partial=False)
    monkeypatch.setattr(doctor.restart_probe, "scan_stale_processes",
                        lambda **kw: rep)

    findings = doctor._collect_restart_findings().findings
    assert len(findings) == 1
    assert "installed kernel" in findings[0].remediation


def test_restart_findings_pid1_reboot_does_not_mention_kernel(monkeypatch):
    """pid 1 (systemd) mapping a deleted /usr/lib file is TIER_REBOOT too, but
    it is NOT the kernel entry — the remediation must not claim otherwise
    (e.g. an everyday systemd/libcap upgrade, not a kernel upgrade)."""
    from sysforge.primitives import restart_probe as rp

    rep = rp.StaleReport(
        entries=[rp.StaleEntry(pid=1, comm="systemd", tier=rp.TIER_REBOOT,
                               package="systemd", path="/usr/lib/systemd/systemd")],
        highest_tier=rp.TIER_REBOOT, partial=False)
    monkeypatch.setattr(doctor.restart_probe, "scan_stale_processes",
                        lambda **kw: rep)

    findings = doctor._collect_restart_findings().findings
    assert len(findings) == 1
    assert "kernel" not in findings[0].remediation
    assert "reboot" in findings[0].remediation


def test_restart_findings_untiered_entry_reported_as_info_no_remediation(monkeypatch):
    """Spec pipeline step 4: an entry with no recognizable cgroup tier is
    still reported (SEV_INFO, no remediation) rather than silently dropped —
    dropping it would let the axis report clean while stale mappings exist."""
    from sysforge.primitives import restart_probe as rp

    rep = rp.StaleReport(
        entries=[rp.StaleEntry(pid=300, comm="oddproc", tier=None,
                               package="oddpkg", path="/usr/bin/oddproc")],
        highest_tier=None, partial=False)
    monkeypatch.setattr(doctor.restart_probe, "scan_stale_processes",
                        lambda **kw: rep)

    findings = doctor._collect_restart_findings().findings
    assert len(findings) == 1
    assert findings[0].severity == doctor.diag.SEV_INFO
    assert findings[0].remediation == ""
    assert "oddpkg" in findings[0].message


def test_rust_axis_is_opt_in(monkeypatch):
    from sysforge import doctor
    # rust must be excluded from the default sweep and from --all
    assert "rust" in doctor._SYSTEM_AXIS_ORDER
    assert "rust" in doctor._OPT_IN_AXES


def test_rust_flag_selects_only_rust_axis():
    from sysforge import doctor
    from cli_args import cli_args
    args = cli_args("doctor", "pkg", "--rust")
    # every other axis flag keeps its real default; only --rust set
    names = doctor._resolve_axis_names(args)
    assert names == ["rust"]


# ---------------------------------------------------------------------------
# distro axis (2.6.1-F2)
# ---------------------------------------------------------------------------

def test_distro_axis_registered_first():
    axes = doctor._system_axes(None, args=None)
    assert "distro" in axes
    # Identity is context for every other axis, so it leads the report.
    assert doctor._SYSTEM_AXIS_ORDER[0] == "distro"
    assert doctor._AXIS_FLAGS["distro"] == "distro"


def test_distro_axis_in_default_sweep():
    # A pure file read: cheap enough for the bare sweep, so a derivative or a
    # missing os-release is reported without the user knowing to ask.
    assert "distro" in doctor._resolve_axis_names(_make_args())
    assert "distro" in doctor._resolve_axis_names(_make_args(all=True))
    assert "distro" not in doctor._OPT_IN_AXES


def test_distro_flag_selects_only_distro_axis():
    assert doctor._resolve_axis_names(_make_args(distro=True)) == ["distro"]


def test_distro_producer_delegates_to_the_one_primitive(monkeypatch):
    from sysforge.primitives import os_release
    seen = {}
    monkeypatch.setattr(os_release, "collect_distro_findings",
                        lambda **kw: seen.update(kw) or [])
    doctor._collect_distro_findings(explicit=True)
    assert seen == {"explicit": True}


def test_distro_axis_passes_explicit_only_when_flag_set(monkeypatch):
    from sysforge.primitives import os_release
    seen = []
    monkeypatch.setattr(os_release, "collect_distro_findings",
                        lambda **kw: seen.append(kw["explicit"]) or [])
    doctor._system_axes(None, _make_args(distro=True))["distro"].run()
    doctor._system_axes(None, _make_args())["distro"].run()
    assert seen == [True, False]


# ---------------------------------------------------------------------------
# AbiWalk — ABI walk as a Finding producer (2.6.1-F1)
# ---------------------------------------------------------------------------

def test_abiwalk_results_is_none_before_run():
    walk = doctor.AbiWalk(argparse.Namespace(packages=["mesa"]), {})
    assert walk.results is None


def test_abiwalk_emits_findings_with_package_subject(monkeypatch):
    args = argparse.Namespace(packages=["mesa"], graphics=False, all=False,
                              repo=False, shallow=True, findings_only=False)
    monkeypatch.setattr(doctor.pacman, "get_all_installed_packages",
                        lambda: {"mesa": "25.1"})
    monkeypatch.setattr(doctor.pacman, "get_foreign_packages", lambda: {})
    monkeypatch.setattr(doctor, "_walk_closure", lambda roots, shallow: ["mesa"])
    monkeypatch.setattr(doctor, "_parse_ldconfig", lambda fn: set())
    monkeypatch.setattr(doctor, "_check_one",
                        lambda *a, **k: (["missing dep: libfoo"],
                                         ["unsatisfied soname: libbar.so.2"],
                                         [], False))
    walk = doctor.AbiWalk(args, {})
    findings = walk.run()
    assert all(f.subject.startswith("mesa") for f in findings)
    assert {f.category for f in findings} == {"abi"}
    assert len(findings) == 2


def test_abiwalk_populates_results_after_run(monkeypatch):
    args = argparse.Namespace(packages=["mesa"], graphics=False, all=False,
                              repo=False, shallow=True, findings_only=False)
    monkeypatch.setattr(doctor.pacman, "get_all_installed_packages",
                        lambda: {"mesa": "25.1"})
    monkeypatch.setattr(doctor.pacman, "get_foreign_packages", lambda: {})
    monkeypatch.setattr(doctor, "_walk_closure", lambda roots, shallow: ["mesa"])
    monkeypatch.setattr(doctor, "_parse_ldconfig", lambda fn: set())
    monkeypatch.setattr(doctor, "_check_one",
                        lambda *a, **k: ([], ["unsatisfied soname: libbar.so.2"],
                                         [], False))
    walk = doctor.AbiWalk(args, {})
    walk.run()
    assert walk.results is not None
    assert walk.results[0].pkgname == "mesa"
    assert walk.results[0].abi_issues == ["unsatisfied soname: libbar.so.2"]


def test_abiwalk_clean_package_yields_no_findings(monkeypatch):
    args = argparse.Namespace(packages=["mesa"], graphics=False, all=False,
                              repo=False, shallow=True, findings_only=False)
    monkeypatch.setattr(doctor.pacman, "get_all_installed_packages",
                        lambda: {"mesa": "25.1"})
    monkeypatch.setattr(doctor.pacman, "get_foreign_packages", lambda: {})
    monkeypatch.setattr(doctor, "_walk_closure", lambda roots, shallow: ["mesa"])
    monkeypatch.setattr(doctor, "_parse_ldconfig", lambda fn: set())
    monkeypatch.setattr(doctor, "_check_one", lambda *a, **k: ([], [], [], False))
    walk = doctor.AbiWalk(args, {})
    # A clean package produces no findings; render_axis prints clean_msg.
    assert walk.run() == []
    assert walk.results[0].dep_issues == []


def test_require_completed_walk_raises_when_results_unpopulated():
    """Guard against a misordered call: unpopulated channel must fail loudly."""
    walk = doctor.AbiWalk(argparse.Namespace(packages=["mesa"]), {})
    # The side-channel is an ordering dependency the type system cannot catch,
    # so an unpopulated channel must fail loudly rather than silently no-op.
    with pytest.raises(RuntimeError, match="walk did not run"):
        doctor._require_completed_walk(walk)


def test_require_completed_walk_passes_after_run():
    """An empty result set is a VALID completed walk; the guard should pass."""
    walk = doctor.AbiWalk(argparse.Namespace(packages=["mesa"]), {})
    walk.results = []          # an empty result set is a VALID completed walk
    assert doctor._require_completed_walk(walk) is None


# ---------------------------------------------------------------------------
# 2.6.1-F1 — the flat `doctor` flags (removed in 3.0.0; hint retired in 3.1.0)
# ---------------------------------------------------------------------------

def test_flat_axis_flags_are_gone_from_the_parser():
    """`doctor --boot` must no longer parse — the hint replaces it."""
    from sysforge.cli import _build_parser
    with pytest.raises(SystemExit):
        _build_parser().parse_args(["doctor", "--boot"])


# ---------------------------------------------------------------------------
# 2.6.1-F1 — --graphics splits by scope
# ---------------------------------------------------------------------------

def test_system_graphics_selects_only_the_graphics_axis():
    """`doctor system --graphics` runs system-state probes and nothing else —
    it must NOT pull in a package walk the way the flat flag used to."""
    from sysforge.cli import _build_parser
    ns = _build_parser().parse_args(["doctor", "system", "--graphics"])
    assert doctor._resolve_axis_names(ns) == ["graphics"]
    assert "abi" not in doctor._resolve_axis_names(ns)


def test_system_graphics_injects_no_package_targets(monkeypatch):
    """The flat --graphics injected _expand_graphics_targets() into the walk
    roots. At system scope that injection is gone entirely (2.6.1-F1)."""
    called = []
    monkeypatch.setattr(doctor, "_expand_graphics_targets",
                        lambda cfg, inst: called.append(1) or ["mesa"])
    monkeypatch.setattr(pacman_mod, "get_all_installed_packages",
                        lambda: {"mesa": "25.1"})
    monkeypatch.setattr(pacman_mod, "get_foreign_packages", lambda: {})
    _patch_axes_clean(monkeypatch)
    monkeypatch.setattr(doctor, "_collect_graphics_findings", lambda config: [])

    args = _make_args(graphics=True)
    doctor.cmd_doctor_system(args)
    assert not called, "system scope must not expand graphics package targets"
    assert not getattr(args, "derived_targets", [])


def test_pkg_graphics_expands_to_the_graphics_stack(monkeypatch):
    """At package scope --graphics is a target selector, a peer of --all."""
    monkeypatch.setattr(doctor, "_expand_graphics_targets",
                        lambda cfg, inst: ["mesa", "vulkan-icd-loader"])
    monkeypatch.setattr(pacman_mod, "get_all_installed_packages",
                        lambda: {"mesa": "25.1", "vulkan-icd-loader": "1.4"})
    monkeypatch.setattr(pacman_mod, "get_foreign_packages", lambda: {})

    args = _make_args(graphics=True)
    derived = doctor._derive_pkg_targets(args, {})
    assert set(derived) == {"mesa", "vulkan-icd-loader"}
    assert set(args.derived_targets) == {"mesa", "vulkan-icd-loader"}


def test_pkg_graphics_is_a_target_not_an_axis():
    """--graphics at pkg scope selects targets; it must not appear as an axis."""
    from sysforge.cli import _build_parser
    ns = _build_parser().parse_args(["doctor", "pkg", "--graphics"])
    axes = doctor._resolve_pkg_axis_names(ns)
    assert "graphics" not in axes
    # No axis flag named → the pkg-scope defaults, minus nothing (a target
    # selector is not a broad selector for rule 2 purposes).
    assert "abi" in axes


def test_suggest_implies_the_abi_axis():
    """--suggest consumes the abi walk's classified candidates, so naming
    another axis alongside it must not deselect abi (2.6.1-F1)."""
    from sysforge.cli import _build_parser
    ns = _build_parser().parse_args(["doctor", "pkg", "mesa", "--rust", "--suggest"])
    assert "abi" in doctor._resolve_pkg_axis_names(ns)


def test_apply_implies_the_abi_axis():
    """Regression: `doctor pkg PKG --rust --apply` used to select only the rust
    axis, so the walk never ran and the apply bridge's ordering guard fired an
    internal 'wiring bug' error at an ordinary invocation (2.6.1-F1)."""
    from sysforge.cli import _build_parser
    ns = _build_parser().parse_args(["doctor", "pkg", "mesa", "--rust", "--apply"])
    axes = doctor._resolve_pkg_axis_names(ns)
    assert "abi" in axes
    assert "rust" in axes


def test_apply_alone_still_runs_the_pkg_defaults():
    """--apply with no axis flag keeps the default selection (abi included)."""
    from sysforge.cli import _build_parser
    ns = _build_parser().parse_args(["doctor", "pkg", "mesa", "--apply"])
    assert "abi" in doctor._resolve_pkg_axis_names(ns)


def test_suggest_does_not_resurrect_opt_ins_for_broad_selectors():
    """--suggest implies abi, but must not undo rule 2 for --all/--repo."""
    from sysforge.cli import _build_parser
    ns = _build_parser().parse_args(["doctor", "pkg", "--all", "--suggest"])
    assert doctor._resolve_pkg_axis_names(ns) == ["abi"]


def test_boot_entry_audit_findings_filters_missing(monkeypatch):
    from sysforge.primitives import bootloader
    from sysforge.primitives import boot_entries as be
    from sysforge.primitives import diagnostics as diag
    monkeypatch.setattr(bootloader, "configured", lambda: "systemd-boot")
    monkeypatch.setattr(be, "load_entries", lambda d: [])
    monkeypatch.setattr(be, "existing_images", lambda *a: set())
    monkeypatch.setattr(be, "audit", lambda ents, imgs: [
        ("boot_entry_dangling", "m1", "r1"),
        ("boot_entry_missing", "m2", "r2"),          # already reported by verify_boot_artifacts
        ("boot_entry_template_gone", "m3", "r3"),
    ])
    out = doctor._boot_entry_audit_findings()
    assert [f.check_id for f in out] == ["boot_entry_dangling", "boot_entry_template_gone"]
    assert all(f.severity == diag.SEV_WARN and f.category == "boot" for f in out)


@pytest.mark.parametrize("text", ['bootloader = "grub"\n', None])
def test_boot_entry_audit_findings_skips_grub(tmp_path, monkeypatch, text):
    from sysforge.primitives import paths
    path = tmp_path / "kernel.toml"
    if text:
        path.write_text(text)
    monkeypatch.setattr(paths, "KERNEL_PATH", path)
    # 3.4.0-F5: not applicable to GRUB, so a skip rather than "clean".
    from sysforge.primitives import diagnostics as diag
    assert isinstance(doctor._boot_entry_audit_findings(), diag.Skip)


def test_collect_boot_findings_includes_audit(monkeypatch):
    from sysforge.primitives import diagnostics as diag
    _patch_kernel_safety(monkeypatch, kernels=["linux", "linux-lts"])
    marker = diag.Finding("boot", diag.SEV_WARN, "boot_entry_dangling", "m", remediation="r")
    monkeypatch.setattr(doctor, "_boot_entry_audit_findings", lambda: [marker])
    findings = doctor._collect_boot_findings().findings
    assert any(f.check_id == "boot_entry_dangling" for f in findings)


# ---------------------------------------------------------------------------
# 3.1.0-F1: the graphics axis prints its ran/skipped roster at -vv
# ---------------------------------------------------------------------------

def test_graphics_axis_prints_roster_at_vv(monkeypatch, capsys):
    from sysforge import log
    from sysforge.primitives import diagnostics as diag
    from sysforge.primitives.graphics_probe import GraphicsFinding
    monkeypatch.setattr(doctor, "_read_gpu_vendors", lambda config: [])
    monkeypatch.setattr(
        doctor, "check_system_graphics",
        lambda config, gpu_vendors: diag.AxisResult(
            [GraphicsFinding("info", "session_type", "session: wayland")],
            diag.Roster(ran=["session_type"],
                        skipped=[("nvidia_modeset", "no NVIDIA GPU detected")]),
        ))
    saved = log.get_verbosity()
    try:
        log.set_verbosity(2)
        doctor._run_system_axes(SimpleNamespace(findings_only=False), {}, ["graphics"])
    finally:
        log.set_verbosity(saved)
    err = capsys.readouterr().err
    assert "session_type: session: wayland" in err
    assert "ran:     session_type" in err
    assert "skipped: nvidia_modeset (no NVIDIA GPU detected)" in err


def test_toolchain_axis_reports_non_graphics_consumer_symbols(monkeypatch):
    """3.5.0-B14: a non-graphics libLLVM consumer that no longer loads shows up
    under `doctor --toolchain`; graphics ones stay on the graphics axis."""
    from sysforge.primitives import toolchain_safety as ts
    monkeypatch.setattr(
        "sysforge.primitives.llvm_state.detect_toolchain_config_mismatch", lambda config: [])
    lldb = ts.ToolchainFinding(ts.SEV_ERROR, "libllvm_consumer_symbols",
                               "liblldb.so.23.1 (lldb) cannot load", "fix", is_brick=False)
    mesa = ts.ToolchainFinding(ts.SEV_ERROR, "libllvm_consumer_symbols",
                               "libgallium.so cannot load", "fix", is_brick=True)
    monkeypatch.setattr(ts, "check_installed_consumer_symbols", lambda: [lldb, mesa])
    res = doctor._collect_toolchain_findings({})
    messages = [f.message for f in res.findings]
    assert any("lldb" in m for m in messages)
    assert not any("gallium" in m for m in messages)
    assert "libllvm_consumers" in res.roster.ran



# ---------------------------------------------------------------------------
# The --config axis flag vs the loaded config (4.0.0-B2)
# ---------------------------------------------------------------------------
# Both lived on ``args.config``: bare `doctor` read the loaded dict as the flag
# and ran only the config axis, and `doctor system` read the flag's False as
# "already loaded" and ran every axis against an empty config.

_LIVE_CONFIG = {"defaults": {"toolchain": "llvm"}}


def _pre_checked(monkeypatch, *argv):
    from cli_args import cli_args
    monkeypatch.setattr(doctor, "_load_config", lambda: dict(_LIVE_CONFIG))
    args = cli_args(*argv)
    args.verb_cls().pre_check(args)
    return args


@pytest.mark.parametrize("argv", [("doctor",), ("doctor", "system")])
def test_full_sweep_runs_every_default_axis_with_the_loaded_config(monkeypatch, argv):
    args = _pre_checked(monkeypatch, *argv)

    assert doctor._resolve_axis_names(args) == [
        n for n in doctor._SYSTEM_AXIS_ORDER
        if n not in doctor._OPT_IN_AXES and n != "abi"]
    assert args.config == _LIVE_CONFIG


def test_config_flag_selects_only_the_config_axis(monkeypatch):
    args = _pre_checked(monkeypatch, "doctor", "system", "--config")

    assert doctor._resolve_axis_names(args) == ["config"]
    assert args.config == _LIVE_CONFIG


# ---------------------------------------------------------------------------
# Executables are checked for missing NEEDED libs (4.1.0-B5)
# ---------------------------------------------------------------------------

_GONE_ISSUE = ("cosmic-comp: NEEDED lib 'libdisplay-info.so.3' not found in "
               "ldconfig cache; may not be installed or ldconfig not yet run")


def test_check_one_reports_an_executable_whose_library_was_bumped(tmp_path, monkeypatch):
    """2026-12-20: libdisplay-info 0.3 -> 0.4 removed .so.3 and graphics check
    still passed, because only `.so` files were looked at."""
    from tests.elf_fixture import write_elf
    from sysforge.primitives import abi_check
    write_elf(tmp_path / "usr/bin/cosmic-comp", needed=["libdisplay-info.so.3"])
    write_elf(tmp_path / "usr/share/cosmic/not-scanned", needed=["libnope.so.1"])
    monkeypatch.setattr(doctor.pacman, "get_package_depends", lambda name: [])
    monkeypatch.setattr(doctor.pacman, "get_package_files",
                        lambda name: ["usr/bin/cosmic-comp", "usr/share/cosmic/not-scanned"])
    monkeypatch.setattr(abi_check, "_build_ldconfig_map", lambda: {})
    _, abi_issues, so_paths, skipped = doctor._check_one(
        "cosmic-comp-git", set(), {"cosmic-comp-git": "1.12.0"}, tmp_path)
    assert abi_issues == [_GONE_ISSUE]
    assert so_paths == [] and skipped is False


def test_check_one_reports_a_library_s_missing_needed_once(tmp_path, monkeypatch):
    from tests.elf_fixture import write_elf
    from sysforge.primitives import abi_check
    lib = write_elf(tmp_path / "usr/lib/libx.so.1", needed=["libgone.so.2"], executable=False)
    msg = abi_check.missing_needed_message(lib.name, "libgone.so.2")
    monkeypatch.setattr(doctor.pacman, "get_package_depends", lambda name: [])
    monkeypatch.setattr(doctor.pacman, "get_package_files", lambda name: ["usr/lib/libx.so.1"])
    monkeypatch.setattr(doctor, "check_so_files", lambda paths, **_kw: [msg])
    monkeypatch.setattr(abi_check, "_build_ldconfig_map", lambda: {})
    _, abi_issues, _, _ = doctor._check_one("x", set(), {"x": "1"}, tmp_path)
    assert abi_issues == [msg]


def test_collect_suggestions_rebuilds_a_foreign_package_whose_soname_is_gone(monkeypatch):
    monkeypatch.setattr(doctor, "suggest_for_soname", lambda *a, **k: [])
    out = doctor._collect_suggestions("cosmic-comp-git", [], [_GONE_ISSUE],
                                      installed_names={"cosmic-comp-git"},
                                      foreign={"cosmic-comp-git"},
                                      rebuildable={"cosmic-comp-git"})
    assert out == {_GONE_ISSUE: (doctor.SUGGEST_KIND_REBUILD, ["cosmic-comp-git"])}


def test_collect_suggestions_keeps_install_for_a_repo_package(monkeypatch):
    monkeypatch.setattr(doctor, "suggest_for_soname", lambda *a, **k: [])
    out = doctor._collect_suggestions("mesa", [], [_GONE_ISSUE],
                                      installed_names={"mesa"}, foreign=set())
    assert out == {_GONE_ISSUE: (doctor.SUGGEST_KIND_INSTALL, [])}


def test_abiwalk_tells_how_to_rebuild_a_foreign_package_without_suggest(monkeypatch):
    args = argparse.Namespace(packages=["cosmic-comp-git"], graphics=False, all=False,
                              repo=False, shallow=True, findings_only=False)
    monkeypatch.setattr(doctor.pacman, "get_all_installed_packages",
                        lambda: {"cosmic-comp-git": "1.12.0"})
    monkeypatch.setattr(doctor.pacman, "get_foreign_packages",
                        lambda: {"cosmic-comp-git": "1.12.0"})
    monkeypatch.setattr(doctor, "_walk_closure", lambda roots, shallow: ["cosmic-comp-git"])
    monkeypatch.setattr(doctor, "_parse_ldconfig", lambda fn: set())
    monkeypatch.setattr(doctor, "_check_one", lambda *a, **k: ([], [_GONE_ISSUE], [], False))
    findings = doctor.AbiWalk(args, {}).run()
    linkage = [f for f in findings if f.check_id.startswith("abi:linkage:")]
    assert len(linkage) == 1
    assert "sysforge repair cosmic-comp-git" in linkage[0].remediation


_DROPPED_SYMBOL = ("libplugin.so: undefined versioned symbol not found in any "
                   "NEEDED lib: _Z4drawv@@RENDER_1.0")


def test_a_dropped_symbol_suggests_the_package_that_needs_it(monkeypatch):
    """4.2.0-B4: demo-render dropped the symbol, and rebuilding demo-plugin is
    the fix. The library's package was suggested instead."""
    monkeypatch.setattr(doctor, "suggest_for_soname", lambda *a, **k: ["aur/demo-render"])
    monkeypatch.setattr(doctor, "needed_sonames", lambda p: ["librender.so.1"])
    names = {"demo-plugin", "demo-render"}
    out = doctor._collect_suggestions(
        "demo-plugin", [], [_DROPPED_SYMBOL], so_paths=[Path("/usr/lib/libplugin.so")],
        installed_names=names, foreign=names, rebuildable=names)
    assert out == {_DROPPED_SYMBOL: (doctor.SUGGEST_KIND_REBUILD, ["demo-plugin"])}


def test_a_dropped_symbol_has_a_fix_line_without_suggest(monkeypatch):
    args = argparse.Namespace(packages=["mesa"], graphics=False, all=False,
                              repo=False, shallow=True, findings_only=False)
    monkeypatch.setattr(doctor.pacman, "get_all_installed_packages", lambda: {"mesa": "1"})
    monkeypatch.setattr(doctor.pacman, "get_foreign_packages", lambda: {})
    monkeypatch.setattr(doctor, "_walk_closure", lambda roots, shallow: ["mesa"])
    monkeypatch.setattr(doctor, "_parse_ldconfig", lambda fn: set())
    monkeypatch.setattr(doctor, "_check_one", lambda *a, **k: ([], [_DROPPED_SYMBOL], [], False))

    def fix_line(own_builds):
        monkeypatch.setattr(doctor.pacman, "get_group_members", lambda group: own_builds)
        return doctor.AbiWalk(args, {}).run()[0].remediation

    assert "sysforge repair mesa" in fix_line({"mesa"})
    assert fix_line(set()) == ""  # the repo's own package: nothing for sysforge to rebuild


@pytest.mark.parametrize("flags,queued", [([], True), (["--no-queue"], False),
                                          (["--json"], False)])
def test_a_broken_package_is_queued_for_the_next_update(
        tmp_path, monkeypatch, capsys, flags, queued):
    """4.2.0-F2. Only what the repair's own check calls broken is queued."""
    from cli_args import cli_args
    from sysforge import repair_core
    from sysforge.primitives import repair_queue
    monkeypatch.setenv("SYSFORGE_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(doctor.pacman, "get_all_installed_packages", lambda: {"a": "1", "b": "1"})
    monkeypatch.setattr(doctor.pacman, "get_foreign_packages", lambda: {"a": "1", "b": "1"})
    monkeypatch.setattr(doctor, "_walk_closure", lambda roots, shallow: ["a", "b"])
    monkeypatch.setattr(doctor, "_parse_ldconfig", lambda fn: set())
    monkeypatch.setattr(doctor, "_check_one", lambda *a, **k: ([], [_GONE_ISSUE], [], False))
    monkeypatch.setattr(repair_core, "find_broken", lambda names: {"a": "x needs y"})
    args = cli_args("doctor", "pkg", "a", "b", *flags)
    args.config = {}
    assert doctor.cmd_doctor_pkg(args) == 1
    assert repair_queue.pending(tmp_path) == ({"a": "x needs y"} if queued else {})
    out = "".join(capsys.readouterr())
    assert ("Repair a: `sysforge repair a`" in out) is ("--json" not in flags)


def test_a_library_the_package_bundles_is_not_missing(tmp_path, monkeypatch):
    """The symbol walk looks only on the loader's path; a program that loads its
    own copy from a private directory was reported as broken."""
    from tests.elf_fixture import write_elf
    lib = write_elf(tmp_path / "opt/app/plug.so", needed=["libbundled.so.1"], executable=False)
    monkeypatch.setattr(doctor.pacman, "get_package_depends", lambda name: [])
    monkeypatch.setattr(doctor.pacman, "get_package_files", lambda name: ["opt/app/plug.so"])
    monkeypatch.setattr(doctor, "check_so_files", lambda paths, **_kw: [
        f"{lib.name}: NEEDED lib 'libbundled.so.1' not found in ldconfig cache; "
        "may not be installed or ldconfig not yet run"])
    issues = doctor._check_one("app", set(), {"app": "1"}, tmp_path,
                               installed_names=lambda: {"libbundled.so.1"})[1]
    assert issues == []


def test_apply_repairs_a_package_whose_library_is_gone(tmp_path, monkeypatch):
    """No soname or symbol lookup leads back to it, so --suggest names no
    candidate; e2e 66-linkage found --apply doing nothing."""
    from sysforge import repair_core
    _apply_doctor_setup(tmp_path, monkeypatch, foreign=False)
    monkeypatch.setattr(pacman_mod, "get_foreign_packages", lambda: {"driftpkg": "1.0-1"})
    monkeypatch.setattr(doctor, "_check_one", lambda *a, **k: ([], [_GONE_ISSUE], [], False))
    monkeypatch.setattr(doctor, "suggest_for_soname", lambda *a, **k: [])
    monkeypatch.setattr(repair_core, "find_broken", lambda names: dict.fromkeys(names, "gone"))
    called = []
    _stub_repair(monkeypatch, called)
    assert doctor.cmd_doctor_pkg(_make_args(packages=["driftpkg"], apply=True, yes=True)) == 0
    assert called == [["driftpkg"]]


def test_a_walk_looks_things_up_once_for_all_its_packages(tmp_path, monkeypatch):
    """4.2.0-B18: 2,313 packages took over ten minutes, because each one read the
    whole local DB, the library map and the libraries it shares again."""
    from collections import Counter
    from tests.elf_fixture import write_elf
    from sysforge.primitives import abi_check, run
    db = tmp_path / "local"
    db.mkdir()
    names = [f"pkg{i}" for i in range(12)]
    for n in names:
        lib = write_elf(tmp_path / f"{n}/lib{n}.so.1", needed=[], executable=False)
        lib.with_name(f"lib{n}.so").symlink_to(lib.name)
        _mk_pkg(db, n, "1.0-1", depends=["glibc", "gone>=2"],
                files=[str(p).lstrip("/") for p in (lib, lib.with_name(f"lib{n}.so"))])
    monkeypatch.setattr(pacman_mod, "_LOCAL_DB_ROOT", db)
    monkeypatch.setattr(pacman_mod, "get_all_installed_packages",
                        lambda: dict.fromkeys(names, "1.0-1"))
    monkeypatch.setattr(pacman_mod, "get_foreign_packages", lambda: {})
    monkeypatch.setattr(pacman_mod, "get_local_db_entry",
                        lambda *a, **k: pytest.fail("looked one package up by itself"))
    monkeypatch.setattr(doctor, "_default_ldconfig_fn", lambda: "")
    calls = Counter()

    def fake_probe(cmd, **_kw):
        calls[cmd[0]] += 1
        out = "gone>=2\n" if cmd[0] == "pacman" else ""
        return argparse.Namespace(returncode=127 if out else 0, stdout=out, stderr="")
    monkeypatch.setattr(run, "probe", fake_probe)
    monkeypatch.setattr(abi_check, "_build_ldconfig_map",
                        lambda: calls.update(["ldconfig map"]) or {})
    walk = doctor.AbiWalk(_make_args(packages=names), {})
    findings = walk.run()
    assert [f.message for f in findings] == ["unsatisfied dep: gone>=2"] * len(names)
    assert [r.pkgname for r in walk.results] == names
    # One nm per package: the symlink is the same library.
    assert calls == {"pacman": 1, "ldconfig map": 1, "nm": len(names)}


@pytest.mark.parametrize("foreign", [False, True])
def test_a_library_from_an_optional_dependency_is_information(monkeypatch, capsys, foreign):
    """4.2.0-B14: glibc's memusagestat needs gd, which nobody installed. That
    is no issue: it isn't counted, queued for a repair, or an exit code. The
    guess is only for repo packages: rebuilding can fix one built here."""
    issue = ("memusagestat: NEEDED lib 'libgd.so.3' not found in ldconfig cache; "
             "may not be installed or ldconfig not yet run")
    args = argparse.Namespace(packages=["glibc"], graphics=False, all=False,
                              repo=False, shallow=True, findings_only=False)
    monkeypatch.setattr(doctor.pacman, "get_all_installed_packages", lambda: {"glibc": "2"})
    monkeypatch.setattr(doctor.pacman, "get_foreign_packages",
                        lambda: {"glibc": "2"} if foreign else {})
    monkeypatch.setattr(doctor.pacman, "get_group_members", lambda group: set())
    monkeypatch.setattr(doctor.pacman, "get_all_package_files", lambda **k: {})
    monkeypatch.setattr(doctor.pacman, "get_all_package_depends", dict)
    monkeypatch.setattr(doctor.pacman, "get_all_package_fields", lambda *s: {
        "glibc": {"%OPTDEPENDS%": ["gd: for memusagestat"], "%PROVIDES%": []}})
    monkeypatch.setattr(doctor.optional_libs, "files_db_present", lambda: False)
    monkeypatch.setattr(doctor, "_walk_closure", lambda roots, shallow: ["glibc"])
    monkeypatch.setattr(doctor, "_parse_ldconfig", lambda fn: set())
    monkeypatch.setattr(doctor, "_check_one", lambda *a, **k: ([], [issue], [], False))
    walk = doctor.AbiWalk(args, {})
    [finding] = walk.run()
    if foreign:
        assert finding.severity == doctor.diag.SEV_WARN and walk.total_issues == 1
        return
    assert finding.severity == doctor.diag.SEV_INFO
    assert finding.message.startswith("memusagestat: libgd.so.3") and "gd" in finding.message
    assert walk.affected == [] and walk.total_issues == 0

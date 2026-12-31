# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""tools/toolchain-kernel-provenance.sh (3.5.0-DEV26), with every external
command stubbed: which variant it expects, how it asks for drift, and when the
package-swapping drift leg runs."""
import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parent.parent / "tools" / "toolchain-kernel-provenance.sh"
CLANG = "clang version 23.1.7"


@pytest.fixture
def host(tmp_path):
    """Stub commands on PATH and a state dir; returns ``run(variant, ...)``."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    calls = tmp_path / "calls"
    stubs = {
        "sysforge": 'echo \'{"drift": {"toolchain": {"packages": []}}}\'',
        "pacman": "echo /usr/src/linux-sysforge/vmlinux",
        "readelf": f"echo '{CLANG}'",
        "sudo": "exit 99",
    }
    for name, body in stubs.items():
        f = bindir / name
        f.write_text(f'#!/bin/sh\necho "{name} $*" >>"{calls}"\n{body}\n')
        f.chmod(0o755)

    def run(variant, *args, kernel_variant=None, fingerprint=f"/usr/bin/clang|{CLANG}",
            after_state=None):
        (tmp_path / "pipeline_state.toml").write_text(
            f'[stages.toolchain.result]\nvariant = "{variant}"\n')
        (tmp_path / "build_state.toml").write_text(
            '["linux-sysforge"]\npkgbase = "linux-sysforge"\nowner_stage = "kernel"\n'
            f'toolchain_variant = "{kernel_variant or variant}"\n'
            f'toolchain_fingerprint = "{fingerprint}"\n')
        if after_state:
            after_state()
        env = {k: v for k, v in os.environ.items() if k != "EXPECT_VARIANT"}
        env.update(PATH=f"{bindir}:{env['PATH']}", SYSFORGE_STATE_DIR=str(tmp_path))
        proc = subprocess.run(["bash", str(SCRIPT), "--skip-build", *args], env=env,
                              capture_output=True, text=True, check=False)
        return proc, calls.read_text() if calls.exists() else ""
    return run


def test_the_repos_llvm_passes_and_swaps_no_package(host):
    proc, calls = host("stock_llvm")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "all checks passed" in proc.stdout
    assert "drift leg: skipped" in proc.stdout
    assert "sudo" not in calls
    # Without the flag update never looks at a kernel, so "no drift" says nothing.
    assert "update --dry-run --offline --include-stage-owned --json" in calls


def test_a_kernel_built_with_another_variant_fails(host):
    proc, _ = host("pgo_llvm", "--no-drift-leg", kernel_variant="stock_llvm")
    assert proc.returncode == 1
    assert "toolchain_variant = stock_llvm, expected pgo_llvm" in proc.stdout


def test_a_kernel_record_without_a_fingerprint_fails(host):
    proc, _ = host("stock_llvm", fingerprint="")
    assert proc.returncode == 1
    assert "no clang version recorded" in proc.stdout


def test_a_gcc_toolchain_is_refused(host):
    proc, _ = host("gcc")
    assert proc.returncode == 1
    assert "covers the LLVM toolchain only" in proc.stderr


def test_a_vmlinux_is_named_by_its_path(host):
    """4.2.0-DEV1: "a module" is for a temp file unpacked from one."""
    proc, _ = host("stock_llvm")
    assert f'ok    /usr/src/linux-sysforge/vmlinux names "{CLANG}"' in proc.stdout


def test_a_kernel_without_vmlinux_is_read_from_a_module(host, tmp_path):
    ko = tmp_path / "ext4.ko"
    ko.write_text("module")
    (tmp_path / "bin" / "pacman").write_text(f"#!/bin/sh\necho {ko}\n")
    proc, _ = host("stock_llvm")
    assert f'ok    a module names "{CLANG}"' in proc.stdout


_TOOLCHAIN_ROW = ('[clang]\npkgbase = "llvm"\nowner_stage = "toolchain"\n'
                  'toolchain_variant = "stock_llvm"\npkgver = "23.1.7"\n')


def _drift_leg(host, tmp_path, monkeypatch, *, archive):
    """Run the leg against a source-built clang; return ``(proc, sudo calls)``."""
    dest = tmp_path / "pkgdest"
    dest.mkdir()
    if archive:
        (dest / "clang-23.1.7-1-x86_64.pkg.tar.zst").touch()
    monkeypatch.setenv("PKGDEST", str(dest))
    bindir = tmp_path / "bin"
    (bindir / "pacman").write_text(
        '#!/bin/sh\ncase "$1" in\n-Q) echo "clang 23.1.7-1";;\n'
        "-Qlq) echo /usr/src/linux-sysforge/vmlinux;;\nesac\n")
    (bindir / "sudo").write_text(f'#!/bin/sh\necho "sudo $*" >>"{tmp_path}/calls"\n')

    def add_row():
        p = tmp_path / "build_state.toml"
        p.write_text(p.read_text() + _TOOLCHAIN_ROW)
    proc, calls = host("stock_llvm", after_state=add_row)
    return proc, [c for c in calls.splitlines() if c.startswith("sudo")]


def test_the_drift_leg_puts_the_built_suite_back_from_pkgdest(host, tmp_path, monkeypatch):
    proc, sudo = _drift_leg(host, tmp_path, monkeypatch, archive=True)
    # The stubbed update never reports drift, so the leg fails; the restore
    # runs all the same.
    assert proc.returncode == 1
    assert sudo == [
        "sudo pacman -S --noconfirm --ask=4 clang",
        "sudo pacman -U --noconfirm --ask=4 "
        f"{tmp_path}/pkgdest/clang-23.1.7-1-x86_64.pkg.tar.zst"]


def test_the_drift_leg_refuses_before_swapping_without_an_archive(host, tmp_path, monkeypatch):
    proc, sudo = _drift_leg(host, tmp_path, monkeypatch, archive=False)
    assert proc.returncode == 1
    assert "no archive of the installed clang" in proc.stderr
    assert sudo == []

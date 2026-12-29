# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""
toolchain/verify.py — post-install evidence that the new clang links.
"""
from unittest.mock import MagicMock
from unittest.mock import patch

from tests.toolchain_helpers import (  # noqa: F401 — autouse fixture
    _make_so,
    _toolchain_gates_clean,
)


def test_verify_llvm_install_clean_returns_no_issues():
    """All components agree on version, clang/lld run, targets present."""
    from sysforge.pipeline.stages.toolchain import verify_llvm_install

    pacman_output = "\n".join(
        f"{n} 22.0.1-1" for n in (
            "llvm", "llvm-libs", "clang", "lld", "compiler-rt",
        )
    )

    def fake_run(cmd, **kwargs):
        if cmd[0] == "pacman":
            return MagicMock(returncode=0, stdout=pacman_output, stderr="")
        if cmd[0] == "clang":
            return MagicMock(returncode=0, stdout="clang version 22.0.1", stderr="")
        if cmd[0] == "ld.lld":
            return MagicMock(returncode=0, stdout="LLD 22.0.1", stderr="")
        if cmd[0] == "llvm-config":
            return MagicMock(returncode=0, stdout="X86 AMDGPU NVPTX\n", stderr="")
        return MagicMock(returncode=0, stdout="", stderr="")

    with patch("sysforge.primitives.run.capture", side_effect=fake_run):
        issues = verify_llvm_install(expected_targets=["X86", "AMDGPU"])
    assert issues == []

def test_verify_llvm_install_uses_ld_lld_not_generic_driver():
    """Gate 3 must probe ``ld.lld``, never bare ``lld``.

    Regression for the false-positive Gate-3 failure: ``lld`` is the generic
    multiplexer driver and exits 1 ("lld is a generic driver") when invoked
    without a flavor, so probing it would always fail a perfectly good
    toolchain. ``ld.lld`` is the GNU-compatible flavor that ``-fuse-ld=lld``
    actually resolves to. This fake models the real behavior; the verifier must
    never hit the exit-1 ``lld`` arm.
    """
    from sysforge.pipeline.stages.toolchain import verify_llvm_install

    pacman_output = "\n".join(
        f"{n} 22.0.1-1" for n in (
            "llvm", "llvm-libs", "clang", "lld", "compiler-rt",
        )
    )

    def fake_run(cmd, **kwargs):
        if cmd[0] == "pacman":
            return MagicMock(returncode=0, stdout=pacman_output, stderr="")
        if cmd[0] == "clang":
            return MagicMock(returncode=0, stdout="clang version 22.0.1", stderr="")
        if cmd[0] == "lld":
            # Generic driver: refuses to run without a flavor.
            return MagicMock(
                returncode=1, stdout="",
                stderr="lld is a generic driver.\nInvoke ld.lld (Unix), ...",
            )
        if cmd[0] == "ld.lld":
            return MagicMock(
                returncode=0, stdout="LLD 22.0.1 (compatible with GNU linkers)",
                stderr="",
            )
        return MagicMock(returncode=0, stdout="", stderr="")

    with patch("sysforge.primitives.run.capture", side_effect=fake_run):
        issues = verify_llvm_install()
    assert issues == []

def test_verify_llvm_install_detects_version_mismatch():
    """Different versions across LLVM components → canonical mismatch issue."""
    from sysforge.pipeline.stages.toolchain import verify_llvm_install

    # llvm-libs at 22.0.1, the rest at 22.0.0 — the exact failure mode
    # observed in practice (interrupted Pass-1 install of llvm-libs).
    pacman_output = (
        "llvm 22.0.0-1\n"
        "llvm-libs 22.0.1-1\n"
        "clang 22.0.0-1\n"
        "lld 22.0.0-1\n"
        "compiler-rt 22.0.0-1\n"
    )

    def fake_run(cmd, **kwargs):
        if cmd[0] == "pacman":
            return MagicMock(returncode=0, stdout=pacman_output, stderr="")
        return MagicMock(returncode=0, stdout="ok", stderr="")

    with patch("sysforge.primitives.run.capture", side_effect=fake_run):
        issues = verify_llvm_install()
    assert any("versions disagree" in i for i in issues)
    assert any("llvm-libs=22.0.1-1" in i for i in issues)

def test_verify_llvm_install_detects_missing_target():
    """expected_targets not a subset of llvm-config output → issue raised."""
    from sysforge.pipeline.stages.toolchain import verify_llvm_install

    pacman_output = "\n".join(
        f"{n} 22.0.0-1" for n in (
            "llvm", "llvm-libs", "clang", "lld", "compiler-rt",
        )
    )

    def fake_run(cmd, **kwargs):
        if cmd[0] == "pacman":
            return MagicMock(returncode=0, stdout=pacman_output, stderr="")
        if cmd[0] == "llvm-config":
            # X86 built, but AMDGPU and NVPTX were configured-out
            return MagicMock(returncode=0, stdout="X86\n", stderr="")
        return MagicMock(returncode=0, stdout="ok", stderr="")

    with patch("sysforge.primitives.run.capture", side_effect=fake_run):
        issues = verify_llvm_install(expected_targets=["X86", "AMDGPU", "NVPTX"])
    assert any("missing expected backends" in i for i in issues)
    assert any("AMDGPU" in i for i in issues)

def test_verify_llvm_install_detects_crashing_clang():
    """clang --version exits non-zero (e.g. missing libLLVM.so) → issue."""
    from sysforge.pipeline.stages.toolchain import verify_llvm_install

    pacman_output = "\n".join(
        f"{n} 22.0.0-1" for n in (
            "llvm", "llvm-libs", "clang", "lld", "compiler-rt",
        )
    )

    def fake_run(cmd, **kwargs):
        if cmd[0] == "pacman":
            return MagicMock(returncode=0, stdout=pacman_output, stderr="")
        if cmd[0] == "clang":
            return MagicMock(
                returncode=127, stdout="",
                stderr="clang: error while loading shared libraries: libLLVM.so.22",
            )
        return MagicMock(returncode=0, stdout="ok", stderr="")

    with patch("sysforge.primitives.run.capture", side_effect=fake_run):
        issues = verify_llvm_install()
    assert any("clang --version" in i for i in issues)

def test_verify_llvm_install_skips_targets_when_none_configured():
    """No expected_targets → llvm-config not queried."""
    from sysforge.pipeline.stages.toolchain import verify_llvm_install

    pacman_output = "\n".join(
        f"{n} 22.0.0-1" for n in (
            "llvm", "llvm-libs", "clang", "lld", "compiler-rt",
        )
    )

    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd[0])
        if cmd[0] == "pacman":
            return MagicMock(returncode=0, stdout=pacman_output, stderr="")
        return MagicMock(returncode=0, stdout="ok", stderr="")

    with patch("sysforge.primitives.run.capture", side_effect=fake_run):
        verify_llvm_install(expected_targets=None)
    assert "llvm-config" not in calls

def test_llvm_recovery_command_lists_all_components():
    from sysforge.pipeline.stages.toolchain import llvm_recovery_command
    cmd = llvm_recovery_command()
    for pkg in ("llvm", "llvm-libs", "clang", "lld", "compiler-rt"):
        assert pkg in cmd
    assert cmd.startswith("sudo pacman -S ")

def test_check_llvm_link_resolution_clean_returns_no_issues():
    """ldd resolves libLLVM under /usr/lib for clang & lld → no issues."""
    from sysforge.pipeline.stages.toolchain import check_llvm_link_resolution

    ldd_clang = (
        "\tlinux-vdso.so.1 (0x00007ffd)\n"
        "\tlibLLVM-22.so => /usr/lib/libLLVM-22.so (0x00007f01)\n"
        "\tlibstdc++.so.6 => /usr/lib/libstdc++.so.6 (0x00007f00)\n"
    )
    ldd_lld = (
        "\tlibLLVM-22.so => /usr/lib/libLLVM-22.so (0x00007f01)\n"
    )

    def fake_run(cmd, **kwargs):
        if cmd[:1] == ["ldd"] and cmd[1] == "/usr/bin/clang":
            return MagicMock(returncode=0, stdout=ldd_clang, stderr="")
        if cmd[:1] == ["ldd"] and cmd[1] == "/usr/bin/lld":
            return MagicMock(returncode=0, stdout=ldd_lld, stderr="")
        return MagicMock(returncode=0, stdout="", stderr="")

    with patch("sysforge.primitives.run.capture", side_effect=fake_run), \
         patch("sysforge.pipeline.stages.toolchain.verify.Path.exists", return_value=True):
        issues = check_llvm_link_resolution()
    assert issues == []

def test_check_llvm_link_resolution_detects_non_usr_lib():
    """libLLVM resolves outside /usr/lib (e.g. ~/.local) → issue raised."""
    from sysforge.pipeline.stages.toolchain import check_llvm_link_resolution

    ldd_clang = (
        "\tlibLLVM-22.so => /home/user/.local/lib/libLLVM-22.so (0x00007f01)\n"
    )

    def fake_run(cmd, **kwargs):
        if cmd[:1] == ["ldd"] and cmd[1] == "/usr/bin/clang":
            return MagicMock(returncode=0, stdout=ldd_clang, stderr="")
        if cmd[:1] == ["ldd"]:
            return MagicMock(returncode=0, stdout="", stderr="")
        return MagicMock(returncode=0, stdout="", stderr="")

    with patch("sysforge.primitives.run.capture", side_effect=fake_run), \
         patch("sysforge.pipeline.stages.toolchain.verify.Path.exists", return_value=True):
        issues = check_llvm_link_resolution()
    assert any("outside /usr/lib" in i for i in issues)


def test_verify_llvm_install_compiles_and_links_with_lld():
    """3.5.0-B58: --version misses symbol breakage a real compile exposes."""
    from sysforge.pipeline.stages.toolchain import verify_llvm_install
    pacman_output = "\n".join(f"{n} 22.0.1-1" for n in
                              ("llvm", "llvm-libs", "clang", "lld", "compiler-rt"))
    seen = []

    def fake_run(cmd, **kwargs):
        seen.append(cmd)
        if cmd[0] == "pacman":
            return MagicMock(returncode=0, stdout=pacman_output, stderr="")
        if cmd[:2] == ["clang", "-x"]:
            return MagicMock(returncode=127, stdout="",
                             stderr="clang: symbol lookup error: libclang-cpp.so")
        return MagicMock(returncode=0, stdout="ok", stderr="")

    with patch("sysforge.primitives.run.capture", side_effect=fake_run):
        issues = verify_llvm_install()
    assert any("-fuse-ld=lld" in c for c in seen)
    assert any("clang compile and lld link" in i for i in issues)


def test_verify_llvm_install_flags_a_lagging_clang_libs():
    """3.5.0-B146: clang depends on clang-libs at its exact version, and
    clang-libs holds libclang-cpp: a clang-libs left behind is suite skew."""
    from sysforge.pipeline.stages.toolchain import verify_llvm_install

    versions = {"llvm": "23.1.4-1", "llvm-libs": "23.1.4-1", "clang": "23.1.4-1",
                "clang-libs": "23.1.3-4", "lld": "23.1.4-1", "compiler-rt": "23.1.4-1"}
    pacman_output = "\n".join(f"{n} {v}" for n, v in versions.items())

    def fake_run(cmd, **kwargs):
        if cmd[0] == "pacman":
            return MagicMock(returncode=0, stdout=pacman_output, stderr="")
        if cmd[0] == "llvm-config":
            return MagicMock(returncode=0, stdout="X86 AMDGPU NVPTX\n", stderr="")
        return MagicMock(returncode=0, stdout="ok", stderr="")

    with patch("sysforge.primitives.run.capture", side_effect=fake_run):
        issues = verify_llvm_install(expected_targets=["X86"])
    assert any("clang-libs" in i for i in issues), issues

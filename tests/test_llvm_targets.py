"""
test_llvm_targets.py — resolution logic for LLVM_TARGETS_TO_BUILD and the
pkgbuild_patcher injection that consumes it.
"""
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))


from sysforge.primitives.llvm_targets import resolve_llvm_targets
from sysforge.build.makepkg_wrapper import _maybe_patch_llvm_targets
from sysforge.primitives.pkgbuild_meta import parse_pkgbuild
from sysforge.primitives.pkgbuild_patcher import (
    PkgbuildPatchError,
    _find_cmake_configure_anchor,
    is_llvm_pkgbase,
    patch_llvm_dir,
    LLVM_PGO_HOST_TOOLS,
    _PGO_RT_SENTINEL,
    patch_llvm_pgo,
    render_llvm_pgo_runtime_block,
    patch_llvm_targets,
    patch_staged_build_rpath,
    validate_patched_pkgbuild,
)


# ---------------------------------------------------------------------------
# resolve_llvm_targets
# ---------------------------------------------------------------------------

def _write_toolchain(path, body):
    path.write_text(body)


def _write_hardware(path, llvm_targets=None):
    body = '[hardware]\nhost_arch = "x86_64"\n'
    if llvm_targets is not None:
        body += "llvm_targets = [{}]\n".format(
            ", ".join(f'"{t}"' for t in llvm_targets)
        )
    path.write_text(body)


def test_resolve_no_files_returns_none(tmp_path):
    """Both files absent → no filtering."""
    assert resolve_llvm_targets(
        tmp_path / "missing-tc.toml",
        tmp_path / "missing-hw.toml",
    ) is None


def test_resolve_hardware_only(tmp_path):
    """No toolchain override → use hardware autodetect."""
    hw = tmp_path / "hardware_profile.toml"
    _write_hardware(hw, ["X86", "AMDGPU", "NVPTX"])
    result = resolve_llvm_targets(tmp_path / "missing-tc.toml", hw)
    assert result == ["X86", "AMDGPU", "NVPTX"]


def test_resolve_explicit_override_wins(tmp_path):
    """toolchain.toml [llvm] targets wins over hardware autodetect — but the
    mandatory AMDGPU baseline is still appended (the system-mesa invariant
    overrides even an explicit list; only `targets = []` opts out)."""
    tc = tmp_path / "toolchain.toml"
    hw = tmp_path / "hardware_profile.toml"
    _write_toolchain(tc, '[llvm]\ntargets = ["X86", "AArch64"]\n')
    _write_hardware(hw, ["X86", "AMDGPU", "NVPTX"])
    result = resolve_llvm_targets(tc, hw)
    assert result == ["X86", "AArch64", "AMDGPU"]


def test_resolve_empty_override_disables_filtering(tmp_path):
    """[llvm] targets = [] means "force build all targets" → return None."""
    tc = tmp_path / "toolchain.toml"
    hw = tmp_path / "hardware_profile.toml"
    _write_toolchain(tc, "[llvm]\ntargets = []\n")
    _write_hardware(hw, ["X86", "AMDGPU"])
    assert resolve_llvm_targets(tc, hw) is None


def test_resolve_section_absent_falls_through(tmp_path):
    """toolchain.toml without [llvm] section → fall through to hardware (with
    the AMDGPU baseline appended to the autodetected set)."""
    tc = tmp_path / "toolchain.toml"
    hw = tmp_path / "hardware_profile.toml"
    _write_toolchain(tc, "enabled = false\n")
    _write_hardware(hw, ["X86"])
    assert resolve_llvm_targets(tc, hw) == ["X86", "AMDGPU"]


def test_resolve_malformed_toolchain_falls_through(tmp_path):
    tc = tmp_path / "toolchain.toml"
    hw = tmp_path / "hardware_profile.toml"
    _write_toolchain(tc, "this is not valid TOML [[\n")
    _write_hardware(hw, ["X86"])
    assert resolve_llvm_targets(tc, hw) == ["X86", "AMDGPU"]


def test_resolve_targets_not_a_list_is_ignored(tmp_path):
    tc = tmp_path / "toolchain.toml"
    hw = tmp_path / "hardware_profile.toml"
    _write_toolchain(tc, '[llvm]\ntargets = "X86"\n')
    _write_hardware(hw, ["X86", "AMDGPU"])
    assert resolve_llvm_targets(tc, hw) == ["X86", "AMDGPU"]


# ---------------------------------------------------------------------------
# System-consumer baseline enforcement at the RESOLUTION layer — a cached or
# hand-edited hardware_profile.toml that drops AMDGPU (bypassing
# derive_llvm_targets) must still resolve to a set that carries it. This is the
# layer the bricked-desktop bug slipped through: the fix lived in derivation,
# but the build resolves from the cached file.
# ---------------------------------------------------------------------------

def test_resolve_stale_profile_without_amdgpu_gets_it_appended(tmp_path):
    """The exact bug: a profile written before the baseline existed
    (`["X86", "NVPTX"]`) is re-augmented with AMDGPU at resolution time."""
    hw = tmp_path / "hardware_profile.toml"
    _write_hardware(hw, ["X86", "NVPTX"])
    assert resolve_llvm_targets(tmp_path / "missing-tc.toml", hw) == [
        "X86", "NVPTX", "AMDGPU",
    ]


def test_resolve_amdgpu_already_present_not_duplicated(tmp_path):
    hw = tmp_path / "hardware_profile.toml"
    _write_hardware(hw, ["X86", "AMDGPU", "NVPTX"])
    result = resolve_llvm_targets(tmp_path / "missing-tc.toml", hw)
    assert result is not None
    assert result == ["X86", "AMDGPU", "NVPTX"]
    assert result.count("AMDGPU") == 1


def test_resolve_explicit_targets_without_amdgpu_gets_it(tmp_path):
    """An explicit toolchain.toml list that omits AMDGPU is still augmented —
    the system-mesa invariant is not user-overridable except via `[] = all`."""
    tc = tmp_path / "toolchain.toml"
    _write_toolchain(tc, '[llvm]\ntargets = ["X86", "NVPTX"]\n')
    assert resolve_llvm_targets(tc, tmp_path / "missing-hw.toml") == [
        "X86", "NVPTX", "AMDGPU",
    ]


def test_resolve_empty_override_stays_none_no_baseline(tmp_path):
    """`targets = []` (build all) must NOT be turned into ["AMDGPU"] — it stays
    None (no filtering), which already builds every target including AMDGPU."""
    tc = tmp_path / "toolchain.toml"
    _write_toolchain(tc, "[llvm]\ntargets = []\n")
    assert resolve_llvm_targets(tc, tmp_path / "missing-hw.toml") is None


# ---------------------------------------------------------------------------
# derive_llvm_targets — autodetected set, incl. the mandatory AMDGPU baseline
#
# AMDGPU must appear on EVERY recognised-arch host (even nvidia/intel-only),
# because Arch's mesa links the AMDGPU + host-CPU target-init symbols from
# libgallium unconditionally. Dropping AMDGPU from a rebuilt system libLLVM
# bricks the whole EGL/GL desktop — the regression this guards against.
# ---------------------------------------------------------------------------

def test_derive_nvidia_host_appends_amdgpu():
    from sysforge.pipeline.stages.hardware import derive_llvm_targets
    assert derive_llvm_targets("x86_64", ["nvidia"]) == ["X86", "NVPTX", "AMDGPU"]


def test_derive_amd_host_keeps_amdgpu_once():
    """AMD GPU already pulls in AMDGPU via the vendor map; the baseline must
    not duplicate it."""
    from sysforge.pipeline.stages.hardware import derive_llvm_targets
    result = derive_llvm_targets("x86_64", ["amd"])
    assert result == ["X86", "AMDGPU"]
    assert result.count("AMDGPU") == 1


def test_derive_intel_only_host_still_gets_amdgpu():
    from sysforge.pipeline.stages.hardware import derive_llvm_targets
    assert derive_llvm_targets("x86_64", ["intel"]) == ["X86", "AMDGPU"]


def test_derive_no_gpu_host_still_gets_amdgpu():
    from sysforge.pipeline.stages.hardware import derive_llvm_targets
    assert derive_llvm_targets("x86_64", []) == ["X86", "AMDGPU"]


def test_derive_multi_gpu_amdgpu_appears_once():
    from sysforge.pipeline.stages.hardware import derive_llvm_targets
    result = derive_llvm_targets("x86_64", ["amd", "nvidia"])
    assert result == ["X86", "AMDGPU", "NVPTX"]
    assert result.count("AMDGPU") == 1


def test_derive_aarch64_host_gets_amdgpu():
    """Baseline applies to every recognised arch, not just x86_64."""
    from sysforge.pipeline.stages.hardware import derive_llvm_targets
    assert derive_llvm_targets("aarch64", ["nvidia"]) == ["AArch64", "NVPTX", "AMDGPU"]


def test_derive_unrecognised_arch_returns_empty_no_filtering():
    """Unknown arch → [] (no filtering = upstream builds all targets), which
    is also safe for mesa since AMDGPU is then built anyway."""
    from sysforge.pipeline.stages.hardware import derive_llvm_targets
    assert derive_llvm_targets("s390x", ["amd"]) == []


# ---------------------------------------------------------------------------
# is_llvm_pkgbase
# ---------------------------------------------------------------------------

def test_is_llvm_pkgbase_matches():
    for name in ("llvm", "llvm-git", "lib32-llvm", "clang", "clang-git",
                "compiler-rt", "lld", "lib32-compiler-rt"):
        assert is_llvm_pkgbase(name), name


def test_is_llvm_pkgbase_rejects():
    for name in ("rust", "ocaml-llvm", "spirv-llvm-translator", "polly",
                 "openmp", "", None):
        assert not is_llvm_pkgbase(name), name


# ---------------------------------------------------------------------------
# patch_llvm_targets
# ---------------------------------------------------------------------------

_PKGBUILD_NO_TARGETS = """\
pkgname=llvm
pkgver=20.0.0
pkgrel=1
build() {
  cd "$srcdir/llvm"
  cmake -B build -S . \\
      -DCMAKE_BUILD_TYPE=Release \\
      -DLLVM_HOST_TRIPLE=x86_64-pc-linux-gnu
  ninja -C build
}
"""

_PKGBUILD_WITH_TARGETS = """\
pkgname=llvm
build() {
  cmake -B build -S . \\
      -DLLVM_TARGETS_TO_BUILD="X86;AArch64;ARM;RISCV;PowerPC" \\
      -DCMAKE_BUILD_TYPE=Release
  ninja -C build
}
"""

_PKGBUILD_NO_CMAKE = """\
pkgname=llvm
build() {
  meson setup build --buildtype=release
  meson compile -C build
}
"""


def test_patch_injects_when_absent(tmp_path):
    p = tmp_path / "PKGBUILD.sysforge"
    p.write_text(_PKGBUILD_NO_TARGETS)
    changed = patch_llvm_targets(p, ["X86", "AMDGPU", "NVPTX"])
    assert changed is True
    new = p.read_text()
    assert '-DLLVM_TARGETS_TO_BUILD="X86;AMDGPU;NVPTX"' in new
    # Existing args preserved.
    assert "-DCMAKE_BUILD_TYPE=Release" in new
    assert "-DLLVM_HOST_TRIPLE=x86_64-pc-linux-gnu" in new


def test_patch_replaces_when_present(tmp_path):
    p = tmp_path / "PKGBUILD.sysforge"
    p.write_text(_PKGBUILD_WITH_TARGETS)
    changed = patch_llvm_targets(p, ["X86", "AMDGPU", "NVPTX"])
    assert changed is True
    new = p.read_text()
    assert '-DLLVM_TARGETS_TO_BUILD="X86;AMDGPU;NVPTX"' in new
    # Old value gone.
    assert "AArch64;ARM;RISCV" not in new


def test_patch_idempotent(tmp_path):
    p = tmp_path / "PKGBUILD.sysforge"
    p.write_text(_PKGBUILD_WITH_TARGETS)
    patch_llvm_targets(p, ["X86", "AMDGPU", "NVPTX"])
    snapshot = p.read_text()
    second = patch_llvm_targets(p, ["X86", "AMDGPU", "NVPTX"])
    assert second is False
    assert p.read_text() == snapshot


def test_patch_no_cmake_logs_warn_and_skips(tmp_path):
    p = tmp_path / "PKGBUILD.sysforge"
    p.write_text(_PKGBUILD_NO_CMAKE)
    changed = patch_llvm_targets(p, ["X86"])
    assert changed is False
    assert p.read_text() == _PKGBUILD_NO_CMAKE


def test_patch_empty_targets_is_noop(tmp_path):
    p = tmp_path / "PKGBUILD.sysforge"
    p.write_text(_PKGBUILD_NO_TARGETS)
    changed = patch_llvm_targets(p, [])
    assert changed is False
    assert p.read_text() == _PKGBUILD_NO_TARGETS


# ---------------------------------------------------------------------------
# patch_llvm_dir — force find_package(LLVM) at a staged libLLVM prefix
# (toolchain PGO passes 1b/3b/3c). Mirrors patch_llvm_targets.
# ---------------------------------------------------------------------------

_STAGED_LLVM_DIR = "/var/tmp/sysforge-llvm-stage3/usr/lib/cmake/llvm"


def test_patch_llvm_dir_injects_after_cmake(tmp_path):
    p = tmp_path / "PKGBUILD.sysforge"
    p.write_text(_PKGBUILD_NO_TARGETS)
    changed = patch_llvm_dir(p, _STAGED_LLVM_DIR)
    assert changed is True
    new = p.read_text()
    assert f'-DLLVM_DIR="{_STAGED_LLVM_DIR}"' in new
    # Existing cmake args preserved.
    assert "-DCMAKE_BUILD_TYPE=Release" in new


def test_patch_llvm_dir_idempotent(tmp_path):
    p = tmp_path / "PKGBUILD.sysforge"
    p.write_text(_PKGBUILD_NO_TARGETS)
    patch_llvm_dir(p, _STAGED_LLVM_DIR)
    snapshot = p.read_text()
    second = patch_llvm_dir(p, _STAGED_LLVM_DIR)
    assert second is False
    assert p.read_text() == snapshot


def test_patch_llvm_dir_replaces_when_present(tmp_path):
    p = tmp_path / "PKGBUILD.sysforge"
    p.write_text(
        'pkgname=clang\nbuild() {\n'
        '  cmake .. -DLLVM_DIR="/usr/lib/cmake/llvm"\n}\n'
    )
    changed = patch_llvm_dir(p, _STAGED_LLVM_DIR)
    assert changed is True
    new = p.read_text()
    assert f'-DLLVM_DIR="{_STAGED_LLVM_DIR}"' in new
    assert '/usr/lib/cmake/llvm"' not in new.replace(_STAGED_LLVM_DIR, "")


def test_patch_llvm_dir_no_cmake_skips(tmp_path):
    p = tmp_path / "PKGBUILD.sysforge"
    p.write_text(_PKGBUILD_NO_CMAKE)
    changed = patch_llvm_dir(p, _STAGED_LLVM_DIR)
    assert changed is False
    assert p.read_text() == _PKGBUILD_NO_CMAKE


def test_patch_llvm_dir_empty_is_noop(tmp_path):
    p = tmp_path / "PKGBUILD.sysforge"
    p.write_text(_PKGBUILD_NO_TARGETS)
    changed = patch_llvm_dir(p, "")
    assert changed is False
    assert p.read_text() == _PKGBUILD_NO_TARGETS


def test_patch_llvm_dir_not_confused_by_distribution_components(tmp_path):
    """-DLLVM_DISTRIBUTION_COMPONENTS=… must not be mistaken for LLVM_DIR."""
    p = tmp_path / "PKGBUILD.sysforge"
    p.write_text(
        'pkgname=clang\nbuild() {\n'
        '  cmake .. -DLLVM_DISTRIBUTION_COMPONENTS="clang;clang-resource-headers"\n}\n'
    )
    changed = patch_llvm_dir(p, _STAGED_LLVM_DIR)
    assert changed is True
    new = p.read_text()
    assert f'-DLLVM_DIR="{_STAGED_LLVM_DIR}"' in new
    # The distribution-components arg is untouched.
    assert '-DLLVM_DISTRIBUTION_COMPONENTS="clang;clang-resource-headers"' in new


# ---------------------------------------------------------------------------
# patch_staged_build_rpath — a staged build runs build-tree tools that load the
# staged libLLVM (clang's clang-tidy-confusable-chars-gen), so CMAKE_SKIP_RPATH
# must narrow to CMAKE_SKIP_INSTALL_RPATH: build tree keeps llvm_setup_rpath's
# ${LLVM_LIBRARY_DIR} entry, installed binaries still ship RPATH-free (3.3.0-B5).
# ---------------------------------------------------------------------------

_PKGBUILD_SKIP_RPATH_ARRAY = (
    "pkgname=clang\nbuild() {\n"
    "  local cmake_args=(\n"
    "    -G Ninja\n"
    "    -DCMAKE_INSTALL_PREFIX=/usr\n"
    "    -DCMAKE_SKIP_RPATH=ON\n"
    "    -DLLVM_LINK_LLVM_DYLIB=ON\n"
    "  )\n"
    '  cmake .. "${cmake_args[@]}"\n'
    "}\n"
)


def test_patch_staged_build_rpath_narrows_skip_rpath(tmp_path):
    p = tmp_path / "PKGBUILD.sysforge"
    p.write_text(_PKGBUILD_SKIP_RPATH_ARRAY)
    assert patch_staged_build_rpath(p) is True
    new = p.read_text()
    assert "-DCMAKE_SKIP_RPATH" not in new
    assert "    -DCMAKE_SKIP_INSTALL_RPATH=ON\n" in new
    assert "-DLLVM_LINK_LLVM_DYLIB=ON" in new


@pytest.mark.parametrize("spelling, expected", [
    ("-D CMAKE_SKIP_RPATH=ON", "-D CMAKE_SKIP_INSTALL_RPATH=ON"),
    ("-DCMAKE_SKIP_RPATH:BOOL=ON", "-DCMAKE_SKIP_INSTALL_RPATH:BOOL=ON"),
    ("-DCMAKE_SKIP_RPATH=YES", "-DCMAKE_SKIP_INSTALL_RPATH=YES"),
])
def test_patch_staged_build_rpath_spellings(tmp_path, spelling, expected):
    """The `-D KEY` spaced form (spirv-llvm-translator) and type tags keep their
    own spacing/tag/value — only the variable name changes."""
    p = tmp_path / "PKGBUILD.sysforge"
    p.write_text(f"pkgname=x\nbuild() {{\n  cmake -B build {spelling}\n}}\n")
    assert patch_staged_build_rpath(p) is True
    assert expected in p.read_text()


def test_patch_staged_build_rpath_leaves_off_value(tmp_path):
    """CMAKE_SKIP_RPATH=OFF already keeps the build RPATH — nothing to narrow."""
    text = "pkgname=x\nbuild() {\n  cmake -B build -DCMAKE_SKIP_RPATH=OFF\n}\n"
    p = tmp_path / "PKGBUILD.sysforge"
    p.write_text(text)
    assert patch_staged_build_rpath(p) is False
    assert p.read_text() == text


def test_patch_staged_build_rpath_absent_is_noop(tmp_path):
    """lld-style PKGBUILD that never sets SKIP_RPATH: build RPATH is already on."""
    p = tmp_path / "PKGBUILD.sysforge"
    p.write_text(_PKGBUILD_NO_TARGETS)
    assert patch_staged_build_rpath(p) is False
    assert p.read_text() == _PKGBUILD_NO_TARGETS


def test_patch_staged_build_rpath_idempotent_and_validates(tmp_path):
    original = tmp_path / "PKGBUILD"
    original.write_text(_PKGBUILD_SKIP_RPATH_ARRAY)
    patched = tmp_path / "PKGBUILD.sysforge"
    patched.write_text(_PKGBUILD_SKIP_RPATH_ARRAY)
    assert patch_staged_build_rpath(patched) is True
    snapshot = patched.read_text()
    assert patch_staged_build_rpath(patched) is False
    assert patched.read_text() == snapshot
    assert patch_llvm_dir(patched, _STAGED_LLVM_DIR) is True
    validate_patched_pkgbuild(original, patched)  # must not raise


def test_apply_staged_llvm_patches_wires_dir_and_rpath(tmp_path):
    """The wrapper's staged-pass seam applies both rewrites together."""
    from sysforge.build.makepkg_wrapper import _apply_staged_llvm_patches
    p = tmp_path / "PKGBUILD.sysforge"
    p.write_text(_PKGBUILD_SKIP_RPATH_ARRAY)
    assert _apply_staged_llvm_patches(p, _STAGED_LLVM_DIR) is True
    new = p.read_text()
    assert f'-DLLVM_DIR="{_STAGED_LLVM_DIR}"' in new
    assert "-DCMAKE_SKIP_INSTALL_RPATH=ON" in new


def test_apply_staged_llvm_patches_unstaged_is_noop(tmp_path):
    """No staged prefix (ordinary build): SKIP_RPATH stays as the PKGBUILD wrote it."""
    from sysforge.build.makepkg_wrapper import _apply_staged_llvm_patches
    p = tmp_path / "PKGBUILD.sysforge"
    p.write_text(_PKGBUILD_SKIP_RPATH_ARRAY)
    assert _apply_staged_llvm_patches(p, None) is False
    assert p.read_text() == _PKGBUILD_SKIP_RPATH_ARRAY


# ---------------------------------------------------------------------------
# Composition: targets + dir injected on the same cmake invocation must stay
# on one logical command (both injectors run on the toolchain non-pgo passes).
# ---------------------------------------------------------------------------

def _logical_lines(text: str) -> list[str]:
    """Join bash line-continuations (`\\` + newline) into single logical lines."""
    return text.replace("\\\n", " ").splitlines()


def _assert_no_orphaned_cmake_arg(text: str):
    """Every `-D` arg must ride a `cmake` command, not stand alone (which bash
    would run as a command -> 'command not found', exit 4)."""
    logical = _logical_lines(text)
    orphans = [ln for ln in logical if ln.strip().startswith("-D")]
    assert not orphans, f"orphaned -D arg(s) not attached to cmake: {orphans!r}"


def test_patch_targets_then_dir_compose_single_line_cmake(tmp_path):
    """Regression: applying patch_llvm_targets then patch_llvm_dir to the Arch
    single-line `cmake .. "${cmake_args[@]}"` shape must keep BOTH -D args on the
    one cmake command. The buggy version spliced the 2nd injection into the 1st's
    continuation, orphaning -DLLVM_TARGETS_TO_BUILD (PKGBUILD line: command not
    found, build() exit 4)."""
    p = tmp_path / "PKGBUILD.sysforge"
    p.write_text('pkgname=clang\nbuild() {\n  cmake .. "${cmake_args[@]}"\n  ninja\n}\n')
    # Production order: targets first (via _maybe_patch_llvm_targets), then dir.
    assert patch_llvm_targets(p, ["X86", "NVPTX"]) is True
    assert patch_llvm_dir(p, _STAGED_LLVM_DIR) is True
    text = p.read_text()
    _assert_no_orphaned_cmake_arg(text)
    cmake_logical = [ln for ln in _logical_lines(text) if ln.lstrip().startswith("cmake ")]
    assert len(cmake_logical) == 1
    assert '-DLLVM_TARGETS_TO_BUILD="X86;NVPTX"' in cmake_logical[0]
    assert f'-DLLVM_DIR="{_STAGED_LLVM_DIR}"' in cmake_logical[0]


def test_patch_dir_then_targets_compose_order_independent(tmp_path):
    """Composition must hold regardless of injection order."""
    p = tmp_path / "PKGBUILD.sysforge"
    p.write_text('pkgname=clang\nbuild() {\n  cmake .. "${cmake_args[@]}"\n  ninja\n}\n')
    assert patch_llvm_dir(p, _STAGED_LLVM_DIR) is True
    assert patch_llvm_targets(p, ["X86", "NVPTX"]) is True
    text = p.read_text()
    _assert_no_orphaned_cmake_arg(text)
    cmake_logical = [ln for ln in _logical_lines(text) if ln.lstrip().startswith("cmake ")]
    assert len(cmake_logical) == 1
    assert '-DLLVM_TARGETS_TO_BUILD="X86;NVPTX"' in cmake_logical[0]
    assert f'-DLLVM_DIR="{_STAGED_LLVM_DIR}"' in cmake_logical[0]


def test_patch_compose_on_multiline_cmake(tmp_path):
    """A `\\`-continued multi-line cmake invocation: both injections append after
    the statement's true end, never splitting an existing continuation."""
    p = tmp_path / "PKGBUILD.sysforge"
    p.write_text(_PKGBUILD_NO_TARGETS)   # multi-line `cmake -B build -S . \ ...`
    assert patch_llvm_targets(p, ["X86", "NVPTX"]) is True
    assert patch_llvm_dir(p, _STAGED_LLVM_DIR) is True
    text = p.read_text()
    _assert_no_orphaned_cmake_arg(text)
    cmake_logical = [ln for ln in _logical_lines(text) if ln.lstrip().startswith("cmake ")]
    assert len(cmake_logical) == 1
    # Upstream args preserved alongside both injected ones.
    assert "-DCMAKE_BUILD_TYPE=Release" in cmake_logical[0]
    assert "-DLLVM_HOST_TRIPLE=x86_64-pc-linux-gnu" in cmake_logical[0]
    assert '-DLLVM_TARGETS_TO_BUILD="X86;NVPTX"' in cmake_logical[0]
    assert f'-DLLVM_DIR="{_STAGED_LLVM_DIR}"' in cmake_logical[0]


# ---------------------------------------------------------------------------
# _maybe_patch_llvm_targets — wiring used by both `update --patch-pkgbuild`
# and `run toolchain` paths in makepkg_wrapper._run_build.
# ---------------------------------------------------------------------------

def _llvm_path_with_hw(tmp_path, llvm_targets):
    """Build a PKGBUILD.sysforge + matching state_dir/hardware_profile.toml."""
    pkgbuild = tmp_path / "PKGBUILD.sysforge"
    pkgbuild.write_text(_PKGBUILD_NO_TARGETS)
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    _write_hardware(state_dir / "hardware_profile.toml", llvm_targets)
    return pkgbuild, state_dir


def test_maybe_patch_llvm_targets_injects_for_llvm(tmp_path):
    """Explicit state_dir_override → patcher reads hardware_profile.toml from
    the caller-supplied path (round-2 fix: caller pins the state dir, so the
    patcher and the writer can't disagree even when env vars differ).

    Regression for the bricked-desktop bug: a cached hardware_profile.toml that
    predates the AMDGPU baseline (`["X86", "NVPTX"]`, an nvidia host) must STILL
    inject AMDGPU — the resolution layer (resolve_or_detect_llvm_targets) re-adds
    it even though the cached file bypasses derive_llvm_targets. Without this the
    rebuilt system libLLVM drops AMDGPU and mesa black-screens the desktop."""
    pkgbuild, state_dir = _llvm_path_with_hw(tmp_path, ["X86", "NVPTX"])
    pkgmeta = {"globals": {"pkgname": ["llvm", "llvm-libs"]}}
    with patch(
        "sysforge.build.makepkg_wrapper.TOOLCHAIN_PATH",
        tmp_path / "missing-toolchain.toml",
    ):
        _maybe_patch_llvm_targets(pkgbuild, pkgmeta, state_dir_override=state_dir)
    assert '-DLLVM_TARGETS_TO_BUILD="X86;NVPTX;AMDGPU"' in pkgbuild.read_text()


def test_maybe_patch_llvm_targets_skips_non_llvm(tmp_path):
    pkgbuild, state_dir = _llvm_path_with_hw(tmp_path, ["X86", "NVPTX"])
    pkgmeta = {"globals": {"pkgname": "htop"}}
    with patch(
        "sysforge.build.makepkg_wrapper.TOOLCHAIN_PATH",
        tmp_path / "missing-toolchain.toml",
    ):
        _maybe_patch_llvm_targets(pkgbuild, pkgmeta, state_dir_override=state_dir)
    assert "LLVM_TARGETS_TO_BUILD" not in pkgbuild.read_text()


def test_maybe_patch_llvm_targets_skips_lib32(tmp_path):
    """lib32-* LLVM packages must NOT have their target set reduced — they share
    the all-target 64-bit headers, so a reduced LLVM_TARGETS_TO_BUILD breaks
    lib32-clang's offload-tool links. The patcher leaves them untouched."""
    pkgbuild, state_dir = _llvm_path_with_hw(tmp_path, ["X86", "NVPTX"])
    pkgmeta = {"globals": {"pkgname": ["lib32-llvm", "lib32-llvm-libs"]}}
    with patch(
        "sysforge.build.makepkg_wrapper.TOOLCHAIN_PATH",
        tmp_path / "missing-toolchain.toml",
    ):
        _maybe_patch_llvm_targets(pkgbuild, pkgmeta, state_dir_override=state_dir)
    assert "LLVM_TARGETS_TO_BUILD" not in pkgbuild.read_text()


def test_maybe_patch_llvm_targets_falls_back_to_live_detect(tmp_path):
    """Round-3: LLVM pkgbase + missing hardware_profile.toml → live detection
    (uname/lspci) is used and the patch IS applied. This is the round-2 silent
    failure mode — the env-var-missing-shell case where there's simply no
    profile to read; the patcher must still work."""
    pkgbuild = tmp_path / "PKGBUILD.sysforge"
    pkgbuild.write_text(_PKGBUILD_NO_TARGETS)
    state_dir = tmp_path / "state"
    state_dir.mkdir()  # Empty — no hardware_profile.toml.
    pkgmeta = {"globals": {"pkgname": ["llvm", "llvm-libs"]}}
    fake_lspci_stdout = (
        "00:00.0 Host bridge: AMD Starship/Matisse Root Complex\n"
        "01:00.0 VGA compatible controller: NVIDIA Corporation Foo [GeForce RTX 5070]\n"
    )
    fake_lspci = SimpleNamespace(returncode=0, stdout=fake_lspci_stdout)
    fake_uname = SimpleNamespace(machine="x86_64")
    with patch(
        "sysforge.build.makepkg_wrapper.TOOLCHAIN_PATH",
        tmp_path / "missing-toolchain.toml",
    ), patch(
        "sysforge.primitives.run.subprocess.run",
        return_value=fake_lspci,
    ), patch("os.uname", return_value=fake_uname):
        _maybe_patch_llvm_targets(pkgbuild, pkgmeta, state_dir_override=state_dir)
    # AMDGPU is always appended (system mesa links it regardless of GPU).
    assert '-DLLVM_TARGETS_TO_BUILD="X86;NVPTX;AMDGPU"' in pkgbuild.read_text()


def test_maybe_patch_llvm_targets_force_all_short_circuits_live(tmp_path):
    """Round-3: explicit ``[llvm] targets = []`` (force-all override) must NOT
    fall through to live detection — the user said "build all targets," and
    live detection on this box would yield only the autodetected set, which
    is the opposite of what they asked for."""
    pkgbuild = tmp_path / "PKGBUILD.sysforge"
    pkgbuild.write_text(_PKGBUILD_NO_TARGETS)
    tc = tmp_path / "toolchain.toml"
    _write_toolchain(tc, "[llvm]\ntargets = []\n")
    pkgmeta = {"globals": {"pkgname": ["llvm", "llvm-libs"]}}
    state_dir = tmp_path / "state"
    state_dir.mkdir()  # No hardware_profile.toml; live would otherwise fire.
    with patch(
        "sysforge.build.makepkg_wrapper.TOOLCHAIN_PATH", tc,
    ), patch("sysforge.primitives.run.subprocess.run") as mock_run:
        _maybe_patch_llvm_targets(pkgbuild, pkgmeta, state_dir_override=state_dir)
    assert "LLVM_TARGETS_TO_BUILD" not in pkgbuild.read_text()
    mock_run.assert_not_called()


# ---------------------------------------------------------------------------
# resolve_or_detect_llvm_targets — composed file-based + live detection
# ---------------------------------------------------------------------------

def test_resolve_or_detect_prefers_hardware_profile(tmp_path):
    """When hardware_profile.toml has llvm_targets, live detection isn't
    invoked even though it would also succeed."""
    from sysforge.primitives.llvm_targets import resolve_or_detect_llvm_targets
    hw = tmp_path / "hardware_profile.toml"
    _write_hardware(hw, ["X86", "AMDGPU"])
    with patch("sysforge.primitives.run.subprocess.run") as mock_run:
        result = resolve_or_detect_llvm_targets(tmp_path / "missing-tc.toml", hw)
    assert result == ["X86", "AMDGPU"]
    mock_run.assert_not_called()


def test_resolve_or_detect_falls_back_to_live(tmp_path):
    from sysforge.primitives.llvm_targets import resolve_or_detect_llvm_targets
    fake_lspci = SimpleNamespace(
        returncode=0,
        stdout="01:00.0 VGA compatible controller: NVIDIA Corporation Foo\n",
    )
    fake_uname = SimpleNamespace(machine="x86_64")
    with patch(
        "sysforge.primitives.run.subprocess.run",
        return_value=fake_lspci,
    ), patch("os.uname", return_value=fake_uname):
        result = resolve_or_detect_llvm_targets(
            tmp_path / "missing-tc.toml", tmp_path / "missing-hw.toml",
        )
    # AMDGPU is always appended — system mesa links it regardless of GPU.
    assert result == ["X86", "NVPTX", "AMDGPU"]


def test_resolve_or_detect_lspci_failure_is_non_fatal(tmp_path):
    """lspci missing/erroring → CPU target + the AMDGPU baseline (still useful)."""
    from sysforge.primitives.llvm_targets import resolve_or_detect_llvm_targets
    fake_lspci = SimpleNamespace(returncode=1, stdout="")
    fake_uname = SimpleNamespace(machine="x86_64")
    with patch(
        "sysforge.primitives.run.subprocess.run",
        return_value=fake_lspci,
    ), patch("os.uname", return_value=fake_uname):
        result = resolve_or_detect_llvm_targets(
            tmp_path / "missing-tc.toml", tmp_path / "missing-hw.toml",
        )
    # No GPU detected, but AMDGPU is still mandatory for system mesa.
    assert result == ["X86", "AMDGPU"]


# ---------------------------------------------------------------------------
# _find_cmake_configure_anchor — structurally-correct cmake-command selection
# ---------------------------------------------------------------------------

def test_anchor_skips_bare_dep_array_cmake():
    """A bare `cmake` element in a multi-line `makedepends=(...)` array must NOT
    be chosen as the injection anchor — this is the spirv-llvm-translator
    exit-12 brick (a `-D…` arg spliced into the dependency array)."""
    text = (
        "makedepends=(\n  cmake\n  ninja\n)\n"
        "build() {\n  cmake -S . -B build -G Ninja\n}\n"
    )
    m = _find_cmake_configure_anchor(text)
    assert m is not None
    # The chosen anchor is the real command (it has same-line args), never the
    # bare array element.
    assert "-S . -B build" in m.group("rest")


def test_anchor_skips_action_mode_cmake():
    """`cmake --build` / `cmake --install` ignore -D cache args; the anchor must
    fall through to the configure invocation even when an action-mode call comes
    first in source order."""
    text = (
        "build() {\n"
        "  cmake --build build\n"      # action-mode, first — must be skipped
        "  cmake -S . -B build\n"      # the configure call we want
        "}\n"
    )
    m = _find_cmake_configure_anchor(text)
    assert m is not None
    assert m.group("rest").startswith("-S")


def test_anchor_none_when_no_cmake_command():
    """No cmake *command* (only a build system swap) → no anchor."""
    assert _find_cmake_configure_anchor("build() {\n  meson setup build\n}\n") is None


# ---------------------------------------------------------------------------
# validate_patched_pkgbuild — fast, build-free post-patch structural gate.
# G1: dependency/identity arrays unchanged. G2: managed -D args ride a cmake cmd.
# ---------------------------------------------------------------------------

_FIXTURES = Path(__file__).parent / "data" / "PKGBUILDs"


def test_validate_real_spirv_fixture_round_trip(tmp_path):
    """End-to-end on the real regression shape: injecting -DLLVM_DIR into the
    spirv fixture must leave makedepends intact (anchor lands on the real cmake
    command), and validation passes."""
    original = _FIXTURES / "spirv-llvm-translator.PKGBUILD"
    patched = tmp_path / "PKGBUILD.sysforge"
    patched.write_text(original.read_text())
    assert patch_llvm_dir(patched, _STAGED_LLVM_DIR) is True
    validate_patched_pkgbuild(original, patched)  # must not raise
    meta = parse_pkgbuild(patched)["globals"]
    assert meta["makedepends"] == ["cmake", "git", "llvm", "ninja", "spirv-headers"]
    assert f'-DLLVM_DIR="{_STAGED_LLVM_DIR}"' in patched.read_text()


def test_validate_g1_rejects_dep_array_corruption(tmp_path):
    """G1: a -D arg that landed inside makedepends=() (the pre-fix spirv brick)
    changes the parsed dependency array → PkgbuildPatchError."""
    original = tmp_path / "PKGBUILD"
    original.write_text(
        "pkgname=foo\nmakedepends=(\n  cmake\n  ninja\n)\n"
        "build() {\n  cmake -S . -B build\n}\n"
    )
    patched = tmp_path / "PKGBUILD.sysforge"
    patched.write_text(
        'pkgname=foo\nmakedepends=(\n  cmake \\\n    -DLLVM_DIR="/x"\n  ninja\n)\n'
        "build() {\n  cmake -S . -B build\n}\n"
    )
    with pytest.raises(PkgbuildPatchError, match="makedepends"):
        validate_patched_pkgbuild(original, patched)


def test_validate_g2_rejects_orphaned_arg(tmp_path):
    """G2: a -D arg orphaned as its own command (the clang composition exit-4
    brick) is caught even though the dependency arrays are untouched."""
    original = tmp_path / "PKGBUILD"
    original.write_text('pkgname=clang\nbuild() {\n  cmake .. "${cmake_args[@]}"\n}\n')
    patched = tmp_path / "PKGBUILD.sysforge"
    # `\ \` is an escaped backslash → the statement ends and -DLLVM_TARGETS_TO_BUILD
    # becomes a standalone command line.
    patched.write_text(
        'pkgname=clang\nbuild() {\n'
        '  cmake .. "${cmake_args[@]}" \\ \\\n'
        '      -DLLVM_DIR="/x"\n'
        '      -DLLVM_TARGETS_TO_BUILD="X86"\n'
        '}\n'
    )
    with pytest.raises(PkgbuildPatchError, match="not attached to a cmake"):
        validate_patched_pkgbuild(original, patched)


def test_validate_passes_on_clean_injection(tmp_path):
    """Both real injectors on the Arch single-line cmake shape produce a file
    that passes both gates."""
    original = tmp_path / "PKGBUILD"
    original.write_text(
        "pkgname=clang\nmakedepends=('llvm' 'cmake')\n"
        'build() {\n  cmake .. "${cmake_args[@]}"\n}\n'
    )
    patched = tmp_path / "PKGBUILD.sysforge"
    patched.write_text(original.read_text())
    assert patch_llvm_targets(patched, ["X86", "NVPTX"]) is True
    assert patch_llvm_dir(patched, _STAGED_LLVM_DIR) is True
    validate_patched_pkgbuild(original, patched)  # must not raise


def test_validate_allows_legitimate_dash_d_array_elements(tmp_path):
    """G2 must not false-positive on legitimate `-D …` *array elements*: the
    spirv fixture's `cmake_options=(-D … )` block carries many of them. Only the
    two managed injected tokens are checked, so the array elements are ignored."""
    original = _FIXTURES / "spirv-llvm-translator.PKGBUILD"
    patched = tmp_path / "PKGBUILD.sysforge"
    patched.write_text(original.read_text())
    assert patch_llvm_dir(patched, _STAGED_LLVM_DIR) is True
    validate_patched_pkgbuild(original, patched)  # must not raise


# ---------------------------------------------------------------------------
# 3.5.0-B14: installed consumers that initialize every target keep them
# ---------------------------------------------------------------------------

def _consumers(monkeypatch, mapping):
    from sysforge.primitives import toolchain_safety
    calls = []

    def fake(*, exclude):
        calls.append(exclude)
        return mapping
    monkeypatch.setattr(toolchain_safety, "consumer_required_targets", fake)
    return calls


def test_resolve_explicit_targets_gain_consumer_backends(tmp_path, monkeypatch):
    _consumers(monkeypatch, {"WebAssembly": ["bpf", "lldb"], "X86": ["mesa"]})
    tc = tmp_path / "toolchain.toml"
    _write_toolchain(tc, '[llvm]\ntargets = ["X86", "NVPTX"]\n')
    assert resolve_llvm_targets(tc, tmp_path / "missing-hw.toml") == [
        "X86", "NVPTX", "AMDGPU", "WebAssembly",
    ]


def test_resolve_hardware_targets_gain_consumer_backends(tmp_path, monkeypatch):
    _consumers(monkeypatch, {"Hexagon": ["lldb"]})
    hw = tmp_path / "hardware_profile.toml"
    _write_hardware(hw, ["X86", "AMDGPU"])
    assert resolve_llvm_targets(tmp_path / "missing-tc.toml", hw) == [
        "X86", "AMDGPU", "Hexagon",
    ]


def test_resolve_consumer_backends_are_named_in_a_warning(tmp_path, monkeypatch, capsys):
    from sysforge import log
    monkeypatch.setattr(log, "_VERBOSITY", 1)
    _consumers(monkeypatch, {"WebAssembly": ["bpf", "lldb"]})
    tc = tmp_path / "toolchain.toml"
    _write_toolchain(tc, '[llvm]\ntargets = ["X86"]\n')
    resolve_llvm_targets(tc, tmp_path / "missing-hw.toml")
    out, err = capsys.readouterr()
    assert "WebAssembly" in out + err and "lldb" in out + err


def test_resolve_consumer_scan_excludes_the_lockstep_suite(tmp_path, monkeypatch):
    from sysforge.primitives.toolchain_preflight import LLVM_LOCKSTEP_SUITE
    calls = _consumers(monkeypatch, {})
    tc = tmp_path / "toolchain.toml"
    _write_toolchain(tc, '[llvm]\ntargets = ["X86"]\n')
    resolve_llvm_targets(tc, tmp_path / "missing-hw.toml")
    assert calls and set(LLVM_LOCKSTEP_SUITE) <= set(calls[0])


def test_resolve_disabled_filtering_never_scans(tmp_path, monkeypatch):
    calls = _consumers(monkeypatch, {"WebAssembly": ["lldb"]})
    tc = tmp_path / "toolchain.toml"
    _write_toolchain(tc, "[llvm]\ntargets = []\n")
    assert resolve_llvm_targets(tc, tmp_path / "missing-hw.toml") is None
    assert calls == []


def test_resolve_consumer_backends_warn_once_in_short_form(tmp_path, monkeypatch, capsys):
    """3.5.0-B27: resolved three times a run, the notice prints once, naming
    each consumer once rather than per target."""
    from sysforge import log
    monkeypatch.setattr(log, "_VERBOSITY", 1)
    _consumers(monkeypatch, {"WebAssembly": ["bpf", "lldb"], "ARM": ["bpf", "lldb"]})
    tc = tmp_path / "toolchain.toml"
    _write_toolchain(tc, '[llvm]\ntargets = ["X86"]\n')
    for _ in range(3):
        resolve_llvm_targets(tc, tmp_path / "missing-hw.toml")
    out, err = capsys.readouterr()
    text = out + err
    assert text.count("keeping 2 LLVM target(s)") == 1
    assert text.count("lldb") == 1


# ---------------------------------------------------------------------------
# 3.5.0-B68: a trailing comment or a chained command
# ---------------------------------------------------------------------------

def _run_build(pkgbuild_text):
    """Source the PKGBUILD with stub cmake/ninja and return what each got."""
    import subprocess
    script = ('cmake() { printf "cmake:%s\\n" "$*"; }\n'
              'ninja() { printf "ninja:%s\\n" "$*"; }\n'
              f"{pkgbuild_text}\nsrcdir=/tmp\nbuild\n")
    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=True)
    return r.stdout


_COMMENT = """\
pkgname=llvm
build() {
  cmake -B build -S . \\
      -DCMAKE_BUILD_TYPE=Release # keep release; "quoted # not a comment"
  ninja -C build
}
"""

_CHAINED = """\
pkgname=llvm
build() {
  cmake -B build -S . -DLLVM_ENABLE_X="a;b" && ninja -C build
}
"""


@pytest.mark.parametrize("text", [_COMMENT, _CHAINED])
def test_injected_arg_reaches_cmake(tmp_path, text):
    from sysforge.primitives.pkgbuild_patcher import validate_patched_pkgbuild
    orig = tmp_path / "PKGBUILD"
    orig.write_text(text)
    p = tmp_path / "PKGBUILD.sysforge"
    p.write_text(text)
    assert patch_llvm_targets(p, ["X86"]) is True
    out = _run_build(p.read_text())
    cmake_line = next(line for line in out.splitlines() if line.startswith("cmake:"))
    assert '-DLLVM_TARGETS_TO_BUILD=X86' in cmake_line
    assert "ninja:-C build" in out
    validate_patched_pkgbuild(orig, p)  # G2 accepts it
    once = p.read_text()
    assert "# keep release" in once or "&& ninja" in once  # remainder kept
    assert once.endswith("\n")
    patch_llvm_targets(p, ["X86"])
    assert p.read_text() == once  # idempotent


def test_g2_refuses_an_arg_behind_a_separator(tmp_path):
    from sysforge.primitives.pkgbuild_patcher import (
        PkgbuildPatchError, validate_patched_pkgbuild,
    )
    orig = tmp_path / "PKGBUILD"
    orig.write_text(_CHAINED)
    p = tmp_path / "PKGBUILD.sysforge"
    p.write_text(_CHAINED.replace("ninja -C build",
                                  'ninja -C build -DLLVM_TARGETS_TO_BUILD="X86"'))
    with pytest.raises(PkgbuildPatchError):
        validate_patched_pkgbuild(orig, p)


# ---------------------------------------------------------------------------
# patch_llvm_pgo — PGO through LLVM's own cmake options (4.0.0-B12). The merged
# llvm PKGBUILD builds its runtimes with the just-built clang, so a CFLAGS
# -fprofile-generate reaches them and breaks their link checks.
# ---------------------------------------------------------------------------

_UNIFIED_LLVM_PKGBUILD = """pkgname=llvm
prepare() {
  cd llvm-project-$pkgver.src
}

build() {
  cd llvm-project-$pkgver.src
  local cmake_args=(
    -G Ninja
    -DCMAKE_BUILD_TYPE=Release
  )

  cmake -S llvm -B build "${cmake_args[@]}"
  local c=$(cd build && echo x)
  cmake -S llvm -B build "${cmake_args[@]}" -DLLVM_DISTRIBUTION_COMPONENTS="$c"
  ninja -C build

  local _target
  for _target in amdgcn-amd-amdhsa nvptx64-nvidia-cuda; do
    cmake -B "build-device-$_target" -S runtimes -G Ninja \\
      -DCMAKE_BUILD_TYPE=Release
  done
}
"""

_STORE = "/var/cache/sysforge/llvm-pgo"
_PROFDATA = f"{_STORE}/clang.profdata"


def _llvm_pkgbuild(tmp_path):
    p = tmp_path / "PKGBUILD.sysforge"
    p.write_text(_UNIFIED_LLVM_PKGBUILD)
    return p


def _first_configure(text):
    start = text.index("cmake -S llvm")
    return text[start:text.index("\n  local", start)]


def _runtimes_configure(text):
    start = text.index('cmake -B "build-device-')
    return text[start:text.index("\n  done", start)]


def test_patch_llvm_pgo_generate_lands_in_first_llvm_configure(tmp_path):
    p = _llvm_pkgbuild(tmp_path)
    assert patch_llvm_pgo(p, "generate", _STORE) is True
    text = p.read_text()
    first = _first_configure(text)
    assert "-DLLVM_BUILD_INSTRUMENTED=IR" in first
    assert f'-DLLVM_PROFILE_DATA_DIR="{_STORE}"' in first
    runtimes = _runtimes_configure(text)
    assert "LLVM_BUILD_INSTRUMENTED" not in runtimes
    assert "LLVM_PROFILE_DATA_DIR" not in runtimes
    assert text.count("LLVM_BUILD_INSTRUMENTED") == 1


def _prepare_body(text):
    start = text.index("prepare() {")
    return text[start:text.index("\n}\n", start)]


def test_patch_llvm_pgo_generate_links_profile_runtime_into_offload_host_tools(tmp_path):
    """4.0.0-B15: offload's host tools link the main tree's instrumented static
    LLVM libraries from inside the runtimes sub-build, which carries no
    -fprofile-generate. Generate appends a prepare() hook that adds the host
    profile runtime to those targets only: a link flag for the whole sub-build
    also reaches compiler-rt's i386 links, where the x86_64 archive fails them."""
    p = _llvm_pkgbuild(tmp_path)
    assert patch_llvm_pgo(p, "generate", _STORE) is True
    text = p.read_text()
    prepare = _prepare_body(text)
    assert prepare.count("# sysforge: end PGO host-tool profile runtime") == 1
    for tool in LLVM_PGO_HOST_TOOLS:
        assert (f'set_property(TARGET {tool} APPEND PROPERTY LINK_LIBRARIES "$_sf_prt")'
                in prepare)
    assert "RUNTIMES_CMAKE_ARGS" not in text
    assert "LINKER_FLAGS" not in text
    assert "STANDARD_LIBRARIES" not in text


def test_patch_llvm_pgo_use_removes_offload_runtime_hook(tmp_path):
    p = _llvm_pkgbuild(tmp_path)
    patch_llvm_pgo(p, "generate", _STORE)
    patch_llvm_pgo(p, "use", _PROFDATA)
    text = p.read_text()
    assert _PGO_RT_SENTINEL not in text
    assert _prepare_body(text) == _prepare_body(_UNIFIED_LLVM_PKGBUILD)


def test_patch_llvm_pgo_without_prepare_still_instruments(tmp_path):
    p = tmp_path / "PKGBUILD.sysforge"
    p.write_text(_UNIFIED_LLVM_PKGBUILD.replace(
        "prepare() {\n  cd llvm-project-$pkgver.src\n}\n\n", ""))
    assert patch_llvm_pgo(p, "generate", _STORE) is True
    text = p.read_text()
    assert "-DLLVM_BUILD_INSTRUMENTED=IR" in _first_configure(text)
    assert _PGO_RT_SENTINEL not in text


def _run_runtime_block(tmp_path, cc_output):
    import subprocess
    src = tmp_path / "src"
    offload = src / "llvm-project-23.1.5.src" / "offload"
    offload.mkdir(parents=True)
    (offload / "CMakeLists.txt").write_text("add_subdirectory(tools)\n")
    cc = tmp_path / "fake-cc"
    cc.write_text(f"#!/bin/sh\necho '{cc_output}'\n")
    cc.chmod(0o755)
    script = f"prepare() {{\n{render_llvm_pgo_runtime_block()}}}\nprepare && prepare\n"
    result = subprocess.run(  # noqa: TID251 — runs the rendered bash against a scratch tree
        ["bash", "-c", script], capture_output=True, text=True,
        env={"PATH": "/usr/bin:/bin", "srcdir": str(src), "CC": str(cc)})
    return result, (offload / "CMakeLists.txt").read_text()


def test_offload_runtime_hook_appends_host_archive_once(tmp_path):
    result, cmake = _run_runtime_block(tmp_path, "/usr/lib/clang/23/lib/x/libclang_rt.profile.a")
    assert result.returncode == 0, result.stderr
    assert cmake.startswith("add_subdirectory(tools)\n")
    assert cmake.count(_PGO_RT_SENTINEL) == 1  # the second prepare run is a no-op
    for tool in LLVM_PGO_HOST_TOOLS:
        assert (f"set_property(TARGET {tool} APPEND PROPERTY LINK_LIBRARIES "
                '"/usr/lib/clang/23/lib/x/libclang_rt.profile.a")') in cmake
    assert "$" not in cmake


def test_offload_runtime_hook_fails_prepare_without_profile_runtime(tmp_path):
    # clang -print-file-name echoes an unfound name back bare.
    result, cmake = _run_runtime_block(tmp_path, "libclang_rt.profile.a")
    assert result.returncode == 1
    assert "install compiler-rt" in result.stderr
    assert cmake == "add_subdirectory(tools)\n"


def test_patch_llvm_pgo_use_injects_profdata_file(tmp_path):
    p = _llvm_pkgbuild(tmp_path)
    assert patch_llvm_pgo(p, "use", _PROFDATA) is True
    text = p.read_text()
    assert text.count(f'-DLLVM_PROFDATA_FILE="{_PROFDATA}"') == 1
    assert f'-DLLVM_PROFDATA_FILE="{_PROFDATA}"' in _first_configure(text)
    assert "LLVM_BUILD_INSTRUMENTED" not in text


def test_patch_llvm_pgo_idempotent(tmp_path):
    p = _llvm_pkgbuild(tmp_path)
    patch_llvm_pgo(p, "generate", _STORE)
    snapshot = p.read_text()
    assert patch_llvm_pgo(p, "generate", _STORE) is False
    assert p.read_text() == snapshot


def test_patch_llvm_pgo_replaces_path(tmp_path):
    p = _llvm_pkgbuild(tmp_path)
    patch_llvm_pgo(p, "generate", "/a")
    assert patch_llvm_pgo(p, "generate", "/b") is True
    text = p.read_text()
    assert '"/b"' in text
    assert '"/a"' not in text
    assert text.count("LLVM_PROFILE_DATA_DIR") == 1


def test_patch_llvm_pgo_switch_generate_to_use(tmp_path):
    p = _llvm_pkgbuild(tmp_path)
    patch_llvm_pgo(p, "generate", _STORE)
    assert patch_llvm_pgo(p, "use", _PROFDATA) is True
    text = p.read_text()
    assert "LLVM_BUILD_INSTRUMENTED" not in text
    assert "LLVM_PROFILE_DATA_DIR" not in text
    assert f'-DLLVM_PROFDATA_FILE="{_PROFDATA}"' in _first_configure(text)


def test_patch_llvm_pgo_no_cmake_returns_false(tmp_path):
    p = tmp_path / "PKGBUILD.sysforge"
    original = "pkgname=llvm\nbuild() {\n  make\n}\n"
    p.write_text(original)
    assert patch_llvm_pgo(p, "generate", _STORE) is False
    assert p.read_text() == original


def test_patch_llvm_pgo_rejects_unknown_mode(tmp_path):
    p = _llvm_pkgbuild(tmp_path)
    with pytest.raises(ValueError):
        patch_llvm_pgo(p, "sample", _STORE)


@pytest.mark.parametrize("steps", [
    [("generate", _STORE)],
    [("use", _PROFDATA)],
    [("generate", _STORE), ("use", _PROFDATA)],
])
def test_patched_llvm_pgo_is_valid_bash(tmp_path, steps):
    import subprocess
    p = _llvm_pkgbuild(tmp_path)
    for mode, path in steps:
        patch_llvm_pgo(p, mode, path)
    result = subprocess.run(["bash", "-n", str(p)], capture_output=True, text=True)  # noqa: TID251 — syntax check of a test fixture
    assert result.returncode == 0, result.stderr


# ---------------------------------------------------------------------------
# A recipe that bootstraps itself (4.0.1-B24): Arch's llvm since 23.1.7-2
# configures a minimal stage-1 clang first, then the llvm it ships.
# ---------------------------------------------------------------------------

_BOOTSTRAPPED = """\
pkgbase=llvm
pkgname=('llvm' 'clang')
pkgver=23.1.7
makedepends=('cmake' 'ninja')

_build_stage1() {
  CFLAGS="-O2 -pipe" CXXFLAGS="-O2 -pipe" LDFLAGS="-Wl,-O1" \\
  cmake -S llvm -B build-stage1 -G Ninja \\
    -DLLVM_TARGETS_TO_BUILD=Native \\
    -DENABLE_LINKER_BUILD_ID=ON
  ninja -C build-stage1 clang lld
}

build() {
  _build_stage1
  local _profdata=/usr/lib/pgo-data/llvm/llvm.profdata
  local cmake_args=(
    -G Ninja
    -DCMAKE_C_COMPILER="$PWD/build-stage1/bin/clang"
    ${_profdata:+-DLLVM_PROFDATA_FILE="$_profdata"}
  )
  cmake -S llvm -B build "${cmake_args[@]}"
  cmake -S llvm -B build "${cmake_args[@]}" -DLLVM_DISTRIBUTION_COMPONENTS="a;b"
  ninja -C build
  cmake -B build-device -S runtimes -DCMAKE_C_COMPILER="$PWD/build/bin/clang"
}
"""


def _cmake_calls(text: str) -> dict[str, list[str]]:
    """Run ``build()`` with stubs: build directory -> its configures' arguments."""
    out = _run_build(text)
    calls: dict[str, list[str]] = {}
    for line in out.splitlines():
        if line.startswith("cmake:"):
            calls.setdefault(line.split("-B ", 1)[1].split()[0], []).append(line)
    return calls


def test_bootstrapped_recipe_filters_targets_of_the_shipped_build(tmp_path):
    orig = tmp_path / "PKGBUILD"
    orig.write_text(_BOOTSTRAPPED)
    p = tmp_path / "PKGBUILD.sysforge"
    p.write_text(_BOOTSTRAPPED)
    assert patch_llvm_targets(p, ["X86", "NVPTX"]) is True
    assert patch_llvm_dir(p, _STAGED_LLVM_DIR) is True
    validate_patched_pkgbuild(orig, p)  # must not raise
    calls = _cmake_calls(p.read_text())
    assert "-DLLVM_TARGETS_TO_BUILD=Native" in calls["build-stage1"][0]
    assert "-DLLVM_DIR" not in calls["build-stage1"][0]
    assert "-DLLVM_TARGETS_TO_BUILD=X86;NVPTX" in calls["build"][0]
    assert f"-DLLVM_DIR={_STAGED_LLVM_DIR}" in calls["build"][0]
    once = p.read_text()
    assert patch_llvm_targets(p, ["X86", "NVPTX"]) is False
    assert patch_llvm_dir(p, _STAGED_LLVM_DIR) is False
    assert p.read_text() == once


def test_bootstrapped_recipe_takes_the_profile_in_the_shipped_build(tmp_path):
    from sysforge.primitives.pkgbuild_patcher import patch_llvm_pgo
    p = tmp_path / "PKGBUILD.sysforge"
    p.write_text(_BOOTSTRAPPED)
    assert patch_llvm_pgo(p, "use", "/store/clang.profdata") is True
    calls = _cmake_calls(p.read_text())
    assert "PROFDATA" not in calls["build-stage1"][0]
    assert "-DLLVM_PROFDATA_FILE=/store/clang.profdata" in calls["build"][0]


def test_validate_accepts_variables_before_cmake(tmp_path):
    """The unpatched recipe passes: its own stage-1 targets follow ``VAR=… cmake``."""
    p = tmp_path / "PKGBUILD"
    p.write_text(_BOOTSTRAPPED)
    validate_patched_pkgbuild(p, p)


def test_validate_still_rejects_an_arg_after_variables_without_cmake(tmp_path):
    orig = tmp_path / "PKGBUILD"
    orig.write_text("pkgname=llvm\nbuild() {\n  cmake ..\n}\n")
    p = tmp_path / "PKGBUILD.sysforge"
    p.write_text('pkgname=llvm\nbuild() {\n  CFLAGS="-O2 -g" ninja -DLLVM_DIR="/x"\n}\n')
    with pytest.raises(PkgbuildPatchError, match="not attached to a cmake"):
        validate_patched_pkgbuild(orig, p)


@pytest.mark.parametrize(("text", "expected"), [
    (_BOOTSTRAPPED, True),
    (_PKGBUILD_NO_TARGETS, False),
    ('build() {\n  cmake -S llvm -B build "${a[@]}"\n'
     '  cmake -S llvm -B build "${a[@]}" -DX=1\n  cmake -S runtimes -B dev\n}\n', False),
    (_PKGBUILD_NO_CMAKE, False),
])
def test_llvm_recipe_bootstraps(tmp_path, text, expected):
    from sysforge.primitives.pkgbuild_patcher import llvm_recipe_bootstraps
    p = tmp_path / "PKGBUILD"
    p.write_text(text)
    assert llvm_recipe_bootstraps(p) is expected

# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""The toolchain's PGO cmake options against the current official llvm
PKGBUILD (4.0.0-B12).

The unit tests patch PKGBUILD excerpts shaped like the official one, so they
only check sysforge against what it assumes the recipe looks like. On
2026-10-07 the official llvm PKGBUILD merged the whole suite and began building
compiler-rt, openmp and libc++ with the just-built clang. That made the
CFLAGS-delivered ``-fprofile-generate`` fail Pass 1, and every unit test still
passed. This canary runs ``patch_llvm_pgo`` on the live PKGBUILD and checks the
options land in the main ``cmake -S llvm`` configure, the one the runtimes and
device builds never inherit, and that the result is still valid bash.

Skipped by ``make test``; ``make test-live`` runs it. It downloads one text
file.
"""
import re
import subprocess
import urllib.error
import urllib.request

import pytest

from sysforge.primitives.pkgbuild_patcher import (
    _PGO_RT_SENTINEL,
    _cmake_statement_end,
    patch_llvm_pgo,
    patch_llvm_targets,
    validate_patched_pkgbuild,
)

pytestmark = [pytest.mark.network]

_PKGBUILD_URL = (
    "https://gitlab.archlinux.org/archlinux/packaging/packages/llvm/-/raw/main/PKGBUILD"
)


@pytest.fixture(scope="module")
def live_pkgbuild() -> str:
    req = urllib.request.Request(_PKGBUILD_URL, headers={"User-Agent": "sysforge-tests"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310 — fixed https URL
            return resp.read().decode()
    except (urllib.error.URLError, TimeoutError) as exc:
        pytest.fail(f"could not fetch the official llvm PKGBUILD: {exc}")


def _main_configure(text: str) -> str:
    """The first configure of the build directory package() installs from
    (``build``, not a bootstrap stage's), with the argument arrays it expands.
    Found by name, not by sysforge's own anchor, so the two check each other."""
    m = re.search(r"(?m)^[ \t]*cmake -S llvm -B build(?=\s)", text)
    assert m, "the recipe no longer configures llvm in build/"
    statement = text[m.start():_cmake_statement_end(text, m.start())]
    for name in re.findall(r"\$\{(\w+)\[@\]\}", statement):
        array = re.search(rf"(?ms)^[ \t]*(?:local )?{name}=\(\n.*?^[ \t]*\)$", text)
        assert array, f"{name}=( … ) not found"
        statement += "\n" + array.group(0)
    return statement


@pytest.mark.parametrize(("mode", "path", "expected"), [
    ("generate", "/store", "-DLLVM_BUILD_INSTRUMENTED=IR"),
    ("use", "/store/clang.profdata", '-DLLVM_PROFDATA_FILE="/store/clang.profdata"'),
])
def test_live_llvm_pgo_lands_in_main_configure(tmp_path, live_pkgbuild, mode, path, expected):
    p = tmp_path / "PKGBUILD.sysforge"
    p.write_text(live_pkgbuild)
    assert patch_llvm_pgo(p, mode, path) is True
    text = p.read_text()
    assert expected in _main_configure(text)
    assert text.count(expected) == 1
    result = subprocess.run(["bash", "-n", str(p)], capture_output=True, text=True)  # noqa: TID251 — syntax check of a downloaded fixture, never executed
    assert result.returncode == 0, result.stderr


def test_live_llvm_targets_land_in_main_configure(tmp_path, live_pkgbuild):
    """4.0.1-B24: the target filter reaches the llvm that ships, once, and the
    patched recipe passes the check every build runs before makepkg."""
    orig = tmp_path / "PKGBUILD"
    orig.write_text(live_pkgbuild)
    p = tmp_path / "PKGBUILD.sysforge"
    p.write_text(live_pkgbuild)
    assert patch_llvm_targets(p, ["X86", "AMDGPU"]) is True
    text = p.read_text()
    expected = '-DLLVM_TARGETS_TO_BUILD="X86;AMDGPU"'
    assert expected in _main_configure(text)
    assert text.count(expected) == 1
    validate_patched_pkgbuild(orig, p)


def test_live_llvm_pgo_generate_hooks_offload_in_prepare(tmp_path, live_pkgbuild):
    """4.0.0-B15: Pass 1 appends a prepare() hook that links offload's host tools
    against the profile runtime. It needs the official PKGBUILD to keep a
    prepare() and to still build offload; without either the hook silently has
    nothing to do and Pass 1 fails at that link again."""
    assert "offload" in live_pkgbuild
    p = tmp_path / "PKGBUILD.sysforge"
    p.write_text(live_pkgbuild)
    patch_llvm_pgo(p, "generate", "/store")
    text = p.read_text()
    prepare = text[text.index("prepare() {"):text.index("\nbuild() {")]
    assert _PGO_RT_SENTINEL in prepare
    result = subprocess.run(["bash", "-n", str(p)], capture_output=True, text=True)  # noqa: TID251 — syntax check of a downloaded fixture, never executed
    assert result.returncode == 0, result.stderr


def test_live_llvm_skip_turns_docs_and_tests_off(tmp_path, live_pkgbuild):
    """4.0.0-F3: the PGO passes skip docs and tests by rewriting the official
    PKGBUILD's own defines, which assumes it still sets them ON. Should it drop
    one, LLVM's default (off) applies and the skip is moot; should it rename
    one, this canary is what notices."""
    from sysforge.primitives.pkgbuild_patcher import LLVM_SKIP_KEYS, patch_llvm_skip
    p = tmp_path / "PKGBUILD.sysforge"
    p.write_text(live_pkgbuild)
    assert patch_llvm_skip(p, tuple(LLVM_SKIP_KEYS)) is True
    text = p.read_text()
    for keys in LLVM_SKIP_KEYS.values():
        for key in keys:
            assert f"-D{key}=OFF" in text, key
    assert "-DLLVM_INCLUDE_TESTS=ON" in text
    result = subprocess.run(["bash", "-n", str(p)], capture_output=True, text=True)  # noqa: TID251 — syntax check of a downloaded fixture, never executed
    assert result.returncode == 0, result.stderr

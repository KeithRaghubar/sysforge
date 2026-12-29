# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""sysforge's LLVM target filter against the current official llvm PKGBUILD.

The unit tests patch PKGBUILD excerpts shaped like the official one, so they
only check sysforge against what it assumes the recipe looks like. The recipe
changes shape: in 2026-10 it merged the whole suite, then began bootstrapping
itself through a stage-1 clang (4.0.1-B24). This canary patches the live
PKGBUILD and checks the options land in the ``cmake -S llvm`` configure that
ships.

Skipped by ``make test``; ``make test-live`` runs it. It downloads one text
file.
"""
import re
import urllib.error
import urllib.request

import pytest

from sysforge.primitives.pkgbuild_patcher import (
    _cmake_statement_end,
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

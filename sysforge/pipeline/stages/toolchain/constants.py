# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""
toolchain/constants.py — the LLVM suite's package lists and recorded variant.

Pure values, no imports, no logic: almost every other module in the package
reads some of them, and any module that also *did* something would become an
import-cycle hub.
"""

# The packages the repos build from the one llvm PKGBUILD, then the separate ones.
DEFAULT_LLVM_SUITE = ["llvm", "llvm-libs", "clang", "lld", "polly", "compiler-rt", "openmp",
                      "spirv-llvm-translator"]
# The suite's members with a PKGBUILD of their own.
SEPARATE_PKGBASES = ["spirv-llvm-translator"]
# lib32 is intentionally NOT part of the suite by default. lib32 ships no
# headers of its own and compiles against the all-target 64-bit /usr/include/llvm
# headers, so reducing its LLVM_TARGETS_TO_BUILD (which the toolchain target filter
# does for the host's GPU/CPU) leaves lib32-llvm without the target-init symbols
# lib32-clang's offload tools (clang-nvlink-wrapper / clang-sycl-linker) reference
# from those headers — a hard link failure. lib32 builds correctly via `sysforge
# update` (repo, full targets). A user can opt lib32 in with
# `[packages] lib32 = ["lib32-llvm", "lib32-llvm-libs", "lib32-clang",
# "lib32-spirv-llvm-translator"]`; the target-filter exemption
# (makepkg_wrapper._maybe_patch_llvm_targets) keeps that path correct.
DEFAULT_LLVM_LIB32: list[str] = []

# The variant recorded for every package this stage builds or installs.
VARIANT = "stock_llvm"

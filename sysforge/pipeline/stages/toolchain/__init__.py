# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""
stages/toolchain/ — stage 5: the build compiler (stock LLVM, or GCC register-only)

Opt-in: stage is a clean no-op if /etc/sysforge/toolchain.toml is absent or
has enabled = false.  Systems that skip this stage use whatever compiler is
already installed; packages and kernel stages proceed normally.

``compiler = "gcc"`` (the default) **never builds GCC from source**: it
registers the system `/usr/bin/gcc` and `/usr/bin/g++` paths into pipeline
state so downstream stages (packages, kernel) use them. Stock `gcc-libs` from
pacman's `base-devel` provides the runtime.

``compiler = "llvm"`` installs the repos' LLVM suite, or builds it once from
source when packages.toml sets ``repo_mode = "build_from_source"``. Either way
it replaces every LLVM package an earlier run built, a 4.x PGO or BOLT build
included.

toolchain.toml structure:
  enabled     = true     # must be true to activate the stage
  compiler    = "gcc"    # "gcc" (default, register-only) or "llvm"
  skip_build  = false    # LLVM only: register clang paths, change nothing

  [packages]
  pgo     = ["llvm", "llvm-libs", "clang", "lld", "polly", "compiler-rt", "openmp"]
  non_pgo = ["spirv-llvm-translator"]
  lib32   = ["lib32-llvm", "lib32-llvm-libs", "lib32-clang", ...]

Compiler propagation:
  On completion writes cc/cxx/ld to pipeline_state.toml [stages.toolchain.result]

Module layout
-------------
  constants.py  package lists and the recorded variant; no imports, no logic
  config.py     toolchain.toml -> ToolchainConfig, parsed once at stage entry
  pkgbuilds.py  resolving package names to PKGBUILDs, and syncing those trees
  build.py      building the suite once, installing nothing
  install.py    picking the built packages to install, and installing them
  verify.py     post-install evidence that the installed clang actually links
  gates.py      Gate 1 / Gate 2, soname consumers, snapshot + rollback
  identity.py   which toolchain is active; the register-only GCC path
  measure.py    pointing at, or running, the bench after an install
  stage.py      ToolchainStage: sequencing only, delegating every step

Dependencies run one way (constants <- config <- ... <- stage); ``stage.py`` is
the only module that imports most of the others. Modules call each other
module-qualified (``install.install_suite(...)``, not a bare imported name), so a
patch on the owning module is seen by every caller.

Names that cross a module boundary are public: an underscore is a promise about
one module's internals, and it stopped being true the moment another module
needed the name. The names below are re-exported here for callers that used the
flat module this package replaced.
"""

from sysforge.pipeline.stages.toolchain import (  # noqa: F401
    constants,
    config,
    pkgbuilds,
    build,
    install,
    verify,
    gates,
    identity,
    measure,
    stage,
)
from sysforge.pipeline.stages.toolchain.constants import (  # noqa: F401
    DEFAULT_LLVM_LIB32,
    DEFAULT_LLVM_SUITE,
)
from sysforge.pipeline.stages.toolchain.config import (  # noqa: F401
    load_toolchain_config,
    package_lists,
    resolve_packages_repo_mode,
)
from sysforge.pipeline.stages.toolchain.pkgbuilds import (  # noqa: F401
    confirm_or_abort,
    resolve_all_pkgbuilds,
    run_llvm_preflight,
    show_resolution_table,
    show_version_changes,
    sync_pkgbuild_dirs,
)
from sysforge.pipeline.stages.toolchain.build import (  # noqa: F401
    build_pkg,
    build_suite,
    suite_lock,
)
from sysforge.pipeline.stages.toolchain.install import (  # noqa: F401
    collect_packages,
    install_suite,
    select_install_members,
)
from sysforge.pipeline.stages.toolchain.verify import (  # noqa: F401
    check_llvm_link_resolution,
    llvm_recovery_command,
    query_pacman_versions,
    verify_llvm_install,
)
from sysforge.pipeline.stages.toolchain.gates import (  # noqa: F401
    gate1_preflight,
    gate2_audit,
    gate_soname_consumers,
    install_bootstrap_compilers,
    log_toolchain_resolution_summary,
    parse_pkgbuild_pkgvers,
    rebuild_soname_consumers,
    resolve_abi_consumers_to_rebuild,
    rollback_to_snapshot,
    snapshot_recovery_cmd,
    snapshot_suite,
)
from sysforge.pipeline.stages.toolchain.identity import (  # noqa: F401
    ToolchainIdentity,
    compiler_paths,
    installed_variant,
    probe_toolchain_identity,
    propagate_default_toolchain,
    toolchain_identity_lines,
)
from sysforge.pipeline.stages.toolchain.measure import (  # noqa: F401
    after_install,
)
from sysforge.pipeline.stages.toolchain.stage import (  # noqa: F401
    ToolchainStage,
)
from sysforge.primitives.paths import TOOLCHAIN_PATH  # noqa: F401

__all__ = [
    "DEFAULT_LLVM_LIB32",
    "DEFAULT_LLVM_SUITE",
    "ToolchainIdentity",
    "ToolchainStage",
    "after_install",
    "build_pkg",
    "build_suite",
    "check_llvm_link_resolution",
    "collect_packages",
    "compiler_paths",
    "confirm_or_abort",
    "gate1_preflight",
    "gate2_audit",
    "gate_soname_consumers",
    "install_bootstrap_compilers",
    "install_suite",
    "installed_variant",
    "llvm_recovery_command",
    "load_toolchain_config",
    "log_toolchain_resolution_summary",
    "package_lists",
    "parse_pkgbuild_pkgvers",
    "probe_toolchain_identity",
    "propagate_default_toolchain",
    "query_pacman_versions",
    "rebuild_soname_consumers",
    "resolve_abi_consumers_to_rebuild",
    "resolve_all_pkgbuilds",
    "resolve_packages_repo_mode",
    "rollback_to_snapshot",
    "run_llvm_preflight",
    "select_install_members",
    "show_resolution_table",
    "show_version_changes",
    "snapshot_recovery_cmd",
    "snapshot_suite",
    "suite_lock",
    "sync_pkgbuild_dirs",
    "toolchain_identity_lines",
    "verify_llvm_install",
    "TOOLCHAIN_PATH",
    "constants",
    "config",
    "pkgbuilds",
    "build",
    "install",
    "verify",
    "gates",
    "identity",
    "measure",
    "stage",
]

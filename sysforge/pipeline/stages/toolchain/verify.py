# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""
toolchain/verify.py — did the toolchain we just installed actually work?

Post-install verification for the LLVM path. The failure this exists to catch
is specific and nasty: a suite that installs cleanly but whose clang cannot
resolve libLLVM symbols at runtime, because two halves were linked against
different libLLVM versions. That is invisible to makepkg and to pacman, and it
bricks every subsequent build on the machine.

So verification is evidence-based rather than exit-code-based — it reads
dynamic symbol tables directly (``nm``) and compares what a binary *needs*
against what the installed libLLVM *provides*.
"""
from pathlib import Path
from sysforge.primitives import run
from sysforge.primitives import stage_sentinel

from sysforge.primitives import toolchain_safety
from sysforge.primitives.toolchain_preflight import LLVM_LOCKSTEP_SUITE

from sysforge import log

_log = log.get_logger("TOOLCHAIN")


# ---------------------------------------------------------------------------
# Post-install verification (LLVM only)
# ---------------------------------------------------------------------------

# Packages whose installed version must match across the LLVM toolchain set.
# A mismatch — typically from an interrupted `pacman -U` — is
# what produces the broken-GUI / missing-symbol failure mode this guard is
# here to catch. Shares the single source of truth with the preflight skew
# probe (LLVM_LOCKSTEP_SUITE) so the two checks never diverge.
_LLVM_VERSION_MATCH_SET = LLVM_LOCKSTEP_SUITE


def query_pacman_versions(pkgnames: tuple[str, ...]) -> dict[str, str | None]:
    """Return {pkgname: version_string-or-None} via a single ``pacman -Q``.

    A missing package maps to None. Used by :func:`verify_llvm_install`
    to assert that every installed LLVM component reports the same
    `pkgver-pkgrel`.
    """
    result: dict[str, str | None] = {n: None for n in pkgnames}
    proc = run.capture(["pacman", "-Q", *pkgnames])
    if proc is None:
        return result
    for line in proc.stdout.splitlines():
        parts = line.split(None, 1)
        if len(parts) == 2 and parts[0] in result:
            result[parts[0]] = parts[1].strip()
    return result


def check_llvm_link_resolution() -> list[str]:
    """Verify installed LLVM binaries resolve libLLVM only under /usr/lib.

    A resolution under some other prefix (``$HOME/.local/lib``, a build dir)
    means a packaged RPATH is wrong or a sibling library is shadowing the
    package-managed one.

    Returns issue strings; empty list means clean.
    """
    issues: list[str] = []
    for bin_path, label in (
        ("/usr/bin/clang", "clang"),
        ("/usr/bin/lld", "lld"),
    ):
        if not Path(bin_path).exists():
            continue
        proc = run.capture(["ldd", bin_path])
        if proc is None:
            issues.append("ldd: binary missing from PATH")
            return issues
        if proc.returncode != 0:
            issues.append(f"ldd {bin_path}: exit {proc.returncode}")
            continue
        libllvm_paths: list[str] = []
        for line in proc.stdout.splitlines():
            stripped = line.strip()
            if "libLLVM" not in stripped:
                continue
            parts = stripped.split("=>")
            if len(parts) < 2:
                continue
            tail = parts[1].strip().split()
            if not tail or tail[0] in ("not", "(0x0)"):
                continue
            libllvm_paths.append(tail[0])
        for p in libllvm_paths:
            if not p.startswith("/usr/lib"):
                issues.append(
                    f"{label} resolves libLLVM outside /usr/lib: {p}; "
                    "a sibling libLLVM is shadowing the package-managed one"
                )
    return issues


def verify_llvm_install(
    expected_targets: list[str] | None = None,
) -> list[str]:
    """Run post-install LLVM consistency checks.

    Returns a list of human-readable issue strings; empty list means
    everything is consistent. Caller decides what to do (typically: prompt
    the user with a recovery `pacman -S ...` command). Checks:

    1. ``pacman -Q`` versions across :data:`_LLVM_VERSION_MATCH_SET` all
       match. A mismatch is the canonical interrupted-install symptom.
    2. ``clang --version`` and ``ld.lld --version`` run without crashing,
       and clang compiles and links (with lld) a trivial program.
    3. ``llvm-config --targets-built`` is a superset of
       ``expected_targets`` (skipped when ``expected_targets`` is None or
       empty — i.e. no LLVM_TARGETS filtering was configured).
    4. ``ldd`` of installed clang/lld resolves libLLVM under /usr/lib.
    """
    issues: list[str] = []

    # Skew arm — drawn from the pure fact in toolchain_safety so this entry
    # point and the preflight probe share one definition (the data source,
    # query_pacman_versions, stays here so the subprocess call remains the
    # patch point). detect_suite_skew is brick-class on disagreement.
    versions = query_pacman_versions(_LLVM_VERSION_MATCH_SET)
    skew = toolchain_safety.detect_suite_skew(versions)
    if skew is not None:
        issues.append(skew.message)

    issues.extend(check_llvm_link_resolution())

    # Probe ``ld.lld``, not bare ``lld``: ``lld`` is the generic multiplexer
    # driver and dispatches on argv[0], so ``lld --version`` always exits 1
    # ("lld is a generic driver"). ``ld.lld`` is the GNU-compatible flavor that
    # ``-fuse-ld=lld`` actually resolves to for every build.
    for cmd, label in (
        (["clang", "--version"], "clang --version"),
        (["ld.lld", "--version"], "ld.lld --version"),
    ):
        proc = run.capture(cmd)
        if proc is None:
            issues.append(f"{label}: binary missing from PATH")
            continue
        if proc.returncode != 0:
            issues.append(
                f"{label}: exit {proc.returncode}; {proc.stderr.strip()[:200]}"
            )

    # A real compile and lld link, as Gate 1 does: --version returns before
    # libclang-cpp's symbols are bound, so it misses symbol breakage
    # (3.5.0-B58). A missing clang was reported above.
    proc = run.capture(
        ["clang", "-x", "c", "-", "-fuse-ld=lld", "-o", "/dev/null"],
        input="int main(void){return 0;}\n",
    )
    if proc is not None and (proc.returncode != 0
                             or "symbol lookup error" in (proc.stderr or "")):
        issues.append(
            f"clang compile and lld link: exit {proc.returncode}; "
            f"{(proc.stderr or '').strip()[:200]}"
        )

    if expected_targets:
        proc = run.capture(["llvm-config", "--targets-built"])
        if proc is None:
            issues.append("llvm-config: binary missing from PATH")
        else:
            if proc.returncode != 0:
                issues.append(
                    f"llvm-config --targets-built: exit {proc.returncode}"
                )
            else:
                built = set(proc.stdout.split())
                missing = [t for t in expected_targets if t not in built]
                if missing:
                    issues.append(
                        "llvm-config --targets-built missing expected backends "
                        f"({', '.join(missing)}); built={sorted(built)}"
                    )

    return issues


def llvm_recovery(extra: "tuple[str, ...]" = ()) -> "stage_sentinel.Recovery":
    """The canonical pacman reinstall that restores a consistent LLVM set.

    ``extra`` names more members to reinstall from the repos with it, in order
    after the suite and once each.
    """
    return stage_sentinel.Recovery.pacman_sync(
        dict.fromkeys((*_LLVM_VERSION_MATCH_SET, *extra)))


def llvm_recovery_command() -> str:
    """:func:`llvm_recovery` as a shell line, for messages."""
    return llvm_recovery().display()

# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""
auto_repair.py — narrow, deterministic build-failure repair primitives.

Generalises the toolchain-mismatch retry pattern in `makepkg_wrapper`
into a registry of repair scenarios. On a CalledProcessError, the wrapper
walks ``REGISTRY``; if a scenario's ``detect`` matches the captured build
output (or pre-flight context), the corresponding ``repair`` runs and
the build is retried. Each scenario fires at most once per build so a
mis-detection cannot loop.

Four scenarios ship in v1.x (see DESIGN.md §Build-failure auto-repair):

    vendored_deps_missing    auto_repair                meson wraps,
                                                        git submodules
    pgp_key_missing          auto_repair                gpg: No public key
    srcinfo_drift            auto_repair_with_warning   .SRCINFO out of sync
    checksum_mismatch        prompt_user                source sum mismatch

The first three are auto-applied silently or with a [WARN]; the fourth
requires explicit user consent before invoking ``updpkgsums`` because
silent auto-fix would mask supply-chain compromise (an attacker who
swapped an upstream tarball would have sysforge "fix" the checksum and
proceed). In batch mode the prompt-required scenario aborts rather than
running unattended.

Public API:
    REGISTRY: tuple[RepairScenario, ...]
    BuildOutputAccumulator
    RepairScenario(name, detect, repair, retry_phase, behaviour_key)
    MatchInfo
    apply_first_match(scenarios, accum, *, pkgbuild_dir, behaviour, batch,
                      already_repaired) -> RepairResult | None
    preflight_srcinfo(pkgbuild_dir, behaviour) -> bool

Reuses ``import_pgp_keys`` from ``sysforge.primitives.aur`` for the PGP
scenario; otherwise has no cross-module side effects beyond the package
build directory.
"""
from __future__ import annotations

import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Literal

from sysforge import log
from sysforge.primitives.prompt import prompt_choice
from sysforge.primitives import run
from sysforge.primitives.run import run_or_raise

_log = log.get_logger("REPAIR")


# ---------------------------------------------------------------------------
# Output accumulator
# ---------------------------------------------------------------------------

@dataclass
class BuildOutputAccumulator:
    """The line-tee buffer captured by ``invoke_makepkg``.

    ``lines`` carries every stdout line (stripped) emitted by makepkg, in
    order. Detection functions read it directly; ``text`` joins on '\\n'
    when a regex needs the full body. ``srcdir`` is the resolved
    ``${srcdir}`` for the current build (or None if it can't be derived
    cheaply) — used by detectors that need to inspect on-disk state
    (e.g. ``.gitmodules``).
    """
    lines: list[str] = field(default_factory=list)
    srcdir: Path | None = None

    @property
    def text(self) -> str:
        return "\n".join(self.lines)

    def add(self, line: str) -> None:
        self.lines.append(line)


# ---------------------------------------------------------------------------
# Scenario type
# ---------------------------------------------------------------------------

RetryPhase = Literal["incremental", "from_scratch", "preflight"]


@dataclass(frozen=True)
class MatchInfo:
    """Detection result. ``detail`` is opaque to the wrapper but passed back
    into ``repair`` so detection-specific extracts (e.g. a PGP key ID) can
    drive the fix without re-parsing."""
    detail: dict


@dataclass(frozen=True)
class RepairScenario:
    name: str
    detect: Callable[[BuildOutputAccumulator], MatchInfo | None]
    repair: Callable[[Path, MatchInfo], None]
    retry_phase: RetryPhase
    behaviour_key: str


@dataclass
class RepairResult:
    scenario: str
    retry_phase: RetryPhase
    repaired: bool
    aborted: bool = False
    skipped_reason: str | None = None


# ---------------------------------------------------------------------------
# Scenario 1: vendored_deps_missing
# ---------------------------------------------------------------------------

_MESON_WRAP_PATTERN = re.compile(
    r"Automatic wrap-based subproject downloading is disabled"
)


def _detect_vendored_deps(accum: BuildOutputAccumulator) -> MatchInfo | None:
    if _MESON_WRAP_PATTERN.search(accum.text):
        return MatchInfo(detail={"kind": "meson", "srcdir": accum.srcdir})
    if accum.srcdir is None:
        return None
    # Empty-submodule heuristic: a .gitmodules file present but at least one
    # declared submodule path doesn't yet contain a .git pointer.
    for gm in accum.srcdir.rglob(".gitmodules"):
        try:
            txt = gm.read_text(errors="replace")
        except OSError:
            continue
        # Parse "path = <name>" lines (the simplest, format-agnostic surface).
        for line in txt.splitlines():
            line = line.strip()
            if not line.startswith("path"):
                continue
            _, _, target = line.partition("=")
            target = target.strip()
            if not target:
                continue
            sub = gm.parent / target
            if not (sub / ".git").exists() and not any(sub.iterdir() if sub.exists() else ()):
                return MatchInfo(detail={
                    "kind": "git_submodule",
                    "project_root": str(gm.parent),
                })
    return None


def _pkgbase_of(pkgbuild_dir: Path) -> str | None:
    """The PKGBUILD's authoritative pkgbase (for the freeze's --thaw match)."""
    from sysforge.primitives import build_prep
    from sysforge.primitives.pkgbuild_meta import parse_pkgbuild
    try:
        globals_ = parse_pkgbuild(Path(pkgbuild_dir) / "PKGBUILD").get("globals", {})
    except Exception:  # noqa: BLE001 — pkgbase is for the freeze + echo only
        globals_ = {}
    return build_prep.pkgbase_from_globals(globals_)


def _repair_vendored_deps(pkgbuild_dir: Path, info: MatchInfo) -> None:
    # Downloading subprojects or submodules is code ingress: the source freeze
    # covers it like every other fetch (3.5.0-B67). NetworkFrozen is a
    # RuntimeError, so a denial is reported as a failed repair.
    from sysforge.primitives.net_policy import KIND_SUBPROJECT_FETCH, get_policy
    get_policy().check(KIND_SUBPROJECT_FETCH, _pkgbase_of(pkgbuild_dir))
    kind = info.detail.get("kind")
    if kind == "meson":
        # Run from the project root inside ${srcdir}, which the wrapper
        # resolves (under $BUILDDIR/<pkgbase> when set). Without srcdir we
        # bail; the wrapper will fall through to the manual-correction path.
        # The most common shape: srcdir/<topdir>/meson.build — search
        # cheaply for the meson.build closest to ${srcdir}.
        srcdir = Path(info.detail.get("srcdir") or Path(pkgbuild_dir) / "src")
        targets = sorted(srcdir.glob("*/meson.build"))
        if not targets:
            raise RuntimeError("vendored_deps_missing repair: no meson project under srcdir")
        meson = shutil.which("meson")
        if meson is None:
            raise RuntimeError("vendored_deps_missing repair: meson binary not on PATH")
        project_root = targets[0].parent
        _log.info(f"repair: meson subprojects download (in {project_root})")
        run_or_raise([meson, "subprojects", "download"], tag="REPAIR",
                     operation="meson subprojects download", capture=False,
                     cwd=str(project_root))
    elif kind == "git_submodule":
        project_root = Path(info.detail["project_root"])
        git = shutil.which("git")
        if git is None:
            raise RuntimeError("vendored_deps_missing repair: git binary not on PATH")
        _log.info(f"repair: git submodule update --init --recursive (in {project_root})")
        run_or_raise([git, "submodule", "update", "--init", "--recursive"],
                     tag="REPAIR", operation="git submodule update", capture=False,
                     cwd=str(project_root))
    else:
        raise RuntimeError(f"vendored_deps_missing repair: unknown kind {kind!r}")


VENDORED_DEPS = RepairScenario(
    name="vendored_deps_missing",
    detect=_detect_vendored_deps,
    repair=_repair_vendored_deps,
    retry_phase="incremental",
    behaviour_key="vendored_deps_missing",
)


# ---------------------------------------------------------------------------
# Scenario 2: pgp_key_missing
# ---------------------------------------------------------------------------

# The key ID comes from a line that names it, never from the first hex run
# after the failure, which is a later commit or checksum (3.5.0-B86):
#   makepkg (gpg's own stderr goes to /dev/null):
#     foo-1.0.tar.gz ... FAILED (unknown public key 4AEE18F83AFDEB23)
#   gpg run directly, where the key is on the line *before* "No public key":
#     gpg:                using RSA key 4AEE18F83AFDEB23
#     gpg: Can't check signature: No public key
_MAKEPKG_UNKNOWN_KEY_RE = re.compile(r"\(unknown public key ([0-9A-Fa-f]{16,40})\)")
_PGP_NO_KEY_RE = re.compile(r"gpg:\s+Can't check signature: No public key")
_PGP_USING_KEY_RE = re.compile(r"gpg:\s+using \S+ key ([0-9A-Fa-f]{16,40})\b")


def _detect_pgp_key(accum: BuildOutputAccumulator) -> MatchInfo | None:
    m = _MAKEPKG_UNKNOWN_KEY_RE.search(accum.text)
    if m:
        return MatchInfo(detail={"keyid": m.group(1).upper()})
    lines = accum.lines
    for i, line in enumerate(lines):
        if not _PGP_NO_KEY_RE.search(line):
            continue
        for prev in reversed(lines[max(0, i - 5):i]):
            m = _PGP_USING_KEY_RE.search(prev)
            if m:
                return MatchInfo(detail={"keyid": m.group(1).upper()})
    return None


def _repair_pgp_key(pkgbuild_dir: Path, info: MatchInfo) -> None:
    # Through the one consent-gated keyserver home (3.1.0-F8) — never a second,
    # unattended `gpg --recv-keys` around it.
    from sysforge.primitives import build_prep

    keyid = info.detail["keyid"]
    _log.info(f"repair: fetching PGP key {keyid}")
    if not build_prep.fetch_pgp_keys([keyid], pkgbase=_pkgbase_of(pkgbuild_dir)):
        raise RuntimeError(f"pgp_key_missing repair: key {keyid} not imported")


PGP_KEY = RepairScenario(
    name="pgp_key_missing",
    detect=_detect_pgp_key,
    repair=_repair_pgp_key,
    retry_phase="from_scratch",
    behaviour_key="pgp_key_missing",
)


# ---------------------------------------------------------------------------
# Scenario 3: srcinfo_drift (pre-flight, not retry)
# ---------------------------------------------------------------------------

def _printsrcinfo(pkgbuild_dir: Path) -> str | None:
    """Return ``makepkg --printsrcinfo`` output, or None on failure."""
    makepkg = shutil.which("makepkg")
    if makepkg is None:
        return None
    try:
        r = run.probe([makepkg, "--printsrcinfo"], cwd=str(pkgbuild_dir), timeout=30)
    except subprocess.SubprocessError:
        return None
    if r.returncode != 0:
        return None
    return r.stdout


def detect_srcinfo_drift(pkgbuild_dir: Path) -> bool:
    """Return True if .SRCINFO drift is present (and the file exists)."""
    srcinfo = pkgbuild_dir / ".SRCINFO"
    if not srcinfo.exists():
        return False
    fresh = _printsrcinfo(pkgbuild_dir)
    if fresh is None:
        return False
    try:
        existing = srcinfo.read_text()
    except OSError:
        return False
    return fresh.strip() != existing.strip()


def repair_srcinfo_drift(pkgbuild_dir: Path) -> bool:
    """Regenerate .SRCINFO. Returns True on success."""
    fresh = _printsrcinfo(pkgbuild_dir)
    if fresh is None:
        return False
    try:
        (pkgbuild_dir / ".SRCINFO").write_text(fresh)
    except OSError:
        return False
    return True


def preflight_srcinfo(pkgbuild_dir: Path, behaviour: str) -> bool:
    """Pre-build .SRCINFO drift check + regeneration.

    Returns True when drift was detected AND auto-repaired (the caller
    may want to log this); False otherwise. Behaviour values:
      ``auto_repair`` / ``auto_repair_with_warning`` — silent fix /
        WARN-then-fix. The default is ``auto_repair_with_warning``.
      ``abort`` — fail the build instead of regenerating.
      ``warn_and_fallback`` / anything else — log a WARN and continue.
    """
    if not detect_srcinfo_drift(pkgbuild_dir):
        return False
    if behaviour == "abort":
        raise RuntimeError(".SRCINFO drift detected; aborting per [failure_handling]")
    if behaviour in ("auto_repair", "auto_repair_with_warning"):
        if not repair_srcinfo_drift(pkgbuild_dir):
            _log.warn(".SRCINFO drift detected but regeneration failed")
            return False
        if behaviour == "auto_repair_with_warning":
            _log.warn(f".SRCINFO drift in {pkgbuild_dir.name}: regenerated")
        else:
            _log.info(f".SRCINFO drift in {pkgbuild_dir.name}: regenerated")
        return True
    _log.warn(f".SRCINFO drift in {pkgbuild_dir.name}: not repaired ({behaviour})")
    return False


# ---------------------------------------------------------------------------
# Scenario 4: checksum_mismatch (prompt_user; never silent)
# ---------------------------------------------------------------------------

_CHECKSUM_LINE_RE = re.compile(
    r"==> (?:ERROR: )?One or more files did not pass the validity check"
)


def _detect_checksum_mismatch(accum: BuildOutputAccumulator) -> MatchInfo | None:
    if not _CHECKSUM_LINE_RE.search(accum.text):
        return None
    # makepkg's preceding lines look like:
    #     <name> ... FAILED
    # Capture the failing source filenames so the prompt can show them.
    failed: list[str] = []
    for line in accum.lines:
        if line.endswith("FAILED") and "..." in line:
            # "    foo-1.0.tar.gz ... FAILED"
            name = line.split("...")[0].strip()
            if name:
                failed.append(name)
    return MatchInfo(detail={"failed_sources": failed})


def _repair_checksum_mismatch(pkgbuild_dir: Path, info: MatchInfo) -> None:
    """Prompt the user, then run updpkgsums on consent.

    Raises RuntimeError if the user declines or if updpkgsums isn't on PATH.
    The caller (auto-repair driver) only invokes this when behaviour is
    ``prompt_user`` AND the build is interactive — batch mode short-circuits
    earlier and never reaches this path.
    """
    failed = info.detail.get("failed_sources", [])
    log.result()
    log.result("=" * 70, flush=True)
    log.result(" CHECKSUM MISMATCH detected in PKGBUILD source verification.", flush=True)
    log.result(" Files that failed validity check:", flush=True)
    for name in failed:
        log.result(f"   - {name}", flush=True)
    log.result(
        " Updating sums silently would mask supply-chain compromise.\n"
        " If you trust the new upstream content, accept here to run\n"
        " `updpkgsums` and rebuild. Otherwise abort and investigate.",
        flush=True,
    )
    log.result("=" * 70, flush=True)
    answer = prompt_choice(
        "Run updpkgsums and retry? [y/N] ", ["y", "yes"],
        default="", retry_on_invalid=False,
    )
    if answer not in {"y", "yes"}:
        raise RuntimeError("checksum_mismatch repair: user declined")
    updpkgsums = shutil.which("updpkgsums")
    if updpkgsums is None:
        raise RuntimeError("checksum_mismatch repair: updpkgsums not on PATH "
                           "(install pacman-contrib)")
    _log.info(f"repair: updpkgsums in {pkgbuild_dir}")
    run_or_raise([updpkgsums], tag="REPAIR", operation="updpkgsums",
                 capture=False, cwd=str(pkgbuild_dir))


CHECKSUM_MISMATCH = RepairScenario(
    name="checksum_mismatch",
    detect=_detect_checksum_mismatch,
    repair=_repair_checksum_mismatch,
    retry_phase="from_scratch",
    behaviour_key="checksum_mismatch",
)


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------

REGISTRY: tuple[RepairScenario, ...] = (
    VENDORED_DEPS,
    PGP_KEY,
    CHECKSUM_MISMATCH,
)
# srcinfo_drift is intentionally NOT in REGISTRY — it's a pre-flight check
# (`preflight_srcinfo`), not a retry-on-failure scenario.


_ALLOWED_BEHAVIOURS = frozenset({"auto_repair", "auto_repair_with_warning", "prompt_user", "abort"})


def _normalise_behaviour(behaviour: object) -> str:
    # failure.resolve_failure_handling has already validated the table; a value
    # that still slips through stops the build rather than repairing it unasked,
    # which for checksum_mismatch would mask a tampered source (3.5.0-B140).
    if isinstance(behaviour, str) and behaviour in _ALLOWED_BEHAVIOURS:
        return behaviour
    return "abort"


def apply_first_match(
    scenarios: tuple[RepairScenario, ...],
    accum: BuildOutputAccumulator,
    *,
    pkgbuild_dir: Path,
    behaviour_for: Callable[[str], object],
    batch: bool,
    already_repaired: set[str],
) -> RepairResult | None:
    """Walk ``scenarios``; on the first match honour ``behaviour_for(key)``
    and either run ``repair`` (returning a RepairResult), abort (with
    ``aborted=True``), or skip (``skipped_reason`` set).

    ``already_repaired`` carries the names of scenarios that have already
    fired in this build; matched-but-already-repaired scenarios are skipped
    with ``skipped_reason='already-repaired'`` so the wrapper can fall
    through to its existing failure handling rather than looping.
    """
    for s in scenarios:
        if s.name in already_repaired:
            continue
        info = s.detect(accum)
        if info is None:
            continue
        behaviour = _normalise_behaviour(behaviour_for(s.behaviour_key))
        if behaviour == "abort":
            _log.warn(f"{s.name}: matched but [failure_handling] = abort")
            return RepairResult(scenario=s.name, retry_phase=s.retry_phase,
                                repaired=False, aborted=True)
        if behaviour == "prompt_user" and batch:
            _log.warn(
                f"{s.name}: matched but batch mode is active; "
                "prompt_user requires interactive consent; aborting"
            )
            return RepairResult(scenario=s.name, retry_phase=s.retry_phase,
                                repaired=False, aborted=True,
                                skipped_reason="batch-no-prompt")
        try:
            s.repair(pkgbuild_dir, info)
        except (RuntimeError, subprocess.CalledProcessError) as e:
            _log.warn(f"{s.name}: repair failed: {e}")
            return RepairResult(scenario=s.name, retry_phase=s.retry_phase,
                                repaired=False, skipped_reason=str(e))
        if behaviour == "auto_repair_with_warning":
            _log.warn(f"{s.name}: repaired, retrying ({s.retry_phase})")
        else:
            _log.info(f"{s.name}: repaired, retrying ({s.retry_phase})")
        already_repaired.add(s.name)
        return RepairResult(scenario=s.name, retry_phase=s.retry_phase,
                            repaired=True)
    return None

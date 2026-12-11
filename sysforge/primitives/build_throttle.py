# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""
build_throttle.py — CPU/IO throttling for makepkg builds

Resolves the build-throttling knobs (``nice``, ``ionice``, ``cpu_quota``,
``jobs``) from ``sysforge.toml [build]`` with per-profile overrides, and turns
them into either a command-prefix that wraps the ``makepkg`` invocation
(scheduling/IO priority and a hard CPU ceiling) or a rewritten ``MAKEFLAGS``
``-j`` token (parallelism).

The first channel is the sysforge process itself (4.0.1-F1): a build verb
calls :func:`apply_to_process` once, before it runs, so ``nice``, ``ionice`` and
``cpu_quota`` reach every child (makepkg, the BOLT cycle, ``llvm-profdata merge``,
``sudo pacman``) by inheritance rather than by a prefix someone has to remember
to add. The per-tool channels below then carry only what the process does not:
``jobs`` and ``mem_limit``, and a profile's own differing values
(:func:`child_throttle`).

Per-tool delivery channels, by mechanism:

  * ``nice`` / ``ionice`` / ``cpu_quota`` / ``mem_limit`` → :func:`wrapper_argv`
    builds an argv prefix prepended to the ``makepkg`` command at the subprocess
    chokepoint (``makepkg_invoke.invoke_makepkg``). A ``cpu_quota`` or a
    ``mem_limit`` wraps the build in a transient ``systemd-run --scope`` so the
    cgroup ``CPUQuota``/``MemoryMax`` applies kernel-hierarchically over the whole
    fork tree (the escapable ``RLIMIT_AS`` preexec is a non-systemd fallback for
    ``mem_limit``); the scope keeps the controlling TTY so interactive prompts
    still work.
  * ``jobs`` → :func:`apply_jobs_to_makeflags` rewrites the ``-jN`` token in the
    ``MAKEFLAGS`` value written to the temp makepkg.conf
    (``makepkg_conf.emit_makepkg_conf``).

This module is the single home for build-throttle resolution and argv
construction — don't add a parallel ``nice``/``systemd-run`` path elsewhere.
The resolver is pure (no logging); :func:`wrapper_argv` logs only when it has
to drop a piece because the underlying tool is missing, so a throttling tool
that isn't installed degrades to "no throttle" rather than failing the build.
Owns the ``[THROTTLE]`` tag.
"""
from __future__ import annotations

import os
import re
import shutil
import time
from dataclasses import dataclass, replace
from pathlib import Path

from sysforge import log
from sysforge.primitives import run

_throttle_log = log.get_logger("THROTTLE")

# Niceness applied by the "boost" run-override (2.1.0-F5). Negative == *higher*
# than default scheduling priority; it deliberately bypasses the unprivileged
# 0..19 clamp in ``_coerce_nice`` because the user asked to go faster. Lowering
# niceness needs privilege, so ``wrapper_argv``'s best-effort ``nice`` front-end
# simply runs at the current priority if the kernel refuses — never a hard fail.
_BOOST_NICE = -5

# Run-scoped throttle override set once at CLI startup (``set_run_override``),
# read by ``resolve_throttle`` when no explicit ``override`` is passed. Keeps the
# global --no-throttle/--turbo flags routed through this one throttle home rather
# than threading a parameter through every makepkg call site. One of:
#   None      — honour the configured throttle
#   "bypass"  — ignore the throttle entirely for this run (--no-throttle)
#   "boost"   — run at higher-than-default priority for this run (--turbo)
_RUN_OVERRIDE: str | None = None


def set_run_override(mode: str | None) -> None:
    """Set the process-global throttle override (``None``/``"bypass"``/``"boost"``).

    Called once from ``cli._main`` after argument parsing, mirroring
    ``log.set_color_mode`` / ``log.set_verbosity``.
    """
    global _RUN_OVERRIDE
    _RUN_OVERRIDE = mode

# ionice scheduling-class names accepted in config → the numeric class passed
# to ``ionice -c`` (3 = idle, 2 = best-effort). realtime (1) is intentionally
# unsupported: it needs CAP_SYS_ADMIN and can starve the rest of the system,
# the opposite of what this feature is for.
_IONICE_CLASSES = {"idle": "3", "best-effort": "2"}

# A CPUQuota is "N%" where N is a positive integer; 100% == one core's worth.
_CPU_QUOTA_RE = re.compile(r"^\d+%$")

# Matches a make ``-jN`` / ``-j N`` (we only rewrite the attached form) or a
# GNU long ``--jobs=N`` token, so an existing job count can be replaced in place.
_JOBS_RE = re.compile(r"(?:^|(?<=\s))(?:-j\s*\d+|--jobs=\d+)")

# A memory size: an integer or decimal with an optional binary suffix. Suffixes
# are binary (K=1024) to match systemd's MemoryMax / the RLIMIT_AS byte count;
# a bare number is already bytes. "B" is accepted (and no-op) for symmetry.
_MEM_SIZE_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*([KMGT]i?B?|B)?$", re.IGNORECASE)
_MEM_SUFFIX_POW = {"": 0, "b": 0, "k": 1, "m": 2, "g": 3, "t": 4}


@dataclass(frozen=True)
class BuildThrottle:
    """Resolved build-throttle settings (all ``None`` == unset / no throttle)."""

    nice: int | None = None
    ionice: str | None = None
    cpu_quota: str | None = None
    jobs: int | None = None
    mem_limit_bytes: int | None = None

    @property
    def is_noop(self) -> bool:
        return (
            self.nice is None
            and self.ionice is None
            and self.cpu_quota is None
            and self.jobs is None
            and self.mem_limit_bytes is None
        )


def _coerce_nice(raw) -> int | None:
    """Clamp a configured niceness into the unprivileged 0..19 range, or drop it."""
    if raw is None:
        return None
    try:
        n = int(raw)
    except (TypeError, ValueError):
        _throttle_log.warn(f"[build] nice = {raw!r} is not an integer: ignoring")
        return None
    if n < 0 or n > 19:
        clamped = max(0, min(19, n))
        _throttle_log.warn(
            f"[build] nice = {n} out of range 0..19: clamping to {clamped} "
            "(negative niceness needs privilege and is not the intent here)"
        )
        n = clamped
    return n


def _coerce_ionice(raw) -> str | None:
    if raw is None:
        return None
    val = str(raw).strip().lower()
    if val in _IONICE_CLASSES:
        return val
    _throttle_log.warn(
        f"[build] ionice = {raw!r} is not one of {sorted(_IONICE_CLASSES)}: ignoring"
    )
    return None


def _coerce_cpu_quota(raw) -> str | None:
    if raw is None:
        return None
    val = str(raw).strip()
    cores = os.cpu_count() or 1
    # Resolve both accepted forms to a single integer percentage so the
    # overshoot check (2.3.0-F7) guards one converged value — both the absolute
    # N% form and the fraction form can exceed the host's core count.
    pct: int | None = None
    if _CPU_QUOTA_RE.match(val):
        pct = int(val[:-1])
    elif "%" not in val and "." in val:
        # Relative form (2.1.0-F6): a decimal fraction of the host's total cores,
        # e.g. 0.5 on a 16-core box → 800%, so the same config is portable across
        # machines. Only a value carrying a decimal point is treated as a fraction;
        # a bare integer without "%" stays an error (too ambiguous vs. a percent).
        try:
            frac = float(val)
        except ValueError:
            frac = None
        if frac is not None:
            if frac <= 0:
                _throttle_log.warn(
                    f"[build] cpu_quota = {raw!r} (fraction of cores) must be > 0: ignoring"
                )
                return None
            pct = max(1, round(frac * cores * 100))
    if pct is None:
        _throttle_log.warn(
            f"[build] cpu_quota = {raw!r} must look like \"600%\" (N%, 100%=one core) "
            "or a fraction of total cores (e.g. 0.5): ignoring"
        )
        return None
    # Warn-only (2.3.0-F7): a quota above cpu_count*100 asks for more cores than
    # exist. systemd's own effective cap does the harmless clamping, so we keep
    # the value and just signal the likely typo / copied-from-a-bigger-box config.
    if pct > cores * 100:
        _throttle_log.warn(
            f"[build] cpu_quota = {raw!r} resolves to {pct}% but this host has only "
            f"{cores} core(s) ({cores * 100}%): keeping it; systemd will clamp to "
            "the available CPUs"
        )
    return f"{pct}%"


def _coerce_jobs(raw) -> int | None:
    if raw is None:
        return None
    try:
        j = int(raw)
    except (TypeError, ValueError):
        _throttle_log.warn(f"[build] jobs = {raw!r} is not an integer: ignoring")
        return None
    if j < 1:
        _throttle_log.warn(f"[build] jobs = {j} must be >= 1: ignoring")
        return None
    return j


def _coerce_mem_limit(raw) -> int | None:
    """Parse a per-build memory ceiling into bytes, or drop it with a warning.

    Accepts a bare byte count or a binary-suffixed size (``24G``, ``512M``,
    ``2Gi``); the ``i``/``B`` are cosmetic since suffixes are already binary.
    Junk, negative, or zero → ``None`` + warning (same drop-with-warning family
    as :func:`_coerce_cpu_quota` / :func:`_coerce_jobs`)."""
    if raw is None:
        return None
    m = _MEM_SIZE_RE.match(str(raw).strip())
    if not m:
        _throttle_log.warn(
            f"[build] mem_limit = {raw!r} must look like \"24G\" (K/M/G/T binary "
            "suffix) or a byte count: ignoring"
        )
        return None
    value = float(m.group(1)) * (1024 ** _MEM_SUFFIX_POW[(m.group(2) or "")[:1].lower()])
    n = int(value)
    if n <= 0:
        _throttle_log.warn(f"[build] mem_limit = {raw!r} must be > 0: ignoring")
        return None
    return n


def resolve_throttle(
    resolved_profile, config: dict | None = None, override: str | None = None
) -> BuildThrottle:
    """Resolve build-throttle settings: ``sysforge.toml [build]`` defaults,
    overridden per-key by the resolved profile.

    ``resolved_profile`` may carry ``nice`` / ``ionice`` / ``cpu_quota`` / ``jobs``
    / ``mem_limit``
    (sysforge-internal profile keys; see ``profile.SYSFORGE_KEYS``). A key present
    on the profile wins over the global default; an absent key falls back to it.

    ``override`` is the run-scoped override (2.1.0-F5); when ``None`` it falls back
    to the process-global ``_RUN_OVERRIDE`` set at CLI startup. ``"bypass"`` ignores
    the configured throttle entirely (no-op); ``"boost"`` runs at higher-than-default
    priority (negative niceness + best-effort IO, no CPU ceiling or job cap). Both
    short-circuit config/profile resolution — this is the sole throttle home.

    ``config`` is the parsed ``sysforge.toml`` dict; loaded on demand when ``None``
    (mirrors ``makepkg_env.resolve_build_python``). Never raises; each malformed
    value is dropped with a warning by its ``_coerce_*`` helper.
    """
    if override is None:
        override = _RUN_OVERRIDE
    if override == "bypass":
        return BuildThrottle()
    if override == "boost":
        # Constructed directly, bypassing _coerce_nice's 0..19 clamp — a boost is
        # an explicit request for *higher* than default priority. best-effort IO
        # (class 2) beats the usual idle throttle; no cpu_quota / job cap.
        return BuildThrottle(nice=_BOOST_NICE, ionice="best-effort")

    if config is None:
        from sysforge.primitives.config import load_sysforge_toml
        config = load_sysforge_toml()

    build_cfg = config.get("build") or {}
    prof = resolved_profile or {}

    def pick(key):
        # Profile override wins when the key is present (even if falsey); else
        # the global [build] default.
        return prof[key] if key in prof else build_cfg.get(key)

    return BuildThrottle(
        nice=_coerce_nice(pick("nice")),
        ionice=_coerce_ionice(pick("ionice")),
        cpu_quota=_coerce_cpu_quota(pick("cpu_quota")),
        jobs=_coerce_jobs(pick("jobs")),
        mem_limit_bytes=_coerce_mem_limit(pick("mem_limit")),
    )


# What each cgroup ceiling reads as when nothing caps it: the value that undoes
# a ``systemctl set-property`` of it.
CGROUP_PROPERTY_DEFAULTS = {"CPUQuota": "", "MemoryMax": "infinity"}


def cgroup_properties(throttle: BuildThrottle) -> list[str]:
    """The hard ceilings as systemd unit properties (``KEY=value``), or ``[]``.

    One rendering for both places a ceiling lands: the ``systemd-run --scope``
    of a host build (:func:`wrapper_argv`) and the devtools slice a sandboxed
    build's container runs under (``build_sandbox.slice_limits``, 3.5.0-B131).
    """
    props = []
    if throttle.cpu_quota is not None:
        props.append(f"CPUQuota={throttle.cpu_quota}")
    if throttle.mem_limit_bytes is not None:
        props.append(f"MemoryMax={throttle.mem_limit_bytes}")
    return props


def wrapper_argv(throttle: BuildThrottle, *, scope: bool = True) -> list[str]:
    """Build the argv prefix that wraps the ``makepkg`` invocation for the
    scheduling/IO/quota knobs (``jobs`` is delivered separately, via MAKEFLAGS).

    A hard ``cpu_quota`` **or** ``mem_limit`` requires a cgroup, so either wraps the
    build in a transient ``systemd-run --scope --user`` carrying ``CPUQuota=`` and/or
    ``MemoryMax=`` (2.3.0-F9). ``nice`` / ``ionice``
    are *always* applied as front-end commands (``nice -n N ionice -c C makepkg``),
    nested inside the scope when one is present. They are **not** folded into
    ``systemd-run -p``: ``--scope`` runs the command in the caller's context (so the
    controlling TTY is kept for prompts), so systemd never execs it and rejects exec
    properties like ``Nice=`` / ``IOSchedulingClass=`` ("Unknown assignment").

    ``scope=False`` leaves the scope out: a sandboxed build's container runs in
    a scope of its own that a wrapping one cannot reach, so its ceilings go on
    the devtools slice instead (``build_sandbox.slice_limits``, 3.5.0-B131).

    Every tool is guarded by :func:`shutil.which`; a missing tool drops just that
    piece with a warning — throttling is best-effort and must never fail a build.
    Returns ``[]`` when nothing applies.

    Only what goes beyond the process throttle is prefixed (:func:`child_throttle`,
    4.0.1-F1). A scope, when one is still needed (a ``mem_limit``, or a profile's
    own ``cpu_quota``), carries *every* ceiling: it is a sibling of the process's
    scope, not a child, so a build in it would otherwise leave the CPU ceiling.
    """
    full = throttle
    throttle = child_throttle(throttle)
    # nice/ionice front-ends, shared by the quota and no-quota paths. With a
    # systemd scope these run *inside* it (the scope's command), since scope units
    # cannot carry Nice=/IOSchedulingClass= properties.
    front: list[str] = []
    if throttle.nice is not None:
        if shutil.which("nice"):
            front += ["nice", "-n", str(throttle.nice)]
        else:
            _throttle_log.warn("nice not found on PATH: skipping niceness throttle")
    if throttle.ionice is not None:
        if shutil.which("ionice"):
            front += ["ionice", "-c", _IONICE_CLASSES[throttle.ionice]]
        else:
            _throttle_log.warn("ionice not found on PATH: skipping IO-priority throttle")

    # A systemd scope is the primary tier for *both* resource ceilings (2.3.0-F9):
    # a cgroup CPUQuota and/or MemoryMax is kernel-enforced hierarchically over
    # makepkg's whole fork tree, whereas an RLIMIT_AS preexec set on this client
    # leaks across the fork tree and is escapable. So we open a scope whenever
    # either ceiling is configured — not only for cpu_quota.
    props = cgroup_properties(full) if scope and cgroup_properties(throttle) else []
    if props:
        if shutil.which("systemd-run"):
            argv = ["systemd-run", "--scope", "--user", "--quiet"]
            # MemoryMax reaches the scoped payload (a child of PID 1); the client's
            # preexec rlimit would not. resolve_child_mem_cap suppresses the rlimit
            # path here so the two mechanisms never double-apply.
            for prop in props:
                argv += ["-p", prop]
            return argv + front
        # No systemd-run: we cannot enforce a hard cgroup ceiling. A cpu_quota has
        # no fallback, so warn; a mem_limit degrades silently to the RLIMIT_AS
        # preexec (resolve_child_mem_cap owns that non-systemd fallback).
        if full.cpu_quota is not None:
            _throttle_log.warn(
                "cpu_quota set but systemd-run not found: cannot enforce a hard CPU "
                "ceiling; falling back to nice/ionice only"
            )

    return front


# ---------------------------------------------------------------------------
# Process-wide throttle (4.0.1-F1)
# ---------------------------------------------------------------------------

# What :func:`apply_to_process` actually put on this process; every field it
# could not apply stays None, so the per-tool channels keep carrying it.
_PROCESS = BuildThrottle()


def process_throttle() -> BuildThrottle:
    """The throttle this process runs under (all ``None`` before it is applied)."""
    return _PROCESS


def reset_process_throttle() -> None:
    """Test helper: forget the applied process throttle (the process keeps it)."""
    global _PROCESS
    _PROCESS = BuildThrottle()


def _task_ids() -> list[int]:
    """Every thread of this process: niceness and IO priority are per thread on
    Linux, and a child inherits the values of the thread that forks it."""
    try:
        return sorted(int(t.name) for t in Path("/proc/self/task").iterdir())
    except OSError:
        return [os.getpid()]


def _apply_nice(nice: int) -> bool:
    try:
        for tid in _task_ids():
            os.setpriority(os.PRIO_PROCESS, tid, nice)
    except OSError as e:
        # Lowering niceness (--turbo's boost) needs privilege; best-effort.
        _throttle_log.debug(f"could not set niceness {nice} on the process: {e}")
        return False
    return True


def _apply_ionice(ionice: str) -> bool:
    if not shutil.which("ionice"):
        _throttle_log.warn("ionice not found on PATH: skipping IO-priority throttle")
        return False
    result = run.probe(["ionice", "-c", _IONICE_CLASSES[ionice], "-p",
                        *map(str, _task_ids())])
    if result.returncode != 0:
        _throttle_log.debug(f"ionice -p failed: {(result.stderr or '').strip()}")
        return False
    return True


def _quota_usec(cpu_quota: str) -> int:
    """``"1440%"`` → ``CPUQuotaPerSecUSec`` (100% = one CPU = 1 000 000 µs/s)."""
    return int(cpu_quota.rstrip("%")) * 10_000


def _in_scope(name: str) -> bool:
    try:
        return Path("/proc/self/cgroup").read_text().rstrip().endswith("/" + name)
    except OSError:
        return False


def _move_into_scope(cpu_quota: str, description: str) -> str | None:
    """Move this running process into a transient ``--user`` scope carrying
    ``CPUQuota``; returns the scope name, or ``None`` when it could not.

    The same D-Bus call ``systemd-run --scope`` makes for its own PID before it
    execs, made here for sysforge's PID, so nothing is re-exec'd: the argv, the
    terminal and the already-parsed state stay as they are. A user manager that
    may not move the process itself (an SSH or VT session's scope belongs to
    the system manager) asks the system manager, as it does for systemd-run.
    """
    if os.geteuid() == 0:
        return None  # no --user manager to ask; the build stages refuse root anyway
    if not shutil.which("busctl"):
        _throttle_log.warn("cpu_quota set but busctl not found: the hard CPU ceiling "
                           "applies per build only")
        return None
    name = f"sysforge-{os.getpid()}-{int(time.time())}.scope"
    result = run.probe([
        "busctl", "--user", "call", "org.freedesktop.systemd1",
        "/org/freedesktop/systemd1", "org.freedesktop.systemd1.Manager",
        "StartTransientUnit", "ssa(sv)a(sa(sv))", name, "fail", "3",
        "Description", "s", description,
        "PIDs", "au", "1", str(os.getpid()),
        "CPUQuotaPerSecUSec", "t", str(_quota_usec(cpu_quota)),
        "0",
    ])
    if result.returncode != 0:
        _throttle_log.warn(f"could not move sysforge into a CPUQuota={cpu_quota} scope "
                           f"({(result.stderr or '').strip() or 'busctl failed'}): the "
                           "hard CPU ceiling applies per build only")
        return None
    # The job is queued; the move lands when the unit starts, within moments.
    for _ in range(50):
        if _in_scope(name):
            return name
        time.sleep(0.02)
    _throttle_log.warn(f"sysforge did not land in {name}: the hard CPU ceiling "
                       "applies per build only")
    return None


def apply_to_process(throttle: BuildThrottle | None = None, *,
                     description: str = "sysforge") -> BuildThrottle:
    """Put ``nice``/``ionice``/``cpu_quota`` on the sysforge process (4.0.1-F1).

    ``throttle`` defaults to the run's global one (``resolve_throttle(None)``,
    so ``--no-throttle`` and ``--turbo`` decide as everywhere else). Every child
    started afterwards inherits what was applied. ``jobs`` (a ``-j``, which
    nothing inherits) and ``mem_limit`` (process-wide it would also cap ``sudo
    pacman`` and DKMS, the ``3.4.0-B11`` failure) stay per build. A piece that
    cannot be applied is left to the per-build channels, which then carry it as
    before, so this can only add throttling, never lose it. Returns what was
    applied; idempotent within a process.
    """
    global _PROCESS
    if throttle is None:
        throttle = resolve_throttle(None)
    nice = throttle.nice if throttle.nice is not None and _apply_nice(throttle.nice) else None
    ionice = (throttle.ionice if throttle.ionice is not None
              and _apply_ionice(throttle.ionice) else None)
    quota = _PROCESS.cpu_quota
    if throttle.cpu_quota is not None and throttle.cpu_quota != quota:
        scope = _move_into_scope(throttle.cpu_quota, description)
        quota = throttle.cpu_quota if scope else None
        if scope:
            _throttle_log.info(f"sysforge runs in {scope} (CPUQuota={quota})")
    _PROCESS = BuildThrottle(nice=nice, ionice=ionice, cpu_quota=quota)
    if not _PROCESS.is_noop:
        _throttle_log.info(
            "process throttle: " + ", ".join(
                f"{k}={v}" for k, v in (("nice", nice), ("ionice", ionice),
                                        ("cpu_quota", quota)) if v is not None))
    return _PROCESS


def child_throttle(throttle: BuildThrottle) -> BuildThrottle:
    """``throttle`` minus what the process already carries: what a prefix must add.

    ``nice`` becomes the increment over the process's niceness (``nice -n`` is
    relative), and is dropped when it would be lower, which an unprivileged
    process cannot do. An ``ionice`` or ``cpu_quota`` equal to the process's
    is inherited, so it is dropped too. ``jobs`` and ``mem_limit`` pass through.
    """
    p = _PROCESS
    nice = throttle.nice
    if nice is not None and p.nice is not None:
        if nice < p.nice:
            _throttle_log.debug(f"a profile asks for nice {nice}, below the process's "
                                f"{p.nice}; the build runs at {p.nice}")
        nice = nice - p.nice if nice > p.nice else None
    ionice = None if throttle.ionice == p.ionice else throttle.ionice
    cpu_quota = None if throttle.cpu_quota == p.cpu_quota else throttle.cpu_quota
    return replace(throttle, nice=nice, ionice=ionice, cpu_quota=cpu_quota)


def _scope_owns_mem_cap(throttle: BuildThrottle) -> bool:
    """Whether the systemd scope (not the rlimit preexec) carries the memory cap.

    True iff a ``mem_limit`` is set *and* ``systemd-run`` is available — the same
    condition under which :func:`wrapper_argv` emits a ``MemoryMax`` scope. Keeps
    the two functions' decision in lockstep so the cap is applied exactly once."""
    return throttle.mem_limit_bytes is not None and shutil.which("systemd-run") is not None


def resolve_child_mem_cap(throttle: BuildThrottle) -> int | None:
    """The ``RLIMIT_AS`` byte cap for the makepkg-child preexec path, or ``None``.

    Returns ``None`` when the ``systemd-run --scope`` owns the ceiling via
    ``MemoryMax`` (i.e. :func:`_scope_owns_mem_cap`) — an ``RLIMIT_AS`` set in the
    client's ``preexec_fn`` would never reach the scoped payload (a child of PID 1),
    so applying it would be silently ineffective *and* risk double-counting. This
    is now keyed on scope emission, not on ``cpu_quota`` (2.3.0-F9): a ``mem_limit``
    set alone also earns a scope. Otherwise returns ``mem_limit_bytes`` (possibly
    ``None``) for the plain-child rlimit fallback — the non-systemd path. Pairs
    with the ``MemoryMax`` injection in :func:`wrapper_argv`."""
    if _scope_owns_mem_cap(throttle):
        return None
    return throttle.mem_limit_bytes


def apply_jobs_to_makeflags(makeflags: str, jobs: int | None) -> str:
    """Return ``makeflags`` with its job count forced to ``jobs``.

    Replaces an existing ``-jN`` / ``--jobs=N`` token in place (normalising to the
    short ``-jN`` form, which make accepts), or appends ``-jN`` when none is
    present. Returns ``makeflags`` unchanged when ``jobs is None``.
    The input may contain shell tokens (e.g. ``-j$(nproc)``) — only an explicit
    numeric job token is rewritten; a ``$(nproc)`` form has no numeric match, so
    the literal ``-jN`` is appended and (being later) wins for make.
    """
    if jobs is None:
        return makeflags
    replacement = f"-j{jobs}"
    new, n = _JOBS_RE.subn(replacement, makeflags)
    if n:
        return new
    return f"{makeflags} {replacement}".strip() if makeflags.strip() else replacement

# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""
makepkg_invoke.py — makepkg subprocess invocation + retry

Runs ``makepkg`` under a pty (so cargo/ninja live progress survives), classifies
its failures (clang-flag-rejected-by-gcc → ToolchainMismatchError; already-built
→ AlreadyBuilt), and wraps the call in a sudo-timeout retry that can re-auth and
hand the already-built artifact to ``pacman -U`` instead of rebuilding.  Owns the
``[MAKEPKG]`` tag.

All narration here — the inherited-shell-env scrub, build-status lines, the
toolchain-mismatch detection, and the retry prompts — is emitted under
``[MAKEPKG]``: every one describes this module's single job of launching
makepkg correctly and classifying its outcome (P2b.6b collapse).  The pure
flag transforms and env resolvers it draws on stay in ``makepkg_flags`` /
``makepkg_env``, which keep their own ``[FLAG]`` / ``[ENV]`` tags.
``invoke_makepkg`` / ``_invoke_with_retry`` / ``_build_failed_error`` and the
``ToolchainMismatchError`` / ``AlreadyBuilt`` exceptions are re-exported from
``makepkg_wrapper``.
"""
import contextlib
import contextvars
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from sysforge import log
from sysforge.primitives import aur, build_sandbox
from sysforge.primitives.build_throttle import (
    resolve_child_mem_cap,
    resolve_throttle,
    wrapper_argv,
)
from sysforge.primitives.editor import editor_usable, resolve_editor, run_tty_argv
from sysforge.primitives.makepkg_env import (
    _effective_build_dir,
    _logdest_tail,
    resolve_build_python,
)
from sysforge.primitives.privilege import ensure_credentials, privileged_argv
from sysforge.primitives.makepkg_flags import (
    INSTALL_FLAGS,
    resolve_effective_linker,
)
from sysforge.primitives.profile import CONF_KEY_MAP, unquote_conf_value
from sysforge.primitives.prompt import prompt_choice, prompt_text
from sysforge.primitives.resource_guard import lift_for_child, make_child_preexec
from sysforge.primitives.pty_runner import run_with_pty, strip_ansi

_makepkg_log = log.get_logger("MAKEPKG")


# Heartbeat cadence for invoke_makepkg's pty loop. Ninja attached to a pty
# uses \r to redraw a single status line in place and rarely emits \n during
# a long compile phase, so without a heartbeat both the terminal (under -vvv)
# and the per-package log stay silent for many minutes even though the build
# is healthy. The pty runner uses this to surface the latest \r-overwritten
# segment (or a "no output" marker) at this cadence.
MAKEPKG_HEARTBEAT_S = 30.0

# On a build failure at normal verbosity the live stream only reaches the
# terminal (forward_bytes) — the per-package log gets heartbeats, not the real
# error. Persist this many trailing lines of captured output to the log on
# failure so the failing block (e.g. ninja's `FAILED:` lines) is diagnosable
# after the fact without a manual re-run.
MAKEPKG_FAILURE_TAIL_LINES = 80

# Substrings in makepkg output that identify a clang-only flag rejected by
# GCC. When any of these appears on stderr/stdout alongside a non-zero exit,
# invoke_makepkg raises ToolchainMismatchError so _run_build can retry once
# with the GCC flag guard forced on.
TOOLCHAIN_MISMATCH_PATTERNS = (
    "unrecognized argument to '-flto=' option",
    "unrecognized command-line option '-flto=thin'",
)

class ToolchainMismatchError(subprocess.CalledProcessError):
    """
    Raised by invoke_makepkg when the makepkg failure was caused by the
    active profile's compiler flags being incompatible with the actual
    compiler the package's build system invoked — most commonly, clang-only
    flags like -flto=thin fed to a hardcoded g++.

    Distinct from CalledProcessError so _run_build can catch it specifically
    and trigger an automatic retry with the GCC+LTO flag guard forced on,
    without prompting the user for manual correction.
    """

class AlreadyBuilt(Exception):
    """
    Raised by invoke_makepkg when makepkg refuses to rebuild because PKGDEST
    already holds a .pkg.tar matching the current pkgname-pkgver-pkgrel-arch
    (exit code 13 = E_ALREADY_BUILT, or the matching diagnostic line).
    Callers should locate the existing artifact and install it rather than
    treat this as a build failure.
    """
    def __init__(self, pkgbuild_path: Path):
        self.pkgbuild_path = pkgbuild_path
        # Set by makepkg_wrapper on the way out: the tree the reused package
        # was built in (``build_root``), or None when unknown (3.3.0-B11).
        self.build_dir: Path | None = None
        # Also set there: the file names of the packages that already exist,
        # empty when makepkg could not list them (4.2.0-B15).
        self.artifacts: list[str] = []
        super().__init__(f"package already built: {pkgbuild_path}")

# Markers that open a real failure block, in the vocabulary the build tools
# actually use: ninja's ``FAILED:``, compiler ``error:``/``error[E0605]:``,
# ``fatal error:``, cmake's ``CMake Error at …`` (a failed configure, 4.0.0-B13),
# and makepkg's own verdict.
_FAILURE_MARKERS = (
    "FAILED:",
    "CMake Error",
    "error:",
    "error[",
    "fatal error:",
    "ERROR:",
)
# Lines of lead-in kept before the marker, and of makepkg's closing verdict
# kept after an elision.
_FAILURE_TAIL_CONTEXT = 3
_FAILURE_TAIL_CLOSING = 6


def _is_failure_marker(line: str) -> bool:
    stripped = line.strip()
    return any(m in stripped for m in _FAILURE_MARKERS)


def _is_makepkg_verdict(line: str) -> bool:
    """makepkg's own ``==> ERROR: ...`` epilogue.

    It matches the marker vocabulary but is the *last* thing printed on every
    failure, so treating it as an anchor would re-anchor on the end of the
    stream and reproduce exactly the blind tail this replaces. It stays a
    fallback anchor for the case where nothing else was captured.
    """
    return line.strip().startswith("==>")


_build_tail_log = log.get_logger("BUILD")


def _log_interactive_failure_tail(tail: list, returncode: int) -> None:
    """Repeat an interactive build's last lines under ``[BUILD]`` (3.2.0-F19).

    DEBUG: written to the unified run log and the per-package log, shown on
    the terminal only at ``-vvv`` (the user just watched these lines scroll by).
    """
    _build_tail_log.debug(
        f"--- last {len(tail)} line(s) of interactive makepkg output "
        f"(build failed, exit {returncode}) ---")
    for line in tail:
        _build_tail_log.debug(line)
    _build_tail_log.debug("--- end interactive makepkg output ---")


def _collapse_repeats(lines: list) -> list:
    """Fold each run of an identical line into one line plus its count.

    An instrumented clang prints the same ``LLVM Profile Warning`` once per
    compile, so a configure's probes can emit it hundreds of times; folded,
    the flood costs one line per run and cannot fill the tail window ahead of
    the error it buries (4.0.0-B13).
    """
    out: list = []
    i = 0
    while i < len(lines):
        j = i + 1
        while j < len(lines) and lines[j] == lines[i]:
            j += 1
        run = j - i
        out.append(lines[i] if run == 1
                   else f"{lines[i].rstrip()}  [repeated {run} times]")
        i = j
    return out


def select_failure_tail(lines: list, limit: int) -> list:
    """Choose the slice of captured output most likely to explain the failure.

    A blind ``lines[-limit:]`` assumes the failure is the last thing said,
    which a compiler flatly contradicts: ninja keeps running its other targets
    after one fails, and a PGO build emits a ``-Wbackend-plugin`` skew warning
    per function. On the run this was written for, mesa's real error — ninja's
    ``FAILED:`` block and a ``error[E0605]`` from rustc — was followed by
    several hundred warnings, so the last 80 lines held warnings only and the
    persisted tail explained nothing. That defeats the entire purpose of
    keeping one, which is to diagnose a failure without a ``-vvv`` re-run
    (3.2.0-B14).

    The window is therefore anchored on the **last** failure marker rather
    than on the end of the stream, with a few lines of lead-in. When that
    anchor sits inside the ordinary last-*limit* window — the common case —
    the result is exactly the old contiguous slice, unchanged. When it does
    not, the closing lines are appended too, because makepkg's own
    ``==> ERROR: A failure occurred in build()`` is always last and names the
    failing phase; the join carries an explicit ``omitted`` marker so the two
    segments are never mistaken for contiguous output.

    Runs of an identical line are folded first (:func:`_collapse_repeats`), so
    a repeated warning flood spends one line of the window, not *limit*.
    """
    lines = _collapse_repeats(lines)
    if not lines or limit <= 0:
        return list(lines[-limit:]) if limit > 0 else []
    if len(lines) <= limit:
        return list(lines)

    window_start = len(lines) - limit
    anchor = None
    for idx in range(len(lines) - 1, -1, -1):
        if _is_failure_marker(lines[idx]) and not _is_makepkg_verdict(lines[idx]):
            anchor = idx
            break
    if anchor is None:
        for idx in range(len(lines) - 1, -1, -1):
            if _is_failure_marker(lines[idx]):
                anchor = idx
                break
    # No marker, or the marker is already visible: keep today's behaviour.
    if anchor is None or anchor >= window_start:
        return list(lines[-limit:])

    start = max(0, anchor - _FAILURE_TAIL_CONTEXT)
    closing = min(_FAILURE_TAIL_CLOSING, limit - 1)
    head_room = limit - closing - 1  # one line spent on the elision marker
    head = lines[start:start + head_room]
    tail = lines[len(lines) - closing:] if closing else []
    omitted = len(lines) - closing - (start + len(head))
    if omitted <= 0:
        return list(lines[-limit:])
    return [*head, f"... {omitted} line(s) omitted ...", *tail]


def _forwards_to_terminal(interactive: bool) -> bool:
    """Whether the child's raw bytes will be forwarded to a terminal.

    An interactive build always forwards; a batch build does unless -vvv
    routes output to the log as lines instead. Either way only when sysforge's
    own stdout is a tty, so `sysforge update | tee` stays free of \\r/ANSI.
    """
    if not sys.stdout.isatty():
        return False
    return interactive or log.get_verbosity() < 3


_NOT_FOUND = "target not found:"


def missing_dep_names(lines: list[str]) -> list[str]:
    """The dependency names pacman's ``target not found:`` lines name, in order.

    A version constraint (``foo>=2``, ``llvm-libs=23.1.7-3``) is dropped, since
    the repo probe and the hint name packages, not versions.
    """
    import re
    names: list[str] = []
    for line in lines:
        if _NOT_FOUND not in line:
            continue
        dep = line.split(_NOT_FOUND, 1)[1].strip()
        name = re.split(r"[<>=]", dep, maxsplit=1)[0].strip()
        if name and name not in names:
            names.append(name)
    return names


def missing_dep_hints(lines: list[str], *, sandboxed: bool,
                      state_dir) -> list[tuple[str, str]]:
    """``(level, message)`` advice for a failed dependency install (4.0.1-B14).

    Names a repo carries keep the version-skew hint: they are usually a repo
    package pinned to a sibling's exact version. A name no repo carries is an
    AUR dependency that is not built or installed, and fetching and forcing a
    rebuild of the target would only fail the same way, so the hint names the
    build to run, and the recorded failure when that dependency has one. In
    the sandbox such a name can also be a host build missing from the local
    repo. With no names to go on (exit 8 alone), the generic hint stays.
    """
    skew_hint = ("This usually means related PKGBUILDs are at different versions. "
                 "Sync them with `sysforge fetch <pkg>...`, then retry with "
                 "-m '-f' to force a rebuild.")
    names = missing_dep_names(lines)
    if not names:
        return [("warn", skew_hint)]
    in_repo = aur.repo_packages(names)
    repo_names = [n for n in names if n in in_repo]
    aur_names = [n for n in names if n not in in_repo]
    hints: list[tuple[str, str]] = []
    if repo_names:
        hints.append(("warn", f"{', '.join(repo_names)}: in the repos but not at the "
                              f"version required. {skew_hint}"))
    if aur_names:
        failures: dict = {}
        try:
            from sysforge.primitives.build_state import BuildState
            failures = BuildState(state_dir).all_failures()
        except Exception as e:  # noqa: BLE001 — advice only, never mask the failure
            _makepkg_log.debug(f"missing-dep hint: failures not read: {e}")
        hints.append(("warn", f"{', '.join(aur_names)}: in no repo, so an AUR "
                              "dependency that is not built or installed. Build it "
                              "first: " + "; ".join(f"`sysforge build {n}`" for n in aur_names)
                      + "."))
        failed = [n for n in aur_names if n in failures]
        if failed:
            hints.append(("warn", f"{', '.join(failed)} failed to build earlier; see "
                                  "`sysforge state failed` for why."))
        if sandboxed:
            hints.append(("info", "In the build sandbox this also means a package "
                                  "built on the host is missing from the local repo."))
    return hints


def _sandbox_state_dir():
    """The state dir the local repo lives under (3.1.0-F10); a seam for tests."""
    from sysforge.primitives.paths import resolve_state_dir
    return resolve_state_dir(None)[0]


def _merge_extra_env(env: dict, extra_env: dict) -> None:
    """Apply ``extra_env`` over ``env``, warning only for a value that changes.

    A profile value equal to the inherited shell one overrides nothing, so it
    is not worth a warning (3.5.0-B28).
    """
    for k, v in sorted(extra_env.items()):
        if k in env and env[k] != v:
            _makepkg_log.warn(f"Overriding shell {k}={env[k]!r} with profile value {v!r}")
    env.update(extra_env)


def _append_flags(flags: list[str], extra: list[str]) -> list[str]:
    """``flags`` + ``extra``, dropping a bare flag ``flags`` already carries.

    The profile's ``makepkg_flags`` and a caller's ``extra_flags`` can both
    name ``--cleanbuild`` (3.5.0-B28). A flag followed by a value (``--config
    X``) is kept, since a repeat with another value is not a duplicate.
    """
    out = list(flags)
    for i, tok in enumerate(extra):
        takes_value = i + 1 < len(extra) and not extra[i + 1].startswith("-")
        if tok.startswith("-") and not takes_value and tok in out:
            continue
        out.append(tok)
    return out


def _base_flags(resolved_profile, interactive: bool) -> list[str]:
    """The profile's ``makepkg_flags`` with sysforge's prompt policy applied.

    Whether makepkg may ask questions is decided by the run, not the profile
    (3.5.0-F20): a batch build always gets ``--noconfirm``, an interactive one
    never does. A profile written before that still carries the flag, so it is
    deduplicated rather than doubled, and stripped for an interactive run.
    """
    flags = [f for f in resolved_profile.get("makepkg_flags", []) if f != "--noconfirm"]
    return flags if interactive else ["--noconfirm", *flags]


def invoke_makepkg(pkgbuild_path, conf_path, resolved_profile,
                   extra_env=None, extra_flags=None, interactive=False,
                   strip_flags=None):
    """Run makepkg for *pkgbuild_path* and classify its outcome.

    Consults ``build_sandbox.get_policy()`` for whether the build is isolated;
    a stage that must build against the host suppresses it with
    ``build_sandbox.suppressed()`` rather than passing a flag down through the
    retry and recovery loops.
    """
    pkgbuild_path = Path(pkgbuild_path).resolve()
    build_dir = pkgbuild_path.parent
    # A failed build must never inherit an earlier success's provenance (3.4.0-B3).
    build_sandbox.clear_provenance()

    env = os.environ.copy()

    # Sysforge's venv is stripped from os.environ once at CLI startup by
    # cli._strip_venv_from_path(), so PATH here is already clean. Pop
    # VIRTUAL_ENV / PYTHONPATH defensively in case extra_env (built before the
    # startup strip, or via an alternate entry point) carries them.
    env.pop("VIRTUAL_ENV", None)
    env.pop("PYTHONPATH", None)

    # Strip all makepkg-managed and toolchain keys from the inherited shell env
    # so the temp conf and profile env injection are the sole authority.
    # Without this, shell vars like CC=clang or CFLAGS=... win over what the
    # conf/profile sets, producing unpredictable builds.
    _strip_keys = CONF_KEY_MAP.get("makepkg", set()) | CONF_KEY_MAP.get("toolchain", set())
    for k in sorted(_strip_keys):
        if k in env:
            _makepkg_log.info(
                f"Stripped from shell env (superseded by profile): {k}={env.pop(k)!r}"
            )

    # LLVM_PROFILE_FILE is only meaningful during PGO pass 2, where the
    # toolchain stage injects it via extra_env.  If inherited from the shell
    # (e.g. user .zprofile), it causes every clang invocation to emit profraw
    # files into an unrelated directory.
    _llvm_pf = env.pop("LLVM_PROFILE_FILE", None)
    if _llvm_pf:
        _makepkg_log.info(
            f"Stripped inherited LLVM_PROFILE_FILE={_llvm_pf!r} (only set during PGO pass 2)"
        )

    env["MAKEPKG_CONF"] = str(conf_path)

    # Suppress pagers for any subprocess run by PKGBUILDs. libinput-git's
    # meson summary and git log in prepare() both pipe through less(1) and
    # stall unattended batch builds waiting for the user to quit. Override
    # unconditionally — an exported PAGER=less from the user's shell is a
    # preference for interactive shells, not consent to page mid-build.
    if not interactive:
        env["GIT_PAGER"] = "cat"
        env["PAGER"] = "cat"
        env["SYSTEMD_PAGER"] = "cat"
        env["LESS"] = "-RFX"

    if extra_env:
        _merge_extra_env(env, extra_env)

    # Pin the configured build python ahead of any interpreter version-manager
    # shim (pyenv/asdf/conda) on the inherited PATH, so a bare ``python`` in a
    # PKGBUILD's build() resolves to the interpreter its ``python-*``
    # makedepends were installed against (the system python by default) rather
    # than a shim that lacks them. Default ([build] python unset) = the system
    # python; the choice is logged at DEBUG by ``resolve_build_python``.
    _build_python = resolve_build_python()
    if _build_python is not None:
        env["PATH"] = str(_build_python.parent) + os.pathsep + env.get("PATH", "")

    flags = _base_flags(resolved_profile, interactive)
    if interactive:
        _makepkg_log.info("Interactive build: makepkg runs without --noconfirm")
    if extra_flags:
        flags = _append_flags(flags, extra_flags)
        _makepkg_log.info(f"Appending CLI flags: {extra_flags}")
    if strip_flags:
        before = flags[:]
        flags = [f for f in flags if f not in strip_flags]
        removed = [f for f in before if f not in flags]
        if removed:
            _makepkg_log.info(f"Batch mode: stripped flags {removed}")
    # Throttle prefix: nice/ionice front-ends or a systemd-run --scope carrying
    # a CPUQuota ceiling, resolved from [build] + the profile. Best-effort —
    # wrapper_argv drops any piece whose tool is missing rather than failing the
    # build (see build_throttle). The systemd-run scope keeps the controlling
    # TTY, so the interactive Popen path below still gets its prompts.
    throttle = resolve_throttle(resolved_profile)
    # Build sandbox ([security] sandbox_builds, 3.1.0-F7). Opt-in and
    # default-off: when on, the whole makepkg invocation is replaced by a
    # makechrootpkg one so prepare()/build()/package() execute inside a clean
    # container instead of against the invoking user's home. The argv *shape*
    # branches rather than composing (makechrootpkg works on the current
    # directory and carries its own makepkg args after ``--``), so this is a
    # fork of the command, not another prefix entry — see build_sandbox.
    sandbox = build_sandbox.for_profile(build_sandbox.get_policy(), resolved_profile)
    # The container runs in a scope of its own under the devtools slice, which
    # neither a wrapping systemd-run scope nor an RLIMIT_AS on makechrootpkg
    # reaches: under the sandbox both ceilings go on that slice instead
    # (build_sandbox.slice_limits, entered below; 3.5.0-B131).
    prefix = wrapper_argv(throttle, scope=not sandbox.enabled)
    if prefix:
        _makepkg_log.info(f"Throttling build: {' '.join(prefix)}")
    # Per-build memory ceiling ([build] mem_limit, 2.2.0-F4). On the systemd-run
    # --scope path wrapper_argv already carried it as MemoryMax, so
    # resolve_child_mem_cap returns None here and the child preexec applies no
    # rlimit; off that path it returns the byte cap for RLIMIT_AS. make_child_preexec
    # always runs lift_for_child first, so the None case is exactly today's behaviour.
    child_mem_cap = (resolve_child_mem_cap(throttle)
                     if build_sandbox.mem_cap_applies(sandbox) else None)
    if child_mem_cap is not None:
        _makepkg_log.info(f"Capping build memory (RLIMIT_AS): {child_mem_cap} bytes")
    sandbox_cleanup = None
    # Whether the sandbox handed cargo a fixed progress width (3.5.0-B9), whose
    # frames the forwarder then clips to the live width (3.5.0-B121).
    cargo_width_fixed = False
    on_success = None
    if sandbox.enabled:
        # Raises SandboxUnavailable rather than falling back to a host build:
        # a security opt-in that silently degrades is worse than one that stops.
        build_sandbox.preflight(sandbox, pkgbuild_path)
        # Seeded from two sources (3.1.0-F9): artifacts built earlier in this
        # run, plus this target's source-built dep closure read out of
        # build_state. The container resolves from the stock repos only, so
        # without this a dep the user built from source is `target not found`
        # — or silently the repo version. Resolved here, before the canonical
        # swap below renames the sidecar away (3.2.0-B18: resolving after it
        # read a path that no longer existed, so injection came back empty),
        # and before anything that would need undoing if the resolver refuses
        # (3.2.0-B19 raises SandboxUnavailable).
        from sysforge.primitives.pacman import get_pkgdest
        # 3.1.0-F10: before install_args and provision_toolchain, so a missing
        # clang resolves from [sysforge-local] and the -I set sees a fresh repo.
        # The block is also the mount: arch-nspawn binds every file:// Server
        # read-only from the host. Off, the block is removed, or arch-nspawn
        # would keep mounting a repo nothing syncs any more. All of these raise
        # SandboxUnavailable before anything needs undoing.
        from sysforge.primitives import local_repo
        # Mirrored whatever the local repo setting: a lib32-* build's lib32
        # deps resolve from [multilib], which the stock chroot ships commented.
        local_repo.ensure_chroot_multilib(sandbox)
        if sandbox.local_repo:
            _state = _sandbox_state_dir()
            local_repo.ensure_chroot_section(sandbox, _state)
            local_repo.sync(_state, get_pkgdest())
        else:
            local_repo.remove_chroot_section(sandbox)
        install_pkgs = build_sandbox.install_args(
            pkgbuild_path, search_dir=get_pkgdest(),
            # The toolchain -I is part of F10 and gated with it.
            exports=(extra_env or {}) if sandbox.local_repo else None,
            conf_path=conf_path)
        # After the local repo is in place (the base lists it) and before the
        # check below, which reads the base.
        build_sandbox.update_root(sandbox)
        # makechrootpkg ignores a failed -I transaction and builds without it,
        # so the set is dry-run first and an uninstallable one refuses here,
        # with pacman's reason, instead of as an unrelated build error later.
        build_sandbox.check_install_set(
            sandbox, install_pkgs,
            sync_dbs=({local_repo.REPO_NAME: local_repo.db_path(_sandbox_state_dir())}
                      if sandbox.local_repo else None))
        # The chroot is base-devel, which is gcc + binutils; a profile that
        # resolved to LLVM exports CC=clang into it and every C build dies in
        # configure (3.2.0-B4). Both channels the container is handed are
        # probed, not just the export dict: conf_path is the same file whose
        # body chroot_conf_text copies below, and it is where the flag
        # variables actually live — LDFLAGS never travels in extra_env, so
        # probing exports alone missed the profile's linker entirely
        # (3.2.0-B7).
        # Before any provisioning: a profile-generate build would write its
        # .profraw into a container that is discarded at teardown (3.2.0-B12).
        build_sandbox.refuse_profile_generate(sandbox, extra_env, conf_path=conf_path)
        build_sandbox.provision_toolchain(sandbox, extra_env, conf_path=conf_path)
        # A PGO profile is an input *file* at a host path baked into the
        # flags, and clang errors rather than warns when it cannot read one —
        # which meson reports as "cannot compile programs", the same text a
        # chroot with no compiler produces (3.2.0-B10). Mirrored at the same
        # absolute path so the already-baked flags resolve unchanged.
        build_sandbox.provision_profile_data(sandbox, extra_env, conf_path=conf_path)
        # Inside the PKGBUILD dir: that is what makechrootpkg bind-mounts, so
        # the conf is reachable from both sides without a second mount.
        conf_dir = Path(tempfile.mkdtemp(
            prefix=build_sandbox.CHROOT_CONF_DIR_PREFIX, dir=build_dir))
        # Readable by the container's builduser, which is not this uid.
        conf_dir.chmod(0o755)
        chroot_conf = conf_dir / build_sandbox.CHROOT_CONF_NAME
        # Only the profile-resolved injections are re-exported — never the
        # whole inherited environment, which is the user's shell, not a build
        # input, and has no business crossing into the container.
        # 3.5.0-B9: makechrootpkg's forced --log puts cargo's stderr on a FIFO,
        # so its progress line is forced on, sized to the terminal it will be
        # forwarded to. Never for a piped or -vvv run, which keeps \r out.
        _progress_width = (shutil.get_terminal_size().columns
                           if _forwards_to_terminal(interactive) else None)
        _chroot_text = build_sandbox.chroot_conf_text(
            conf_path, exports=extra_env, progress_width=_progress_width)
        cargo_width_fixed = _progress_width is not None
        # After every provisioning step, so it judges the chroot as the build
        # will see it (3.4.0-F2). Raises before the canonical swap below, so a
        # refusal has nothing to undo but the scratch dir.
        try:
            build_sandbox.audit_chroot_conf(_chroot_text, sandbox)
        except build_sandbox.SandboxUnavailable:
            shutil.rmtree(conf_dir, ignore_errors=True)
            raise
        chroot_conf.write_text(_chroot_text)
        chroot_conf.chmod(0o644)

        # The canonical-name swap (3.2.0-B1): makechrootpkg builds the
        # ``PKGBUILD`` in the bind-mounted directory, and pkgbuild_path here is
        # always the patched sidecar. Scoped to the build and undone by
        # sandbox_cleanup, which every exit path already calls.
        _swap = contextlib.ExitStack()
        _swap.enter_context(build_sandbox.as_canonical_pkgbuild(pkgbuild_path))

        def _sandbox_cleanup(_dir=conf_dir, _swap=_swap):
            # Restore the checkout first: the scratch conf lives inside it.
            _swap.close()
            shutil.rmtree(_dir, ignore_errors=True)

        sandbox_cleanup = _sandbox_cleanup

        # makechrootpkg escalates itself (devtools' check_root re-exec) and
        # preserves exactly these across that sudo; they are what puts the
        # artifacts back where the host path leaves them.
        env = build_sandbox.chroot_env(env)
        env.update(build_sandbox.dest_env_from_conf(conf_path))
        # Lifted by the same sandbox_cleanup, so the slice is capped for
        # exactly as long as the build runs.
        _swap.enter_context(build_sandbox.slice_limits(sandbox, throttle, env))
        # 3.4.0-B3: after a successful build, fingerprint the compiler the
        # container actually used — the named working copy's — without running
        # it. makepkg's default `cc` is gcc when the profile exports no CC.
        try:
            _cc_name = Path(shlex.split(str((extra_env or {}).get("CC") or "gcc"))[0]).name
        except (ValueError, IndexError):
            _cc_name = "gcc"

        def _capture_provenance(_pol=sandbox, _cc=_cc_name):
            from sysforge.primitives.build_fingerprint import static_identity
            build_sandbox.set_provenance(build_sandbox.SandboxProvenance(
                cc_name=_cc,
                copy_identity=static_identity(build_sandbox.copy_compiler(_pol, _cc)),
                build_dir=build_sandbox.copy_build_dir(_pol),
            ))
        on_success = _capture_provenance
        cmd = prefix + build_sandbox.build_argv(
            sandbox, flags,
            conf_dir_name=conf_dir.name, install_pkgs=install_pkgs,
        )
        _makepkg_log.info(f"Sandboxed build: {sandbox.describe()}")
        if install_pkgs:
            _makepkg_log.info(
                "Seeding the container with "
                f"{len(install_pkgs)} package(s): "
                + ", ".join(p.name for p in install_pkgs)
            )
    else:
        cmd = prefix + ["makepkg", "-p", pkgbuild_path.name] + flags

    _makepkg_log.info(f"Running {' '.join(cmd)} in {build_dir} with MAKEPKG_CONF={conf_path}")

    # Interactive branch: makepkg owns the terminal so prompts (pacman
    # conflict, gpg signing key) and full-screen tools (the kernel's nconfig)
    # work. It runs under run_with_pty's two-way proxy (3.2.0-F19): what the
    # user sees and types is unchanged, but every line also reaches us, so the
    # whole stream is teed into the per-package log and a failure's last lines
    # land in the unified run log and the diagnosis. Before this the logs said
    # only "Build failed" and every interactive failure needed forensics.
    # Exit-code signals (13 → AlreadyBuilt, 8 → install failure) still fire.
    if interactive:
        from sysforge.primitives import progress_hooks
        interactive_lines: list[str] = []

        from sysforge.primitives import kbuild_progress

        def _tee(line: str) -> None:
            clean = strip_ansi(line)
            interactive_lines.append(clean)
            log.write_pkg_log(clean)
            # Counted while the bar is yielded too: the total is what the next
            # kernel build's percentage is measured against.
            kbuild_progress.feed(clean)

        ui_closed = False

        def _on_screen_released() -> int:
            # 4.0.1-F6: the config UI has closed and the rest is a plain
            # compile. End the yield now: the bar and its clock come back.
            nonlocal ui_closed
            ui_closed = True
            yielded.close()
            return progress_hooks.hooks().reserved_rows()

        def _on_interactive_idle(latest: str | None) -> None:
            # Bar detail only, and only once the bar is back: a log line here
            # could land in the middle of the UI, and _tee logs every line.
            if ui_closed:
                progress_hooks.hooks().heartbeat(
                    strip_ansi(latest).strip() if latest
                    else f"no output for ~{MAKEPKG_HEARTBEAT_S:.0f}s")

        try:
            with contextlib.ExitStack() as yielded:
                yielded.enter_context(progress_hooks.hooks().yield_terminal("child"))
                returncode = run_with_pty(
                    cmd, cwd=build_dir, env=env,
                    line_callback=_tee,
                    forward_bytes=True,
                    preexec_fn=make_child_preexec(child_mem_cap),
                    idle_callback=_on_interactive_idle,
                    idle_timeout_s=MAKEPKG_HEARTBEAT_S,
                    interactive=True,
                    on_screen_released=_on_screen_released,
                )
        finally:
            # The container-side conf is only needed while makepkg runs; the
            # classification below reads captured output and side-car logs.
            if sandbox_cleanup is not None:
                sandbox_cleanup()
        if returncode != 0:
            if returncode == 13:
                raise AlreadyBuilt(pkgbuild_path)
            if returncode == 8:
                _makepkg_log.error("Dependency resolution failed.")
            tail = select_failure_tail(interactive_lines, MAKEPKG_FAILURE_TAIL_LINES)
            if tail:
                _log_interactive_failure_tail(tail, returncode)
            cpe = subprocess.CalledProcessError(returncode, "makepkg")
            # Interactive mode inherits the TTY, so makepkg's stdout was never
            # captured. Recover a diagnosis from the build's side-car logs
            # (meson-log.txt / CMakeError.log) under the effective build dir so
            # `sysforge state failed` records a real signature instead of just
            # "Aborted by user". Best-effort — never mask the real failure.
            try:
                from sysforge.primitives.build_diag import (
                    diagnose as _build_diagnose,
                    render_suggestions as _render_diag_suggestions,
                )
                diag_dir = _effective_build_dir(pkgbuild_path, resolved_profile)
                # Interactive stdout was never captured; recover the build
                # output from the LOGDEST log (if OPTIONS+=log) so the matchers
                # have text beyond the meson/cmake side-cars.
                # The captured tail comes first: it is what the user saw.
                _log_lines = tail + list(_logdest_tail(pkgbuild_path) or [])
                _suggestions = _build_diagnose(_log_lines, diag_dir)
                if _suggestions:
                    _makepkg_log.info(_render_diag_suggestions(_suggestions))
                    # Deliberate dynamic attr, read via getattr by callers.
                    cpe.diagnosis = _suggestions  # pyright: ignore[reportAttributeAccessIssue]
            except Exception as _diag_e:
                _makepkg_log.debug(f"interactive postflight diagnosis skipped: {_diag_e}")
            # Deliberate dynamic attr, read via getattr by callers. Left empty
            # on purpose although the lines are now captured: auto-repair walks
            # it and may rewrite the build tree, which an interactive build has
            # never been subject to; 3.2.0-F19 changes what is logged only.
            cpe.captured_output = []  # pyright: ignore[reportAttributeAccessIssue]
            raise cpe
        if on_success is not None:
            on_success()
        return

    # Non-interactive branch: attach makepkg's stdout+stderr to a pty so child
    # tools that gate live UI on isatty() (cargo, configure spinners) emit
    # their progress animation. run_with_pty forwards bytes verbatim to
    # sys.stdout when sysforge itself is on a tty (so the user sees the live
    # animation), and delivers decoded lines to _on_line regardless. The
    # callback runs the same failure classification (prepare/build/package),
    # missing-dep collection, already-built detection, and clang->GCC mismatch
    # pattern matching (with curly-quote normalization) as before. In verbose
    # mode, byte forwarding is suppressed and lines route to _makepkg_log
    # (prefixed [MAKEPKG][DEBUG] in the log file). When sysforge stdout is
    # piped (e.g. `sysforge update | tee log.txt`), byte forwarding is also
    # suppressed so captured logs stay free of \r/ANSI garbage.
    verbose_log = log.get_verbosity() >= 3
    # Appended to by _on_line, a closure: a plain `failed_stage = None` reads
    # as None at the checks below to a type checker (3.5.0-B95).
    failed_stages: list[str] = []
    missing_deps: list[str] = []
    toolchain_mismatch = False
    already_built = False
    captured_lines: list[str] = []

    from sysforge.primitives import mesa_pgo as _mesa_pgo
    from sysforge.primitives import kbuild_progress as _kbuild_progress

    def _on_line(stripped: str) -> None:
        nonlocal toolchain_mismatch, already_built
        # The pty makes the child think it has a terminal, so compilers embed
        # color/erase/OSC-8-hyperlink escapes *inside* diagnostic tokens (GCC
        # hyperlinks the quoted option name). Strip them before any substring
        # match, capture, or logging — raw bytes still reach the terminal via
        # forward_bytes.
        stripped = strip_ansi(stripped)
        captured_lines.append(stripped)
        # 3.2.0-F9: count IR-PGO hash mismatches (a no-op unless the wrapper armed it).
        _mesa_pgo.observe_line(stripped)
        # A kernel build's step count for the bar (a no-op unless armed).
        _kbuild_progress.feed(stripped)
        if "A failure occurred in prepare()." in stripped:
            failed_stages.append("prepare")
        elif "A failure occurred in build()." in stripped:
            failed_stages.append("build")
        elif "A failure occurred in package()." in stripped:
            failed_stages.append("package")
        elif "target not found:" in stripped:
            missing_deps.append(stripped.strip())
        elif "A package has already been built" in stripped:
            already_built = True
        if not toolchain_mismatch:
            # GCC emits curly quotes ‘…’ (U+2018/U+2019) when the locale
            # supports them; normalize to ASCII apostrophes so our patterns
            # match regardless of the shell's LC_MESSAGES setting.
            _normalized = stripped.replace("\u2018", "'").replace("\u2019", "'")
            for _pat in TOOLCHAIN_MISMATCH_PATTERNS:
                if _pat in _normalized:
                    toolchain_mismatch = True
                    break
        if verbose_log:
            _makepkg_log.debug(stripped)

    def _on_idle(latest: str | None) -> None:
        # Surfaces ninja-style \r status redraws (and pure silence) into the
        # log so `sysforge log <pkg>` keeps moving during long compile phases.
        # Routed through _makepkg_log so the entry inherits the same
        # [SYSFORGE][DEBUG][MAKEPKG] prefix and ends up in the per-package log
        # automatically — visible at -vvv on the terminal, always in the file.
        from sysforge.primitives import progress_hooks

        if latest:
            detail = strip_ansi(latest).strip()
            _makepkg_log.debug(f"[heartbeat] {detail}")
        else:
            detail = f"no output for ~{MAKEPKG_HEARTBEAT_S:.0f}s"
            _makepkg_log.debug(f"[heartbeat] {detail}")
        # A whole package build sits inside one tick(), so without this the bar
        # holds a single "building · <pkg>" line for the build's entire length
        # — six minutes, on the run this was found on (3.2.0-B13). The idle
        # callback already knows what the child is compiling; this is the
        # channel that was missing. It only sets the detail: the bar's
        # scheduled repaint shows it — run_with_pty itself while it forwards
        # output, the display's ticker otherwise (3.3.0-F2).
        progress_hooks.hooks().heartbeat(detail)

    forward_bytes = _forwards_to_terminal(interactive=False)
    # makepkg's child tools (cargo/ninja/cmake) do their own full-screen cursor
    # addressing. Size the child's pty one row shorter than the terminal (the
    # rows the progress bar reserves) so the child confines its redraws/scrolling
    # to the region above the bar and never collapses output onto the bar row —
    # the bar stays permanently visible during the build.
    from sysforge.primitives import progress_hooks
    progress_hooks.hooks().build_started()  # a fresh build's ninja totals
    try:
        returncode = run_with_pty(
            cmd, cwd=build_dir, env=env,
            line_callback=_on_line,
            forward_bytes=forward_bytes,
            preexec_fn=make_child_preexec(child_mem_cap),
            idle_callback=_on_idle,
            idle_timeout_s=MAKEPKG_HEARTBEAT_S,
            reserve_bottom_rows=progress_hooks.hooks().reserved_rows(),
            clip_cargo_frames=cargo_width_fixed,
        )
    finally:
        if sandbox_cleanup is not None:
            sandbox_cleanup()

    if returncode != 0:
        # Persist the tail of real makepkg/ninja output to the per-package log.
        # At normal verbosity the live stream only reaches the terminal
        # (forward_bytes) and the log gets heartbeats, so without this the actual
        # failing block (e.g. ninja's `FAILED:` lines) never lands on disk and the
        # failure can't be diagnosed after the fact. Logged at DEBUG so it goes to
        # the per-package log file without re-spamming the console; at -vvv every
        # line was already logged, so skip. Exit 13 (already-built) is not a real
        # failure — no tail needed there.
        if not verbose_log and returncode != 13 and not already_built and captured_lines:
            tail = select_failure_tail(captured_lines, MAKEPKG_FAILURE_TAIL_LINES)
            _makepkg_log.debug(
                f"--- last {len(tail)} line(s) of makepkg output "
                f"(build failed, exit {returncode}) ---"
            )
            for _line in tail:
                _makepkg_log.debug(_line)
            _makepkg_log.debug("--- end captured makepkg output ---")
        # Exit code 13 = E_ALREADY_BUILT (matching .pkg.tar already in PKGDEST).
        # Also detect via output match for chroot wrappers that may rewrite the
        # exit code. Caller (update.py) installs the existing artifact instead
        # of treating this as a build failure.
        if returncode == 13 or already_built:
            raise AlreadyBuilt(pkgbuild_path)
        # Exit code 8 = E_INSTALL_FAILED (pacman failed to install deps).
        # Also triggered when we collected explicit "target not found" lines.
        failed_stage = failed_stages[-1] if failed_stages else None
        if returncode == 8 or missing_deps:
            _makepkg_log.error("Dependency resolution failed.")
            for dep in missing_deps:
                _makepkg_log.error(f"  {dep}")
            for level, msg in missing_dep_hints(
                    missing_deps, sandboxed=sandbox.enabled,
                    state_dir=_sandbox_state_dir()):
                getattr(_makepkg_log, level)(msg)
        elif failed_stage == "prepare":
            _makepkg_log.info("prepare() failed: likely an upstream issue "
                      "(patch conflict, changed upstream state, or fetch error); "
                      "sysforge does not modify prepare()")
        elif failed_stage == "build":
            _makepkg_log.info("build() failed: could be upstream or a flag/toolchain "
                      "incompatibility from the active sysforge profile")
        elif failed_stage == "package":
            _makepkg_log.info("package() failed: likely an upstream issue; "
                      "sysforge does not modify package()")
        else:
            _makepkg_log.info("see the captured output tail in the per-package log "
                      "for the failing block (or re-run with -vvv for full output)")
        if toolchain_mismatch:
            _makepkg_log.warn(
                "Detected clang-only compiler flag rejected by GCC: "
                "the package's build system likely invokes a hardcoded gcc/g++"
            )
            err = ToolchainMismatchError(returncode, "makepkg")
            # Deliberate dynamic attr, read via getattr by callers.
            err.captured_output = captured_lines  # pyright: ignore[reportAttributeAccessIssue]
            raise err

        # Postflight diagnosis — scan captured output + side-car logs (meson,
        # cargo) for known signatures and print an actionable fix block
        # before the build-failure exception propagates. This is the long
        # tail of toolchain_preflight: catches cases that aren't predictable
        # from makedepends (e.g. vendored meson subprojects that pull in
        # rust without listing it in the parent PKGBUILD).
        _suggestions = []
        try:
            from sysforge.primitives.build_diag import (
                diagnose as _build_diagnose,
                render_suggestions as _render_diag_suggestions,
            )
            _suggestions = _build_diagnose(
                captured_lines, build_dir,
                active_rust_toolchain=os.environ.get("RUSTUP_TOOLCHAIN"),
            )
            if _suggestions:
                _makepkg_log.info(_render_diag_suggestions(_suggestions))
        except Exception as _diag_e:  # diagnosis must never mask the real failure
            _makepkg_log.debug(f"postflight diagnosis skipped: {_diag_e}")

        cpe = subprocess.CalledProcessError(returncode, "makepkg")
        # consumed by auto_repair; deliberate dynamic attr, read via getattr by callers
        cpe.captured_output = captured_lines  # pyright: ignore[reportAttributeAccessIssue]
        # Postflight diagnosis (build_diag suggestions) — carried up so the
        # caller (sysforge update) can persist signature/fix_cmd alongside the
        # failure in build_state.toml. List of FixSuggestion; [] when nothing
        # matched. Deliberate dynamic attr, read via getattr by callers.
        cpe.diagnosis = _suggestions  # pyright: ignore[reportAttributeAccessIssue]
        raise cpe

    if on_success is not None:
        on_success()


class BuildAborted(RuntimeError):
    """The user chose 'abort' at a build-failure/install-failure menu.

    A ``RuntimeError`` subclass carrying the same ``[build_failed]`` message and
    attrs as an ordinary failure, so existing handlers are unchanged — but
    distinguishable, so best-effort callers that swallow build failures (the
    toolchain training-corpus pass) re-raise an explicit user abort instead of
    carrying on."""


def _build_failed_error(
    cause: Exception, message: str | None = None, *, aborted: bool = False,
) -> RuntimeError:
    """Wrap a build failure in the ``[build_failed]`` RuntimeError, preserving
    the postflight ``diagnosis`` and ``captured_output`` from the underlying
    CalledProcessError so `sysforge update` can persist them to build_state.

    ``message`` overrides the default ``[build_failed] <cause>`` text (used by
    the interactive user-abort raises, which keep their own wording but still
    carry the diagnosis recovered from the build's side-car logs)."""
    err = (BuildAborted if aborted else RuntimeError)(
        message or f"[build_failed] {cause}"
    )
    # Deliberate dynamic attrs, mirroring the CalledProcessError/
    # ToolchainMismatchError carriers above; read via getattr by callers.
    err.diagnosis = getattr(cause, "diagnosis", None)  # pyright: ignore[reportAttributeAccessIssue]
    err.captured_output = getattr(  # pyright: ignore[reportAttributeAccessIssue]
        cause, "captured_output", None
    )
    return err

@dataclass
class RecoveryOutcome:
    action: str                      # "retry" | "abort"
    overrides: dict | None = None    # {"cc","cxx","ld"} after a successful swap


_LAST_RECOVERY: "contextvars.ContextVar[RecoveryOutcome | None]" = \
    contextvars.ContextVar("_LAST_RECOVERY", default=None)


def take_last_recovery() -> "RecoveryOutcome | None":
    """Consume the most recent RecoveryOutcome (set by the recovery menu when a
    swap succeeded). Returns None and resets after read."""
    out = _LAST_RECOVERY.get()
    _LAST_RECOVERY.set(None)
    return out


def _recover_menu_choices(have_swap: bool,
                          label: str) -> tuple[str, tuple[str, ...]]:
    swap_line = "  [c] retry with a different compiler / linker\n" if have_swap else ""
    msg = (
        f"Recover {label}:\n"
        "  [e] edit PKGBUILD in $EDITOR: retries automatically on exit\n"
        f"{swap_line}"
        "  [r] retry as-is            (Enter)\n"
        "  [a] abort\n"
        "Choice: "
    )
    choices = ("e", "c", "r", "a") if have_swap else ("e", "r", "a")
    return msg, choices


def _summary_linker(resolved_profile, conf_path):
    """The linker the failed build actually used, for the failure summary.

    Reads the LDFLAGS of the emitted conf, the one makepkg ran with: it already
    merges profile, ``--ld`` and the variant's lld default, which the profile
    alone does not show (4.0.1-B15). An unreadable or missing conf falls back
    to the profile's LDFLAGS, then ``"ld"`` (1.2.0-B4)."""
    from sysforge.primitives.config import _parse_one_makepkg_conf
    try:
        raw = _parse_one_makepkg_conf(Path(conf_path)).get("LDFLAGS")
    except Exception:
        raw = None
    return resolve_effective_linker(
        ld_override=None,
        profile_ldflags=(resolved_profile.get("LDFLAGS", "") if raw is None
                         else unquote_conf_value(raw)),
        system_ldflags="",
    )


# Coherent (cc, cxx) toolchain units. The recovery-menu swap offers these as a
# unit — pick "gcc" or "clang", never two independent free-text compilers — so a
# retry can't end up with a mismatched cc/cxx (e.g. gcc + clang++), which
# produces an incoherent override that just fails the retry confusingly
# (2.1.0-B1). Linker choice stays a separate axis (see _prompt_toolchain_swap).
_TOOLCHAIN_UNITS = (
    ("gcc", "gcc", "g++"),
    ("clang", "clang", "clang++"),
)


def _available_toolchain_units():
    """The toolchain units whose cc *and* cxx are both resolvable on PATH.

    Enumerating only installed toolchains keeps the menu honest — offering a
    ``clang`` unit on a machine without clang would just swap one build failure
    for another."""
    return [
        (name, cc, cxx)
        for (name, cc, cxx) in _TOOLCHAIN_UNITS
        if shutil.which(cc) and shutil.which(cxx)
    ]


def _prompt_toolchain_swap(resolved_profile):
    """Prompt for a coherent compiler/linker swap.

    Returns ``(cc, cxx, ld)`` for a retry, or ``None`` if the user backs out
    (re-show the top recovery menu). CC/CXX always come from one toolchain unit
    (2.1.0-B1); ``[m]`` is an advanced escape hatch for a hand-entered pair, and
    LD is prompted separately (linker choice is orthogonal to the compiler)."""
    cur_cc = resolved_profile.get("CC")
    cur_cxx = resolved_profile.get("CXX")
    units = _available_toolchain_units()

    lines = ["Choose a compiler toolchain:"]
    keys: list[str] = []
    for name, cc, cxx in units:
        keys.append(name)
        marker = "  (current)" if cur_cc == cc and cur_cxx == cxx else ""
        lines.append(f"  [{name}] CC={cc}  CXX={cxx}{marker}")
    lines.append("  [m] enter cc/cxx manually")
    lines.append("  [b] back")
    keys.extend(["m", "b"])
    choice = prompt_choice(
        "\n".join(lines) + "\nToolchain: ", tuple(keys),
        default="b", eof_default="b", tag="MAKEPKG",
    )

    if choice == "b":
        return None
    if choice == "m":
        new_cc = prompt_text(f"CC [{cur_cc or 'default'}]: ",
                             default=cur_cc or "", tag="MAKEPKG")
        new_cxx = prompt_text(f"CXX [{cur_cxx or 'default'}]: ",
                              default=cur_cxx or "", tag="MAKEPKG")
        blank = "blank to keep"
    else:
        _name, new_cc, new_cxx = next(u for u in units if u[0] == choice)
        # A unit swaps the whole bundle, its linker included (3.5.0-F12).
        blank = f"blank for the {_name} default"
    new_ld = prompt_text(f"LD (e.g. lld, bfd, mold; {blank}): ",
                         default="", tag="MAKEPKG")
    return new_cc, new_cxx, new_ld


def _run_recovery_menu(pkgbuild_path, conf_path, resolved_profile, *,
                       extra_env, extra_flags, interactive, strip_flags,
                       reemit_conf, pkgbase):
    """Interactive recovery loop. Returns a RecoveryOutcome; only returns on a
    successful retry or an abort. Re-invokes invoke_makepkg internally for the
    editor and swap paths so a still-failing retry re-shows the menu."""
    pkgbuild_path = Path(pkgbuild_path).resolve()
    cc = resolved_profile.get("CC", "(default)")
    cxx = resolved_profile.get("CXX", "(default)")
    ld = _summary_linker(resolved_profile, conf_path)
    # The banner names the toolchain the *last* attempt ran with: a failed swap
    # reports its own cc/cxx/ld, and retry-as-is / edit re-run the original.
    original = used = (cc, cxx, ld)
    have_swap = reemit_conf is not None
    orig_snapshot = pkgbuild_path.with_suffix(pkgbuild_path.suffix + ".orig")

    label = pkgbase or pkgbuild_path.name
    while True:
        _makepkg_log.ui(f"Build failed: {label}")
        _makepkg_log.ui(
            f"  Toolchain used:  CC={used[0]}  CXX={used[1]}  LD={used[2]}")
        msg, choices = _recover_menu_choices(have_swap, label)
        choice = prompt_choice(msg, choices, default="r", eof_default="a",
                               tag="MAKEPKG")

        if choice == "a":
            return RecoveryOutcome(action="abort")

        if choice == "e":
            editor, source = resolve_editor()
            if not editor_usable(editor):
                _makepkg_log.error(
                    "No usable $EDITOR (set SYSFORGE_EDITOR or [ui].editor).")
                continue
            if not orig_snapshot.exists():
                try:
                    orig_snapshot.write_text(pkgbuild_path.read_text())
                except OSError as e:
                    _makepkg_log.warn(f"Could not snapshot PKGBUILD.orig: {e}")
            run_tty_argv([editor, str(pkgbuild_path)])
            used = original
            try:
                invoke_makepkg(pkgbuild_path, conf_path, resolved_profile,
                               extra_env, extra_flags, interactive, strip_flags)
                return RecoveryOutcome(action="retry")
            except subprocess.CalledProcessError:
                continue  # still failing → re-show menu

        if choice == "c" and have_swap:
            # Present the compiler choice as a coherent toolchain unit (gcc or
            # clang), never two independent free-text prompts — a mixed cc/cxx
            # pair just fails the retry confusingly (2.1.0-B1). A "back" answer
            # (None) re-shows the top recovery menu.
            swap = _prompt_toolchain_swap(resolved_profile)
            if swap is None:
                continue
            new_cc, new_cxx, new_ld = swap
            # CC/CXX are env-delivered (resolve_env_vars injects them, and
            # invoke_makepkg applies extra_env LAST, over the conf). Re-emitting
            # the conf alone is not enough — the stale extra_env["CC"]/["CXX"]
            # would clobber it — so overlay the swap onto a copy of extra_env.
            # LD stays conf-delivered (LDFLAGS) via reemit_conf; not an env key.
            swap_env = dict(extra_env or {})
            if new_cc:
                swap_env["CC"] = new_cc
            if new_cxx:
                swap_env["CXX"] = new_cxx
            swap_ld = new_ld or ld
            try:
                with reemit_conf(new_cc, new_cxx, new_ld) as new_conf:
                    # Read now: the conf is gone once the block exits.
                    swap_ld = new_ld or _summary_linker(resolved_profile, new_conf)
                    invoke_makepkg(pkgbuild_path, new_conf, resolved_profile,
                                   swap_env, extra_flags, interactive,
                                   strip_flags)
                return RecoveryOutcome(
                    action="retry",
                    overrides={"cc": new_cc, "cxx": new_cxx, "ld": new_ld},
                )
            except subprocess.CalledProcessError:
                _makepkg_log.error(
                    f"Build still failed after compiler swap: {label}")
                used = (new_cc or cc, new_cxx or cxx, swap_ld)
                continue

        # choice == "r": retry as-is.
        used = original
        try:
            invoke_makepkg(pkgbuild_path, conf_path, resolved_profile,
                           extra_env, extra_flags, interactive, strip_flags)
            return RecoveryOutcome(action="retry")
        except subprocess.CalledProcessError:
            continue


def _this_builds_artifacts(pkgbuild_path) -> list:
    """The ``.pkg.tar*`` this PKGBUILD's static version produced, from PKGDEST
    or (when unset) the PKGBUILD dir. Empty when the version cannot be read."""
    from sysforge.primitives.makepkg_artifacts import find_artifacts
    from sysforge.primitives.pacman import get_pkgdest
    from sysforge.primitives.pkgbuild_meta import parse_pkgbuild
    from sysforge.primitives.version import format_version

    pkgbuild_path = Path(pkgbuild_path)
    try:
        globals_ = parse_pkgbuild(pkgbuild_path).get("globals", {})
    except Exception:  # noqa: BLE001 — unreadable PKGBUILD: offer nothing
        return []
    pkgnames = globals_.get("pkgname") or []
    if isinstance(pkgnames, str):
        pkgnames = [pkgnames]
    if not pkgnames or not globals_.get("pkgver"):
        return []
    search_dir = get_pkgdest() or pkgbuild_path.resolve().parent
    return find_artifacts(search_dir, list(pkgnames), exact_ver=format_version(globals_))


def _invoke_with_retry(pkgbuild_path, conf_path, resolved_profile,
                       extra_env=None, extra_flags=None, interactive=False,
                       strip_flags=None, *, reemit_conf=None, pkgbase=None,
                       repair=None):
    """
    Invoke makepkg, retrying after manual correction if not in batch mode.

    If makepkg fails but .pkg.tar.* files are present in the build dir, the
    build itself likely succeeded and only the install step failed (e.g. due
    to a sudo timeout). In that case the user is offered a sudo re-auth +
    direct pacman -U path instead of a full rebuild.

    ``repair`` (``CalledProcessError -> bool``) is the build-failure
    auto-repair walk (§Build-failure auto-repair). It runs on every failure
    *before* the batch wrap and the recovery menu, since both replace the
    ``CalledProcessError`` and nothing above here could see one (4.0.0-B14);
    a ``True`` (the on-disk state was repaired) re-runs makepkg unchanged.
    The caller owns the once-per-scenario guard, so this cannot loop.
    """
    label = pkgbase or Path(pkgbuild_path).name
    if resolved_profile.get("batch", False):
        while True:
            try:
                invoke_makepkg(pkgbuild_path, conf_path, resolved_profile,
                               extra_env, extra_flags, interactive, strip_flags)
                break
            except ToolchainMismatchError:
                # Propagate so _run_build can auto-retry with the GCC flag
                # guard before falling back to normal batch-mode failure
                # handling.
                raise
            except subprocess.CalledProcessError as e:
                if repair is not None and repair(e):
                    continue
                _makepkg_log.error(
                    f"Build failed in batch mode, aborting ({label}): {e}")
                raise _build_failed_error(e) from e
    else:
        while True:
            try:
                invoke_makepkg(pkgbuild_path, conf_path, resolved_profile,
                               extra_env, extra_flags, interactive, strip_flags)
                break
            except ToolchainMismatchError:
                # Propagate so _run_build can auto-retry with the GCC flag
                # guard instead of prompting the user for manual correction.
                raise
            except subprocess.CalledProcessError as e:
                if repair is not None and repair(e):
                    continue
                _makepkg_log.error(f"Build failed ({label}): {e}")
                _makepkg_log.info(f"PKGBUILD location: {pkgbuild_path}")

                # Only when makepkg actually ran with --install (the flags
                # after the strip), and only this build's own artifacts: a bare
                # glob offered every older version in the dir, or nothing at
                # all with PKGDEST set (3.5.0-B61).
                effective = [f for f in (extra_flags or ())
                             if f not in (strip_flags or ())]
                installing = any(f in INSTALL_FLAGS for f in effective)
                built_pkgs = _this_builds_artifacts(pkgbuild_path) if installing else []
                if built_pkgs:
                    _makepkg_log.ui(
                            "Built packages found; build likely succeeded but "
                            "install failed (sudo timeout?):")
                    for p in built_pkgs:
                        _makepkg_log.ui(f"  {p.name}")
                    # Empty input (Enter) → "" → falls through to retry the
                    # full build below; "s" → install built packages with
                    # fresh sudo; "abort" → stop.
                    response = prompt_choice(
                        "[s]udo re-auth and install, fix PKGBUILD and press "
                        "Enter to retry, or type 'abort' to stop: ",
                        choices=("s", "abort"),
                        default="",
                        eof_default="abort",
                        tag="MAKEPKG",
                    )
                    if response == "s":
                        while True:
                            _makepkg_log.ui("Refreshing sudo credentials...")
                            # Prompts only if needed, with the bar yielded (3.3.0-F3).
                            ensure_credentials()
                            result = subprocess.run(  # noqa: TID251 — privileged pacman inherits the TTY, status inspected
                                privileged_argv(["pacman", "-U", "--noconfirm"])
                                + [str(p) for p in built_pkgs], preexec_fn=lift_for_child
                            )
                            if result.returncode == 0:
                                from sysforge.primitives.pacman import (
                                    record_installed_artifacts,
                                )
                                record_installed_artifacts(built_pkgs)
                                _makepkg_log.ui("Install succeeded.")
                                return
                            _makepkg_log.error(
                                       f"pacman -U failed (exit {result.returncode})")
                            retry = prompt_choice(
                                "Retry install? [s]udo re-auth again, or 'abort': ",
                                choices=("s", "abort"),
                                default="abort",
                                eof_default="abort",
                                tag="MAKEPKG",
                            )
                            if retry != "s":
                                raise _build_failed_error(
                                    e,
                                    "[build_failed] Aborted by user after install failure",
                                    aborted=True,
                                ) from e
                    elif response == "abort":
                        raise _build_failed_error(
                            e, "[build_failed] Aborted by user after build failure",
                            aborted=True,
                        ) from e
                    # anything else: fall through to retry the full build
                    _makepkg_log.info("Retrying build...")
                else:
                    outcome = _run_recovery_menu(
                        pkgbuild_path, conf_path, resolved_profile,
                        extra_env=extra_env, extra_flags=extra_flags,
                        interactive=interactive, strip_flags=strip_flags,
                        reemit_conf=reemit_conf, pkgbase=pkgbase)
                    if outcome.action == "abort":
                        raise _build_failed_error(
                            e, "[build_failed] Aborted by user after build failure",
                            aborted=True,
                        ) from e
                    # Menu's retry already ran a successful build. This function
                    # returns None, so surface any recovered overrides to the
                    # caller through the read-once _LAST_RECOVERY contextvar
                    # (drained by take_last_recovery) instead of changing the
                    # return contract.
                    _LAST_RECOVERY.set(outcome)
                    return

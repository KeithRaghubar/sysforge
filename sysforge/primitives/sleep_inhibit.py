# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""
primitives/sleep_inhibit.py — a logind sleep inhibitor held for a long verb

A multi-hour ``run toolchain`` (or a stack ``build``, an ``update``, kernel
AutoFDO collection, a ``bench``) can be cut short by idle-suspend. A verb that
opts in (``Verb.inhibit``) runs its ``execute`` inside :func:`hold`, which
takes a logind ``block`` lock for that span (4.0.0-F1).

No D-Bus binding: :func:`hold` spawns ``systemd-inhibit --what=<what>
--mode=block cat`` with a stdin pipe and closes the pipe on exit, at which
``cat`` sees EOF and the lock goes with it. The lock is bound to that open
fd, so a crash or SIGKILL of sysforge releases it too; nothing can leak. The
pipe is created non-inheritable, so makepkg and the other children never
hold it open past sysforge.

It never stands in a verb's way: with no ``systemd-inhibit`` (the container
and ``ci-local`` tiers) or a lock polkit refuses (a non-active session, such
as SSH), the verb runs unprotected and the reason is one ``debug()`` line.
``--no-ask-password`` is what makes that a refusal: without it polkit asks for
an admin password on the terminal, reading the keys meant for sysforge's own
prompts (4.0.1-B27).

Turned off by ``[build] inhibit_sleep = false`` or the global
``--no-inhibit-sleep`` for one run (:func:`enabled`).
"""
from __future__ import annotations

import shutil
import subprocess
from collections.abc import Generator
from contextlib import contextmanager

from sysforge import log
from sysforge.primitives.resource_guard import lift_for_child

_log = log.get_logger("INHIBIT")

# What the long build verbs block: idle-suspend and an explicit suspend or
# hibernate (logind's "sleep"). ``bench`` blocks idle only, since a suspend
# there costs a round, not hours of build (``bench_cmd``).
WHAT_SLEEP = "sleep:idle"
WHAT_IDLE = "idle"

# How long to wait for ``systemd-inhibit`` to exit once its stdin closes.
_RELEASE_TIMEOUT_S = 5

# The lock :func:`hold` has open, for :func:`describe_held`: (what, why, proc).
_held: list[tuple[str, str, subprocess.Popen]] = []  # noqa: TID251 — a type, not a spawn


def enabled(args, cfg: dict | None = None) -> bool:
    """Whether this run may take the lock: ``--[no-]inhibit-sleep`` >
    ``[build] inhibit_sleep`` > on.

    ``cfg`` is the loaded ``sysforge.toml`` (read here when ``None``). A
    non-bool config value is ignored, and an unreadable config never stops
    the verb.
    """
    flag = getattr(args, "inhibit_sleep", None)
    if flag is not None:
        return bool(flag)
    if cfg is None:
        try:
            from sysforge.primitives.config import load_sysforge_toml
            cfg = load_sysforge_toml()
        except Exception:  # noqa: BLE001 — a config read never blocks a verb
            cfg = {}
    value = ((cfg or {}).get("build", {}) or {}).get("inhibit_sleep", True)
    return value is not False


@contextmanager
def hold(what: str, why: str) -> Generator[bool]:
    """Hold a logind ``block`` inhibitor on *what* for the ``with`` body.

    Yields whether the lock was requested (``systemd-inhibit`` found and
    started); a polkit refusal shows only on release, as a ``debug()`` line,
    since waiting on it up front would delay every verb.
    """
    exe = shutil.which("systemd-inhibit")
    if exe is None:
        _log.debug("systemd-inhibit not found: running without a sleep inhibitor")
        yield False
        return
    argv = [exe, "--no-ask-password", f"--what={what}", "--who=sysforge",
            f"--why={why}", "--mode=block", "cat"]
    try:
        proc = subprocess.Popen(  # noqa: TID251 — held open for the verb's life; the lock lives on this stdin pipe
            argv, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE, preexec_fn=lift_for_child,
        )
    except OSError as e:
        _log.debug(f"systemd-inhibit could not start ({e}): running without a sleep inhibitor")
        yield False
        return
    _log.debug(f"holding a logind {what} inhibitor: {why}")
    _held.append((what, why, proc))
    try:
        yield True
    finally:
        _held.remove((what, why, proc))
        _release(proc, what)


def describe_held() -> list[str]:
    """One line per inhibitor :func:`hold` has open, for a run log's header.

    A ``run`` verb's stage opens its log after the runner took the lock, so
    the ``debug()`` line :func:`hold` writes never reaches that log; the
    stage's header calls this instead. A ``systemd-inhibit`` that has already
    exited non-zero was refused (polkit), so the line says so rather than
    claiming a lock that is not there.
    """
    lines = []
    for what, why, proc in _held:
        rc = proc.poll()
        if rc is None:
            lines.append(f"Sleep inhibitor: holding a logind {what} block lock ({why})")
        else:
            lines.append(f"Sleep inhibitor: not held, systemd-inhibit exited {rc} "
                         f"(polkit refuses the lock outside the active session); "
                         f"the machine may suspend during {why}")
    return lines


def _release(proc, what: str) -> None:
    """Close the pipe (dropping the lock) and reap ``systemd-inhibit``.

    ``communicate`` closes stdin itself, which is the release: ``cat`` sees
    EOF and exits, and ``systemd-inhibit`` with it.
    """
    try:
        err = proc.communicate(timeout=_RELEASE_TIMEOUT_S)[1]
    except subprocess.TimeoutExpired:
        proc.kill()
        err = proc.communicate()[1]
    if proc.returncode not in (0, None):
        detail = (err or b"").decode(errors="replace").strip()
        _log.debug(f"the {what} inhibitor was not held (systemd-inhibit exit "
                   f"{proc.returncode}{': ' + detail if detail else ''})")

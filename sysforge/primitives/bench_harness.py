# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""
bench_harness.py — interleaved compile timing and its statistics (3.4.0-F6).

Interleaving (stock, sysforge, stock, sysforge, …) spreads thermal and
page-cache drift across both compilers instead of loading it onto whichever ran
second. One untimed warm-up round per label primes the page cache. The numbers
are reported, never judged: there is no threshold here (no machine-calibrated
cutoffs).
"""
from __future__ import annotations

import re
import statistics
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from sysforge.primitives import run

SAME = "same"
DIFFERS = "differs"
MAJOR_GAP = "major-gap"


@dataclass(frozen=True)
class Job:
    """One compiler's round: argvs run in order, under *env* (``None`` = inherit).

    *setup* runs before each round, untimed (``bench package`` restores the
    pristine source tree there, since a second ``build()`` in a built tree is
    incremental).
    """

    argvs: tuple[tuple[str, ...], ...]
    env: dict[str, str] | None = None
    setup: tuple[tuple[str, ...], ...] = ()


class BenchFailed(RuntimeError):
    """A compile in the workload exited non-zero; names the compiler and command."""

    def __init__(self, label: str, argv: Sequence[str], detail: str, what: str = "compile"):
        self.label = label
        self.argv = list(argv)
        super().__init__(f"{label} {what} failed: {' '.join(argv)}: {detail}")


@dataclass(frozen=True)
class Stat:
    median: float
    low: float
    high: float


def _default_runner(argv, env):
    return run.probe(list(argv), env=env)


def _round(label: str, job: Job, runner, what: str = "compile") -> None:
    for argv in job.argvs:
        res = runner(list(argv), job.env)
        if res.returncode != 0:
            tail = (res.stderr or "").strip().splitlines()[-3:]
            raise BenchFailed(label, argv, " / ".join(tail) or f"exit {res.returncode}", what)


def _setup(label: str, job: Job, runner) -> None:
    if job.setup:
        _round(label, Job(job.setup, job.env), runner, "setup")


def run_interleaved(
    jobs: dict[str, Job],
    runs: int,
    *,
    runner: Callable | None = None,
    clock: Callable[[], float] = time.perf_counter,
    on_round: Callable[[str], None] | None = None,
    warmup: bool = True,
) -> dict[str, list[float]]:
    """Wall time per round, per label: one warm-up, then *runs* alternating rounds.

    The order within a round flips every round (ABBA, 3.4.0-F10): a systematic
    within-round effect, such as caches the first compiler warms for the second
    or a turbo budget the first one spends, then lands on each side equally
    instead of always on whichever label comes first. The warm-up keeps the
    declared order; it is untimed.

    *on_round* receives ``"warm-up"`` and then ``"round i/N"`` before each
    round starts (3.4.0-F9), so a caller can show progress without this
    primitive knowing about the display.

    ``warmup=False`` skips the warm-up round: for ``bench package`` it would be
    one more full build per compiler, and the untimed ``prepare()`` has already
    read the sources into the page cache. Each job's *setup* runs before every
    round, warm-up included, outside the clock.
    """
    if runs < 1:
        raise ValueError("runs must be >= 1")
    runner = runner or _default_runner
    report = on_round or (lambda _label: None)
    if warmup:
        report("warm-up")
        for label, job in jobs.items():
            _setup(label, job, runner)
            _round(label, job, runner)  # warm-up, untimed
    samples: dict[str, list[float]] = {label: [] for label in jobs}
    forward = list(jobs.items())
    for i in range(1, runs + 1):
        report(f"round {i}/{runs}")
        for label, job in (forward if i % 2 else forward[::-1]):
            _setup(label, job, runner)
            start = clock()
            _round(label, job, runner)
            samples[label].append(clock() - start)
    return samples


def summarize(samples: Sequence[float]) -> Stat:
    if not samples:
        raise ValueError("no samples")
    return Stat(statistics.median(samples), min(samples), max(samples))


_VER = re.compile(r"^(?:(?P<epoch>\d+):)?(?P<major>\d+)")


def _major(version: str) -> tuple[int, int]:
    m = _VER.match(version)
    if not m:
        return (0, -1)
    return (int(m.group("epoch") or 0), int(m.group("major")))


def version_relation(stock: str, installed: str) -> str:
    """``same`` / ``differs`` / ``major-gap`` over ``[epoch:]pkgver-pkgrel``."""
    if stock == installed:
        return SAME
    return DIFFERS if _major(stock) == _major(installed) else MAJOR_GAP


def ratio(stock: Stat, installed: Stat, relation: str) -> float | None:
    """Stock median over installed median; ``None`` across a major gap."""
    if relation == MAJOR_GAP or installed.median <= 0:
        return None
    return stock.median / installed.median

# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""
kbuild_progress.py — the kernel build's percentage on the progress bar.

ninja prints ``[done/total]`` and the bar turns it into a percentage; Kbuild is
recursive make, so it never knows its total and prints one quiet-mode line per
step (``  CC [M]  drivers/…/foo.o``) with none. The total here is the median
step count of this kernel's last few builds, kept in
``<state_dir>/kbuild_steps.toml``: one ring of the last five counts per
installed kernel name, the ``build_seconds`` shape. The median keeps one
incremental build (a few hundred steps) from turning the next full build's
estimate into nonsense, and a config that grew past the estimate holds at 99%
rather than claiming to be done.

The kernel stage arms a count around its build with :func:`counting`;
``makepkg_invoke`` feeds every output line to :func:`feed`, which is a no-op
unless armed (the ``package_pgo.observe_line`` shape). The count reaches the bar
through the heartbeat hook, as ``kbuild 74%`` (or ``kbuild 1200 steps`` with no
history), only when that text changes. Advisory only: a failed read is no
history, and a write never escalates and never raises.

Public API:
    is_step(line) -> bool            a Kbuild quiet-mode step line
    counting(expected) -> Counter    context manager: count this build's steps
    feed(line)                       count *line* if a count is armed
    expected(state_dir, name) -> int | None   median of the recorded counts
    record(state_dir, name, count)   append *count* to *name*'s ring
"""
from __future__ import annotations

import contextlib
import re
import tomllib
from collections.abc import Generator
from pathlib import Path
from statistics import median

from sysforge.primitives import atomic_write
from sysforge.primitives import progress_hooks

FILENAME = "kbuild_steps.toml"
_RING = 5
# Without history the bar shows the count, moving on every hundredth step.
_UNSCALED_EVERY = 100

# Kbuild's quiet mode: two spaces, an upper-case command tag (CC, LD, AR,
# HOSTCC, OBJCOPY, MODPOST, RUSTC L…), an optional ``[M]`` for a module, then
# the one target. Nothing else in a kernel build log has that shape.
_STEP_RE = re.compile(r"^  [A-Z][A-Z0-9_]{1,11}(?: [A-Z\[\]]{1,3})?\s+\S+\s*$")


def is_step(line: str) -> bool:
    """True if *line* is one Kbuild quiet-mode step."""
    return _STEP_RE.match(line) is not None


class Counter:
    """One build's step count, shown against *expected* when there is one."""

    def __init__(self, expected: int | None):
        self.expected = expected if expected and expected > 0 else None
        self.count = 0
        self._shown: str | None = None

    def feed(self, line: str) -> None:
        if not is_step(line):
            return
        self.count += 1
        if self.expected is not None:
            text = f"kbuild {min(99, self.count * 100 // self.expected)}%"
        elif self.count % _UNSCALED_EVERY == 0:
            text = f"kbuild {self.count} steps"
        else:
            return
        if text != self._shown:
            self._shown = text
            progress_hooks.hooks().heartbeat(text)


_active: Counter | None = None


@contextlib.contextmanager
def counting(expected: int | None) -> Generator[Counter, None, None]:
    """Count the steps of the build run inside, against *expected*."""
    global _active
    counter = Counter(expected)
    _active = counter
    try:
        yield counter
    finally:
        _active = None


def feed(line: str) -> None:
    """Fed every build-output line by ``makepkg_invoke``; a no-op unless armed."""
    if _active is not None:
        _active.feed(line)


def _read(state_dir: Path) -> dict[str, list[int]]:
    try:
        with (Path(state_dir) / FILENAME).open("rb") as f:
            table = tomllib.load(f).get("steps")
    except (OSError, tomllib.TOMLDecodeError):
        return {}
    if not isinstance(table, dict):
        return {}
    return {name: [int(s) for s in str(value).split(",") if s.strip().isdigit()]
            for name, value in table.items()}


def expected(state_dir: Path, name: str) -> int | None:
    """The median step count of *name*'s recorded builds, or ``None``."""
    ring = _read(state_dir).get(name)
    return int(median(ring)) if ring else None


def record(state_dir: Path, name: str, count: int) -> None:
    """Append *count* to *name*'s ring. A build of no steps (makepkg reused a
    package) is not recorded. Never raises."""
    if count <= 0 or '"' in name or "\\" in name:
        return
    with contextlib.suppress(Exception):
        data = _read(state_dir)
        data[name] = [*data.get(name, []), int(count)][-_RING:]
        lines = ["# Written by sysforge: Kbuild step counts of recent kernel builds,"
                 " for the progress bar's percentage. Safe to delete.", "", "[steps]"]
        lines += [f'"{n}" = "{",".join(str(c) for c in ring)}"'
                  for n, ring in sorted(data.items()) if ring]
        atomic_write.write_state(Path(state_dir) / FILENAME, "\n".join(lines) + "\n")

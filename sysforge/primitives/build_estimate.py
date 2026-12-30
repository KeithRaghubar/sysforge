# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""
build_estimate.py — learned build-time estimate from recorded durations.

Pure/IO-free: operates on an already-loaded BuildState. Each package's
``build_seconds`` is a bounded CSV ring (see build_state); the estimate takes
the outlier-robust *median* of each ring and sums across distinct pkgbases
(so a split package's one build is counted once). Never-built packages are
counted as unknown, never guessed — the number never overstates history.

Public API:
    estimate_seconds(names, build_state) -> (est_seconds, n_known, n_unknown)
    per_target_seconds(targets, build_state) -> list[int | None]
    format_duration(seconds) -> str
    format_total(seconds, *, unknown_mark="") -> str | None
    format_estimate(names, build_state) -> str | None
    format_estimate_vs_actual(estimated_s, actual_s) -> str
"""
from __future__ import annotations

from statistics import median

__all__ = ["estimate_seconds", "format_duration", "format_estimate",
           "format_estimate_vs_actual", "format_total", "per_target_seconds"]


def _fmt_hms(seconds: int) -> str:
    """Compact duration: ~Nh Nm, ~Nm, or ~Ns."""
    seconds = int(seconds)
    if seconds < 60:
        return f"~{seconds}s"
    mins = seconds // 60
    if mins < 60:
        return f"~{mins}m"
    return f"~{mins // 60}h {mins % 60:02d}m"


def format_duration(seconds: int | None) -> str:
    """One build's time for a list, ``?`` when it has no history (4.2.0-F8)."""
    return "?" if seconds is None else _fmt_hms(seconds)


def _median_seconds(entry) -> int | None:
    ring = [
        int(s)
        for s in (entry or {}).get("build_seconds", "").split(",")
        if s.strip().isdigit()
    ]
    return int(median(ring)) if ring else None


def per_target_seconds(targets, build_state) -> list[int | None]:
    """Each build target's median duration, in the order given (3.3.0-F1).

    ``targets`` is one list of pkgnames per build — a split package is one
    target, so it is counted once, taking the first member with history.
    ``None`` for a target never built before: the live ETA then falls back to
    the in-run mean for it rather than guessing.
    """
    out: list[int | None] = []
    for pkgnames in targets:
        secs = None
        for name in pkgnames:
            secs = _median_seconds(build_state.get(name))
            if secs is not None:
                break
        out.append(secs)
    return out


def estimate_seconds(names, build_state) -> tuple[int, int, int]:
    """Sum per-pkgbase median durations. Returns
    (estimated_seconds, n_with_history, n_unknown), both counts by distinct
    pkgbase over the requested names. Any member's history counts for the
    pkgbase, not only the first one's (4.2.0-B17)."""
    return _total(_per_base_seconds(names, build_state))


def _per_base_seconds(names, build_state) -> list[int | None]:
    members: dict[str, list[str]] = {}
    for name in names:
        base = (build_state.get(name) or {}).get("pkgbase", name)
        members.setdefault(base, []).append(name)
    return per_target_seconds(members.values(), build_state)


def _total(seconds) -> tuple[int, int, int]:
    known = [s for s in seconds if s is not None]
    return sum(known), len(known), len(seconds) - len(known)


def format_total(seconds, *, unknown_mark: str = "") -> str | None:
    """The total of :func:`per_target_seconds`'s answer, or None when no
    target has history. ``unknown_mark`` explains the ``?`` of a list above."""
    est, known, unknown = _total(seconds)
    if known == 0:
        return None
    tail = ""
    if unknown:
        tail = (f", plus {unknown} package{'s' if unknown != 1 else ''} with no history"
                f"{f' ({unknown_mark})' if unknown_mark else ''}")
    return f"Estimated build time: {_fmt_hms(est)}{tail}"


def format_estimate(names, build_state) -> str | None:
    return format_total(_per_base_seconds(names, build_state))


def format_estimate_vs_actual(estimated_s: int, actual_s: int) -> str:
    pct = round((actual_s - estimated_s) / estimated_s * 100) if estimated_s else 0
    sign = "+" if pct >= 0 else ""
    return (
        f"Build time: estimated {_fmt_hms(estimated_s)} · "
        f"actual {_fmt_hms(actual_s)} ({sign}{pct}%)"
    )

# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""
update/plan.py — what one ``sysforge update`` run is about to change (3.1.0-F4).

Pure model and renderer behind the confirmation gate (``update.command._phase_confirm``)
and the text ``--dry-run`` answer, so both show the same list. The header line
states the protections the run will build under (review, sandbox, freeze, AUR)
alongside what it will change.

Public API:
    PlanRow, Plan
    posture_line(review, sandbox, net) -> str
    profiles_override_sandbox(config) -> bool
    changes_for(r, lib_changes) -> list[LibChange]
    build_plan(*, to_build, pending_pacman_upgrade, sysupgrade_pending,
               promoted, review_marks, sandbox_marks, posture,
               sysupgrade_deferred, sysupgrade_names, lib_changes,
               build_seconds) -> Plan
    render_plan(plan) -> list[str]
"""
from __future__ import annotations

from dataclasses import dataclass

from sysforge.primitives import build_estimate, render


@dataclass(frozen=True)
class PlanRow:
    verb: str          # "rebuild" | "upgrade" | "sysupgrade"
    name: str
    detail: str
    marks: tuple[str, ...] = ()
    libs: str = ""     # "libfoo.so 3 → 4": what it links that the upgrade changes
    seconds: int | None = None  # expected build time; None without history


@dataclass(frozen=True)
class Plan:
    posture: str
    rows: tuple[PlanRow, ...]

    def is_empty(self) -> bool:
        return not self.rows


def _sandbox_short(policy) -> str:
    flag = getattr(policy, "run_override", None)
    if not policy.enabled:
        return "off (--no-sandbox)" if flag is False else "off"
    bits = [name for name, on in (("clean", policy.clean), ("update", policy.update),
                                  ("local-repo", policy.local_repo)) if on]
    if flag is True:
        bits.append("--sandbox")
    return f"on ({', '.join(bits)})" if bits else "on"


def posture_line(review, sandbox, net) -> str:
    if net.frozen:
        freeze = "on" + (f" (thawed: {', '.join(sorted(net.thawed))})" if net.thawed else "")
    else:
        freeze = "off"
    return " | ".join([
        f"review: {review.describe()}",
        f"sandbox: {_sandbox_short(sandbox)}",
        f"freeze: {freeze}",
        f"AUR: {'on' if net.aur_enabled else 'off'}",
    ])


def profiles_override_sandbox(config: dict) -> bool:
    """Whether any profile, or [defaults], sets ``sandbox_builds``. When none
    does, no package can differ from the global policy, and the plan skips
    resolving profiles altogether. Under ``--[no-]sandbox`` none can either."""
    from sysforge.primitives import build_sandbox
    if build_sandbox.get_policy().run_override is not None:
        return False
    if "sandbox_builds" in (config.get("defaults") or {}):
        return True
    return any(isinstance(p, dict) and "sandbox_builds" in p
               for p in (config.get("profiles") or {}).values())


def _pair(r) -> str:
    if r.installed_ver and r.pkgbuild_ver:
        return render.version_pair(r.installed_ver, r.pkgbuild_ver, equal_marker=False)
    return r.pkgbuild_ver or ""


def changes_for(r, lib_changes) -> list:
    """The library changes any member of *r* links, each once."""
    return list(dict.fromkeys(c for n in r.pkgnames for c in lib_changes.get(n, ())))


def _libs_text(changes, limit: int = 3) -> str:
    """``libicuuc.so, libicui18n.so 78 → 79; libfoo.so 3 gone``: libraries that
    move together share one version pair."""
    groups: dict[tuple, list[str]] = {}
    for c in changes:
        groups.setdefault((c.old, c.new), []).append(c.stem)
    out = []
    for (old, new), stems in groups.items():
        names = ", ".join(stems[:limit])
        if len(stems) > limit:
            names += f" +{len(stems) - limit} more"
        ver = render.version_pair(old, new, equal_marker=False) if new else f"{old} gone".strip()
        out.append(f"{names} {ver}")
    return "; ".join(out)


def build_plan(*, to_build, pending_pacman_upgrade, sysupgrade_pending, promoted,
               review_marks, sandbox_marks, posture, sysupgrade_deferred=None,
               sysupgrade_names=None, lib_changes=None, build_seconds=None) -> Plan:
    rows: list[PlanRow] = []
    for r in to_build:
        detail = promoted.get(r.pkgbase) or _pair(r)
        marks = tuple(m for m in ("PKGBUILD to review" if r.pkgbase in review_marks else None,
                                  sandbox_marks.get(r.pkgbase)) if m)
        rows.append(PlanRow("rebuild", r.pkgbase, detail, marks,
                            _libs_text(changes_for(r, lib_changes or {})),
                            (build_seconds or {}).get(r.pkgbase)))
    for r in pending_pacman_upgrade:
        rows.append(PlanRow("upgrade", r.pkgbase, _pair(r)))
    if sysupgrade_pending and sysupgrade_names:
        shown = ", ".join(sysupgrade_names[:8])
        if len(sysupgrade_names) > 8:
            shown += f", +{len(sysupgrade_names) - 8} more"
        rows.append(PlanRow("sysupgrade", "pacman -Syu",
                            f"{len(sysupgrade_names)} repo package(s), before the builds: {shown}"))
    elif sysupgrade_pending:
        # Not previewed, or left for the end (4.1.0-F5): no count, since the
        # local sync databases are stale before -Sy.
        when = "after the builds" + (f": {sysupgrade_deferred}" if sysupgrade_deferred else "")
        rows.append(PlanRow("sysupgrade", "pacman -Syu",
                            f"repo packages, {when}; pacman lists them as it runs"))
    return Plan(posture=posture, rows=tuple(rows))


def render_plan(plan: Plan) -> list[str]:
    lines = [f"{render.tag_header('UPDATE')}Plan: {plan.posture}"]
    if plan.is_empty():
        return lines + ["    nothing to change"]
    width = max(len(r.name) for r in plan.rows)
    # Build times (4.2.0-F8): a column of their own before the version, so no
    # note reads as part of one. Left out when no rebuild has history.
    builds = [r.seconds for r in plan.rows if r.verb == "rebuild"]
    total = build_estimate.format_total(builds, unknown_mark="?")
    times = [build_estimate.format_duration(r.seconds) if r.verb == "rebuild" else ""
             for r in plan.rows]
    time_width = max(map(len, times))
    for r, took in zip(plan.rows, times, strict=True):
        column = f"  {took:>{time_width}}" if total else ""
        marks = f"  [{'; '.join(r.marks)}]" if r.marks else ""
        libs = f"  {r.libs}" if r.libs else ""
        lines.append(f"    {r.verb:<10} {r.name:<{width}}{column}  {r.detail}{libs}{marks}")
    return lines + ([f"    {total}"] if total else [])

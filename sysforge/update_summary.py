# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""
update_summary.py — the ``sysforge update`` Phase 4 summary display.

Renders the per-package version-check results (``_UpdateResult``) into the
totals header and per-package lines. Pure presentation: it only formats and
prints — no logging, no state, no external dependencies beyond the result type.
``update.py`` re-imports ``_print_summary`` for the orchestrator and the test
surface.
"""

from collections.abc import Callable
from dataclasses import dataclass, field

from sysforge import log
from sysforge.primitives import render
from sysforge.update_result import _UpdateResult

# (tag, count_label, line_template) per action. line_template is formatted
# with the _UpdateResult fields plus a trailing {star} ("" or " *"). Order
# here is the order each action appears in summary header + per-package
# section.
_ACTION_FORMATS: dict[str, tuple[str, str, str]] = {
    "NEEDS_REBUILD":     ("NEEDS_REBUILD",     "need rebuild",
                          "{pkgbase}: {installed_ver} → {pkgbuild_ver}{star}"),
    "NEEDS_PACMAN_UPGRADE": ("NEEDS_PACMAN", "need pacman upgrade",
                          "{pkgbase}: {installed_ver} → {pkgbuild_ver} (pacman -Syu){star}"),
    "UP_TO_DATE":        ("UP_TO_DATE",        "up to date",
                          "{pkgbase}: {pkgbuild_ver}{star}"),
    "DEVEL":             ("DEVEL",             "devel",
                          "{pkgbase}: skipped (use --devel to rebuild){star}"),
    "DEVEL_EVAL_FAILED": ("DEVEL_EVAL_FAILED", "devel-eval-failed",
                          "{pkgbase}: pkgver() resolution failed (skipped){star}"),
    "DOWNGRADE":         ("DOWNGRADE",         "downgrade",
                          "{pkgbase}: installed {installed_ver} > pkgbuild "
                          "{pkgbuild_ver} (skipped){star}"),
    "PULL_FAILED":       ("SYNC_FAILED",       "sync failed",
                          "{pkgbase}: source sync failed (skipped){star}"),
    "RATE_LIMITED":      ("RATE_LIMITED",      "rate-limited",
                          "{pkgbase}: AUR rate-limited (skipped, retry later){star}"),
    "PURGE_REFUSED":     ("PURGE_REFUSED",     "purge refused",
                          "{pkgbase}: --cleansrc refused (local work present, skipped){star}"),
    "FROZEN":            ("FROZEN",            "source freeze",
                          "{pkgbase}: source freeze denied fetch (use --thaw){star}"),
    "AUR_DISABLED":      ("AUR_DISABLED",      "AUR disabled",
                          "{pkgbase}: AUR disabled ([aur] enabled = false), not updated{star}"),
    "SKIPPED_NO_CHECKUPDATES": ("NO_CHECKUPDATES", "skipped (no checkupdates)",
                          "{pkgbase}: checkupdates unavailable, install pacman-contrib{star}"),
}

# 2.6.1-F29: verdict colour, keyed by the same action strings as
# _ACTION_FORMATS so the two cannot drift apart on a new action. Green =
# eligible to act on, yellow = deliberately skipped and fine, red = a
# downgrade or a check that failed. Applied through render.tag_header(color=),
# which gates on log.use_color(); an action absent here prints plain.
#
# The [TAG] gutter is the only correct surface for this. The adjacent
# [VERSION] INFO line cannot take colour: log.info() builds its file-log text
# from the caller's own message and only decorates level+tag for the terminal,
# so an escape sequence in a message body is ungated and lands verbatim in
# sysforge-update.log. _print_summary uses bare print() and never reaches a
# file, so it is colour-safe by construction.
_ACTION_COLORS: dict[str, str] = {
    "NEEDS_REBUILD":            "green",
    "NEEDS_PACMAN_UPGRADE":     "green",
    "UP_TO_DATE":               "yellow",
    "DEVEL":                    "yellow",
    "FROZEN":                   "yellow",
    "AUR_DISABLED":             "yellow",
    "DOWNGRADE":                "red",
    "DEVEL_EVAL_FAILED":        "red",
    "PULL_FAILED":              "red",
    "RATE_LIMITED":             "red",
    "PURGE_REFUSED":            "red",
    "SKIPPED_NO_CHECKUPDATES":  "red",
}

# Actions that are always printed per-package regardless of verbosity.
# Everything else only appears under -v / verbose mode.
_ALWAYS_VERBOSE_ACTIONS = frozenset({
    "NEEDS_REBUILD", "NEEDS_PACMAN_UPGRADE", "DOWNGRADE", "FROZEN",
    "AUR_DISABLED",
})


def _shown_by_default(r: _UpdateResult) -> bool:
    """Actionable lines print at default verbosity. A partial split
    replacement (3.2.0-B31) is actionable whatever the verdict — a skipped
    ``DEVEL`` pkgbase would otherwise hide its leftover sibling."""
    return r.action in _ALWAYS_VERBOSE_ACTIONS or bool(r.replaced_members)


def _pkgbase_label(r: _UpdateResult) -> str:
    """``pkgbase (via member, …)`` when the pkgbase's namesake member is not
    installed, so the line never names only a package that is gone."""
    if r.via:
        return f"{r.pkgbase} (via {', '.join(r.via)})"
    return r.pkgbase


def _partial_replacement_notes(r: _UpdateResult) -> list[str]:
    """Explain a split pkgbase kept alive by members left behind after a
    sibling was replaced by its stock package, and how to finish the switch."""
    if not r.replaced_members:
        return []
    notes = [
        f"{member} was replaced by stock {stock}; "
        f"{', '.join(r.pkgnames)} still keeps {r.pkgbase} in the update"
        for member, stock in sorted(r.replaced_members.items())
    ]
    stock = sorted(set(r.stock_for_remaining.values()))
    if stock:
        notes.append(f"finish the switch: sudo pacman -S {' '.join(stock)}")
    leftover = sorted(pn for pn in r.pkgnames if pn not in r.stock_for_remaining)
    if leftover:
        notes.append(
            f"to stop rebuilding it: sysforge state forget {' '.join(leftover)}"
        )
    return notes


def _print_summary(results: list[_UpdateResult], args) -> None:
    if not results:
        log.result("[SYSFORGE] No packages to check.")
        return

    verbose = bool(getattr(args, "verbose", 0))

    # Totals header
    counts: dict[str, int] = {}
    no_record_count = 0
    for r in results:
        counts[r.action] = counts.get(r.action, 0) + 1
        if not r.has_build_record:
            no_record_count += 1

    parts = [f"{len(results)} packages"]
    for action, (_tag, label, _tmpl) in _ACTION_FORMATS.items():
        n = counts.get(action, 0)
        if n:
            parts.append(f"{n} {label}")
    if no_record_count:
        parts.append(f"{no_record_count} no build record")

    log.result(f"\n  Checking {', '.join(parts)}")
    log.result()

    for r in results:
        if not _shown_by_default(r) and not verbose:
            continue
        fmt = _ACTION_FORMATS.get(r.action)
        if fmt is None:
            continue
        tag, _label, tmpl = fmt
        star = " *" if not r.has_build_record else ""
        line = tmpl.format(
            pkgbase=_pkgbase_label(r),
            installed_ver=r.installed_ver,
            pkgbuild_ver=r.pkgbuild_ver,
            star=star,
        )
        log.result(f"{render.tag_header(tag, color=_ACTION_COLORS.get(r.action))}{line}")
        for note in _partial_replacement_notes(r):
            log.result(f"      {note}")

    if not verbose and any(not _shown_by_default(r) for r in results):
        log.result("  (run with -v to list each skipped/up-to-date package)")
    if no_record_count:
        log.result("\n  * = no build record")
    log.result()


# Owner-stage → advisory verb hint. kernel → "run kernel", toolchain →
# "run toolchain". Falls back to "run <stage>" for any future stage.
def _stage_verb(owner_stage: str) -> str:
    return f"run {owner_stage}"


@dataclass
class ResultSummary:
    built_pkgs: list[str] = field(default_factory=list)
    failed_pkgs: list[str] = field(default_factory=list)
    # 4.0.1-B13: the members of failed_pkgs never started, and the dependency
    # each one needs.
    dep_failed: dict[str, str] = field(default_factory=dict)
    # 3.2.0-B32: pkgbase -> why pacman did not install it. A subset of
    # ``built_pkgs`` (it built); rendered in its own section, not under Built.
    not_installed: dict[str, str] = field(default_factory=dict)
    pacman_upgrade_pkgs: list[str] = field(default_factory=list)
    installed_deps: list[str] = field(default_factory=list)
    pgo_skipped_pkgs: list[str] = field(default_factory=list)
    cleansrc_failures: list[str] = field(default_factory=list)
    install_only: bool = False
    pacman_upgrade_failed: bool = False
    # 3.0.0-F4: the trailing `pacman -Syu` ran as a requested system upgrade
    # rather than off a classified pacman-class package list, so there are no
    # per-package lines to render — only the fact that the transaction ran.
    system_upgrade_ran: bool = False
    # 3.0.0-F5: pkgname -> (old_ver, new_ver) read back off the local DB after
    # the flag-triggered transaction. `(None, new)` is a fresh install,
    # `(old, None)` a removal. Empty when the capture is off, the run was
    # offline, or nothing changed — the opaque fallback line still covers that.
    sysupgrade_changes: dict[str, tuple[str | None, str | None]] = field(
        default_factory=dict
    )
    skipped: int = 0
    # pkgbase -> (installed_ver, pkgbuild_ver)
    versions: dict[str, tuple[str | None, str | None]] = field(default_factory=dict)
    # 3.2.0-B31: pkgbase -> display label, only for split pkgbases whose
    # namesake member is not installed (``pkgbase (via member)``).
    labels: dict[str, str] = field(default_factory=dict)
    # 3.2.0-F15: "<pkgfile>: <member> is nested…" lines from payload_layout.
    layout_findings: list[str] = field(default_factory=list)
    # 3.2.0-F9: staleness lines for PGO-reusing rebuilds whose profile is stale.
    pgo_staleness_lines: list[str] = field(default_factory=list)
    # 3.0.0-F3: pkgbase -> refusal reason, and the packages accepted unreviewed
    # under [build] review = "accept".
    review_refused: dict[str, str] = field(default_factory=dict)
    review_accepted: list[str] = field(default_factory=list)
    # (pkgbase, installed_ver, upstream_ver, owner_stage)
    stage_owned_updates: list[tuple[str, str | None, str | None, str]] = field(
        default_factory=list
    )


def _fmt_pkg(summary: ResultSummary, pkgbase: str) -> str:
    """`pkgbase: old → new` when a version pair is known, else bare name."""
    name = summary.labels.get(pkgbase, pkgbase)
    pair = summary.versions.get(pkgbase)
    if pair is None:
        return name
    installed_ver, pkgbuild_ver = pair
    if installed_ver is None or pkgbuild_ver is None:
        return name
    # equal_marker=False: a built package reports what it was rebuilt to, so an
    # unchanged version still reads as a transition rather than "(=)".
    pair_text = render.version_pair(
        installed_ver, pkgbuild_ver, equal_marker=False, classify=True)
    return f"{name}: {pair_text}"


# 3.0.0-F5: a stock `-Syu` can be hundreds of packages, unlike the bounded
# managed list, so the default view shows a head and points at -v for the rest.
_SYSUPGRADE_DEFAULT_CAP = 10


def _sysupgrade_lines(
    changes: dict[str, tuple[str | None, str | None]],
) -> list[str]:
    """Render the captured system-upgrade diff, scaled by verbosity.

    At the default verbosity the block is capped at
    ``_SYSUPGRADE_DEFAULT_CAP`` entries with an elision line; `-v` and above
    print it in full. The cap is read here rather than passed in because it is
    purely presentational — the assembler's job ends at the version map.
    """
    lines: list[str] = []
    for name, (old, new) in sorted(changes.items()):
        if old is None:
            lines.append(f"{name}: (new) {new}")
        elif new is None:
            lines.append(f"{name}: {old} (removed)")
        else:
            lines.append(
                f"{name}: {render.version_pair(old, new, equal_marker=False, classify=True)}"
            )
    if log.get_verbosity() >= 1 or len(lines) <= _SYSUPGRADE_DEFAULT_CAP:
        return lines
    hidden = len(lines) - _SYSUPGRADE_DEFAULT_CAP
    return lines[:_SYSUPGRADE_DEFAULT_CAP] + [
        f"... and {hidden} more (-v for the full list)"
    ]


def _print_result_summary(
    summary: ResultSummary,
    *,
    emit: "Callable[[str], None]" = print,
) -> None:
    """Render the end-of-run summary line-by-line through ``emit``.

    ``emit`` defaults to :func:`print` (stdout only), keeping the renderer pure
    and its tests stdout-based. ``update.py`` passes ``log.ui`` so the summary
    is mirrored into the unified log the same way the old inline block was.
    """
    built_label = "installed" if summary.install_only else "built"
    landed = [pb for pb in summary.built_pkgs if pb not in summary.not_installed]
    header = (
        f"\n[SYSFORGE] Update complete: "
        f"{len(landed)} {built_label}, "
        + (f"{len(summary.not_installed)} NOT installed, "
           if summary.not_installed else "")
        + f"{len(summary.failed_pkgs)} failed, {summary.skipped} skipped"
        + (f", {len(summary.pgo_skipped_pkgs)} pgo-skipped"
           if summary.pgo_skipped_pkgs else "")
        + (f", {len(summary.review_refused)} refused at review"
           if summary.review_refused else "")
        + (f", {len(summary.pacman_upgrade_pkgs)} pacman-upgraded"
           if summary.pacman_upgrade_pkgs
           else (f", {len(summary.sysupgrade_changes)} system-upgraded"
                 if summary.sysupgrade_changes
                 else (", system upgraded" if summary.system_upgrade_ran else "")))
        + (" (pacman -Syu FAILED)" if summary.pacman_upgrade_failed else "")
        + "."
    )
    emit(header)

    def _section(label: str, lines: list[str]) -> None:
        if not lines:
            return
        emit(f"  {label}")
        for line in lines:
            emit(f"    {line}")

    if landed:
        label = "Installed:" if summary.install_only else "Built:"
        _section(label, [_fmt_pkg(summary, pb) for pb in landed])

    if summary.not_installed:
        label = "NOT installed:" if summary.install_only else "Built, NOT installed:"
        _section(label, [
            f"{_fmt_pkg(summary, pb)} ({reason})"
            for pb, reason in summary.not_installed.items()
        ])
        emit("    resolve the above, then `sysforge update --install-only` "
             "installs the built artifacts without rebuilding")

    if summary.review_refused:
        _section("Refused at review:", [
            f"{pb}: {why}" for pb, why in summary.review_refused.items()])
        emit("    run `sysforge build --failed` at a terminal to review and build "
             "them ([build] review in packages.toml)")

    if summary.review_accepted:
        _section("Accepted without review:", list(summary.review_accepted))

    if summary.installed_deps:
        _section("Dependencies:", list(summary.installed_deps))

    if summary.pacman_upgrade_pkgs:
        label = ("Pacman-Syu (transaction FAILED):"
                 if summary.pacman_upgrade_failed else "Pacman-Syu:")
        _section(label, [_fmt_pkg(summary, pb) for pb in summary.pacman_upgrade_pkgs])
    elif summary.system_upgrade_ran:
        # 3.0.0-F4/F5: flag/config-triggered `pacman -Syu`. pacman resolved the
        # transaction, so there is no classified package list — but the local-DB
        # read-back (F5) recovers what it actually did. Without that capture the
        # only fact this renderer owns is that the transaction ran.
        label = ("Pacman-Syu (transaction FAILED):"
                 if summary.pacman_upgrade_failed else "Pacman-Syu:")
        if summary.sysupgrade_changes:
            _section(label, _sysupgrade_lines(summary.sysupgrade_changes))
        else:
            _section(label, ["system upgrade (pacman resolved the transaction)"])

    if summary.failed_pkgs:
        _section("Failed:", [
            _fmt_pkg(summary, pb)
            + (f" ({summary.dep_failed[pb]})" if pb in summary.dep_failed else "")
            for pb in summary.failed_pkgs])
        emit("    `sysforge state failed` shows any diagnosed fix; after applying it, "
             "`sysforge build --failed` retries only these")

    if summary.layout_findings:
        _section("Payload layout (installed, but never read by its consumer):",
                 list(summary.layout_findings))

    if summary.pgo_staleness_lines:
        _section("PGO profile staleness:", list(summary.pgo_staleness_lines))

    if summary.cleansrc_failures:
        emit(
            f"  --cleansrc refused {len(summary.cleansrc_failures)} package(s) "
            "with local work; commit/push or resolve manually before retrying."
        )

    if summary.pgo_skipped_pkgs:
        _section(
            "PGO-skipped:",
            [f"{' '.join(summary.pgo_skipped_pkgs)} "
             "(run 'sysforge run toolchain' to rebuild profdata)"],
        )

    if summary.stage_owned_updates:
        emit("  Stage-owned updates available:")
        for pkgbase, installed_ver, upstream_ver, owner_stage in summary.stage_owned_updates:
            if installed_ver and upstream_ver:
                ver = render.version_pair(
                    installed_ver, upstream_ver, equal_marker=False, classify=True,
                )
            else:
                ver = upstream_ver or ""
            emit(f"    {pkgbase}   {ver}   {_stage_verb(owner_stage)}")
    emit("")


# ---------------------------------------------------------------------------
# `update --versions` report (3.1.0-F6)
#
# A read-only view onto the version-check walk the orchestrator has already
# run: no build loop, no pipeline stage. Deliberately lists only *actionable*
# rows — anything with a newer (or, for a downgrade, differing) version — and
# collapses everything up to date into the footer count, because the wall of
# 100+ unchanged packages is precisely what makes the full walk unreadable.
# ---------------------------------------------------------------------------

# Actions that represent a real version the user could move to. A failed check
# (PULL_FAILED, RATE_LIMITED, PURGE_REFUSED, DEVEL_EVAL_FAILED, …) is *not*
# an available version and must never occupy a row — reporting "unknown" as
# "available" is worse than staying silent.
_VERSIONS_ACTIONABLE = {
    "NEEDS_REBUILD": "",
    "NEEDS_PACMAN_UPGRADE": "pacman",
    "DOWNGRADE": "downgrade",
}

_VERSIONS_HEADERS = ("PACKAGE", "INSTALLED", "AVAILABLE")


def render_versions_report(
    results: "list[_UpdateResult]",
    stage_owned_updates: "list[tuple[str, str | None, str | None, str]]",
    *,
    devel_resolved: bool = False,
    emit: "Callable[[str], None]" = print,
) -> None:
    """Render the ``--versions`` table line-by-line through ``emit``.

    Pure presentation, mirroring :func:`_print_result_summary`: ``update.py``
    passes ``log.ui`` so the block lands in the unified run-log the same way
    every other pre-flight block does.

    ``stage_owned_updates`` carries the toolchain/kernel packages the walk
    skips; they are always shown here (that is the flag's reason to exist),
    annotated with the stage that owns them.

    ``devel_resolved`` reports whether ``--devel`` ran. Without it a VCS
    package has no resolved upstream version, so its AVAILABLE cell stays a
    placeholder rather than a fabricated value.
    """
    rows: list[tuple[str, str, str, str]] = []

    for r in results:
        note = _VERSIONS_ACTIONABLE.get(r.action)
        if note is None:
            continue
        rows.append((r.pkgbase, r.installed_ver or render.em_dash(),
                     r.pkgbuild_ver or render.em_dash(), note))

    # Unresolved VCS packages deliberately get NO row. Without --devel there is
    # no upstream version to report, and an "unknown" row is not actionable —
    # on a devel-heavy system they would outnumber the real answers 80:1 and
    # recreate the wall of noise this report exists to replace. They are
    # surfaced as a footer hint instead.
    unresolved_devel = [
        r for r in results
        if r.action == "DEVEL" and not r.pkgbuild_ver
    ]

    for pkgbase, installed_ver, upstream_ver, owner_stage in stage_owned_updates:
        rows.append((pkgbase, installed_ver or render.em_dash(),
                     upstream_ver or render.em_dash(), owner_stage))

    checked = len(results)
    up_to_date = sum(1 for r in results if r.action == "UP_TO_DATE")
    available = len(rows)

    def _devel_hint() -> None:
        if unresolved_devel and not devel_resolved:
            emit(f"  ({len(unresolved_devel)} devel package(s) unresolved: "
                 "pass --devel to resolve upstream versions)")

    sep = f" {render.middot()} "
    footer = (f"  {checked} checked{sep}{available} available"
              f"{sep}{up_to_date} up to date")

    emit("")
    if not rows:
        emit("  Nothing to update.")
        emit("")
        emit(footer)
        _devel_hint()
        emit("")
        return

    rows.sort(key=lambda row: row[0])
    w_pkg = max(len(_VERSIONS_HEADERS[0]), max(len(r[0]) for r in rows))
    w_inst = max(len(_VERSIONS_HEADERS[1]), max(len(r[1]) for r in rows))
    w_avail = max(len(_VERSIONS_HEADERS[2]), max(len(r[2]) for r in rows))

    emit((f"  {_VERSIONS_HEADERS[0]:<{w_pkg}}  {_VERSIONS_HEADERS[1]:<{w_inst}}  "
          f"{_VERSIONS_HEADERS[2]:<{w_avail}}").rstrip())
    for pkgbase, installed_ver, upstream_ver, note in rows:
        suffix = f"  [{note}]" if note else ""
        emit(f"  {pkgbase:<{w_pkg}}  {installed_ver:<{w_inst}}  "
             f"{upstream_ver:<{w_avail}}{suffix}".rstrip())

    emit("")
    emit(footer)
    _devel_hint()
    emit("")

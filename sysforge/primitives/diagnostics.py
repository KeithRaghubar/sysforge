# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""
diagnostics.py — one ``Finding`` type, one renderer, one axis runner.

Unifies the finding shapes that grew up independently across the probe
modules — ``GraphicsFinding`` / ``DeviceFinding`` / ``KernelFinding`` /
``ToolchainMismatchFinding`` (all already ``severity``/``check_id``/``message``/
``remediation``-shaped) plus the two outliers ``ToolchainCheck``
(``toolchain_preflight``) and ``FixSuggestion`` (``build_diag``) — into a
single :class:`Finding`.

``sysforge doctor`` is the user-facing front-end: it runs a set of *axes*
(each a callable returning ``list[Finding]``) and renders + exit-codes through
this module. The probes keep their own dataclasses and are converted at the
boundary by the ``adapt`` helpers, so no probe is rewritten and
the layering rule (``primitives`` never imports the ``pipeline`` layer) holds:
pipeline-layer checks are adapted by their *callers*, never imported here.

Public API:
    SEV_ERROR / SEV_WARN / SEV_INFO, normalize_severity, severity_rank
    Finding
    adapt(category, obj) / adapt_many(category, objs)
    error_count(findings)
    Skip, Pass, Roster, AxisResult, record(roster, check_id, result)
    Axis, run_axis(ax), run_axes(axes)
    render_axis(logger, label, findings, *, clean_msg, quiet, grouped, roster)
"""
from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

from sysforge import log
from sysforge.primitives import render

_log = log.get_logger("DIAG")


# ---------------------------------------------------------------------------
# Severity
# ---------------------------------------------------------------------------

SEV_ERROR = "error"
SEV_WARN = "warn"
SEV_INFO = "info"

# Rank for ordering / "worst severity" reductions. Higher = more severe.
_SEVERITY_RANK = {SEV_INFO: 0, SEV_WARN: 1, SEV_ERROR: 2}

# Some probes spell the middle level "warning" (e.g. ToolchainMismatchFinding);
# fold those aliases onto the canonical tokens. Anything unrecognised degrades
# to a warning rather than silently becoming an error.
_SEVERITY_ALIASES = {
    "error": SEV_ERROR,
    "err": SEV_ERROR,
    "critical": SEV_ERROR,
    "warn": SEV_WARN,
    "warning": SEV_WARN,
    "info": SEV_INFO,
    "informational": SEV_INFO,
    "notice": SEV_INFO,
}


def normalize_severity(severity: str | None) -> str:
    """Fold a probe's severity string onto SEV_ERROR / SEV_WARN / SEV_INFO."""
    if not severity:
        return SEV_WARN
    return _SEVERITY_ALIASES.get(severity.strip().lower(), SEV_WARN)


def severity_rank(severity: str) -> int:
    return _SEVERITY_RANK.get(normalize_severity(severity), _SEVERITY_RANK[SEV_WARN])


# ---------------------------------------------------------------------------
# The one finding type
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Finding:
    """A single diagnostic result.

    ``category`` is the axis tag (``abi``, ``depends``, ``graphics``,
    ``hardware``, ``toolchain``, ``kernel``, ``pacman``, ``state``, ``boot``,
    ``services``). ``fix_cmd`` / ``auto_remediable`` carry an optional
    remediation that a future ``--fix`` can execute; ``is_brick`` flags a
    boot-fatal condition (preserved from ``KernelFinding``). ``subject`` is an
    optional group key used only by ``render_axis(grouped=True)``; ignored in
    the default flat mode.
    """
    category: str
    severity: str
    check_id: str
    message: str
    remediation: str = ""
    fix_cmd: str | None = None
    auto_remediable: bool = False
    is_brick: bool = False
    #: Optional group key/label. Used only by ``render_axis(grouped=True)``;
    #: ignored in the default flat mode so existing axes are unaffected.
    subject: str = ""

    @property
    def is_error(self) -> bool:
        return self.severity == SEV_ERROR or self.is_brick


# ---------------------------------------------------------------------------
# Roster — which checks ran and which could not (3.1.0-F1)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Skip:
    """A check that could not run: its tool is missing, its input unreadable,
    or it does not apply to this host (vendor-gated). Returned by a check in
    place of ``None`` so "checked and healthy" and "never checked" stop
    looking identical. ``reason`` is shown verbatim in the ``-vv`` roster."""
    reason: str


@dataclass(frozen=True)
class Pass:
    """A check that ran, found nothing wrong, and has something to report:
    what it observed (``llvmpipe (LLVM 21.1.6, 256 bits)``), shown as an
    ``[OK]`` line at default verbosity (4.1.0-F1). A pass with nothing worth
    saying stays ``None``."""
    detail: str


@dataclass
class Roster:
    """The checks an axis ran and the ones it skipped, with why; ``passed``
    holds the ran checks that reported a :class:`Pass` detail."""
    ran: list[str] = field(default_factory=list)
    skipped: list[tuple[str, str]] = field(default_factory=list)
    passed: list[tuple[str, str]] = field(default_factory=list)

    def merge(self, other: "Roster") -> None:
        self.ran.extend(other.ran)
        self.skipped.extend(other.skipped)
        self.passed.extend(other.passed)


@dataclass
class AxisResult:
    """What an axis returns when it reports a roster. ``roster=None`` means the
    axis has not been migrated to report one (``Axis.run`` returning a bare
    list is normalised to this)."""
    findings: list
    roster: Roster | None = None


def record(roster: Roster, check_id: str, result):
    """File one check's result into ``roster`` and return its finding, if any.

    ``Skip`` → skipped (returns ``None``); ``None`` → ran and passed;
    ``Pass`` → ran and passed, its detail kept for the ``[OK]`` line; anything
    else → ran and produced that finding (returned for the caller to collect).
    """
    if isinstance(result, Skip):
        roster.skipped.append((check_id, result.reason))
        return None
    roster.ran.append(check_id)
    if isinstance(result, Pass):
        roster.passed.append((check_id, result.detail))
        return None
    return result


def record_many(roster: Roster, check_id: str, result) -> list:
    """:func:`record` for a check that returns a *list* of findings.

    ``Skip`` → skipped (returns ``[]``); ``None`` or a list → ran, returning
    the findings (possibly none) for the caller to collect (3.4.0-F5).
    """
    if isinstance(result, Skip):
        roster.skipped.append((check_id, result.reason))
        return []
    roster.ran.append(check_id)
    return list(result or [])


def run_checks(checks) -> "AxisResult":
    """Run ``[(check_id, zero-arg callable), ...]`` into one :class:`AxisResult`.

    The shared collector for list-shaped axes (3.4.0-F5): each callable returns
    a list of findings, a single finding, ``None`` or a :class:`Pass` (ran,
    healthy) or a :class:`Skip` (could not run). Order of findings follows
    ``checks``.
    """
    roster = Roster()
    findings: list = []
    for check_id, fn in checks:
        result = fn()
        if isinstance(result, Pass):
            record(roster, check_id, result)
        elif result is None or isinstance(result, (list, tuple, Skip)):
            findings += record_many(roster, check_id, result)
        else:
            findings.append(record(roster, check_id, result))
    return AxisResult(findings, roster)


# ---------------------------------------------------------------------------
# Adapters — convert the existing probe dataclasses to Finding
# ---------------------------------------------------------------------------

def adapt(category: str, obj) -> Finding:
    """Adapt any ``severity``/``check_id``/``message``/``remediation``-shaped
    object (GraphicsFinding, DeviceFinding, KernelFinding, ToolchainMismatchFinding)
    to a :class:`Finding`. Optional ``is_brick`` is carried when present.
    """
    return Finding(
        category=category,
        severity=normalize_severity(getattr(obj, "severity", SEV_WARN)),
        check_id=getattr(obj, "check_id", ""),
        message=getattr(obj, "message", ""),
        remediation=getattr(obj, "remediation", "") or "",
        is_brick=bool(getattr(obj, "is_brick", False)),
    )


def adapt_many(category: str, objs: Iterable) -> list[Finding]:
    return [adapt(category, o) for o in objs]


# ---------------------------------------------------------------------------
# Reductions
# ---------------------------------------------------------------------------

def axis_document(name: str, label: str, res: "AxisResult") -> dict:
    """One axis as a ``doctor --json`` entry (3.4.0-F7).

    Built from the same :class:`AxisResult` :func:`render_axis` reads, so the
    two outputs cannot disagree. ``roster`` is ``null`` only for an axis whose
    producer raised; a skip appears under ``roster.skipped``, never as a
    finding.
    """
    roster = None
    if res.roster is not None:
        roster = {
            "ran": list(res.roster.ran),
            "skipped": [{"check": c, "reason": r} for c, r in res.roster.skipped],
            "passed": [{"check": c, "detail": d} for c, d in res.roster.passed],
        }
    return {
        "name": name,
        "label": label,
        "errors": error_count(res.findings),
        "findings": [
            {"severity": f.severity, "check_id": f.check_id, "message": f.message,
             "remediation": f.remediation, "fix_cmd": f.fix_cmd,
             "is_brick": f.is_brick, "subject": f.subject}
            for f in res.findings
        ],
        "roster": roster,
    }


def error_count(findings: Iterable[Finding]) -> int:
    """Count findings that should drive a non-zero exit (error severity or brick)."""
    return sum(1 for f in findings if f.is_error)


# ---------------------------------------------------------------------------
# Axes
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Axis:
    """A named diagnostic axis: a label for the section header, a clean-state
    message, and a zero-arg callable returning its findings. ``run`` may return
    a bare finding list or an :class:`AxisResult` carrying a roster."""
    name: str
    label: str
    run: Callable[[], "list[Finding] | AxisResult"]
    clean_msg: str = "no issues detected"


def run_axis(ax: Axis) -> AxisResult:
    """Run one axis, isolating failures so one broken probe can't abort the
    sweep. A raising axis yields a single WARN finding (and no roster) rather
    than propagating; a bare finding list becomes ``AxisResult(list, None)``.
    """
    try:
        out = ax.run()
    except Exception as e:  # noqa: BLE001 — a probe must never abort the sweep
        _log.debug(f"axis '{ax.name}' raised: {e}")
        return AxisResult([Finding(
            category=ax.name,
            severity=SEV_WARN,
            check_id=f"{ax.name}:probe_error",
            message=f"could not run the {ax.name} probe: {e}",
            remediation="re-run with -v for the traceback, or file a bug",
        )])
    if isinstance(out, AxisResult):
        return AxisResult(list(out.findings), out.roster)
    return AxisResult(list(out))


def run_axes(axes: Iterable[Axis]) -> dict[str, list[Finding]]:
    """Run each axis via :func:`run_axis`; return ``{axis_name: findings}``
    preserving iteration order (the roster is dropped — callers that render
    it use :func:`run_axis`)."""
    return {ax.name: run_axis(ax).findings for ax in axes}


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

_SEVERITY_COLOR = {
    SEV_ERROR: log.red,
    SEV_WARN: log.yellow,
    SEV_INFO: log.dim,
}


def _color_severity(severity: str) -> str:
    """Return the upper-cased severity token, colourized by its level."""
    token = severity.upper()
    paint = _SEVERITY_COLOR.get(normalize_severity(severity))
    return paint(token) if paint else token


def _emit_roster(logger: log.Logger, roster: Roster | None) -> None:
    """The roster block: ``info`` (``-vv``), or ``debug`` (``-vvv``) when the
    axis reports none. Narration, never ``ui``."""
    if roster is None:
        logger.debug("  roster: not reported by this axis")
        return
    if roster.ran:
        logger.info(f"  ran:     {', '.join(roster.ran)}")
    if roster.skipped:
        logger.info("  skipped: " + ", ".join(
            f"{cid} ({why})" for cid, why in roster.skipped))


def render_axis(
    logger: log.Logger,
    label: str,
    findings: list[Finding],
    *,
    clean_msg: str = "no issues detected",
    quiet: bool = False,
    grouped: bool = False,
    roster: Roster | None = None,
) -> int:
    """Render one axis section through ``logger`` and return its error count.

    Format matches the established doctor block:
        == <label> ==
          [SEV] check_id: message
              → remediation
          <clean_msg>                (no warning or error findings)
          skipped: <reason>          (in its place when no check ran)
          [OK] check_id: detail      (each :class:`Pass` the roster holds)
        <label>: N check(s) ran, S skipped; W warning(s), E error(s).
    The last line is the axis verdict (4.1.0-F1); it drops the check counts
    when the axis reports no roster. An ``info`` finding is a fact, not a
    problem, so it neither hides ``clean_msg`` nor counts toward the verdict.
    ``quiet`` prints only problem findings and their verdict: a clean axis
    shows its header alone. Returns the number of error-severity / brick
    findings for the exit-code reducer.
    When ``grouped=True``, findings are grouped by their ``subject`` field,
    ordered by worst severity, then alphabetically. ``roster`` (3.1.0-F1)
    names its checks at ``-vv`` after the verdict lines; ``None`` prints a
    not-reported line at ``-vvv``. That listing is narration about how the
    answer was produced, so ``info``/``debug`` per the logging rubric; the
    ``[OK]`` details and the verdict are the answer, so ``ui``.
    """
    logger.newline()
    logger.ui(f"== {label} ==")
    errors = sum(1 for f in findings if f.is_error)
    warnings = sum(1 for f in findings
                   if not f.is_error and normalize_severity(f.severity) == SEV_WARN)
    problems = errors + warnings
    if quiet and not problems:
        _emit_roster(logger, roster)
        return 0

    def _emit(f: Finding, indent: str) -> None:
        sev = _color_severity(f.severity)
        logger.ui(f"{indent}[{sev}] {f.check_id}: {f.message}")
        if f.remediation:
            logger.ui(f"{indent}    {log.green('→')} {f.remediation}")

    if grouped:
        groups: dict[str, list[Finding]] = {}
        for f in findings:
            groups.setdefault(f.subject, []).append(f)
        # Groups ordered by their worst finding, then by name for stability.
        for subject in sorted(
            groups,
            key=lambda s: (
                -max(severity_rank(f.severity) for f in groups[s]),
                s,
            ),
        ):
            if subject:
                logger.ui(f"  {log.bold(subject)}")
            for f in sorted(groups[subject],
                            key=lambda f: severity_rank(f.severity),
                            reverse=True):
                _emit(f, "    " if subject else "  ")
    else:
        # Most-severe first so the important lines lead each section.
        for f in sorted(findings, key=lambda f: severity_rank(f.severity),
                        reverse=True):
            _emit(f, "  ")

    if not problems:
        if roster is not None and roster.skipped and not roster.ran:
            # Nothing was checked, so the axis can't call itself clean.
            for reason in dict.fromkeys(r for _, r in roster.skipped):
                logger.ui(f"  skipped: {reason}")
        else:
            logger.ui(f"  {log.green(clean_msg)}")
    if roster is not None:
        for check_id, detail in roster.passed:
            logger.ui(f"  [{log.green('OK')}] {check_id}: {detail}")
    _emit_roster(logger, roster)
    counts = (f"{len(roster.ran)} check(s) ran, {len(roster.skipped)} skipped; "
              if roster is not None else "")
    logger.ui(f"{label}: {counts}{render.count(warnings, 'warning(s)', 'yellow')}, "
              f"{render.count(errors, 'error(s)', 'red')}.")
    return errors

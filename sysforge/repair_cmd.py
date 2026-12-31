# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""repair_cmd.py — ``sysforge repair [PKG...]`` (4.2.0-F3).

Rebuilds the packages an upgrade broke, whichever tool installed them, and
nothing else: an ordinary update of a working package is ``update``'s job. With
no package it scans everything sysforge can rebuild. ``repair_core`` does the
work.
"""
from __future__ import annotations

from sysforge import log, repair_core
from sysforge.primitives import build_lock, journal, prepared_repairs, prompt, repair_queue
from sysforge.primitives.build_state import BuildState
from sysforge.primitives.config import load_config
from sysforge.primitives.paths import resolve_state_dir
from sysforge.primitives.sleep_inhibit import WHAT_SLEEP
from sysforge.verbs.base import ExecResult, PreCheckResult, Verb

_log = log.get_logger("REPAIR")


def _plan_lines(repair_plan, state_dir) -> list[str]:
    """What the repair will do, with each rebuild's expected time and their
    total (4.2.0-F8)."""
    from sysforge.primitives import build_estimate
    rebuilds = [t for t in repair_plan.targets if t.pkgbase not in repair_plan.prepared]
    seconds = build_estimate.per_target_seconds([t.pkgnames for t in rebuilds],
                                                BuildState(state_dir))
    total = build_estimate.format_total(seconds, unknown_mark="?")
    took = {t.pkgbase: build_estimate.format_duration(s)
            for t, s in zip(rebuilds, seconds, strict=True)}
    names, times = (max(map(len, col), default=0) for col in (took, took.values()))
    lines = []
    for target in repair_plan.targets:
        base = target.pkgbase
        if base in repair_plan.prepared:
            lines.append(f"  install {base}, already built in the background")
            continue
        how = "with its profile" if target.adopt else "with the system's flags"
        lines.append(f"  rebuild {base:<{names}}  {took[base]:>{times}}  {how}" if total
                     else f"  rebuild {base} {how}")
    return lines + ([f"  {total}"] if total else [])


class RepairVerb(Verb):
    """Rebuild the broken packages, then check that they work."""

    name = "repair"
    inhibit = WHAT_SLEEP
    throttle_process = True
    wants_run_log = True
    requires_sentinel = True

    @classmethod
    def add_parser(cls, sub):
        p = sub.add_parser("repair",
            help="Rebuild installed AUR and source-built packages that need a missing "
                 "library or symbol.")
        p.add_argument("packages", nargs="*", metavar="PKG",
            help="Repair only these installed packages (default: every broken one).")
        p.add_argument("--yes", action="store_true", dest="yes",
            help="Repair without asking (needed without a terminal or with "
                 "--unattended). Changed sources are still reviewed.")
        p.add_argument("--dry-run", action="store_true", dest="dry_run",
            help="List what is broken and would be rebuilt; build nothing. Exits 1 "
                 "when something is broken.")
        p.add_argument("--prepare", action="store_true", dest="prepare",
            help="Build the repairs and install nothing; the next `sysforge repair` "
                 "installs them. Builds only the exact source you last accepted, and "
                 "never asks or uses sudo.")
        p.add_argument("--no-update", action="store_true", dest="no_update",
            help="Skip the source sync (fetch and fast-forward) and build each "
                 "PKGBUILD as checked out.")
        review = p.add_mutually_exclusive_group()
        review.add_argument("--review", action="store_true", dest="review",
            help="Review changed sources of every type, including trusted ones.")
        review.add_argument("--no-review", action="store_true", dest="no_review",
            help="Skip the PKGBUILD review.")
        p.add_argument("--state-dir", metavar="DIR", dest="state_dir",
            help="Override state directory.")
        p.add_argument("--log-dir", metavar="DIR", dest="log_dir",
            help="Write the logs to DIR.")
        p.set_defaults(verb_cls=cls)
        return p

    def journal_target(self, args) -> str | None:
        return journal.pkg_target(args.packages)

    def pre_check(self, args) -> PreCheckResult:
        from sysforge.ui import progress
        dry_run = args.dry_run
        if dry_run and args.prepare:
            return PreCheckResult(blocker="--prepare and --dry-run can't be combined",
                                  exit_code=2)
        if dry_run or args.prepare:
            self.requires_sentinel = False
        if args.prepare:
            self.inhibit = None  # nobody is waiting for it
        state_dir, _ = resolve_state_dir(args.state_dir, provision=not (dry_run or args.prepare))
        progress.phase("looking for broken packages")
        queued = repair_queue.pending(state_dir)
        broken = repair_core.find_broken(args.packages or None)
        progress.phase(None)
        if not dry_run:
            # Queued and working now, or gone: nothing left to do for it.
            checked = set(args.packages) or set(queued)
            repair_queue.settle(state_dir, checked, broken)
        if not broken:
            from sysforge.primitives import pacman
            missing = sorted(set(args.packages) - pacman.get_all_installed_packages().keys())
            if missing:
                return PreCheckResult(blocker=f"not installed: {', '.join(missing)}")
            what = ", ".join(args.packages) or "No package sysforge can rebuild"
            _log.ui(f"{what}: nothing missing." if args.packages
                    else f"{what} is broken.")
            return PreCheckResult(skip_reason="nothing to repair")
        _log.ui(f"{len(broken)} broken package(s):")
        for name, why in sorted(broken.items()):
            _log.ui(f"  {log.red(name)}: {why}")
        if not (dry_run or args.prepare or args.yes) and not prompt.is_interactive():
            return PreCheckResult(
                blocker=f"not repairing ({prompt.no_prompt_reason()}); pass --yes",
                exit_code=2)
        return PreCheckResult(ctx={"broken": broken, "state_dir": state_dir})

    def execute(self, args, pre: PreCheckResult) -> ExecResult:
        if args.dry_run:
            return ExecResult(exit_code=1)
        config, state_dir = load_config(), pre.ctx["state_dir"]
        repair_plan = repair_core.plan(pre.ctx["broken"], state_dir=state_dir, config=config)
        if args.prepare:
            return self._prepare(repair_plan, config, state_dir, args)
        if repair_plan.targets:
            for line in _plan_lines(repair_plan, state_dir):
                _log.ui(line)
            built = len(repair_plan.prepared) == len(repair_plan.targets)
            if not args.yes and prompt.prompt_choice(
                    ":: Install? [Y/n] " if built else ":: Rebuild and install? [Y/n] ",
                    ("y", "yes", "n", "no"),
                    default="y", eof_default="n") not in ("y", "yes"):
                _log.ui("Nothing changed.")
                return ExecResult()
        result = repair_core.run_plan(repair_plan, config=config, state_dir=state_dir,
                                      args=args, sync_source=not args.no_update,
                                      show_estimate=False)
        return ExecResult(exit_code=repair_core.report(repair_plan, result))


    def _prepare(self, repair_plan, config, state_dir, args) -> ExecResult:
        lock = prepared_repairs.lock_path()
        if build_lock.is_held(lock):
            _log.ui("A repair is already being built in the background.")
            return ExecResult(exit_code=1)
        with build_lock.build_lock(lock, label="background", noun="repair"):
            results = repair_core.prepare(repair_plan, config=config, state_dir=state_dir,
                                          args=args)
        for base, prep in sorted(results.items()):
            _log.ui(f"  not prepared: {base}: {prep.why_not}" if prep.why_not
                    else f"  ready to install: {base}")
        return ExecResult(exit_code=1 if any(p.why_not for p in results.values()) else 0)

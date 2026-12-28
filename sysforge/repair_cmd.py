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
from sysforge.primitives import journal, prompt, repair_queue
from sysforge.primitives.config import load_config
from sysforge.primitives.paths import resolve_state_dir
from sysforge.primitives.sleep_inhibit import WHAT_SLEEP
from sysforge.verbs.base import ExecResult, PreCheckResult, Verb

_log = log.get_logger("REPAIR")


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
        if dry_run:
            self.requires_sentinel = False
        state_dir, _ = resolve_state_dir(args.state_dir, provision=not dry_run)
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
            _log.ui(f"  {name}: {why}")
        if not dry_run and not args.yes and not prompt.is_interactive():
            return PreCheckResult(
                blocker=f"not repairing ({prompt.no_prompt_reason()}); pass --yes",
                exit_code=2)
        return PreCheckResult(ctx={"broken": broken, "state_dir": state_dir})

    def execute(self, args, pre: PreCheckResult) -> ExecResult:
        if args.dry_run:
            return ExecResult(exit_code=1)
        config, state_dir = load_config(), pre.ctx["state_dir"]
        repair_plan = repair_core.plan(pre.ctx["broken"], state_dir=state_dir, config=config)
        if repair_plan.targets:
            for target in repair_plan.targets:
                how = "with its profile" if target.adopt else "with the system's flags"
                _log.ui(f"  rebuild {target.pkgbase} {how}")
            if not args.yes and prompt.prompt_choice(
                    ":: Rebuild and install? [Y/n] ", ("y", "yes", "n", "no"),
                    default="y", eof_default="n") not in ("y", "yes"):
                _log.ui("Nothing changed.")
                return ExecResult()
        result = repair_core.run_plan(repair_plan, config=config, state_dir=state_dir,
                                      args=args, sync_source=not args.no_update)
        return ExecResult(exit_code=repair_core.report(repair_plan, result))

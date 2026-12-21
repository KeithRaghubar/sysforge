# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""revert_cmd.py — the ``sysforge revert-to-stock`` verb.

Undo a source-built/optimized package back to the official repo version.
The revert action branches on whether the build earned the ``-sysforge``
rename (``profile.is_optimized_build_mode``) and, for renamed builds, on the
rename mode (``profile.rename_mode_for_build_mode``):

  * plain ``source_built`` (stock name)       → reinstall the repo package in
                                                 place (``reinstall``).
  * optimized, ``conflict`` rename (mesa/pgo) → reinstall the stock name of
                                                 every installed member of the
                                                 split set in ONE ``pacman -S``
                                                 (``replace``): each renamed
                                                 member declares
                                                 ``provides``/``conflicts`` for
                                                 its own stock name, so pacman
                                                 removes the ``-sysforge`` builds
                                                 and installs stock atomically —
                                                 a pre-remove would break reverse
                                                 deps. ``--ask=4`` confirms the
                                                 conflict removal ``--noconfirm``
                                                 would refuse (3.3.0-B6).
  * optimized, ``coexist`` rename (kernel FDO) → remove the renamed package,
                                                 then reinstall the stock
                                                 ``origin_pkgbase`` (``derename``);
                                                 the two genuinely coexist so a
                                                 removal is needed.

All paths then ``state forget`` the entry and run
``BuildState.reconcile_external_installs`` so ``update`` stops rebuilding it.
"""
from __future__ import annotations


from sysforge import log
from sysforge.pipeline.state import resolve_state_dir
from sysforge.primitives import journal, pacman, prompt  # noqa: F401 — pacman: tests patch it here
from sysforge.primitives.build_state import BuildState
from sysforge.primitives.stage_sentinel import Recovery
from sysforge.verbs.shared import (  # noqa: F401 — re-exported: callers and tests reach them here
    RevertPlan,
    _conflict_members,
    _is_split,
    _stock_name,
    apply_reverts,
    plan_revert,
)
from sysforge.verbs.base import ExecResult, PreCheckResult, Verb

_log = log.get_logger("REVERT")


def _installed_supersedes() -> dict[str, set[str]]:
    """pkgname → the names it is a drop-in for (``pacman.supersedes_names``
    over the local DB), inverted from :func:`pacman.get_installed_substitutes`."""
    out: dict[str, set[str]] = {}
    for stock, rows in pacman.get_installed_substitutes().items():
        for name, _ver in rows:
            out.setdefault(name, set()).add(stock)
    return out


def resolve_repo_stock(plans: list[RevertPlan], *, in_repo=None,
                       substitutes: dict[str, set[str]] | None = None
                       ) -> list[RevertPlan]:
    """Point each plain ``reinstall`` at the repo package it goes back to (4.1.0-B2).

    :func:`plan_revert` assumes a source-built package's stock is its own
    name. For an AUR build that is false: no sync repo carries
    ``vulkan-icd-loader-git``, so ``pacman -S`` of it is ``target not found``.
    Its stock is the one repo package it supersedes (``conflicts`` +
    ``provides``, :func:`pacman.supersedes_names`); a member with none is left
    installed, and a target whose members all have none becomes a skip.

    Also skips a target an earlier plan already reverts (``mesa`` covers
    ``vulkan-radeon``), so one split set is one ``pacman -S``. ``self-uninstall``
    does not call this: it keeps AUR builds rather than swap them.
    """
    seen: dict[str, bool] = {}

    def _carried(name: str) -> bool:
        if name not in seen:
            seen[name] = (in_repo(name) if in_repo is not None
                          else pacman.get_pacman_sync_version(name) is not None)
        return seen[name]

    covered: dict[str, str] = {}
    out: list[RevertPlan] = []
    for p in plans:
        if p.action == "skip":
            out.append(p)
            continue
        names = [n for n, _ in p.members] or [p.pkgname or p.target]
        left = [n for n in names if n not in covered]
        if not left:
            out.append(RevertPlan(p.target, "skip", None, None,
                                  f"reverted with {covered[names[0]]}"))
            continue
        if p.action == "reinstall":
            # A plan for one split member covers only that member, so the
            # pkgbase's plan after it still reverts the rest (4.1.0-B3).
            names = left
        covered.update({n: p.target for n in names})
        if p.action != "reinstall":
            out.append(p)
            continue
        members, kept = [], []
        for n in names:
            if _carried(n):
                members.append((n, n))
                continue
            if substitutes is None:
                substitutes = _installed_supersedes()
            stocks = sorted(s for s in substitutes.get(n, ()) if _carried(s))
            if len(stocks) == 1:
                members.append((n, stocks[0]))
            else:
                kept.append(n)
        if not members:
            out.append(RevertPlan(
                p.target, "skip", None, None,
                "no repo package to go back to (in no sync repo and supersedes "
                f"none); `sysforge uninstall {' '.join(kept)}` removes it"))
            continue
        parts = [f"repo {n}" if n == st else f"repo {st} (replaces {n})"
                 for n, st in members]
        reason = f"reinstall {', '.join(parts)}"
        if kept:
            reason += f"; {', '.join(kept)} left installed: no repo package"
        primary = members[0][0]
        out.append(RevertPlan(p.target, "reinstall", primary, members[0][1],
                              reason, members))
    return out


class RevertToStockVerb(Verb):
    """Undo a source-built/optimized package back to the repo version."""

    name = "revert-to-stock"
    wants_run_log = True
    requires_sentinel = True

    @classmethod
    def add_parser(cls, sub):
        p = sub.add_parser(
            "revert-to-stock",
            help="Undo a source-built/optimized package back to the repo version; "
                 "update will not re-adopt it until you `build` or `packages add` it.",
        )
        p.add_argument("packages", nargs="+", metavar="PKG",
            help="Package name(s) to revert (stock or -sysforge name).")
        p.add_argument("--yes", action="store_true", dest="yes",
            help="Skip the confirmation prompt.")
        p.add_argument("--state-dir", metavar="DIR", dest="state_dir",
            help="Override state directory.")
        p.add_argument("--dry-run", action="store_true", dest="dry_run",
            help="Show the planned revert without making changes.")
        p.set_defaults(verb_cls=cls)
        return p

    def journal_target(self, args) -> str | None:
        return journal.pkg_target(args.packages)

    def sentinel_recovery(self, args, pre: PreCheckResult) -> "Recovery | None":
        """Reinstall every stock package the revert was putting back: an
        interrupted or failed derename leaves the package removed (3.5.0-B93)."""
        del args
        stocks = sorted({st for p in pre.ctx.get("plans", []) if p.action != "skip"
                         for st in ([st for _, st in p.members] or [p.stock_pkg])
                         if st})
        return Recovery.pacman_sync(stocks) if stocks else None

    def pre_check(self, args) -> PreCheckResult:
        state_dir, _source = resolve_state_dir(getattr(args, "state_dir", None))
        bs = BuildState(state_dir)
        plans = resolve_repo_stock(plan_revert(bs, list(args.packages)))
        return PreCheckResult(ctx={"plans": plans, "state_dir": state_dir})

    def execute(self, args, pre: PreCheckResult) -> ExecResult:
        plans = pre.ctx["plans"]
        actionable = [p for p in plans if p.action != "skip"]
        for p in plans:
            if p.action == "skip":
                _log.ui(f"[revert] {p.target}: {p.reason}; nothing to do")
            else:
                _log.ui(f"[revert] {p.target}: {p.reason}")
        if not actionable:
            return ExecResult(exit_code=0)

        if getattr(args, "dry_run", False):
            _log.ui("[revert] dry-run: no changes made")
            return ExecResult(exit_code=0)

        if not getattr(args, "yes", False):
            if not prompt.is_interactive():
                _log.error(f"[revert] refusing ({prompt.no_prompt_reason()}); pass --yes")
                return ExecResult(exit_code=2)
            ans = prompt.prompt_choice(
                "Proceed with revert? [y/N] ", ["y", "n"],
                default="n", eof_default="n", retry_on_invalid=False, tag="revert")
            if ans != "y":
                _log.ui("[revert] aborted")
                return ExecResult(exit_code=2)

        return ExecResult(exit_code=apply_reverts(actionable, pre.ctx["state_dir"]))



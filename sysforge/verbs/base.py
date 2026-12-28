# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""
verbs/base.py — protocol and result types for the CLI verb framework.

Every top-level CLI verb is a :class:`Verb` subclass with three phases:

  1. ``pre_check(args) -> PreCheckResult`` — validate, load config, run
     preflights. No state mutation. Returns one of three terminal shapes:
       • proceed: ``skip_reason=None, blocker=None`` → run execute next.
       • skip:    ``skip_reason="…"``               → exit 0, log reason.
       • block:   ``blocker="…", exit_code=N``      → exit N, log message.

  2. ``execute(args, pre) -> ExecResult`` — do the work. May mutate state.
     ``ExecResult.exit_code`` propagates to the process; ``artifacts`` is
     a free-form dict for ``post_validate`` to read.

  3. ``post_validate(args, pre, result) -> None`` — verify post-conditions,
     write final state, raise :class:`RuntimeError` on failure. Default is
     a no-op (read-only verbs return ``ExecResult()`` and leave this).

Verbs that mutate the live system set ``requires_sentinel = True``; the
runner wraps ``execute + post_validate`` in
:func:`~sysforge.primitives.stage_sentinel.sentinel_scope` so a crash or
interrupt mid-mutation leaves a recovery sentinel for the next run.

Each verb also owns its argparse surface: :meth:`Verb.add_parser` registers the
command word and its flags, next to the code that reads ``args.<flag>``. A
namespace verb (``doctor``, ``state``, …) is a :class:`VerbGroup` over its leaf
verbs. ``verbs/registry.py`` lists them in order and assembles the parser
(3.2.0-F7).
"""
from __future__ import annotations

import argparse
from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from sysforge import log

if TYPE_CHECKING:
    from sysforge.primitives.stage_sentinel import Recovery


@dataclass
class PreCheckResult:
    """Outcome of a verb's :meth:`Verb.pre_check` phase.

    Exactly one of three terminal states:
      • Normal: ``skip_reason=None, blocker=None`` → proceed to execute.
      • Skip:   ``skip_reason="…"``                → success short-circuit (exit 0).
      • Block:  ``blocker="…", exit_code=N``       → failure short-circuit (exit N).

    ``ctx`` is a free-form dict that ``pre_check`` may populate for
    ``execute`` / ``post_validate`` to consume. The runner does not
    inspect its contents.
    """

    ctx: dict[str, Any] = field(default_factory=dict)
    skip_reason: str | None = None
    blocker: str | None = None
    exit_code: int = 1  # used only when ``blocker`` is set


@dataclass
class ExecResult:
    """Outcome of a verb's :meth:`Verb.execute` phase.

    ``exit_code`` becomes the process exit code (when ``post_validate``
    passes). ``artifacts`` is a free-form dict for ``post_validate`` to
    read; the runner does not inspect it.
    """

    exit_code: int = 0
    artifacts: dict[str, Any] = field(default_factory=dict)


class Verb(ABC):
    """A standardized CLI verb dispatched by :func:`sysforge.verbs.runner.run_verb`.

    Subclasses set:
      • ``name``               — short identifier (used for logger tag and
        sentinel stage name; defaults to the lowercase class name minus
        ``Verb`` if unset).
      • ``requires_sentinel``  — ``True`` for verbs that mutate the live
        system. When set, the runner wraps execute+post_validate in
        :func:`~sysforge.primitives.stage_sentinel.sentinel_scope`.
      • ``inhibit``            — the logind ``--what=`` a long-running verb
        blocks for the length of execute+post_validate
        (:func:`~sysforge.primitives.sleep_inhibit.hold`, 4.0.0-F1), or
        ``None`` (the default: a quick verb gains nothing from it).
      • ``throttle_process``   — ``True`` for a verb that builds: the runner
        puts the ``[build]`` throttle on the sysforge process before execute,
        so every child inherits it
        (:func:`~sysforge.primitives.build_throttle.apply_to_process`, 4.0.1-F1).

    and implement the three phase methods, plus :meth:`add_parser` for the
    argparse surface.
    """

    name: str = ""
    requires_sentinel: bool = False
    #: The logind inhibitor a long-running verb holds while it executes
    #: (``sleep_inhibit.WHAT_SLEEP`` / ``WHAT_IDLE``), or None. Opt-in, not
    #: tied to ``requires_sentinel``: a quick ``state`` edit gains nothing.
    inhibit: str | None = None
    #: Run under the ``[build]`` nice/ionice/cpu_quota as a whole process, so
    #: every child inherits them (4.0.1-F1). Build verbs only: ``bench`` stays
    #: off, since a ceiling would sit inside the absolute times it reports.
    throttle_process: bool = False
    #: Opt in to a consolidated run log at ``sysforge-<name>.log`` (opened and
    #: closed by ``verbs.runner._consolidated_log``: purged before ``execute``,
    #: kept ``persist=True`` after, skipped on dry-run). Substantial verbs set
    #: this True; pure printers / read-only reports leave it False. Verbs that
    #: need a non-derived basename override ``run_log_name`` instead.
    wants_run_log: bool = False

    @classmethod
    def run_log_name(cls) -> str | None:
        """The ``<name>`` in the ``sysforge-<name>.log`` this verb leaves, or None.

        One declaration for the writer and for ``sysforge log --verb``
        (3.5.0-F13), so a verb that starts logging is pageable with no second
        edit. Defaults to ``name`` for a ``wants_run_log`` verb. A verb that
        opens its own log (``update``, the standalone ``run`` stages) overrides
        this without setting ``wants_run_log``, so the runner leaves it alone.
        """
        return cls.name if cls.wants_run_log else None

    @classmethod
    def add_parser(cls, sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
        """Register this verb's subparser on ``sub`` and return it.

        Adds the command word, its arguments and ``set_defaults(verb_cls=cls)``,
        which is how ``cli._dispatch`` finds the verb. Called once per parser
        build by ``verbs.registry.build_parser``.
        """
        raise NotImplementedError(f"{cls.__name__} does not define add_parser")

    def uses_initial_setup(self, args) -> bool:
        """Whether this run uses what ``run reconfigure`` and ``run hardware``
        set up, so the first-install notice may offer them (4.2.0-B6). True for
        the commands that build with profiles; a check or a repair works
        without them (§Philosophy "Levels of use")."""
        del args
        return False

    @abstractmethod
    def pre_check(self, args) -> PreCheckResult:
        """Validate args, load config, run preflights. No state mutation."""

    @abstractmethod
    def execute(self, args, pre: PreCheckResult) -> ExecResult:
        """Do the verb's work. May mutate state."""

    def post_validate(
        self,
        args,
        pre: PreCheckResult,
        result: ExecResult,
    ) -> None:
        """Verify post-conditions; raise :class:`RuntimeError` on failure.

        Default: no-op. Read-only verbs leave this alone; verbs that
        record state typically write here so a failed write surfaces as
        a verb failure (sentinel stays in place).
        """
        del args, pre, result
        return None

    def unified_log_basename(self, args) -> str | None:
        """Basename of the consolidated run log this verb wants, or ``None``.

        When a verb returns a basename (e.g. ``"sysforge-build.log"``), the
        runner opens it — under ``--log-dir`` else the resolved state dir —
        purged before ``execute`` and closes it *kept* (``persist=True``)
        afterwards, so a multi-package run leaves one consolidated log
        alongside the scattered per-package logs (parallel to
        ``sysforge-update.log``). Success is taken from
        ``ExecResult.artifacts['log_success']`` when present, else from a
        clean (exception-free, exit-0) return. Dry runs never write.

        Default ``None`` = no consolidated log. ``update`` and the full
        pipeline return ``None`` here because they own richer log lifecycles
        (their own purge/persist/success policy) and call
        :func:`~sysforge.log.open_unified_log` directly.
        Setting ``wants_run_log = True`` derives the basename from
        :meth:`run_log_name`.
        """
        del args
        name = self.run_log_name()
        return log.verb_log_name(name) if name and self.wants_run_log else None

    def journal_target(self, args) -> str | None:
        """The ``SYSFORGE_TARGET`` value for this verb's journald record, or ``None``.

        Default: no target (the verb name alone is the record). Verbs with a
        meaningful subject (e.g. ``build`` → package names) override this.
        Only consulted for ``requires_sentinel`` verbs. See ``primitives/journal.py``.
        """
        del args
        return None

    def sentinel_metadata(self, args, pre: PreCheckResult) -> dict[str, Any]:
        """Extra fields persisted in the sentinel file.

        Override to record context that surfaces in the recovery prompt
        (e.g. ``compiler="llvm"``, ``pgo=True``). Default is empty.
        """
        del args, pre
        return {}

    def sentinel_recovery(self, args, pre: PreCheckResult) -> "Recovery | None":
        """Recovery stored in the sentinel for the operator.

        Surfaces in the CLI-entry recovery prompt and the
        ``CleanExitRequested`` → ``RuntimeError`` message. Override when
        a single canonical recovery (e.g.
        ``Recovery.pacman_sync(["llvm", "llvm-libs"])``) restores consistency
        after an interrupt. A kind plus arguments, never a command line
        (3.5.0-B43).
        """
        del args, pre
        return None


@dataclass(frozen=True)
class VerbGroup:
    """A namespace verb (``sysforge state …``) over a fixed set of leaf verbs.

    ``build`` adds the parent parser, then one subparser per ``members`` entry
    in order. The parent takes no options of its own: argparse lets a
    subparser's defaults overwrite a value parsed on the parent, so a parent
    flag is silently dropped once a subcommand is named (3.5.0-F15). A bare run
    of a defaulted namespace gets its leaf's flag values through ``defaults``.
    ``defaults`` is applied *after* the subparsers action exists. argparse gives
    that action its own ``default=None`` for ``dest``, which beats an earlier
    ``set_defaults`` for the same key, so this order is the only one in which a
    default subcommand name such as ``state_cmd="list"`` takes effect.
    ``default`` is the verb a bare ``sysforge <name>`` runs; ``None`` makes the
    subcommand required.
    """

    name: str
    help: str
    dest: str
    members: tuple[type[Verb], ...]
    default: type[Verb] | None = None
    defaults: Mapping[str, Any] = field(default_factory=dict)
    metavar: str | None = None

    def build(self, sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
        p = sub.add_parser(self.name, help=self.help)
        group_sub = p.add_subparsers(dest=self.dest, metavar=self.metavar)
        group_sub.required = self.default is None
        if self.default is not None:
            p.set_defaults(verb_cls=self.default, **self.defaults)
        for verb_cls in self.members:
            verb_cls.add_parser(group_sub)
        return p

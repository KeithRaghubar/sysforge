# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""
verbs/registry.py — the ordered verb registry and the top-level parser.

Each verb owns its argparse surface (:meth:`Verb.add_parser`), and each
namespace is a :class:`VerbGroup` declared beside its verbs. This module only
lists them in order and adds what belongs to no single verb: the global flags
and the tiered ``sysforge --help`` layout (3.2.0-F7). ``cli._build_parser`` is a
re-export of :func:`build_parser`.

Verb modules must not import this module at load time: it imports all of them.
``help_cmd`` imports it inside ``execute``.
"""
from __future__ import annotations

import argparse
from typing import NoReturn

from sysforge.bench_cmd import BENCH_GROUP
from sysforge.build_cmd import BuildVerb
from sysforge.completions_cmd import CompletionsVerb
from sysforge.config_cmd import CONFIG_GROUP
from sysforge.doctor import DOCTOR_GROUP
from sysforge.env_cmd import EnvVerb
from sysforge.extras_cmd import ExtrasVerb
from sysforge.fetch import FetchVerb
from sysforge.graphics_cmd import GRAPHICS_GROUP
from sysforge.help_cmd import HelpVerb
from sysforge.log_cmd import LogVerb
from sysforge.packages_cmd import PACKAGES_GROUP
from sysforge.repair_cmd import RepairVerb
from sysforge.resolve import ResolveVerb
from sysforge.revert_cmd import RevertToStockVerb
from sysforge.run_cmd import RUN_GROUP
from sysforge.search_cmd import SearchVerb
from sysforge.self_uninstall_cmd import SelfUninstallVerb
from sysforge.setup_cmd import SetupVerb
from sysforge.state_cmd import STATE_GROUP
from sysforge.uninstall_cmd import UninstallVerb
from sysforge.update import UpdateVerb
from sysforge.verbs.artifact import ARTIFACT_GROUP
from sysforge.verbs.base import Verb, VerbGroup

#: Every top-level command, in registration order. This order is what argparse
#: prints in an "invalid choice" error; the ``--help`` listing uses
#: ``_COMMAND_TIERS`` instead. ``completions`` (used by the shell completion
#: scripts, not user-facing) is last and in no tier.
COMMANDS: tuple[type[Verb] | VerbGroup, ...] = (
    ARTIFACT_GROUP,
    BuildVerb,
    FetchVerb,
    UpdateVerb,
    RepairVerb,
    ResolveVerb,
    DOCTOR_GROUP,
    PACKAGES_GROUP,
    STATE_GROUP,
    GRAPHICS_GROUP,
    ExtrasVerb,
    BENCH_GROUP,
    RevertToStockVerb,
    RUN_GROUP,
    SearchVerb,
    SetupVerb,
    UninstallVerb,
    SelfUninstallVerb,
    EnvVerb,
    HelpVerb,
    LogVerb,
    CONFIG_GROUP,
    CompletionsVerb,
)



def verb_log_names() -> list[str]:
    """Every ``<name>`` a verb writes ``sysforge-<name>.log`` under, sorted:
    the choices of ``sysforge log --verb`` (3.5.0-F13)."""
    verbs = [v for e in COMMANDS
             for v in (e.members if isinstance(e, VerbGroup) else (e,))]
    return sorted({n for v in verbs if (n := v.run_log_name())})

# Top-level COMMAND help tiers (2.5.0-F1). Presentation-only grouping so a new
# user can tell routine verbs from ad-hoc introspection instead of reading one
# flat, registration-ordered block. This tuple is the single source of truth:
# `_TieredHelpFormatter` renders `sysforge --help` from it, and
# tools/gen_options.py orders the man-page COMMANDS sections by
# `tiered_command_order()` — keep every user-facing verb in exactly one tier
# (a `check_completions`-style parity test guards against drift). The internal
# `completions` verb is deliberately absent (it carries no help text and never
# appears in the listing).
_COMMAND_TIERS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Everyday", ("build", "update", "repair", "fetch", "search", "help")),
    ("Inspect", ("doctor", "resolve", "env", "log", "state", "graphics", "extras", "bench",
                 "artifact")),
    ("Maintain",
     ("setup", "config", "packages", "run", "revert-to-stock", "uninstall",
      "self-uninstall")),
)


def tiered_command_order() -> list[str]:
    """Flat top-level COMMAND order matching the ``sysforge --help`` tiers
    (2.5.0-F1). Consumed by tools/gen_options.py to keep the man-page COMMANDS
    section in lockstep with the help grouping."""
    return [name for _label, names in _COMMAND_TIERS for name in names]


class _TieredHelpFormatter(argparse.HelpFormatter):
    """Render the top-level COMMAND list grouped into usage tiers (2.5.0-F1)
    rather than one flat block.

    argparse collapses every subparser into a single ``_SubParsersAction``
    pseudo-group, so there is no per-command category hook — we intercept that
    one action here and re-emit its choices under ``_COMMAND_TIERS`` headers.
    Every other action (options, the ``COMMAND`` metavar line, per-verb help)
    formats exactly as the base class would; sub-verb help (``sysforge build
    --help``) is untouched because those parsers use the default formatter."""

    def _format_action(self, action):
        if not isinstance(action, argparse._SubParsersAction):
            return super()._format_action(action)

        subactions = {sa.dest: sa for sa in action._get_subactions()}
        # Bare ``COMMAND`` metavar line (matches argparse's no-help header).
        parts = ["%*s%s\n" % (self._current_indent, "",
                              self._format_action_invocation(action))]
        self._indent()  # tier labels one level under COMMAND
        for label, names in _COMMAND_TIERS:
            parts.append("\n%*s%s:\n" % (self._current_indent, "", label))
            self._indent()  # commands one level under the tier label
            for name in names:
                sa = subactions.get(name)
                if sa is not None:
                    parts.append(super()._format_action(sa))
            self._dedent()
        self._dedent()
        return self._join_parts(parts)


class _TopLevelParser(argparse.ArgumentParser):
    """The ``sysforge`` parser, whose errors point at the help instead of
    listing every global flag (4.2.0-F16).

    Plain text: parsing fails before the colour setting is known.
    """

    def error(self, message: str) -> NoReturn:
        if message.endswith("arguments are required: COMMAND"):
            message = "no command given"
        self.exit(2, f"usage: {self.prog} [OPTIONS] COMMAND ...\n"
                     f"{self.prog}: error: {message}\n"
                     f"Try `{self.prog} help` for the list of commands, or "
                     f"`{self.prog} help COMMAND` for one of them.\n")


def build_parser() -> argparse.ArgumentParser:
    """Return the top-level ArgumentParser: the global flags, then one subparser
    per ``COMMANDS`` entry. Called by ``cli.main`` (as ``cli._build_parser``),
    ``help_cmd``, tools/gen_options.py (man-page COMMANDS generation) and
    tools/check_shipped.py (completions parity)."""
    from sysforge import __version__
    parser = _TopLevelParser(
        prog="sysforge",
        # Kept equal to pyproject.toml's description (tests/test_run_cmd.py).
        description=("Package health checker and AUR helper that finds and "
                     "repairs what library updates break"),
        formatter_class=_TieredHelpFormatter,
    )
    parser.add_argument(
        "-V", "--version",
        action="version",
        version=f"sysforge {__version__}",
    )
    parser.add_argument(
        "-v", "--verbose",
        action="count",
        default=0,
        help=(
            "Verbosity level. Default: errors only. "
            "-v adds warnings. -vv adds informational messages. "
            "-vvv adds debug output."
        ),
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        dest="quiet_global",
        help=(
            "Suppress all non-error output (verbosity 0), overriding -v and the "
            "[log] verbosity config default. File logs are unaffected."
        ),
    )
    parser.add_argument(
        "--py-profile",
        action="store_true",
        dest="py_profile",
        help=(
            "Run the verb under cProfile and print the top functions "
            "(by cumulative time) to stderr at exit."
        ),
    )
    parser.add_argument(
        "--py-profile-out",
        metavar="FILE",
        dest="py_profile_out",
        help=(
            "Write raw cProfile stats to FILE for later analysis "
            "(pstats/snakeviz). Implies --py-profile."
        ),
    )
    parser.add_argument(
        "--timings",
        action="store_true",
        help="Print a wall-clock phase timing report after build/update runs.",
    )
    parser.add_argument(
        "--no-throttle",
        action="store_true",
        dest="no_throttle",
        help=(
            "Ignore the configured build throttle (nice/ionice/cpu_quota/jobs) "
            "for this run, and build at normal, unthrottled priority."
        ),
    )
    parser.add_argument(
        "--inhibit-sleep",
        action=argparse.BooleanOptionalAction,
        default=None,
        dest="inhibit_sleep",
        help=(
            "Hold (or, with --no-inhibit-sleep, do not hold) a logind sleep "
            "inhibitor for this run. build, update, bench and the build stages "
            "of run block idle-suspend while they work; overrides [build] "
            "inhibit_sleep."
        ),
    )
    parser.add_argument(
        "--turbo",
        action="store_true",
        dest="turbo",
        help=(
            "Run the build at *higher* than default priority (negative niceness, "
            "best-effort IO, no CPU/job cap). Stronger than --no-throttle; "
            "lowering niceness may need privilege (best-effort: degrades quietly)."
        ),
    )
    parser.add_argument(
        "--color",
        choices=["auto", "always", "never"],
        default=None,
        help=(
            "Colorize output. 'auto' (default) colours when writing to a "
            "terminal and honours NO_COLOR/FORCE_COLOR; 'always' forces colour "
            "on (e.g. when piping into a pager); 'never' disables it. Overrides "
            "the [ui] color config key."
        ),
    )
    parser.add_argument(
        "--unattended",
        action=argparse.BooleanOptionalAction,
        default=None,
        help=(
            "Never prompt, even at a terminal: every question takes the answer "
            "it gets when there is no terminal (a safe default, or a refusal "
            "that names the flag to pass). Overrides SYSFORGE_UNATTENDED and "
            "the [ui] unattended config key; --no-unattended prompts again "
            "for this run when either turns it on."
        ),
    )
    parser.add_argument(
        "--frozen",
        action="store_true",
        dest="frozen",
        help=(
            "Source freeze: refuse all new source downloads (AUR clones, git "
            "fetches, VCS version probes) for this run. Existing checkouts "
            "still build. Overrides [security] freeze_sources = false."
        ),
    )
    parser.add_argument(
        "--no-frozen",
        action="store_true",
        dest="no_frozen",
        help=(
            "Lift the source freeze for this run, overriding "
            "[security] freeze_sources = true. Wins over --frozen."
        ),
    )
    parser.add_argument(
        "--thaw",
        action="append",
        metavar="PKG[,PKG...]",
        default=None,
        help=(
            "Exempt the named pkgbases from the source freeze; everything else "
            "stays frozen. Repeatable, and accepts a comma-separated list. "
            "Run-scoped only: there is no persistent trust list."
        ),
    )
    # A subcommand's own usage line is short and says what it takes, so those
    # parsers keep argparse's error.
    sub = parser.add_subparsers(dest="command", metavar="COMMAND",
                                parser_class=argparse.ArgumentParser)
    sub.required = True
    for entry in COMMANDS:
        if isinstance(entry, VerbGroup):
            entry.build(sub)
        else:
            entry.add_parser(sub)
    return parser

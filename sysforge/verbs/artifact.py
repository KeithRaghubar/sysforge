# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""
artifact.py — CLI verbs over the user-owned artifact inventory.

Thin shells: all logic lives in ``primitives/artifacts.py``. Read-only verbs
carry no sentinel; the mutating ones (deploy/remove) set
``requires_sentinel = True`` and supply a ``journal_target``.
"""
from __future__ import annotations

from pathlib import Path

from sysforge import log
from sysforge.primitives import artifacts, editor, prompt, render
from sysforge.verbs.base import ExecResult, PreCheckResult, Verb, VerbGroup

_log = log.get_logger("ARTIFACT")


# What to do about each status that needs something, in the order it matters.
_NEXT_STEP = (
    (artifacts.STATUS_LOST, "the managed copy is gone; "
     "`sysforge artifact deploy NAME --adopt-live` makes one from the live file"),
    (artifacts.STATUS_CONFLICT, "both copies changed; see `sysforge artifact diff NAME`, "
     "then `deploy NAME --force` (keep the managed copy) or `--adopt-live` (keep the live file)"),
    (artifacts.STATUS_DRIFTED, "the live file changed; see `sysforge artifact diff NAME`, "
     "then `deploy NAME --adopt-live` (keep the change) or `--force` (undo it)"),
    (artifacts.STATUS_MISSING, "the live file was deleted; "
     "`sysforge artifact deploy NAME` puts it back"),
    (artifacts.STATUS_PENDING, "the managed copy has an edit that isn't live; "
     "`sysforge artifact deploy NAME` writes it"),
    (artifacts.STATUS_REMOVED, "you removed it; "
     "`sysforge artifact deploy NAME` puts it back"),
    (artifacts.STATUS_SAVED, "a copy kept from an earlier installation, not on this system; "
     "`sysforge artifact deploy NAME` puts it back, and `deploy --all` asks about them all"),
)


class ArtifactListVerb(Verb):
    """List managed artifacts, plus (with --unmanaged) discovery candidates."""

    name = "artifact-list"
    requires_sentinel = False

    @classmethod
    def add_parser(cls, sub):
        p = sub.add_parser("list", help="List managed artifacts.")
        p.add_argument(
            "--unmanaged",
            action="store_true",
            help="Also show discovered candidates not yet adopted.",
        )
        p.set_defaults(verb_cls=cls)
        return p

    def pre_check(self, args) -> PreCheckResult:
        del args
        return PreCheckResult()

    def execute(self, args, pre: PreCheckResult) -> ExecResult:
        del pre
        registry = artifacts.ArtifactRegistry(
            state_dir=getattr(args, "state_dir", None)
        )
        registry.ensure_record()
        try:
            rows = artifacts.unified_rows(registry)
        except artifacts.ArtifactError as exc:
            # Includes ArtifactRegistryError (corrupt/unreadable registry):
            # surface the repair guidance, not a traceback.
            _log.error(str(exc))
            return ExecResult(exit_code=1)
        if not rows:
            _log.ui("No managed artifacts.")
        else:
            width = max(4, *(len(row["name"]) for row in rows))
            _log.ui(log.bold(
                f"{'STATUS':<9} {'OWNER':<9} {'CLASS':<13} {'NAME':<{width}} PATH"))
            for row in rows:
                _log.ui(
                    f"{render.status(row['status'], 9)} {row['owner']:<9} "
                    f"{row['cls']:<13} {row['name']:<{width}} {log.dim(str(row['dest']))}"
                )
            mine = {row["status"] for row in rows
                    if row["owner"] != artifacts.OWNER_SYSFORGE}
            hints = [(st, text) for st, text in _NEXT_STEP if st in mine]
            if hints:
                _log.ui("")
            for st, text in hints:
                _log.ui(f"{render.status(st)}: {text}")

        # The rows show where each managed file lives; this is where a new one
        # is looked for, managed files in it or not.
        _log.ui("")
        _log.ui("Scanned for files to adopt ([artifacts] roots in sysforge.toml):")
        for root, cls in artifacts.roots_from_config():
            _log.ui(f"  {cls:<13} {Path(root).expanduser()}")

        on_path = artifacts.script_root_on_path()
        if on_path is False:
            root = artifacts.default_script_root()
            _log.warn(
                f"{root} is not on PATH: scripts deployed there will not be "
                f"runnable by name. Add it to PATH in your shell profile."
            )

        if getattr(args, "unmanaged", False):
            # Shared own/managed filter with `artifact review` — ignore=None so
            # declined candidates still appear here (visibility, not curation).
            cands = artifacts.iter_offerable(registry)
            _log.ui("")
            if not cands:
                _log.ui("No unmanaged candidates found.")
            else:
                _log.ui(f"Unmanaged candidates ({len(cands)}):")
                for c in cands:
                    suffix = "  [ownership unknown]" if (
                        c.owner == artifacts.OWNER_UNKNOWN
                    ) else ""
                    _log.ui(f"  {c.cls:<13} {c.path}{suffix}")
        return ExecResult(exit_code=0)


class ArtifactReviewVerb(Verb):
    """Interactively offer discovered user-owned artifacts for adoption.

    Read-only w.r.t. the live system: adoption is copy-only (no sentinel).
    Off-TTY it lists candidates and the adopt hint instead of prompting.

    ``--all`` (2.6.1-F28) bulk-adopts the same ``iter_offerable`` result the
    interactive loop walks. Reusing that one composition point is the point:
    the exclusion rules (package-owned, sysforge-owned, already-managed,
    declined-and-unchanged) stay in a single home and cannot drift between the
    interactive and bulk paths.
    """

    name = "artifact-review"
    requires_sentinel = False

    @classmethod
    def add_parser(cls, sub):
        p = sub.add_parser(
            "review", help="Interactively offer discovered candidates for adoption.")
        p.add_argument(
            "--all", action="store_true",
            help="Adopt every offerable candidate without prompting.",
        )
        p.add_argument(
            "--include-unknown", dest="include_unknown", action="store_true",
            help="With --all, also adopt candidates of unknown ownership.",
        )
        p.set_defaults(verb_cls=cls)
        return p

    def pre_check(self, args) -> PreCheckResult:
        del args
        return PreCheckResult()

    def execute(self, args, pre: PreCheckResult) -> ExecResult:
        del pre
        state_dir = getattr(args, "state_dir", None)
        registry = artifacts.ArtifactRegistry(state_dir=state_dir)
        ignore = artifacts.IgnoreList(state_dir=state_dir)
        try:
            cands = artifacts.iter_offerable(registry, ignore)
        except artifacts.ArtifactError as exc:
            # Corrupt registry or ignore-list: surface repair guidance.
            _log.error(str(exc))
            return ExecResult(exit_code=1)

        if not cands:
            _log.ui("No candidates to review.")
            return ExecResult(exit_code=0)

        if getattr(args, "all", False):
            return self._adopt_all(
                registry, cands,
                include_unknown=getattr(args, "include_unknown", False),
            )

        if not prompt.is_interactive():
            _log.ui(f"Reviewable candidates ({len(cands)}):")
            for c in cands:
                suffix = "  [ownership unknown]" if (
                    c.owner == artifacts.OWNER_UNKNOWN
                ) else ""
                _log.ui(f"  {c.cls:<13} {c.path}{suffix}")
            _log.ui("")
            _log.ui("Not a terminal; adopt one with "
                    "`sysforge artifact adopt <path>`.")
            return ExecResult(exit_code=0)

        for c in cands:
            suffix = "  [ownership unknown]" if (
                c.owner == artifacts.OWNER_UNKNOWN
            ) else ""
            choice = prompt.prompt_choice(
                f"{c.cls} {c.path}{suffix}  [a]dopt / [s]kip / [i]gnore / [q]uit? ",
                ("a", "s", "i", "q"),
                default="s",
                eof_default="q",
                tag="ARTIFACT",
            )
            if choice == "q":
                break
            if choice == "a":
                try:
                    art = artifacts.adopt(registry, c.path, cls=c.cls)
                except artifacts.ArtifactError as exc:
                    _log.error(str(exc))
                    continue
                _log.ui(f"Adopted {art.name} ({art.cls})")
            elif choice == "i":
                h = artifacts.hash_file(c.path)
                if h is None:
                    _log.warn(f"{c.path} is no longer readable; nothing to ignore")
                    continue
                entries = ignore.load()
                entries[c.path] = h
                ignore.save(entries)
                _log.ui(f"Ignoring {c.path} until its content changes")
            # skip: nothing — re-offered next run.
        return ExecResult(exit_code=0)

    def _adopt_all(self, registry, cands, *, include_unknown: bool) -> ExecResult:
        """Bulk-adopt every offerable candidate (2.6.1-F28).

        ``OWNER_UNKNOWN`` candidates are skipped unless ``include_unknown``:
        ``owner == unknown`` means ``pacman.owners_of`` returned no verdict for
        that path, so the file may in fact be package-owned. The interactive
        path can surface ``[ownership unknown]`` and let a human decide; a blind
        bulk adopt is exactly where that mislabel does damage.

        Needs no prompt, so it also replaces the off-TTY list-and-hint branch.
        A per-candidate failure logs and continues, mirroring the interactive
        loop — one unreadable file must not abandon the rest of the batch.
        """
        adopted = 0
        skipped_unknown = 0
        failed = 0
        for c in cands:
            if c.owner == artifacts.OWNER_UNKNOWN and not include_unknown:
                skipped_unknown += 1
                continue
            try:
                art = artifacts.adopt(registry, c.path, cls=c.cls)
            except artifacts.ArtifactError as exc:
                _log.error(str(exc))
                failed += 1
                continue
            adopted += 1
            _log.ui(f"Adopted {art.name} ({art.cls})")
        _log.ui("")
        _log.ui(f"Adopted {adopted} artifact(s).")
        if skipped_unknown:
            _log.ui(
                f"Skipped {skipped_unknown} candidate(s) with unknown ownership: "
                "re-run with --include-unknown to adopt them."
            )
        if failed:
            _log.ui(f"{failed} candidate(s) could not be adopted; see errors above.")
        return ExecResult(exit_code=1 if failed else 0)


class ArtifactAdoptVerb(Verb):
    """Copy a live artifact into the managed set. Touches no live system file."""

    name = "artifact-adopt"
    requires_sentinel = False

    @classmethod
    def add_parser(cls, sub):
        p = sub.add_parser("adopt", help="Bring a live artifact under management.")
        p.add_argument("path", metavar="PATH", help="Path to the artifact to adopt.")
        p.add_argument(
            "--class", dest="cls", choices=list(artifacts.ARTIFACT_CLASSES),
            default=None, help="Artifact class (inferred from the scan root if omitted).",
        )
        p.set_defaults(verb_cls=cls)
        return p

    def pre_check(self, args) -> PreCheckResult:
        del args
        return PreCheckResult()

    def execute(self, args, pre: PreCheckResult) -> ExecResult:
        del pre
        registry = artifacts.ArtifactRegistry(
            state_dir=getattr(args, "state_dir", None)
        )
        try:
            art = artifacts.adopt(registry, args.path, cls=args.cls)
        except artifacts.ArtifactError as exc:
            _log.error(str(exc))
            return ExecResult(exit_code=1)
        _log.ui(f"Adopted {art.name} ({art.cls}) from {art.dest}")
        return ExecResult(exit_code=0)


class ArtifactUnadoptVerb(Verb):
    """Drop an artifact from the managed set. Touches no live system file."""

    name = "artifact-unadopt"
    requires_sentinel = False

    @classmethod
    def add_parser(cls, sub):
        p = sub.add_parser(
            "unadopt", help="Stop managing an artifact, leaving the live file in place.")
        p.add_argument("name", metavar="NAME", help="Registry name of the artifact.")
        p.add_argument("--force", action="store_true",
            help="Discard a managed copy that differs from the live file.")
        p.set_defaults(verb_cls=cls)
        return p

    def pre_check(self, args) -> PreCheckResult:
        del args
        return PreCheckResult()

    def execute(self, args, pre: PreCheckResult) -> ExecResult:
        del pre
        state_dir = getattr(args, "state_dir", None)
        try:
            art = artifacts.unadopt(
                artifacts.ArtifactRegistry(state_dir=state_dir),
                artifacts.IgnoreList(state_dir=state_dir),
                args.name, force=args.force,
            )
        except artifacts.ArtifactError as exc:
            _log.error(str(exc))
            return ExecResult(exit_code=1)
        _log.ui(f"{art.name} is no longer managed; {art.dest} is unchanged. "
                "`sysforge artifact review` won't offer it again until it changes.")
        return ExecResult(exit_code=0)


class ArtifactDiffVerb(Verb):
    """Show how the live files differ from their managed copies. Read-only."""

    name = "artifact-diff"
    requires_sentinel = False

    @classmethod
    def add_parser(cls, sub):
        p = sub.add_parser(
            "diff", help="Show what deploying an artifact would change.")
        p.add_argument("name", nargs="?", metavar="NAME",
            help="Registry name of the artifact (default: every one that differs).")
        p.set_defaults(verb_cls=cls)
        return p

    def pre_check(self, args) -> PreCheckResult:
        del args
        return PreCheckResult()

    def execute(self, args, pre: PreCheckResult) -> ExecResult:
        del pre
        registry = artifacts.ArtifactRegistry(
            state_dir=getattr(args, "state_dir", None)
        )
        try:
            entries = registry.load()
        except artifacts.ArtifactError as exc:
            _log.error(str(exc))
            return ExecResult(exit_code=1)
        if args.name:
            names = [args.name]
        else:
            # One removed on purpose, or never deployed here, has no live file
            # to compare with.
            names = [n for n in sorted(entries) if artifacts.status_of(
                registry, entries[n]) not in (artifacts.STATUS_REMOVED,
                                              artifacts.STATUS_SAVED)]
        failed = shown = 0
        for name in names:
            try:
                lines = artifacts.diff(registry, name)
            except artifacts.ArtifactError as exc:
                _log.error(str(exc))
                failed += 1
                continue
            shown += bool(lines)
            for line in lines:
                _log.ui(render.diff_line(line))
        if not shown and not failed:
            _log.ui(f"{args.name}: the live file matches the managed copy." if args.name
                    else "Every live file matches its managed copy.")
        return ExecResult(exit_code=1 if failed else 0)


class ArtifactEditVerb(Verb):
    """Open the managed copy in an editor, then re-hash. Live file untouched."""

    name = "artifact-edit"
    requires_sentinel = False

    @classmethod
    def add_parser(cls, sub):
        p = sub.add_parser("edit", help="Edit the managed copy of an artifact.")
        p.add_argument("name", metavar="NAME", help="Registry name of the artifact.")
        p.set_defaults(verb_cls=cls)
        return p

    def pre_check(self, args) -> PreCheckResult:
        del args
        return PreCheckResult()

    def execute(self, args, pre: PreCheckResult) -> ExecResult:
        del pre
        registry = artifacts.ArtifactRegistry(
            state_dir=getattr(args, "state_dir", None)
        )
        try:
            entries = registry.load()
        except artifacts.ArtifactError as exc:
            _log.error(str(exc))
            return ExecResult(exit_code=1)
        if args.name not in entries:
            _log.error(f"{args.name} is not managed")
            return ExecResult(exit_code=1)
        if artifacts.status_of(registry, entries[args.name]) == artifacts.STATUS_LOST:
            # An editor would open an empty file under this name.
            _log.error(
                f"{args.name}: the managed copy is gone. If the live file is still there, "
                f"`sysforge artifact deploy {args.name} --adopt-live` makes a new one from it."
            )
            return ExecResult(exit_code=1)

        editor_bin, source = editor.resolve_editor()
        if not editor_bin:
            _log.error("no editor available (set $EDITOR or [ui].editor)")
            return ExecResult(exit_code=1)
        del source

        content_path = registry.content_path(args.name)
        rc = editor.run_tty_argv([editor_bin, str(content_path)])
        if rc != 0:
            _log.error(f"editor exited with status {rc}; not re-hashing")
            return ExecResult(exit_code=1)

        try:
            art = artifacts.rehash(registry, args.name)
        except artifacts.ArtifactError as exc:
            _log.error(str(exc))
            return ExecResult(exit_code=1)
        status = artifacts.status_of(registry, art)
        _log.ui(f"{art.name}: {status}")
        if status == artifacts.STATUS_PENDING:
            _log.ui(f"Run `sysforge artifact deploy {art.name}` to push the change.")
        return ExecResult(exit_code=0)


class ArtifactDeployVerb(Verb):
    """Push managed content to the live system. Mutating: sentinel-gated."""

    name = "artifact-deploy"
    requires_sentinel = True

    @classmethod
    def add_parser(cls, sub):
        p = sub.add_parser("deploy", help="Push managed content to the live system.")
        grp = p.add_mutually_exclusive_group(required=True)
        grp.add_argument("name", nargs="?", metavar="NAME", help="Registry name of the artifact.")
        grp.add_argument("--all", action="store_true", help="Deploy every managed artifact.")
        res = p.add_mutually_exclusive_group()
        res.add_argument("--force", action="store_true",
            help="Managed copy wins, discarding the live edit.")
        res.add_argument("--adopt-live", dest="adopt_live", action="store_true",
            help="Live file wins, updating the managed copy.")
        p.set_defaults(verb_cls=cls)
        return p

    @staticmethod
    def _confirm_saved(registry, entries) -> set[str]:
        """The saved artifacts `--all` must leave alone: every one, unless the
        user has seen where they go and agreed. They come from another
        installation, and units and hooks are written as root (4.2.0-F13)."""
        saved = [art for _, art in sorted(entries.items())
                 if artifacts.status_of(registry, art) == artifacts.STATUS_SAVED]
        if not saved:
            return set()
        _log.ui("Kept from an earlier installation, not on this system:")
        for art in saved:
            _log.ui(f"  {art.cls:<13} {art.dest}")
        if prompt.is_interactive():
            if prompt.prompt_choice(f"Put these {len(saved)} file(s) back? [y/N] ",
                                    ("y", "n"), default="n", eof_default="n",
                                    tag="ARTIFACT") == "y":
                return set()
            _log.ui("Left alone.")
        else:
            _log.ui("Skipped: this needs an answer at a terminal. "
                    "`sysforge artifact deploy NAME` puts one back.")
        return {art.name for art in saved}

    def journal_target(self, args) -> str | None:
        if getattr(args, "all", False):
            return "all"
        return getattr(args, "name", None)

    def pre_check(self, args) -> PreCheckResult:
        del args
        return PreCheckResult()

    def execute(self, args, pre: PreCheckResult) -> ExecResult:
        del pre
        registry = artifacts.ArtifactRegistry(
            state_dir=getattr(args, "state_dir", None)
        )
        try:
            entries = registry.load()
        except artifacts.ArtifactError as exc:
            _log.error(str(exc))
            return ExecResult(exit_code=1)
        if getattr(args, "all", False):
            skip = self._confirm_saved(registry, entries)
            names = [n for n in sorted(entries) if n not in skip]
        else:
            names = [args.name]

        force = getattr(args, "force", False)
        adopt_live = getattr(args, "adopt_live", False)
        failed = 0
        deployed_classes: set[str] = set()
        for name in names:
            art = entries.get(name)
            # Read status before the mutation so an already-`ok` artifact is
            # reported as unchanged rather than as if we wrote it.
            status = artifacts.status_of(registry, art) if art is not None else None
            if status == artifacts.STATUS_REMOVED and getattr(args, "all", False):
                _log.ui(f"{name}: skipped, you removed it "
                        f"(`sysforge artifact deploy {name}` puts it back)")
                continue
            try:
                artifacts.deploy(
                    registry, name, force=force, adopt_live=adopt_live,
                )
                if status == artifacts.STATUS_OK:
                    _log.ui(f"{name}: ok (unchanged)")
                elif adopt_live:
                    _log.ui(f"Updated the managed copy of {name} from the live file")
                else:
                    _log.ui(f"Deployed {name}")
                    if art is not None and art.was_enabled:
                        unit = art.dest.name
                        _log.ui(f"{unit} was enabled before you removed it: "
                                f"`sudo systemctl enable --now {unit}` turns it back on")
                    elif (art is not None and status == artifacts.STATUS_SAVED
                            and artifacts.can_be_enabled(registry, art)):
                        _log.ui(f"{art.dest.name} is not enabled: "
                                f"`sudo systemctl enable --now {art.dest.name}` turns it on")
                # The PATH warning is about where the script lives, not whether
                # this run rewrote it — a current-but-off-PATH script is still
                # unrunnable by name — so a successfully-processed script counts
                # even when it was already ok.
                if art is not None:
                    deployed_classes.add(art.cls)
            except artifacts.ArtifactError as exc:
                _log.error(str(exc))
                failed += 1

        # Warn once per run, not per artifact, and only when a script actually
        # landed — the problem is concrete at deploy time (you just installed
        # something you expect to run by name, and it won't).
        if artifacts.CLASS_SCRIPT in deployed_classes and artifacts.script_root_on_path() is False:
            root = artifacts.default_script_root()
            _log.warn(
                f"{root} is not on PATH: the script you just deployed will "
                f"not be runnable by name. Add it to PATH in your shell profile."
            )
        return ExecResult(exit_code=1 if failed else 0)


class ArtifactRemoveVerb(Verb):
    """Remove an artifact from the live system. Mutating: sentinel-gated."""

    name = "artifact-remove"
    requires_sentinel = True

    @classmethod
    def add_parser(cls, sub):
        p = sub.add_parser("remove", help="Remove an artifact from the live system.")
        p.add_argument("name", metavar="NAME", help="Registry name of the artifact.")
        p.add_argument("--purge", action="store_true",
            help="Also delete the managed copy and registry entry.")
        p.add_argument("--force", action="store_true",
            help="Remove even though the live file changed outside sysforge "
                 "(discards those live-only edits).")
        p.set_defaults(verb_cls=cls)
        return p

    def journal_target(self, args) -> str | None:
        return getattr(args, "name", None)

    def pre_check(self, args) -> PreCheckResult:
        del args
        return PreCheckResult()

    def execute(self, args, pre: PreCheckResult) -> ExecResult:
        del pre
        registry = artifacts.ArtifactRegistry(
            state_dir=getattr(args, "state_dir", None)
        )
        try:
            entries = registry.load()
        except artifacts.ArtifactError as exc:
            _log.error(str(exc))
            return ExecResult(exit_code=1)
        art = entries.get(args.name)
        if art is None:
            _log.error(f"{args.name} is not managed")
            return ExecResult(exit_code=1)
        if art.cls == artifacts.CLASS_HOOK:
            _log.warn(
                f"{art.name} is a pacman hook: removing it changes what "
                "happens on your next pacman transaction."
            )
        try:
            artifacts.remove(
                registry, args.name,
                purge=args.purge, force=getattr(args, "force", False),
            )
        except artifacts.ArtifactError as exc:
            _log.error(str(exc))
            return ExecResult(exit_code=1)
        _log.ui(f"Removed {args.name}" + (" (purged)" if args.purge else ""))
        if not args.purge:
            _log.ui(f"The managed copy is kept: `sysforge artifact deploy {args.name}` "
                    "puts it back")
        return ExecResult(exit_code=0)


#: `sysforge artifact`: list (default), review, adopt, unadopt, edit, diff, deploy, remove.
ARTIFACT_GROUP = VerbGroup(
    name="artifact",
    help="Inventory user-authored scripts, units, and pacman hooks.",
    dest="artifact_cmd",
    members=(ArtifactListVerb, ArtifactReviewVerb, ArtifactAdoptVerb,
             ArtifactUnadoptVerb, ArtifactEditVerb, ArtifactDiffVerb,
             ArtifactDeployVerb, ArtifactRemoveVerb),
    default=ArtifactListVerb,
    defaults={"artifact_cmd": "list"},
)

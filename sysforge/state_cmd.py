# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""
state_cmd.py — build_state.toml inspection and repair

Implements the `sysforge state` subcommand namespace:
    list     — tabulate build_state.toml entries
    repair   — re-parse PKGBUILDs for entries with unexpanded shell variables
    orphans  — surface stale .pkg.tar* artifacts in PKGDEST
    failed   — list recorded build failures (with any diagnosed fix)

Separate from `sysforge packages`, which manages override rules in
packages.toml. The split mirrors the rules-vs-state separation described
in DESIGN.md §Package Manifest.

Public API:
    cmd_state_list(args)
    cmd_state_repair(args)
    cmd_state_orphans(args)
"""
import contextlib
from collections import defaultdict
from pathlib import Path

from sysforge import log
from sysforge.primitives import install_reconcile, journal
from sysforge.primitives.build_state import LEGACY_BUILD_MODE_TOKENS
from sysforge.primitives.pager import maybe_pager as _maybe_pager
from sysforge.primitives.prompt import prompt_choice

_log = log.get_logger("STATE")

# Retired build_mode tokens a repair rewrites (one home: build_state).
_LEGACY_BUILD_MODE_TOKENS = LEGACY_BUILD_MODE_TOKENS

# The fields `state repair` re-derives from the PKGBUILD; every other entry
# field is carried from the entry it replaces (3.5.0-B42).
_REPAIR_IDENTITY_KEYS = frozenset({"pkgver", "pkgrel", "epoch", "pkgbase", "pkgbuild_dir"})


def cmd_state_list(args):
    """Print build_state.toml entries in a tabular layout.

    Also surfaces *untracked foreign packages* — installed AUR-style packages
    (`pacman -Qm`) that have no entry in build_state.toml. Those slipped past
    sysforge (installed manually outside the manager) and won't be rebuilt by
    `sysforge update` from a known PKGBUILD without a fresh fetch.
    """
    from sysforge.primitives.build_state import BuildState
    from sysforge.pipeline.state import resolve_state_dir

    from sysforge.primitives.opt_out import OptOutError, OptOutList

    state_dir, _ = resolve_state_dir(getattr(args, "state_dir", None))
    bs = BuildState(state_dir)
    entries = bs.all_packages()
    use_pager = not getattr(args, "no_pager", False)
    try:
        opted_out = OptOutList(state_dir).load()
    except OptOutError as e:
        _log.warn(str(e))
        opted_out = {}
    opted_names = {n for e in opted_out.values() for n in e["pkgnames"]}

    from sysforge.primitives import json_out
    if json_out.requested(args):
        json_out.emit("state-list", _state_list_document(entries, opted_out, opted_names))
        return

    with _maybe_pager(use_pager):
        if not entries:
            print(f"No build state recorded in {state_dir / 'build_state.toml'}")
            _print_opted_out(opted_out)
            _print_untracked_foreign(opted_names)
            return

        rows = []
        for pkgname, rec in sorted(entries.items()):
            rows.append((
                pkgname,
                rec.get("pkgbase", ""),
                _format_version(rec),
                rec.get("build_mode", ""),
                rec.get("pkgbuild_dir", ""),
            ))

        max_name = max(len(r[0]) for r in rows)
        max_base = max(len(r[1]) for r in rows)
        max_ver = max(len(r[2]) for r in rows)
        max_mode = max(len(r[3]) for r in rows)

        header = (
            f"  {'NAME':<{max_name}}  {'PKGBASE':<{max_base}}  "
            f"{'VERSION':<{max_ver}}  {'MODE':<{max_mode}}  PKGBUILD_DIR"
        )
        print(log.bold(header))
        print("  " + log.dim("-" * (len(header) - 2)))
        for name, base, ver, mode, pdir in rows:
            print(
                f"  {name:<{max_name}}  {base:<{max_base}}  "
                f"{ver:<{max_ver}}  {mode:<{max_mode}}  {pdir}"
            )
        print(f"\n  {len(rows)} recorded package(s)")
        _print_opted_out(opted_out)
        _print_untracked_foreign(set(entries.keys()) | opted_names)


# Per-package fields in `state list --json` (3.4.0-F7). An explicit list, not
# every build_state key: the document is a contract (adding a field is minor,
# renaming or removing one bumps json_out.SCHEMA_VERSION).
_JSON_ENTRY_FIELDS = ("pkgbase", "build_mode", "pkgbuild_dir", "built_at",
                      "source", "owner_stage", "toolchain_variant")


def _format_version(rec: dict) -> str:
    pkgver = rec.get("pkgver", "")
    pkgrel = rec.get("pkgrel", "")
    ver = f"{pkgver}-{pkgrel}" if pkgrel else pkgver
    epoch = rec.get("epoch", "0")
    return f"{epoch}:{ver}" if epoch and epoch != "0" else ver


def _untracked_foreign(tracked: set[str]) -> dict[str, str]:
    from sysforge.primitives.pacman import get_foreign_packages
    try:
        foreign = get_foreign_packages()
    except Exception:
        return {}
    return {n: foreign[n] for n in sorted(set(foreign) - tracked)}


def _state_list_document(entries: dict, opted_out: dict, opted_names: set) -> dict:
    """The `state list --json` body: the same three sections the table shows."""
    packages = []
    for name, rec in sorted(entries.items()):
        row = {"name": name, "version": _format_version(rec)}
        row.update({k: rec.get(k) for k in _JSON_ENTRY_FIELDS})
        packages.append(row)
    return {
        "packages": packages,
        "opted_out": [
            {"pkgbase": base, "via": e["via"], "at": e["at"], "pkgnames": e["pkgnames"]}
            for base, e in sorted(opted_out.items())
        ],
        "untracked_foreign": [
            {"name": n, "version": v}
            for n, v in _untracked_foreign(set(entries) | opted_names).items()
        ],
    }


def _print_opted_out(opted_out: dict[str, dict]) -> None:
    """Print the revert/forget opt-out records (3.4.0-F4), when non-empty."""
    if not opted_out:
        return
    print(f"\n  Opted out ({len(opted_out)}):")
    for base, e in sorted(opted_out.items()):
        members = [n for n in e["pkgnames"] if n != base]
        extra = f"  [{', '.join(members)}]" if members else ""
        print(f"    {base}  by `{e['via']}` at {e['at']}{extra}")
    print(
        "    (`sysforge update` will not re-adopt these; `sysforge build <pkg>` "
        "or `sysforge packages add <pkg>` takes one back)"
    )


def _print_untracked_foreign(tracked: set[str]) -> None:
    """Print the foreign-but-untracked-by-sysforge section, when non-empty."""
    untracked = _untracked_foreign(tracked)
    if not untracked:
        return
    print(f"\n  Untracked foreign packages ({len(untracked)}):")
    for name, version in untracked.items():
        print(f"    {name} {version}")
    print(
        "    (installed via `pacman -Qm` but with no build_state.toml entry: "
        "`sysforge update` will pick these up the next time their pkgbase "
        "PKGBUILD is fetched)"
    )


def _repair_legacy_pgo_store(dry_run: bool) -> None:
    """Move the pre-4.0.0 ``pgo-mesa`` store's files into their per-package
    ``pgo/<pkgbase>`` stores; remove the old directory once it is empty."""
    from sysforge.primitives import mesa_pgo
    moves = mesa_pgo.legacy_store_moves()
    if not moves:
        return
    label = "Would move" if dry_run else "Moving"
    print(f"{label} {len(moves)} file(s) out of the old mesa profile store:")
    for src, dest in moves:
        print(f"  {src} -> {dest}")
    print()
    if dry_run:
        return
    for src, dest in moves:
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            src.rename(dest)
        except OSError as e:
            _log.error(f"could not move {src} to {dest}: {e}")
    with contextlib.suppress(OSError):
        moves[0][0].parent.rmdir()  # only succeeds once nothing is left


def cmd_state_repair(args):
    """Repair build_state.toml entries, via two independent passes.

    1. Shell-var repair: re-parse PKGBUILDs for entries containing unexpanded
       shell variables and rewrite them with correctly expanded
       pkgname/pkgbase/pkgver/pkgrel/epoch. An entry is considered broken if
       its key or any of pkgbase/pkgver/pkgrel/epoch contains a literal ``$``.
       Broken entries are grouped by pkgbuild_dir; the PKGBUILD for each dir
       is re-parsed through the current (variable-expanding) parser, and all
       entries under that dir are replaced with the expected set. Every field
       but the re-derived identity (``_REPAIR_IDENTITY_KEYS``) is carried
       from the old entry each new one replaces (same name, its ``-sysforge``
       rename, else the group's first broken entry), so provenance such as
       ``owner_stage`` and ``origin_pkgbase`` survives (3.5.0-B42); build_mode
       goes through the same legacy-token normalization as pass 2 below, so a
       group repair can't reintroduce a stale token. A renamed member stays
       under its ``-sysforge`` key, and an unbroken renamed member the
       PKGBUILD's ``pkgname=()`` does not list is kept.

       Skips a group when the PKGBUILD is missing or when re-parse still
       yields ``$`` in any relevant field (e.g. shell parameter expansion the
       parser cannot statically resolve).

    2. Legacy build_mode repair: independent of the above — needs no
       PKGBUILD and no re-parse, just an in-place rewrite of a known-stale
       token (``_LEGACY_BUILD_MODE_TOKENS``) to its current equivalent. Runs
       over every entry not already handled by pass 1, so a valid entry
       whose only defect is a pre-3.0.0 build_mode is fixed even when its
       PKGBUILD is missing. An unrecognized-but-not-legacy build_mode (e.g.
       a typo) is left alone rather than coerced — only the closed set of
       known legacy tokens is rewritten.

    It also moves the pre-4.0.0 shared mesa profile store (``pgo-mesa``) into
    the per-package ``pgo/<pkgbase>`` stores (3.5.0-F17), whether or not
    build_state.toml needs anything.
    """
    _repair_legacy_pgo_store(getattr(args, "dry_run", False))
    from sysforge.primitives.build_state import _ENTRY_KEYS, BuildState
    from sysforge.primitives.pkgbuild_meta import parse_pkgbuild
    from sysforge.primitives.pkgbuild_patcher import RENAME_SUFFIX
    from sysforge.pipeline.state import resolve_state_dir

    state_dir, _ = resolve_state_dir(getattr(args, "state_dir", None))
    bs = BuildState(state_dir)
    entries = bs.all_packages()
    if not entries:
        print(f"No build state at {state_dir / 'build_state.toml'}")
        return

    dry_run = getattr(args, "dry_run", False)

    def _has_var(s) -> bool:
        return isinstance(s, str) and "$" in s

    def _entry_broken(name: str, rec: dict) -> bool:
        if _has_var(name):
            return True
        return any(_has_var(rec.get(k, "")) for k in ("pkgbase", "pkgver", "pkgrel", "epoch"))

    by_dir: dict[str, list[tuple[str, dict]]] = defaultdict(list)
    for name, rec in entries.items():
        by_dir[rec.get("pkgbuild_dir", "")].append((name, rec))

    plans: list[tuple[str, list[str], list[tuple[str, dict]]]] = []
    skipped_missing: list[tuple[str, list[str]]] = []
    skipped_unresolvable: list[tuple[str, list[str], str]] = []

    for pdir, group in sorted(by_dir.items()):
        if not any(_entry_broken(n, r) for n, r in group):
            continue

        if not pdir:
            skipped_missing.append(("(empty pkgbuild_dir)", [n for n, _ in group]))
            continue
        pkgbuild_path = Path(pdir) / "PKGBUILD"
        if not pkgbuild_path.exists():
            skipped_missing.append((pdir, [n for n, _ in group]))
            continue

        try:
            pkgmeta = parse_pkgbuild(pkgbuild_path)
        except Exception as e:
            skipped_unresolvable.append((pdir, [n for n, _ in group], f"parse failed: {e}"))
            continue

        g = pkgmeta.get("globals", {})
        expected_names = g.get("pkgname", [])
        if isinstance(expected_names, str):
            expected_names = [expected_names]
        if not expected_names:
            skipped_unresolvable.append((pdir, [n for n, _ in group], "no pkgname in PKGBUILD"))
            continue

        expected_pkgbase = g.get("pkgbase") or expected_names[0]
        expected_pkgver = g.get("pkgver", "")
        expected_pkgrel = g.get("pkgrel", "1")
        expected_epoch = g.get("epoch", "0")

        if (any(_has_var(n) for n in expected_names)
                or _has_var(expected_pkgbase)
                or _has_var(expected_pkgver)
                or _has_var(expected_pkgrel)
                or _has_var(expected_epoch)):
            unresolved_fields = [
                f"pkgname={expected_names}" if any(_has_var(n) for n in expected_names) else "",
                f"pkgbase={expected_pkgbase!r}" if _has_var(expected_pkgbase) else "",
                f"pkgver={expected_pkgver!r}" if _has_var(expected_pkgver) else "",
                f"pkgrel={expected_pkgrel!r}" if _has_var(expected_pkgrel) else "",
                f"epoch={expected_epoch!r}" if _has_var(expected_epoch) else "",
            ]
            reason = "expansion incomplete: " + ", ".join(f for f in unresolved_fields if f)
            skipped_unresolvable.append((pdir, [n for n, _ in group], reason))
            continue

        # Each new entry carries every field of the old entry it replaces
        # (3.5.0-B42): owner_stage, origin_pkgbase, source, the toolchain
        # stamps, build_inputs and the rest are what `update` and
        # `revert-to-stock` act on. The source is the old entry under the same
        # name, else under its `-sysforge` rename, else the group's first
        # broken entry (whose key is the unexpanded one being replaced).
        by_name = dict(group)
        first_broken = next(r for n, r in group if _entry_broken(n, r))
        suffix = f"-{RENAME_SUFFIX}"
        create_records: list[tuple[str, dict]] = []
        for name in expected_names:
            src = by_name.get(name) or by_name.get(name + suffix) or first_broken
            renamed = name not in by_name and (
                name + suffix in by_name or bool(src.get("origin_pkgbase")))
            target = name + suffix if renamed else name
            pkgbase = expected_pkgbase
            if renamed:
                pkgbase = (src["pkgbase"] if src.get("pkgbase") and not _has_var(src["pkgbase"])
                           else expected_pkgbase + suffix)
            rec = {k: v for k, v in src.items()
                   if k in _ENTRY_KEYS and k not in _REPAIR_IDENTITY_KEYS}
            rec.update({
                "pkgver": expected_pkgver,
                "pkgrel": expected_pkgrel,
                "epoch": expected_epoch,
                "pkgbase": pkgbase,
                "pkgbuild_dir": pdir,
            })
            mode = rec.get("build_mode")
            if mode is not None:
                rec["build_mode"] = _LEGACY_BUILD_MODE_TOKENS.get(mode, mode)
            create_records.append((target, rec))

        # A renamed member the PKGBUILD's pkgname=() does not list, with
        # nothing broken in it, is kept rather than dropped.
        targets = {t for t, _ in create_records}
        delete_keys = [n for n, r in group
                       if n not in targets and (_entry_broken(n, r) or not r.get("origin_pkgbase"))]
        delete_keys += [t for t in targets if t in by_name]

        plans.append((pdir, delete_keys, create_records))

    # Pass 2: legacy build_mode repair. Independent of pass 1's grouping —
    # skip only entries pass 1 is already rewriting (their build_mode
    # normalization happens above, as part of the group's create_records).
    handled_by_plans = {n for _, dels, _ in plans for n in dels}
    stale_mode_fixes: list[tuple[str, str, str]] = []
    for name, rec in entries.items():
        if name in handled_by_plans:
            continue
        old_mode = rec.get("build_mode")
        if not isinstance(old_mode, str):
            continue
        new_mode = _LEGACY_BUILD_MODE_TOKENS.get(old_mode)
        if new_mode is not None:
            stale_mode_fixes.append((name, old_mode, new_mode))

    if not plans and not stale_mode_fixes and not skipped_missing and not skipped_unresolvable:
        print("No broken entries found in build_state.toml.")
        return

    if plans:
        label = "Would apply" if dry_run else "Applying"
        print(f"{label} repairs for {len(plans)} PKGBUILD dir(s):\n")
        for pdir, dels, creates in plans:
            print(f"  {pdir}")
            for k in dels:
                print(f"    - delete  {k!r}")
            for name, rec in creates:
                ver = rec["pkgver"]
                if rec.get("pkgrel"):
                    ver = f"{ver}-{rec['pkgrel']}"
                if rec.get("epoch", "0") != "0":
                    ver = f"{rec['epoch']}:{ver}"
                print(f"    + create  {name!r:<40}  pkgbase={rec['pkgbase']!r}  version={ver}")
            print()

    if stale_mode_fixes:
        label = "Would rewrite" if dry_run else "Rewriting"
        print(f"{label} {len(stale_mode_fixes)} legacy build_mode value(s):")
        for name, old_mode, new_mode in stale_mode_fixes:
            print(f"  {name!r}: build_mode {old_mode!r} -> {new_mode!r}")
        print()

    if skipped_missing:
        print(f"Skipped {len(skipped_missing)} group(s); PKGBUILD not found:")
        for pdir, names in skipped_missing:
            print(f"  {pdir}  ({', '.join(repr(n) for n in names)})")
        print()

    if skipped_unresolvable:
        print(f"Skipped {len(skipped_unresolvable)} group(s); cannot resolve statically:")
        for pdir, names, reason in skipped_unresolvable:
            print(f"  {pdir}  ({', '.join(repr(n) for n in names)})")
            print(f"    reason: {reason}")
        print()

    if not plans and not stale_mode_fixes:
        return
    if dry_run:
        print("Dry run: no changes written.  Re-run without --dry-run to apply.")
        return

    total_created = 0
    for _, dels, creates in plans:
        for k in dels:
            bs.delete(k)
        for name, rec in creates:
            # Written whole, not through record(): record() carries its sticky
            # fields from the entry under this key, which was just deleted, and
            # would append a fake build_seconds sample (3.5.0-B42).
            bs._data[name] = dict(rec)
            total_created += 1

    total_fixed = 0
    for name, _, new_mode in stale_mode_fixes:
        bs._data[name]["build_mode"] = new_mode
        total_fixed += 1

    bs.save()
    summary = []
    if total_created:
        summary.append(f"{total_created} entry(ies) rebuilt from PKGBUILD")
    if total_fixed:
        summary.append(f"{total_fixed} legacy build_mode value(s) normalized")
    print(f"Repaired {' and '.join(summary)} in {bs.path}")


def cmd_state_orphans(args):
    """Surface — and optionally remove — stale .pkg.tar* artifacts in PKGDEST.

    Lists only **superseded** artifacts: files whose pkgname is installed
    AND whose version is strictly older than the installed one. These are
    safe to delete because the installed package is, by definition, newer.

    Files whose pkgname is *not* installed are deliberately not surfaced —
    they could be a build kept on purpose (e.g. a kernel artifact for a
    branch with local commits the user wants to keep available for later
    install) and we can't safely tell the difference.

    Without ``--delete`` the command is read-only. With ``--delete`` the user
    is asked y/N (skip with ``--yes``) before the files are removed.
    """
    from sysforge.primitives.pacman import (
        detect_orphan_artifacts,
        get_all_installed_packages,
        get_pkgdest,
    )

    pkgdest = get_pkgdest()
    if pkgdest is None:
        print("PKGDEST not set in /etc/makepkg.conf: nothing to scan.")
        return
    if not pkgdest.is_dir():
        print(f"PKGDEST {pkgdest} does not exist: nothing to scan.")
        return

    installed = get_all_installed_packages()
    result = detect_orphan_artifacts(pkgdest, installed)
    superseded = result.get("superseded", [])
    use_pager = not getattr(args, "no_pager", False)

    if not superseded:
        print(f"No superseded build artifacts in {pkgdest}.")
        return

    total = sum(p.stat().st_size for p in superseded if p.exists())
    with _maybe_pager(use_pager and not getattr(args, "delete", False)):
        print(f"PKGDEST: {pkgdest}\n")
        print(
            f"  Superseded: older than installed ({len(superseded)} file(s), "
            f"{total / 1024 / 1024:.1f} MiB):"
        )
        for p in superseded:
            print(f"    {p.name}")

    if not getattr(args, "delete", False):
        print("\nRun `sysforge state orphans --delete` to delete.")
        return

    if not getattr(args, "yes", False):
        answer = prompt_choice(
            f"\nDelete {len(superseded)} file(s)? [y/N] ", ["y", "yes"],
            default="", retry_on_invalid=False,
        )
        if answer not in {"y", "yes"}:
            print("Aborted.")
            return

    removed = 0
    for path in superseded:
        try:
            path.unlink()
            removed += 1
        except OSError as e:
            print(f"  could not remove {path.name}: {e}")
    print(f"Removed {removed} file(s) from {pkgdest}.")


def cmd_state_failed(args):
    """List recorded build failures from build_state.toml's ``[failures]`` table.

    With ``--clear PKGBASE`` / ``--clear-all`` the matching entries are removed
    instead of listed. Failures otherwise auto-clear on the next successful
    build of the same pkgbase (see BuildState.record), or once the package is
    removed (3.5.0-B120): the listing drops a removal the next ``update``
    will clear, without saving.
    """
    from sysforge.pipeline.state import resolve_state_dir
    from sysforge.primitives.build_state import BuildState

    state_dir, _ = resolve_state_dir(getattr(args, "state_dir", None))
    bs = BuildState(state_dir)

    if getattr(args, "clear_all", False):
        names = list(bs.all_failures())
        for pkgbase in names:
            bs.clear_failure(pkgbase)
        bs.save()
        print(f"Cleared {len(names)} recorded failure(s).")
        return

    clear_one = getattr(args, "clear", None)
    if clear_one:
        if bs.clear_failure(clear_one):
            bs.save()
            print(f"Cleared recorded failure for {clear_one!r}.")
        else:
            print(f"No recorded failure for {clear_one!r}.")
        return

    install_reconcile.clear_stale_failures(bs)
    failures = bs.all_failures()
    if getattr(args, "names", False):
        # Machine-readable, verb-local (3.1.0-F2): pkgbases only, one per line,
        # no header, never paged, and nothing at all when the set is empty —
        # the output is substituted into argv by
        # `sysforge build $(sysforge state failed --names)`.
        for pkgbase in sorted(failures):
            print(pkgbase)
        return
    use_pager = not getattr(args, "no_pager", False)

    with _maybe_pager(use_pager):
        if not failures:
            print(f"No build failures recorded in {state_dir / 'build_state.toml'}")
            return

        rows = []
        for pkgbase, rec in sorted(failures.items()):
            err = str(rec.get("error", "")).replace("\n", " | ")
            rows.append((
                pkgbase,
                rec.get("failed_at", ""),
                # A review refusal (3.5.0-F23) has no diagnosis signature; name
                # the kind there so it reads apart from a build failure.
                rec.get("signature", "") or ("review" if rec.get("kind") == "review" else ""),
                err,
                rec.get("fix_cmd", ""),
            ))

        max_base = max(len("PKGBASE"), *(len(r[0]) for r in rows))
        max_when = max(len("FAILED_AT"), *(len(r[1]) for r in rows))
        max_sig = max(len("SIGNATURE"), *(len(r[2]) for r in rows))

        header = (
            f"  {'PKGBASE':<{max_base}}  {'FAILED_AT':<{max_when}}  "
            f"{'SIGNATURE':<{max_sig}}  ERROR"
        )
        print(log.bold(header))
        print("  " + log.dim("-" * (len(header) - 2)))
        for base, when, sig, err, fix in rows:
            err_short = err if len(err) <= 80 else err[:77] + "..."
            # Colour after padding so the escape codes don't skew column widths.
            print(
                f"  {log.red(f'{base:<{max_base}}')}  {when:<{max_when}}  "
                f"{sig:<{max_sig}}  {err_short}"
            )
            if fix:
                print(
                    f"  {'':<{max_base}}  {'':<{max_when}}  "
                    f"{'':<{max_sig}}  {log.green(f'fix: {fix}')}"
                )
        n_review = sum(1 for rec in failures.values() if rec.get("kind") == "review")
        print(f"\n  {len(rows)} failed package(s)"
              + (f", {n_review} of them refused at review" if n_review else ""))
        print("  retry them with `sysforge build --failed`")
        print(
            "  (entries clear on the next successful build or on removal; "
            "or use --clear PKGBASE / --clear-all)"
        )


def cmd_state_forget(args):
    """``sysforge state forget`` — demote the named package(s) and report.

    Thin adapter over :func:`sysforge.verbs.shared.forget_packages`, which holds
    the operation itself because ``revert`` and ``uninstall`` demote too
    (3.2.0-F8). This function owns only the argument unpacking and the
    verb's own output; the other two callers fold demotion into their summaries.
    """
    from sysforge.primitives.paths import resolve_state_dir
    from sysforge.verbs.shared import forget_packages

    state_dir, _ = resolve_state_dir(getattr(args, "state_dir", None))
    from sysforge.primitives.opt_out import VIA_FORGET
    forgotten, missing = forget_packages(
        state_dir, getattr(args, "pkgnames", None) or [], opt_out=VIA_FORGET)

    if forgotten:
        print(f"Stopped tracking {len(forgotten)} package(s): {', '.join(forgotten)}")
        print("  (`update` will not re-adopt it; `sysforge build <pkg>` or "
              "`sysforge packages add <pkg>` takes it back.)")
        print("  (installed package left in place; it keeps the sf-build group, so "
              "`pacman -Syu` won't touch it.")
        print("   Reinstall the repo binary with `pacman -S <pkg>` to fully revert.)")
    for name in missing:
        print(f"No build_state record for {name!r}: nothing to forget.")


# ---------------------------------------------------------------------------
# Verb wrappers
# ---------------------------------------------------------------------------

from sysforge.verbs import ExecResult, PreCheckResult, Verb, VerbGroup  # noqa: E402


class StateListVerb(Verb):
    """Read-only: tabulate build_state.toml entries + untracked foreign."""

    name = "state-list"
    requires_sentinel = False

    @classmethod
    def add_parser(cls, sub):
        p = sub.add_parser("list", help="Tabulate build_state.toml entries.")
        p.add_argument("--state-dir", metavar="DIR", dest="state_dir",
            help="Override state directory.")
        p.add_argument("--json", action="store_true", dest="json",
            help="Print one JSON document (schema 1) on stdout instead of the "
                 "table: recorded packages, opted-out packages and untracked "
                 "foreign packages. Never paged.")
        p.add_argument("--no-pager", action="store_true", dest="no_pager",
            help="Don't pipe output through $PAGER (default: paginate when stdout is a TTY).")
        p.set_defaults(verb_cls=cls)
        return p

    def pre_check(self, args) -> PreCheckResult:
        return PreCheckResult()

    def execute(self, args, pre: PreCheckResult) -> ExecResult:
        cmd_state_list(args)
        return ExecResult()


class StateRepairVerb(Verb):
    """Re-parse PKGBUILDs to repair build_state entries with shell-var leaks.

    ``--dry-run`` short-circuits the actual write; the sentinel covers only
    the write path so dry runs don't install one.
    """

    name = "state-repair"
    wants_run_log = True
    requires_sentinel = True

    @classmethod
    def add_parser(cls, sub):
        p = sub.add_parser("repair",
            help="Repair build_state.toml: re-parse PKGBUILDs to rewrite entries with "
                 "unexpanded shell variables (e.g. '$_pkgname-git'), and normalize "
                 "known legacy build_mode tokens ('profiled' -> 'source_built').")
        p.add_argument("--state-dir", metavar="DIR", dest="state_dir",
            help="Override state directory.")
        p.add_argument("--dry-run", action="store_true", dest="dry_run",
            help="Show the planned repair without writing.")
        p.set_defaults(verb_cls=cls)
        return p

    def journal_target(self, args) -> str | None:
        del args
        return journal.mode_target(self.name.split("-", 1)[-1])

    def pre_check(self, args) -> PreCheckResult:
        if getattr(args, "dry_run", False):
            # Dry-run is read-only; downgrade to no-sentinel for this run.
            self.requires_sentinel = False
        return PreCheckResult()

    def execute(self, args, pre: PreCheckResult) -> ExecResult:
        cmd_state_repair(args)
        return ExecResult()


def _load_toolchain_cfg() -> dict | None:
    """toolchain.toml, for the profile-store resolvers (None when absent)."""
    from sysforge.primitives.makepkg_pgo import _try_load_toml
    from sysforge.primitives.paths import TOOLCHAIN_PATH

    return _try_load_toml(TOOLCHAIN_PATH) if TOOLCHAIN_PATH.exists() else None


def _bench_state_dir(args):
    """``--state-dir``, else the usual resolution, never provisioning: a listing
    must not ask for sudo to create /var/lib/sysforge (3.4.0-B20)."""
    from sysforge.primitives.paths import resolve_state_dir
    return resolve_state_dir(getattr(args, "state_dir", None), provision=False)[0]


def _toolchain_gain(state_dir) -> str:
    """The ``instr-pgo`` row's GAIN cell, from ``bench.toml`` (3.4.0-F6).

    ``1.20x``, ``1.20x (stale)`` once clang (its version or, for a same-version
    rebuild, its ``built_at``) or the bench workload has moved since the
    measurement, or ``-`` with no result (or none with a ratio, as across a
    major-version gap).
    """
    from sysforge import bench_core
    from sysforge.primitives import bench_state

    result = bench_state.load(state_dir, bench_core.TARGET)
    if result is None or result.ratio is None:
        return "-"
    fp = bench_core.current_fingerprint(bench_core.load_tcfg(), result)
    stale = fp is None or bench_state.is_stale(
        result, bench_core.installed_version("clang"), fp,
        bench_core.recorded_built_at(state_dir))
    return f"{result.ratio:.2f}x" + (" (stale)" if stale else "")


def cmd_state_profiles(args) -> int:
    """List the shared profile store, or reclaim one store (3.2.0-F11).

    Read-only by default: method, target, size, age and — where the
    ``3.2.0-B16`` sidecar exists — the version a profile was collected against.
    ``--delete <method>[/<target>]`` deletes one store after a confirmation
    (default No); a non-interactive run refuses unless ``--yes`` is given,
    because a profile costs a workload to regenerate. Nothing is ever deleted
    implicitly: a merged
    profile's existence is the durable PGO opt-in (``mesa_pgo.reuse_profdata``).
    """
    import time

    from sysforge.primitives import fs_provision, makepkg_pgo, prompt
    from sysforge.primitives.render import fmt_bytes

    tcfg = _load_toolchain_cfg()
    spec = getattr(args, "delete", None)
    if spec:
        try:
            target = makepkg_pgo.resolve_purge_target(tcfg, spec)
        except ValueError as exc:
            _log.error(f"state profiles --delete: {exc}")
            return 2
        if not target.exists():
            print(f"No profile store at {target}: nothing to delete.")
            return 0
        if not getattr(args, "yes", False):
            if not prompt.is_interactive():
                _log.error(
                    f"refusing to delete {target} ({prompt.no_prompt_reason()}): "
                    "a collected profile needs a workload to regenerate; answer "
                    "at a terminal, or pass --yes"
                )
                return 2
            answer = prompt.prompt_choice(
                f"Delete the {spec} profile store {target}? A rebuild will no longer "
                "be profiled until a new workload is collected. [y/N] ",
                ["y", "n"], default="n", retry_on_invalid=False,
            )
            if answer != "y":
                print("Aborted: nothing deleted.")
                return 2
        try:
            fs_provision.remove_tree(target)
        except (OSError, fs_provision.FsProvisionError) as exc:
            _log.error(f"could not delete all of {target}: {exc}")
            return 1
        print(f"Deleted {target}.")
        return 0

    rows = makepkg_pgo.list_profile_stores(tcfg)
    with _maybe_pager(not getattr(args, "no_pager", False)):
        if not rows:
            print("No collected profiles in the profile store.")
            return 0
        now = time.time()

        def _is_toolchain(r) -> bool:
            return r.method == "instr-pgo" and not r.target

        gain = (_toolchain_gain(_bench_state_dir(args))
                if any(_is_toolchain(r) for r in rows) else "-")
        table = [
            (
                r.method + (f"/{r.target}" if r.target else ""),
                fmt_bytes(r.size_bytes),
                f"{int((now - r.mtime) // 86400)}d",
                r.collected_version or "-",
                gain if _is_toolchain(r) else "-",
                str(r.path),
            )
            for r in rows
        ]
        header = ("STORE", "SIZE", "AGE", "COLLECTED", "GAIN", "PATH")
        widths = [max(len(header[i]), *(len(t[i]) for t in table)) for i in range(5)]
        fmt = "  ".join(f"{{:<{w}}}" for w in widths) + "  {}"
        print(fmt.format(*header))
        for t in table:
            print(fmt.format(*t))
        if gain != "-":
            print("\nGAIN: stock/sysforge compile-time ratio from "
                  "`sysforge bench toolchain`.")
        print("\nReclaim one with: sysforge state profiles --delete <STORE>")
    return 0


def orphaned_profile_lines(names) -> list[str]:
    """One notice per non-empty profile store left behind by a removal.

    The store is deliberately kept (reverting for a bisect must not cost the
    collected workload); this only makes the orphan visible (3.2.0-F11).
    """
    from sysforge.primitives import makepkg_pgo

    tcfg = _load_toolchain_cfg()
    root = makepkg_pgo.resolve_profile_store_root(tcfg)
    lines = []
    for path in makepkg_pgo.stores_for_package(tcfg, names):
        try:
            spec = path.relative_to(root).as_posix()
        except ValueError:
            spec = path.name
        lines.append(
            f"profile store kept: {path} (reclaim with "
            f"`sysforge state profiles --delete {spec}`)"
        )
    return lines


class StateProfilesVerb(Verb):
    """List the profile store; ``--delete`` reclaims one store (3.2.0-F11)."""

    name = "state-profiles"
    requires_sentinel = False

    @classmethod
    def add_parser(cls, sub):
        p = sub.add_parser("profiles",
            help="List the collected optimization profiles (PGO, AutoFDO, Propeller, "
                 "BOLT) with size, age and collected version. Read-only unless --delete.")
        p.add_argument("--delete", metavar="STORE", dest="delete",
            help="Delete one profile store, METHOD or METHOD/TARGET as listed "
                 "(e.g. pgo/mesa, autofdo/linux-sysforge); asks for confirmation. "
                 "A later rebuild is then unprofiled until you collect again.")
        p.add_argument("--yes", action="store_true", dest="yes",
            help="With --delete: delete without the y/N prompt (needed without a "
                 "terminal or with --unattended).")
        p.add_argument("--no-pager", action="store_true", dest="no_pager",
            help="Don't pipe output through $PAGER (default: paginate when stdout is a TTY).")
        p.add_argument("--state-dir", metavar="DIR", dest="state_dir",
            help="Override state directory (where `bench toolchain` recorded the GAIN figure).")
        p.set_defaults(verb_cls=cls)
        return p

    def journal_target(self, args) -> str | None:
        spec = getattr(args, "delete", None)
        return journal.mode_target(f"profiles-delete:{spec}") if spec else None

    def pre_check(self, args) -> PreCheckResult:
        self.requires_sentinel = bool(getattr(args, "delete", None))
        return PreCheckResult()

    def execute(self, args, pre: PreCheckResult) -> ExecResult:
        return ExecResult(exit_code=cmd_state_profiles(args))


def _boot_entries_mode() -> tuple[str, bool]:
    """(bootloader, managed) from kernel.toml; ('systemd-boot', True) when absent."""
    from sysforge.pipeline.stages.kernel import config as kconfig

    kc = kconfig.load() or kconfig.KernelConfig.from_toml({})
    bl = kconfig.resolve_bootloader(kc, None)
    return bl, kconfig.resolve_boot_entries(kc, bl)[0]


def cmd_state_boot_entries(args) -> int:
    """Which loader entry boots each installed kernel, and who owns it (3.3.0-F5)."""
    from sysforge.primitives import boot_entries as be

    bootloader, managed = _boot_entries_mode()
    with _maybe_pager(not getattr(args, "no_pager", False)):
        if bootloader != "systemd-boot":
            print(f"bootloader = {bootloader!r}: sysforge does not manage loader entries "
                  "(grub discovers kernels itself; 'none' is hands-off).")
            return 0
        try:
            entries = be.load_entries(be.entries_dir())
        except OSError as e:
            print(f"cannot read {be.entries_dir()}: {e}")
            return 1
        if not managed:
            print('boot_entries = "off": sysforge writes no entries; listing only.')
        rows = [("KERNEL", "ENTRY", "OWNER", "TEMPLATE"),
                *be.rows_for(entries, be.existing_images())]
        widths = [max(len(r[i]) for r in rows) for i in range(3)]
        for r in rows:
            print("  ".join(c.ljust(widths[i]) if i < 3 else c
                            for i, c in enumerate(r)).rstrip())
    return 0


class StateBootEntriesVerb(Verb):
    """Read-only kernel → loader entry → owner listing (3.3.0-F5)."""

    name = "state-boot-entries"
    requires_sentinel = False

    @classmethod
    def add_parser(cls, sub):
        p = sub.add_parser("boot-entries",
            help="Show which systemd-boot loader entry boots each installed kernel, "
                 "who owns it (you / sysforge / none) and the entry sysforge cloned it "
                 "from. Read-only.")
        p.add_argument("--no-pager", action="store_true", dest="no_pager",
            help="Don't pipe output through $PAGER (default: paginate when stdout is a TTY).")
        p.set_defaults(verb_cls=cls)
        return p

    def execute(self, args, pre: PreCheckResult) -> ExecResult:
        return ExecResult(exit_code=cmd_state_boot_entries(args))


class StateOrphansVerb(Verb):
    """List (and optionally delete) stale PKGDEST artifacts.

    Sentinel only when ``--delete`` mutates the filesystem.
    """

    name = "state-orphans"
    requires_sentinel = False

    @classmethod
    def add_parser(cls, sub):
        p = sub.add_parser("orphans",
            help="List (and optionally delete) stale .pkg.tar* artifacts in PKGDEST. "
                 "Only surfaces superseded files (pkgname installed AND artifact "
                 "older than installed) so --delete is always safe.")
        p.add_argument("--delete", action="store_true", dest="delete",
            help="Delete the listed superseded artifacts (prompts for confirmation).")
        p.add_argument("--yes", action="store_true", dest="yes",
            help="With --delete: delete without the y/N prompt.")
        p.add_argument("--no-pager", action="store_true", dest="no_pager",
            help="Don't pipe output through $PAGER (default: paginate when stdout is a TTY).")
        p.set_defaults(verb_cls=cls)
        return p

    def journal_target(self, args) -> str | None:
        del args
        return journal.mode_target(self.name.split("-", 1)[-1])

    def pre_check(self, args) -> PreCheckResult:
        self.requires_sentinel = bool(getattr(args, "delete", False))
        return PreCheckResult()

    def execute(self, args, pre: PreCheckResult) -> ExecResult:
        cmd_state_orphans(args)
        return ExecResult()


class StateFailedVerb(Verb):
    """List recorded build failures (read-only).

    Sentinel only when ``--clear`` / ``--clear-all`` rewrites build_state.toml,
    mirroring StateRepairVerb's write path.
    """

    name = "state-failed"
    requires_sentinel = False

    @classmethod
    def add_parser(cls, sub):
        p = sub.add_parser("failed",
            help="List packages whose last build failed or that were refused at the "
                 "review gate (recorded in build_state.toml), with any diagnosed fix. "
                 "`sysforge build --failed` retries them all. Entries auto-clear on the "
                 "next successful build, or once the package is removed.")
        p.add_argument("--state-dir", metavar="DIR", dest="state_dir",
            help="Override state directory.")
        p.add_argument("--no-pager", action="store_true", dest="no_pager",
            help="Don't pipe output through $PAGER (default: paginate when stdout is a TTY).")
        p.add_argument("--names", action="store_true", dest="names",
            help="Print only the recorded pkgbases, one per line, with no header and no "
                 "pager (empty when none), for scripts. To retry them, use "
                 "`sysforge build --failed`.")
        p.add_argument("--clear", metavar="PKGBASE", dest="clear",
            help="Clear the recorded failure for PKGBASE and exit.")
        p.add_argument("--clear-all", action="store_true", dest="clear_all",
            help="Clear all recorded failures and exit.")
        p.set_defaults(verb_cls=cls)
        return p

    def journal_target(self, args) -> str | None:
        # --clear names one pkgbase; --clear-all is subjectless but rewrites
        # build_state.toml just as sentinel-gated, so it gets a `mode:` target
        # rather than falling to None and journalling the verb name alone
        # (2.5.1-F3, completing 2.4.0-F1's per-verb SYSFORGE_TARGET coverage).
        if args.clear:
            return journal.pkg_target([args.clear])
        if getattr(args, "clear_all", False):
            return journal.mode_target("failed-clear-all")
        return None

    def pre_check(self, args) -> PreCheckResult:
        self.requires_sentinel = bool(
            getattr(args, "clear", None) or getattr(args, "clear_all", False)
        )
        return PreCheckResult()

    def execute(self, args, pre: PreCheckResult) -> ExecResult:
        cmd_state_failed(args)
        return ExecResult()


class StateForgetVerb(Verb):
    """Drop build_state records so `update` stops maintaining the package(s).

    Writes build_state.toml, so it carries a sentinel like the other state
    write paths (repair / failed --clear).
    """

    name = "state-forget"
    wants_run_log = True
    requires_sentinel = True

    @classmethod
    def add_parser(cls, sub):
        p = sub.add_parser("forget",
            help="Stop maintaining PKG(s): delete their build_state record so "
                 "`sysforge update` no longer rebuilds them from source, and "
                 "remember the decision so update does not re-adopt them (`build` or "
                 "`packages add` takes one back). The installed "
                 "package is left in place (still pinned by the sf-build group).")
        p.add_argument("pkgnames", nargs="+", metavar="PKG",
            help="Package name(s) or pkgbase(s) to stop tracking. A pkgbase forgets "
                 "every split-package member sharing it.")
        p.add_argument("--state-dir", metavar="DIR", dest="state_dir",
            help="Override state directory.")
        p.set_defaults(verb_cls=cls)
        return p

    def journal_target(self, args) -> str | None:
        return journal.pkg_target(args.pkgnames)

    def pre_check(self, args) -> PreCheckResult:
        return PreCheckResult()

    def execute(self, args, pre: PreCheckResult) -> ExecResult:
        cmd_state_forget(args)
        return ExecResult()


#: `sysforge state`: operates on build_state.toml; bare `state` is `state list`.
STATE_GROUP = VerbGroup(
    name="state",
    help="Inspect or repair build_state.toml (live install-state mirror).",
    dest="state_cmd",
    members=(StateListVerb, StateRepairVerb, StateOrphansVerb, StateProfilesVerb,
             StateBootEntriesVerb, StateFailedVerb, StateForgetVerb),
    default=StateListVerb,
    defaults={"state_cmd": "list"},
)

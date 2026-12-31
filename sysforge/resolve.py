# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""
resolve.py — sysforge resolve subcommand

Inspects rule matching and profile resolution for a given PKGBUILD without
building it. Useful for debugging why a package received a particular profile
or flag set.

Input modes:
  - Path to a PKGBUILD file (explicit): sysforge resolve ~/builds/htop/PKGBUILD
  - Bare package name: looks for <cwd>/<name>/PKGBUILD

Output goes to stdout. Verbosity flags (-vv, -vvv) enable the normal
[PROFILE] / [GROUPS] log lines on stderr alongside the resolve summary.

Public API:
    cmd_resolve(args)
"""
from pathlib import Path

from sysforge.primitives.config import (
    find_pkgbuild,
    load_config,
    load_conflict_groups,
    load_consumes_inference,
)
from sysforge.primitives.pkgbuild_meta import parse_pkgbuild
from sysforge import log
from sysforge.primitives import render
_log = log.get_logger("RESOLVE")
from sysforge.primitives.profile import (
    SYSFORGE_KEYS,
    match_rules,
    resolve_consumes,
    resolve_groups,
    resolve_profile,
)


# ---------------------------------------------------------------------------
# Output helpers
# ---------------------------------------------------------------------------

def _get_profile_chain(profile_name: str, profiles: dict) -> list[str]:
    """Walk the extends chain and return it root-last."""
    chain: list[str] = []
    visited: set[str] = set()
    name: str | None = profile_name
    while name and name not in visited and name in profiles:
        visited.add(name)
        chain.append(name)
        name = profiles.get(name, {}).get("extends")
    return chain


def _find_winner(matched_rules: list[dict]) -> dict | None:
    """Return the highest-priority rule that specifies a profile, or None."""
    winner = None
    for rule in matched_rules:
        if "profile" not in rule:
            continue
        if winner is None or rule.get("priority", 0) > winner.get("priority", 0):
            winner = rule
    return winner


def _format_conditions(rule: dict) -> str:
    """Format a rule's match conditions as a compact single-line string."""
    CONDITION_KEYS = (
        "pkgnames", "groups", "depends", "makedepends",
        "not_pkgnames", "not_groups", "not_depends", "not_makedepends",
        "depends_any", "makedepends_any", "depends_all", "makedepends_all",
    )
    parts = [f"{k}={rule[k]!r}" for k in CONDITION_KEYS if k in rule]
    return ", ".join(parts) if parts else "(no conditions: always matches)"


def _print_resolve(
    pkgbuild_path: Path,
    pkgmeta: dict,
    matched_rules: list[dict],
    resolved_profile: dict,
    consumes: frozenset,
    groups: list[str],
    config: dict,
    show_flags: bool,
) -> None:
    """Print the resolve summary to stdout."""
    profiles = config.get("profiles", {})
    globals_ = pkgmeta.get("globals", {})

    pkgname = globals_.get("pkgbase") or globals_.get("pkgname", "(unknown)")
    if isinstance(pkgname, list):
        pkgname = pkgname[0] if pkgname else "(unknown)"

    winner = _find_winner(matched_rules)
    winning_profile = (
        winner["profile"] if winner
        else config.get("defaults", {}).get("profile", "bare")
    )
    chain = _get_profile_chain(winning_profile, profiles)

    W = 16  # label column width

    log.result(f"{render.cell('Package:', W, color='cyan')} {pkgname}")
    log.result(f"{render.cell('PKGBUILD:', W, color='cyan')} {pkgbuild_path}")
    log.result()

    # Matched rules
    if matched_rules:
        log.result(log.cyan("Matched rules:"))
        for rule in sorted(matched_rules, key=lambda r: -r.get("priority", 0)):
            pri = rule.get("priority", 0)
            profile = rule.get("profile", "(no profile)")
            conditions = _format_conditions(rule)
            marker = "  ← winner" if rule is winner else ""
            log.result(f"  [priority {pri:>3}]  {conditions}  →  {profile}{marker}")
    else:
        default_profile = config.get("defaults", {}).get("profile", "bare")
        log.result(f"{log.cyan('Matched rules:')}   "
                   f"(none; using default profile: {default_profile!r})")

    log.result()
    log.result(f"{render.cell('Profile chain:', W, color='cyan')} {' → '.join(chain)}")

    build_mode = resolved_profile.get("build_mode")
    if build_mode:
        log.result(f"{render.cell('Build mode:', W, color='cyan')} {build_mode}")

    log.result(f"{render.cell('Consumes:', W, color='cyan')} "
               f"{', '.join(sorted(consumes)) if consumes else '(none)'}")
    log.result(f"{render.cell('Groups:', W, color='cyan')} "
               f"{', '.join(groups) if groups else '(none)'}")

    if show_flags:
        log.result()
        log.result(log.cyan("Resolved profile:"))
        normal = {k: v for k, v in resolved_profile.items() if k not in SYSFORGE_KEYS}
        internal = {k: v for k, v in resolved_profile.items() if k in SYSFORGE_KEYS}
        for k, v in sorted(normal.items()):
            log.result(f"  {k:<26} = {v!r}")
        if internal:
            log.result()
            log.result("  # sysforge-internal keys:")
            for k, v in sorted(internal.items()):
                log.result(f"  {k:<26} = {v!r}")
    else:
        flag_count = len([k for k in resolved_profile if k not in SYSFORGE_KEYS])
        log.result(f"\n  ({flag_count} flag key(s): use --show-flags to expand)")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def _print_deps(pkgbuild_path: Path, pkgmeta: dict, deps: list) -> None:
    """Print the dependency tree for --deps mode."""
    globals_ = pkgmeta.get("globals", {})
    pkgname = globals_.get("pkgbase") or globals_.get("pkgname", "(unknown)")
    if isinstance(pkgname, list):
        pkgname = pkgname[0] if pkgname else "(unknown)"

    log.result(f"{log.cyan('Package:')}   {pkgname}")
    log.result(f"{log.cyan('PKGBUILD:')}  {pkgbuild_path}")
    log.result()

    aur_deps = [d for d in deps if d.source == "aur"]
    repo_deps = [d for d in deps if d.source == "repo"]
    installed = [d for d in deps if d.source == "installed"]
    unknown = [d for d in deps if d.source == "unknown"]

    if aur_deps:
        log.result(f"{log.cyan('AUR dependencies')} ({len(aur_deps)}); build order:")
        for i, dep in enumerate(aur_deps, 1):
            req = ", ".join(dep.required_by)
            path_str = f"  {dep.pkgbuild_path}" if dep.pkgbuild_path else ""
            log.result(f"  {i:>3}. {dep.name}  (depth {dep.depth}, required by {req}){path_str}")
    else:
        log.result(f"{log.cyan('AUR dependencies:')} (none)")

    if repo_deps:
        log.result(f"\n{log.cyan('Repo dependencies')} ({len(repo_deps)}); installed via pacman:")
        for dep in sorted(repo_deps, key=lambda d: d.name):
            req = ", ".join(dep.required_by)
            log.result(f"       {dep.name}  (required by {req})")

    if unknown:
        aur_error = next((d.aur_error for d in unknown if d.aur_error), None)
        why = f"not in the repos, and {aur_error}" if aur_error else "not found in repos or AUR"
        log.result(f"\n{log.red('Unresolved')} ({len(unknown)}); {why}:")
        for dep in unknown:
            req = ", ".join(dep.required_by)
            log.result(f"    !  {dep.name}  (required by {req})")

    if installed:
        log.result(f"\n{log.cyan('Installed')} ({len(installed)}); already satisfied:")
        for dep in sorted(installed, key=lambda d: d.name):
            req = ", ".join(dep.required_by)
            log.result(f"       {dep.name}  (required by {req})")

    log.result(f"\n{log.cyan('Summary:')} {len(aur_deps)} AUR | {len(repo_deps)} repo | "
               f"{len(installed)} installed | {len(unknown)} unknown")


def cmd_resolve(args) -> None:
    """Entry point for sysforge resolve."""
    config_paths = [Path(args.profile_conf)] if getattr(args, "profile_conf", None) else None
    config = load_config(config_paths=config_paths)

    try:
        pkgbuild_path = find_pkgbuild(args.pkg, config)
    except RuntimeError as e:
        _log.fatal(str(e))
    except FileNotFoundError as e:
        _log.fatal(f"{e}\n  Tip: run `sysforge build {args.pkg}` to download the PKGBUILD first.")

    try:
        pkgmeta = parse_pkgbuild(pkgbuild_path)
    except Exception as e:
        _log.fatal(f"Error parsing PKGBUILD: {e}")

    if getattr(args, "deps", False):
        from sysforge.primitives.aur_resolve import resolve_all_deps
        deps = resolve_all_deps(pkgbuild_path, config, fetch=False)
        _print_deps(pkgbuild_path, pkgmeta, deps)
        return

    conflict_groups = load_conflict_groups()
    inference_map = load_consumes_inference()

    matched = match_rules(pkgmeta, config.get("rules", []))
    resolved = resolve_profile(pkgmeta, matched, config, conflict_groups)
    consumes = resolve_consumes(resolved, pkgmeta, inference_map)
    groups = resolve_groups(pkgmeta, matched, config.get("defaults", {}))

    _print_resolve(
        pkgbuild_path, pkgmeta, matched, resolved,
        consumes, groups, config, show_flags=args.show_flags,
    )


# ---------------------------------------------------------------------------
# Verb wrapper
# ---------------------------------------------------------------------------

from sysforge.verbs import ExecResult, PreCheckResult, Verb  # noqa: E402


class ResolveVerb(Verb):
    """Read-only verb: print rule-match + profile resolution for a PKGBUILD."""

    name = "resolve"
    requires_sentinel = False

    @classmethod
    def add_parser(cls, sub):
        p = sub.add_parser("resolve",
            help="Show which profile would be applied to a package and why.")
        p.add_argument("pkg", metavar="PKG",
            help="Path to a PKGBUILD file, or bare package name.")
        mode = p.add_mutually_exclusive_group()
        mode.add_argument("--show-flags", action="store_true", dest="show_flags",
            help="Print the full resolved flag set.")
        mode.add_argument("--deps", action="store_true",
            help="Show transitive dependency tree with build order instead of profile info.")
        p.add_argument("--profile-conf", metavar="FILE", dest="profile_conf",
            help="Path to a profiles.toml to use instead of the default.")
        p.set_defaults(verb_cls=cls)
        return p

    def pre_check(self, args) -> PreCheckResult:
        return PreCheckResult()

    def execute(self, args, pre: PreCheckResult) -> ExecResult:
        cmd_resolve(args)
        return ExecResult()

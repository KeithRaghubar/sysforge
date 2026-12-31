# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""
config.py — SysForge config file loading

Responsible for all TOML config file I/O: profiles.toml (which holds flag
profiles, [[rules]], append conflict groups, and consumes inference) and
sysforge.toml global settings. Owns the user/system merge logic.

Public API:
    load_config(config_paths=None)         -> dict
    load_conflict_groups(paths=None)       -> dict
    load_preserved_system_tokens(paths=None) -> dict
    load_consumes_inference(paths=None)    -> dict
    load_sysforge_toml()                   -> dict
    find_pkgbuild(pkg, config=None)        -> Path   (AUR clone on miss if pkgbuild_src_dir set)
    resolve_pkgbuild_src_dir(config, build_cfg=None) -> str | None
    cache_disabled_for(config, names)      -> bool   (packages.toml `cache = false`)
"""
import json
import pprint
import tomllib
from sysforge import log
_log = log.get_logger("CONFIG")
from pathlib import Path
from typing import TypedDict

from sysforge.primitives.paths import (
    CONFIG_PATHS,
    SYSFORGE_TOML_PATH,
    TOOLCHAIN_PATH,
)

# [toolchain] drift_detect — how `sysforge update` fingerprints the active
# toolchain to detect a same-variant rebuild (Q9). "fingerprint" (default) is
# the fast stat-based clang_identity; "content_hash" hashes libLLVM.so.
DRIFT_DETECT_FINGERPRINT = "fingerprint"
DRIFT_DETECT_CONTENT_HASH = "content_hash"
_DRIFT_DETECT_VALUES = {DRIFT_DETECT_FINGERPRINT, DRIFT_DETECT_CONTENT_HASH}

# packages.toml [build] repo_mode values. "build_from_source" replaced the
# legacy "profiled" token (which collided with build_state's build_mode and
# PGO). The legacy token was removed in 3.0.0.
REPO_MODE_PACMAN = "pacman"
REPO_MODE_SOURCE = "build_from_source"

# The removed 3.0.0 alias. Not honoured, not a compat read path (no registry
# record, no warn_used) — resolve_repo_mode refuses it outright rather than
# mapping it, so every caller gets the same hard failure regardless of
# whether it also happens to route through _load_packages's whitelist.
_REMOVED_REPO_MODE_PROFILED = "profiled"

# The raw `repo_mode` tokens the packages loader accepts at its authoritative
# load point. `_load_packages` validates the *raw* value against this and
# hard-fails on anything else, because at that boundary a typo should abort
# loudly rather than silently fall back to "pacman" (which would disable the
# source builds the user configured). resolve_repo_mode itself stays lenient
# (warn + fall back) for the many defensive readers that only compare the
# resolved value. See 2.3.0-F8.
REPO_MODE_ACCEPTED_INPUTS = frozenset({REPO_MODE_PACMAN, REPO_MODE_SOURCE})

# Per-package opt-in key. "enable_build_from_source" replaced the misleading
# "pkgbuild_patch" (which never patched anything — it forced the source-build
# path for a repo package). Stays boolean. The legacy key is write-side only as
# of 3.0.0: `packages_cmd` rewrites it to the current key on every file write,
# but nothing reads it anymore (see normalize_package_entry).
PKG_KEY_BUILD_FROM_SOURCE = "enable_build_from_source"
_LEGACY_PKG_KEY_BUILD_FROM_SOURCE = "pkgbuild_patch"


# `[build] repo_track` (sysforge.toml): which line a source=repo checkout
# follows. "stable" (default) pins to the release tag matching pacman's
# sync-DB candidate; "main" tracks the packaging repo's main branch, which
# Arch bumps on release-to-testing — i.e. ahead of what pacman installs.
REPO_TRACK_STABLE = "stable"
REPO_TRACK_MAIN = "main"


_REPO_MODE_VALUES = {REPO_MODE_PACMAN, REPO_MODE_SOURCE}
_REPO_TRACK_VALUES = {REPO_TRACK_STABLE, REPO_TRACK_MAIN}


class ConfigError(RuntimeError):
    """A user-facing config-validation failure (2.6.1-B3).

    Subclasses ``RuntimeError`` deliberately: ``verbs.runner.run_verb``'s error
    model treats ``RuntimeError`` as an *expected* outcome (log the message,
    exit 1) and lets everything else propagate as a traceback, on the grounds
    that a verb raising e.g. ``KeyError`` is a bug. A stale config value is the
    former — the user needs the message, not a stack trace — so raising this
    puts config rejects on the handled path **without** widening what the
    runner catches, which would have made genuine bugs look like tidy errors.
    """


def resolve_enum(raw, known, default, *, key: str):
    """Resolve a string-valued config option against a known vocabulary (2.3.0-F8).

    Shared policy for the previously-divergent enum chokepoints: a recognized
    value passes through; anything else is **warned about and replaced with the
    documented default** rather than flowing downstream unvalidated
    (``resolve_repo_mode``'s old ``return raw``) or being silently coerced
    (``resolve_repo_track``). ``key`` is the human-facing config name (e.g.
    ``"[build] repo_mode"``) named in the warning. Callers that carry a legacy
    alias must map it to a current value *before* calling this — the enum check
    validates against the current vocabulary only.
    """
    if raw in known:
        return raw
    _log.warn(
        f"{key} = {raw!r} is not one of {sorted(known)}: using {default!r}"
    )
    return default


def resolve_repo_mode(build_cfg: dict | None) -> str:
    """Resolve packages.toml ``[build] repo_mode`` to a current-vocabulary value.

    Returns ``"pacman"`` (default) or ``"build_from_source"``. This is the single
    read chokepoint for ``repo_mode``; every consumer routes through it instead
    of reading the raw key. Unrecognized values warn and fall back to
    ``"pacman"`` via :func:`resolve_enum` — that leniency is deliberate, for the
    many defensive readers that only compare the resolved value.

    The legacy ``"profiled"`` token is a narrow exception: it was removed in
    3.0.0, and silently falling back to ``"pacman"`` for it (as an ordinary
    unknown value would) would disable the user's configured source builds
    with no error at all. ``_load_packages`` validates it out at its own
    authoritative load point via ``REPO_MODE_ACCEPTED_INPUTS``, but the other
    ``resolve_repo_mode`` callers read ``packages.toml`` directly and never
    pass through that gate — so this function raises for that one token
    specifically, rather than relying on ``_load_packages`` to have already
    caught it. Every other unrecognized value still takes the lenient path.

    Raises:
        ConfigError: if ``raw == "profiled"``. A ``RuntimeError`` subclass, so
            the CLI reports it as an error line rather than a traceback
            (2.6.1-B3) — this is the first thing a user upgrading with a stale
            ``packages.toml`` sees.
    """
    raw = (build_cfg or {}).get("repo_mode", REPO_MODE_PACMAN)
    if raw == _REMOVED_REPO_MODE_PROFILED:
        raise ConfigError(
            f"[build] repo_mode = {raw!r} was removed in 3.0.0. "
            f"Change it to repo_mode = {REPO_MODE_SOURCE!r}."
        )
    return resolve_enum(raw, _REPO_MODE_VALUES, REPO_MODE_PACMAN, key="[build] repo_mode")


def resolve_repo_track(build_cfg: dict | None) -> str:
    """Resolve sysforge.toml ``[build] repo_track``.

    Single read chokepoint (mirrors :func:`resolve_repo_mode`). Returns
    ``"stable"`` (default, and the fallback for unrecognized values) or
    ``"main"``. Unrecognized values now warn (via :func:`resolve_enum`) instead
    of coercing silently.
    """
    raw = (build_cfg or {}).get("repo_track", REPO_TRACK_STABLE)
    return resolve_enum(raw, _REPO_TRACK_VALUES, REPO_TRACK_STABLE, key="[build] repo_track")


def resolve_pgo_allowlist(sysforge_cfg: dict | None) -> set[str]:
    """The set of pkgbases for which ``--pgo`` is a *recommended* build mode.

    Read chokepoint for ``sysforge.toml [pgo] allow``. Instrumentation PGO is now
    "just a build flag" (the ``compiler_flags_extra`` seam), so ``--pgo`` works on
    any package — but it's only worth the doubled build + manual workload for a
    hot, long-lived library. The allow-list suppresses the "not recommended"
    warning for the packages the user has decided are worth it. ``mesa`` is always
    seeded (the original, fully-wired case) even when the section is absent.
    """
    allow = set((sysforge_cfg or {}).get("pgo", {}).get("allow", []) or [])
    allow.add("mesa")
    return allow


def pgo_warns_for(pkgbase: str | None, sysforge_cfg: dict | None) -> bool:
    """True when ``--pgo`` on ``pkgbase`` should emit the "not recommended"
    warning: i.e. the package is neither mesa-family nor on the allow-list.

    Single home for the warn-vs-quiet decision so ``build``'s pre-check and any
    future caller agree. mesa-family is always quiet regardless of config (it's
    the supported target); everything else defers to
    :func:`resolve_pgo_allowlist`.
    """
    from sysforge.primitives.profile import is_mesa_pkgbase

    if is_mesa_pkgbase(pkgbase):
        return False
    return pkgbase not in resolve_pgo_allowlist(sysforge_cfg)


PGO_SKEW_WARN_RATIO_DEFAULT = 0.5


def resolve_pgo_skew_warn_ratio(sysforge_cfg: dict | None) -> float:
    """``sysforge.toml [pgo] skew_warn_ratio``: the share of a reused profile's
    functions that may stop matching before the staleness line calls it stale
    (3.2.0-F9). Default 0.5 — "most of the profile no longer applies", a
    principle rather than a measurement. Out-of-range or non-numeric values
    fall back to the default with a warning."""
    raw = (sysforge_cfg or {}).get("pgo", {}).get(
        "skew_warn_ratio", PGO_SKEW_WARN_RATIO_DEFAULT)
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not 0 < raw <= 1:
        _log.warn(f"[pgo] skew_warn_ratio = {raw!r} is not a number in (0, 1]; "
                  f"using {PGO_SKEW_WARN_RATIO_DEFAULT}")
        return PGO_SKEW_WARN_RATIO_DEFAULT
    return float(raw)


def normalize_package_entry(entry: dict) -> dict:
    """Return ``entry`` unchanged.

    Kept as the manifest-entry normalization seam. The legacy
    ``pkgbuild_patch`` → ``enable_build_from_source`` rename it used to perform
    on read was removed in 3.0.0; `packages_cmd` still rewrites the key on every
    file write, so stale files self-clean. Retained rather than inlined so the
    next per-entry normalization has a home and `expand_package_groups` keeps a
    single call site.
    """
    return entry


def resolve_flag_default(args, attr, cfg, key, *, fallback=False) -> bool:
    """Resolve a ``store_true`` CLI flag against a config default.

    The flag wins only when explicitly True; otherwise the config value at
    ``cfg[key]``; otherwise ``fallback``. ``args`` is an argparse Namespace,
    ``cfg`` an already-loaded section dict. One home for the config→flag
    precedence pattern (mirrors the ``[build] review`` default).
    """
    return bool(getattr(args, attr, False)) or bool(cfg.get(key, fallback))


def resolve_tristate_flag(value: bool | None, default) -> bool:
    """Resolve a ``--X``/``--no-X`` flag (``BooleanOptionalAction``,
    ``default=None``) against a config default.

    ``None`` (neither given) takes ``default``; an explicit ``True`` or
    ``False`` wins either way. :func:`resolve_flag_default` is the
    ``store_true`` form, which can only turn a setting on (4.0.1-B6).
    """
    return bool(default) if value is None else bool(value)


BUILD_RUN_FLAGS = ("persist_log", "cache_report", "abi_check")


def load_build_defaults(config: dict | None) -> dict:
    """``packages.toml [build]``, the standing defaults for build-run flags.

    ``{}`` when the file is missing or unreadable: every flag then defaults
    off, as it did before the key existed.
    """
    import tomllib

    from sysforge.primitives.paths import resolve_packages_path
    try:
        with resolve_packages_path(config or {}).open("rb") as f:
            data = tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError):
        return {}
    build = data.get("build", {})
    return build if isinstance(build, dict) else {}


class BuildRunFlags(TypedDict):
    """What :func:`resolve_build_run_flags` returns: typed, so it spreads into
    ``RunOptions(...)`` checked against those three fields only."""
    persist_log: bool
    cache_report: bool
    abi_check: bool


def resolve_build_run_flags(args, config: dict | None) -> BuildRunFlags:
    """``persist_log`` / ``cache_report`` / ``abi_check`` for a build run: each
    ``--X``/``--no-X`` flag against its ``[build]`` key (4.0.1-B8). One
    ``packages.toml`` read for all three."""
    build_cfg = load_build_defaults(config)
    def flag(name: str) -> bool:
        return resolve_tristate_flag(getattr(args, name, None), build_cfg.get(name))
    return BuildRunFlags(persist_log=flag("persist_log"), cache_report=flag("cache_report"),
                         abi_check=flag("abi_check"))


REVERT_PER_PACKAGE = "per-package"
REVERT_SINGLE = "single"


def revert_transaction(sysforge_cfg: dict | None) -> str:
    """``sysforge.toml [revert] transaction`` (4.1.0-F4): ``"per-package"`` (the
    default: one ``pacman -S`` per target, stopping at the first failure) or
    ``"single"`` (every reinstall in one ``pacman -S``, so a failure changes
    nothing). Read by ``revert-to-stock`` and ``graphics revert-to-stock``; an
    unknown value warns and keeps the default."""
    value = ((sysforge_cfg or {}).get("revert") or {}).get("transaction", REVERT_PER_PACKAGE)
    if value in (REVERT_PER_PACKAGE, REVERT_SINGLE):
        return value
    _log.warn(f"sysforge.toml [revert] transaction = {value!r} is not "
              f"{REVERT_PER_PACKAGE!r} or {REVERT_SINGLE!r}; using {REVERT_PER_PACKAGE!r}")
    return REVERT_PER_PACKAGE


def load_sysforge_toml() -> dict:
    """Load /etc/sysforge/sysforge.toml (global sysforge settings).

    Returns an empty dict if the file is missing or unparseable.
    """
    if not SYSFORGE_TOML_PATH.exists():
        return {}
    try:
        with SYSFORGE_TOML_PATH.open("rb") as f:
            return tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError) as e:
        _log.warn(f"Could not load {SYSFORGE_TOML_PATH}: {e}")
        return {}


# One-time guard for the dual-key mismatch warning below — the resolver is
# called per package in some paths and the warning is per-run information.
_src_dir_mismatch_warned = False


def resolve_pkgbuild_src_dir(config: dict | None, build_cfg: dict | None = None) -> str | None:
    """Effective ``pkgbuild_src_dir``: packages.toml ``[build]`` wins over
    profiles.toml ``[paths]``.

    The two keys are allowed to differ (separate configs, separate owners),
    but a silent mismatch means builds and updates can read PKGBUILDs from
    different trees — so when both are set and point at different directories,
    warn once per run naming both values.
    """
    global _src_dir_mismatch_warned
    build_val = (build_cfg or {}).get("pkgbuild_src_dir")
    paths_val = (config or {}).get("paths", {}).get("pkgbuild_src_dir")
    if (
        build_val and paths_val
        and not _src_dir_mismatch_warned
        and Path(build_val).expanduser() != Path(paths_val).expanduser()
    ):
        _src_dir_mismatch_warned = True
        _log.warn(
            "pkgbuild_src_dir mismatch: packages.toml [build] sets "
            f"{build_val!r} but profiles.toml [paths] sets {paths_val!r}; "
            f"using {build_val!r} ([build] takes precedence)"
        )
    return build_val or paths_val


def find_pkgbuild(pkg: str, config: dict | None = None) -> Path:
    """
    Resolve a PKGBUILD path from a pkg argument.

    Search order:
    1. pkg is an existing path → use directly.
    2. <cwd>/<pkg>/PKGBUILD
    3. <config [paths] pkgbuild_src_dir>/<pkg>/PKGBUILD  (if configured)
    4. If not found locally: check pacman sync DBs (pkgctl repo clone) or AUR (aur_clone)
       — only attempted if pkgbuild_src_dir is configured.

    Raises FileNotFoundError listing all searched paths if nothing is found.
    Raises RuntimeError if the clone fails (from pkgctl_checkout/aur_clone) or
    the AUR can't be asked (AurUnreachable, 4.2.0-B27).
    """
    # Inline import to avoid a module-level circular dependency:
    # aur.py → log.py (fine), but keeping aur out of config's top-level
    # imports avoids pulling subprocess/urllib into every config load path.
    from sysforge.primitives.aur import (
        AurUnreachable, aur_info, is_repo_package, pkgctl_checkout,
    )
    from sysforge.primitives import pacman
    from sysforge.primitives.source_sync import SyncRequest, get_scheduler

    clone_timeout = load_sysforge_toml().get("git", {}).get("clone_timeout", 60)

    def _ask_aur(name: str) -> dict:
        try:
            return aur_info([name], strict=True)
        except AurUnreachable as e:
            raise RuntimeError(f"No PKGBUILD for {name!r} here, and {e}") from e

    p = Path(pkg)
    if p.is_dir():
        p = p / "PKGBUILD"
    if p.exists():
        return p.resolve()

    searched: list[Path] = [p]

    cwd_candidate = Path.cwd() / pkg / "PKGBUILD"
    searched.append(cwd_candidate)
    if cwd_candidate.exists():
        return cwd_candidate.resolve()

    if config:
        raw = config.get("paths", {}).get("pkgbuild_src_dir")
        if raw:
            pkgbuild_src_dir = Path(raw).expanduser()
            dir_candidate = pkgbuild_src_dir / pkg / "PKGBUILD"
            searched.append(dir_candidate)
            if dir_candidate.exists():
                return dir_candidate.resolve()

            # Not found locally — check repo first, then AUR.
            # Ensure pkgbuild_src_dir exists so subprocess cwd= and git clone
            # don't ENOENT on a fresh system where ~/src hasn't been created yet.
            pkgbuild_src_dir.mkdir(parents=True, exist_ok=True)
            clone_dest = pkgbuild_src_dir / pkg
            # A split repo pkgbase (linux-tools) is no sync-DB name; an
            # installed member vouches for it (3.5.0-B17). pkgctl clones by
            # pkgbase either way.
            if is_repo_package(pkg) or pacman.is_installed_repo_pkgbase(pkg):
                # raises RuntimeError on failure
                pkgctl_checkout(pkg, clone_dest, timeout=clone_timeout)
                if dir_candidate.exists():
                    return dir_candidate.resolve()
            elif (info := _ask_aur(pkg)):
                # Split packages: AUR git repos are named by *pkgbase*, so
                # wayland-docs-git lives in wayland-git.git. Cloning by pkgname
                # doesn't 404 — AUR answers an unknown name with an empty
                # repository — so git exits 0 and leaves a .git-only tree,
                # and resolution fails one step later with a confusing
                # "PKGBUILD not found". Remap to the RPC record's PackageBase
                # (same remap update/assemble.py does) before touching disk.
                pkgbase = info.get(pkg, {}).get("PackageBase") or pkg
                if pkgbase != pkg:
                    clone_dest = pkgbuild_src_dir / pkgbase
                    dir_candidate = clone_dest / "PKGBUILD"
                    searched.append(dir_candidate)
                    if dir_candidate.exists():
                        return dir_candidate.resolve()
                # Route through the scheduler so repeated find_pkgbuild calls
                # for the same pkg (fetch.py → update/command.py → makepkg_wrapper.py)
                # dedup to a single clone.
                sync_result = get_scheduler().request(SyncRequest(
                    pkgbase=pkgbase, pkgbuild_dir=clone_dest, source="aur",
                ))
                if sync_result.error and not dir_candidate.exists():
                    raise RuntimeError(
                        f"AUR clone failed for {pkgbase!r}: {sync_result.error}"
                    )
                if dir_candidate.exists():
                    return dir_candidate.resolve()

    searched_str = "\n".join(f"    {s}" for s in searched)
    from sysforge.primitives.net_policy import get_policy
    aur_note = ("" if get_policy().aur_enabled
                else " (AUR lookups are off: [aur] enabled = false)")
    raise FileNotFoundError(
        f"PKGBUILD not found for {pkg!r}{aur_note}.\n"
        f"  Searched:\n{searched_str}\n"
        f"  Pass a full path, set [paths] pkgbuild_src_dir in profiles.toml,\n"
        f"  or cd into the package directory and run: sysforge build/resolve <name>"
    )


def expand_package_groups(data: dict) -> list[dict]:
    """Return packages.toml ``[[package]]`` entries with ``[group.*]`` expanded.

    A ``[group.<name>]`` table declares ``packages = ["a", "b", ...]`` plus
    optional per-group defaults (``source`` / ``enable_build_from_source`` /
    ``cache`` / ``reason``) inherited by every member. Expansion appends one
    synthetic entry per member carrying ``group = "<name>"`` to mark its origin;
    an explicit ``[[package]]`` entry for the same name wins outright (no field
    merge), and the first group to claim a name wins over later groups.

    This is the single expansion point for every manifest consumer (pipeline
    packages stage, update overrides, completions, packages list, reconfigure
    summaries) — do not re-expand ``[group.*]`` anywhere else.
    """
    entries = [normalize_package_entry(dict(e)) for e in data.get("package", [])]
    groups = data.get("group", {}) or {}
    seen = {e.get("name") for e in entries}
    for gname, gtable in groups.items():
        if not isinstance(gtable, dict):
            continue
        defaults = normalize_package_entry(
            {k: v for k, v in gtable.items() if k != "packages"}
        )
        for name in gtable.get("packages", []):
            if not name or name in seen:
                continue
            seen.add(name)
            entries.append({"name": name, **defaults, "group": gname})
    return entries


def cache_disabled_for(config: dict, names) -> bool:
    """True when packages.toml opts any of ``names`` out of the compiler caches.

    ``names`` are one build's identities (pkgbase, every pkgname, the checkout
    directory), since an entry may name any of them. The opt-out is an entry's
    or group default's ``cache = false``, written by ``packages add --no-cache``
    (3.5.0-B139). A missing or unreadable manifest opts nothing out: the caches
    only make a build faster, so the lookup never fails one.
    """
    from sysforge.primitives.paths import resolve_packages_path
    try:
        with resolve_packages_path(config).open("rb") as f:
            data = tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError):
        return False
    wanted = {n for n in names if n}
    return any(e.get("name") in wanted and e.get("cache") is False
               for e in expand_package_groups(data))


def load_config(config_paths=None) -> dict:
    """
    Load profiles.toml from CONFIG_PATHS (user, then system).
    If the user config sets extends_system = true, deep-merge onto system config.
    Otherwise the first found file wins outright.
    Rule priorities must be in range 0-99. User rules are bumped by 100 on merge
    to guarantee precedence over system rules (effective range 100-199).
    Raises FileNotFoundError if no config is found.
    Raises ValueError if any rule has an invalid or missing priority.
    """

    def _load(path):
        with Path(path).open("rb") as f:
            return tomllib.load(f)

    def _deep_merge(base, override):
        """Merge override onto base, recursing into dicts."""
        result = dict(base)
        for key, val in override.items():
            if (
                key in result
                and isinstance(result[key], dict)
                and isinstance(val, dict)
            ):
                result[key] = _deep_merge(result[key], val)
            else:
                result[key] = val
        return result

    paths = config_paths if config_paths is not None else CONFIG_PATHS
    user_path = paths[0] if len(paths) > 0 else None
    system_path = paths[1] if len(paths) > 1 else None

    user_config = _load(user_path) if user_path and user_path.exists() else None
    system_config = _load(system_path) if system_path and system_path.exists() else None

    if user_config is None and system_config is None:
        raise FileNotFoundError(
            "[CONFIG] No profiles.toml found. Searched:\n"
            + "\n".join(f"  {p}" for p in CONFIG_PATHS)
        )

    if user_config is None:
        assert system_config is not None  # noqa: S101 — internal invariant (both-None case raised above), not input validation
        _validate_rule_priorities(system_config.get("rules", []), "system")
        _log.info(f"Loaded system config: {system_path}")
        _log.debug(
            f"Full flag_profiles (system):\n"
            f"{pprint.pformat(system_config, indent=2, sort_dicts=False)}"
        )
        return system_config

    if system_config is None:
        _validate_rule_priorities(user_config.get("rules", []), "user")
        _log.info(f"Loaded user config: {user_path}")
        _log.debug(
            f"Full flag_profiles (user):\n{pprint.pformat(user_config, indent=2, sort_dicts=False)}"
        )
        return user_config

    if user_config.get("extends_system", False):
        _log.info("Merging user config onto system config")

        merged = _deep_merge(
            {k: v for k, v in system_config.items() if k != "rules"},
            {
                k: v
                for k, v in user_config.items()
                if k not in ("rules", "extends_system")
            },
        )

        _validate_rule_priorities(system_config.get("rules", []), "system")
        _validate_rule_priorities(user_config.get("rules", []), "user")

        user_rules = [
            {**r, "priority": r.get("priority", 0) + 100}
            for r in user_config.get("rules", [])
        ]
        system_rules = system_config.get("rules", [])

        merged["rules"] = system_rules + user_rules
        _log.debug(
            f"Full flag_profiles (merged):\n{pprint.pformat(merged, indent=2, sort_dicts=False)}"
        )
        return merged

    _validate_rule_priorities(user_config.get("rules", []), "user")
    _log.info(f"User config overrides system config: {user_path}")
    _log.debug(
        f"Full flag_profiles (user overrides system):\n"
        f"{pprint.pformat(user_config, indent=2, sort_dicts=False)}"
    )
    return user_config


def _validate_rule_priorities(rules, source):
    VALID_RANGE = range(0, 100)
    for i, rule in enumerate(rules):
        p = rule.get("priority")
        if p is None:
            raise ValueError(
                f"[CONFIG] {source} rule [{i}] is missing required 'priority'"
            )
        if p not in VALID_RANGE:
            raise ValueError(
                f"[CONFIG] {source} rule [{i}] has invalid priority {p!r} "
                f"(must be 0-99)"
            )


def load_preserved_system_tokens(paths=None):
    """
    Load [preserved_system_tokens] from profiles.toml (user, then system).
    Returns dict: { conf_key: [token, ...] }

    Declares which tokens of a system-conf value survive a wholesale profile
    override of that key (Arch's compiler hardening baseline, by default) —
    consumed by ``profile.merge_preserved_tokens`` at the conf-emission seam.
    Follows the same extends_system merge model as load_conflict_groups.
    """

    def _load(path):
        with Path(path).open("rb") as f:
            return tomllib.load(f)

    cfg_paths = paths if paths is not None else CONFIG_PATHS
    user_path = cfg_paths[0] if len(cfg_paths) > 0 else None
    system_path = cfg_paths[1] if len(cfg_paths) > 1 else None

    user_data = _load(user_path) if user_path and user_path.exists() else None
    system_data = _load(system_path) if system_path and system_path.exists() else None

    if user_data is None and system_data is None:
        return {}

    system_tokens = (
        system_data.get("preserved_system_tokens", {}) if system_data else {}
    )

    if user_data is None:
        return system_tokens

    user_tokens = user_data.get("preserved_system_tokens", {})

    if user_data.get("extends_system", False):
        merged = dict(system_tokens)
        merged.update(user_tokens)
        return merged

    return user_tokens


def load_conflict_groups(conflict_group_paths=None):
    """
    Load [append_conflict_groups] from profiles.toml (user, then system).
    Returns dict: { group_name: [flag, ...] }

    If the user file sets extends_system = true, user groups are merged onto
    system groups (user wins per key). Otherwise the first found file wins.
    Returns an empty dict if no file is found (non-fatal).
    """

    def _load(path):
        with Path(path).open("rb") as f:
            return tomllib.load(f)

    paths = conflict_group_paths if conflict_group_paths is not None else CONFIG_PATHS
    user_path = paths[0] if len(paths) > 0 else None
    system_path = paths[1] if len(paths) > 1 else None

    user_data = _load(user_path) if user_path and user_path.exists() else None
    system_data = _load(system_path) if system_path and system_path.exists() else None

    if user_data is None and system_data is None:
        return {}

    system_groups = system_data.get("append_conflict_groups", {}) if system_data else {}

    if user_data is None:
        _log.debug(
            f"Conflict groups (system):\n"
            f"{pprint.pformat(system_groups, indent=2, sort_dicts=False)}"
        )
        return system_groups

    user_groups = user_data.get("append_conflict_groups", {})

    if user_data.get("extends_system", False):
        merged = dict(system_groups)
        merged.update(user_groups)
        _log.debug(
            f"Conflict groups (merged):\n{pprint.pformat(merged, indent=2, sort_dicts=False)}"
        )
        return merged

    _log.debug(
        f"Conflict groups (user):\n{pprint.pformat(user_groups, indent=2, sort_dicts=False)}"
    )
    return user_groups


def load_consumes_inference(paths=None):
    """
    Load [consumes_inference] from profiles.toml (user, then system).
    Returns dict: { makedep_tool: [conf_type, ...] }

    The inference map is system-defined and user-extendable. If the user file
    sets extends_system = true, user entries are merged onto system entries
    (user wins per key). Otherwise the first found file wins.
    Returns a built-in minimal default if no file is found.
    """

    def _load(p):
        with Path(p).open("rb") as f:
            return tomllib.load(f)

    _DEFAULT_INFERENCE = {
        "cargo":      ["makepkg", "rust", "env"],
        "rust":       ["makepkg", "rust", "env"],
        "rustup":     ["makepkg", "rust", "env"],
        "lib32-rust": ["makepkg", "rust", "env"],
        "meson":      ["makepkg", "meson", "env"],
        "cmake":      ["makepkg", "cmake", "env"],
        "ninja":      ["makepkg", "env"],
        "make":       ["makepkg", "env"],
        "python":     ["makepkg", "env"],
        "git":        ["makepkg"],
    }

    resolved_paths = paths if paths is not None else CONFIG_PATHS
    user_path   = resolved_paths[0] if len(resolved_paths) > 0 else None
    system_path = resolved_paths[1] if len(resolved_paths) > 1 else None

    user_data   = _load(user_path)   if user_path   and user_path.exists()   else None
    system_data = _load(system_path) if system_path and system_path.exists() else None

    if user_data is None and system_data is None:
        _log.debug(
            f"Consumes inference (built-in defaults):\n"
            f"{pprint.pformat(_DEFAULT_INFERENCE, indent=2, sort_dicts=False)}"
        )
        return _DEFAULT_INFERENCE

    system_map = system_data.get("consumes_inference", {}) if system_data else {}

    if user_data is None:
        _log.info(f"Loaded consumes_inference: {system_path}")
        _log.debug(
            f"Consumes inference (system):\n"
            f"{pprint.pformat(system_map, indent=2, sort_dicts=False)}"
        )
        return system_map

    user_map = user_data.get("consumes_inference", {})

    if user_data.get("extends_system", False):
        merged = dict(system_map)
        merged.update(user_map)
        _log.info("Merged consumes_inference (user onto system)")
        _log.debug(
            f"Consumes inference (merged):\n{pprint.pformat(merged, indent=2, sort_dicts=False)}"
        )
        return merged

    _log.info(f"Loaded consumes_inference (user only): {user_path}")
    _log.debug(
        f"Consumes inference (user):\n{pprint.pformat(user_map, indent=2, sort_dicts=False)}"
    )
    return user_map


# ---------------------------------------------------------------------------
# System makepkg.conf parsing
# ---------------------------------------------------------------------------

import re as _re

# Matches bash variable assignments in makepkg.conf:
#   KEY="value"   KEY='value'   KEY=bare   KEY=(array items)
#   export KEY=...
_MAKEPKG_ASSIGN_RE = _re.compile(
    r"""^[ \t]*(?:export[ \t]+)?(?P<key>[A-Za-z_][A-Za-z0-9_]*)[ \t]*=[ \t]*(?P<value>.*)""",
    _re.MULTILINE,
)


# The system makepkg.conf. Named here because this module owns the only read of
# it (Standards row 23, sub-invariant b): a derivative ships its own -march/LTO
# defaults in this file, and they must reach the merge as the baseline rather
# than being replaced by a value sysforge invented. Consumers call
# parse_system_makepkg_conf(), never this path.
SYSTEM_MAKEPKG_CONF = Path("/etc/makepkg.conf")


def parse_makepkg_conf_text(text: str) -> dict:
    """Parse makepkg.conf *text* into {key: raw_value_string}, last assignment winning.

    The file-free core of :func:`_parse_one_makepkg_conf`, shared with the
    sandbox's container-conf audit (3.4.0-F2), which judges a conf that exists
    only as a string. ``export KEY=…`` lines count as assignments. Never logs.
    """
    result = {}
    for m in _MAKEPKG_ASSIGN_RE.finditer(text):
        key = m.group("key")
        value = m.group("value").rstrip()

        # Backslash continuation: join lines ending with '\'
        if value.endswith("\\"):
            rest = text[m.end():]
            parts = [value[:-1]]
            for cont_line in rest.splitlines():
                stripped = cont_line.rstrip()
                if not stripped:
                    continue
                if stripped.endswith("\\"):
                    parts.append(stripped[:-1])
                else:
                    parts.append(stripped)
                    break
            value = "".join(parts)

        # Multiline array: if the value opens a '(' that isn't closed on the
        # same line, consume subsequent lines until paren depth reaches zero.
        if value.startswith("("):
            depth = value.count("(") - value.count(")")
            if depth > 0:
                rest = text[m.end():]
                extra = []
                for line in rest.splitlines():
                    extra.append(line)
                    depth += line.count("(") - line.count(")")
                    if depth <= 0:
                        break
                value = value + "\n" + "\n".join(extra)

        result[key] = value
    return result


def _parse_one_makepkg_conf(path: Path) -> dict:
    """Parse a single makepkg.conf file into {key: raw_value_string}."""
    if not path.exists():
        return {}
    try:
        text = path.read_text(encoding="utf-8")
    except PermissionError:
        _log.warn(f"Cannot read {path}: skipping")
        return {}

    result = parse_makepkg_conf_text(text)
    # Every helper re-reads the system config; narrate it once per content.
    if log.first_or_changed(f"makepkg.conf:{path}", tuple(result.items())):
        _log.info(f"Parsed {len(result)} keys from {path}")
        _log.debug("System makepkg.conf key=value pairs:\n" +
                   "\n".join(f"  {k}={v}" for k, v in result.items()))
    return result


def _rewrite_makepkg_conf_text(text: str, mapping: dict[str, str]) -> str:
    """Return ``text`` with each ``KEY`` in ``mapping`` set to its value.

    An existing active ``KEY=...`` assignment is replaced in place; otherwise a
    commented ``#KEY=...`` line is uncommented and set; otherwise the
    assignment is appended. Values are written quoted (``KEY="value"``). All
    other lines are preserved verbatim.
    """
    lines = text.splitlines()
    remaining = dict(mapping)

    active_re = {
        k: _re.compile(rf"^([ \t]*)(?:export[ \t]+)?{_re.escape(k)}[ \t]*=")
        for k in mapping
    }
    commented_re = {
        k: _re.compile(rf"^([ \t]*)#[ \t]*(?:export[ \t]+)?{_re.escape(k)}[ \t]*=")
        for k in mapping
    }

    # Pass 1: replace active assignments.
    for i, line in enumerate(lines):
        for key in list(remaining):
            m = active_re[key].match(line)
            if m:
                lines[i] = f'{m.group(1)}{key}="{remaining.pop(key)}"'
                break

    # Pass 2: uncomment-and-set a commented assignment for any key still unset.
    for i, line in enumerate(lines):
        for key in list(remaining):
            m = commented_re[key].match(line)
            if m:
                lines[i] = f'{m.group(1)}{key}="{remaining.pop(key)}"'
                break

    # Pass 3: append anything still unset.
    if remaining:
        if lines and lines[-1].strip():
            lines.append("")
        for key, value in remaining.items():
            lines.append(f'{key}="{value}"')

    return "\n".join(lines) + "\n"


def set_makepkg_conf_keys(path, mapping: dict[str, str], dest=None) -> str:
    """Read ``path``, set each key in ``mapping``, write the result to ``dest``.

    ``dest`` defaults to ``path``: an in-place rewrite goes through
    :func:`atomic_write.replace_file` (atomic, symlink- and mode-preserving,
    escalating for a root-owned ``/etc/makepkg.conf``; 2.6.1-F21). A separate
    ``dest`` just receives the text. Returns the rewritten text.
    """
    from sysforge.primitives import atomic_write

    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        text = ""
    new_text = _rewrite_makepkg_conf_text(text, mapping)
    if dest is None:
        atomic_write.replace_file(path, new_text, tag="CONFIG")
    else:
        Path(dest).write_text(new_text, encoding="utf-8")
    return new_text


# A TOML scalar or inline array, as written in a commented-out default. Only a
# line that is *just* such an assignment is uncommented, so prose comments
# that mention the key are never rewritten.
_TOML_VALUE = r'(?:true|false|"(?:[^"\\]|\\.)*"|\'[^\']*\'|[-+]?[0-9][0-9_.eE+-]*|\[[^\]]*\])'


def toml_literal(value) -> str:
    """``bool`` → ``true``/``false``; ``str`` → a TOML basic string."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return json.dumps(value)   # ASCII escapes are valid TOML basic-string escapes
    raise TypeError(f"set_toml_key: unsupported value type {type(value).__name__}")


def _rewrite_toml_key(text: str, section: str | None, key: str, value) -> str:
    """Return ``text`` with ``[section] key = value``. Comment-preserving, no tomlkit.

    In the first ``[section]`` table only: replace an active ``key = …``; else
    uncomment a pure commented assignment; else insert after the header. With
    no such table, append one. The table ends at the next ``[…]`` or ``[[…]]``.
    ``section=None`` is a top-level key: the same search over the lines before
    the first table header, else an insert just above that header (a key after
    a header belongs to that table).
    """
    new_line = f"{key} = {toml_literal(value)}"
    lines = text.splitlines()
    trailing_nl = "\n" if text.endswith("\n") else ""
    any_header_re = _re.compile(r"^\s*\[")
    active_re = _re.compile(rf"^(\s*){_re.escape(key)}\s*=")
    commented_re = _re.compile(
        rf"^(\s*)#\s*{_re.escape(key)}\s*=\s*{_TOML_VALUE}\s*(?:#.*)?$")

    if section is None:
        end = next((i for i, line in enumerate(lines) if any_header_re.match(line)),
                   len(lines))
        for pattern in (active_re, commented_re):
            for i in range(end):
                m = pattern.match(lines[i])
                if m:
                    lines[i] = f"{m.group(1)}{new_line}"
                    return "\n".join(lines) + trailing_nl
        if end == len(lines):
            if lines and lines[-1].strip():
                lines.append("")
            lines.append(new_line)
            return "\n".join(lines).lstrip("\n") + "\n"
        lines[end:end] = [new_line, ""]
        return "\n".join(lines) + trailing_nl

    header_re = _re.compile(rf"^\s*\[{_re.escape(section)}\]\s*(?:#.*)?$")
    start = next((i for i, line in enumerate(lines) if header_re.match(line)), None)
    if start is None:
        if lines and lines[-1].strip():
            lines.append("")
        lines += [f"[{section}]", new_line]
        return "\n".join(lines) + "\n"
    end = next((i for i in range(start + 1, len(lines))
                if any_header_re.match(lines[i])), len(lines))
    for pattern in (active_re, commented_re):
        for i in range(start + 1, end):
            m = pattern.match(lines[i])
            if m:
                lines[i] = f"{m.group(1)}{new_line}"
                return "\n".join(lines) + trailing_nl
    lines.insert(start + 1, new_line)
    return "\n".join(lines) + trailing_nl


def toml_location(section: str | None, key: str) -> str:
    """``[section] key`` for messages; bare ``key`` for a top-level key."""
    return key if section is None else f"[{section}] {key}"


def set_toml_key(path, section: str | None, key: str, value) -> str:
    """Set one key in a live config file: the one runtime TOML writer (3.1.0-F4).

    Writes through :func:`atomic_write.replace_file`, which keeps the file's
    mode and owner and escalates for root-owned ``/etc/sysforge``. Returns the
    new text. Raises ``ValueError`` without writing when the rewritten text
    does not parse (the line-based rewrite can land inside a multi-line array
    or string, 3.5.0-B105), so callers print the manual edit instead.
    """
    from sysforge.primitives import atomic_write
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        text = ""
    new_text = _rewrite_toml_key(text, section, key, value)
    try:
        tomllib.loads(new_text)
    except tomllib.TOMLDecodeError as e:
        raise ValueError(
            f"setting {toml_location(section, key)} would leave {path} invalid ({e}); "
            "not written") from e
    atomic_write.replace_file(path, new_text, tag="CONFIG")
    _log.info(f"Set {toml_location(section, key)} = {toml_literal(value)} in {path}")
    return new_text


def _active_profiles_path() -> Path:
    """Return the profiles.toml the resolver actually reads (write target).

    Mirrors ``load_config``'s search: the first existing path in
    ``CONFIG_PATHS`` (user before system); when none exist yet, the system
    install path (``CONFIG_PATHS[-1]``).
    """
    for p in CONFIG_PATHS:
        if Path(p).exists():
            return Path(p)
    return Path(CONFIG_PATHS[-1])


def set_default_toolchain(compiler: str, path=None) -> str:
    """Write ``[defaults] toolchain = <compiler>`` to the live profiles.toml.

    The sole home for keeping ``profiles.toml``'s package-compiler default in
    sync with ``toolchain.toml``'s ``compiler``: the toolchain stage calls this
    on a successful register/build so the profile default tracks the toolchain
    it just registered. ``path`` defaults to :func:`_active_profiles_path`
    (the file the resolver reads); pass an explicit path in tests to avoid
    mutating the committed fixture. Returns the rewritten text (writes via
    :func:`set_toml_key`, 3.5.0-B6).
    """
    path = Path(path) if path is not None else _active_profiles_path()
    new_text = set_toml_key(path, "defaults", "toolchain", compiler)
    return new_text


def resolve_drift_detect(path=None) -> str:
    """Resolve ``[toolchain] drift_detect`` (Q9).

    Returns ``"fingerprint"`` (default) or ``"content_hash"``. A missing file,
    a missing key, an unreadable file, or an unrecognised value all resolve to
    ``"fingerprint"`` — the fast, always-safe default. ``path`` defaults to the
    live ``toolchain.toml``; pass an explicit path in tests.
    """
    path = Path(path) if path is not None else TOOLCHAIN_PATH
    try:
        with path.open("rb") as f:
            data = tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError):
        return DRIFT_DETECT_FINGERPRINT
    val = data.get("drift_detect")
    return val if val in _DRIFT_DETECT_VALUES else DRIFT_DETECT_FINGERPRINT


def parse_system_makepkg_conf(path=None):
    """
    Parse makepkg.conf into a dict of {key: raw_value_string}.

    raw_value_string is the verbatim value text as it appears in the file
    (including surrounding quotes or parentheses) so it can be written back
    into a new conf file unchanged.

    When path is None, mirrors makepkg's own conf layering:
      1. /etc/makepkg.conf  (system baseline)
      2. $XDG_CONFIG_HOME/pacman/makepkg.conf  (user override, XDG path)
      3. ~/.makepkg.conf  (user override, legacy path)
    User conf keys override system conf keys.  An explicit path skips layering.

    Returns empty dict if no conf is found or readable.
    """
    import os as _os

    if path is not None:
        result = _parse_one_makepkg_conf(Path(path))
        if not result:
            _log.warn(
                f"makepkg.conf not found or unreadable at {path}: will use profile values only"
            )
        return result

    # Layer system conf then user conf(s), later entries win.
    result = _parse_one_makepkg_conf(SYSTEM_MAKEPKG_CONF)
    if not result:
        _log.warn(
            f"System makepkg.conf not found at {SYSTEM_MAKEPKG_CONF}: "
            "will use profile values only"
        )

    xdg_config = _os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    user_conf_paths = [
        Path(xdg_config) / "pacman" / "makepkg.conf",
        Path.home() / ".makepkg.conf",
    ]
    for user_path in user_conf_paths:
        user_keys = _parse_one_makepkg_conf(user_path)
        if user_keys:
            _log.info(f"Merging user makepkg.conf: {user_path} ({len(user_keys)} keys)")
            result.update(user_keys)

    return result


def load_repo_optin(config) -> tuple[dict, set[str]]:
    """Return (build_cfg, opted_in_names) from packages.toml.

    ``opted_in_names`` is the set of per-package names whose
    ``enable_build_from_source`` is true. Reads through
    ``expand_package_groups``. The legacy ``pkgbuild_patch`` key is no longer
    honored on read as of 3.0.0 — only the current key counts.
    A missing/unreadable file yields ``({}, set())``.
    """
    from sysforge.primitives.paths import resolve_packages_path
    try:
        path = resolve_packages_path(config)
        with path.open("rb") as f:
            data = tomllib.load(f)
    except Exception:
        return {}, set()
    build_cfg = data.get("build", {}) or {}
    opted_in = {
        e["name"] for e in expand_package_groups(data)
        if e.get("name") and e.get(PKG_KEY_BUILD_FROM_SOURCE)
    }
    return build_cfg, opted_in

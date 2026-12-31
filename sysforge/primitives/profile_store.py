# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""
profile_store.py — where each optimization method keeps its collected profiles

Every method sysforge drives (instrumentation PGO of a package, the kernel's
AutoFDO and Propeller) shares one shape: *build-for-profiling → collect a
profile from a workload → rebuild consuming the profile*. They therefore share
one on-disk root (``/var/cache/sysforge``) so a single
``fs_provision.ensure_writable_dir`` covers all of them, and one
reader/reclaimer does too: ``list_profile_stores``, ``resolve_purge_target`` and
``stores_for_package`` back ``sysforge state profiles`` and the orphan notice on
revert/uninstall (3.2.0-F11). Deletion is always an explicit user decision — a
merged profile's existence is the durable PGO opt-in
(``package_pgo.reuse_profdata``), so nothing here purges on its own.

``LEFTOVER_METHODS`` are the stores of the PGO and BOLT toolchain build, removed
in 5.0.0 (4.0.1-F8). Nothing writes or reads a profile there any more; they are
listed only so they can be deleted.

Reads ``toolchain.toml`` (``profile_store``, and an old ``pgo_store`` to find
what it left); no subprocess, no logging.
"""
import os
import tomllib
from dataclasses import dataclass
from pathlib import Path

# Where the removed toolchain PGO build kept its profile, unless the retired
# ``pgo_store`` key moved it.
_OLD_TOOLCHAIN_STORE = "/var/cache/sysforge/llvm-pgo"

# Shared root for every profile-method store: one provision/purge path covers
# the lot.
_DEFAULT_PROFILE_STORE_ROOT = "/var/cache/sysforge"

# Stores the removed toolchain PGO ("instr-pgo") and BOLT builds left behind.
LEFTOVER_METHODS = frozenset({"instr-pgo", "bolt"})

# Logical method names accepted by ``resolve_method_store``: a literal subdir
# under the shared root, except ``"instr-pgo"`` (``_OLD_TOOLCHAIN_STORE``).
# ``"pgo"`` is the per-package instrumentation-PGO method (``build --pgo`` on
# any package, mesa included since 4.0.0): profiles live in
# ``<root>/pgo/<pkgbase>`` via the ``target`` namespace; see
# ``primitives/package_pgo.py``.
PROFILE_METHODS = frozenset({"pgo", "autofdo", "propeller"}) | LEFTOVER_METHODS


def resolve_profile_store_root(tcfg: dict | None) -> Path:
    """Resolve the shared root that holds every profile-method store.

    Precedence: ``toolchain.toml [profile_store]`` (explicit config wins) →
    ``SYSFORGE_PROFILE_STORE`` env override → the FHS default
    ``_DEFAULT_PROFILE_STORE_ROOT``. This is the directory a caller provisions
    once (``fs_provision.ensure_writable_dir``) to cover every method.
    """
    configured = (tcfg or {}).get("profile_store")
    if configured:
        return Path(configured)
    env = os.environ.get("SYSFORGE_PROFILE_STORE")
    if env:
        return Path(env)
    return Path(_DEFAULT_PROFILE_STORE_ROOT)


def resolve_method_store(
    tcfg: dict | None, method: str, target: str | None = None
) -> Path:
    """Resolve the on-disk store for one optimization ``method``.

    ``method`` must be one of ``PROFILE_METHODS``. ``"instr-pgo"`` returns the
    removed toolchain build's store (an old ``pgo_store`` key still says where
    it is); every other method returns ``<profile_store_root>/<method>[/<target>]``.

    ``target`` namespaces per-package profiles within a method (e.g. the kernel
    AutoFDO profile vs a mesa one) — ``autofdo/linux-sysforge/`` — and is
    omitted for methods that keep a single profile.
    """
    if method not in PROFILE_METHODS:
        raise ValueError(
            f"unknown profile method {method!r}; expected one of "
            f"{sorted(PROFILE_METHODS)}"
        )
    if method == "instr-pgo":
        base = Path((tcfg or {}).get("pgo_store") or _OLD_TOOLCHAIN_STORE)
    else:
        base = resolve_profile_store_root(tcfg) / method
    if target:
        base = base / target
    return base


# Methods whose store is namespaced per package (``<method>/<target>``); the
# rest keep one profile per method.
_PER_TARGET_METHODS = frozenset({"pgo", "autofdo", "propeller", "bolt"})

# Kernel FDO round sidecar written next to the profile (3.3.0-B14).
ROUND_SIDECAR = "round.toml"
# Kernel FDO applied-profile sidecar (written via kernel_fdo.write_applied).
# Declared here beside ROUND_SIDECAR so a store's age can ignore both.
APPLIED_SIDECAR = "applied.toml"
# Bookkeeping files that never date a store: a store's age is its *profile's*
# age, so rewriting a sidecar must not reset it (3.3.0-B16).
_BOOKKEEPING_SIDECARS = frozenset({ROUND_SIDECAR, APPLIED_SIDECAR})


@dataclass(frozen=True)
class StoreEntry:
    """One non-empty profile store, as ``sysforge state profiles`` lists it."""

    method: str
    target: str | None
    path: Path
    size_bytes: int
    mtime: float
    collected_version: str | None


def _store_entry(method: str, target: str | None, path: Path) -> StoreEntry | None:
    files = [p for p in path.rglob("*") if p.is_file()] if path.is_dir() else []
    if not files:
        return None
    stats = [p.stat() for p in files]
    # Date from the profile artifacts; fall back to every file only for a store
    # holding nothing but sidecars, so it still lists with some age.
    dating = [s for p, s in zip(files, stats, strict=True)
              if p.name not in _BOOKKEEPING_SIDECARS
              and not p.name.endswith(".tmp")] or stats
    version = None
    for sidecar in sorted(path.glob("*.profdata.version")):
        version = sidecar.read_text(encoding="utf-8").strip() or None
        break
    if version is None and (path / ROUND_SIDECAR).is_file():
        # Kernel FDO stores record the profiled pkgver in round.toml (3.3.0-B14);
        # kernel_fdo.read_round is its one reader (missing/malformed → None).
        # Imported here, not at module top: kernel_fdo imports this module at load.
        from sysforge.primitives.kernel_fdo import read_round
        info = read_round(path)
        version = info.pkgver if info else None
    return StoreEntry(
        method=method, target=target, path=path,
        size_bytes=sum(s.st_size for s in stats),
        mtime=max(s.st_mtime for s in dating),
        collected_version=version,
    )


def list_profile_stores(tcfg: dict | None) -> list[StoreEntry]:
    """Every non-empty store, per method (and per target where namespaced).

    Read-only; seeded-empty stores are omitted. A per-target method's
    top-level files (none are written today) would list with ``target=None``.
    """
    out: list[StoreEntry] = []
    for method in sorted(PROFILE_METHODS):
        base = resolve_method_store(tcfg, method)
        if method in _PER_TARGET_METHODS and base.is_dir():
            for sub in sorted(p for p in base.iterdir() if p.is_dir()):
                entry = _store_entry(method, sub.name, sub)
                if entry:
                    out.append(entry)
            loose = [p for p in base.iterdir() if p.is_file()]
            if loose:
                out.append(StoreEntry(
                    method, None, base, sum(p.stat().st_size for p in loose),
                    max(p.stat().st_mtime for p in loose), None))
        else:
            entry = _store_entry(method, None, base)
            if entry:
                out.append(entry)
    return out


def resolve_purge_target(tcfg: dict | None, spec: str) -> Path:
    """``method[/target]`` → the store dir to reclaim. Pure path math.

    Refuses an unknown method (``resolve_method_store`` raises) rather than
    guessing, and a target that is not a single plain path component, so a
    purge can never reach outside its method's store.
    """
    method, _, target = spec.partition("/")
    if target and (target in (".", "..") or "/" in target or not target.strip()):
        raise ValueError(f"invalid profile store target {target!r}")
    return resolve_method_store(tcfg, method, target=target or None)


def stores_for_package(tcfg: dict | None, names) -> list[Path]:
    """Non-empty stores that belong to any of ``names`` (pkgbase / pkgnames).

    Instrumentation PGO keys on pkgbase; the kernel sample/post-link methods
    key on pkgname.
    """
    found: list[Path] = []
    for name in dict.fromkeys(n for n in names if n):
        candidates = [resolve_method_store(tcfg, m, target=name)
                      for m in ("pgo", "autofdo", "propeller", "bolt")]
        for path in candidates:
            if path not in found and _store_entry("", None, path):
                found.append(path)
    return found


def _try_load_toml(path: Path) -> dict | None:
    """Load a TOML file, returning None on any error."""
    try:
        with path.open("rb") as f:
            return tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError, KeyError, ValueError):
        return None


def load_toolchain_cfg() -> dict | None:
    """toolchain.toml, for the profile-store resolvers (None when absent)."""
    from sysforge.primitives.paths import TOOLCHAIN_PATH

    return _try_load_toml(TOOLCHAIN_PATH) if TOOLCHAIN_PATH.exists() else None


def orphaned_profile_lines(names) -> list[str]:
    """One notice per non-empty profile store left behind by a removal.

    The store is deliberately kept (reverting for a bisect must not cost the
    collected workload); this only makes the orphan visible (3.2.0-F11).
    """
    tcfg = load_toolchain_cfg()
    root = resolve_profile_store_root(tcfg)
    lines = []
    for path in stores_for_package(tcfg, names):
        try:
            spec = path.relative_to(root).as_posix()
        except ValueError:
            spec = path.name
        lines.append(
            f"profile store kept: {path} (reclaim with "
            f"`sysforge state profiles --delete {spec}`)"
        )
    return lines

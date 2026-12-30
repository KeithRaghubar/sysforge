# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""
build_state.py — build history tracking

Manages /var/lib/sysforge/build_state.toml (or configured override).
Records per-package build metadata after each successful sysforge build.
Used by `sysforge update` to determine which packages need rebuilding.

build_state.toml is a superset of `pacman -Q`: every installed package has
an entry, regardless of whether sysforge built it. Entries are distinguished
by the `build_mode` field:

  - "source_built" — built by sysforge from source; carries pkgbuild_dir and
                  flags_string. (Legacy files use "profiled" for this value;
                  it is normalized to "source_built" on load — see __init__.)
  - "pacman"    — installed via pacman; pkgver/pkgrel/epoch parsed from
                  `pacman -Q` output; pkgbuild_dir and flags_string absent.
  - "bolt_llvm" — a "source_built" LLVM toolchain package whose libraries
                  BOLT rewrote before packaging (3.5.0-B31); stamped after the
                  BOLT repackage on the members carrying a rewritten library.
                  Stock package name, so is_source_build_mode() is true for it.
  - "pgo_llvm_toolchain" — LLVM toolchain packages with profdata reuse;
                  makepkg_wrapper injects -fprofile-use when compatible
                  clang.profdata is available, otherwise prompts.

`BuildState.sync_with_installed()` keeps the file in lockstep with pacman:
it adds pacman-mode entries for newly installed packages and prunes entries
for packages that are no longer installed.

Build *failures* live in a separate reserved top-level ``[failures]`` table
(keyed by pkgbase), written by `record_failure()` and surfaced by
`sysforge state failed`. It is kept out of the per-package install mirror so
`all_packages()` / `sync_with_installed()` stay a clean superset of
`pacman -Q`. A successful `record()` clears any prior failure for that
pkgbase, so the failed list self-heals on the next good build.

State dir resolution follows pipeline/state.py (highest priority first):
  1. Explicit Path passed at construction (from --state-dir CLI flag)
  2. SYSFORGE_STATE_DIR environment variable
  3. /var/lib/sysforge (default)

Public API:
    BuildState(state_dir)
    group_by_pkgbase(packages)
    parse_pacman_version(ver_str) -> (epoch, pkgver, pkgrel)
"""
import os
import sys
import tomllib
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sysforge import log
from sysforge.primitives import atomic_write

_log = log.get_logger("STATE")

# Reserved top-level key in build_state.toml for the failures namespace. Held
# apart from the per-package install records so it never leaks into
# all_packages()/sync_with_installed(). A package literally named "failures"
# would collide; none exists in practice.
_FAILURES_KEY = "failures"

# Reserved top-level key for builds whose record a refused install reverted,
# keyed by artifact filename (3.3.0-B2). Held apart like _FAILURES_KEY.
_REVERTED_KEY = "reverted"

# Reserved top-level key for the PKGBUILD review baseline: {pkgbase: commit},
# the source clone HEAD the user last accepted (3.5.0-B8). Written by the
# review gate at accept time, not at build time, so it lives apart from the
# install records — a reviewed-but-never-built package must not get one.
_REVIEWED_KEY = "reviewed"

# Per-package record fields, in serialization order.
_ENTRY_KEYS = (
    "pkgver",
    "pkgrel",
    "epoch",
    "pkgbase",
    "pkgbuild_dir",
    "build_mode",
    "flags_string",
    "built_at",
    "built_upstream_commit",
    "source",
    "owner_stage",
    "toolchain_variant",
    "toolchain_fingerprint",
    "reviewed_commit",
    "origin_pkgbase",
    "build_seconds",
    "sandboxed",
    "build_inputs",
    "compiles",
)

# build_mode values. "source_built" replaced the legacy "profiled" token (which
# was confusingly overloaded with PGO and repo_mode "profiled"). The legacy
# read alias was removed in 3.0.0 — a pre-rename file now reads "profiled"
# verbatim until `sysforge state repair` rewrites it. The "!= pacman"
# predicate (update's rebuild scope) is unaffected.
BUILD_MODE_SOURCE = "source_built"
BUILD_MODE_PACMAN = "pacman"
# A source build whose libraries BOLT then rewrote before packaging, stamped on
# the toolchain members that carry them (3.5.0-B31). Same token as
# ``primitives.bolt.BUILD_MODE``. It keeps the stock package name and the
# source build's flags, so everything that asks "is this a plain source build?"
# must answer yes for it: route that question through is_source_build_mode.
BUILD_MODE_BOLT = "bolt_llvm"
_SOURCE_BUILD_MODES = frozenset({BUILD_MODE_SOURCE, BUILD_MODE_BOLT})

# Retired build_mode tokens and what replaced them: "profiled" (3.0.0) and
# mesa's own "pgo_mesa" (4.0.0, now the generic "pgo"; 3.5.0-F17). Neither is
# read as an alias. `sysforge state repair` rewrites them and `sysforge doctor
# system --state` reports any left. Deliberately a closed mapping: coercing an
# unknown token would invent build history that was never true.
LEGACY_BUILD_MODE_TOKENS = {"profiled": BUILD_MODE_SOURCE, "pgo_mesa": "pgo"}


def is_source_build_mode(build_mode: str | None) -> bool:
    """True for a from-source build under its stock name (``source_built``,
    or ``bolt_llvm``: the same build with a post-link BOLT pass)."""
    return build_mode in _SOURCE_BUILD_MODES

# Bounds for the stored failure ``error`` blob — keep the tail (the real
# compiler/makepkg error is at the bottom), capped so build_state.toml stays
# human-readable.
_ERROR_MAX_LINES = 6
_ERROR_MAX_CHARS = 600


def toolchain_members(packages: dict, suite) -> list[str]:
    """Tracked sysforge builds of the LLVM toolchain: *suite*'s own names plus
    every other member the toolchain stage built (clang-libs, lldb, ...).

    What has to be reinstalled together to put stock LLVM back (4.0.1-F7).
    """
    names = set(suite)
    return sorted(
        n for n, e in packages.items()
        if is_source_build_mode(e.get("build_mode"))
        and (n in names or e.get("owner_stage") == "toolchain"))


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _toml_escape(value) -> str:
    """Escape a value for a TOML basic (double-quoted) string."""
    return (
        str(value)
        .replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
    )


def _truncate_error(error) -> str:
    """Reduce an error/exception to a compact tail for storage."""
    s = str(error).strip()
    lines = s.splitlines()
    if len(lines) > _ERROR_MAX_LINES:
        s = "\n".join(lines[-_ERROR_MAX_LINES:])
    if len(s) > _ERROR_MAX_CHARS:
        s = s[-_ERROR_MAX_CHARS:]
    return s


def parse_pacman_version(ver_str: str) -> tuple[str, str, str]:
    """
    Parse a `pacman -Q` version string into (epoch, pkgver, pkgrel).

    Accepts ``[epoch:]pkgver-pkgrel``. Missing epoch defaults to "0".
    Missing pkgrel defaults to "1". An empty input yields ("0", "", "1").
    """
    if not ver_str:
        return ("0", "", "1")
    rest = ver_str
    epoch = "0"
    if ":" in rest:
        epoch, _, rest = rest.partition(":")
    if "-" in rest:
        pkgver, _, pkgrel = rest.rpartition("-")
    else:
        pkgver, pkgrel = rest, "1"
    return (epoch, pkgver, pkgrel)

def _entry_version(entry: dict) -> tuple[str, str, str]:
    return (str(entry.get("epoch") or "0"), str(entry.get("pkgver", "")),
            str(entry.get("pkgrel", "")))


def _parse_artifact_name(artifact: str) -> tuple[str, tuple[str, str, str]] | None:
    """``(pkgname, (epoch, pkgver, pkgrel))`` of a package file name."""
    parts = artifact.partition(".pkg.tar")[0].rsplit("-", 3)
    if len(parts) != 4:
        return None
    name, ver, rel, _arch = parts
    epoch, colon, rest = ver.partition(":")
    return name, ((epoch, rest, rel) if colon else ("0", ver, rel))


def group_by_pkgbase(packages: dict) -> tuple[dict, dict]:
    """
    Group {pkgname: record} from BuildState.all_packages() by pkgbase.

    Returns:
        pkgbase_map   — {pkgbase: [pkgname, ...]}
        pkgbase_entry — {pkgbase: representative_record}

    The representative is a member's source-built record when one has it, else
    the first member seen (4.1.0-B8). ``update`` passes members in set order,
    which changes from run to run, and gives a member without a record (a
    ``-debug`` package, a split sibling recorded only as a pacman marker) a
    stand-in entry whose ``pkgbuild_dir`` is ``pkgbuild_src_dir/<pkgbase>``;
    first-seen alone let that stand-in replace the real record's directory on
    some runs, and the package was skipped as "pkgbuild_dir not found".
    """
    def _recorded(entry: dict) -> bool:
        return entry.get("build_mode", BUILD_MODE_PACMAN) != BUILD_MODE_PACMAN

    pkgbase_map: dict[str, list] = {}
    pkgbase_entry: dict[str, dict] = {}
    for pkgname, entry in packages.items():
        base = entry.get("pkgbase", pkgname)
        pkgbase_map.setdefault(base, []).append(pkgname)
        held = pkgbase_entry.get(base)
        if held is None or (_recorded(entry) and not _recorded(held)):
            pkgbase_entry[base] = entry
    return pkgbase_map, pkgbase_entry


class BuildState:
    """
    Read/write wrapper around build_state.toml.

    Records per-package build metadata (versions, pkgbuild directory) after
    each successful build. Used by `sysforge update` to determine what needs
    rebuilding.

    The state file is TOML for human readability and manual recovery.
    """

    def __init__(self, state_dir):
        self._dir = Path(state_dir)
        self.path = self._dir / "build_state.toml"
        raw = self._load()
        # Split the reserved failures namespace out of the install mirror.
        failures = raw.pop(_FAILURES_KEY, {})
        self._failures = failures if isinstance(failures, dict) else {}
        reverted = raw.pop(_REVERTED_KEY, {})
        self._reverted = reverted if isinstance(reverted, dict) else {}
        reviewed = raw.pop(_REVIEWED_KEY, {})
        self._reviewed = reviewed if isinstance(reviewed, dict) else {}
        self._data = raw
        # Lost-update detection: what the file looked like when this
        # instance last read or wrote it, and each entry's built_at at load.
        self._disk_sig = self._stat_sig()
        self._loaded_built_at = {k: _built_at(v) for k, v in raw.items()}

    def _load(self):
        if not self.path.exists():
            return {}
        with self.path.open("rb") as f:
            return tomllib.load(f)

    def record(self, pkgname: str, pkgver: str, pkgrel: str,
               epoch: str, pkgbase: str, pkgbuild_dir: Path,
               build_mode: str | None = None,
               flags_string: str | None = None,
               built_at: str | None = None,
               built_upstream_commit: str | None = None,
               source: str | None = None,
               owner_stage: str | None = None,
               toolchain_variant: str | None = None,
               toolchain_fingerprint: str | None = None,
               reviewed_commit: str | None = None,
               origin_pkgbase: str | None = None,
               build_seconds: int | None = None,
               sandboxed: bool | None = None,
               build_inputs: str | None = None,
               compiles: bool | None = None) -> None:
        """Record build metadata for a single package name.

        ``built_at`` defaults to now; callers performing a repair pass may
        pass the original timestamp to preserve true build history.

        ``built_upstream_commit`` is the resolved upstream git SHA of a
        single-source VCS package at the time of build — read by
        ``sysforge update --devel`` to short-circuit ``pkgver()`` resolution
        via ``git ls-remote``. None for non-VCS or multi-git-source packages.

        ``source`` records where the PKGBUILD came from at build time
        ("aur" | "repo" | "git" | "local"). Read by ``sysforge update`` so the
        source classification is persisted across runs instead of being
        re-derived from live pacman + overrides every invocation. None for
        back-compat entries written before the field existed. ``"local"``
        means the PKGBUILD is hand-maintained with no upstream remote to
        sync from — source sync is skipped entirely.

        ``owner_stage`` names the pipeline stage that owns this package's
        lifecycle (e.g. ``"kernel"``). When set, ``sysforge update`` skips
        the package by default and tells the user to invoke the owning
        stage instead; ``--include-stage-owned`` overrides the skip. None
        for packages not claimed by any stage.

        ``toolchain_variant`` is the toolchain identity active at build
        time ("gcc" | "stock_llvm" | "pgo_llvm" | "system"). Read by
        ``sysforge update`` to surface toolchain drift — packages whose
        recorded variant differs from the now-active variant are flagged
        as candidates for rebuild. Sticky like ``source``/``owner_stage``:
        callers that don't know the variant (repair/backfill paths)
        preserve any prior value instead of erasing it.

        ``toolchain_fingerprint`` is an opaque identity string for the active
        toolchain at build time (see ``build_fingerprint.toolchain_fingerprint``)
        — path/size/mtime/version by default, or a libLLVM content hash under
        ``[toolchain] drift_detect = "content_hash"``. It lets ``sysforge
        update`` flag a *same-variant* toolchain rebuild (fresh codegen, same
        soname) that the ``toolchain_variant`` string alone would miss. Sticky
        like ``toolchain_variant``.

        ``reviewed_commit`` is the pre-3.5.0-B8 home of the PKGBUILD review
        baseline, kept sticky so old state still reads through
        :meth:`reviewed_commit`. The gate now saves the baseline on accept
        via :meth:`set_reviewed`; no caller passes this any more.

        ``origin_pkgbase`` is the *pre-rename* pkgbase for packages built with
        the ``-sysforge`` suffix (e.g. ``"llvm"`` for an installed
        ``llvm-sysforge``). The ``pkgbase`` field then holds the renamed value.
        In ``sysforge update`` the version check correlates a renamed artifact
        back to its upstream mostly through the recorded ``pkgbuild_dir`` (which
        already points at the stock source, so source sync and the PKGBUILD
        parse resolve correctly) plus the renamed installed-name lookup for the
        installed version — ``vercmp`` is name-agnostic, so drift is detected
        regardless of the suffix. ``origin_pkgbase`` is consumed in exactly one
        place: the AUR RPC version rescue (``update_version._check_one_pkgbase``),
        where a PKGBUILD with unresolvable bash expansion needs the RPC cache
        entry, which is keyed by the stock upstream base (``llvm``) not the
        renamed one. None for un-renamed builds. Sticky like the other
        provenance fields.

        ``sandboxed`` (3.4.0-B3) is whether the build actually ran inside the
        build sandbox — the policy the invocation seam used, after the profile
        override and the stage exemption. Read by flag drift's ``sandboxed``
        sub-axis. Serialized as a native TOML bool. Sticky like the other
        provenance fields; absent on entries written before the field existed,
        which flag drift reads as "unknown, not drifted".

        ``build_inputs`` (3.2.0-F18) is the out-of-profile inputs the build
        resolved (``build_inputs.resolve_build_inputs``, serialized as
        ``KEY=value`` lines; ``""`` when none apply). Read by flag drift's
        build-inputs sub-axis. Sticky; absent on older entries, which flag
        drift reads as "unknown, not drifted".

        ``compiles`` (3.5.0-F11) is False when the PKGBUILD visibly compiles
        nothing (``pkgbuild_meta.compiles_nothing``: a prebuilt repackage), so
        its profile flags cannot reach the package and flag drift skips the
        flags comparison. Native TOML bool; sticky; absent on older entries,
        which flag drift reads as compiling.
        """
        entry: dict[str, Any] = {
            "pkgver": pkgver,
            "pkgrel": pkgrel,
            "epoch": epoch,
            "pkgbase": pkgbase,
            "pkgbuild_dir": str(pkgbuild_dir),
            "built_at": built_at or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        if build_mode is not None:
            entry["build_mode"] = build_mode
        if flags_string is not None:
            entry["flags_string"] = flags_string
        if built_upstream_commit is not None:
            entry["built_upstream_commit"] = built_upstream_commit
        # ``source``, ``owner_stage``, and ``toolchain_variant`` are sticky
        # provenance fields: once recorded by the stage that built the
        # package, they should not be erased by subsequent rebuilds that
        # don't know about them (e.g. an ``--include-stage-owned`` rebuild
        # that goes through ``sysforge update``'s call to makepkg_wrapper,
        # which inherits source from _UpdateResult but has no owner_stage
        # in scope). Preserve the prior value when the caller doesn't pass
        # one.
        prior = self._data.get(pkgname) or {}
        if source is not None:
            entry["source"] = source
        elif "source" in prior:
            entry["source"] = prior["source"]
        if owner_stage is not None:
            entry["owner_stage"] = owner_stage
        elif "owner_stage" in prior:
            entry["owner_stage"] = prior["owner_stage"]
        if toolchain_variant is not None:
            entry["toolchain_variant"] = toolchain_variant
        elif "toolchain_variant" in prior:
            entry["toolchain_variant"] = prior["toolchain_variant"]
        # ``toolchain_fingerprint`` (Q9): a finer-grained companion to
        # ``toolchain_variant`` that distinguishes a same-variant toolchain
        # rebuild (e.g. fresh PGO profdata, same soname). Sticky for the same
        # reason as the variant — a backfill rebuild that doesn't recompute it
        # must not erase it, or the entry would read as "never stamped" and be
        # exempted from the fingerprint drift rule.
        if toolchain_fingerprint is not None:
            entry["toolchain_fingerprint"] = toolchain_fingerprint
        elif "toolchain_fingerprint" in prior:
            entry["toolchain_fingerprint"] = prior["toolchain_fingerprint"]
        if reviewed_commit is not None:
            entry["reviewed_commit"] = reviewed_commit
        elif "reviewed_commit" in prior:
            entry["reviewed_commit"] = prior["reviewed_commit"]
        if origin_pkgbase is not None:
            entry["origin_pkgbase"] = origin_pkgbase
        elif "origin_pkgbase" in prior:
            entry["origin_pkgbase"] = prior["origin_pkgbase"]
        # ``sandboxed`` (3.4.0-B3): whether the build actually ran in the
        # container. Sticky like the toolchain fields: a repair/backfill caller
        # that does not know passes None and keeps the prior value.
        if sandboxed is not None:
            entry["sandboxed"] = bool(sandboxed)
        elif "sandboxed" in prior:
            entry["sandboxed"] = prior["sandboxed"]
        if build_inputs is not None:
            entry["build_inputs"] = build_inputs
        elif "build_inputs" in prior:
            entry["build_inputs"] = prior["build_inputs"]
        if compiles is not None:
            entry["compiles"] = bool(compiles)
        elif "compiles" in prior:
            entry["compiles"] = prior["compiles"]
        # build_seconds — a bounded ring (last 5 whole-second build durations,
        # newest last) serialized as a CSV string, so a per-package build-time
        # estimate can take the outlier-robust median. A None caller (backfill /
        # repair with no measured duration) preserves the existing ring; only a
        # real measurement appends. Capped at 5 → O(1) storage per entry.
        ring = [s for s in (prior.get("build_seconds", "").split(",")) if s]
        if build_seconds is not None:
            ring.append(str(int(build_seconds)))
            ring = ring[-5:]
        if ring:
            entry["build_seconds"] = ",".join(ring)
        self._data[pkgname] = entry
        # A newer build supersedes any reverted one for this name: installing
        # that stale artifact later must not roll the record back to it.
        self._drop_reverted(pkgname)
        # A successful build clears any recorded failure for this pkgbase so
        # `sysforge state failed` self-heals on the next good build.
        self._failures.pop(pkgbase, None)

    # Fields describing the build or review that happened, not the installed
    # artifact — kept by revert_record so a refused install does not erase them.
    _BUILD_FACTS = ("build_seconds", "reviewed_commit")

    def revert_record(self, pkgname: str, prior: dict | None,
                      *, artifact: str | None = None) -> None:
        """Undo a ``record()`` whose artifact pacman never installed (3.2.0-B34).

        ``makepkg_wrapper`` records at build time, before the install; when
        that install is refused, the entry would otherwise claim a version and
        flags that are not on the system. ``prior`` is the entry as it stood
        before the build (``None`` when there was none, which drops the entry).
        The build-time ring and the reviewed commit carry forward: the build
        and the review did happen.

        ``artifact`` (the refused file's name) keeps the undone entry, so that
        when a rerun reuses that artifact and it installs,
        :meth:`restore_reverted` can put the real build facts back (3.3.0-B2).
        Only an entry recorded since ``prior`` is kept: a second refusal of the
        same artifact finds the entry already reverted and must not overwrite
        what the first one stashed.
        """
        current = self._data.get(pkgname) or {}
        if artifact and current and (
            self._sans_build_facts(current) != self._sans_build_facts(prior)
        ):
            self._reverted[artifact] = {"pkgname": pkgname, **current}
        if prior is None:
            self._data.pop(pkgname, None)
            return
        entry = dict(prior)
        for key in self._BUILD_FACTS:
            if key in current:
                entry[key] = current[key]
        self._data[pkgname] = entry

    @classmethod
    def _sans_build_facts(cls, entry: dict | None) -> dict:
        """``entry`` without the fields a revert carries forward, so a reverted
        entry compares equal to the ``prior`` it was built from."""
        return {k: v for k, v in (entry or {}).items() if k not in cls._BUILD_FACTS}

    def restore_reverted(self, artifact: str) -> str | None:
        """Reinstate the entry a refused install of ``artifact`` reverted.

        Called once pacman has installed ``artifact``. Returns the restored
        pkgname, or None when nothing was stashed for it (the usual case: a
        fresh build's record was never reverted).
        """
        stashed = self._reverted.pop(artifact, None)
        if not isinstance(stashed, dict) or not stashed.get("pkgname"):
            return None
        entry = dict(stashed)
        pkgname = entry.pop("pkgname")
        self._data[pkgname] = entry
        return pkgname

    def describes(self, artifact: str) -> bool:
        """Whether a record says how the package file *artifact* was built: the
        source-build record of that name and version, or the one a refused
        install put aside for the file (4.2.0-B15)."""
        if artifact in self._reverted:
            return True
        parsed = _parse_artifact_name(artifact)
        if parsed is None:
            return False
        name, version = parsed
        entry = self._data.get(name)
        return (entry is not None and is_source_build_mode(entry.get("build_mode"))
                and _entry_version(entry) == version)

    def copy_sibling_record(self, artifact: str, pkgbase: str) -> str | None:
        """Give the installed package file *artifact* the record of a member of
        the same split package and version: one build made both (4.2.0-B15).
        Returns its name, or None when it has a record or no such member does.

        Never for ``<pkgbase>-debug``: makepkg adds that package itself, so no
        later build would refresh the copy. ``update`` could then read a stale
        ``pkgbuild_dir`` from it, or demote the whole pkgbase through it."""
        parsed = _parse_artifact_name(artifact)
        if parsed is None or self.describes(artifact):
            return None
        name, version = parsed
        if name == f"{pkgbase}-debug":
            return None
        for entry in self._data.values():
            if (entry.get("pkgbase") == pkgbase and _entry_version(entry) == version
                    and is_source_build_mode(entry.get("build_mode"))):
                self._data[name] = dict(entry)
                return name
        return None

    def _drop_reverted(self, pkgname: str) -> None:
        for artifact in [a for a, e in self._reverted.items()
                         if isinstance(e, dict) and e.get("pkgname") == pkgname]:
            del self._reverted[artifact]

    def delete(self, pkgname: str) -> bool:
        """Remove an entry by pkgname.  Returns True if it existed."""
        return self._data.pop(pkgname, None) is not None

    def reconcile_external_installs(self, external_names) -> list[str]:
        """Demote source-built entries reinstalled externally via ``pacman -S``.

        ``external_names`` is the set of packages installed by something other
        than sysforge (computed by ``install_reconcile.external_install_targets``:
        buildstate-hook targets minus sysforge's own ``pacman -U`` targets).
        Each name is resolved two ways before the lookup (3.2.0-B15), because
        the key a tracked entry lives under is often not the name pacman saw:
        through ``install_reconcile.resolve_installed_name`` for the
        ``-sysforge`` rename, then across the resolved entry's ``pkgbase``
        siblings so a split set is demoted as a unit. For each resulting entry
        currently recorded ``build_mode = "source_built"``, demote
        it to a plain ``pacman`` marker: keep the version identity
        (pkgver/pkgrel/epoch/pkgbase) but strip the source provenance
        (pkgbuild_dir, flags_string, source, built_upstream_commit,
        toolchain_variant, reviewed_commit, origin_pkgbase). This is what makes
        ``sysforge build mesa`` → ``pacman -S mesa`` stick: the next ``update``
        no longer rebuilds mesa from source.

        Demote (not delete) preserves the "build_state ⊇ ``pacman -Q``"
        invariant. **Stage-owned** entries (kernel/toolchain, carrying
        ``owner_stage``) are never auto-demoted — their lifecycle belongs to the
        owning stage. Returns the list of demoted pkgnames (caller saves).
        """
        from sysforge.primitives.install_reconcile import resolve_installed_name

        demoted: list[str] = []
        targets: set[str] = set()
        for name in external_names:
            # (a) the ``-sysforge`` rename: pacman saw the stock name, the
            # tracked key is the renamed one. ``resolve_installed_name`` is the
            # single home for that reverse lookup (via ``origin_pkgbase``).
            key = resolve_installed_name(self, name)
            entry = self._data.get(key)
            if not entry:
                continue
            targets.add(key)
            # (b) split-package siblings: conflict-mode renaming injects each
            # member's *own* stock name into provides/conflicts, so ``pacman -S
            # mesa`` displaces only ``mesa-sysforge`` — ``mesa-docs-sysforge``
            # survives, stays ``source_built``, and drags the whole pkgbase back
            # in on the next update. Demote the pkgbase as a unit, the same set
            # ``cmd_state_forget`` sweeps.
            pkgbase = entry.get("pkgbase")
            if pkgbase:
                targets |= {
                    pn for pn, e in self._data.items()
                    if e.get("pkgbase") == pkgbase
                }
        for name in sorted(targets):
            entry = self._data[name]
            if not is_source_build_mode(entry.get("build_mode")):
                continue
            if entry.get("owner_stage"):
                continue
            new_entry = {
                k: entry[k]
                for k in ("pkgver", "pkgrel", "epoch", "pkgbase")
                if k in entry
            }
            new_entry["build_mode"] = BUILD_MODE_PACMAN
            self._data[name] = new_entry
            demoted.append(name)
        return demoted

    def record_failure(self, pkgbase: str, *, error,
                       pkgver: str | None = None,
                       signature: str | None = None,
                       fix_cmd: str | None = None,
                       failed_at: str | None = None,
                       kind: str | None = None) -> None:
        """Record a build failure for ``pkgbase`` in the ``[failures]`` table.

        ``error`` is the failure message/exception (stored truncated to its
        tail). ``signature`` / ``fix_cmd`` come from postflight diagnosis
        (`build_diag`) when a known pattern matched. Overwrites any prior
        failure for the same pkgbase. ``failed_at`` defaults to now (ISO-8601).
        ``kind = "review"`` marks a package refused at the review gate rather
        than one that failed to build (3.5.0-F23); a build failure has no kind.
        Both are retried by ``sysforge build --failed``.
        """
        entry = {
            "failed_at": failed_at or _now_iso(),
            "error": _truncate_error(error),
        }
        if pkgver:
            entry["pkgver"] = pkgver
        if signature:
            entry["signature"] = signature
        if fix_cmd:
            entry["fix_cmd"] = fix_cmd
        if kind:
            entry["kind"] = kind
        self._failures[pkgbase] = entry

    def clear_failure(self, pkgbase: str) -> bool:
        """Remove a recorded failure by pkgbase.  Returns True if it existed."""
        return self._failures.pop(pkgbase, None) is not None

    def all_failures(self) -> dict[str, dict]:
        """Return all recorded failures as {pkgbase: record}."""
        return dict(self._failures)

    def set_reviewed(self, pkgbase: str, commit: str) -> None:
        """Save ``commit`` as the accepted review baseline for ``pkgbase``.

        Called by the review gate when a change is accepted (3.5.0-B8), so a
        build that later fails never re-presents the accepted diff. Kept
        through demotion: the review of the clone stays valid after a
        switch back to the stock package.
        """
        self._reviewed[pkgbase] = commit

    def reviewed_commit(self, pkgbase: str,
                        pkgnames: list[str] | tuple[str, ...] = ()) -> str | None:
        """The accepted review baseline for ``pkgbase``, or None.

        Falls back to the per-entry ``reviewed_commit`` of the first of
        ``pkgnames`` that carries one — the baseline as written before
        3.5.0-B8, which still counts until the next accept replaces it.
        """
        commit = self._reviewed.get(pkgbase)
        if commit:
            return commit
        for name in pkgnames:
            legacy = (self._data.get(name) or {}).get("reviewed_commit")
            if legacy:
                return legacy
        return None

    def sync_with_installed(self, installed: dict[str, str]) -> tuple[int, int]:
        """
        Reconcile state with `pacman -Q` output so the file is a superset of
        installed packages.

        Adds a ``build_mode = "pacman"`` entry for every installed package
        that does not already have one, with pkgver/pkgrel/epoch parsed from
        the pacman version string. Prunes entries whose pkgname is no longer
        installed — this also removes zombies left by pre-superset parser
        runs (e.g. keys containing unexpanded ``$_pkgname``).

        Returns (added, removed).
        """
        installed_names = set(installed.keys())
        existing_names = set(self._data.keys())

        removed_names = existing_names - installed_names
        for name in removed_names:
            del self._data[name]
            self._drop_reverted(name)

        added_names = installed_names - existing_names
        for name in added_names:
            epoch, pkgver, pkgrel = parse_pacman_version(installed[name])
            self._data[name] = {
                "pkgver": pkgver,
                "pkgrel": pkgrel,
                "epoch": epoch,
                "build_mode": "pacman",
            }

        return (len(added_names), len(removed_names))

    def set_build_mode(self, pkgname: str, build_mode: str) -> bool:
        """Restamp an existing entry's ``build_mode``; ``False`` if there is none.

        For a step that changes what a recorded build *is* after makepkg wrote
        its record, e.g. BOLT rewriting a packaged library (3.5.0-B31). Never
        creates an entry: a mode on a package nothing recorded would describe
        nothing. The caller saves.
        """
        entry = self._data.get(pkgname)
        if entry is None:
            return False
        entry["build_mode"] = build_mode
        return True

    def get(self, pkgname: str) -> dict | None:
        """Return build record for pkgname, or None if not recorded."""
        return self._data.get(pkgname)

    def all_packages(self) -> dict[str, dict]:
        """Return all recorded packages as {pkgname: record}."""
        return dict(self._data)

    def save(self) -> None:
        """Write current state to disk atomically (write + rename).

        Last writer wins, so an instance holding a stale copy silently rolls
        back anything another writer recorded since this one loaded. Every save
        logs who is writing (debug), and a save that is about to regress a newer
        on-disk record warns with the entries it would lose. Detection only: the
        write still goes ahead. (Added while chasing 3.2.0-B38, which proved to
        be a record never written, not one overwritten.)
        """
        writer = _writer_identity()
        _log.debug(f"build_state save by {writer}: {len(self._data)} entries")
        if self._stat_sig() != self._disk_sig:
            self._warn_lost_updates(writer)
        try:
            atomic_write.write_state(self.path, self._serialize())
        except OSError as e:
            # A RuntimeError is what the verb runner reports as one clean error
            # line; a bare OSError reached the user as a traceback (3.5.0-B135).
            raise RuntimeError(
                f"cannot write {self.path}: {e.strerror or e}") from e
        self._disk_sig = self._stat_sig()
        self._loaded_built_at = {k: _built_at(v) for k, v in self._data.items()}

    def _stat_sig(self) -> tuple[int, int, int] | None:
        """Identity of the on-disk file; the atomic rename changes the inode."""
        try:
            st = self.path.stat()
        except OSError:
            return None
        return (st.st_ino, st.st_mtime_ns, st.st_size)

    def _warn_lost_updates(self, writer: str) -> None:
        """Warn for each on-disk record this save would roll back or drop.

        An entry regresses when the disk copy was built later than the copy
        about to be written, or was added by another writer since this
        instance loaded. An entry this instance deleted on purpose compares
        against its built_at at load, so ``forget`` stays silent.
        """
        try:
            with self.path.open("rb") as f:
                disk = tomllib.load(f)
        except (OSError, tomllib.TOMLDecodeError):
            return
        disk.pop(_FAILURES_KEY, None)
        disk.pop(_REVERTED_KEY, None)
        disk.pop(_REVIEWED_KEY, None)
        lost = []
        for name, entry in sorted(disk.items()):
            disk_at = _built_at(entry)
            if name in self._data:
                mine = _built_at(self._data[name])
            elif name in self._loaded_built_at:
                mine = self._loaded_built_at[name]
            else:
                lost.append(f"{name} (added {disk_at or 'by another writer'})")
                continue
            if disk_at and (not mine or disk_at > mine):
                lost.append(f"{name} (on disk {disk_at}, writing {mine or 'none'})")
        if lost:
            _log.warn(
                f"build_state save by {writer} overwrites a stale copy: "
                f"{self.path} changed since it was loaded, and this write rolls "
                f"back {len(lost)} newer record(s): {', '.join(lost)}"
            )

    def _serialize(self) -> str:
        lines = [
            "# SysForge build state",
            "# Records per-package build metadata for use by sysforge update.",
            "",
        ]
        for pkgname, entry in sorted(self._data.items()):
            escaped = pkgname.replace("\\", "\\\\").replace('"', '\\"')
            lines.append(f'["{escaped}"]')
            for key in _ENTRY_KEYS:
                if key not in entry:
                    continue
                if isinstance(entry[key], bool):
                    # Native TOML bool: a quoted "False" reads back truthy.
                    lines.append(f"{key} = {'true' if entry[key] else 'false'}")
                    continue
                val = _toml_escape(entry[key])
                lines.append(f'{key} = "{val}"')
            lines.append("")
        if self._failures:
            lines.append("# Build failures and review refusals (kind = \"review\"); "
                         "each clears on the next successful build.")
            lines.append("")
            for pkgbase, entry in sorted(self._failures.items()):
                escaped = pkgbase.replace("\\", "\\\\").replace('"', '\\"')
                lines.append(f'[{_FAILURES_KEY}."{escaped}"]')
                for key in ("failed_at", "kind", "pkgver", "signature", "fix_cmd", "error"):
                    if key in entry:
                        val = _toml_escape(entry[key])
                        lines.append(f'{key} = "{val}"')
                lines.append("")
        if self._reverted:
            lines.append("# Builds whose install was refused, restored if the artifact installs.")
            lines.append("")
            for artifact, entry in sorted(self._reverted.items()):
                escaped = artifact.replace("\\", "\\\\").replace('"', '\\"')
                lines.append(f'[{_REVERTED_KEY}."{escaped}"]')
                for key in ("pkgname", *_ENTRY_KEYS):
                    if key in entry:
                        val = _toml_escape(entry[key])
                        lines.append(f'{key} = "{val}"')
                lines.append("")
        if self._reviewed:
            lines.append("# PKGBUILD review baseline: the source HEAD last accepted, by pkgbase.")
            lines.append(f"[{_REVIEWED_KEY}]")
            for pkgbase, commit in sorted(self._reviewed.items()):
                escaped = pkgbase.replace("\\", "\\\\").replace('"', '\\"')
                lines.append(f'"{escaped}" = "{_toml_escape(commit)}"')
            lines.append("")
        return "\n".join(lines)


def recorded_builddir(entry: dict | None) -> Path | None:
    """The ``BUILDDIR`` a recorded build used, from its ``flags_string``.

    ``flags_string`` keeps the effective makepkg.conf keys the build ran with,
    the profile's ``BUILDDIR`` among them, so a later step can find the build
    tree without re-resolving the profile (3.5.0-F7). ``None`` when the entry
    carries none (makepkg then built in the PKGBUILD dir, or the system
    ``makepkg.conf`` decided).
    """
    for line in str((entry or {}).get("flags_string", "")).splitlines():
        key, sep, value = line.partition("=")
        if sep and key.strip() == "BUILDDIR":
            value = value.strip().strip("\"'")
            if value:
                return Path(os.path.expandvars(value)).expanduser()
    return None


def _built_at(entry) -> str:
    """An entry's built_at, or "" (ISO-8601 UTC strings compare in order)."""
    return entry.get("built_at", "") if isinstance(entry, dict) else ""


def _writer_identity() -> str:
    """``pid=… argv=… at file:line in func`` for the code that called save()."""
    here = Path(__file__).resolve()
    site = "?"
    for frame in reversed(traceback.extract_stack()[:-1]):
        caller = Path(frame.filename).resolve()
        if caller != here:
            site = f"{caller.name}:{frame.lineno} in {frame.name}"
            break
    argv = " ".join(sys.argv[1:]) or "-"
    return f"pid={os.getpid()} argv=[{argv}] at {site}"

# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""
toolchain/config.py — toolchain.toml parsed once, into a typed shape.

``ToolchainConfig.from_toml`` is the single place where toolchain.toml's raw
dict becomes values the rest of the package uses: defaults applied, lists
normalised, unknown training-corpus entries rejected. Before 3.2.0-F6 the stage
carried 27 ``cfg.get(...)`` calls, so a mistyped key surfaced as a ``None``
deep inside a gate rather than as an error at stage entry, and each consumer
re-derived the same defaults.

The dataclass is frozen: a stage's configuration is decided at entry and does
not drift mid-run. TOML keys are unchanged — this is the in-process
representation only.
"""
import tomllib
from dataclasses import dataclass, field, replace
from pathlib import Path

from sysforge.primitives.paths import TOOLCHAIN_PATH  # noqa: F401 — re-exported
from sysforge.primitives.paths import resolve_packages_path

from sysforge.pipeline.stages.toolchain import constants

from sysforge.primitives import config as prim_config
from sysforge.primitives.deprecations import warn_used
from sysforge import log

_log = log.get_logger("TOOLCHAIN")


# ---------------------------------------------------------------------------
# Config loading
# ---------------------------------------------------------------------------


def load_toolchain_config() -> dict | None:
    """
    Load toolchain.toml. Returns None if absent (stage is a no-op).
    Raises RuntimeError on TOML parse failure.
    """
    if not TOOLCHAIN_PATH.exists():
        return None
    try:
        with TOOLCHAIN_PATH.open("rb") as f:
            return tomllib.load(f)
    except Exception as e:
        raise RuntimeError(
            f"[TOOLCHAIN] Failed to parse {TOOLCHAIN_PATH}: {e}"
        ) from None


def resolve_packages_repo_mode(config: dict) -> str:
    """Read packages.toml ``[build] repo_mode`` (the single read chokepoint).

    Returns ``"pacman"`` or ``"build_from_source"`` via
    :func:`config.resolve_repo_mode`. A missing/unreadable packages.toml falls
    back to the documented default (``"pacman"``) — that is the correct default
    for the repo-install branch (install the stock LLVM suite rather than build).
    """
    try:
        path = resolve_packages_path(config)
        with path.open("rb") as f:
            data = tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError):
        return prim_config.REPO_MODE_PACMAN
    return prim_config.resolve_repo_mode(data.get("build", {}))


def package_lists(tcfg: dict) -> tuple[list[str], list[str], list[str]]:
    """
    Return (pgo_pkgs, non_pgo_pkgs, lib32_pkgs) for the LLVM toolchain build.

    Only called on the LLVM path — the GCC path short-circuits to register
    system gcc paths without building anything (stock `gcc`/`gcc-libs` from
    pacman/base-devel provide the runtime).
    """
    pkgs_cfg = tcfg.get("packages", {})
    pgo_pkgs = pkgs_cfg.get("pgo", constants.DEFAULT_LLVM_PGO)
    non_pgo_pkgs = pkgs_cfg.get("non_pgo", constants.DEFAULT_LLVM_NON_PGO)
    lib32_pkgs = pkgs_cfg.get("lib32", constants.DEFAULT_LLVM_LIB32)
    return pgo_pkgs, non_pgo_pkgs, lib32_pkgs


SONAME_MODES = ("prompt", "auto", "off")


REUSE_DEP_MATCH_MODES = ("strict", "loose")


def _reuse_dep_match(raw) -> str:
    """Validate ``reuse_dep_match`` (4.0.1-F4), warning rather than failing.

    An unrecognised value falls back to ``"strict"``: the mode that can only
    over-invalidate, never reuse a build a dependency change reached.
    """
    if raw is None or raw == "":
        return "strict"
    mode = str(raw)
    if mode not in REUSE_DEP_MATCH_MODES:
        _log.warn(
            f"Unknown reuse_dep_match={mode!r} in toolchain.toml; "
            f"using 'strict' (known: {', '.join(REUSE_DEP_MATCH_MODES)})",
        )
        return "strict"
    return mode


def _soname_mode(raw) -> str:
    """Validate ``rebuild_soname_consumers``, warning rather than failing.

    An unrecognised value falls back to ``"prompt"`` — the mode that never
    silently breaks the system — because a typo in an advisory knob should not
    abort a toolchain build. Warning at parse time is the improvement: before
    3.2.0-F6 an unknown value simply matched none of the gate's branches and
    took the prompt path with nothing said.
    """
    if raw is None or raw == "":
        return "prompt"
    mode = str(raw)
    if mode not in SONAME_MODES:
        _log.warn(
            f"Unknown rebuild_soname_consumers={mode!r} in toolchain.toml; "
            f"using 'prompt' (known: {', '.join(SONAME_MODES)})",
        )
        return "prompt"
    return mode


def _bench_table(raw) -> tuple[tuple[str, ...], bool]:
    """Validate ``[bench]`` into ``(corpus, after_build)``, warning rather than failing.

    ``[bench]`` configures no build, yet every verb that loads toolchain.toml
    parses it, so a typo here must not abort ``run toolchain`` or ``state
    profiles`` (3.4.0-B17). A malformed table or ``corpus`` falls back to the
    built-in workload, the same warn-and-default shape as ``_soname_mode``.
    """
    if raw is None:
        return (), False
    if not isinstance(raw, dict):
        _log.warn("[bench] in toolchain.toml is not a table; using the built-in workload")
        return (), False
    corpus = raw.get("corpus", [])
    if isinstance(corpus, str):
        corpus = [corpus]
    if not isinstance(corpus, list) or not all(isinstance(c, str) for c in corpus):
        _log.warn(
            f"[bench] corpus={corpus!r} in toolchain.toml is not a path or list of "
            "paths; using the built-in workload",
        )
        corpus = []
    return tuple(corpus), bool(raw.get("after_build", False))


# Known training-corpus members. "llvm" is the implicit base — the 4-pass build
# compiles LLVM's own source regardless, so listing it is a no-op. Extra members
# (currently only "mesa") are compiled by the instrumented stage1 clang during
# Pass 3 *purely to enrich clang.profdata* with non-LLVM codegen patterns; they
# are never installed and never become -fprofile-use targets (the profile stays
# clang-keyed). See DESIGN.md §Flag/Profile System (training corpus).
_KNOWN_CORPUS = frozenset({"llvm", "mesa"})

# toolchain.toml tables that configure no build, so the Pass-4 reuse digest
# skips them (``ToolchainConfig.reuse_digest_raw``).
_NON_BUILD_TABLES = frozenset({"bench"})
_DEFAULT_TRAINING_CORPUS = ["llvm"]


def resolve_training_corpus(tcfg: dict) -> list[str]:
    """Return the *extra* (non-llvm) training-corpus package names, ordered.

    Reads ``[packages] training_corpus`` (default ``["llvm"]``). "llvm" is the
    implicit base and is stripped from the result; unknown members are warned
    and dropped; duplicates are collapsed. The returned list is exactly what
    Pass 3 additionally compiles with the instrumented stage1 clang so their
    codegen lands in ``clang.profdata``. An empty list means "LLVM self-build
    only" — the historical behaviour.
    """
    raw = tcfg.get("packages", {}).get("training_corpus", _DEFAULT_TRAINING_CORPUS)
    if isinstance(raw, str):
        raw = [raw]
    extras: list[str] = []
    for name in raw:
        if name == "llvm":
            continue  # implicit base; not an "extra"
        if name not in _KNOWN_CORPUS:
            _log.warn(
                f"[PGO] Unknown training_corpus member {name!r}; ignoring "
                f"(known: {', '.join(sorted(_KNOWN_CORPUS))})",
            )
            continue
        if name not in extras:
            extras.append(name)
    return extras


def bolt_config(tcfg: dict) -> dict:
    """Return the ``[bolt]`` config with defaults applied (LLVM/PGO path).

    Keys: ``enabled`` (default false — opt-in; BOLT libclang-cpp inside the
    llvm build), ``libllvm`` (also BOLT libLLVM.so, default false — every
    libLLVM consumer loads it), ``training_workload`` (path to a .cpp compiled
    to collect the profile; empty → a sample of the tree's own compile
    commands). One read home so the Pass-4 emit-relocs gate and the in-build
    BOLT step (3.5.0-F3) agree on the same flags.
    """
    bcfg = tcfg.get("bolt", {}) or {}
    return {
        "enabled": bool(bcfg.get("enabled", False)),
        "libllvm": bool(bcfg.get("libllvm", False)),
        "training_workload": str(bcfg.get("training_workload", "") or ""),
    }


# ---------------------------------------------------------------------------
# Typed config (3.2.0-F6)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class BoltConfig:
    """The ``[bolt]`` section — opt-in BOLT of the llvm build tree (3.5.0-F3).

    ``libllvm`` defaults off separately from ``enabled`` because every libLLVM
    consumer on the system loads ``libLLVM.so``, while ``libclang-cpp.so`` only
    serves clang: a user opting into the latter has not opted into the former.
    """

    enabled: bool = False
    libllvm: bool = False
    training_workload: str = ""


@dataclass(frozen=True)
class ToolchainConfig:
    """toolchain.toml, parsed once at stage entry.

    Frozen because a stage's configuration is decided before it starts and must
    not drift mid-run — with a dict, any consumer could have written back into
    it. The TOML key names are unchanged; this is the in-process representation.

    Every default lives here, exactly once. That is the point: the same key used
    to be defaulted independently at each read site, and the defaults had
    already diverged — ``compiler`` fell back to ``"gcc"`` in the stage body and
    to ``"llvm"`` in the Gate-1 sentinel, so a config with no ``compiler`` key
    got a sentinel stamped with the wrong toolchain.

    ``raw`` is the undecoded dict, kept for exactly two consumers, both of which
    take the whole table by design:

    * ``makepkg_pgo.resolve_pgo_store(raw)`` — the pgo_store resolver is shared
      with the wrapper's orphan-profraw guard and owns its own precedence
      (config > ``SYSFORGE_PGO_STORE`` > ``/var/cache``);
    * the Pass-4 reuse ``config_digest``, which hashes the toolchain settings
      wholesale through :attr:`reuse_digest_raw`. It must keep hashing the raw
      table — hashing a field list instead would change every existing cache
      key and silently invalidate every user's reuse cache. The one exclusion
      is ``[bench]`` (3.4.0-F6), which tunes a read-only verb and never reaches
      a build: editing it must not cost an LLVM rebuild, and a config without
      it hashes byte-identically to before.
    """

    raw: dict = field(default_factory=dict, repr=False)

    enabled: bool = False
    compiler: str = "gcc"
    pgo: bool = True
    skip_build: bool = False
    reuse_unchanged: bool = False
    # How a Pass-4 fingerprint keys an external build dependency (4.0.1-F4):
    # "strict" = its exact pkgver-pkgrel; "loose" = its soname provides when it
    # has any (a same-soname patch release still hits), else its version.
    reuse_dep_match: str = "strict"
    drift_detect: str = "fingerprint"
    # Build the Sphinx man pages into the PGO toolchain's Pass-4a packages
    # (4.0.0-F3). Off: clang, llvm, lld, lldb and polly install without them.
    # Package contents, not codegen: no flag-drift input, though it enters the
    # Pass-4 config_digest through the raw table like any key.
    build_docs: bool = False

    # Gate 1
    require_multilib: bool = True
    min_build_free_gb: float = 40.0
    # Three-valued mode, not a flag: "prompt" (default) | "auto" | "off".
    # A CLI flag still outranks it; the default lives here so the gate does
    # not carry its own fallback.
    rebuild_soname_consumers: str = "prompt"

    # Staging prefixes for the multi-pass build
    staging1: Path = Path(constants.DEFAULT_STAGING_1)
    staging: Path = Path(constants.DEFAULT_STAGING)
    staging3: Path = Path(constants.DEFAULT_STAGING_3)

    # [packages]
    pgo_pkgs: tuple[str, ...] = ()
    non_pgo_pkgs: tuple[str, ...] = ()
    lib32_pkgs: tuple[str, ...] = ()
    training_corpus: tuple[str, ...] = ()

    bolt: BoltConfig = field(default_factory=BoltConfig)

    # [bench] (3.4.0-F6): held-out workload for `sysforge bench toolchain`;
    # empty → the bench's built-in TUs (primitives/bench_workload.py).
    bench_corpus: tuple[str, ...] = ()
    # [bench] after_build (3.4.0-F11): run the bench once a from-source build is
    # installed and Gate-3-verified; off → the stage only prints a hint.
    bench_after_build: bool = False

    # Settings this run's CLI decided (4.0.1-F2), flag spelling by field:
    # {"bolt": "--no-bolt", ...}. The plan rows name the flag instead of the key.
    run_flags: tuple[tuple[str, str], ...] = ()

    def decided_by(self, name: str, key: str) -> str:
        """The flag that set ``name`` this run, else its config ``key``."""
        return dict(self.run_flags).get(name, key)

    def with_run_overrides(self, options) -> "ToolchainConfig":
        """Apply ``run toolchain --[no-]bolt/--[no-]docs/--[no-]bench`` (4.0.1-F2).

        ``raw`` is rewritten too, not only the field: the Pass-4 reuse
        ``config_digest`` hashes the raw table, and a ``--bolt`` 4a (linked with
        ``--emit-relocs``) or a ``--docs`` one is a different build, so it must
        never share a cache entry with the config's. ``--bench`` lands in
        ``[bench]``, which the digest skips, like the key.
        """
        import copy
        overrides = (
            ("bolt", getattr(options, "bolt", None), ("bolt", "enabled")),
            ("build_docs", getattr(options, "build_docs", None), (None, "build_docs")),
            ("bench_after_build", getattr(options, "bench_after_build", None),
             ("bench", "after_build")),
        )
        flags = {"bolt": "bolt", "build_docs": "docs", "bench_after_build": "bench"}
        raw = copy.deepcopy(self.raw)
        changes: dict = {}
        run_flags = []
        for name, value, (table, key) in overrides:
            if value is None:
                continue
            value = bool(value)
            run_flags.append((name, f"--{'' if value else 'no-'}{flags[name]}"))
            if table is None:
                raw[key] = value
            else:
                section = raw.get(table)
                raw[table] = {**(section if isinstance(section, dict) else {}), key: value}
            if name == "bolt":
                changes["bolt"] = replace(self.bolt, enabled=value)
            else:
                changes[name] = value
        if not run_flags:
            return self
        return replace(self, raw=raw, run_flags=tuple(run_flags), **changes)

    @property
    def reuse_digest_raw(self) -> dict:
        """``raw`` minus the tables that never reach a build (``[bench]``)."""
        return {k: v for k, v in self.raw.items() if k not in _NON_BUILD_TABLES}

    @property
    def pgo_enabled(self) -> bool:
        """``pgo`` is only meaningful on the LLVM path.

        The GCC path never builds anything, so ``pgo = true`` there is not an
        error to reject but a setting with nothing to apply to. Deriving it here
        rather than at each use is what stops one call site from reading the raw
        ``pgo`` flag and concluding a gcc run is a PGO run.
        """
        return bool(self.pgo) if self.compiler == "llvm" else False

    def asks_for_pgo(self, options) -> bool:
        """Whether the user asked for the PGO build, not just left ``pgo`` unset.

        ``--bolt`` and the flags that retrain or reuse a PGO build count as
        asking, like the key.
        """
        return "pgo" in self.raw or any(
            getattr(options, f, None)
            for f in ("rebuild_profdata", "bolt", "bolt_only", "install_only"))

    @classmethod
    def from_toml(cls, data: dict | None) -> "ToolchainConfig | None":
        """Build the typed config from toolchain.toml's parsed dict.

        Returns ``None`` for ``None`` (no toolchain.toml — the stage is a clean
        no-op), so the caller's absent-file branch is unchanged.
        """
        if data is None:
            return None
        pkgs = data.get("packages", {}) or {}
        bcfg = bolt_config(data)
        corpus, after_build = _bench_table(data.get("bench"))
        return cls(
            raw=data,
            enabled=bool(data.get("enabled", False)),
            compiler=str(data.get("compiler", "gcc")),
            pgo=bool(data.get("pgo", True)),
            skip_build=bool(data.get("skip_build", False)),
            reuse_unchanged=bool(data.get("reuse_unchanged", False)),
            reuse_dep_match=_reuse_dep_match(data.get("reuse_dep_match")),
            drift_detect=str(data.get("drift_detect", "fingerprint")),
            build_docs=bool(data.get("build_docs", False)),
            require_multilib=bool(data.get("require_multilib", True)),
            min_build_free_gb=float(data.get("min_build_free_gb", 40)),
            rebuild_soname_consumers=_soname_mode(data.get("rebuild_soname_consumers")),
            staging1=Path(data.get("pgo_staging1", constants.DEFAULT_STAGING_1)),
            staging=Path(data.get("pgo_staging", constants.DEFAULT_STAGING)),
            staging3=Path(data.get("pgo_staging3", constants.DEFAULT_STAGING_3)),
            pgo_pkgs=tuple(pkgs.get("pgo", constants.DEFAULT_LLVM_PGO)),
            non_pgo_pkgs=tuple(pkgs.get("non_pgo", constants.DEFAULT_LLVM_NON_PGO)),
            lib32_pkgs=tuple(pkgs.get("lib32", constants.DEFAULT_LLVM_LIB32)),
            training_corpus=tuple(resolve_training_corpus(data)),
            bolt=BoltConfig(**bcfg),
            bench_corpus=corpus,
            bench_after_build=after_build,
        )


def warn_deprecated_flags(options) -> None:
    """Warn for each ``run toolchain`` flag that goes with the PGO build (4.0.1-F7).

    Either spelling of a tristate flag warns: the flag itself is removed.
    """
    if getattr(options, "rebuild_profdata", False):
        warn_used("run toolchain --rebuild-profdata")
    if getattr(options, "reuse_built", None) is not None:
        warn_used("run toolchain --reuse-built")
    if getattr(options, "bolt", None) is not None:
        warn_used("run toolchain --bolt")
    if getattr(options, "build_docs", None) is not None:
        warn_used("run toolchain --docs")
    if getattr(options, "bolt_only", False):
        warn_used("run toolchain --bolt-only")
    if getattr(options, "install_only", False):
        warn_used("run toolchain --install-only")


def warn_deprecated_keys(tcfg: ToolchainConfig) -> None:
    """Warn for the config behind a PGO toolchain build (4.0.1-F7).

    Called once a run is known to take the PGO path, so a config with
    ``pgo = false`` stays quiet whatever else it still sets. An unset ``pgo``
    that takes the path (a saved profile to reuse) warns like ``pgo = true``.
    A setting this run's flag decided is named by the flag's own warning.
    """
    raw, by_flag = tcfg.raw, dict(tcfg.run_flags)
    warn_used("toolchain.pgo")
    if "pgo_store" in raw:
        warn_used("toolchain.pgo_store")
    if any(k in raw for k in ("pgo_staging", "pgo_staging1", "pgo_staging3")):
        warn_used("toolchain.pgo_staging")
    if tcfg.bolt.enabled and "bolt" not in by_flag:
        warn_used("toolchain.bolt")
    if tcfg.build_docs and "build_docs" not in by_flag:
        warn_used("toolchain.build_docs")
    if "training_corpus" in (raw.get("packages") or {}):
        warn_used("toolchain.training_corpus")
    if tcfg.reuse_unchanged:
        warn_used("toolchain.reuse_unchanged")
    if "reuse_dep_match" in raw:
        warn_used("toolchain.reuse_dep_match")


def load() -> "ToolchainConfig | None":
    """Read toolchain.toml and return it typed — the stage's entry point.

    ``load_toolchain_config`` remains as the raw-dict reader beneath this, since
    the parse-failure message and the absent-file contract belong there.
    """
    return ToolchainConfig.from_toml(load_toolchain_config())

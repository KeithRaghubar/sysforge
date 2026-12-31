# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""
toolchain/config.py — toolchain.toml parsed once, into a typed shape.

``ToolchainConfig.from_toml`` is the single place where toolchain.toml's raw
dict becomes values the rest of the package uses: defaults applied, lists
normalised. Before 3.2.0-F6 the stage
carried 27 ``cfg.get(...)`` calls, so a mistyped key surfaced as a ``None``
deep inside a gate rather than as an error at stage entry, and each consumer
re-derived the same defaults.

The dataclass is frozen: a stage's configuration is decided at entry and does
not drift mid-run. TOML keys are unchanged — this is the in-process
representation only.
"""
import tomllib
from dataclasses import dataclass, replace

from sysforge.primitives.paths import TOOLCHAIN_PATH  # noqa: F401 — re-exported
from sysforge.primitives.paths import resolve_packages_path

from sysforge.pipeline.stages.toolchain import constants

from sysforge.primitives import config as prim_config
from sysforge.primitives import config_schema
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


def package_lists(tcfg: dict) -> tuple[list[str], list[str]]:
    """``(suite, lib32)``: the packages the stage installs or builds."""
    pkgs = tcfg.get("packages", {}) or {}
    return (list(dict.fromkeys(pkgs.get("suite", constants.DEFAULT_LLVM_SUITE))),
            list(pkgs.get("lib32", constants.DEFAULT_LLVM_LIB32)))


SONAME_MODES = ("prompt", "auto", "off")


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


# ---------------------------------------------------------------------------
# Typed config (3.2.0-F6)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ToolchainConfig:
    """toolchain.toml, parsed once at stage entry.

    Frozen because a stage's configuration is decided before it starts and must
    not drift mid-run — with a dict, any consumer could have written back into
    it.

    Every default lives here, exactly once. That is the point: the same key used
    to be defaulted independently at each read site, and the defaults had
    already diverged — ``compiler`` fell back to ``"gcc"`` in the stage body and
    to ``"llvm"`` in the Gate-1 sentinel, so a config with no ``compiler`` key
    got a sentinel stamped with the wrong toolchain.
    """

    enabled: bool = False
    compiler: str = "gcc"
    skip_build: bool = False
    drift_detect: str = "fingerprint"

    # Gate 1
    require_multilib: bool = True
    min_build_free_gb: float = 40.0
    # Three-valued mode, not a flag: "prompt" (default) | "auto" | "off".
    # A CLI flag still outranks it; the default lives here so the gate does
    # not carry its own fallback.
    rebuild_soname_consumers: str = "prompt"

    # [packages]
    suite: tuple[str, ...] = ()
    lib32_pkgs: tuple[str, ...] = ()

    # [bench] (3.4.0-F6): held-out workload for `sysforge bench toolchain`;
    # empty → the bench's built-in TUs (primitives/bench_workload.py).
    bench_corpus: tuple[str, ...] = ()
    # [bench] after_build (3.4.0-F11): run the bench once a from-source build is
    # installed and Gate-3-verified; off → the stage only prints a hint.
    bench_after_build: bool = False
    # The flag that set bench_after_build this run (4.0.1-F2), for the plan row.
    bench_flag: str = ""

    # Keys the file still sets that no longer do anything (4.0.1-F8).
    retired_keys: tuple[str, ...] = ()
    # The old package lists, when no `suite` replaces them (4.3.0-F1).
    unmerged_keys: tuple[str, ...] = ()

    @property
    def packages(self) -> tuple[str, ...]:
        """Every package the stage manages: the suite, then lib32."""
        return tuple(dict.fromkeys((*self.suite, *self.lib32_pkgs)))

    def with_run_overrides(self, options) -> "ToolchainConfig":
        """Apply ``run toolchain --[no-]bench`` (4.0.1-F2)."""
        value = getattr(options, "bench_after_build", None)
        if value is None:
            return self
        return replace(self, bench_after_build=bool(value),
                       bench_flag="--bench" if value else "--no-bench")

    @classmethod
    def from_toml(cls, data: dict | None) -> "ToolchainConfig | None":
        """Build the typed config from toolchain.toml's parsed dict.

        Returns ``None`` for ``None`` (no toolchain.toml — the stage is a clean
        no-op), so the caller's absent-file branch is unchanged.
        """
        if data is None:
            return None
        suite, lib32 = package_lists(data)
        corpus, after_build = _bench_table(data.get("bench"))
        unmerged = config_schema.unmerged_keys_in("toolchain.toml", data)
        return cls(
            enabled=bool(data.get("enabled", False)),
            compiler=str(data.get("compiler", "gcc")),
            skip_build=bool(data.get("skip_build", False)),
            drift_detect=str(data.get("drift_detect", "fingerprint")),
            require_multilib=bool(data.get("require_multilib", True)),
            min_build_free_gb=float(data.get("min_build_free_gb", 40)),
            rebuild_soname_consumers=_soname_mode(data.get("rebuild_soname_consumers")),
            suite=tuple(suite),
            lib32_pkgs=tuple(lib32),
            bench_corpus=corpus,
            bench_after_build=after_build,
            retired_keys=tuple(k for k in config_schema.retired_keys_in("toolchain.toml", data)
                               if k not in unmerged),
            unmerged_keys=unmerged,
        )


def warn_retired_keys(tcfg: ToolchainConfig) -> None:
    """Say which settings of the removed PGO build this file still has.

    ``pgo = true`` used to mean an hours-long build of the user's own clang; a
    run that installs the repos' instead must not leave them guessing why.
    """
    if tcfg.retired_keys:
        # ui(), not warn(), which a default run hides: it is why this run did
        # something else than the file asks for.
        _log.ui(f"toolchain.toml still sets {', '.join(tcfg.retired_keys)}, which do "
                "nothing since 5.0.0: the PGO and BOLT toolchain build was removed. "
                "Drop them with: sysforge config clean")


def require_merged_lists(tcfg: ToolchainConfig) -> None:
    """Refuse a file that still sets the old package lists.

    Ignoring them would install the whole default suite for someone who had
    shortened it.
    """
    if tcfg.unmerged_keys:
        raise RuntimeError(
            f"toolchain.toml sets {' and '.join(tcfg.unmerged_keys)}: 5.0.0 made the package "
            "lists one, `suite`. Join them with: sysforge config clean")


def load() -> "ToolchainConfig | None":
    """Read toolchain.toml and return it typed — the stage's entry point.

    ``load_toolchain_config`` remains as the raw-dict reader beneath this, since
    the parse-failure message and the absent-file contract belong there.
    """
    return ToolchainConfig.from_toml(load_toolchain_config())

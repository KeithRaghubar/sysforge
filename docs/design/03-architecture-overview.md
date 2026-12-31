## Architecture Overview

Four layers:

```
┌─────────────────────────────────────────┐
│  Config                                 │
│  TOML profiles + hardware overlays      │
├─────────────────────────────────────────┤
│  Pipeline                               │
│  Python DAG orchestrator                │
│  checkpoint/resume across stages        │
├─────────────────────────────────────────┤
│  Build                                  │
│  makepkg wrapper (per-package           │
│  lifecycle), AUR dependency builds      │
├─────────────────────────────────────────┤
│  Primitives                             │
│  PKGBUILD parser, makepkg invocation,   │
│  dep analysis, flag extraction          │
└─────────────────────────────────────────┘
```

**Layers are not levels.** The layers say which code may import which; the levels of use (§Philosophy) say what a user must have done first. All four layers serve level 3. Level 1 enters at the bottom: pacman runs `tools/pacman-hook-helper.sh`, which calls `primitives/linkage.py` directly, with no CLI, verb, config or pipeline. Level 2 is verbs over primitives, plus the build layer for a rebuild on the shipped profiles. A level 1 or 2 path that needs `pipeline/`, a completed stage or a setting the user must write breaks the level rule even when the import is legal.

**The build layer** (`sysforge/build/`, `3.2.0-F4`) holds the code that *coordinates* many primitives to build one package: `makepkg_wrapper` (prepare, invoke, artifact discovery, build-state recording, install; thirty sysforge imports and three reaches into pipeline state when it lived in `primitives/`) and `aur_deps.build_resolved_deps` (building the resolved AUR graph, split from `primitives/aur_resolve`, which keeps the leaf work of *resolving* it). It sits above primitives and below the verbs, `build_core` and the pipeline stages. `primitives/` must not import it, with the same guard and shrinking-allowlist rule as `sysforge.pipeline`/`sysforge.ui` (`tests/test_module_layering.py`). The move left no re-export shim in `primitives/`, because a shim would itself be the forbidden upward import. The helpers primitives needed from the wrapper were already defined in their own primitive homes (`makepkg_artifacts._parse_built_pkg_filename`, `profile_store.load_toolchain_cfg`), so those callers now import them there. `build_core.py` stays a top-level module beside the layer; `BuildOptions` remains the single argument surface and `build_core.build_and_install` the sole package-loop caller.

**Import direction:** `cli.py` → `verbs/registry.py` + `verbs/runner.py` → command modules (`update/command.py`, `packages_cmd.py`, `resolve.py`, …) → `primitives/*`. Each command module defines a `*Verb(Verb)` subclass, including its argparse surface, alongside its existing helpers; the registry assembles the parser from them and the runner dispatches uniformly across them. No command module imports from another command module — shared operations live in `verbs/shared.py`, and `tests/test_module_layering.py` enforces the rule rather than leaving it to convention (3.2.0-F8). See [CLI Verb Framework](#cli-verb-framework).

### Module & function decomposition

SysForge has no line-count lint for functions or modules; decomposition is
driven by **ownership and reuse**, not size. The governing rule is *one home per
concern*: a given decision (a path, a detection, an injection, a gate) is
computed in exactly one place, and every caller routes through it. The standing
list of these single-home invariants lives in `sysforge/CLAUDE.md` (the
lazily-loaded code-seam fragment: one-home invariants + the toolchain/kernel
deep invariants; the root `CLAUDE.md` carries only always-on process
conventions); this section is the *rubric* behind them — when to extract, and where the extracted code belongs.

**Promote logic to a `primitives/` function when** any of:

- **A second caller appears.** The moment two command modules (or a command
  module and a stage) need the same decision, it moves to `primitives/` — never
  copied. Two command modules must not import each other (above), so a shared
  primitive is the *only* way for them to share logic.
- **It is a policy-free fact.** Pure derivations — "which LLVM targets does this
  GPU need", "is this a musl-static build", "what is `PKGDEST`" — belong in a
  primitive that does guarded reads and degrades to a safe default rather than
  raising. The *stage/verb* owns the abort/warn/prompt policy; the primitive
  owns the facts. (`toolchain_safety.py`, `kernel_safety.py`, `flag_drift.py`,
  and the `pacman.get_*` path resolvers are the model — pure, never log.)
- **It guards an invariant a test must pin independently.** If a regression test
  needs to assert the behaviour in isolation (e.g. the lib32 flag scrub, the
  cmake-anchor finder), it wants a named, importable seam.

**Keep logic inline in the command module / stage when** it is policy
(sequencing gates, deciding to prompt vs abort), it has exactly one caller and
no test needs it in isolation, or extracting it would only relocate a single
straight-line block without removing duplication. Premature extraction that adds
an indirection with one caller is churn, not decomposition.

**Splitting an existing function** is warranted when a distinct, separately
*testable* responsibility is buried inside it (the classic "this 200-line
function has a 30-line pure sub-computation a test keeps reaching into via
monkeypatch"), or when two callers want different *prefixes/suffixes* around a
shared middle. Splitting purely to hit a line target is not — a long but linear,
single-responsibility function (a stage's gate sequence, a PKGBUILD render) is
more readable whole than fragmented across helpers that are each called once.

**Where extracted code lands:** a cross-cutting fact or operation → `primitives/`
(its own module if it owns a subsystem — `package_pgo.py`, `profile_store.py`, `kernel_fdo.py`
— else an existing cohesive one); verb-specific orchestration → the command
module or `pipeline/stages/`; never a "utils" grab-bag. When adding a new
single-home concern, record it in `sysforge/CLAUDE.md` so the invariant is
discoverable, and cross-reference the owning DESIGN.md section. Cited
paths/symbols are kept fresh by the `check_standards` `claude_md` group.

---


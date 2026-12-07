# SysForge Roadmap

Planned features and changes. This is the single tracked home for
forward-looking work; **`DESIGN.md` describes only implemented design** and
never carries roadmap IDs.

**Purposely-excluded and abandoned ideas live in
[`docs/ROADMAP-ABANDONED.md`](docs/ROADMAP-ABANDONED.md)**, together with their
rationale and reopen conditions. That file is history rather than backlog, but
its IDs remain part of this file's ID namespace — see `## ID scheme`.

**Shipped work is not recorded here** — it lives in `docs/release-notes/` and git
history (the commit that lands an item is its record).

## ID scheme

IDs are `<version>-<TYPE><n>`, e.g. `1.2.0-F1` (feature), `1.2.0-B1` (bug),
`1.2.0-Q1` (open question), `1.2.0-STD1` (standards), `1.2.0-DOC1` (user-facing
documentation), `1.2.0-DEV1` (contributor-only work). The version prefix is the
current `pyproject.toml` version. The per-type counter **resets to 1 only on a
major or minor version bump** (`X.Y.Z` → `(X+1).0.0` / `X.(Y+1).0`), never on a
patch bump — i.e. the counter is scoped to the minor-release cycle and stays
monotonic across patch releases within it. The version prefix keeps IDs globally
unique and records the cycle an item originated in. An item still open at release
time keeps its existing ID
(it records the cycle the item originated in, not its target). IDs appear only here,
in `docs/ROADMAP-ABANDONED.md`, and in release notes.

**Those three files are one ID namespace.** An abandoned ID stays spent — it is
never reissued — so `make next-id` reads all three, and `make check-standards`
rejects an ID listed both here and in `docs/ROADMAP-ABANDONED.md`.

**Never hand-pick an ID — derive it.** The open items above keep their origin-cycle
prefixes, so eyeballing a neighbour gives the wrong cycle (and the wrong counter)
right after a release. Run `make next-id TYPE=F` (or `B`/`DEV`/`DOC`/`Q`/`STD`) — it reads the
current `pyproject.toml` version, scopes to that cycle's counter, and prints the next
free ID (e.g. `2.4.0-F1`). `make check-standards` also flags collisions and
active-cycle sequence gaps.

Within each subsection, entries are kept in **ascending ID order** (by type
counter, then version) — sort on every add so the list stays scannable. Every
entry opens `- **`<ID>` — <title sentence>.**` and is separated from its
neighbour by a `---` rule, so a single item is readable on its own rather than
running into the next one. `docs/release-notes/` entries use the same two rules.

**`DOC` covers user-facing documentation only** — guides under `docs/guides/`, concept
pages under `docs/concepts/`, `README.md`, the man page, and the comments in shipped config files
(`etc/sysforge/*.toml`) — so doc work stays visible in release notes without
being forced into `F` or `B`. A `DOC` entry always lands under `## Changed`: the
section drives the derived SemVer bump, and documentation changes no API (a
`DOC` under `## Added` would demand a minor release). `make check-standards`
enforces this. Internal docs (`docs/design/`, `CLAUDE.md`, this file) get no ID,
and wrong `--help`/man output is a `B`, since it is CLI behaviour.

**`DEV` covers contributor-only work** — a fix or feature that touches only
`tests/`, `tools/`, the `Makefile`, `.claude/` or dev-only docs (`tools/vm/README.md`
and the like). Anything under `sysforge/` or a shipped file stays `B`/`F` even when a
dev problem prompted it, and changing a *rule* (a standards row, a process
convention) stays `STD`. A `DEV` item files its release-note entry under
`## Changed` only, like `DOC`: it changes no API, and the section drives the derived
SemVer bump, so it may only ever imply a patch (`3.4.0-STD1`; until then `DEV` filed
no entry, and those items' squash-commit subjects remain their only record, which
`make next-id` and the gap check still read). `make check-standards` rejects a
`DEV`-filed entry under any other section.

**Open questions (`Q`) must be resolved before any implementation.** A `Q`
entry is undecided by definition; investigation/spikes to inform the decision
are fine, but before writing production code the question must first be either
**promoted** to a proper `F`/`B`/`STD`/`DOC`/`DEV` entry (which then follows the normal
landing flow) or moved to `docs/ROADMAP-ABANDONED.md` with a rationale. Never
implement straight off a `Q`.

## Priority, effort & bump tags

Every **Planned** entry ends with a machine-readable tag of the form
`*Priority: <level> · Effort: <size> · Bump: <kind>* — <rationale>`:

- **Priority** ∈ `low` / `med` / `high` — impact *within this backlog*. The backlog
  is polish by construction (anything correctness-bearing is implemented, not parked),
  so judge relatively: `low` = cosmetic/churn/latent; `med` = observability, or a gap
  that is *currently active* on a real system; `high` = user-visible friction now.
- **Effort** ∈ `small` / `medium` / `large` — implementation cost, independent of
  priority. On a uniformly-low-impact backlog this is often the deciding axis
  (cheapest-to-land first). Effort is stable; it does not decay the way a per-host
  "is this live right now" flag would, which is why urgency folds into *priority*
  rather than a separate tag.
- **Bump** ∈ `patch` / `minor` / `major` — the SemVer impact the entry will carry
  when it lands (standards row 3). `major` means it changes or removes an
  existing contract and can therefore only ship in an `X.0.0` release; `minor`
  is purely additive; `patch` is a fix or an internal change with no surface
  effect. This is **planning-time** advice: an item is removed from ROADMAP by
  the commit that lands it, so by release time the authoritative record is the
  release-notes accumulator, from which `make next-bump` derives the required
  bump.

`docs/ROADMAP-ABANDONED.md` entries carry no tag — the tag is planning advice,
and an abandoned item has no landing to plan. The summary table below is **generated** from these
tags — run `make roadmap-table` after any add/remove/retag; `make check-roadmap-table`
(wired into `pre-release`) fails if the committed table has drifted.

The committed table is always in triage order (priority, then effort, then ID).
To read the backlog along another axis without touching the file, use `make
roadmap-view SORT=<triage|id|item|priority|effort|bump>` (add `REVERSE=1` to
flip it) — e.g. `SORT=effort` for cheapest-to-land first. That view is
read-only by construction, so it can never be committed in place of the
canonical ordering.

---

## Planned

<!-- BEGIN roadmap-table (generated by tools/gen_roadmap_table.py — do not edit by hand; run `make roadmap-table`) -->
| ID | Item | Priority | Effort | Bump |
|----|------|----------|--------|------|
| `4.0.1-B13` | a target whose AUR dependency failed to build is skipped, named with the dependency that failed | med | small | patch |
| `4.0.1-B15` | a gcc build links with the gcc bundle's default linker, even when the installed toolchain is LLVM | med | small | patch |
| `4.0.1-F3` | a Pass-4 reuse miss names the fingerprint inputs that changed | med | small | patch |
| `4.0.1-DEV4` | a corpus of recorded hosts runs hardware detection for the CPUs, GPUs and architectures the maintainer does not own | med | medium | patch |
| `4.0.1-F1` | apply the build throttle to the whole sysforge process | med | medium | minor |
| `4.0.1-F2` | per-run flags for the config settings a run cannot change | med | medium | minor |
| `4.0.1-F4` | toolchain.toml reuse_dep_match: choose strict or loose dependency matching for Pass-4 reuse | med | medium | minor |
| `3.5.0-DEV29` | the build sandbox end to end, in the VM tier | med | large | patch |
| `4.0.1-DEV2` | an e2e scenario runs the BOLT sequence: full run, --bolt-only, plain run | med | large | patch |
| `4.0.0-B20` | the PGO pass plan still describes, and falls back for, the split llvm layout | low | small | patch |
| `4.0.1-B8` | the run commands follow the packages.toml [build] defaults for cache_report and persist_log | low | small | patch |
| `4.0.1-B11` | the stage change summary reports a reinstall at the same version and size | low | small | patch |
| `4.0.1-B14` | a missing dependency that is not in any repo is reported as an unbuilt AUR dependency, not as version skew | low | small | patch |
| `4.0.1-B16` | every log-file line is stamped with its date as well as its time | low | small | patch |
| `3.5.0-DEV33` | an end-to-end scenario for unattended runs | low | small | patch |
| `3.5.0-DEV34` | an end-to-end scenario for the --frozen and --thaw flags | low | small | patch |
| `4.0.1-DEV3` | make vm-fetch-iso downloads the current Arch installer ISO into the VM directory | low | small | patch |
| `3.5.0-DEV26` | a release-time run of the real toolchain → kernel chain on real hardware | low | medium | patch |
| `3.5.0-DEV32` | an end-to-end scenario for package PGO (build --pgo) | low | medium | patch |
| `4.0.1-DEV5` | the VM boots with a chosen CPU model and disk bus, so the smoke and e2e runs cover CPUs and storage other than the host's | low | medium | patch |
| `3.5.0-F24` | bench package <pkg>: time an installed package's build with the stock and the sysforge clang | low | medium | minor |
<!-- END roadmap-table -->

### Features

- **`3.5.0-F24` — `bench package <pkg>`: time an installed package's build with the stock and the
  sysforge clang.** `bench toolchain` times the compiler on a fixed workload; a user who builds the
  toolchain to get faster package builds has no answer for the package they care about (the
  kernel, mesa). A new `bench` target builds one installed package's `build()` with its **resolved
  profile**, twice per round, changing only the compiler: the stock `clang` + `llvm-libs`
  (+ `clang-libs`) from `bench_core._fetch_stock`, against the installed sysforge build, interleaved
  ABBA through `run_interleaved`, recorded in `bench.toml` keyed by package. Same preconditions as
  `bench toolchain` (a sysforge-built clang whose `pkgver-pkgrel` matches the stock one, so every
  profile flag, `-fprofile-use` included, means the same to both); a package whose profile resolves
  to gcc exits 2, since there is no clang to compare. Design points the spec has to settle: the
  source is extracted and `prepare()`d once into a pristine copy that each timed run starts from
  (untimed copy), since a second `build()` in a built tree is incremental; only `build()` is timed
  (`--noarchive --nocheck`, no download or compression); ccache and `RUSTC_WRAPPER` are off for both
  sides; the stock compiler gets its `LD_LIBRARY_PATH` through a per-compiler wrapper, not the build
  env, so cmake, meson and rustc keep loading the host's libraries; under `sandbox_builds` the stock
  prefix is bind-mounted read-only into the chroot (or the target refuses, in a first cut); the
  default `--runs` is lower than `bench toolchain`'s, since each run is a full build. Unlike
  `bench toolchain` it runs the PKGBUILD's `build()`, so it carries `sysforge build`'s trust, though
  it installs nothing. Kernel-mode packages (`build_mode = "kernel"`) are in scope and build with
  the kernel stage's flags. A package where clang is not the hot path (Rust, Go) reports its ~1.00x
  as measured. Out of scope: whether the built package *runs* faster, which needs a reboot or a
  workload of the user's choosing (as `kernel-bench.sh` is today). No pass/fail threshold, since a
  cutoff tuned on one machine means nothing on another. Promoted from `3.5.0-Q1`.
  *Priority: low · Effort: medium · Bump: minor* — a new verb that reuses the stock fetch, harness
  and record; the pristine-tree reset and wrapper are the new work.

---

- **`4.0.1-F1` — apply the build throttle to the whole sysforge process.** The throttle reaches a
  child only through a channel: `makepkg_invoke`'s `wrapper_argv` prefix, the `MAKEFLAGS` rewrite,
  the sandbox's devtools slice, and since `4.0.1-B4` the BOLT cycle's own slice. Anything heavy
  sysforge runs itself is unthrottled until someone notices and adds another: BOLT's training ran
  one compile per CPU at nice 0 beside a nice-19, 1440%-capped makepkg, and the toolchain's
  `llvm-profdata merge` of the Pass-3 profiles and `mesa_pgo`'s merge still are. Applying it once
  at startup, after the global flags resolve `--no-throttle`/`--turbo`
  (`cli._resolve_throttle_override`), makes every child inherit it: `nice` via
  `os.setpriority` on the process, `ionice` via `ioprio_set` (or `ionice -p`), and `cpu_quota`
  by moving the process into a transient `--user` scope (`systemd-run --user --scope` re-exec,
  or `StartTransientUnit` with `PIDs=` for the running process). Kept per build: `jobs`, which is
  a `-j` and cannot be inherited, and `mem_limit`, which process-wide would also cap pacman and
  DKMS (the `3.4.0-B11` failure, reached through the inherited rlimit). What else inherits it, to
  decide case by case: `sudo pacman` installs (stays in the cgroup and keeps the niceness; slower
  under load, harmless), interactive prompts and the editor (the niceness is invisible), and
  `bench` (stock and sysforge run interleaved under the same throttle, so the ratio holds, but
  an absolute time includes the ceiling). The per-tool prefixes (`makepkg_invoke`, BOLT's
  `_throttled`) then shrink to `jobs`/`mem_limit`, and design 10's channel list says the process
  is the channel. Tests: a startup probe that the process and a spawned child carry the
  niceness and the scope's `CPUQuota`, `--no-throttle`/`--turbo` still win, and a missing
  `systemd-run` warns and keeps nice/ionice.
  *Priority: med · Effort: medium · Bump: minor* — closes the class of gap BOLT fell into, rather
  than one gap at a time; the re-exec and what pacman inherits are the design points.

---

- **`4.0.1-F2` — per-run flags for the config settings a run cannot change.** The `4.0.1-B7`
  audit of every shipped key found settings a run may reasonably want to change once, that only
  an edit to the config changes now:
  - `toolchain.toml [bolt] enabled`: nothing BOLTs one full build, and `--bolt-only` needs the
    tree (and, since `4.0.1-B5`, the stage-2 compiler) a BOLT-enabled run left, so trying BOLT
    once means editing the file twice.
  - `sysforge.toml [security] sandbox_builds`: building one package outside the sandbox to see
    whether the sandbox is what breaks it.
  - `sysforge.toml [build] pre_build_snapshot`: skipping (or taking) one snapshot.
  - `toolchain.toml build_docs` and `[bench] after_build`: man pages, or a bench, for one run.
  - The default-on settings a config can turn off, the mirror of `B7`: `[build] inhibit_sleep`
    has `--no-inhibit-sleep` but no `--inhibit-sleep`, and `[safety] llvm_preflight` has
    `--no-llvm-preflight` but no `--llvm-preflight` (listed in `check_standards`'
    `_ON_ONLY_FLAGS` until this lands).
  Each is a `BooleanOptionalAction` (`default=None`) resolved by `config.resolve_tristate_flag`,
  named after its key (`run toolchain --[no-]bolt`, `build`/`update --[no-]sandbox`,
  `--[no-]snapshot`, `run toolchain --[no-]docs`/`--[no-]bench`), with completions, man page,
  surface and the plan rows that already name each setting saying which decided it. Left out on
  purpose: tuning values (timeouts, rate limits, `doctor` thresholds, staging paths), machine
  policy (`[failure_handling]`, mesa drivers, LLVM targets, kernel hardening/kconfig) and the five
  throttle knobs (`--no-throttle`/`--turbo` cover a run; `4.0.1-F1` the rest). Which of these
  earns a flag is the first design point; `--[no-]bolt` is the one a user has asked for.
  *Priority: med · Effort: medium · Bump: minor* — six small flags on one seam; the BOLT one
  needs the plan's `bolt:` row and `check_bolt_only_tree`'s message to name it.

---

- **`4.0.1-F3` — a Pass-4 reuse miss names the fingerprint inputs that changed.** With
  `reuse_unchanged` on, a package whose fingerprint differs from its cache entry is rebuilt
  without saying why: `build_cache.json` keeps only the final hash (`record_build`,
  `sysforge/primitives/build_fingerprint.py`), so nothing can be compared after the fact. On
  2026-12-07 a `run toolchain` that only spirv-llvm-translator's 23.1.3-1 → 23.1.4-1 bump had
  triggered re-optimized llvm/llvm-libs (a full Pass-4a build). Finding the cause took
  pacman.log: libffi 3.8.1-1 → 3.8.3-1 and xz 5.8.4-1 → 5.8.5-1, both in llvm's depends, had
  moved `makedep_versions` (`pkg_fingerprint`, `sysforge/pipeline/stages/toolchain/reuse.py`).
  Store the component dict that `pkg_fingerprint` builds next to the hash in each cache entry
  (bump `_SCHEMA`, which invalidates every cache once), and on a miss log which top-level
  components differ. For `makedep_versions` and `staged_dep_fps`, also name the entries that
  changed (`llvm: rebuilding, inputs changed: makedep_versions (libffi 3.8.1-1 → 3.8.3-1, xz
  5.8.4-1 → 5.8.5-1)`). Hashes such as `profdata_sha` and `config_digest` are reported by name
  only. A missing entry or a changed or missing artifact (the other `cache_hit` misses) gets its
  own reason. The reason is narration at `info()`, and the line that announces the rebuild stays
  at its current level. Unit tier: the boundary is the cache dict and the log line.
  *Priority: med · Effort: small · Bump: patch* — a silent miss costs an LLVM rebuild and leaves
  the user to reconstruct the cause from logs, which is why a miss on a minor dependency bump went
  unexplained.

---

- **`4.0.1-F4` — `toolchain.toml reuse_dep_match`: choose strict or loose dependency matching
  for Pass-4 reuse.** `makedep_versions` in the Pass-4 fingerprint (`pkg_fingerprint`,
  `sysforge/pipeline/stages/toolchain/reuse.py`) is each dependency's exact installed
  `pkgver-pkgrel`. Any repo rebuild of a dependency therefore invalidates the cache entry of
  every toolchain package that lists it, even when the change does not reach the build output.
  This is what re-optimized llvm on 2026-12-07 after libffi and xz patch bumps (`4.0.1-F3`).
  A new key, `reuse_dep_match = "strict" | "loose"`:
  - `"strict"` (the default) keeps today's behaviour: exact `pkgver-pkgrel` for every dependency.
  - `"loose"` keys a dependency on what a rebuild of the consumer actually sees. For a library
    the consumer links, that is the sonames it provides (`libffi.so=8-64`, from `pacman -Qi`
    Provides), so a patch release that keeps the soname still hits. Other dependencies (build
    tools such as cmake, ninja, python-sphinx) keep their exact version.

  Design points: how a dependency is classified (soname provides present vs a fixed list), and
  whether loose ignores `pkgrel` alone for packages without soname provides. Editing the key
  changes `config_digest`, which hashes the raw `[toolchain]` table, so switching modes rebuilds
  Pass 4 once. That is acceptable; the shipped comment should say so. The `reuse:` plan row names
  the mode. Ships the `etc/sysforge/toolchain.toml` comment and fixture parity, the
  `_KNOWN_TOP_KEYS` allowlist, the DESIGN §Config Layer row, the PGO guide's reuse section, and
  tests for each mode: strict misses on a `pkgrel` bump, loose hits on a same-soname bump and
  misses on a soname change.
  *Priority: med · Effort: medium · Bump: minor* — a user who updates often loses most reuse to
  dependency patch bumps. Opt-in, because loose matching trades a small false-hit risk (a header or
  inline change in a same-soname release) for skipping an hours-long rebuild.

---

### Bugs

- **`4.0.0-B20` — the PGO pass plan still describes, and falls back for, the split llvm layout.**
  Since the repos build clang, lld, polly, compiler-rt and openmp from the one `llvm` PKGBUILD,
  `partition_by_pkgbuild` moves those names into the pgo set at run time, but the layer above it
  still speaks the old layout. `constants.DEFAULT_LLVM_NON_PGO` and the shipped `[packages]`
  example list all five as non-PGO. The `pgo.py` and package docstrings say Pass 2 builds clang and
  Pass 3 runs "the clang built in Pass 2", and Pass 3's training comment names polly, compiler-rt
  and openmp as non-PGO extras. The one with an effect: Pass 3 falls back to `/usr/bin/clang` when
  `stage1/usr/bin/clang` is missing, on the reasoning that an empty non-PGO list skipped Pass 2.
  Under the merged layout Pass 1 stages clang, so a missing one means Pass 1's staging failed, and
  the fallback trains a different compiler that loads stage1's instrumented libraries through
  `LD_LIBRARY_PATH`, the version skew the pass sequence exists to prevent, with only the
  small-profdata warning to show for it. Fix: move the five names into `DEFAULT_LLVM_PGO` (the same
  set after partition, so no install-set change), update the shipped example and its fixture,
  rewrite the docstrings, and make a missing stage1 clang a hard error whenever the pgo PKGBUILD
  builds clang, keeping the fallback only for a split-layout checkout. Whether to drop split-layout
  support outright is the open design point; keeping `partition_by_pkgbuild` costs nothing and
  tolerates an old user config.
  *Priority: low · Effort: small · Bump: patch* — mostly stale prose; the fallback only misfires
  after a staging failure, but then it trains the wrong compiler quietly.

---

- **`4.0.1-B8` — the `run` commands follow the `packages.toml [build]` defaults for
  `cache_report` and `persist_log`.** `build` and `update` resolve `--cache-report` and
  `--persist-log` against `[build] cache_report`/`persist_log` (`config.resolve_tristate_flag`
  since `4.0.1-B7`), but `run packages`, `run kernel`, `run toolchain` and `run pipeline` copy
  `args.cache_report`/`args.persist_log` straight into `RunOptions` (`run_cmd.py`), so a
  configured `true` does nothing there and only the flag turns either on. The shipped comment
  reads "Standing defaults for build-run flags" and "keep the per-package log after a successful
  build" with no verb named, and a `run` is a build. `abi_check` is documented as the `build`
  verb's only, but `run` has `--abi-check` too, so decide it here: follow the key, or say in the
  shipped comment that it is `build`-only. Fix: resolve the three in the `run` verbs' `execute`
  the way `build_cmd` does (load `[build]` once, `resolve_tristate_flag`), make the `run` flags
  `BooleanOptionalAction` (`default=None`) so a configured default can be undone, and update
  completions, man page, surface, and the shipped comment and fixture to name the verbs. Tests:
  each `run` verb picks up a configured `true`, and its `--no-` form overrides it.
  *Priority: low · Effort: small · Bump: patch* — a log kept or a summary printed; the fix is
  three resolver calls per verb and the flag declarations.

---

- **`4.0.1-B11` — the stage change summary reports a reinstall at the same version and
  size.** `change_report.diff` (`sysforge/primitives/change_report.py`) compares only
  `PkgFacts(version, isize)` from the local DB, so a stage that reinstalls packages whose version
  and installed size did not move gets no rows, and `classify` returns `NO_CHANGES`: the run
  prints `Toolchain stage: no package changes (nothing to apply).` right after pacman reinstalled
  them. Seen on 2026-12-05 with `run toolchain --bolt-only` over an already-BOLTed install (12
  packages reinstalled, every version and size unchanged); any repackage or same-pkgrel rebuild
  that lands at the same size hits it too. Fix: add the package's build date, which a repackage changes,
  to `PkgFacts` from `pacman.get_installed_facts` on all three of its paths (pyalpm
  `pkg.builddate`, `%BUILDDATE%` in the local DB's `desc` for `root=`, `Build Date` in the
  `pacman -Qi` fallback), so `diff` sees the rebuild
  and `_is_rebuild` shows it as one; check the rebuild row's text still makes sense when the
  size is unchanged. Tests: a same-version, same-size snapshot pair with a newer build date
  classifies `COMPLETE` with one rebuild row; an identical pair stays `NO_CHANGES`.
  *Priority: low · Effort: small · Bump: patch* — a wrong one-line summary right after the
  pacman output that shows the truth; nothing acts on it.

---

- **`4.0.1-B13` — a target whose AUR dependency failed to build is skipped, named with the
  dependency that failed.** `build_resolved_deps` (`sysforge/build/aur_deps.py`) builds the AUR
  dependency chain in order and raises on the first failure, leaving the rest of the chain unbuilt.
  `build_core.prepare_deps` catches that, warns `AUR dep resolution failed: some builds may fail`
  and returns `True`, so every target goes on to build without its dependencies. On 2026-12-06
  `lib32-libavif` (1 of 13 AUR deps for `lib32-imlib2`) failed at 11:58. `lib32-imlib2` was still
  started at 13:14, an hour into the batch, and failed in the chroot with `target not found` for
  the four AUR makedepends that were never built. The failure was certain before the batch began
  and spent a build slot, and the error it left pointed away from the cause (`4.0.1-B14`). The
  review gate already handles the same shape: a refused dependency refuses every target above it
  through `_requirer_closure` and `refused_out`, with a reason, and the rest of the batch builds
  (`3.0.0-F3`). A build failure should take that path. `build_resolved_deps` reports which deps it
  built before stopping. `prepare_deps` takes the closure of the failed dep plus every dep it did
  not reach. It drops each target in that closure, recording it under `[failures]` with a reason
  such as `needs lib32-libavif, which failed to build` (so `build --failed` retries it), and keeps
  building the targets that need none of them. A user abort at the dependency's recovery menu is
  the same failure for this purpose. Unit tier: the boundary is a stubbed dependency build, as
  `3.0.0-F3`'s tests do.
  *Priority: med · Effort: small · Bump: patch* — active on a real system: a batch spends a slot on
  a build that cannot succeed and reports the wrong cause; the refusal path is the template.

---

- **`4.0.1-B14` — a missing dependency that is not in any repo is reported as an unbuilt AUR
  dependency, not as version skew.** When makepkg's dependency install fails (exit 8 or `target not
  found:` lines), `makepkg_invoke` (`sysforge/primitives/makepkg_invoke.py`) always warns `This
  usually means related PKGBUILDs are at different versions. Sync them with sysforge fetch <pkg>…,
  then retry with -m '-f'`. That fits a repo package pinned to a sibling's exact version. It does not
  fit a name no sync repo carries: on 2026-12-06 `lib32-imlib2` failed on four AUR makedepends that
  had never been built, because the dependency before them had failed (`4.0.1-B13`), and the advice
  to fetch and force a rebuild would have reproduced the failure. The hint should split the missing
  names by `aur.repo_packages` (the existing repo-membership probe, standards row 23a): names no
  repo carries are reported as AUR dependencies that are not built or installed, naming the
  `[failures]` entry for any that has one, with `sysforge build <dep>` as the next step. Only the
  repo-carried names keep the version-skew hint. In the sandbox the same names can also mean a
  host-built package missing from the local repo, so the hint names that case when
  `sandbox_builds` is on.
  *Priority: low · Effort: small · Bump: patch* — wrong advice on a failure that already says what
  is missing; the probe it needs exists.

---

- **`4.0.1-B15` — a gcc build links with the gcc bundle's default linker, even when the installed
  toolchain is LLVM.** `emit_makepkg_conf` (`sysforge/primitives/makepkg_conf.py`, the
  `[VARIANT_LD]` branch) adds `-fuse-ld=lld` to any `LDFLAGS` that declares no linker whenever
  `toolchain_variant` is `stock_llvm` or `pgo_llvm`. `toolchain_variant` describes the LLVM
  toolchain installed on the host, not the compiler this build uses, so the default also fires for
  gcc builds. The recovery menu's gcc swap is where this shows: `swap_toolchain` correctly strips
  `-fuse-ld=lld` from the profile (`3.5.0-F12`), then `_reemit_for_swap`
  (`sysforge/build/makepkg_wrapper.py`) re-emits with the original `_conf_kwargs`, whose
  `toolchain_variant="pgo_llvm"` puts lld back, and with it lld-only `--icf=all`. The menu then
  reports `LD=(toolchain default)` for a retry that linked with `ld.lld`. On 2026-12-07
  `linux-steam-integration` failed with `ld.lld: error: version script assignment of 'global' to
  symbol 'getpwuid' failed: symbol not defined` (its `sym.map` exports a symbol that is compiled
  only with snap support). The gcc swap hit the same lld error under `collect2`, when the bundle's
  `ld.bfd` would likely have accepted the stale version script. Reproduced directly: a gcc-swapped
  profile emits `LDFLAGS="-Wl,-O1,…"` with `toolchain_variant=None` and `"-fuse-ld=lld -Wl,-O1,…,
  --icf=all"` with `pgo_llvm`. The same branch applies to a `[package_compiler_overrides]` row with
  `toolchain = "gcc"` and to any gcc profile without a declared linker, which is consistent with the
  `-fuse-ld=lld` on the gcc-built rows in `build_state.toml`. The default should fire only when the
  effective compiler is clang (`toolchain_for_compilers` on the CC/CXX after overrides). Gate it in
  `emit_makepkg_conf` so the recovery swap, override rows and profiles share one fix, and make the
  recovery menu's `LD=` line report the linker the emitted conf actually declares. Tests (both
  toolchain paths): a gcc CC under `pgo_llvm` emits no `-fuse-ld=` and strips `--icf=`; a clang CC
  under `pgo_llvm` still gets `-fuse-ld=lld`. Unit tier: the boundary is the emitted conf text.
  *Priority: med · Effort: small · Bump: patch* — every gcc build on an LLVM-toolchain host links
  with lld without saying so, and the recovery menu's gcc swap cannot route around an lld-only
  link failure.

---

- **`4.0.1-B16` — every log-file line is stamped with its date as well as its time.** `_stamp`
  (`sysforge/log.py`, `3.5.0-F5`) prefixes each file line with `HH:MM:SS` only. The date appears
  in the session header and in a `# date:` marker when midnight passes. A line pulled out of
  context (`grep`, `tail`, `sysforge log` filtering) cannot be placed on a day, and the
  per-verb logs append across runs and days (`sysforge-run-toolchain.log` holds over 100k lines
  spanning weeks). On 2026-12-07 a grep for the last Pass-4 reuse hit returned `09:31:10 …
  reusing cached build of llvm`. That was read as that morning when it was the previous day,
  which put the search for the cause of a reuse miss in a 3-hour window instead of a 27-hour one.
  Stamp `YYYY-MM-DD HH:MM:SS` on every file line and drop the `# date:` marker (and the
  `_last_stamp_date` tracking it needs, unless the session header still uses it). The terminal
  copy stays unstamped. Update `_STAMPED` and the date-marker test in `tests/test_log.py`, and
  the logging (`docs/design/12-logging.md`) and primitives (`09-primitives-layer.md`) design
  passages that describe the time-only stamp. Unit tier.
  *Priority: low · Effort: small · Bump: patch* — wrong conclusions from a grepped log line are
  cheap to cause and expensive to unwind.

---

### Developer tooling

- **`3.5.0-DEV26` — a release-time run of the real toolchain → kernel chain on real hardware.**
  `96-toolchain-kernel-handoff` checks the handoff with a registered clang; what only a real build
  shows is that the kernel is compiled by the toolchain sysforge just built and is recorded that
  way. A script under `tools/`
  (and a Make target, with a step in `docs/RELEASE-CHECKLIST.md` for minor and major releases) runs
  `run toolchain` then `run kernel` on the workstation, and asserts on provenance, never on speed:
  the built `vmlinux`'s `.comment` section names the clang version `build_state.toml` recorded for
  the toolchain; the kernel's `build_state` entry carries that toolchain's variant (`pgo_llvm`); and
  `update --dry-run` reports no toolchain drift for it. Then the drift leg: with a stock clang
  installed from the pacman cache, `update --dry-run` reports the kernel as drifted, and the script
  puts the sysforge toolchain back from its cached archives (`run toolchain --install-only`) before
  it exits, on success or failure. Not CI and not the VM tier: the last PGO toolchain build here took
  about 3.2 hours, and the VM (4 cores, 4 GiB, `VM_DISK_SIZE` 40G) cannot link libLLVM, though its
  real bootloader would suit a kernel-only leg if one is wanted later. Kernel half of the rubric row
  "state one command leaves for the next" (§Release Process).
  *Priority: low · Effort: medium · Bump: patch* — hours long and run by hand, so a release
  checklist item; it catches a chain the CI scenario can only stand in for.

---

- **`3.5.0-DEV29` — the build sandbox end to end, in the VM tier.** `[security] sandbox_builds = true`
  (clean chroot, local repo) is how every build on the maintainer's system runs, about ten 3.5.0
  fixes were sandbox bugs, and no scenario enables it. It cannot run in the container tier:
  `makechrootpkg` needs `systemd-nspawn`, which an unprivileged podman or Actions container cannot
  start. The VM has full systemd, so the e2e scenarios gain a sandbox mode run there
  (`tools/e2e/run.sh --here` inside the VM, with `sandbox_builds` on): at least an AUR build, a build
  whose dependency is a sysforge build served from the local repo, and a `-git` build, asserting the
  package came out of the chroot and that `build_state.toml` records the sandbox toolchain. A
  release-checklist step, beside `make vm-test`.
  *Priority: med · Effort: large · Bump: patch* — the default build path on the maintainer's system is untested end to end, but it needs VM plumbing.

---

- **`3.5.0-DEV32` — an end-to-end scenario for package PGO (`build --pgo`).** `docs/guides/pgo.md`
  documents an instrumented build, a training run and a rebuild with the profile; the e2e tier runs
  none of it. A stand-in C package whose program has a hot path the training run exercises: `build
  --pgo` (instrument), run it, rebuild with the profile, then assert the profile store holds its data,
  `state profiles` lists it, and the second build used it (the recorded flags). Asserts on what was
  recorded and used, not on speed.
  *Priority: low · Effort: medium · Bump: patch* — a documented guide path, used occasionally; the stand-in package is the work.

---

- **`3.5.0-DEV33` — an end-to-end scenario for unattended runs.** `--unattended` and `update --yes`
  (`3.5.0-F20`) are for timers and scripts: they must never block on a prompt and must refuse what
  needs consent instead of assuming it. The scenario runs `update --unattended` with stdin closed and
  no terminal, against a state that would prompt (a repo package awaiting opt-in, a PKGBUILD change
  awaiting review), and asserts it exits within a timeout, installs nothing it needed consent for, and
  says why; then `uninstall --yes` completes without a terminal.
  *Priority: low · Effort: small · Bump: patch* — new and documented in the kernel guide; the maintainer runs no timers, so lower value here.

---

- **`3.5.0-DEV34` — an end-to-end scenario for the `--frozen` and `--thaw` flags.** `90-source-policy`
  covers `freeze_sources` in config but not the flags `docs/guides/freeze.md` documents for a single
  run. Add to it: `--frozen` refuses a clone with the config off, `--no-frozen` lets one through with
  it on, and `--thaw` behaves as the guide says, each asserting no checkout appears when refused.
  *Priority: low · Effort: small · Bump: patch* — documented flags on an already-covered command; a few lines in an existing scenario.

---

- **`4.0.1-DEV2` — an e2e scenario runs the BOLT sequence: full run, `--bolt-only`, plain run.**
  Four BOLT bugs on 2026-12-05/06 (`4.0.1-B9`'s always-run steps, `B10`, `B11`, `B12`) each showed
  only on the run after a successful one, since only a real run leaves the BOLTed tree, the kept
  original in `lib/.sysforge-prebolt`, the repackaged PKGDEST archives, the reuse record in
  `build_cache.json` and `clang-libs`' `bolt_llvm` in `build_state.toml`; the unit tests fake each
  step from a clean start. Rubric row "state one command leaves for the next" (§Release Process),
  so a `make e2e` scenario. It cannot build LLVM, so it brings a stand-in `llvm` PKGBUILD (pkgbase
  `llvm`, split `llvm`/`clang`/`clang-libs`, a version matching what the plan expects) whose small
  CMake/ninja project leaves the shape BOLT reads: `build/lib/libclang-cpp.so.<v>` linked with the
  injected `-Wl,--emit-relocs`, a `build/bin/clang++` that loads it and can run the
  `training_workload` compiles, `llvm-bolt`/`merge-fdata` in `build/bin` (from the repos'
  `llvm-bolt`, or the scenario skips with the reason if the image lacks it), and one always-run
  ExternalProject step so `ninja -n` never says "no work to do". It starts from a seeded
  `clang.profdata` and sidecar so profdata reuse skips Passes 1 to 3. Steps, with `[bolt] enabled`
  and `reuse_unchanged = true`: (1) `run toolchain`: summary `BOLT: … rewritten`, the tree's
  library is BOLT output with its original kept, and the `build-pgo` reuse record matches the
  archives on disk (`B12`); (2) `run toolchain --bolt-only`: passes `check_bolt_only_tree`
  (`B9`, `B10`), the repackage compiles nothing, and the change summary names the reinstalled
  packages (`B11`, until it is fixed an expected failure that names it); (3) `run toolchain`:
  `reusing cached build of llvm`, no makepkg build, summary `BOLT: already applied` (`B2`, `B9`,
  `B12`). A last leg sets `[bolt] enabled = false` and checks the run rebuilds without BOLT (the
  fingerprint folds in `[bolt]`).
  *Priority: med · Effort: large · Bump: patch* — the BOLT path's bugs live between runs, where
  no test looks; the stand-in project and its PGO patching are most of the work.

---

- **`4.0.1-DEV3` — `make vm-fetch-iso` downloads the current Arch installer ISO into the VM
  directory.** `make vm-iso` boots the single `*.iso` in `$(VM_DIR)` (or `SYSFORGE_VM_ISO`), and
  `tools/vm/README.md` step 1 has the contributor download it by hand and replace it by hand when it
  goes stale. A new target fetches the latest release ISO from the mirror named by `VM_ISO_MIRROR`
  (default `https://geo.mirror.pkgbuild.com/iso/latest/`), verifies it against the mirror's
  `sha256sums.txt` and its detached signature against the Arch release-signing key (`gpg
  --auto-key-locate wkd`, or `sq`, whichever `vm-deps` installs), and refuses to keep an ISO that
  fails either check. It removes the ISOs it fetched earlier once the new one verifies, so `vm-iso`
  keeps finding exactly one, and leaves any ISO a contributor placed by hand (or names it and stops)
  rather than deleting it. Already current → says so and downloads nothing. `tools/vm/README.md`
  step 1 becomes `make vm-fetch-iso`, with the manual drop kept as the alternative.
  *Priority: low · Effort: small · Bump: patch* — a manual step in first-time VM setup and in
  every reinstall; contributor-only, and the VM tier runs rarely.

---

- **`4.0.1-DEV4` — a corpus of recorded hosts runs hardware detection for the CPUs, GPUs and
  architectures the maintainer does not own.** §Tested hardware scope lists Intel CPUs, AMD before
  Zen 3, Zen 4/5, AMD- and Intel-GPU systems, non-NVMe storage and every non-x86 arch as implemented
  but never exercised. The detection on those paths reads text (`/proc/cpuinfo`, `lspci`, `uname -m`,
  `/sys/bus`), and the parsers already take it injected (`hardware_probe.parse_gpu_vendors`,
  `kernel_fdo.detect_branch_sampling(cpuinfo_text=)`, `device_probe`'s `_SYS_BUS`), so a recorded
  host can stand in for owning one. `tests/data/hosts/<name>/` holds one directory per host: its
  `cpuinfo`, `lspci -mm` and `lspci -n` output, `uname -m`, a trimmed `/sys/bus/{pci,usb}` tree, and
  a `source` line naming where the capture came from (a public hardware-probe dump or a user's
  report; never hand-written, so a fixture cannot encode what the code already believes). A
  table-driven test runs each host through the hardware stage's derivations and pins the result:
  `_cpu_kconfig` (Zen 4 and Zen 5 hit their `_AMD_CPU_KCONFIG` keys; Intel and pre-Zen-3 fall back to
  `CONFIG_GENERIC_CPU`, so the test records today's behaviour and a later Intel mapping updates it),
  `derive_llvm_targets`/`derive_mesa_drivers` (an AMD-only and an Intel-only GPU host),
  `detect_branch_sampling` (Intel LBR, Zen 4 `amd_lbr_v2`, client Zen 3 refused) and the device
  audit's module expectations. Starting set: an Intel client CPU with an Intel GPU, a Zen 4 with an
  AMD GPU, a Zen 2, the reference Zen 3 box, and an aarch64 host. A user report on new hardware then
  becomes a fixture rather than only a fix. §Tested hardware scope gains a "covered by recorded
  hosts" list beside the real-iron one (it stays honest: detection is covered, a kernel build is not).
  *Priority: med · Effort: medium · Bump: patch* — the cheapest way to exercise the most untested
  detection paths; finding real captures for each host is most of the work.

---

- **`4.0.1-DEV5` — the VM boots with a chosen CPU model and disk bus, so the smoke and e2e runs
  cover CPUs and storage other than the host's.** `tools/vm/boot.sh` hardcodes `-cpu host` and a
  virtio disk, so the VM tier only ever sees the maintainer's Zen 3 and virtio-blk. `VM_CPU_MODEL`
  (default `host`) and `VM_DISK_BUS` (`virtio` default, `nvme`, `sata` via `ich9-ahci`, `emmc`) pass
  through to QEMU. KVM can only offer a guest a subset of the host's features, so a model is one of
  three kinds, and `boot.sh` refuses a combination it cannot boot rather than letting QEMU fail on
  it: a **named model the host can run** (`EPYC-Rome` for Zen 2, `EPYC-Milan` for Zen 3; not
  `EPYC-Genoa`, which needs AVX-512); **host features with a different identity**
  (`host,family=25,model=97` makes the guest report a Zen 4, which is what `_cpu_kconfig` and
  `detect_branch_sampling` read, without needing its instructions); or **TCG** for a different vendor
  (an Intel model), far too slow to build in but enough to run detection, `doctor` and the smoke
  checks. A matrix target boots each (CPU, bus) cell ephemerally (`--snapshot`; a `savevm` snapshot
  is tied to the CPU model it was saved under, so `vm-loadvm` refuses a different one) and asserts
  that the hardware stage's `hardware_profile.toml` records the vendor, family, model and storage the
  cell set, and that `make vm-smoke` passes. A faked identity proves detection and the kconfig
  choice, not that a kernel tuned for it runs well. Complements `4.0.1-DEV4`, which covers more hosts
  for less: this adds the real boot, the real `/sys` and the storage controllers.
  *Priority: low · Effort: medium · Bump: patch* — a release-checklist run beside `make vm-test`;
  `4.0.1-DEV4` covers most of the same detection paths without a VM.

---

### Open questions

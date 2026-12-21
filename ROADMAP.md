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
| `4.1.0-DEV2` | the unit suite never reads the host's makepkg paths | med | small | patch |
| `4.0.1-DOC3` | the README shows what SysForge is before it explains it | med | medium | patch |
| `4.1.0-F5` | update --sysupgrade runs pacman -Syu before it builds | med | medium | minor |
| `4.0.0-B20` | the PGO pass plan still describes, and falls back for, the split llvm layout | low | small | patch |
| `4.0.1-B8` | the run commands follow the packages.toml [build] defaults for cache_report and persist_log | low | small | patch |
| `4.0.1-B11` | the stage change summary reports a reinstall at the same version and size | low | small | patch |
| `4.0.1-B14` | a missing dependency that is not in any repo is reported as an unbuilt AUR dependency, not as version skew | low | small | patch |
| `4.0.1-B16` | every log-file line is stamped with its date as well as its time | low | small | patch |
| `3.5.0-DEV33` | an end-to-end scenario for unattended runs | low | small | patch |
| `3.5.0-DEV34` | an end-to-end scenario for the --frozen and --thaw flags | low | small | patch |
| `4.0.1-DEV3` | make vm-fetch-iso downloads the current Arch installer ISO into the VM directory | low | small | patch |
| `4.1.0-F3` | sysforge graphics drivers shows the mesa driver selection | low | small | minor |
| `3.5.0-DEV26` | a release-time run of the real toolchain → kernel chain on real hardware | low | medium | patch |
| `3.5.0-DEV32` | an end-to-end scenario for package PGO (build --pgo) | low | medium | patch |
| `4.0.1-DEV5` | the VM boots with a chosen CPU model and disk bus, so the smoke and e2e runs cover CPUs and storage other than the host's | low | medium | patch |
| `4.0.1-DOC1` | more of the flows that set SysForge apart have a recording | low | medium | patch |
| `4.0.1-F6` | a reviewed kernel build gets the progress bar back once the config UI closes | low | medium | patch |
| `4.0.1-F8` | the PGO and BOLT toolchain build is removed | low | large | major |
<!-- END roadmap-table -->

### Features

- **`4.0.1-F6` — a reviewed kernel build gets the progress bar back once the config UI closes.**
  At a terminal with the config review on (the default), `run kernel`'s whole makepkg run is
  interactive: `makepkg_invoke.invoke_makepkg` wraps it in `yield_terminal("child")` and
  `run_with_pty(interactive=True)` reserves no rows, so the bar, with its step count and the
  `kbuild N%` from `4.0.1-F5`, is hidden for the hour of compiling that follows the minute of
  `nconfig`. The UI is curses: it enters the alternate screen (`ESC[?1049h`) and leaves it
  (`ESC[?1049l`) when it closes, and `kconfig.resolve_kconfig_targets` already allows at most
  one UI target per run. Have `pty_runner` watch the forwarded stream for that exit and, from
  then on, run the rest as a batch build would: the parent reclaims the bottom row
  (`reserve_bottom_rows`, the child's pty resized one row shorter with a `SIGWINCH`), the
  `yield_terminal` ends and the bar repaints, while stdin stays proxied in case something
  later prompts. An interactive build with no alternate-screen exit (no UI target, or a UI that
  draws without one) keeps today's behaviour. Real-terminal tier: an `e2e` scenario beside
  `45-interactive` drives a stand-in UI that enters and leaves the alternate screen and checks
  the bar's row after it.
  *Priority: low · Effort: medium · Bump: patch* — the default way to run the kernel stage
  shows no progress for its longest step, but the workaround (`--no-review-config`) exists and
  the change touches the pty proxy every interactive build uses.

---

- **`4.0.1-F8` — the PGO and BOLT toolchain build is removed.** The second half of `4.0.1-F7`, once
  a release has carried its warnings. The repos' `llvm` now has PGO and ThinLTO: on 2026-12-18 a
  sysforge build at the same version (reused profile, BOLT) took about 4% longer than stock at
  `-O2`, and training on that recipe is refused (`4.0.1-B24`). Delete the training passes,
  profile reuse, staging and BOLT cycle (`toolchain/pgo.py`, `profdata.py`, `bolt.py`, `reuse.py`, `primitives/bolt.py`,
  `primitives/makepkg_pgo.py`), after moving out whatever package PGO, the kernel stage or the
  single-pass build shares; the deprecated keys, flags and registry records; and their completions,
  man page, guide sections and tests (`tools/retired_names.toml` gets the names). `run toolchain`
  installs the stock suite, or builds it once under `repo_mode = "build_from_source"`. Recorded
  `pgo_llvm` and `bolt_llvm` labels must still read, as a build to replace, so an upgrade neither
  errors on old state nor loses the way back to stock; `state profiles` offers to clear the old
  stores. `sysforge.toml [safety]` stays, with both its keys: the source-tree pre-flight also
  covers the single-pass build and `fetch`/`update`/`build`. Only its saved-profile check goes
  (`llvm_state`'s `pgo_profdata_mismatch`), with the sentence about it in the shipped comment.
  Closes `4.0.0-B20`, whose code goes with it.
  *Priority: low · Effort: large · Bump: major* — it removes config keys and flags, so it can only
  ship in 5.0.0.

---

- **`4.1.0-F3` — `sysforge graphics drivers` shows the mesa driver selection.** With `[mesa]
  filter_drivers` on, the gallium and Vulkan drivers a mesa build keeps are resolved only inside
  that build (`mesa_drivers.resolve_or_detect_mesa_drivers`, called by `build_inputs` and the
  PKGBUILD patch) and recorded as the `mesa_gallium`/`mesa_vulkan` build inputs; no command shows
  what the next build would keep, or whether the installed mesa was built with the same set. Add a
  read-only `graphics drivers` sub-verb (beside `list`, `check` and `revert-to-stock`, `4.1.0-F2`)
  that prints both lists, whether they come from a `[mesa]` override or from the GPUs detected,
  the software baseline (`_ensure_mesa_software_baseline`) marked as always kept, and, when the
  installed mesa is source-built, the recorded lists beside them with any difference named. With
  filtering off it says so and that every driver is built. `--json` like `graphics list`.
  *Priority: low · Effort: small · Bump: minor* — a view of a decision sysforge already makes,
  useful mainly when choosing whether to turn filtering on; nothing breaks without it.

---

- **`4.1.0-F5` — `update --sysupgrade` runs `pacman -Syu` before it builds.** The system upgrade
  is the run's last step (`_install_and_report`, Phase 6.5), after every build is installed, so
  each build compiles and links against the repo state the run is about to replace. On
  2026-12-20 the run's `pacman -U` landed at 17:47:10 and its trailing `-Syu` upgraded the LLVM
  suite `23.1.7-3 → 23.1.7-4` at 17:47:36: every package the run built was stamped with the old
  clang's fingerprint, and the next run reported 65 packages as toolchain drift. A soname bump in
  that `-Syu` leaves the run's own builds linked against the replaced library in the same way.
  The sandbox already upgrades its base first (`update_root`, `4.0.1-F9`), so the host and the
  sandbox build against different repo states in one run. Move the `-Syu` to a phase after
  `_phase_init` and before `_phase_llvm_preflight`, so the preflight, the drift check (and with
  `--rebuild-on-toolchain-drift` its rebuilds), the version check and the plan all see the
  upgraded system; `active_variant`/`active_fingerprint` are re-read after it. `--dry-run` and
  `--offline` skip it, and `--interactive` hands pacman its prompts as today. **The
  `IgnoreGroup = sf-build` case decides the design:** when the repo moves a package sysforge
  builds from source (mesa under `build_from_source`), a repo package needing the new version
  meets the ignored, older sysforge build. Today the run builds that version first and the
  trailing `-Syu` is satisfied; up front, pacman either fails the transaction or asks to upgrade
  the ignored package, and if `--noconfirm` answers yes the stock build replaces the sysforge one
  and `sysforge-buildstate.hook` demotes it. Establish which on a real pacman before choosing;
  the likely rule is to skip or refuse the early `-Syu` when it would touch an `sf-build` member
  and fall back to today's trailing `-Syu` with a warning naming the package. The sudo keepalive
  window (`3.4.0-B2`) and the mesa smoke trigger (`3.2.0-F10`, which reads what the `-Syu`
  changed) move with it. Tier: `make e2e` (a repo bump of an ignored source-built package, and a
  toolchain pkgrel bump followed by a second run that reports no drift).
  *Priority: med · Effort: medium · Bump: minor* — every `--sysupgrade` run that pulls a
  toolchain or library update leaves its own builds stale, which the next run reports as drift
  or, after a soname bump, as broken links; the change reorders a phase every such run goes
  through.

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

### Documentation

- **`4.0.1-DOC1` — more of the flows that set SysForge apart have a recording.**
  Three recordings exist: `quickstart.gif` (README), `repo-build.gif` (getting started) and
  `drift.gif` (the drift guide). Every other guide is text only. Placing recordings on the front
  page is `4.0.1-DOC3`; this item makes new ones. Add vhs tapes under `docs/assets/`,
  rendered by `make demo-gif` in the `tools/demo/` container like the existing three, for other
  distinctive flows that finish in about a minute and give the same output on every run. Candidates:
  `sysforge log`/`state` explaining what a package was built with and why `update` would or
  would not rebuild it, and a sandboxed build (only if `makechrootpkg` can run inside the demo
  container). Package PGO, kernel AutoFDO/Propeller and toolchain BOLT stay out, because a real
  run takes minutes to hours and needs a workload, so a recording would have to fake or cut it.
  Each new GIF gets alt text that describes the commands and what they show, like the existing
  ones.
  *Priority: low · Effort: medium · Bump: patch* — the recording infrastructure exists
  (`3.5.0-DEV19`); what's missing is one or two new tapes, each embedded in its guide.

---

- **`4.0.1-DOC3` — the README shows what SysForge is before it explains it.**
  A new visitor meets a dense paragraph (`-march=native`, LTO, PGO, AutoFDO, Propeller) before
  anything visual, then one recording, then only text and links. Nothing says that any guide has a
  recording, and `drift.gif`, the clearest thing SysForge does beyond building AUR packages, is
  only in the drift guide. Rework the top of the README so the first screen answers "what is this?"
  mostly with visuals:
  - one plain sentence saying what SysForge does, with the detail moved below the visuals;
  - a small diagram of the loop: a PKGBUILD, the profile a rule picks for it, the build, the pacman
    install, and `update` rebuilding when source, flags or toolchain change;
  - `quickstart.gif` and `drift.gif`, each under a short caption saying what it shows;
  - a visible mark on each guide link whose page has a recording (today only getting started and
    the drift guide), so the README promises no visuals a guide lacks. `4.0.1-DOC1` adds more.

  Trim the remaining sections to match, moving detail to the guides. Every image gets alt text, the
  diagram must read in GitHub's light and dark themes, and the page must stay reasonably light: the
  GIFs are 2.5 to 3.5 MB each. Check the result with `tools/readme-preview.sh`.
  *Priority: med · Effort: medium · Bump: patch* — the front page is most people's only look at
  the project, and two of the recordings it needs already exist.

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

- **`4.1.0-DEV2` — the unit suite never reads the host's makepkg paths.** Only the build-scenario
  fixture in `tests/conftest.py` neutralizes the system `makepkg.conf` (it patches
  `config.parse_system_makepkg_conf`); every other test resolves `pacman.get_pkgdest()` and its
  siblings against the developer's real config. On the maintainer's machine `PKGDEST` is
  `/home/packages`, so six tests in `tests/test_toolchain_bolt.py` that leave
  `makepkg_wrapper._artifacts_for_pkgbuild` unstubbed reach `toolchain/bolt.py::_package_contents`,
  which runs `bsdtar` over every real llvm/clang archive there (about 1 GB): 4.5 to 9 s each,
  about 36 of the file group's 44 s, and on CI, which has no `PKGDEST`, none of it. The outcome
  depends on the host too: a real `clang` archive carries `libclang-cpp.so`, so `_record_bolted`
  finds members the test never built. Move the neutralization into an autouse fixture (patch
  `parse_system_makepkg_conf` to `{}` and unset `PKGDEST`, `BUILDDIR`, `SRCDEST` and `LOGDEST`),
  keep `use_pkgdest()` as the way a test points them at a temp dir, and add a fence beside the
  host-pacman one that fails a test whose `_resolve_makepkg_path` read reaches the real files.
  Stub `_artifacts_for_pkgbuild` in the six tests, as lines 372 and 507 already do.
  *Priority: med · Effort: small · Bump: patch* — a hermeticity hole that makes local results
  depend on what the developer has built, found while checking whether the PGO/BOLT tests slow
  CI (they do not: 242 of 8368 tests, seconds of a six-minute run).

---

### Open questions

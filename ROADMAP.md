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
| `4.1.0-DOC3` | each common flow has a flowchart | med | medium | patch |
| `4.0.0-B20` | the PGO pass plan still describes, and falls back for, the split llvm layout | low | small | patch |
| `4.0.1-DEV3` | make vm-fetch-iso downloads the current Arch installer ISO into the VM directory | low | small | patch |
| `4.2.0-DEV1` | make release-provenance prints "a module" in front of a vmlinux path | low | small | patch |
| `3.5.0-DEV32` | an end-to-end scenario for package PGO (build --pgo) | low | medium | patch |
| `4.0.1-DEV5` | the VM boots with a chosen CPU model and disk bus, so the smoke and e2e runs cover CPUs and storage other than the host's | low | medium | patch |
| `4.0.1-DOC1` | more of the flows that set SysForge apart have a recording | low | medium | patch |
| `4.1.0-F8` | sysforge extras covers the toolchain and the kernel | low | medium | minor |
| `4.0.1-F8` | the PGO and BOLT toolchain build is removed | low | large | major |
<!-- END roadmap-table -->

### Features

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

- **`4.1.0-F8` — `sysforge extras` covers the toolchain and the kernel.** `4.1.0-F7` covers
  graphics and the desktop; these two are left. Each is one more function returning a `StackExtras`
  in `primitives/extras.py`, with its official names in a `NAMED` row of `tests/test_repo_layout.py`.
  *Toolchain:* what each LLVM package is for (`lldb`, `polly`, `openmp`, `offload`, `libc++`,
  `llvm-bolt`, the WASI runtimes), and build leftovers nothing requires (`wasi-libc`,
  `llvm-pgo-data`) once `toolchain.toml` no longer builds LLVM from source. *Kernel:* headers for a
  kernel that is not installed, or for one with no DKMS module to build; `scx-scheds` and
  `wireless-regdb` by what the machine has. Neither stack has a hardware fact as firm as a GPU
  vendor, so most rows will be *optional*. *Not needed* requires a config or installed-package fact
  that proves it, since pacman cannot see that someone runs `lldb` by hand.
  *Priority: low · Effort: medium · Bump: minor* — the report exists; what's missing is the rules
  and the hand-written reasons.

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

- **`4.1.0-DOC3` — each common flow has a flowchart.** The README's `docs/assets/loop.svg` shows one
  loop: a PKGBUILD gets a profile, is built and installed, and `update` repeats it. Nothing pictures
  the rest of what sysforge does. Draw one chart per flow, in the guide that owns it:
  - `update`: preview, sync and version check, review, `Proceed?`, system upgrade, recheck, build,
    install (`4.1.0-F9`), with where a late review can still appear.
  - `build`: finding the PKGBUILD, picking the profile, review, dependencies, build, install.
  - Library breakage: a pacman transaction, the linkage hook, the flag, the rebuild by `update`.
  - Diagnosis: what `doctor system`, `doctor pkg` and `graphics check` each look at, and which to
    run for which symptom.
  - Undoing: `revert-to-stock`, `uninstall`, `state forget` and `self-uninstall`, by what each leaves.
  - `run kernel`, from config review to the boot-safety gates, and `run pipeline`'s stages.

  The README keeps one chart, redrawn to cover library breakage and graphics checks as its opening
  line does, and links the others. `loop.svg` is drawn by hand, which won't hold up across this many:
  generate them from short text sources with one script and a `make` target, in its colours and with
  a `<title>` and `<desc>` each, and have a check fail when an SVG is older than its source. Open
  design point: Mermaid blocks, which GitHub renders with no files to keep, or generated SVGs, which
  look the same everywhere. Settle it on the `update` chart before drawing the rest.
  *Priority: med · Effort: medium · Bump: patch* — the README pictures a small part of what
  sysforge offers, and the order of a flow is hard to follow in prose.

---

### Developer tooling

- **`3.5.0-DEV32` — an end-to-end scenario for package PGO (`build --pgo`).** `docs/guides/pgo.md`
  documents an instrumented build, a training run and a rebuild with the profile; the e2e tier runs
  none of it. A stand-in C package whose program has a hot path the training run exercises: `build
  --pgo` (instrument), run it, rebuild with the profile, then assert the profile store holds its data,
  `state profiles` lists it, and the second build used it (the recorded flags). Asserts on what was
  recorded and used, not on speed.
  *Priority: low · Effort: medium · Bump: patch* — a documented guide path, used occasionally; the stand-in package is the work.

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

- **`4.2.0-DEV1` — `make release-provenance` prints "a module" in front of a `vmlinux` path.** When
  the kernel's headers package ships `vmlinux`, the passing line reads `a module/usr/lib/modules/…/vmlinux
  names "clang version …"`. `tools/toolchain-kernel-provenance.sh` prints `${obj/#$tmp/a module}` so
  that a temp file unpacked from a module isn't shown by its path, but with `vmlinux` there is no temp
  file, and an empty `$tmp` matches the start of any path. Substitute only when `$tmp` is set, and
  assert the printed path in `tests/test_toolchain_kernel_provenance.py`, whose stubbed host already
  takes the `vmlinux` route. The check's result is not affected.
  *Priority: low · Effort: small · Bump: patch* — cosmetic, in a script run once per minor release.

---

### Open questions

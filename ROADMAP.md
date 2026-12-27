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
| `4.2.0-B3` | the rebuild command doctor and the linkage hook print does not always rebuild | high | small | patch |
| `4.2.0-B4` | doctor pkg --suggest and --apply name the library's package for a dropped symbol, not the broken one | high | small | patch |
| `4.2.0-B7` | doctor doesn't fail a system that has no use for [multilib] | high | small | patch |
| `4.2.0-DEV2` | an end-to-end scenario covers the hooks and repair commands with nothing set up | high | small | patch |
| `4.2.0-DEV3` | a test fails when a lower level of use depends on a higher one | high | medium | patch |
| `4.2.0-DOC4` | the README is organised around the three levels of use, and opens with the check after an update | high | medium | patch |
| `4.2.0-F3` | update can rebuild only the packages that are broken | high | medium | minor |
| `4.2.0-F4` | a desktop notification names the packages an upgrade broke | high | medium | minor |
| `4.2.0-F6` | doctor --apply and update rebuild a broken package through one shared repair | high | medium | minor |
| `4.2.0-B5` | an AUR package rebuilt by another tool at the same version stays recorded as sysforge's build | med | small | patch |
| `4.2.0-B6` | the first-install notice doesn't ask for setup that the hooks and repair commands don't need | med | small | patch |
| `4.2.0-B10` | doctor reads boot and state settings without loading the pipeline | med | small | patch |
| `4.2.0-B11` | the linkage hook loads only the code it uses | med | small | patch |
| `4.2.0-B12` | doctor gives no build advice where sysforge has built nothing | med | small | patch |
| `4.2.0-DOC3` | the docs say that sysforge works alongside another AUR helper | med | small | patch |
| `4.2.0-F2` | doctor queues the broken packages it finds, and the next update rebuilds them | med | medium | minor |
| `4.2.0-DOC2` | every pictured scenario has a recording and a diagram, and the recording shows the diagram | med | large | patch |
| `4.2.0-F1` | doctor has a deep scan that also checks programs, and what the quick scan leaves out | med | large | minor |
| `4.2.0-F5` | sysforge can build the repair in the background, and installs it when you confirm | med | large | minor |
| `4.2.0-B8` | the hooks' notes don't grow without limit when update is never run | low | small | patch |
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
  *Priority: low · Effort: large · Bump: major* — it removes config keys and flags, so it can only
  ship in 5.0.0.

---

- **`4.2.0-F1` — `doctor` has a deep scan that also checks programs, and what the quick scan leaves out.**
  `doctor pkg` runs its symbol check over a package's `.so` files only and looks only at versioned
  symbols; a program gets just the missing-library check. So a library that drops a symbol a
  program imports goes unreported until the program is started. Add an opt-in scan that may take
  minutes over a whole system, with progress, and leave the default scan as fast as it is now.
  **Design first**: choose the checks, the flag (`doctor pkg --deep` or an axis of its own) and how
  findings are ranked, then write it up in `docs/design/verbs/doctor.md`. Candidates, each kept only
  if a trial over a real system shows few false positives:
  versioned symbols in executables; unversioned symbols that nothing in the load closure defines
  (plugins take theirs from the host program, so these need a rule of their own); `RUNPATH` entries
  and program interpreters (`PT_INTERP`, `#!`) that no longer exist; modules installed for a Python
  or Perl version that is gone; kernel modules built for a kernel that isn't installed; and binaries
  that require an x86-64 level this CPU lacks. The scan reads files and never runs them, which rules
  out `ldd`. Out of scope: comparing types and structure layouts, which needs debug info that
  packages don't ship.
  *Priority: med · Effort: large · Bump: minor* — a program broken this way is found only by running it.

---

- **`4.2.0-F2` — `doctor` queues the broken packages it finds, and the next `update` rebuilds them.** `doctor pkg`
  names a package with a missing library or symbol, but nothing remembers it: the user has to rebuild it by
  hand, and for a missing symbol `doctor` prints no command and `--apply` picks the wrong package (`4.2.0-B4`). Only the pacman hook's findings reach `update`, through the `linkage` sentinel.
  `doctor pkg` and `graphics check` add each broken package sysforge can rebuild (`linkage.scope_packages`)
  to a queue, and say so. Broken repo packages are only reported. `doctor` still builds and installs nothing.
  `--json` and a new `--no-queue` leave the queue alone, so scripts and timers have no side effects.
  `update` checks each entry again, lists the ones still broken in its plan with the reason, and drops
  an entry once its rebuild is installed, or once the package is fixed or removed. The hook's flag moves
  to the same rule: today it is cleared before the rebuild runs. The re-check has to include the symbol scan,
  because `linkage.broken_packages` looks only for missing libraries and would drop a package queued
  for a symbol. `build` names what is queued but doesn't add it to the run, and building a queued
  package takes it off. The design's "`doctor` is read-only" passages become "never changes
  packages". It ships an end-to-end scenario, since the state crosses commands. `4.2.0-F1`'s findings
  can use the same queue.
  *Priority: med · Effort: medium · Bump: minor* — a finding is acted on without copying a command.

---

- **`4.2.0-F3` — `update` can rebuild only the packages that are broken.** Someone who uses another AUR helper,
  or none, may want sysforge only to find what an upgrade broke and repair it. `sysforge update` can't do that:
  it covers every installed AUR package, so it also builds each ordinary update. Add a repair-only run
  (`update --broken` is a working name) that rebuilds just the packages needing a library that is gone,
  and `4.2.0-F2`'s queue once that exists, whichever tool installed them. The hook's report names that
  command. Also decide what a repaired package becomes: today it joins the `sf-build` group with
  sysforge's flags, so with `IgnoreGroup` set the other helper stops updating it. A repair should
  probably leave the package to the tool that installed it. The rebuild itself is `4.2.0-F6`. It ships an end-to-end scenario in which a
  package installed outside sysforge loses a library.
  *Priority: high · Effort: medium · Bump: minor* — the README is to lead with breakage, and this is that feature on its own.

---

- **`4.2.0-F4` — a desktop notification names the packages an upgrade broke.** The linkage hook's warning
  appears only in the transaction's own output. A graphical updater may hide it, and in a long upgrade it
  scrolls past. Show a notification in the user's session with the packages and the command that repairs them
  (`4.2.0-F3`'s, once it exists), and show it again at the next login while they are still broken.
  The hook runs as root with no session, so it shouldn't send anything itself. One way is a systemd user
  path unit that watches the `linkage` sentinel the hook already writes, and checks the packages again
  before it notifies. Decide how the unit gets enabled, since the passive check needs no setup (§Philosophy
  "Levels of use"). The hook itself was tried on 2026-12-27 where neither `setup` nor `reconfigure` had run, and works.
  With no notification service it does nothing, and the hook's warning stays as it is.
  A setting, `notify` by default, holds this and `4.2.0-F5`'s `prepare`, and can be turned off.
  *Priority: high · Effort: medium · Bump: minor* — the warning only helps someone who sees it.

---

- **`4.2.0-F5` — sysforge can build the repair in the background, and installs it when you confirm.** An opt-in
  value, `prepare`, of `4.2.0-F4`'s setting. After a transaction breaks a package, a job outside the hook
  runs `4.2.0-F3`'s repair as the user, at low priority, up to the install. The notification then says the fix is
  ready, and one confirmation installs it. Nothing is installed without the user.
  It can't run in the hook: `pacman` still holds its database lock there, hooks run as root, and a long build
  would hold up the upgrade. It builds only the exact source the user last accepted at review, a
  `-git` package's upstream commit included, never newer code. If there is no accepted source, as
  for a package only another helper has built, or if it no longer builds, it falls back to `notify`
  and says why. Building dependencies that aren't installed need root, so those fall back too.
  Before the install it checks again that the package is still broken and that the build fits what
  is installed now. Installing without a confirmation is out of scope: it would need standing root
  permission for packages nobody looked at. Needs `4.2.0-F3` and `4.2.0-F4`.
  *Priority: med · Effort: large · Bump: minor* — the slow part of a repair is done before the user sits down to it.

---

- **`4.2.0-F6` — `doctor --apply` and `update` rebuild a broken package through one shared repair.** Today
  `doctor._apply_rebuilds` builds a stand-in argument object and calls `update.cmd_update`, so the level 2 repair is a
  level 3 command (§Philosophy "Levels of use"): it syncs sources and plans a whole update, and never forces the
  rebuild, so a package at its current version is left alone. Add one repair operation over
  `build_core.build_and_install` that takes the broken packages, always compiles them, checks them again
  afterwards, and exits non-zero naming any still broken. `doctor --apply` and `update`'s broken-library rebuilds call it, as
  do `4.2.0-F3` and `4.2.0-F5`; it never calls `update`. Whether a repaired package stays with the tool
  that installed it (`4.2.0-F3`) is decided here.
  *Priority: high · Effort: medium · Bump: minor* — `4.2.0-F3` and `4.2.0-F5` build on it.

---

### Bugs

- **`4.2.0-B3` — the rebuild command `doctor` and the linkage hook print does not always rebuild.** Both say
  `sysforge build <pkg>` for a package that needs a library that is gone. Its version hasn't changed, so when
  the package file from the earlier build is still there, `build` installs that file again, exits 0,
  and the package stays broken; only `--rebuild` compiles it. Seen on 2026-12-27 in the demo
  container with a dropped symbol. `update` is not affected, since it forces the rebuilds it promotes.
  Either print `sysforge build --rebuild <pkg>` everywhere the command is suggested (the hook, `doctor`,
  `update`'s unmanaged line, the guides), or have `build` compile when the installed package fails the
  linkage check. The command is written out separately in `linkage.format_report`, `doctor` and `update`, so give
  it one home. The hook also ends with "the next `sysforge update` rebuilds the ones it tracks" when it
  tracks none of the packages it named; print that line only when it applies. `build` should also say when it installs an existing file instead of building. An
  end-to-end scenario covers it, since `66-linkage` rebuilds only through `update`.
  *Priority: high · Effort: small · Bump: patch* — the advertised fix reports success and fixes nothing.

---

- **`4.2.0-B4` — `doctor pkg --suggest` and `--apply` name the library's package for a dropped symbol, not the broken one.**
  For an undefined versioned symbol, `doctor._collect_suggestions` looks up who owns the libraries the
  broken file needs and offers those as rebuild candidates. In `4.2.0-DOC1`'s demo that is `demo-render`, while
  the fix is to rebuild `demo-plugin`. Without `--suggest`, a symbol finding has no
  fix line at all. Found by reading the code; reproduce it first. When the broken package is foreign or
  tracked, suggest that package, as the missing-library case does. That `--apply` doesn't force the
  rebuild is `4.2.0-F6`.
  *Priority: high · Effort: small · Bump: patch* — the offered fix doesn't fix the finding.

---

- **`4.2.0-B5` — an AUR package rebuilt by another tool at the same version stays recorded as sysforge's build.**
  `install_reconcile.consume_external_installs` gives up a replaced package only if a sync repo carries it, so
  that a lost self-install event can't drop every `-git` package. An AUR package therefore keeps its
  record. A different version is caught, because the record no longer matches the installed one. At the
  same version `state list` still says `source_built` and `update` reports no flag drift, while the
  installed build has the other tool's flags. Reproduced on 2026-12-27 with another AUR helper in the
  demo container. It needs a signal that doesn't depend on the event: the installed package has lost
  the `sf-build` group, or its build date isn't the recorded build's. The end-to-end scenario
  `65-external-install` gets this case.
  *Priority: med · Effort: small · Bump: patch* — the record is wrong, but no package breaks.

---

- **`4.2.0-B6` — the first-install notice doesn't ask for setup that the hooks and repair commands don't need.** Until
  `run reconfigure` and `run hardware` have both completed, `init_notice.maybe_emit_init_notice` warns on every
  command (at `-v`) to run them "before other commands". `doctor`, `extras`, `graphics check` and
  `build --rebuild` work without them, so the notice pushes a user to a level they didn't choose. Show it only
  for commands that use what those stages set up, and reword it as an offer. `sysforge.install`'s
  comments say the same thing and change with it.
  *Priority: med · Effort: small · Bump: patch* — wrong advice, but only shown with `-v`.

---

- **`4.2.0-B7` — `doctor` doesn't fail a system that has no use for `[multilib]`.** `graphics_probe._check_multilib_enabled`
  reports an error whenever an NVIDIA, AMD or Intel GPU is present, so bare `doctor` and `graphics check`
  exit 1 on a healthy machine with no 32-bit software. Seen on 2026-12-27 in a fresh container. Report it
  only when something installed needs 32-bit drivers, and otherwise say nothing.
  *Priority: high · Effort: small · Bump: patch* — a false alarm in the command people run to learn whether something is wrong.

---

- **`4.2.0-B8` — the hooks' notes don't grow without limit when `update` is never run.** The kernel, toolchain,
  buildstate and artifacts hooks append a timestamp, and most of them package names, to
  `/var/lib/sysforge/sentinels/`. Only `update` clears those files, and someone who uses sysforge only for
  its checks never runs it. Cap the files in `tools/pacman-hook-helper.sh`, without losing the names that
  `install_reconcile` needs to notice a package replaced outside sysforge.
  *Priority: low · Effort: small · Bump: patch* — the files are small and the growth is slow.

---

- **`4.2.0-B10` — `doctor` reads boot and state settings without loading the pipeline.** Its boot check imports
  `pipeline.stages.kernel.config` to learn the bootloader, which loads all the stage modules (32 on
  2026-12-27), so a fault in a level 3 stage can break a level 2 check. Move the reader it needs to
  `primitives/`, leaving a re-export. `doctor`, `graphics_cmd`, `revert_cmd`, `build_cmd` and `build_core` also import
  `resolve_state_dir` through `pipeline.state`; take it from `primitives/paths.py`, its home.
  *Priority: med · Effort: small · Bump: patch* — nothing fails today, but `4.2.0-DEV3` lists it as a violation.

---

- **`4.2.0-B11` — the linkage hook loads only the code it uses.** `linkage.py` needs `pacman.py`, which imports
  `aur_resolve` for one name-parsing helper (`dep_name`). That pulls the AUR, git, network-policy, config and prompt
  modules into a process that runs as root in every pacman transaction. Move `dep_name` to a small
  module of its own, leaving a re-export, and see what else can go.
  *Priority: med · Effort: small · Bump: patch* — less to break in the one part that must never fail.

---

- **`4.2.0-B12` — `doctor` gives no build advice where sysforge has built nothing.** On a system where it has built
  no package, bare `doctor` still reports on compile caches and suggests installing `ccache` or `sccache`. Skip
  the compile-cache check and other advice about building there, and say it was skipped. A check
  the user names (`doctor system --cache`) still runs.
  *Priority: med · Effort: small · Bump: patch* — it is noise for someone who only wants the health check.

---

### Documentation

- **`4.2.0-DOC2` — every pictured scenario has a recording and a diagram, and the recording shows the diagram.**
  `4.2.0-DOC1` makes the first pair, `symbols.gif` and `symbols.svg`. The others have one half:
  `quickstart`, `drift`, `inspect` and `repo-build` are recordings only, `loop.svg` is a diagram only,
  and the guides' flowcharts are Mermaid. List the scenarios, give each a `docs/assets/<name>.{tape,gif,svg}`
  set, and add a check that no set is missing a part. The SVGs replace the guides' Mermaid charts,
  which GitHub lays out and themes by itself, so they look nothing like the README's. A small
  generator in `tools/` holds the palette, fonts and box styles of `loop.svg` and `symbols.svg` and
  draws each chart from a short description of its steps, so changing a step doesn't mean moving
  boxes by hand. Each SVG keeps a `<title>` and `<desc>`, as the Mermaid charts have `accTitle` and
  `accDescr`. **If it works out**, put the diagram in the
  recording with the active step highlighted throughout. `vhs` records only the terminal, so
  `tools/record-demo.sh` would have to render the SVG once per step and join it to the frames
  afterwards. The step changes can't be fixed times, because the tapes wait for real commands to
  finish: they have to come from the recording itself. Try it on one pair first, checking that the
  diagram is readable at README width and what it adds to the file size (three of the GIFs are already 2.5 to 3.6 MB).
  *Priority: med · Effort: large · Bump: patch* — visuals are how a new reader sees what sysforge does.

---

- **`4.2.0-DOC3` — the docs say that sysforge works alongside another AUR helper.** Getting started lists "No
  other AUR helper" under Requirements. It means none is needed, but it reads as though none may be
  installed. Say instead that sysforge handles AUR builds itself and works beside another helper: the
  hooks run after every `pacman` transaction, whichever tool started it, and name any broken AUR
  package. Say what to expect too: `update` covers every AUR package, a rebuilt package becomes a
  sysforge build, and `IgnoreGroup = sf-build` (offered by `sysforge setup`) keeps the other helper off
  it. Tried on 2026-12-27 with one helper and one package, so an end-to-end scenario should back the claim.
  *Priority: med · Effort: small · Bump: patch* — the wording turns away users who could try sysforge as it is.

---

- **`4.2.0-DOC4` — the README is organised around the three levels of use, and opens with the check after an update.** Its
  first reader is someone who wants an update not to break things; tuned builds come second. Today it goes from the
  opening paragraph straight to the build loop. Open with the hook naming a broken package, in a new
  recording, then the repair, then the full suite (§Philosophy "Levels of use").
  *Lead with:* the hook's warning, working beside `pacman` and other AUR helpers, rebuilding what broke, `doctor pkg` and
  `graphics check` (tested on Nvidia only).
  *Mention:* whole-system `doctor`, `revert-to-stock`, `extras`, building, updating and reviewing AUR packages, the library
  changes `update` shows before an upgrade, profiles and drift.
  *Only link:* the sandbox and source freeze, PGO, AutoFDO, Propeller and `bench`, kernels and boot entries, the ISO install.
  *Leave out:* the custom LLVM toolchain and `artifact`.
  Say early that the automatic check covers AUR packages and sysforge's own builds, and finds missing
  libraries only. It catches a break after the update; it doesn't prevent one. `4.2.0-F4` and `4.2.0-F5` are added
  when they ship. Needs `4.2.0-B3`, so that the repair command shown works, and goes with `4.2.0-DOC3`.
  *Priority: high · Effort: medium · Bump: patch* — it is the first thing a new user reads.

---

### Developer tooling

- **`4.2.0-DEV2` — an end-to-end scenario covers the hooks and repair commands with nothing set up.** The levels of
  use (§Philosophy) promise that the check and the repair work right after install. Only `10-quickstart`
  starts from there, and its first step is the setup. Add a scenario marked `# start: installed` that never runs
  `setup` or a `run` stage: the hook names a package broken by plain `pacman -U`, `doctor pkg` finds it, the
  command they print repairs it, and `extras`, `graphics check` and `revert-to-stock --dry-run` run. It ships
  with or after `4.2.0-B3`, since the printed command doesn't repair the package until then.
  *Priority: high · Effort: small · Bump: patch* — nothing else would catch a change that breaks the promise.

---

- **`4.2.0-DEV3` — a test fails when a lower level of use depends on a higher one.** §Philosophy "Levels of use" sets the
  rule, and nothing checks it: `tests/test_module_layering.py` only keeps `primitives/` from importing
  upward. Add a table giving each command its level, or none for a supporting command, and fail on a
  command missing from it. Follow the imports from each level 1 and 2 entry point, imports inside functions
  included, since that is how `doctor` reaches `update` and `pipeline.stages`. The linkage hook gets a short list
  of allowed modules; level 2 may not reach `update` or `pipeline.stages`. Start from the entry points' own modules,
  not `verbs/registry.py`, which imports every command. Existing violations (`4.2.0-F6`, `4.2.0-B10`, `4.2.0-B11`) go on
  a list that may only shrink. `4.2.0-DEV2` covers what imports can't show, such as needing a setting.
  *Priority: high · Effort: medium · Bump: patch* — first, so that the violations are listed and can't grow.

### Open questions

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
| `4.0.1-DOC1` | more of the flows that set SysForge apart have a recording | low | medium | patch |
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

### Bugs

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

### Open questions

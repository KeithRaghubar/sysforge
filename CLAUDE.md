# SysForge — Claude Code Context

**DESIGN.md is the source of truth** (module layout, APIs, CLI, feature status, gaps) — read
before any architecture/API change. It is **generated**: edit `docs/design/*.md`, run `make
design`, never edit `DESIGN.md` directly (`make check-design` guards it). This file carries only
always-on process guardrails — don't re-inline design detail.

**Code-seam guardrails live in `sysforge/CLAUDE.md`** (gotchas, one-home invariants,
toolchain/kernel deep invariants) — loaded lazily when working under `sysforge/`. **Read it before
editing any code under `sysforge/`** if it isn't already in context. `make check-standards`
(group `claude_md`) verifies both files' path/symbol citations still resolve.

Repo: <https://github.com/KeithRaghubar/sysforge.git> — Python, TOML config.

## Commands (canonical: the Makefile — never invoke `pytest` directly)

```bash
make help            # every target, grouped (add `## desc` to a new target or the suite fails)
make dev-deps        # all dev system deps (dev-deps-list shows per-tier state)
make test / test-x   # full suite / stop on first failure
make lint            # ruff + shellcheck (lint-py / lint-sh individually)
make design          # regenerate DESIGN.md after editing docs/design/*
make check-design    # guard: DESIGN.md in sync with sources
make roadmap-view SORT=effort  # print Planned table sorted by a column (read-only)
make check-shipped   # guard: etc/sysforge, PKGBUILD*, hooks, completions, manpage parity
make check-standards
make diagrams        # redraw docs/assets/*.svg after editing docs/assets/diagrams.toml
make demo-gif TAPE=docs/assets/X.tape  # re-record (real commands in a container)
make demo-compare    # play re-recorded gifs beside the committed ones
make surface         # regenerate tests/data/surface.json after any user-facing change
make check-surface   # guard: snapshot current; surface changes vs main named in release notes
make check-dead-code # guard: no top-level name in sysforge/ that only tests use
make sync-config     # adopt new shipped defaults into untracked live config (add-only)
make container-smoke[-cachyos]  # packaging + portability checks in a container (needs make vm-pkg-stable first)
make ci-local        # replay the CI job (.github/workflows/ci.yml) in a clean Arch container
make release-{major,minor,patch}
```

Shipped-file edits must pass `make check-shipped`; doc/design edits `make check-design`.

## Dev Environment

- Ryzen 7 5800X3D, RTX 5070, Arch Linux, COSMIC/Wayland, nvidia-open-dkms.
- `pkgbuild_src_dir = ~/src` (sources); builds at `~/builds`.
- `etc/sysforge/` = shipped defaults; `tests/data/etc/sysforge/` = git-tracked fixtures, kept in
  parity by `make check-shipped` (conftest forces `SYSFORGE_CONFIG_DIR` to it) — a shipped-default
  change updates fixtures too. Live config is a separate untracked dir (`make sync-config`).
  §Config Layer.

## Process Conventions

- **Doc update order**: `docs/design/*.md` (+ `make design`) → README.md → CLAUDE.md.
- **Revise what a change falsifies, don't only append.** A behaviour change updates every existing
  design passage it makes untrue (search the section for the old default, name or flow), not just a
  new paragraph about the change: `3.5.0-F2` added its own paragraph and left the pass descriptions
  above it describing the old layout. A TOML example that mirrors a shipped file carries a
  `<!-- shipped-example: … -->` marker so `make check-standards` (`design_examples`) keeps it honest;
  any other TOML block is marked `<!-- illustrative -->` (an unmarked block fails). The `sysforge/` tree in
  design 04 is generated from module docstrings: describe a module there, not in the design.
- **DESIGN = implemented only; `/ROADMAP.md` = planned; `docs/ROADMAP-ABANDONED.md` = abandoned**
  (one ID namespace across both — a retired ID is never reissued). Roadmap IDs
  (`<version>-<TYPE><n>`, e.g. `1.2.0-F1`; counters reset on major/minor bump, not patch) live in
  those two + `docs/release-notes/`, never DESIGN. **Never hand-pick an ID for a new item — run `make
  next-id TYPE=F` (B/DEV/DOC/F/Q/STD)**, which derives the cycle from `pyproject.toml` (open items keep their
  origin-cycle prefixes, so copying a neighbour mis-numbers new items right after a release). Triage
  `notes.txt` into ROADMAP. Implementing an
  item **removes it from ROADMAP in the same commit** (git history is the record — drop the whole
  entry, no "done" marker) and **appends its release-note entry to `docs/release-notes/unreleased.md`**
  (Keep a Changelog section; entry leads with its roadmap ID in ROADMAP's own shape —
  ``- **`<ID>` — <title>.**``, then `**Before:** …` and `**Now:** …` as two nested bullets — and is
  `---`-separated from its neighbour).
  **Never leave a reader to guess from tense which behaviour a sentence describes**: the title
  states the behaviour *after* the change (so a bug's ROADMAP title, which names the defect, is
  rewritten), and the body labels its parts `**Before:**` (what it did; required for a `B`, else
  when the change replaces something) then `**Now:**` (what it does; always); `make
  check-standards` enforces the labels and the layout. **Commits and PR descriptions use the same labels**: a
  subject states the new behaviour, and the body gives `Before:` then
  `Now:`, each on its own line; a PR summary bullet is a short title with the two nested under it. Keep
  entries in ascending ID order **within each
  section** — re-sort on every add/remove; order is (version, type, number), so `B` < `DEV` < `DOC` <
  `F` < `Q` < `STD` inside a cycle, and the *first* ID in an entry is its filing ID (later ones are
  cross-references). An ID filing **two or more entries in one section** suffixes each lead
  ``(n/N)`` in document order (``- **`<ID>` (1/2) — …**``) — cross-section repeats carry none.
  `tools/release.sh` Phase 1 renames the accumulator to `vX.Y.Z.md` + reseeds;
  the `release-notes` skill only reconciles before a release. `make check-standards` lints all of
  it — vocabulary, heading level, and (accumulator only) ID presence, ID-first lead, `(n/N)` facets
  + ordering; released `v*.md` are immutable history and exempt.
- **Every Planned ROADMAP entry ends with a `*Priority: <low|med|high> · Effort: <small|medium|large> ·
  Bump: <patch|minor|major>*` tag** (§ROADMAP.md "Priority, effort & bump tags"). The `## Planned` summary table is **generated** from
  those tags — run `make roadmap-table` after any add/remove/retag; `make check-roadmap-table`
  (preflight-wired, mirrors `check-design`) fails on drift or an untagged/invalid entry.
  `docs/ROADMAP-ABANDONED.md` entries carry no tag and are outside the table. `make roadmap-view SORT=<col> [REVERSE=1]` prints the same table sorted by
  any column (read-only — it never rewrites the committed triage ordering).
- **User guides track their feature** (`docs/guides/*.md`, linked from README): a change to a
  guided surface (e.g. `--pgo`, `bench`, `--autofdo`/`--propeller`, `state
  profiles`, profile store paths) updates its guide in the same change. Order: after README.
  Concept pages (`docs/concepts/*.md`) explain the technique, not sysforge: no sysforge
  vocabulary outside the closing "In sysforge" section, upstream sources cited, no numbers
  measured on one machine (`tests/test_concept_pages.py` checks the closing sections, the upstream
  links and the vocabulary); guides link them (and the glossary) rather than re-explaining.
- **A picture is a set**: `docs/assets/NAME.{tape,gif,svg}`, steps in `diagrams.toml`, no Mermaid in
  guides (`tests/test_pictures.py`). A change to output or a flow a picture shows redraws or re-records it
  in the same change. §Release Process.
- **`DOC` IDs are for user-facing docs only** (`docs/guides/`, `docs/concepts/`, README, man page,
  comments in shipped `etc/sysforge/*.toml`) and file under
  `## Changed` (patch; lint-enforced). Internal docs (design, CLAUDE.md, ROADMAP) get no ID;
  wrong `--help`/man output is a `B`, since it is CLI behaviour.
- **`DEV` IDs are for contributor-only work** (only `tests/`, `tools/`, `Makefile`, `.claude/`,
  dev docs) and file their release-note entry under `## Changed` only, like `DOC` (lint-enforced,
  `3.4.0-STD1`). Touching `sysforge/` or a shipped file makes it `B`/`F` (a comment-only edit to a
  shipped config is `DOC`).
- **Completions stay in lockstep with the CLI** (`completions/_sysforge` + bash) in the same change.
- **A user-facing change regenerates `tests/data/surface.json`** (`make surface`) and names what
  changed in the release notes; `make check-surface` (a required CI gate) enforces both.
- **Removing or renaming a flag, token or public name adds it to `tools/retired_names.toml`** in the
  same change (unless the old spelling is still valid elsewhere); `make check-standards` then finds
  every leftover, comments included. Written-down `sysforge …` commands and `§` references are
  checked too (§Documentation consistency guards). Tests build `BuildOptions(...)`,
  `RunOptions(...)` or `cli_args("state", "list", ...)` (`tests/cli_args.py`), never a
  `SimpleNamespace` stand-in.
- **CLI verbs go through the Verb framework**: `Verb` subclass dispatched by `verbs.runner.run_verb`
  (`pre_check`/`execute`/`post_validate`; `requires_sentinel=True` if it mutates). Its flags live
  on the class (`add_parser` classmethod, ending `set_defaults(verb_cls=cls)`); register it in
  `verbs/registry.py` `COMMANDS`, directly or via its namespace's `VerbGroup`. §CLI Verb Framework.
- **Dual-toolchain test parity**: logic branching on resolved compiler (gcc vs llvm) ships both a
  gcc-path and an llvm-path test in the same change.
- **A fix whose defect crossed a boundary the unit suite stubs also ships a test in that boundary's
  tier**: root/user, cross-command state or a real terminal → `make e2e`; what the live repos hold
  (a file move inside a package) → `make test-live`; which official packages exist (a split, rename,
  removal) → `tests/test_repo_layout.py` in `make test`, where a new list of repo package names gets
  a `NAMED` row and `make repo-layout` rewrites the snapshot. The PR names the tier, or says why unit
  tests suffice. Rubric: §Release Process "Which tier a test belongs in".
- **Log levels follow the rubric in `docs/design/12-logging.md`** (§Logging; standards row 25): `ui()`
  is the answer the user asked for, `warn()`/`info()`/`debug()` are narration gated behind `-v`/`-vv`/`-vvv`
  — `ui()` is not a "always show this" escape hatch. A new pipeline stage requests the
  `quiet_at_default` fixture (`tests/conftest.py`) in its test, which is the only mechanical guard.
- **Cutting a release follows `docs/RELEASE-CHECKLIST.md`** — the standalone runbook (stages, exact
  commands, tick boxes). Note `make pre-release` and the `tools/release.sh` preflight overlap but
  neither is a superset, and coverage/audit/VM/container tiers sit in neither.
- **Releases are GPG-signed**: `tools/release.sh` signs commit+tag+tarball, gated by a signing
  preflight + sentinel-fingerprint publish gate. Stable PKGBUILD verifies via `validpgpkeys` + a
  `.asc` source (`SKIP`); `-git` exempt. §Release Process / §Standards row 16.
- **Shipped-file allowlists** (`_KNOWN_SECTIONS`/`_KNOWN_TOP_KEYS` in `tools/check_shipped.py`):
  extend in the same change. §Shipped-file pre-release checks.
- **Standards have one home**: `docs/design/21-standards.md`; enforced by `tools/check_standards.py`
  + `tests/test_standards_compliance.py`. User paths → `primitives/paths.py`; colour →
  `log.use_color()`. **Update the standards table in the same commit as any change that adopts,
  extends, or alters conformance to an external spec** (same in-commit rule as doc-update-order) —
  add/extend the row and wire its enforcement in that commit; never let a row lag the behaviour. A
  spec the code doesn't yet conform to stays a ROADMAP `Q`/`F`/`STD` (which names its target row),
  not a premature row.

## Interaction Preferences

- Be direct. Own mistakes and fix them immediately.
- When a design decision is made, update the relevant `docs/design/*.md` (+ `make design`) in the
  same turn — don't wait to be reminded.

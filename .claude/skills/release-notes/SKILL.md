---
name: release-notes
description: Reconcile and lint the running release-notes accumulator (docs/release-notes/unreleased.md) before a release, then cut the release/vX.Y.Z branch with the reconciled notes as its first commit. Entries are authored per-task as items ship; tools/release.sh renames unreleased.md to vX.Y.Z.md at release and hard-fails if it has no authored sections, so run this before `make release-{major,minor,patch}`, which continues on that branch. Use whenever a release is about to be cut or the user asks for release notes.
---

# release-notes

**Reconciles and lints** the running accumulator
(`docs/release-notes/unreleased.md`) that `tools/release.sh` requires. Notes are
authored **incrementally** — each landing commit that completes a ROADMAP item
appends its entry to the accumulator in the same commit — so this skill no longer
reconstructs the whole file at release time. It curates what's already there.

At release, Phase 1 of `tools/release.sh` renames `unreleased.md` → `v$NEW.md`,
stamps the `# ` title with the version + ISO date, and reseeds a fresh
accumulator. The renamed file is committed in the `release: vX.Y.Z` commit and fed
to `gh release create --notes-file` in Phase 4. **This skill does not rename or
date-stamp** — the release script owns those steps. It does **start the release
branch**: the reconciled accumulator is the first commit on `release/vX.Y.Z`, and
`make release-*` then continues on that branch (its preflight accepts it only
when the branch contains `main` and changes nothing but `unreleased.md`).

## What to do when invoked

1. **Determine the target version.** Read the current version from
   `pyproject.toml` and compute the bump. **Don't hand-derive the bump from the
   Keep a Changelog sections** — run `make next-bump`, which prints the derived
   bump together with the evidence line that produced it (the same derivation
   `tools/release.sh` preflight enforces via `check-bump`, so a mismatch fails the
   release rather than merely looking wrong here). Confirm the printed bump with
   the user before proceeding.

   State the recommendation and the evidence that drove it. If the user already
   named a bump kind, honour it but flag any mismatch against `make next-bump`'s
   output (e.g. they said "patch" but the tool derived `major`).

2. **Read the accumulator** (`docs/release-notes/unreleased.md`) — this holds the
   per-task entries appended as items shipped this cycle. Cross-check for gaps
   against the history if entries look missing (an item may have landed without its
   note):

   ```bash
   git describe --tags --abbrev=0          # last tag
   git log --oneline <last-tag>..HEAD
   ```

3. **Read the framing.** `docs/design/17-release-plan.md` describes how the release
   is positioned (flagship features, breaking changes, the v-series narrative). The
   notes must agree with it; prefer its wording for feature names.

4. **Reconcile + lint the accumulator in place**, following the [Keep a Changelog](https://keepachangelog.com/en/1.1.0/)
   category vocabulary (the accumulator itself is the working model):

   - Keep the `# ` title line as-is — the release script rewrites it to
     `# sysforge vX.Y.Z — YYYY-MM-DD` at Phase 1. Don't hand-stamp the version/date.
   - **Drop the leading `<!-- … -->` instructional comment** and ensure a single
     curated one-line summary sits directly under the title (framing from
     `docs/design/17-release-plan.md`). The comment is inert boilerplate from the
     reseed; it must not ship in the published notes.
   - Body grouped under these `##` section headings only, in this order, omitting
     any that don't apply: `Added`, `Changed`, `Deprecated`, `Removed`, `Fixed`,
     `Security`. (This vocabulary is enforced by `make check-standards`, which now
     lints `unreleased.md` too.)
   - Each entry leads with its roadmap ID in ROADMAP.md's own shape,
     ``- **`1.2.0-F35` — <title sentence>.** <body>``, and is separated from its
     neighbour by a `---` rule. Both are enforced by `make check-standards`.
   - The title states the behaviour **after** the change, never the defect (a bug's
     ROADMAP title names the bug: rewrite it). The body labels its parts:
     `**Before:**` what it did (required on a `B` entry, otherwise when the change
     replaces a behaviour), then `**Now:**` what it does (required on every
     entry), so a reader never has to infer from tense which behaviour a sentence
     describes. Each part is a nested bullet of its own under the title, never run
     together on one line. `make check-standards` enforces the labels, their order
     and the layout.
   - When one ID files **more than one entry in the same section**, each carries a
     `(n/N)` facet suffix — ``- **`1.2.0-F35` (1/2) — <title>.**`` — numbered in
     document order, so a repeat reads as one facet of a larger item rather than a
     duplicate filing. Cross-section repeats (a `Changed` and a `Removed` entry for
     the same item) carry none. Merging or splitting entries during reconciliation
     changes `N`: `make check-standards` fails on a stale denominator.
   - Flag breaking changes with a **Breaking:** prefix opening the body under
     `Changed` or `Removed`, including the migration path.

   Reconcile, don't transcribe: merge duplicate/overlapping bullets, group related
   entries, fix mis-filed sections, add any entry a landing commit forgot, drop
   pure-noise lines, and never reference competing projects by name. Retain the
   roadmap IDs, including cross-references cited in an entry's body.

5. **Lint, then start the release branch with the notes commit.** Run `make
   check-standards` (it lints the accumulator) and fix anything it reports. Then,
   from an up-to-date `main` (`git fetch origin && git status -sb` shows no
   divergence) with the reconciliation as the only change:

   ```bash
   git switch -c release/vX.Y.Z          # X.Y.Z from step 1's confirmed bump
   git add docs/release-notes/unreleased.md
   git commit -m "Reconcile release notes for X.Y.Z"
   ```

   If reconciliation needed no edits, still cut the branch (it starts with no
   commit of its own). Don't push it: Phase 2 of the release prompts for `git push
   -u origin release/vX.Y.Z` together with the tag. Commit only
   `unreleased.md`: the release preflight refuses a release branch that changes any
   other file, since that edit would reach `main` through the release PR without a
   review of its own. **Do not rename or date-stamp**: Phase 1 renames, stamps,
   reseeds and makes the `release:` commit on top of this one. Tell the user the
   branch is ready and that `make release-<bump>` runs from it.

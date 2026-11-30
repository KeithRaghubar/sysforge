---
name: quick-pr
description: Land a small change that is sitting on main (a notes.txt -> ROADMAP triage, a retag, an internal-doc or CLAUDE.md fix, a typo) by moving it to a short-lived chore branch, running the gates it touches, committing, pushing and opening the PR for Keith to merge. main rejects direct pushes (ruleset: PR + `gates` check required), so use this whenever there are staged or edited files on main that are too small for a feature branch and the user says things like "ship this", "land the triage", "quick PR", "get this onto main", or asks how to commit a small change on main. Not for code under sysforge/ or shipped files: those follow the normal feature-branch flow.
---

# quick-pr

`main` is protected by a repository ruleset: every change needs a PR and a green
`gates` check, the branch must be up to date with `main`, and **0 approvals** are
required. So a small PR is cheap: the only real cost is the ceremony, and this
skill does the ceremony. It is also worth doing properly because `gates` lints exactly
what small edits get wrong (hand-picked roadmap IDs, missing priority tags, a stale
Planned table).

Invoking this skill means the user has authorized the commit and push for this one change.
The `no-git-commits` hookify warning will fire. That is expected here, so don't stop to
ask again. **Never merge** (no `gh pr merge`, not even `--auto`). Keith merges.

## 1. Check that it qualifies

```bash
git branch --show-current          # must be main; on another branch, just commit there
git fetch origin && git status -sb # main must not be behind origin/main
git status --short
```

- **Decide what goes in.** Take what is staged. If nothing is staged, take the files
  you edited for this change. Never `git add -A`: Keith often has unrelated dirty
  files (PKGBUILD edits, WIP) that must stay where they are.
- **Scope check.** If the change touches `sysforge/`, `etc/sysforge/`, `PKGBUILD*`,
  completions, hooks, or the man page, it is not a quick PR. It needs a release-note
  entry, a surface regen, and so on. Stop and say so, then use the normal
  `<type>/<slug>` branch flow.
- **IDs and release notes.** Internal docs (ROADMAP, notes triage, design, CLAUDE.md)
  carry no roadmap ID and need no release-note entry. Two kinds of change need both:
  - a user-facing doc fix (`docs/guides/`, `docs/concepts/`, README) gets a `DOC` ID;
  - contributor tooling (`.claude/` skills, agents or hooks, `tools/`, `tests/`,
    `Makefile`) gets a `DEV` ID.

  Allocate the ID with `make next-id TYPE=DOC|DEV`. Add its entry under `## Changed` in
  `docs/release-notes/unreleased.md`, in ID order and `---`-separated. Do both before
  you continue.
- `notes.txt` is untracked. A triage commit carries only the ROADMAP side.

## 2. Run the gates the change touches, before pushing

A CI failure costs a whole push-and-wait round trip, so check locally first. Pick the
gates by the files changed (`make print-gates` lists all of them):

| Touched | Run |
|---|---|
| `ROADMAP.md`, `docs/ROADMAP-ABANDONED.md` | `make roadmap-table` (regenerates the table), then `make check-roadmap-table check-standards` |
| `docs/design/*` | `make design`, then `make check-design check-standards` |
| `CLAUDE.md`, `sysforge/CLAUDE.md`, other docs, release notes | `make check-standards` |
| `tests/`, `tools/`, `Makefile` | `make lint` plus the relevant tests (`make test-x`) |
| `.claude/` | `make check-standards` (it checks the release-note entry for the `DEV` ID) |

Also run `make check-personal` on every change. It is a CI gate too, and a doc edit can
easily slip a home path or other personal detail past it.

If a regenerating target rewrote a file, stage that file too. Fix any failure before
moving on.

## 3. Branch, commit, push

Branch from the current `HEAD`. The staged changes move with you:

```bash
git switch -c chore/<slug>     # e.g. chore/triage-2026-11-29, chore/claude-md-gates
git add <only the files from step 1/2>
git commit -F <scratchpad>/msg.txt
git push -u origin HEAD
```

Commit message: conventional-commit style, e.g. `docs(roadmap): triage notes.txt
(4.0.0-F3, F4, B19)`, listing any IDs that were filed. Use `docs(...)` for doc and
ROADMAP changes and `chore(...)` for tooling. No em-dashes. The body says in a line or
two what was filed, retagged or fixed. End with the `Co-Authored-By:` trailer from the
system prompt. Write the message to the scratchpad and delete it afterwards.

## 4. Open the PR

```bash
gh pr create --base main --title "<same as commit subject>" --body-file <scratchpad>/body.md
```

Body (no em-dashes, since it may become the merge commit message):
- **Summary**: bullets for what changed (the IDs filed or retagged, or the docs touched).
- **Gates run locally**: the exact `make` targets from step 2.
- **Test tier**: "Docs/ROADMAP only; no code paths, unit tier not applicable", or name
  the tier that applies.
- The Claude Code attribution line.

Delete the body file afterwards.

## 5. Return to main and report

```bash
git switch main
```

Going back means the next small change starts from `main` again instead of piling
onto this branch. Leave the chore branch alone: GitHub deletes it on merge if that's
enabled, otherwise `commit-commands:clean_gone` handles it later.

Report the PR URL, the gates that passed, and the merge command for Keith to run himself:

```
gh pr merge <n> --auto --squash    # merges once `gates` passes
```

If `main` moves before it merges and the strict up-to-date rule blocks the merge, Keith
can click "Update branch" in the PR. Don't force-push.

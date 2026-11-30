# sysforge (unreleased)

<!--
Running accumulator for the next release. Every landing commit that COMPLETES a
ROADMAP item appends its entry here (in the same commit that drops the item from
ROADMAP.md), under the matching Keep a Changelog section — one of Added, Changed,
Deprecated, Removed, Fixed, Security, in that order. An entry leads with its
roadmap ID, in the same shape ROADMAP.md entries use:

    - **`1.2.0-F35` — <title sentence>.** <body>

    ---

    - **`1.2.0-F36` — …

Entries are separated by a `---` rule and kept in ascending ID order within each
section. Flag breaking changes with a **Breaking:** prefix opening the body, plus
the migration path. At release time tools/release.sh (Phase 1) renames this file
to vX.Y.Z.md, stamps the `# ` title with the version and date, and reseeds a fresh
accumulator. Run the release-notes skill first to reconcile/lint the entries and
finalize the one-line summary below (drop this comment). Keep a Changelog:
https://keepachangelog.com/en/1.1.0/
-->

## Changed

- **`4.0.1-DEV1` — every multi-line block of the release runbook is one `make` target.** Pasting Stage 7's `sysforge-git` AUR block broke its `git clone` line in the middle, so it cloned into `/tmp/aur-sysforge-`, and each later `cp` and `cd` failed against a directory that did not exist. `tools/release_steps.sh` now runs each block as a unit that stops at its first failure, behind `make release-hygiene`, `release-regen`, `release-static`, `release-coverage-restamp`, `release-container`, `release-vm-stable`, `release-vm-git`, `release-pr`, `release-merge`, `release-aur` (or `release-aur-stable` and `release-aur-git`) and `release-setup KEYID=`, and `docs/RELEASE-CHECKLIST.md` names them in place of the pasted commands. The AUR steps clone into a fresh temp dir they remove afterwards, read the version from `pyproject.toml`, refuse a `PKGBUILD` or gitignored `.SRCINFO` that is not at it, and push nothing on a second run. The checks that each have their own checklist box (`ci-local`, `coverage-ratchet` and `audit`, and the two container smokes) all run and are reported one per line, with a smoke's exit `3` shown as an unavailable harness, which `make`'s own exit `2` would hide. The VM steps stop the VM even when a test fails. The release script's closing message names the Stage 7 targets.

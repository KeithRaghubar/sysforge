# sysforge (unreleased)

<!--
Running accumulator for the next release. Every landing commit that COMPLETES a
ROADMAP item appends its entry here (in the same commit that drops the item from
ROADMAP.md), under the matching Keep a Changelog section — one of Added, Changed,
Deprecated, Removed, Fixed, Security, in that order. An entry leads with its
roadmap ID, in the same shape ROADMAP.md entries use:

    - **`1.2.0-F35` — <title sentence>.** **Now:** <body>

    ---

    - **`1.2.0-F36` — …

The title states the behaviour AFTER the change, never the defect (rewrite a
bug's ROADMAP title). The body labels each part, so no sentence leaves the reader
guessing whether it describes the old behaviour or the new one:

    - **`1.2.0-B7` — <the behaviour now>.** **Before:** <what it did>. **Now:** <what it does>.

`**Now:**` is required on every entry, `**Before:**` on every `B` entry (and on
any other entry that replaces a behaviour); make check-standards enforces both.
Entries are separated by a `---` rule and kept in ascending ID order within each
section. Flag breaking changes with a **Breaking:** prefix opening the body, plus
the migration path. At release time tools/release.sh (Phase 1) renames this file
to vX.Y.Z.md, stamps the `# ` title with the version and date, and reseeds a fresh
accumulator. Run the release-notes skill first to reconcile/lint the entries and
finalize the one-line summary below (drop this comment). Keep a Changelog:
https://keepachangelog.com/en/1.1.0/
-->

## Changed

- **`4.1.0-F1` — every `doctor` section ends with a verdict, and the mesa checks say what they found.** **Before:** a section whose only finding was informational (`graphics`'s `session_type` line) printed neither its clean message nor anything about its checks, just `1 finding(s), 0 error(s)`. So `sysforge doctor system --graphics` on a healthy system read like a problem report, and the three mesa tests that passed were named only at `-vv`. **Now:** each section ends `<section>: N check(s) ran, S skipped; W warning(s), E error(s).`, and its clean message prints whenever nothing is a warning or an error. The mesa tests print what answered, for example `[OK] mesa_egl: llvmpipe (LLVM 23.1.7, 256 bits)` and `[OK] mesa_vulkan:` followed by the Vulkan devices mesa found. `doctor --json` adds them under each section's `roster.passed`, as `check` and `detail` pairs. `--findings-only` still shows a clean section as its header alone.

## Fixed

- **`4.1.0-B1` — the shipped `lib32` profile changes only the compiler.** **Before:** `[profiles.lib32]` extended `hardened`, so uncommenting the example `lib32-*` rule to build 32-bit packages with gcc also turned on that profile's extra hardening flags. **Now:** it extends `standard`, the default profile, and only sets gcc. If you have edited your `profiles.toml`, it keeps the old line until you change it. To have the hardening flags, set `extends = "hardened"`.
- **`4.1.0-B2` — `revert-to-stock` swaps an AUR build for the repo package it stands in for.** **Before:** a source-built AUR package such as `vulkan-icd-loader-git` was reverted with `pacman -S vulkan-icd-loader-git`, which no repo carries, so pacman stopped with `target not found` and the remaining targets were not processed. The `sysforge doctor system --graphics` hint names every source-built member of the mesa stack, so its suggested command failed this way whenever the stack held a `-git` package. Naming a split pkgbase and its members together, as the hint does, also reinstalled each member again on its own. **Now:** a package no sync repo carries is reverted to the one repo package it supersedes (it `conflicts` with and `provides` that name, as `-git` packages do): `vulkan-icd-loader-git` is replaced by `vulkan-icd-loader` in one `pacman -S`, which confirms the conflict. A package that supersedes no repo package is skipped and the reason names `sysforge uninstall` instead. A target an earlier one already reverts (`vulkan-radeon` after `mesa`) is skipped, so a split set is one transaction. `self-uninstall` still keeps AUR builds installed.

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

## Added

- **`4.1.0-F2` — `sysforge graphics` lists, checks and reverts the graphics stack.** **Before:** nothing listed the graphics packages installed or said which ones sysforge had built, and reverting them meant naming each package to `revert-to-stock` by hand. `doctor pkg --graphics` checked a fixed list of names, which missed many `-git` builds (`wayland-git`, `vulkan-icd-loader-git`), compositors and most Vulkan drivers. **Now:** the graphics stack is every installed package with a graphics role, found from the files it installs: compositor, Wayland session, XWayland, X server, Wayland, OpenGL/EGL driver, EGL vendor and platform, GL dispatch, GBM, Vulkan driver, loader and layer, VA-API and VDPAU, DRM and the kernel driver, `lib32` builds included. A library mesa only links (LLVM, glibc) is not in it. The new `graphics` command works on that stack:
  - `sysforge graphics list` (also bare `sysforge graphics`) prints one row per package with its version, whether sysforge built it (`BUILD`) and its roles. `--source-built` shows only the packages sysforge built. `--json` prints one document with `schema`, `kind` (`graphics-list`) and `packages`, each carrying `name`, `version`, `build_mode`, `roles` and `lib32`.
  - `sysforge graphics check` runs the `doctor system --graphics` checks, then the linkage check over every graphics package and its direct dependencies, as one report. `--perf` adds the graphics-performance checks, and `--findings-only` and `--json` work as they do for `doctor` (the JSON document has scope `graphics`).
  - `sysforge graphics revert-to-stock` reverts every graphics package sysforge built to the repo package, with `revert-to-stock`'s prompt, `--yes`, `--dry-run` and `--state-dir`. Its run log is `sysforge log --verb graphics-revert-to-stock`. Packages without a graphics role, such as a source-built `llvm-libs`, are not reverted (a split package's other members are, with it). A package that another installed package still depends on by name, such as `egl-wayland-git` while a `lib32-egl-wayland-git` with no repo package stays, is skipped, and the plan names the package to revert or uninstall first, so the run never stops halfway.

  `doctor pkg --graphics` now checks the same stack. When the mesa check after an update fails, its hint names `sysforge graphics revert-to-stock`, plus `sysforge revert-to-stock` with any source-built package outside the stack.

---

- **`4.1.0-F3` — `sysforge graphics drivers` shows which mesa drivers the next build keeps.** **Before:** with `[mesa] filter_drivers` on, the gallium and Vulkan drivers a mesa build keeps were decided inside the build, and no command showed what the next build would keep or whether the installed mesa had the same set. **Now:** `sysforge graphics drivers` prints both lists and where each comes from (a `[mesa]` override, the GPUs the hardware stage recorded, or the GPUs detected now), with the software drivers that are always kept marked. For each source-built mesa it also prints the lists that build was made with, and which drivers the next build adds or drops. With filtering off it says that every driver is built. `--json` prints one document with `schema`, `kind` (`graphics-drivers`), `filter_drivers`, `gallium` and `vulkan` (each `null` with filtering off, else carrying `drivers`, `source` and `baseline`) and `installed`, one entry per source-built mesa with its `pkgbase`, `version` and recorded `gallium` and `vulkan` lists. Surface: new sub-command `graphics drivers` with `--json` and `--state-dir`.

---

- **`4.1.0-F4` — reverts can run as one pacman transaction.** **Before:** `revert-to-stock` and `graphics revert-to-stock` ran one `pacman -S` per package and stopped at the first failure, leaving the packages before it reverted. **Now:** that is still the default, and `sysforge.toml` has a new `[revert]` section whose `transaction` key chooses it: `"per-package"` (the default) or `"single"`, which reverts every package in one `pacman -S`, so a failure changes nothing. A kernel build that sysforge renamed still reverts on its own, after the others. Without the section, reverts stay per-package.

---

- **`4.1.0-F6` — after each pacman transaction, sysforge names the builds it left needing a library that is gone.** **Before:** a repo upgrade that changed a library's soname removed the old library file, and a package you built that still needed it failed the next time it started. pacman allowed the upgrade, because such packages usually depend on the library by name. On 2026-12-20 `libdisplay-info` went from 0.3.0 to 0.4.0, `cosmic-comp-git` could no longer start, and the next boot ended at a text console. **Now:** a new pacman hook, `sysforge-linkage.hook`, checks the packages sysforge can rebuild (AUR and other foreign packages, and the repo packages it builds from source) after every transaction. If one needs a library that is no longer installed, pacman's output ends with the package, the file and the library, and the command to rebuild it, for example `cosmic-comp-git: /usr/bin/cosmic-comp needs libdisplay-info.so.3` and `sysforge build cosmic-comp-git`. The next `sysforge update` rebuilds the flagged packages it tracks, with `needs a library that is gone` as the reason in its plan, and `--dry-run` lists them. It names the others with their `sysforge build` command. The hook only warns and never fails the transaction. `sysforge setup` installs it on an existing system.

---

- **`4.1.0-F7` — `sysforge extras` lists packages this machine doesn't need, and which extras are useful.** **Before:** nothing said which optional packages matter on a given machine. A system with every Vulkan driver installed kept them all, since pacman counts a package you installed yourself as wanted. **Now:** `sysforge extras` reports on the graphics stack and the desktop, and changes nothing. It lists the Vulkan drivers for hardware the machine doesn't have, with one `pacman -Rs` command that pacman has confirmed breaks nothing and the space it frees; the optional packages installed, with when each is useful; and a few extras that fit the GPU or desktop. `extras graphics` and `extras desktop` report on one, and `--json` prints one document (kind `extras`): `schema`, `kind` and `stacks`, each with `stack`, `subject`, `not_needed`, `undecided`, `removal` (`command`, `size`, `also_removed`, `blocked`), `optional`, `suggested` and `notes`, and a `name` and `reason` per package. It never calls a desktop package unneeded, and rules out no driver when it can't identify every GPU.

## Changed

- **`3.5.0-DEV26` — a release-time run of the real toolchain → kernel chain checks what built the kernel.** **Before:** only `96-toolchain-kernel-handoff`, with a registered clang standing in for a built one, checked the handoff; no release step built the real chain. **Now:** `make release-provenance` (`tools/toolchain-kernel-provenance.sh`, stage 4c of `docs/RELEASE-CHECKLIST.md`, minor and major releases) runs `run toolchain` then `run kernel` on the workstation. It then checks that the kernel's `.comment` section names the clang version the toolchain stage recorded, that the kernel's record carries the toolchain variant that stage left, and that `update --dry-run --include-stage-owned` shows no toolchain drift for it. With the stock LLVM suite swapped in (skipped when the toolchain is the repos' LLVM), it checks that the kernel shows as drifted, and on any exit it puts the SysForge suite back with `run toolchain --install-only`. `--skip-build` re-checks the last builds; `--no-drift-leg` changes nothing on the system.

---

- **`3.5.0-DEV33` — an end-to-end scenario for unattended runs.** **Now:** `47-unattended` runs each command with stdin closed, in a new session with no controlling terminal, under a 10-minute timeout. `update --unattended` and `update --yes` refuse a PKGBUILD change awaiting review: they exit 1, report it under "Refused at review" and rebuild nothing. `build --unattended` refuses a repo package that was never opted in and saves no opt-in. `uninstall --yes` completes. `update` adds no repo packages, so the opt-in refusal is exercised through `build`.

---

- **`3.5.0-DEV34` — the end-to-end tier covers `--frozen`, `--no-frozen` and `--thaw`.** **Before:** `90-source-policy` covered only `freeze_sources` in the config. **Now:** it also checks that `--frozen` refuses a clone with the config off, `--no-frozen` lets one through with it on, and `--thaw` lets through the named package only.

---

- **`4.0.1-DOC3` — the README shows what SysForge is before it explains it.** **Before:** the README opened with a dense paragraph on compiler techniques and one recording, and nothing said which guides had one. **Now:** it opens with one sentence, a diagram of the loop from PKGBUILD to `sysforge update`, and two captioned recordings: building a package, and rebuilding it after a flag change. Links to guides with a recording are marked **▶ recording**, and the sections below are shorter, with the detail left to the guides.

---

- **`4.0.1-F6` — a reviewed kernel build shows the progress bar once the config menu closes.** **Before:** with the config review on (the default at a terminal), the build kept the whole terminal until it ended, so the hour of compiling after `nconfig` showed no progress bar. **Now:** when the menu closes, the bar comes back on the bottom row with the step, the elapsed time and the `kbuild N%` count, and later prompts still work. The compile now counts toward the recorded build time, which before left out a reviewed build entirely. The same applies to any `--interactive` build that opens a full-screen program; one that opens none keeps the whole terminal, as before.

---

- **`4.1.0-DEV1` — `tools/dev_install.sh` replaces stale copies of sysforge's own hook files.** **Before:** any regular file at a target path was skipped as possibly package-owned, so hooks and the helper an earlier `sysforge setup` had copied into place stayed as they were. An old `pacman-hook-helper.sh` without the `linkage` kind then answered `sysforge-linkage.hook` with an empty sentinel and never ran the scan. **Now:** it asks `pacman -Qo`: a file a package owns is still skipped, as is an unowned file that differs from the checkout (a config with local edits). An unowned file identical to the checkout, or an unowned copy of a hook or the helper, is replaced by the symlink.

---

- **`4.1.0-DEV2` — the unit suite never reads the host's makepkg paths.** **Before:** most tests resolved `PKGDEST`, `BUILDDIR`, `SRCDEST` and `LOGDEST` from the developer's own `makepkg.conf`, so with `PKGDEST` set six BOLT tests ran `bsdtar` over every real llvm and clang package there, and results could differ from CI's. **Now:** every test gets a stand-in `makepkg.conf` and none of those variables, and a test that reads the real `/etc/makepkg.conf` fails.

---

- **`4.1.0-DEV3` — the test suite fails when Arch splits, renames or drops a package sysforge handles.** **Before:** the unit tests stubbed the repos, so they kept passing after such a change: `clang-libs` splitting out of `clang` was found by a broken `bench toolchain`. **Now:** `tests/test_repo_layout.py` reads the sync databases pacman last downloaded, without using the network. It checks that every official package sysforge names still exists, and that the gcc, llvm, mesa, kernel, rust and NVIDIA PKGBUILDs still build exactly the packages in `tests/data/repo_layout.json`. The failure names each package that appeared or went. `make repo-layout` rewrites the snapshot once the change is handled.

---

- **`4.1.0-DEV4` — the post-install smoke test expects every pacman hook the checkout ships.** **Before:** `tools/smoke.sh` expected exactly four, so adding `sysforge-linkage.hook` (`4.1.0-F6`) failed `make release-container` and the VM smoke on a correct package. **Now:** it counts the hooks in `etc/pacman.d/hooks/`, so a new hook needs no edit there, and one missing from the package still fails.

---

- **`4.1.0-DOC1` — the `depends_all` example in `profiles.toml` names a package Arch is keeping.** **Before:** the comment used `gcc-libs`, which Arch removes with its next gcc release. **Now:** it uses `libgcc`.

---

- **`4.1.0-DOC2` — the guides describe the toolchain stage and `update --sysupgrade` as they work now.** **Before:** getting started said `--sysupgrade` upgrades after the builds, and offered sysforge's own optimized LLVM without saying that build is deprecated. The fresh-install guide said the toolchain stage always builds LLVM with PGO. The list of what sysforge touches left out the `pacman -Syu` that `update` runs under `repo_mode = "build_from_source"`, and the hook that checks for missing libraries (`4.1.0-F6`). **Now:** the upgrade comes first, the toolchain stage installs the repos' LLVM or builds it, the PGO build is marked deprecated, and every case that runs `pacman -Syu`, and all five pacman hooks, are listed.

---

- **`4.1.0-F1` — every `doctor` section ends with a verdict, and the mesa checks say what they found.** **Before:** a section whose only finding was informational (`graphics`'s `session_type` line) printed neither its clean message nor anything about its checks, just `1 finding(s), 0 error(s)`. So `sysforge doctor system --graphics` on a healthy system read like a problem report, and the three mesa tests that passed were named only at `-vv`. **Now:** each section ends `<section>: N check(s) ran, S skipped; W warning(s), E error(s).`, and its clean message prints whenever nothing is a warning or an error. The mesa tests print what answered, for example `[OK] mesa_egl: llvmpipe (LLVM 23.1.7, 256 bits)` and `[OK] mesa_vulkan:` followed by the Vulkan devices mesa found. `doctor --json` adds them under each section's `roster.passed`, as `check` and `detail` pairs. `--findings-only` still shows a clean section as its header alone.

---

- **`4.1.0-F5` — `update --sysupgrade` runs `pacman -Syu` before it builds.** **Before:** the system upgrade was the run's last step, after every build was installed, so each build compiled and linked against the repo state the upgrade then replaced. On 2026-12-20 the run's trailing `-Syu` upgraded the LLVM suite `23.1.7-3 → 23.1.7-4` 26 seconds after the run installed its builds: every one was recorded as built with the old clang, and the next run reported 65 packages as toolchain drift. A library soname bump in the same upgrade left the run's own builds linked against the removed library. **Now:** with `--sysupgrade` or `[build] system_upgrade = true`, the upgrade runs first, and the drift and version checks, the plan and the builds all see the upgraded system. At a terminal that confirms the plan, it first lists what it will upgrade and asks `Upgrade the system now? [Y/n]`; declining changes nothing. When the upgrade would replace a package SysForge builds (a repo package needs a newer version of it, and pacman would take the repo build despite `IgnoreGroup = sf-build`), it runs after the builds as before, and the run warns with the package's name. `--dry-run` shows the upgrade as running before the builds. Surface: the help text of `--sysupgrade`, `--no-sysupgrade` and `--no-sysupgrade-report` on `update` describes the new order.

## Fixed

- **`4.0.1-B8` — the `run` commands follow the `packages.toml [build]` defaults for `persist_log`, `cache_report` and `abi_check`.** **Before:** `build` and `update` read these three keys, but `run packages`, `run toolchain`, `run kernel` and `run pipeline` used only their flags, so a configured `true` did nothing there, and the flags could only turn a setting on. **Now:** those four commands read the keys too, and each flag has a `--no-` form that turns a configured default off for one run. The shipped `packages.toml` comment names the commands that read the keys. Surface: new flags `--no-persist-log`, `--no-cache-report` and `--no-abi-check` on `run packages`, `run toolchain`, `run kernel` and `run pipeline`.

---

- **`4.0.1-B11` — a stage's change summary counts a reinstall at the same version and size as a rebuild.** **Before:** the summary compared only each package's version and installed size, so a stage that reinstalled packages without changing either (`run toolchain --bolt-only` over an already-BOLTed install, or any repackage that kept its size) printed `no package changes (nothing to apply)` right after pacman had reinstalled them. **Now:** it compares the package's build date too, so those packages are listed under **Rebuilt (same version)** and counted as rebuilt. When the size did not move, the row names it once instead of a `+0 B` change.

---

- **`4.0.1-B14` — a missing dependency no repo carries is reported as an AUR dependency to build, not as version skew.** **Before:** whenever makepkg could not install a dependency, sysforge warned that related PKGBUILDs were probably at different versions and suggested `sysforge fetch` and a forced rebuild. For an AUR dependency that had never been built (on 2026-12-06, four makedepends of `lib32-imlib2`, after an earlier dependency failed) that advice repeats the failure. **Now:** the missing names are checked against the repos. A name a repo carries keeps the version-skew hint. A name no repo carries is reported as an AUR dependency that is not built or installed, with the `sysforge build <dep>` command to run, a pointer to `sysforge state failed` when that dependency failed to build earlier, and, for a sandboxed build, the note that a package built on the host may be missing from the local repo.

---

- **`4.0.1-B16` — every log-file line carries its date as well as its time.** **Before:** lines were stamped with the time only and the date was in the session header, so a line found with `grep` or `tail` in a log that spans weeks could be read as the wrong day's. **Now:** each line starts `YYYY-MM-DD HH:MM:SS`, and the `# date:` lines written at midnight are gone. Terminal output is still unstamped.

---

- **`4.1.0-B1` — the shipped `lib32` profile changes only the compiler.** **Before:** `[profiles.lib32]` extended `hardened`, so uncommenting the example `lib32-*` rule to build 32-bit packages with gcc also turned on that profile's extra hardening flags. **Now:** it extends `standard`, the default profile, and only sets gcc. If you have edited your `profiles.toml`, it keeps the old line until you change it. To have the hardening flags, set `extends = "hardened"`.
- **`4.1.0-B2` — `revert-to-stock` swaps an AUR build for the repo package it stands in for.** **Before:** a source-built AUR package such as `vulkan-icd-loader-git` was reverted with `pacman -S vulkan-icd-loader-git`, which no repo carries, so pacman stopped with `target not found` and the remaining targets were not processed. The `sysforge doctor system --graphics` hint names every source-built member of the mesa stack, so its suggested command failed this way whenever the stack held a `-git` package. Naming a split pkgbase and its members together, as the hint does, also reinstalled each member again on its own. **Now:** a package no sync repo carries is reverted to the one repo package it supersedes (it `conflicts` with and `provides` that name, as `-git` packages do): `vulkan-icd-loader-git` is replaced by `vulkan-icd-loader` in one `pacman -S`, which confirms the conflict. A package that supersedes no repo package is skipped and the reason names `sysforge uninstall` instead. A target an earlier one already reverts (`vulkan-radeon` after `mesa`) is skipped, so a split set is one transaction. `self-uninstall` still keeps AUR builds installed.

---

- **`4.1.0-B3` — `revert-to-stock` reverts every member of a split set when one member is named before its pkgbase.** **Before:** `sysforge revert-to-stock wayland-docs-git wayland-git` reverted `wayland-docs-git`, then skipped `wayland-git` as already reverted with it, so `wayland-git` stayed installed. **Now:** a package named on its own covers only itself, so the pkgbase named after it still reverts the rest of the set. Name the pkgbase first to revert the whole set in one transaction.

---

- **`4.1.0-B4` — the linkage check finds libraries where the system's loader finds them.** **Before:** `sysforge doctor pkg` and `sysforge graphics check` warned about healthy repo packages, and counted them as affected (exit 1): `systemd`'s libraries `NEEDED lib 'libsystemd-shared-*.so' not found in ldconfig cache`, though they load it from `/usr/lib/systemd`, and `nvidia-utils`'s pkcs11 libraries `undefined versioned symbol not found in any NEEDED lib: dlopen@GLIBC_2.2.5`, though `dlopen` is in the `libc.so.6` that `libdl.so.2` loads. **Now:** the check looks where the loader does: a library's own search path (`RUNPATH`), the system library cache, then the library's own directory, and accepts a symbol from any library loaded along with the one it names. A symbol none of them provides is still reported.

---

- **`4.1.0-B5` — the linkage check covers programs, and finds any library they need that is gone.** **Before:** `sysforge doctor pkg` and `sysforge graphics check` checked only a package's `.so` files, and reported a missing library only when a versioned symbol pointed at it. When a repo upgrade moved `libdisplay-info` from 0.3.0 to 0.4.0, `libdisplay-info.so.3` was removed; `cosmic-comp-git`'s `/usr/bin/cosmic-comp` still needed it, so the compositor could not start and the next boot ended at a text console, while `graphics check` reported nothing. **Now:** every program and library a package installs is checked, and each library it needs that the system loader cannot find is reported, for example `cosmic-comp: NEEDED lib 'libdisplay-info.so.3' not found`. For a package you built (AUR or sysforge-built), the fix shown is `sysforge build <package>`, and with `--suggest` that package is its own rebuild candidate, which `--apply` rebuilds.

---

- **`4.1.0-B6` — `build` exits 1 when it refuses an argument without a terminal.** **Before:** with no terminal (or with `--unattended`), `build` of a repo package that was never opted into source builds logged an error, skipped it and exited 0, so a script or timer read the refusal as success; a `--cleansrc` purge refusal did the same. **Now:** either refusal makes the run exit 1 once the rest of the batch is built, as a refusal at review already did. Declining the opt-in at the prompt still exits 0. Found by the new `47-unattended` scenario; `20-repo-optin` now expects the exit code.

---

- **`4.1.0-B7` — a command started with stdin closed runs as one with no terminal.** **Before:** started with stdin closed (`sysforge update --yes <&-`, as some job runners start commands), any command that checks for a terminal before asking crashed with a traceback (`'NoneType' object has no attribute 'isatty'`), and the next file sysforge opened took the closed descriptor, which its child processes then inherited as their stdin. **Now:** sysforge opens `/dev/null` as stdin first, so the run behaves as it does with `</dev/null`: it asks nothing and refuses what needs an answer. Found by the `47-unattended` scenario in CI.

---

- **`4.1.0-B8` — `update` uses a split package's build record whichever member it reads first.** **Before:** when one member of a pkgbase had a source-built record and another had none (its `-debug` package, or a sibling recorded only as installed from pacman), `update` sometimes took the directory of the member without one (`pkgbuild_src_dir/<pkgbase>`), warned `pkgbuild_dir … not found; skipping` and left the package unchecked even with a newer version waiting. Which member it read first changed from one run to the next. **Now:** the member with the build record decides where the PKGBUILD is, on every run. Found by the `47-unattended` scenario in CI.

---

- **`4.1.0-B9` — with `[aur] enabled = false`, a PKGBUILD directory of your own still builds.** **Before:** `sysforge build <dir>` on a directory holding a PKGBUILD but no `.git` failed with `source sync failed: AUR disabled ([aur] enabled = false)`: with no git checkout, sysforge assumed a sync would clone the package from the AUR, though the directory was already there with nothing to clone or fetch. **Now:** the AUR is assumed only when a sync really would reach it: there is no directory or no PKGBUILD to build from (a sync clones it), or the directory is a git checkout whose `origin` is the AUR or cannot be read. A directory with a PKGBUILD and no `.git` builds, and `update` keeps it. The comment on `[aur] enabled` in the shipped `sysforge.toml` says so.

---

- **`4.1.0-B10` — the toolchain hook watches gcc's split runtime libraries.** **Before:** `sysforge-toolchain.hook` listed `gcc` and `gcc-libs`, so on a system without `gcc` an upgrade of the libraries themselves, now in `libgcc` and `libstdc++`, would leave no reminder once Arch drops `gcc-libs`. It also listed `lib32-compiler-rt`, which no official repo has. **Now:** it lists `libgcc` and `libstdc++` too, and `lib32-compiler-rt` is gone. `sysforge setup` updates the hook on an existing system.

---

- **`4.1.0-B11` — a sandboxed build that needs `gcc-libs` after Arch drops it says what to change.** **Before:** with no copy left in the pacman cache, sysforge refused the build and suggested `sysforge build gcc-libs`, which cannot work: Arch replaced that package with `libgcc`, `libstdc++` and others. **Now:** the message lists the replacement packages and says to change the PKGBUILD that depends on `gcc-libs`.

---

- **`4.1.0-B12` — the COSMIC desktop choice installs its terminal.** **Before:** the desktop catalog named `cosmic-term`, which no official repo has, so `pacman -S` failed on it. **Now:** it names `cosmic-terminal`. A `packages.toml` already written with `cosmic-term` keeps the old name until you change it. Found by the new repo-layout test (`4.1.0-DEV3`).

---

- **`4.1.0-B13` — the package description names the library and graphics checks.** **Before:** `pacman -Si`, the AUR page and `sysforge --help` said packages are tuned to your CPU "with PGO, BOLT and LTO", and the man page introduced `run toolchain` as a PGO- and BOLT-optimized LLVM build. BOLT only ever applied to that build, which is deprecated and removed in 5.0.0 (`4.0.1-F7`), PGO is opt-in, and LTO is already Arch's `makepkg` default. **Now:** they say "AUR helper that catches library breakage after every update and diagnoses graphics stack issues", the README opens with those checks and shows how to run them, and the man page describes them and says `run toolchain` sets up gcc or LLVM. Nothing about how packages are built changes: the profiles, `--pgo`, the `--bolt` flags and the `[bolt]` keys still work, and BOLT stays documented as deprecated.

---

- **`4.1.0-B14` — a sandboxed Rust build fetches its git dependencies without needing git in the chroot.** **Before:** the shipped `standard` profile, and those that extend it, set `CARGO_NET_GIT_FETCH_WITH_CLI`, and sysforge passed it into the build sandbox, where git is installed only if the PKGBUILD's `makedepends` list it. A package with a git dependency in its `Cargo.lock` and no such entry (`coppwr`) failed in `prepare()` with `` `git` is not available ``. **Now:** the setting stays on the host, and cargo uses its built-in git support inside the sandbox. Builds outside the sandbox are unchanged.

---

- **`4.1.0-B15` — `update` rebuilds a `-git` package that needs a library that is gone.** **Before:** without `--devel`, `update` skipped a VCS package that the linkage hook had flagged, didn't name it, and cleared the flag, so a `cosmic-comp-git` that could no longer start stayed broken. **Now:** it is rebuilt from the checkout it was last built from, with or without `--devel`. A flagged package the run can't rebuild is named with its `sysforge build` command.

---

- **`4.1.0-B16` — the time pacman waits at its install prompt no longer counts toward a stage's time estimate.** **Before:** `run kernel` with the config review on lets pacman ask `Proceed with installation? [Y/n]`, and the stage's clock kept running until you answered. A prompt left overnight was recorded as hours of `install`, and later runs showed that in their time left. **Now:** the clock stops and the progress bar is hidden while pacman waits for an answer, as they are for sysforge's own prompts. Times already recorded leave the estimate as new runs replace them; deleting `stage_timings.toml` in the state directory clears them at once.

---

- **`4.1.0-B17` — `run kernel` and `run packages` record which compiler build they used.** **Before:** they recorded only the kind of toolchain (`gcc`, `stock_llvm` or `pgo_llvm`), while `build` and `update` also record the compiler's identity. So after clang or gcc was upgraded, toolchain drift never listed a package built by `run packages`, nor the kernel under `update --include-stage-owned`. **Now:** both record it, and such a package is listed as built with an older toolchain. A package built before this gets the record at its next build.

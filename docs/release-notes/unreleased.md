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

- **`3.5.0-F24` — `bench package <pkg>` times an installed package's build with the stock and the sysforge clang.** **Now:** `sysforge bench package <pkg>` builds the package from its PKGBUILD with its resolved profile, once with the stock repo clang (fetched and unpacked as `bench toolchain` does) and once with the installed sysforge clang per round, interleaved, and reports each median, the spread and the stock/sysforge ratio. `prepare()` runs once, and every timed build starts from a pristine copy of the prepared tree, with ccache and sccache off, no download, no checks and no archive. Nothing is installed and the work tree under `BUILDDIR` is removed afterwards. The result is recorded in `bench.toml` under the package. `--runs` (default 3), `--offline` and `--state-dir` work as on `bench toolchain`. Kernel-mode packages build with `kernel.toml`'s compiler. The package must be installed, have its PKGBUILD downloaded and build with clang (exit 2 otherwise); a package the build sandbox would build is refused for now. Surface: new command `bench package` with `--runs`, `--offline`, `--state-dir`.

---

- **`4.0.0-F1` — long-running commands keep the machine from suspending while they work.** **Before:** a multi-hour `run toolchain`, or a long `build` or `update`, could be cut short by idle-suspend unless you wrapped it in `systemd-inhibit` yourself. **Now:** `build`, `update`, `run packages`, `run toolchain`, `run kernel` and `run pipeline` hold a logind block lock on idle-suspend and suspend while they work, and `bench` holds one on idle-suspend only, since a suspend there costs one round rather than hours of build. `systemd-inhibit --list` shows it as `sysforge`. The lock ends with the command, however it ends, a crash included. Without `systemd-inhibit` (a container), or when the lock would need a password (a session that is not the active one, such as SSH), the command runs unprotected, as before, and never asks for the password (`4.0.1-B27`). New config key `[build] inhibit_sleep` (default on) and new global flag `--no-inhibit-sleep` for one run.

---

- **`4.0.0-F2` — the progress bar keeps a running count of packages built and failed.** **Before:** during a batch `build` or `update`, a failed package showed only in the scrollback (quiet at default verbosity) or in the final summary, so a long run gave no sign that something had already failed. **Now:** once the first package finishes, the bar shows `✓ 7  ✗ 1` at its right edge (on the AUR dependency builds too), the fail count red when it is not zero; on a narrow terminal the package name is shortened so the counts stay visible. The source sync in `update` counts the same way, a sync that blocks a package (failed, rate-limited, refused, frozen, AUR disabled) counting as failed. Without a terminal (piped output, `CI`, `NO_COLOR`) each progress line ends ` · 7 ok, 1 failed` instead. Progress lines that count nothing, such as the version check, are unchanged.

---

- **`4.0.0-F3` — the PGO toolchain's intermediate passes build no docs or tests, and the shipped build skips docs by default.** **Before:** Passes 1 to 3 of `run toolchain`'s PGO build, which install nothing, each built LLVM's man pages and every unit-test program, and on a stock `makepkg.conf` also ran the whole test suite (Pass 1's under the instrumented clang). **Now:** they skip all three (`--nocheck`, with the documentation and unit-test builds turned off in the configure), as does the Pass-3 training corpus. The final pass keeps its tests and skips the man pages unless the new `toolchain.toml` key `build_docs` is `true`, so by default the installed clang, llvm, lld, lldb and polly carry no man pages. The device-runtime, libclc and wasi sub-builds still run in every pass. The live-mirror tier checks that the official `llvm` PKGBUILD still sets the options this turns off. `build_docs` is deprecated from the start: it only affects the PGO toolchain build, which `4.0.1-F7` deprecates, and goes with it in 5.0.0.

---

- **`4.0.1-F1` — the build throttle applies to the whole sysforge process.** **Before:** `nice`, `ionice` and `cpu_quota` reached a child only through a prefix someone had added for it (makepkg's wrapper, the sandbox slice, the BOLT cycle's slice), so anything heavy sysforge ran itself, such as the toolchain's `llvm-profdata merge` of the Pass-3 profiles and the mesa profile merge, ran at full priority beside a niced, capped build. **Now:** `build`, `update` and `run packages`/`toolchain`/`kernel` put the `[build]` `nice`, `ionice` and `cpu_quota` on the sysforge process before they start, moving it into a transient `--user` scope for the CPU ceiling without restarting it, so every child inherits them: makepkg, the toolchain's own steps, and `sudo pacman` installs, which run slower under load. `jobs` and `mem_limit` stay per build, as does a profile's own differing value (a profile can make its builds nicer than the process, not less nice). A piece the process cannot take (no `busctl`, a refused move) warns and is applied per build as before, and `--no-throttle`/`--turbo` decide as before. `bench` and `run pipeline` keep the per-build throttle only.

---

- **`4.0.1-F2` — per-run flags for the config settings a run could not change.** **Before:** trying BOLT once meant editing `toolchain.toml` twice, building one package outside the sandbox meant editing `sysforge.toml`, and `[build] inhibit_sleep` and `[safety] llvm_preflight` could be turned off for one run but not back on. **Now:** each setting has a `--X`/`--no-X` pair that decides it for one run and wins over the config either way: `run toolchain --[no-]bolt` (`[bolt] enabled`), `--[no-]docs` (`build_docs`) and `--[no-]bench` (`[bench] after_build`); `build`/`update --[no-]sandbox` (`[security] sandbox_builds`, profiles' `sandbox_builds` included) and `--[no-]snapshot` (`[build] pre_build_snapshot`); the global `--inhibit-sleep` beside `--no-inhibit-sleep`, and `build`/`update`/`fetch --llvm-preflight` beside `--no-llvm-preflight`. The toolchain plan's `bolt:`, `docs:` and `after:` rows, the update plan's `sandbox:` posture and the sandbox log line name the flag when one decided. `--bolt` and `--docs` change the Pass-4 reuse fingerprint like the keys they stand for, so a `--bolt` build is never reused as a plain one. `--install-only` refuses `--[no-]bolt` and `--[no-]docs`, and `--bolt-only` refuses `--no-bolt` and `--[no-]docs`. `--bolt-only`'s refusal now suggests `--no-reuse-built --bolt`. Surface: new flags `--bolt`, `--no-bolt`, `--docs`, `--no-docs`, `--bench`, `--no-bench` on `run toolchain`; `--sandbox`, `--no-sandbox`, `--snapshot`, `--no-snapshot` on `build` and `update`; `--llvm-preflight` on `build`, `update` and `fetch`; global `--inhibit-sleep`. `--bolt` and `--docs`, with their `--no-` forms, are deprecated from the start: they only affect the PGO toolchain build, which `4.0.1-F7` deprecates, and go with it in 5.0.0. The other flags stay.

---

- **`4.0.1-F3` — with build reuse on, `run toolchain` says why a package is rebuilt.** **Before:** with `--reuse-built` (or `reuse_unchanged = true`), a package of the final pass whose inputs had changed was rebuilt without a reason. A minor libffi or xz update could cost a full LLVM build, and finding that out took reading pacman's log. **Now:** `-vv` shows a line per rebuilt package naming what changed since the recorded build, with old and new versions for build dependencies (`llvm: rebuilding, inputs changed: makedep_versions (libffi 3.8.1-1 → 3.8.3-1, xz 5.8.4-1 → 5.8.5-1)`), or saying that no earlier build is recorded or that a built package is gone or was changed. Existing records stay valid. One made before this release can only say that its inputs changed, until a run reuses it and fills in the details.

---

- **`4.0.1-F4` — `toolchain.toml reuse_dep_match` chooses strict or loose dependency matching for Pass-4 reuse.** **Before:** with `reuse_unchanged`, a cached Pass-4 build was reused only when every external build dependency was at its exact `pkgver-pkgrel`, so a patch release of a library llvm links (libffi 3.8.1-1 → 3.8.3-1, xz 5.8.4-1 → 5.8.5-1) re-optimized llvm. **Now:** the new key `reuse_dep_match` takes `"strict"` (the default, unchanged behaviour) or `"loose"`, which compares a dependency that provides shared libraries by those sonames (`libffi.so=8-64`), so a release that keeps them still reuses the build, while a dependency that provides none (cmake, ninja) keeps its exact version. An unknown value warns and uses `"strict"`. The plan's `reuse:` line names the mode, and changing it rebuilds Pass 4 once. `reuse_dep_match` is deprecated from the start: it only affects the PGO toolchain build, which `4.0.1-F7` deprecates, and goes with it in 5.0.0.

---

- **`4.0.1-F5` — `run kernel` counts its steps on the progress bar and shows the kernel build's percentage.** **Before:** the bar showed `kernel` and the elapsed time for the whole run: the kernel build prints no `[done/total]` status as ninja does, so it had no percentage, and the stage did not count its steps as `run toolchain` does. **Now:** the bar reads `kernel 4/7 · build · kbuild 62% · 38m · ~21m left`. The steps are `source`, `config`, `preflight`, `build`, `audit`, `install` and `verify`, and each step's duration is recorded so later runs show the time left. During the build the percentage is measured against the median step count of the last five builds of that kernel, recorded in the new state file `kbuild_steps.toml`; the first build shows its count (`kbuild 1200 steps`) instead, and a build that outgrows the estimate holds at 99%. With the config review open the build has the terminal, so the percentage shows on runs that skip the review (`--no-review-config`, `review_config = false`, `--unattended`); those reviewed builds still record their count.

---

- **`4.0.1-F9` — the sandbox's chroot is kept up to date.** **Before:** sysforge updated only the copy of the chroot that each build uses and then throws away, never the chroot itself (`<sandbox_chroot_dir>/root`). Every sandboxed build repeated all the updates since the chroot was last updated, so builds got slower as it aged. **Now:** the first sandboxed build of a run updates the chroot, and later builds start from that. The time it takes is listed on its own, not as part of the first package's build. If the update fails, sysforge warns and builds anyway, each build updating its own copy as before. `sandbox_update = false` turns both off.

---

- **`4.0.1-F10` — a `lib32` profile and an example rule build 32-bit packages with gcc.** **Before:** with `[defaults] toolchain = "llvm"`, `lib32-*` packages were built with clang, which breaks many 32-bit builds, and the shipped `profiles.toml` did not show how to exempt them. **Now:** `profiles.toml` ships `[profiles.lib32]` (the `hardened` flags, always with gcc) and a commented-out `[[rules]]` example that applies it to every `lib32-*` package. Nothing changes until you uncomment the rule.

## Changed

- **`3.5.0-DEV29` — the build sandbox is tested end to end, in the VM.** **Before:** no end-to-end scenario turned `[security] sandbox_builds` on, because a container cannot start the sandbox, so its bugs showed up only in use. **Now:** `make vm-e2e` runs the new `48-sandbox` scenario in the test VM: a plain build, one that needs another sysforge build from the local repo, a `-git` build and an AUR build, each checked to come from the chroot. `make release-vm-stable` includes it, and it found `4.0.1-B21` and `4.0.1-B22`.

---

- **`4.0.1-DEV1` — every multi-line block of the release runbook is one `make` target.** **Before:** the runbook's blocks were pasted into a shell, and pasting Stage 7's `sysforge-git` AUR block broke its `git clone` line in the middle, so it cloned into `/tmp/aur-sysforge-`, and each later `cp` and `cd` failed against a directory that did not exist. **Now:** `tools/release_steps.sh` runs each block as a unit that stops at its first failure, behind `make release-hygiene`, `release-regen`, `release-static`, `release-coverage-restamp`, `release-container`, `release-vm-stable`, `release-vm-git`, `release-pr`, `release-merge`, `release-aur` (or `release-aur-stable` and `release-aur-git`) and `release-setup KEYID=`, and `docs/RELEASE-CHECKLIST.md` names them in place of the pasted commands. The AUR steps clone into a fresh temp dir they remove afterwards, read the version from `pyproject.toml`, refuse a `PKGBUILD` or gitignored `.SRCINFO` that is not at it, and push nothing on a second run. The checks that each have their own checklist box (`ci-local`, `coverage-ratchet` and `audit`, and the two container smokes) all run and are reported one per line, with a smoke's exit `3` shown as an unavailable harness, which `make`'s own exit `2` would hide. The VM steps stop the VM even when a test fails. The release script's closing message names the Stage 7 targets.

---

- **`4.0.1-DEV2` — an end-to-end scenario runs the BOLT sequence: full run, `--bolt-only`, plain run, BOLT off.** **Before:** four BOLT bugs (`4.0.1-B9` to `4.0.1-B12`) showed only on the run after a successful one, and every test faked its step from a clean start. **Now:** `97-toolchain-bolt` runs the four in order on one system. A stand-in `llvm` package builds a small library in a tree shaped like LLVM's, and the repos' `llvm-bolt` instruments, trains and rewrites it. The scenario checks the rewritten and the kept library, the installed one, the reuse record against the archives on disk, what `build_state.toml` records, that `--bolt-only` compiles nothing, and that the plain run neither rebuilds nor BOLTs twice. It found `4.0.1-B20` on its first run. One check, that a same-size reinstall is listed in the change summary, fails for a bug still open in the roadmap. The new `known_failure` helper marks it, and fails the scenario once the check passes, so the marker is removed with the fix.

---

- **`4.0.1-DEV4` — hardware detection is tested against nine recorded machines.** **Before:** the CPU, GPU and device checks had only been run on the maintainer's own machine, and on made-up input in the tests. **Now:** the tests replay what real machines printed, from Zen 2 to Zen 5, Intel, hybrid graphics and two aarch64 servers, and check what sysforge concludes for each. `tools/add_host.py` turns a user's report into another one. It found `4.0.1-B23`. This covers detection only: nothing has been built on that hardware.

---

- **`4.0.1-DEV7` — dev scripts pass shellcheck 0.12.0.** **Before:** shellcheck 0.12.0 (now in the Arch repos CI installs from) added SC2337 and SC2336, which failed the `lint` gate on six `cmd | grep -q` pipes in `tools/dev_install.sh`, `tools/preflight.sh` and `tools/release.sh`, and on a `cp -r` in `tools/e2e/lib.sh`. Under `pipefail`, `grep -q` can exit before the command feeding it is done, and that command's SIGPIPE then turns a match into a failure, so `release.sh` could decide a tag already on the remote was missing. **Now:** each check feeds `grep -q` from a here-string or a process substitution, so only grep's exit status counts, and the copy uses `cp -R`.

---

- **`4.0.1-DEV8` — the bump evidence names the line the entry is on.** **Before:** `derive_bump` deleted the accumulator's instruction comment before counting lines, so the evidence that `--require-bump` and `tools/release.sh` print cited a line about 28 too early (`## Added, line 7` for an entry on line 35). **Now:** the comment is blanked line for line, so the cited line is the entry's line in the file.

---

- **`4.0.1-DEV9` — `make vm-e2e` runs in a VM that already has sysforge installed.** **Before:** the run installs `sysforge-git` built from `HEAD`, and with the stable `sysforge` package in the VM, pacman's question about removing it was answered no, so the run stopped with "unresolvable package conflicts" before the first scenario. **Now:** the run first removes either flavor from the VM, with `/etc/sysforge`, `/var/lib/sysforge` and `/var/cache/sysforge`, so the scenarios start from a fresh install and not an older version's leftovers (`tools/vm/reset-sysforge.sh`).

---

- **`4.0.1-DOC2` — the comments in the shipped config files match what sysforge does.** **Before:** some were wrong or left things out. `bootstrap.toml` showed `device`, `hostname`, `locale` and `timezone` as if they were defaults, though the run stops without them. `profiles.toml` said `BUILDDIR` works in `[defaults]`, where it is ignored. `toolchain.toml` showed a full `[packages] lib32` list as the default, which is empty, and said the stage builds a custom GCC. `sysforge.toml` said `run toolchain` always runs the LLVM source check, though a run that installs the repos' LLVM has no source tree to check. **Now:** `bootstrap.toml` marks the four required keys and says where to copy the file from. `profiles.toml` lists the three keys `[defaults]` takes, and documents `CC_LD`, `CXX_LD`, `[package_compiler_overrides]` and what happens to a key sysforge does not know. `toolchain.toml` gives the real `lib32` default and describes the stage as it works now. `sysforge.toml` says when the `[safety]` check applies, and which part of it is only for the deprecated PGO build.

## Deprecated

- **`4.0.1-F7` — the PGO and BOLT build of the LLVM toolchain is deprecated, and `pgo = false` puts the stock clang back.** **Before:** `run toolchain` with `compiler = "llvm"` built LLVM with PGO unless `pgo = false` was set. Arch's own clang is now built with PGO and ThinLTO, and a new profile can't be trained on its PKGBUILD, so without a saved profile the run stopped with an error. With `pgo = false`, a sysforge build at the repos' version stayed installed but was recorded as stock. **Now:** a run that uses the PGO build warns that it is removed in 5.0.0. The warning covers `toolchain.toml` `pgo`, `pgo_store`, `pgo_staging*`, `reuse_unchanged`, `reuse_dep_match`, `build_docs`, `[bolt]` and `[packages] training_corpus`; `--rebuild-profdata`, `--reuse-built`, `--bolt`, `--docs`, `--bolt-only` and `--install-only` (and their `--no-` forms); and the `pgo_llvm_toolchain` build mode. With `pgo` unset and no profile to reuse, the run installs the repos' LLVM (or builds it once under `repo_mode = "build_from_source"`) instead of failing. `pgo = false` replaces every LLVM package sysforge built, at any version, and stops tracking them. The `low-friction` preset no longer sets `reuse_unchanged`, and the `performance` preset no longer suggests the PGO build. Choosing gcc or clang, `bench toolchain`, `build --pgo` and kernel AutoFDO/Propeller are unchanged.

---

- **`4.0.1-F11` — `bootstrap.toml`'s `[mirror] age` is now called `latest`.** **Before:** `age` was documented as a number of hours, but it was passed to `reflector --latest`, so `age = 12` kept the 12 most recently synchronized mirrors. **Now:** the key is `latest`, after what it does, and the shipped comment says so. The default is still 12. A file that sets `age` keeps working, with a warning, until 5.0.0; when both are set, `latest` wins.

## Fixed

- **`4.0.0-B5` — a drop-in in a batch no longer auto-confirms the other conflicts in it.** When a built package is a drop-in for an installed one (it `replaces` it, or conflicts with and provides it, as `wayland-git` does `wayland`), the install answers pacman's "Remove …?" question yes, and pacman gives that answer to every conflict question in the transaction. **Before:** an `update` that rebuilt a drop-in in the same batch as a package that merely conflicts with something installed removed that installed package without asking. **Now:** the yes is given only when every conflict the install raises is with a package one of the built packages declares it replaces. Otherwise pacman answers no and the install stops, as it would with no drop-in present, with a warning naming the unexpected conflict. A new end-to-end scenario, `46-dropin-batch`, installs a drop-in that also conflicts with an unrelated package and checks that the unrelated package survives.

---

- **`4.0.0-B13` — a cmake configure failure shows in the persisted failure tail, even behind a flood of repeated warnings.** When a build fails, the last 80 lines of its output are saved to the log, anchored on the last error marker. **Before:** a failed configure's `CMake Error at …` matched no marker, and on a PGO toolchain Pass 1 the instrumented clang prints the same `LLVM Profile Warning: … Running out of static counters` once per configure probe, so the saved lines were all that warning and the real error (`Could NOT find Threads`) needed a manual re-run to find. **Now:** `CMake Error` is a marker, and each run of an identical line is folded into one line ending `[repeated N times]` before the window is chosen, so a flood of one warning takes one line of it.

---

- **`4.0.0-B14` — build-failure auto-repair runs.** **Before:** the three repairs a failed build can trigger (`vendored_deps_missing`, `pgp_key_missing`, `checksum_mismatch`, with their `[failure_handling]` keys) never ran: they were checked one level above the function that runs makepkg, and that function had already turned the failure into a final error (batch) or opened the recovery menu (interactive). **Now:** the check runs inside that function, before either path, so a build these repairs cover is repaired and retried in both modes, including the toolchain stage's batch builds. Each repair still fires at most once per build. `srcinfo_drift`, a check made before the build, was not affected.

---

- **`4.0.0-B19` — the dependency review gate lists each dependency's changed files.** **Before:** the batched gate for AUR dependencies printed one `--shortstat` line per dependency (`3 files changed, 12 insertions(+)`), so seeing *which* files changed meant `[v]iew diffs`, which pages every dependency's full patch. **Now:** each dependency's `git diff --stat` is listed, indented, under its line before the single prompt, the way the per-target gate already shows it, so an install script that appeared, or a change that touched only `.SRCINFO`, shows at a glance. A first review lists every file in the tree.

---

- **`4.0.1-B1` — BOLT's profiles fit, and a failed BOLT step names its cause.** **Before:** with `[bolt] enabled`, the BOLT step worked in `/tmp`, which Arch mounts as a tmpfs with a per-user quota. Its training profiles outgrew the quota, so the last ones were cut short and the merged profile could not be written, and the toolchain installed without BOLT. The warning quoted the last 400 characters of the tool's output, which began mid-word in a complaint about a damaged profile, so it read as a profile-format problem rather than a full disk. **Now:** BOLT works in `sysforge-bolt` inside LLVM's build directory, on the filesystem the toolchain's free-space check covers, cleared before the step and removed after it. A failed step's warning quotes the first error line of the tool's output, such as `LLVM ERROR: IO failure on output stream: Disk quota exceeded`, or else its last whole lines.

---

- **`4.0.1-B2` — BOLT runs when `run toolchain` reuses the optimized LLVM build.** **Before:** with `[bolt] enabled` and `--reuse-built` (or `reuse_unchanged = true`), a run that reused the last optimized `llvm` build skipped BOLT with `no llvm build tree found`: the reused build reported no build directory, and the fallback looked in the system `makepkg.conf`'s `BUILDDIR`, not a profile's, where the build actually ran. **Now:** when the reused packages are already BOLT output, BOLT is skipped as having nothing to do. Otherwise it runs on the build tree that the build record names, after the same checks `--bolt-only` makes (the last optimized build of this version, linked for BOLT, and the packages built from that tree); a tree that fails them skips BOLT with the reason.

---

- **`4.0.1-B3` — BOLT's training compiles work on a build tree from an earlier run, and a failed training says why.** **Before:** BOLT trains by replaying LLVM's own compile commands, and most of them load a precompiled header that the optimized build's compiler made while its staging directory existed. That directory is removed after the install, so when BOLT ran on the tree later (`--bolt-only`, or a run that reused the optimized build), every compile loading one failed, about half of them, and BOLT skipped with `only 195 of 400 training compiles succeeded` and no reason. **Now:** the replayed compiles leave out the precompiled header and parse the header it was made from instead, and a training that fails anyway names its most common error.

---

- **`4.0.1-B4` — BOLT follows the `[build]` throttle.** **Before:** `run toolchain`'s BOLT step ran its own tools (`llvm-bolt`, `merge-fdata` and up to 400 training compiles) outside makepkg, so `nice`, `ionice`, `cpu_quota`, `jobs` and `mem_limit` did not apply: the training ran one compile per CPU at full priority. **Now:** every BOLT command runs under the configured `nice` and `ionice`, `jobs` caps how many training compiles run at once, and `cpu_quota` and `mem_limit` bound the BOLT step as a whole, through a temporary systemd user slice. If the ceilings cannot be set, a warning says so and BOLT runs under `nice` and `ionice` alone.

---

- **`4.0.1-B5` — `--bolt-only` and BOLT on a reused build work after a finished run.** **Before:** a finished `run toolchain` deleted the staging directory holding the compiler the optimized LLVM build was made with. Every object in that build depends on headers from it, so repackaging the build later turned `package()` into a full rebuild with a compiler that no longer existed: `--bolt-only` after any finished run, and BOLT on a run that reused the optimized build, failed in `package_llvm()` after minutes of BOLT, and the run installed nothing. **Now:** with `[bolt] enabled`, a finished run keeps that directory (an LLVM install's worth of disk) until the next full build replaces it. A build whose compiler is gone is refused before BOLT starts, with the reason and how to rebuild.

---

- **`4.0.1-B6` — `run toolchain --no-reuse-built` rebuilds everything for one run.** **Before:** `--reuse-built` could only turn Pass-4 build reuse on, so with `reuse_unchanged = true` in `toolchain.toml` the only way to rebuild the optimized LLVM for one run was to edit the config and change it back, or pass `--rebuild-profdata`, which also reruns the three training passes. Its help called the reused builds Pass-3 packages, and `--bolt-only`'s help said it runs even with `[bolt] enabled = false`, which a finished run makes untrue since `4.0.1-B5`. **Now:** the new `--no-reuse-built` flag rebuilds every Pass-4 package this run whatever `reuse_unchanged` says, and the build plan's `reuse:` row names it. Both help texts describe what the flags do. `--no-reuse-built` is deprecated from the start: it only affects the PGO toolchain build, which `4.0.1-F7` deprecates, and goes with it in 5.0.0.

---

- **`4.0.1-B7` — every flag a config default can turn on has a `--no-` form that turns it off for one run.** **Before:** `--abi-check`, `--cache-report` and `--persist-log` (`build`, and the last two on `update`), `update`'s `--rebuild-on-drift`, `--rebuild-on-toolchain-drift` and `--rebuild-on-flag-drift`, and the global `--unattended` could only turn their setting on. With the matching key set to `true` in `packages.toml [build]`, `sysforge.toml [update]` or `[ui]`, no single run could turn it off short of editing the config (`SYSFORGE_UNATTENDED=0` was the one way back for `--unattended`). **Now:** each has a `--no-` form (`--no-abi-check`, `--no-cache-report`, `--no-persist-log`, `--no-rebuild-on-drift`, `--no-rebuild-on-toolchain-drift`, `--no-rebuild-on-flag-drift`, `--no-unattended`) that wins over the config for one run. A drift kind's own flag wins over `--rebuild-on-drift`/`--no-rebuild-on-drift`, so `--no-rebuild-on-drift` turns off both kinds the config turns on. `make check-standards` now fails a flag that falls back to a config default without its opposite.

---

- **`4.0.1-B9` — `run toolchain`'s summary says whether BOLT applied, and BOLT refuses a build that repackaging would rebuild.** **Before:** BOLT's result was logged only when it ran, often an hour before the run ended, and the closing summary did not mention it. `--bolt-only`, and BOLT on a run that reused the optimized build, checked only that the compiler the build was made with still existed. When the profile is reused, that compiler is your installed clang, and installing the new toolchain replaces its headers, so the build was out of date: repackaging it would have recompiled all of LLVM with the new compiler, as in `4.0.1-B5`. A run that reused packages a previous run had already BOLTed did not recognize them (it looked for the record on `clang`, while BOLT records `clang-libs`, the package holding the library), so it checked the build again. **Now:** the summary has a `BOLT:` line: rewritten, already applied, or skipped with the reason. Before BOLT starts, ninja is asked whether repackaging would recompile anything (the steps every LLVM build reruns each time, such as the runtimes sub-builds, do not count). If it would, BOLT is refused with the first changed file and a pointer to `run toolchain --no-reuse-built` with `[bolt]` on. Reused BOLT output is recognized from any package of the `llvm` build.

---

- **`4.0.1-B10` — `--bolt-only` works after a full run that already applied BOLT.** **Before:** a full `run toolchain` with `[bolt] enabled` leaves BOLT's output in the llvm build, and BOLT's output has none of the relocations BOLT needs as input. `--bolt-only` checked that output for relocations, so it always refused, wrongly saying the build was left over from an interrupted run. **Now:** it checks the original library BOLT kept beside the build, which is what BOLT starts from when it runs again.

---

- **`4.0.1-B12` — a run after BOLT reuses the optimized llvm build.** **Before:** with `reuse_unchanged` on, `run toolchain` still rebuilt the optimized llvm (hours) after any run that applied BOLT. BOLT repackages llvm after the build is recorded for reuse, and the reuse check requires each recorded package to keep the exact size and timestamp it was recorded with, so it never matched again. **Now:** the reuse record is updated to the BOLTed packages when BOLT succeeds, so the next run with the same config reuses them and reports `BOLT: already applied`. After `--bolt-only`, the record is updated only when `[bolt] enabled` is set in the config; otherwise the next run rebuilds without BOLT, as the config asks.

---

- **`4.0.1-B13` — a target whose AUR dependency failed to build is skipped, named with the dependency that failed.** **Before:** when one AUR dependency of a `build` or `update` failed, the dependencies after it were never built, and every target was started anyway. A target that needed one of them used up its place in the batch and failed later with `target not found`, an error that named the missing package and not the failure behind it. **Now:** each target that needs the failed dependency, directly or through another, or one that was not reached after it, is skipped before the batch starts. Its reason (`needs lib32-libavif, which failed to build`) is printed, shown in the end-of-run summary and kept in `sysforge state failed`, so `sysforge build --failed` retries it. Targets that need none of them build as usual.

---

- **`4.0.1-B15` — a gcc build links with gcc's own default linker on a system whose toolchain is LLVM.** **Before:** once `run toolchain` had installed an LLVM toolchain, every build whose `LDFLAGS` named no linker got `-fuse-ld=lld`, including builds that compile with gcc (a `toolchain = "gcc"` profile, a `[package_compiler_overrides]` row, or the recovery menu's gcc swap). gcc builds lost LTO to that (lld cannot read gcc's LTO objects), and swapping to gcc could not get past a link error only lld reports. The menu still printed `LD=(toolchain default)` for a retry that had linked with lld. **Now:** the lld default applies only when the build's own compiler is clang. A gcc build links with gcc's default linker, with lld-only flags such as `--icf=all` removed, and the recovery menu's `LD=` names the linker in the configuration that attempt ran with. When the linker is the system default, a `-fuse-ld=` in `RUSTFLAGS` is now dropped; it used to be rewritten to `-fuse-ld=ld`, which gcc rejects.

---

- **`4.0.1-B17` — the `.sfnew` companion `make sync-config` writes keeps your values, so `sysforge config merge` shows only comment changes.** **Before:** the companion was the shipped file verbatim, so the diff `config merge` showed mixed new comments with every value you had changed (`enabled = true` against the shipped `enabled = false`) and every section only you had (`[profiles.lib32]`, your `[[rules]]` and `[[package]]` entries) as hunks to take, and taking them reset your configuration. A commented example (`#source = "local"`) counted as adopted only when your active line matched it word for word, so a key set to your own value spilled the companion again on every sync, however carefully you had merged. **Now:** the companion is the shipped layout and comments carrying your values and your own sections, and it is written only when it parses to exactly what your live file parses to (otherwise the shipped file is written verbatim, as before). Its diff holds comment changes and moved sections only. A commented example counts as adopted when you set the key, at any value, in the same table, so taking the companion's side of every hunk clears it for good.

---

- **`4.0.1-B18` — `update --devel` reports a `-git` package current when its upstream has the installed commit, however long the hash is spelled.** **Before:** git abbreviates a commit hash to as many characters as its clone needs, so the clone `update --devel` resolves in could spell the installed commit one character longer than the clone that built it (`r6.ga534022` against `r6.ga5340222`). vercmp reads the longer hash as a bigger number, so the package was planned as `NEEDS_REBUILD` for a commit it already ran, and rebuilt (or refused at review) on every run. **Now:** a resolved version that differs from the installed one only in a hash's length (one a prefix of the other, every other part equal) is the installed version, reported `UP_TO_DATE` and not rebuilt.

---

- **`4.0.1-B19` — a device without a driver is named by its maker and model.** **Before:** the hardware check looked PCI device names up by an address without the PCI domain (`0d:00.4`), while the kernel's addresses carry it (`0000:0d:00.4`), so no name was ever found. `sysforge doctor` and `hardware_profile.toml` showed each PCI device as its raw ID string (`pci:v00001022d00001487sv…`). **Now:** they show the name (`Advanced Micro Devices, Inc. [AMD] Starship/Matisse HD Audio Controller`).

---

- **`4.0.1-B20` — the change summary lists what `run toolchain` and `run kernel` installed.** **Before:** with `pyalpm` installed, as the Arch packages do, sysforge read the package database once and kept that copy until it exited. Anything it asked after its own install got the answer from before it: the summary ended with `no package changes (nothing to apply)` right after pacman replaced the toolchain. **Now:** the database is read again once a pacman transaction has changed it, and the summary lists the packages with their old and new versions and sizes. A reinstall at the same version and the same size is still left out.

---

- **`4.0.1-B21` — a sandboxed build finds the packages you built when `PKGDEST` is unset.** **Before:** sysforge looked for your built packages only in `PKGDEST`, which Arch leaves unset, so makepkg keeps each package beside its PKGBUILD. Nothing was published to the sandbox's local repo: a build that needed one of your packages stopped with `target not found`, one that a repo also carries silently got the repo's build, and the warning said to build a package that was already built. **Now:** without `PKGDEST`, the package is taken from the directory it was built in, and only when it is still the exact file that was installed. Packages installed before this release count once they are built again.

---

- **`4.0.1-B22` — a sandboxed `-git` build records the commit it built.** **Before:** sysforge read the commit from the source tree on the host, while the sandbox builds in its own. It recorded no commit, or the one an earlier host build had left there, so `update --devel` could not tell from the upstream's latest commit that the package was current and ran its `pkgver()` each time. **Now:** the commit is read from the tree the sandbox built.

---

- **`4.0.1-B23` — a server's management chip is no longer taken for an Intel GPU.** **Before:** sysforge looked for `intel` anywhere in a graphics device's name, so an "Intelligent Management system chip" (Huawei servers) counted as an Intel GPU, and the hardware stage chose Intel's Mesa drivers for it. `doctor` made the same mistake. **Now:** the vendor must appear as a whole word, and `doctor` uses the hardware stage's own check.

---

- **`4.0.1-B24` — `llvm` builds from Arch's new PKGBUILD, and PGO training on it stops at the start.** **Before:** since 23.1.7-2, Arch's `llvm` PKGBUILD builds a small clang first and compiles the packaged llvm with it. `run toolchain`, and any build of `llvm` with target filtering on, failed right away with `injected cmake arg is not attached to a cmake command`. The target filter had also been put on that first clang instead of the packaged llvm. **Now:** the build starts, and the target filter and a reused PGO profile go to the packaged llvm. Training a new profile (a first PGO run, or `--rebuild-profdata`) cannot work on this PKGBUILD, because it ignores the instrumented compiler, so `run toolchain` says so before it deletes or builds anything. To continue, reuse a profile of the same LLVM major version, or set `pgo = false`: Arch's PKGBUILD and package now use a PGO profile of their own.

---

- **`4.0.1-B25` — a build dependency whose version is computed in the PKGBUILD is installed.** **Before:** a dependency such as Arch `llvm`'s `"llvm-pgo-data>=${pkgver%%.*}"` was dropped without a message, because sysforge reads a PKGBUILD without running it and could not work out the version. The package was never installed, and `run toolchain` stopped right after `llvm`'s first stage with `A failure occurred in build()` and no reason. **Now:** the package is installed by name. The same goes for finding AUR dependencies, ordering a batch, and deciding whether a toolchain build can be reused.

---

- **`4.0.1-B26` — a sandboxed build starts when the container's base is months behind the repos.** **Before:** before each sandboxed build, sysforge checks that the container can install your own packages it depends on. It checked against the container's base as it was last updated, though the build updates its copy first. Once Arch moved openssl from 3 to 4, a build that needed one of your packages linked to openssl was refused with `installing openssl (4.1.1-1) breaks dependency 'libcrypto.so=3-64' required by …`, naming packages the update was about to replace. **Now:** the check counts that update in. With `sandbox_update = false` nothing is updated, so it still checks the base as it is.

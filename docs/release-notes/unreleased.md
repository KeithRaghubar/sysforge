# sysforge (unreleased)

<!--
Running accumulator for the next release. Every landing commit that COMPLETES a
ROADMAP item appends its entry here (in the same commit that drops the item from
ROADMAP.md), under the matching Keep a Changelog section — one of Added, Changed,
Deprecated, Removed, Fixed, Security, in that order. An entry leads with its
roadmap ID, in the same shape ROADMAP.md entries use:

    - **`1.2.0-F35` — <title sentence>.**
      - **Now:** <body>

    ---

    - **`1.2.0-F36` — …

The title states the behaviour AFTER the change, never the defect (rewrite a
bug's ROADMAP title). The body labels each part, so no sentence leaves the reader
guessing whether it describes the old behaviour or the new one:

    - **`1.2.0-B7` — <the behaviour now>.**
      - **Before:** <what it did>.
      - **Now:** <what it does>.

`**Now:**` is required on every entry, `**Before:**` on every `B` entry (and on
any other entry that replaces a behaviour), each as a bullet of its own under the
title; make check-standards enforces both.
Entries are separated by a `---` rule and kept in ascending ID order within each
section. Flag breaking changes with a **Breaking:** prefix opening the body, plus
the migration path. At release time tools/release.sh (Phase 1) renames this file
to vX.Y.Z.md, stamps the `# ` title with the version and date, and reseeds a fresh
accumulator. Run the release-notes skill first to reconcile/lint the entries and
finalize the one-line summary below (drop this comment). Keep a Changelog:
https://keepachangelog.com/en/1.1.0/
-->

## Added

- **`4.1.0-F8` — `sysforge extras` covers the toolchain and the kernel.**
  - **Before:** it reported on graphics and the desktop only.
  - **Now:** `sysforge extras toolchain` and `sysforge extras kernel` do the same for those, and `sysforge
    extras` alone prints all four. *Toolchain:* packages that only building LLVM uses (`llvm-pgo-data`, and
    `wasi-libc` without `wasi-compiler-rt`) are listed as not needed once this machine no longer builds LLVM,
    and `lldb`, `polly`, `openmp`, `offload`, `libc++`, `llvm-bolt` and the WebAssembly runtimes as optional,
    each with what it is for. *Kernel:* headers for a kernel that isn't installed are not needed; headers with
    no DKMS module to build, and `scx-scheds`, are optional; `wireless-regdb` is suggested when there is a Wi-Fi
    device. `extras --json` lists the two new stacks after the first two.

---

- **`4.2.0-F1` — `doctor pkg --deep` also checks programs, and what the quick scan leaves out.**
  - **Before:** `doctor pkg` checked only shared libraries for dropped symbols, so a program that needed one
    went unreported until it was started.
  - **Now:** `--deep` checks programs too, and finds interpreters that are gone, modules installed for a Python,
    Perl or kernel version that is no longer there, and binaries that need a CPU level this machine lacks. A
    whole system takes a minute or more; the default check is unchanged. `sysforge repair` looks for the same
    things in the packages it can rebuild.

---

- **`4.2.0-F2` — `doctor` queues the broken packages it finds, and the next `update` rebuilds them.**
  - **Before:** `doctor pkg` named a broken package and nothing remembered it.
  - **Now:** `doctor pkg` and `graphics check` queue each broken package `sysforge` can rebuild and say so.
    `update` checks the queue again, lists the ones still broken in its plan and rebuilds them; a package leaves
    the queue once it works. The linkage hook's flags follow the same rule, so a failed rebuild no longer loses
    them. `--no-queue` and `--json` leave the queue alone. `doctor` still changes no package.

---

- **`4.2.0-F3` — `sysforge repair` rebuilds only what an upgrade broke.**
  - **Before:** repairing meant `build --rebuild -si`, which made the package a `sysforge` build, or a full
    `update`.
  - **Now:** `sysforge repair` finds every installed AUR or source-built package that needs a missing library or
    symbol, lists them, asks once and rebuilds them; `sysforge repair <pkg>` does one, `--dry-run` only lists
    and `--yes` doesn't ask. `--no-update`, `--review`, `--no-review`, `--state-dir` and `--log-dir` work as in
    `build`. It needs no setup. A package `sysforge` didn't build stays with the tool that installed it: it gets
    your system's `makepkg.conf` flags, doesn't join the `sf-build` group and isn't tracked. The linkage hook,
    `doctor` and `update` print this command.

---

- **`4.2.0-F4` — a desktop notification names the packages an upgrade broke.**
  - **Before:** the linkage hook's warning appeared only in `pacman`'s own output, where a graphical updater can
    hide it.
  - **Now:** a notification names the packages and the command that repairs them, and comes back at each login
    while they are still broken. It works from the next login with nothing to set up, and stays quiet about
    packages that `sysforge` is repairing itself. `notify = "off"` under the new `[repair]` section of
    `sysforge.toml` turns it off.

---

- **`4.2.0-F5` — `sysforge` can build a repair in the background, and installs it when you confirm.**
  - **Before:** a repair started compiling only when you ran it.
  - **Now:** with `[repair] notify = "prepare"`, the repair is built at idle priority right after the upgrade, a
    second notification says it is ready, and `sysforge repair` installs it. `sysforge repair --prepare` does
    the same by hand. It builds only the source you last accepted at review, a `-git` package's upstream commit
    included, and never needs root; otherwise the notification says why nothing was built. Starting another
    build stops the one in the background.

---

- **`4.2.0-F6` — `doctor pkg --apply` and `update` check that a broken package works after its rebuild.**
  - **Before:** `--apply` ran a whole `update`, which synced sources and planned every package, and left a
    broken package at its current version alone. It also skipped a package whose library was gone. Neither
    command looked at the package again afterwards.
  - **Now:** `--apply` rebuilds just the broken packages, always compiles them, checks them again, and exits 1
    naming any still broken. `update` makes the same check on the broken packages it rebuilt.

---

- **`4.2.0-F7` — installing `sysforge` says what it does and which commands come next.**
  - **Before:** the install printed nothing about the check that runs from then on.
  - **Now:** a first install says that AUR packages are checked after every `pacman` transaction, and names
    `sysforge repair` and the setup for building packages. An upgrade prints nothing.

---

- **`4.2.0-F8` — `update` and `repair` say how long each build should take before they ask.**
  - **Before:** only the total was shown, after you had confirmed, and the plan marked an unreviewed source
    `(review)`.
  - **Now:** the plan `update` shows, `update --dry-run`, and the list `repair` shows give each package they
    compile its usual build time and the total. A package never built before shows `?` and is not in the total.
    `build` with several packages lists the times too. `update --dry-run --json` adds `estimated_build_seconds`
    to each package. The plan's notes now come last, in square brackets, and an unreviewed source reads
    `[PKGBUILD to review]`.

---

- **`4.2.0-F10` — `sysforge artifact diff` shows what deploying an artifact would change.**
  - **Before:** `deploy` asked you to choose `--force` or `--adopt-live` without showing what had changed.
  - **Now:** `artifact diff NAME` prints the difference between the live file and the managed copy, and without
    a name does so for every artifact that differs.

---

- **`4.2.0-F11` — `sysforge artifact unadopt` stops managing a file and leaves it in place.**
  - **Before:** the only way to stop was `remove --purge`, which deletes the live file.
  - **Now:** `artifact unadopt NAME` deletes the managed copy only. It refuses if that copy differs from the
    live file, unless you pass `--force`, and `artifact review` doesn't offer the file again until it changes.

---

- **`4.2.0-F12` — `artifact list` shows where each file lives and what to do about it.**
  - **Before:** it showed names only, so you couldn't tell which directory a file was in or would be deployed
    to.
  - **Now:** it has a `PATH` column, a line on what to do for each status that needs something, and the
    directories it scans for new files.

---

- **`4.2.0-F15` — output is coloured the same way everywhere.**
  - **Before:** on a log line only the tag and some levels had colour, and most reports had none.
  - **Now:** the log prefix is styled as a whole, commands you can run are cyan, and a status such as `ok`,
    `drifted` or `failed` has the same colour in every report. Table headers and diffs are coloured too.
    `color = "never"` under `[ui]` in `sysforge.toml`, `--color=never` or `NO_COLOR` turns it all off, as before.

---

- **`4.2.0-F16` — `sysforge` on its own points to `sysforge help`.**
  - **Before:** running it without a command, or with a mistyped one, printed every global flag and an error.
  - **Now:** it prints a one-line usage, what was wrong, and how to list the commands.

## Changed

- **`3.5.0-DEV32` — an end-to-end scenario covers package PGO (`build --pgo`).**
  - **Before:** no scenario ran the path `docs/guides/pgo.md` describes.
  - **Now:** `98-package-pgo` records a stand-in program, runs it, rebuilds it with the profile and once more
    without `--pgo`, then deletes the profile. It checks the counts in the profile, `state profiles`, and the
    profile each build recorded. It found `4.2.0-B1` and `4.2.0-B2`.

---

- **`4.0.1-DEV3` — `make vm-fetch-iso` downloads the current Arch installer ISO for the test VM.**
  - **Before:** the ISO was downloaded and replaced by hand.
  - **Now:** the target fetches the latest release into the VM directory and keeps it only if it matches the
    mirror's checksum and is signed by a key pacman trusts. It removes the ISO it fetched before, says so when
    that one is current, and stops without downloading when an ISO was put there by hand. `VM_ISO_MIRROR` names
    another mirror. The VM's make targets now follow `SYSFORGE_VM_DIR` like its scripts do, so `make vm-image`
    no longer creates the disk in the default directory when that is set.

---

- **`4.0.1-DEV5` — the test VM boots with a chosen CPU model and disk bus.**
  - **Before:** it always had the host's CPU and a virtio disk.
  - **Now:** `VM_CPU_MODEL` and `VM_DISK_BUS` (`virtio`, `nvme`, `sata`, `emmc`) set them for every boot target.
    A model the host cannot run is refused with the missing features named, and another vendor's model runs
    emulated. `make vm-loadvm` refuses a snapshot saved with a different CPU or disk. `make vm-matrix` boots a
    Zen 2 on NVMe, a Zen 4 on SATA and an Intel CPU on eMMC, and in each checks what `sysforge run hardware`
    recorded and runs the smoke checks. A failed one is listed with the step it failed at. `make vm-key` creates
    an SSH key that each boot hands to the VM, so none of its targets asks for the VM's password.

---

- **`4.0.1-DOC1` — the everyday commands guide has a recording.**
  - **Before:** only the README, getting started and the drift guide had one.
  - **Now:** a recording shows which profile and flags a package gets, whether `update` would rebuild it, and
    how `state forget` stops that.

---

- **`4.1.0-DOC3` — the guides have a flowchart for each common flow.**
  - **Before:** the README pictured one loop, and the order of everything else was only in prose.
  - **Now:** getting started charts `build` and `update`, the drift guide a library breakage, everyday commands
    which check to run for which symptom, the kernel guide `run kernel`, the fresh-install guide the pipeline's
    stages, and the "what SysForge touches" page how to undo things. The README's chart covers library breakage
    and the graphics and system checks, and links the others. The drift guide no longer says that finding a
    build whose library is gone is not `update`'s job.

---

- **`4.1.0-F9` — `update` asks its questions before the system upgrade, and shows library changes.**
  - **Before:** with `--sysupgrade`, `update` asked `Upgrade the system now?`, ran `pacman -Syu`, and only then
    showed the plan and the changed sources to review, so a long upgrade sat between the questions. The plan
    showed package versions only.
  - **Now:** it reviews every changed source and AUR dependency, then asks one `Proceed? [Y/n]` that covers the
    upgrade and the rebuilds, then upgrades and builds. Aborting or declining changes nothing. Before the
    upgrade it also reads the repos' file lists and finds the packages it can rebuild that link a library the
    upgrade removes, so those rebuilds are reviewed and listed with the rest. Each rebuild in the plan and in
    `--dry-run` names those libraries after its version change, for example `libicuuc.so 78 → 79`. After the
    upgrade it checks again: a listed rebuild that isn't needed is dropped, and one the upgrade adds is named
    and built. If you haven't reviewed that package's source, `update` still asks before building it. Surface:
    `update --dry-run --json` has a new `library_changes` list per package (`library`, `from`, `to`), and
    `--dry-run` with a system upgrade now previews the upgrade, which refreshes a private copy of the package
    databases.

---

- **`4.2.0-DEV1` — `make release-provenance` prints a `vmlinux` by its path.**
  - **Before:** the passing line read `a module/usr/lib/modules/…/vmlinux names "clang version …"`.
  - **Now:** it says `a module` only when it unpacked one, and otherwise prints the path of the `vmlinux` it
    read.

---

- **`4.2.0-DEV2` — an end-to-end scenario covers the hook and the repair commands with nothing set up.**
  - **Now:** `15-no-setup` starts from a fresh install that never runs `setup` or a `run` stage. A library
    upgrade with plain `pacman` breaks a package built with plain `makepkg`; the hook names it, `doctor pkg`
    finds it, `sysforge repair` fixes it and leaves it untracked, and `extras`, `graphics check` and
    `revert-to-stock --dry-run` run.

---

- **`4.2.0-DEV3` — a test fails when a lower level of use depends on a higher one.**
  - **Before:** the rule was written down, and nothing checked it.
  - **Now:** `tests/test_use_levels.py` gives each command its level and follows the imports of the repair and
    diagnose commands, those inside functions included. One that reaches `update` or a pipeline stage fails, as
    does a command with no level. The modules the linkage hook loads are a fixed list. The violations that
    existed are on a list that may only shrink.

---

- **`4.2.0-DEV4` — `make typecheck` runs on a system with only the development dependencies.**
  - **Before:** the Node that pyright downloads for itself began to need `libatomic`, which nothing installed,
    so the gate failed in CI on every branch.
  - **Now:** `make dev-deps-core` installs it.

---

- **`4.2.0-DEV5` — release notes and pull requests put Before and Now on separate lines.**
  - **Before:** both parts of an entry ran together in one paragraph.
  - **Now:** each is a bullet under the entry's title. `make check-standards` fails on a release note that runs
    them together, and the pull request template shows the layout.

---

- **`4.2.0-DEV6` — the tests don't write to your own artifact copies.**
  - **Before:** `make test` wrote files such as `hello.sh` to `~/.local/share/sysforge/artifacts`, over a
    managed copy of the same name.
  - **Now:** every test gets its own data directory. Files left by earlier runs (`batch.sh`, `good.sh`,
    `hello.sh`, `keep.sh`, `mine.sh`, `mystery.sh`, `one.sh`, `two.sh`) can be deleted if you didn't adopt them.

---

- **`4.2.0-DEV7` — a hung download no longer holds up the e2e job.**
  - **Before:** the job had no time limit, and a scenario cut short left a record that made the later ones
    fail or wait for an answer.
  - **Now:** the job stops after 45 minutes and a prompted command after 15, and the record is removed after a
    failed scenario.

---

- **`4.2.0-DEV8` — the test for written-down commands reads f-strings on every Python version.**
  - **Before:** on Python 3.12 and later it skipped every f-string in `sysforge/`, so a wrong command printed from
    one went unnoticed. On 3.11 it read them, and failed on the words "build of sysforge failed".
  - **Now:** it reads them on 3.11 and later alike, and passes on each.

---

- **`4.2.0-DOC1` — the README and drift guide show `doctor` finding a dropped symbol.**
  - **Before:** no recording or diagram covered a library that loses a symbol while its version and soname stay
    the same, and the drift guide said the symbol check covers programs.
  - **Now:** a recording shows a program failing after such a rebuild, `sysforge doctor pkg` naming the symbol,
    and a rebuild fixing it. A diagram in the drift guide and the shared libraries page shows why it happens.
    The guide says what is checked: the versioned symbols a package's shared libraries need. A program's own
    file is checked for missing libraries only. The guide also gives `sysforge build --rebuild` as the way to
    rebuild one package, since a plain `build` can reinstall the earlier package file.

---

- **`4.2.0-DOC2` — every pictured scenario has a recording and a diagram, and the recording shows its steps.**
  - **Before:** five scenarios had a recording and the guides' other charts were Mermaid, which GitHub themes by
    itself, so they looked nothing like the README's.
  - **Now:** nine scenarios each have both: repairing a broken package, a first build, a repo package, `update`,
    flag drift, which check to run, one package's status, undoing things, and a dropped symbol. Each recording
    has its steps above the terminal with the running one highlighted. The kernel and fresh-install charts are
    redrawn in the same style and have no recording, since neither can run in a container. The recordings are
    smaller too: 6.6 MB for nine, where five took 10 MB.

---

- **`4.2.0-DOC3` — the docs say that sysforge works alongside another AUR helper.**
  - **Before:** Getting started listed "No other AUR helper" under Requirements, which read as though none may
    be installed.
  - **Now:** it says that sysforge builds AUR packages itself and works beside another helper, and a new section
    says what to expect: the hooks name a broken package whichever tool installed it, `sysforge repair` leaves
    it to that tool, `sysforge update` covers every AUR package and makes each one it rebuilds a sysforge build,
    and `IgnoreGroup = sf-build` keeps the other helper off those. An end-to-end scenario checks the last three.

---

- **`4.2.0-DOC4` — the README is organised around the three levels of use, and opens with the check after an
  update.**
  - **Before:** it went from the opening paragraph straight to building packages.
  - **Now:** it opens with a recording of an upgrade that breaks a package, the hook naming it and `sysforge
    repair` fixing it, and says what the automatic check doesn't do. Then come the commands for when something
    is wrong, building with sysforge, and links to the guides for the rest. The Quick start and Getting started
    separate installing, which is all the check needs, from the setup for building packages.

---

- **`4.2.0-DOC5` — a guide covers managing your own scripts, units and hooks.**
  - **Before:** the docs listed some of the `artifact` commands without saying what they are for.
  - **Now:** `docs/guides/own-files.md` explains why you would use them, what each status means, and how to
    change, remove or stop managing a file.

---

- **`4.2.0-DOC6` — the README says where the guides are.**
  - **Before:** it linked single guides within the text, and never the folder that holds them all.
  - **Now:** a short Documentation section near the end links it, and names the two guides to start with.

## Removed

- **`4.0.1-F8` — the PGO and BOLT toolchain build is gone: `run toolchain` installs the repos' LLVM, or builds
  it once.** **Breaking:** the build deprecated by `4.0.1-F7` no longer exists.
  - **Before:** `run toolchain` could train a profile and build LLVM with it over four passes, then run BOLT on
    it.
  - **Now:** with `compiler = "llvm"` it installs the repos' suite, which Arch already builds with PGO and
    ThinLTO, or builds it once with `repo_mode = "build_from_source"` in `packages.toml`. To move an existing
    setup over:

    1. `sysforge state profiles --delete instr-pgo` deletes the old training profile, and `--delete bolt/<name>` a BOLT one. Do this
       first: a custom `pgo_store` path is one of the settings the next step drops.
    2. `sysforge config clean` drops the settings that do nothing now. In `toolchain.toml` these are `toolchain.pgo`,
       `toolchain.pgo_store`, `toolchain.pgo_staging` (`pgo_staging1` and `pgo_staging3`), `toolchain.reuse_unchanged`,
       `toolchain.reuse_dep_match`, `toolchain.build_docs`, `toolchain.training_corpus` and `toolchain.bolt`
       (the `[bolt]` table, with `enabled`, `libllvm` and `training_workload`). In
       `profiles.toml` it turns `profiles.build_mode=pgo_llvm_toolchain` into `source_built`. A profile that still has the old
       mode stops the builds that use it, with a message naming the command; the other settings are only ignored.
    3. `sysforge run toolchain` replaces the old build with the repos' packages. If you no longer use that stage,
       `sysforge revert-to-stock llvm` does it instead. `sysforge doctor system --toolchain` names whatever is left.

    Removed `run toolchain` flags: `--rebuild-profdata`, `--reuse-built`, `--no-reuse-built`, `--bolt`, `--no-bolt`,
    `--bolt-only`, `--install-only`, `--docs` and `--no-docs`. `run toolchain --yes` now answers the question before a source
    build. A build that was not installed is no longer picked up later: run the stage again. The `SYSFORGE_PGO_STORE` variable is
    gone, and `state profiles` has no GAIN column; `sysforge bench toolchain` still prints its result. The
    `[packages] pgo` and `non_pgo` lists keep their names and together list the suite.

## Fixed

- **`4.0.0-B20` — the PGO toolchain build stops when its first pass leaves no clang to train with.**
  - **Before:** when the first pass's clang was missing, training went on with `/usr/bin/clang`, a different
    compiler loading the first pass's libraries, and only a warning about a small profile hinted at it. The
    package defaults also still listed `clang`, `lld`, `polly`, `compiler-rt` and `openmp` as separate non-PGO
    packages.
  - **Now:** the run stops right after that pass, with the live system unchanged, and says which file is
    missing. A `toolchain.toml` whose `[packages]` builds clang without listing it is refused before anything is
    built. The defaults for `[packages] pgo` and `non_pgo` match the repos' `llvm` PKGBUILD, which builds those
    five itself; the installed packages are the same, and a config with the old lists still works.

---

- **`4.2.0-B1` — a plain rebuild keeps a package's PGO profile when only `profiles.toml` selects clang.**
  - **Before:** `update` and a plain `sysforge build <pkg>` looked for clang in the `CC` environment variable
    instead of the package's profile. Without `CC=clang` exported, the rebuild dropped the profile collected
    with `--pgo=record` and `--pgo=use`, built the package under its stock name, and the install then failed on
    the conflict with the installed `-sysforge` build. `build_state.toml` still recorded the profile as used, so
    `update` reported no drift. With `CC=clang` exported, a package built with gcc was given a clang profile.
  - **Now:** the compiler comes from the package's profile, so the rebuild uses the stored profile whenever
    clang builds it.

---

- **`4.2.0-B2` — `state profiles --delete` works on a package's store without root.**
  - **Before:** `sysforge state profiles --delete pgo/<pkg>` deleted the profile, then stopped with a Python
    traceback, because the store's directory sits in one that belongs to root.
  - **Now:** it deletes the profile and reports success; the empty directory may stay and is not listed. A file
    it can't delete is reported as an error.

---

- **`4.2.0-B3` — the rebuild command that the linkage hook, `doctor` and `update` print repairs the package.**
  - **Before:** they printed `sysforge build <pkg>`. The version hadn't changed, so `build` could take the
    package file of the earlier build, and without `-si` it installs nothing: it exited 0 and the package stayed
    broken.
  - **Now:** every message prints `sysforge build <pkg> --rebuild -si`, from one function
    (`linkage.rebuild_command`). `build` says so when it compiles nothing and uses an earlier file, and the hook
    mentions the next `sysforge update` only for packages `sysforge` built. The end-to-end scenario `66-linkage`
    runs the printed command.

---

- **`4.2.0-B4` — for a dropped symbol, `doctor pkg` tells you to rebuild the package that needs it.**
  - **Before:** `--suggest` and `--apply` offered the package that owns the library, and without `--suggest` the
    finding had no fix line.
  - **Now:** when the broken package is an AUR package or one `sysforge` built, that package is the rebuild
    candidate, and the finding always carries its rebuild command. For a repo package the suggestions are
    unchanged.

---

- **`4.2.0-B5` — an AUR package that another tool rebuilt at the same version is no longer recorded as a
  `sysforge` build.**
  - **Before:** a replaced package was given up only if a sync repo carried it, so `state list` still said
    `source_built` and `update` compared flags the installed package wasn't built with.
  - **Now:** the installed package's build date and `sf-build` membership are compared with the recorded build,
    and `update` gives up one that `sysforge` didn't build. The end-to-end scenario `65-external-install` covers
    it.

---

- **`4.2.0-B6` — the first-install notice is an offer, shown only by commands that use the setup.**
  - **Before:** until `run reconfigure` and `run hardware` had completed, every command (at `-v`) said to run
    them "before other commands", also `doctor` and `extras`, which work without them.
  - **Now:** only `update`, `build` (without `--rebuild`), `run toolchain`, `run packages` and `run kernel` show
    it, worded as a way to tune builds to the machine.

---

- **`4.2.0-B7` — `doctor` asks for `[multilib]` only when something installed uses 32-bit graphics.**
  - **Before:** on any machine with an NVIDIA, AMD or Intel GPU, a disabled `[multilib]` was an error, so plain
    `sysforge doctor` and `sysforge graphics check` exited 1 on a healthy system with no 32-bit software.
  - **Now:** the check applies only when a 32-bit OpenGL or Vulkan loader (`lib32-libglvnd`,
    `lib32-vulkan-icd-loader`) is installed, and is otherwise listed as skipped at `-vv`.

---

- **`4.2.0-B8` — the pacman hooks' notes stay small when `update` is never run.**
  - **Before:** the files in `/var/lib/sysforge/sentinels/` grew with every transaction, and only `update`
    clears them.
  - **Now:** past 64 KiB the hook rewrites a file with each package name once, under its latest time, which is
    all `update` reads from it.

---

- **`4.2.0-B9` — the package description and man page start with checking and repairing packages.**
  - **Before:** `pacman -Si`, the AUR page and `sysforge --help` called sysforge an "AUR helper that catches
    library breakage after every update and diagnoses graphics stack issues", and sysforge(1) opened with
    compiler-flag profiles.
  - **Now:** they say "Package health checker and AUR helper that finds and repairs what library updates break".
    sysforge(1) describes the three ways to use it: the check after each pacman transaction, the repair
    commands, which need no setup, and the full build suite.

---

- **`4.2.0-B10` — `doctor` and the repair commands read their settings without loading the pipeline.**
  - **Before:** `doctor`'s boot check loaded every pipeline stage to learn the bootloader from `kernel.toml`,
    and `build`, `revert-to-stock` and `graphics` loaded the toolchain and kernel stages for the notice about a
    kept profile store, so a fault in a stage could break them.
  - **Now:** those readers are in `primitives/`, and none of these commands loads a stage. An invalid value
    elsewhere in `kernel.toml` no longer makes `doctor` skip its boot-entry check.

---

- **`4.2.0-B11` — the linkage hook loads only the code it uses.**
  - **Before:** the check that runs as root after every pacman transaction also loaded the AUR, git,
    network-policy and configuration code.
  - **Now:** it loads 13 modules instead of 20, none of them from that code, so less can go wrong in it. Two
    more load only when a library is missing.

---

- **`4.2.0-B12` — `doctor` gives no build advice where `sysforge` has built nothing.**
  - **Before:** bare `doctor` checked the compile caches and the active Rust toolchain on such a system too, and
    suggested installing `ccache` or `sccache`.
  - **Now:** both checks are listed as skipped, with the reason and the command that runs them. `doctor system
    --cache` and `--rust` still check.

---

- **`4.2.0-B13` — `doctor pkg` doesn't report a library that a package bundles and loads itself.**
  - **Before:** a shared library that needs one from its package's private directory was reported as missing it,
    since only the loader's own path was searched.
  - **Now:** it is reported only when no installed package ships the library, the rule that already applied to
    programs.

---

- **`4.2.0-B14` — `doctor pkg` lists a library that only an optional dependency brings as information.**
  - **Before:** on a fresh system it warned that glibc's `memusagestat` could not find `libgd.so.3`, although
    nothing was broken.
  - **Now:** it says which optional dependency has the library (`gd`), once for each program or plugin, and the
    package counts as healthy. Without pacman's file database (`sudo pacman -Fy` downloads it) that is a guess,
    worded as one, and made only for repo packages when no version of the library is installed. Anything else is
    still a warning.

---

- **`4.2.0-B15` — a package installed by `build` or `update` always has a build record.**
  - **Before:** when the package file for the version already existed but its record was gone, because the
    package was uninstalled or forgotten or another tool built the file, `sysforge` installed that file and did
    not track it.
  - **Now:** it says so and compiles the package again. A member of a split package installed later than the
    others takes their record.

---

- **`4.2.0-B16` — `repair`, the linkage hook and `update` leave alone a library that only an optional dependency
  brings.**
  - **Before:** an AUR or source-built package with a plugin for an optional library that isn't installed was
    named after every transaction and offered for a rebuild, which can't bring the library.
  - **Now:** it doesn't count as broken when pacman's file database (`sudo pacman -Fy` downloads it) shows that
    an optional dependency has the library. With no database, or one older than the library, it is still
    reported. `doctor pkg` also no longer calls a library optional when the package that used to have it is
    installed without it, as after an upgrade newer than the database.

---

- **`4.2.0-B17` — the build-time estimate finds a split package's history under any of its names.**
  - **Before:** it looked only at the first name, so a package whose first member had no recorded time was left
    out of the total and counted as having no history.
  - **Now:** the time of any member counts.

---

- **`4.2.0-B18` — `doctor pkg --all` checks a whole system in a minute or two.**
  - **Before:** it read the list of installed packages, the library map and the libraries that packages share
    again for each package. With about 2,300 packages it took over ten minutes.
  - **Now:** it reads each of them once and checks several packages at a time. `--deep` shares the same lookups,
    so it adds little to that. The findings are the same.

---

- **`4.2.0-B19` — `doctor` finds a library whose name has no version.**
  - **Before:** a dependency written the way `makepkg` records such a library, `librtosc.so=librtosc.so-64`, was
    reported as missing although it was installed. Of the repo packages, `gimp` and `zynaddsubfx` have one.
  - **Now:** it is looked up by that name.

---

- **`4.2.0-B20` — `artifact` notices when a managed copy is deleted or edited directly.**
  - **Before:** both read `ok`. Deploying a deleted one ended in a traceback, and a direct edit was never
    deployed.
  - **Now:** a deleted copy reads `lost`, and `deploy NAME --adopt-live` makes a new one from the live file. A
    direct edit reads `pending` and deploys like any other.

---

- **`4.2.0-B21` — `update` names the command that shows a changed artifact.**
  - **Before:** it said to run `artifact review`, which only offers new files.
  - **Now:** it names `artifact list` for managed files that changed, and `artifact review` for new ones.

---

- **`4.2.0-B22` — an artifact you removed stays removed.**
  - **Before:** after `artifact remove`, it was listed as `missing`, `update` counted it as changed, and `deploy
    --all` put it back.
  - **Now:** it is listed as `removed`, `update` doesn't mention it, and only `deploy NAME` puts it back.

---

- **`4.2.0-B23` — `artifact` says when a unit you put back is still disabled.**
  - **Before:** `remove` disabled an enabled unit, and deploying it again left it disabled without saying so.
    systemd also kept the removed unit loaded.
  - **Now:** `deploy` prints the command that enables it again, and `remove` reloads systemd.

---

- **`4.2.0-B24` — `artifact deploy` keeps a file's permissions, and can write a script that root owns.**
  - **Before:** every script became `755`, so a private one became readable by everyone, and one in a directory
    such as `/usr/local/bin` ended in a traceback.
  - **Now:** the file keeps the permissions it has, or had when it was removed, and `sudo` is used where the
    directory needs it.

---

- **`4.2.0-B25` — `artifact` reports what it did.**
  - **Before:** `deploy --force` said `Deployed` for a file that already matched, and `review --all` exited 0
    when some files could not be adopted.
  - **Now:** the first says `unchanged`, and the second exits 1.

---

- **`4.2.0-B26` — output sent to a pipe has no colour codes in it.**
  - **Before:** `sysforge state list | grep …` run from a terminal passed the codes along, because only
    stderr was checked for being a terminal.
  - **Now:** stdout is checked for what is printed there. `--color=always` still keeps them.

---

- **`4.2.0-B27` — sysforge says when the AUR can't be reached.**
  - **Before:** without a connection, `build`, `fetch` and `resolve` said "PKGBUILD not found", `resolve --deps`
    said a dependency was not in the AUR, and `search` left its AUR results out without a word.
  - **Now:** each says that the AUR could not be reached, and why.

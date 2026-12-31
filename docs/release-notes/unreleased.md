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

- **`4.2.0-F9` — `doctor system --hardware` reports a Bluetooth adapter that has a driver but no controller.**
  - **Before:** when the driver failed to set the adapter up, as can happen after sleep, Bluetooth was gone while the
    driver, the service and every doctor check looked healthy.
  - **Now:** it is a warning (`bluetooth_no_controller`) that gives the command to reload the driver. A blocked or
    powered-off adapter is not reported, and doctor changes nothing itself.

---

- **`4.2.0-F13` — files managed by `sysforge artifact` can be put back after a reinstall.**
  - **Before:** the managed copies in your home directory survived one, but where each belonged did not, so nothing
    could deploy them, and adopting a new file of the same name overwrote the old copy.
  - **Now:** a record beside the copies (`~/.local/share/sysforge/artifacts.toml`) says where each belongs. On the new
    system `artifact list` shows them as `saved`, `deploy NAME` puts one back, and `deploy --all` lists them all and asks first.
    `artifact list` writes the record for files you adopted earlier.

---

- **`4.2.0-F14` — `sysforge artifact` manages systemd drop-ins, and files that share a name.**
  - **Before:** `NAME.service.d/override.conf` was never found, and a second file with a managed name was refused.
  - **Now:** drop-ins are found and named with their unit, such as `bluetooth.service.d/override.conf`, and removing one leaves the
    unit enabled. Any other file whose name is taken gets its directory added, such as `bin/backup.sh`. Names you already have don't change.

## Changed

- **`4.2.0-DEV10` — `make check-dead-code` fails on code that only tests use.**
  - **Before:** a helper whose last caller was removed kept its own tests, so it looked used and every gate passed.
  - **Now:** the gate reports each top-level name in `sysforge/` that nothing in `sysforge/` or `tools/` uses, and runs
    in `pre-release`, CI and the release preflight. The names it found are removed, or listed with a reason in
    `tools/dead_code_allow.toml`.

---

- **`4.2.0-F18` — log lines about package PGO carry the tag `[PKGPGO]`.**
  - **Before:** they said `[MESAPGO]`, whatever package was built.
  - **Now:** `[PKGPGO]`, and the module behind `build --pgo` is `package_pgo.py`. Nothing else changes.

---

- **`4.2.0-F19` — the code behind `sysforge update` is one package, `sysforge/update/`.**
  - **Before:** `update.py` and eight `update_*.py` files sat among the other commands.
  - **Now:** they are modules of one package. No behaviour changes.

---

- **`4.3.0-DOC1` — the guides for your own files, PGO and the build sandbox have pictures.**
  - **Before:** they were text only.
  - **Now:** each has a diagram (PGO has one for packages and one for the kernel), and the guide for your own files also
    has a recording of a change being found and undone.

---

- **`4.3.0-F2` — `sysforge config clean` removes a setting's description along with the setting.**
  - **Before:** the comment that explained a removed setting stayed, so the file went on describing something that is gone.
  - **Now:** the description that came with the file goes too, and so do the commented-out examples of settings that are
    gone. Comments you wrote stay. The changes are shown first, as before.

## Removed

- **`4.0.1-F8` — the PGO and BOLT toolchain build is gone: `run toolchain` installs the repos' LLVM, or builds
  it once.** **Breaking:** the build deprecated by `4.0.1-F7` no longer exists.
  - **Before:** `run toolchain` could train a profile and build LLVM with it over four passes, then run BOLT on
    it.
  - **Now:** with `compiler = "llvm"` it installs the repos' suite, which Arch already builds with PGO and
    ThinLTO, or builds it once with `repo_mode = "build_from_source"` in `packages.toml`. To move an existing
    setup over:

    1. `sysforge state profiles --delete instr-pgo` deletes the old training profile, and `--delete bolt` a BOLT one. Do this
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
    gone, and `state profiles` has no GAIN column; `sysforge bench toolchain` still prints its result.

---

- **`4.2.0-F17` — `[mirror] age` in `bootstrap.toml` is gone; `latest` is the only name.** **Breaking:** a file that still
  says `age` gets the default of 12 mirrors.
  - **Before:** `age` (`bootstrap.mirror.age`), renamed to `latest` in 4.1.0, still worked, with a warning.
  - **Now:** it is ignored, and the install says so. `sysforge config clean` renames it and keeps your value.
    `config check` and `doctor system --config` report it too.

---

- **`4.3.0-F1` — the packages `run toolchain` installs are one list, `[packages] suite`.** **Breaking:** if your
  `toolchain.toml` sets `pgo` or `non_pgo` under `[packages]`, run `sysforge config clean`.
  - **Before:** the list was split over `[packages] pgo` and `[packages] non_pgo` (`toolchain.packages.pgo`,
    `toolchain.packages.non_pgo`), named for the removed PGO build.
  - **Now:** `suite` (`toolchain.packages.suite`) names them all. `config clean` joins the two old lists into it, and the
    result is the same packages. Until then `run toolchain` stops and names that command, rather than installing the full
    default suite.

## Fixed

- **`4.2.0-B28` — sysforge's git commands no longer start file watchers.**
  - **Before:** with `core.fsmonitor` on in your git config, each source tree an update looked at could start a `git
    fsmonitor--daemon` that kept running, so `systemctl --user` listed a finished `sysforge update` as still running.
  - **Now:** the setting is off for every git command of a run, makepkg's included. Your git config is unchanged, and a
    watcher you already run is left alone.

---

- **`4.2.0-B29` — the pipeline preview names the toolchain compiler only.**
  - **Before:** with an old `pgo = true` still in `toolchain.toml`, `sysforge run`'s preview said `llvm + PGO (deprecated)`,
    though the stage then installs the repos' LLVM.
  - **Now:** it says `llvm`. The leftover key changes nothing.

---

- **`4.2.0-B30` — nothing of the removed PGO and BOLT toolchain build is left behind.**
  - **Before:** the note before a first `run toolchain` named the removed setting `[pgo] enabled`. Six internal helpers
    that only their own tests called, and comments and design pages, still described the build too.
  - **Now:** the note names settings that exist, and the rest is gone.

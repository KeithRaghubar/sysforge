# Release Checklist

Operational runbook for cutting a SysForge release. Work top to bottom; every step is a command you
can paste. Design rationale for the gates lives in `docs/design/17-release-plan.md` (§Release
Process); this file is the checklist, not the explanation.

**Rule of thumb:** stages 1 to 5 can be repeated freely and cost nothing but time. Stage 6 creates a
signed tag, after which the only forward path is `make release-resume`. Do not enter stage 6 with
anything from stages 1 to 5 unchecked.

## At a glance

```bash
make release-hygiene            # 1. clean tree + the level the release notes require
make release-regen              # 2. regenerate; fails listing anything that moved
make release-static             # 3. ci-local + coverage-ratchet + audit
make e2e                        # 4a
make test-live                  # 4a
make release-container          # 4a. package build + both container smokes
make release-vm-stable          # 4b
make release-vm-git             # 4b. git flavor + the stable->git swap
make release-provenance         # 4c. minor/major only; hours, start it first
# 5. /release-notes skill (cuts release/vX.Y.Z)
make release-minor              # 6. or release-major / release-patch
make release-pr                 # 7. then, once gates is green:
make release-merge              # 7. merge commit, never squash
make release-aur                # 7. both AUR repos
```

`make preflight` is not in that list on purpose. It is an optional status report you can run at any
point to see where stages 1 to 4 stand (next section).

---

## Which command does what

Each multi-line block below is one `make release-<step>` target (`tools/release_steps.sh`), so a
step runs as a unit and stops at its first failure instead of half-running a broken paste. The
comment beside each target says what it runs.

Four commands check release readiness. Their names overlap, so here is what each one is for.

| Command | Question it answers | Runs where | Can it stop a release? |
| --- | --- | --- | --- |
| `make pre-release` | Is the code correct? | your workstation | no (advisory) |
| `make ci-local` | Is the code correct away from my workstation? | throwaway Arch container | no (advisory) |
| `make preflight` | Is the repo *and its infrastructure* ready to release? | your workstation | no (report only) |
| `make release-*` gates | (inside `tools/release.sh`) Is it safe to tag *this version* now? | your workstation | **yes**: refuses to tag |

In more detail:

- **`make pre-release`** runs the static gates (`lint`, `typecheck`, `test`, and the five `check-*`
  gates) against your working tree, in your shell. It works on any branch at any time and changes
  nothing. Because it runs in your environment, a test that only passes because of your machine
  (clang-forced shell, live config, installed extras, your hardware) passes here too.
- **`make ci-local`** runs the same gate list as `pre-release` (both read the Makefile's `GATES`),
  but in a fresh `archlinux:base-devel` container, as an unprivileged user, with only the core dev
  tools installed. It is the exact job GitHub CI runs (`tools/ci.sh`), reading your working tree,
  uncommitted edits included. **For a release, prefer it over `pre-release`:** it checks strictly
  more. Needs podman and network; fall back to `make pre-release` without them.
- **`make preflight`** (`tools/preflight.sh`) is a read-only readiness report: one pass that prints
  `PASS`/`WARN`/`FAIL` per section. It checks the things the gates do not: that the release
  infrastructure is present (clean `main`, chroot, a running VM, podman) and the coverage ratchet,
  VM smoke and derivative container smoke when that infrastructure is available. It does **not**
  run `typecheck` or the `check-*` gates, so a green preflight says nothing about them. Missing
  infrastructure is always a `WARN`, never a `FAIL`, so it cannot enforce the version-sensitive
  rules in stage 4. Use it as a dashboard, not a gate. Skip its slow sections with
  `RUN_COVERAGE=0`, `RUN_VM_SMOKE=0`, `RUN_DISTRO_SMOKE=0`.
- **The release script's gates** run automatically at the start of `make release-*`, before any file
  is touched. They are the only checks a release cannot skip. They re-run the shared static gates
  (they cannot assume you ran `pre-release` recently) and add the version-dependent ones, which need
  the target version and so cannot run any earlier. They do not run the full suite; that is the
  minutes-long tier, covered by stage 3.

### What each one checks

| Check | `pre-release` | `ci-local` | `preflight` | release gates |
| --- | :---: | :---: | :---: | :---: |
| `lint` (ruff + shellcheck) | yes | yes | yes | yes |
| `typecheck` (pyright) | yes | yes | no | yes |
| full test suite | yes (`test`) | yes (`test`) | yes (`coverage`) | no |
| end-to-end tier (`e2e`) | yes | no (its own CI job) | no | no |
| live-mirror tier (`test-live`) | yes | no (its own CI job) | no | no |
| `check-shipped` (includes version markers, completions) | yes | yes | subset | yes |
| `check-personal`, `check-design`, `check-roadmap-table`, `check-standards`, `check-surface`, `check-dead-code` | yes | yes | no | yes |
| clean environment (not your workstation) | no | yes | no | no |
| coverage ratchet | no | no | yes (warn) | no |
| on `main`, clean tree | no | no | yes | yes |
| chroot present | no | no | yes (warn) | yes |
| `check-bump BUMP=<kind>`, `check-standards-at VERSION=<x.y.z>` | no | no | no | yes |
| GPG signing key usable, release notes non-empty | no | no | no | yes |
| VM smoke (installed package) | no | no | yes, if VM is up | no |
| derivative container smoke | no | no | yes, if podman | no |
| Arch base container smoke, CVE `audit`, VM `git` flavor | no | no | no | no |

The last row is why stages 3 and 4 exist: nothing runs those checks unless you do.
`check_standards` (`release_gates` group, standards row 27) keeps the `pre-release` and
release-gate columns in agreement, so a gate added to one cannot silently be missing from the other.

---

## Stage 1: Repo hygiene

- [ ] On an up-to-date `main`, working tree clean (`git status --short` empty), until Stage 5 cuts
      the release branch. The release script refuses a dirty tree.
- [ ] Every shipped ROADMAP item removed from `ROADMAP.md` in its own landing commit (git history is
      the record; no "done" markers).
- [ ] `docs/release-notes/unreleased.md` has authored `## ` sections. The release script refuses an
      empty accumulator.
- [ ] Entries in ascending roadmap-ID order.

```bash
make release-hygiene    # refuses a dirty tree, then `make next-bump`: the level the accumulated
                        # notes require (a `## Removed` can force major)
```

## Stage 2: Regenerate, then commit

The gates only *detect* stale generated files; they never fix them.

```bash
make release-regen      # make design roadmap-table; fails listing whatever moved: commit it
```

No gate can tell that a recording is out of date: each run shows new dates, build times and package
versions, so the files always differ. Look at them instead:

```bash
make demo-gif           # re-records every tape in docs/assets/ from the committed HEAD
make demo-compare       # opens a page playing each old and new recording side by side
```

- [ ] Each new recording compared with the committed one in `make demo-compare`: the text on screen,
      not the timing, which moves with download and build speed. Commit those whose content changed, and
      `git restore` the rest: stage 6 refuses a dirty tree.

## Stage 3: Static gates

```bash
make release-static     # runs all three, then prints ok/FAIL for each:
                        #   ci-local          every pre-release gate + the full suite, clean container
                        #   coverage-ratchet  coverage floor (no gate runs it)
                        #   audit             dependency CVEs (no gate runs it)
```

- [ ] `make ci-local` exits 0 (no podman or network: run `make pre-release` instead, and note that
      the clean-environment check was skipped)
- [ ] coverage ratchet reviewed
- [ ] `make audit` clean, or each finding reviewed

A coverage drop below the floor in `tests/COVERAGE_BASELINE.md` is advisory, never a hard gate. If
the drop is intended, or coverage improved, re-stamp the floor and commit it before releasing:

```bash
make release-coverage-restamp   # make test, then coverage-ratchet-update TESTS=<passed count>
```

## Stage 4: Runtime tiers (container + VM)

No gate touches these. Both tiers install a *real built package*, so both start from
`make vm-pkg-stable`, the same clean-chroot build a release uses.

**Exit codes** (both container smokes): `0` is a pass, `1` is a real break, `3` means the harness
is unavailable (no podman, no network, base image unpullable). `3` is an infrastructure gap, not a
pass: fix it or record the tier as unrun. `make` reports any failure as its own exit `2`, so
`release-container` prints each smoke's result (`ok`, `FAIL`, or `SKIP` for a `3`) at the end.

### 4a. Container tier: fast, run first

The end-to-end tier first: the documented paths (the Quick start, a repo package's opt-in, flag
drift, a failed build's cleanup) run as an unprivileged user on a fresh system, one container per
scenario. It builds sysforge from the checkout itself, so it needs no `vm-pkg-stable`. CI runs the
same scenarios on every pull request; run it here for the release commit. An `XFAIL` is a known,
filed bug and does not block; an `XPASS` fails the run (remove the scenario's `xfail` marker).

```bash
make e2e                        # tools/e2e/README.md
```

- [ ] `make e2e` exits 0

Then the live-mirror tier: the stock toolchain the bench compares against, fetched from the repos
as they are today, so a repo-side change such as a package split shows up before users hit it.
CI runs it in a `live` job; run it here for the release commit.

```bash
make test-live                  # tests/test_live_stock_toolchain.py
```

- [ ] `make test-live` exits 0

The smokes then check the packaging itself.

Seconds rather than a boot. The CachyOS arm is the one that actually exercises portability (repo/AUR
shadowing, a different `makepkg.conf` baseline, bumped pkgrels on core packages).

```bash
make release-container  # vm-pkg-stable (stops here if the package does not build), then
                        #   container-smoke          Arch base
                        #   container-smoke-cachyos  derivative: the portability arm
```

- [ ] `container-smoke` exits 0
- [ ] `container-smoke-cachyos` exits 0, **required for a minor or major release**

> **Cadence rule.** The support tiers promise CachyOS is "validated each minor". For a **minor or
> major** bump the derivative arm must exit `0`; an unavailable harness is not good enough. An
> unrun derivative arm (or `RUN_DISTRO_SMOKE=0` in preflight) is acceptable for a **patch** release
> only. If it did not exit `0`, install podman (`make dev-deps-container`) or get online and re-run;
> do not proceed. `make preflight` only *warns* here, which is why the rule lives in this file.

Not covered by the container tier: bootstrap, kernel staging, graphics/DKMS, restart detection.
Those need stage 4b.

### 4b. VM tier: the full round trip

Boot ephemerally so the run cannot contaminate the snapshot. All boot targets background themselves
(`-daemonize`) and return immediately. Run this with a clean tree: the `git` flavor builds from
**committed state only**, while `stable` tarballs the **live working tree**, so uncommitted edits
would make the two flavors test different code.

```bash
make release-vm-stable  # vm-snapshot (ephemeral boot, writes discarded), vm-test
                        # (= vm-pkg-stable + vm-install-stable + vm-smoke), then vm-stop,
                        # which runs even when the test fails; then a second boot for
                        # vm-e2e, the build sandbox end to end (`make e2e` above
                        # reports it as SKIP: a container cannot run it)
```

Also validate the VCS flavor. It uses a different PKGBUILD and source basis, and the two carry a
`conflicts=()` pair that this install exercises:

```bash
make release-vm-git     # vm-snapshot, vm-pkg-all (both flavors), vm-install-stable, vm-smoke,
                        # vm-install-git (replaces stable via conflicts=()), vm-smoke, vm-stop
```

For a minor or major release, also boot the VM as other machines. The emulated Intel one is slow
(several minutes); `tools/vm/README.md`, "Other CPUs and disks", has the one-time setup:

```bash
make vm-matrix          # a Zen 2 on NVMe, a Zen 4 on SATA and an Intel CPU on eMMC, each
                        # smoke-tested and checked against what the hardware stage recorded
```

- [ ] `vm-smoke` passes on the `stable` flavor
- [ ] `vm-e2e` reports `PASS   48-sandbox`
- [ ] `vm-smoke` passes on the `git` flavor
- [ ] `vm-matrix` reports `PASS` for every combination (minor/major)
- [ ] the stable/git conflict pair swapped cleanly (the install step fails otherwise)
- [ ] the smoked VM reports the current `pyproject.toml` version, not an older build

> **Staleness rule.** `tools/smoke.sh`'s version check is liveness-only: it accepts *any* version,
> so a VM still holding an older build passes every assertion. A pass only counts when the installed
> version matches `pyproject.toml`. `make preflight` reports a mismatch as `[WARN] … not vX.Y.Z`;
> for a release, treat that as a fail. `make vm-test` refreshes the install; `make vm-smoke` alone
> only checks whatever is already there.

If the VM does not exist yet, first-time setup (ISO, disk image, install, clean snapshot) is in
`tools/vm/README.md`; the container tier is documented in `tools/container/README.md`.

### 4c. Toolchain to kernel on this machine (minor and major releases)

`96-toolchain-kernel-handoff` checks the handoff with a registered clang. Only a real build shows
that the kernel is compiled by the toolchain SysForge just built and is recorded that way. This
runs `run toolchain` then `run kernel` on the workstation, as your own user, and can take hours
(more when LLVM is built from source), so start it first and run the other stages meanwhile:

```bash
make release-provenance # run toolchain, run kernel, then: the kernel's .comment names the clang
                        # version the toolchain stage recorded; the kernel record carries
                        # the variant the toolchain stage left (or EXPECT_VARIANT); update
                        # --dry-run shows no drift; with the stock LLVM suite swapped in it
                        # shows drift; the sysforge suite is put back from its
                        # archives in PKGDEST on any exit
make release-provenance ARGS="--skip-build"   # re-check the last builds without rebuilding
```

With `repo_mode = "pacman"` the toolchain stage installs the repos' LLVM, so there is no sysforge
suite to swap out and the drift step is skipped. It asserts on provenance, never on speed. `ARGS="--skip-build --no-drift-leg"` changes nothing on
the system.

- [ ] `make release-provenance` ends `provenance: all checks passed` (minor and major releases)
- [ ] If the drift step ran, `pacman -Q clang` shows the SysForge build again afterwards

## Stage 5: Release notes

```bash
# /release-notes skill: reconciles and lints the accumulator, then cuts release/vX.Y.Z
# from main with the reconciled notes as its first commit
```

- [ ] Entries reconciled against `docs/design/17-release-plan.md` §Release notes framing
- [ ] Keep a Changelog categories only (`Added`/`Changed`/`Deprecated`/`Removed`/`Fixed`/`Security`)
- [ ] Roadmap IDs inline, entries in ascending order
- [ ] On `release/vX.Y.Z`, whose only commit changes `docs/release-notes/unreleased.md`. The release
      script refuses the branch if it changes any other file or does not contain `main`.

## Stage 6: Cut the release

Point of no return: phase 1 creates a signed tag.

```bash
make next-bump                  # confirm the required level
make check-bump BUMP=minor      # confirm the intended level is not weaker
make release-minor              # or release-major / release-patch
```

Start on the `release/vX.Y.Z` branch Stage 5 cut. The script first runs its release gates (see
"Which command does what"), then continues on that branch (started from `main` instead, it cuts
the branch itself), bumps versions,
regenerates `uv.lock` and the man page, renames the accumulator to `vX.Y.Z.md`, signs the commit and
tag, pauses for the manual push, publishes the signed GitHub release, and validates both PKGBUILDs
in a clean chroot.

- [ ] Push when prompted: `git push -u origin release/vX.Y.Z && git push origin vX.Y.Z`
- [ ] Signed GitHub release published with `.asc` + `SHA256SUMS` assets
- [ ] Both PKGBUILDs validated in the clean chroot
- [ ] Stage 7 below completed

**If it fails after the tag exists**, do not re-run a `release-*` bump target: it would compute a
fresh bump from the already-bumped version. Fix forward on `release/vX.Y.Z`, commit, then:

```bash
make release-resume
```

## Stage 7: Post-release manual steps

The script stops here: the signed GitHub release exists, but the sha256 commit is unpushed, `main`
does not have the release yet, and neither AUR repo knows about the new version. Substitute the
released version for `X.Y.Z` in the prose; the targets read it from `pyproject.toml`.

Push the release branch (it now carries the sha256 commit) and open the release PR:

```bash
make release-pr         # on release/vX.Y.Z, clean: git push -u origin release/vX.Y.Z, then
                        # gh pr create --title "release: vX.Y.Z" --body "... Notes: docs/release-notes/vX.Y.Z.md"
```

The body links the notes rather than inlining them: a PR description is capped at 65,536
characters, and a major release's notes can be several times that.

Once `gates` is green, merge it with a **merge commit**. Never squash or rebase a release PR: either
one rewrites the signed `release:` commit, so the `vX.Y.Z` tag would sit outside `main`'s history
(`git describe` in `sysforge-git` would keep reporting the previous version). If the PR reports the
branch out of date, `git merge origin/main` into it; never rebase it.

```bash
make release-merge      # gh pr merge --merge --delete-branch, git switch main, git pull --ff-only,
                        # then fails unless vX.Y.Z is an ancestor of main
```

Push to both AUR repos, from `main` once the release PR has merged:

```bash
make release-aur        # = release-aur-stable + release-aur-git
```

Each clones its AUR repo into a fresh temp dir (removed afterwards), copies the files in, and
commits and pushes `Update to X.Y.Z`. `release-aur-stable` publishes `PKGBUILD`, `.SRCINFO` and
`sysforge.install` to `sysforge`; `release-aur-git` publishes `PKGBUILD-git` and `.SRCINFO-git` to
`sysforge-git` under the plain names the AUR expects. Both refuse when the `PKGBUILD` or the
gitignored `.SRCINFO` is not at the `pyproject.toml` version (a `.SRCINFO` left from the previous
release; `make release-resume` regenerates it), and a second run finds nothing to push.

- [ ] Release PR merged into `main` with a merge commit; `vX.Y.Z` is an ancestor of `main`
- [ ] `sysforge` AUR repo updated
- [ ] `sysforge-git` AUR repo updated

---

## Prerequisites (one-time, per machine)

```bash
make release-setup KEYID=<KEYID>   # dev-deps (all tiers, podman included) + dev-deps-list,
                                   # the release chroot (sudo mkarchroot, if missing), then
                                   # git config --global user.signingkey/commit.gpgsign
```

The release script's signing check refuses before touching any file if the key is unusable, so an
unsigned release cannot be produced.

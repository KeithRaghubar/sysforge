## Release Process

- **GitHub:** public from day one; source of truth for all code.
- **Per-release change history** lives in `docs/release-notes/vX.Y.Z.md` (see *Release notes* below). This section documents the *process* that cuts a release, not the history of past ones.

### Pre-release checklist

**The operational runbook is `docs/RELEASE-CHECKLIST.md`** — the paste-able, stage-by-stage command
sequence with tick boxes, kept standalone so it is readable at release time without wading through
design prose. It is the single home for the checklist; do not duplicate its steps here. This
section documents only *why* the gates are split the way they are.

Two gate runners exist and **neither is a superset of the other**. `make pre-release` holds the
slow, version-*independent* checks (lint, typecheck, full suite, and the five shared `check-*`
gates) so they can run on any branch at any time. `tools/release.sh` preflight holds the
version-*dependent* ones (`check-bump`, `check-standards-at`) — they need the target version, which
does not exist until a bump level is chosen — plus the repo and signing preconditions (on `main`,
clean tree, chroot present, GPG key usable). The gates both runners share — the five `check-*`
gates plus `lint` and `typecheck` — are re-run by the script deliberately: it cannot assume
`pre-release` was run recently, and a stale `DESIGN.md` discovered *after* the tag is created costs
a `make release-resume` cycle. The script must run **every static-analysis gate** `pre-release` does
(everything but the minutes-long full suite, which stays in the heavier tier): `pre-release` is
advisory, so a gate only it runs is one a tag can ship without — v3.2.0 shipped four pyright errors,
one a live crash, that way. The `check_standards` `release_gates` group diffs the two sets (standards
row 27, `3.2.0-STD1`) and requires every `uv run --with` overlay in a gate recipe to be pinned
(`PYRIGHT_VERSION`, `REUSE_VERSION`): a gate that can block must not change its verdict because a
tool released a new version.

Three things sit in **neither** runner and are therefore the ones most easily skipped: coverage
(`make coverage-ratchet`), the CVE audit (`make audit`), and the runtime tiers — the container tier
(`make container-smoke`, `container-smoke-cachyos`) and the VM tier (`make vm-test`, plus the `git`
flavor and the stable↔git `conflicts=()` swap). Both runtime tiers install a genuinely built
package and so depend on `make vm-pkg-stable` / `vm-pkg-all` first. They are deliberately outside
the gates — they need a booted VM or a working podman and network, neither of which can be a hard
prerequisite of a lint run — but a minor or major release that skips them is untested against a
real install. `make vm-matrix` (`4.0.1-DEV5`) boots the VM as other machines, one CPU model and disk
bus at a time (`tools/vm/cell.sh`), and in each checks the `hardware_profile.toml` the hardware
stage writes and runs the smoke checks. See `tools/vm/README.md` and `tools/container/README.md`.

The **end-to-end tier** (`make e2e`, `tools/e2e/`, `3.5.0-DEV21`) runs the documented paths the way
a new user meets them: the Quick start in one login session, a repo package's opt-in, flag drift
after a profile change, a failed build's cleanup. Each runs as an unprivileged user in a fresh
container built from the demo image (`tools/demo/`, shared with `make demo-gif`), asserting on exit
codes, `pacman -Qi`, the state files and leftover sentinels, with prompts answered on a
pseudo-terminal whose screen control `answer.py` drops on the way out, since it was drawn for
a size the outer terminal does not have (`4.0.0-DEV3`). It covers what the unit suite stubs: root versus the user, group membership that
applies only at the next login, the state one command leaves for the next. It builds sysforge from
the checkout itself, so it needs no `vm-pkg-stable`. `pre-release` runs it; the release preflight
does not (`_RELEASE_GATE_EXEMPT`: minutes long, podman, and four networked scenarios, so not
deterministic). CI runs the same scenarios in an `e2e` job of its own, directly in the job's
container (`make e2e E2E_HERE=1`), listed in the Makefile's `CI_JOBS` beside `GATES`. The scenarios
share that system, so after a failed one `run.sh` removes the record of an unfinished run, which would
refuse every later scenario, and the job has a time limit (`4.2.0-DEV7`). A scenario
marked `xfail: <ID>` fails until that item is fixed and reports `XFAIL`; once it passes it fails
the run, so the marker comes off with the fix. A scenario marked `needs: systemd` reports `SKIP` in a
container and runs in the VM with `make vm-e2e` (`3.5.0-DEV29`): `48-sandbox` turns the build sandbox
on, and `makechrootpkg` needs a `systemd-nspawn` that an unprivileged container cannot start. The
release checklist runs it beside `make vm-test`. Every command in `tests/data/surface.json` is run by a scenario or
listed, with its reason, in `tools/e2e/uncovered.toml` (`3.5.0-DEV23`); `tools/e2e_coverage.py`
does the comparison, `tests/test_e2e_coverage.py` fails the suite on a command in neither set or
a listing a scenario has made redundant, and `make e2e-coverage` prints both.

**Pictures in the docs** (`docs/assets/`, `4.2.0-DOC2`). A scenario is a set: `NAME.tape`, the `NAME.gif`
it records, and `NAME.svg`. `make diagrams` (`tools/diagrams.py`) draws the SVGs from
`docs/assets/diagrams.toml`, which lists each chart's steps; `loop.svg` and `symbols.svg` are drawn by
hand in the same colours. `make demo-gif` (`tools/record-demo.sh`) runs each tape's real commands in its
own container, three at a time, and `tools/demo/add_steps.py` draws the scenario's steps above the
terminal with the running one highlighted. A tape waits for commands to finish, so when a step starts is
read from the recording: `tools/demo/stage.sh` gives the prompt a background one shade off the theme's
that counts the finished commands, and a step starts at the first frame with text after its prompt. A
recording whose commands and steps differ in number fails. `tests/test_pictures.py` fails on an
incomplete set, an SVG that doesn't match its description, a picture no page shows, or a chart with no
title or description; it lists the charts without a recording, with the reason. It can't tell that a
recording shows old output, since dates, build times and package versions differ on every run. Two
manual steps cover that: a box in the pull request template, and stage 2 of the release checklist. `make
demo-compare` (`tools/compare-demo.sh`, `4.2.0-DEV9`) helps with both: it plays each changed recording
beside the version at `REF` (default `HEAD`), as MP4 copies because a browser can't pause or seek a GIF.

The **live-mirror tier** (`make test-live`, `tests/test_live_stock_toolchain.py`, `3.5.0-DEV24`)
is the part of the suite that reads the Arch repos as they are today. Its tests carry the `network`
marker and are skipped unless `SYSFORGE_LIVE_TESTS=1`, which only `test-live` sets: an environment
switch, because `tools/ci.sh` runs the suite with `-o addopts=` and would drop a marker filter. It
is a canary for an upstream change the stubs cannot see. Arch's clang 23.1.3-4 moved
`libclang-cpp` and the builtin headers into a new `clang-libs` package, and every unit test still
passed (`3.5.0-B146`): the stubs held the old layout. The bench's stock toolchain is the first
subject. Its tests run the real fetch, unpack and probe, check that `libLLVM` and `libclang-cpp`
resolve inside the stock prefix rather than from the host, and compile against the builtin headers.
It is in `CI_JOBS` as a `live` job of its own (with `llvm-libs` installed for the stock compiler's
runtime libraries, the host copy the library check must not resolve to), so `pre-release` runs it;
the release preflight does not (`_RELEASE_GATE_EXEMPT`).

**The repo-layout check** (`tests/test_repo_layout.py`, `4.1.0-DEV3`) covers the other half of that
question offline, inside `make test`: which packages exist, not what is in them. It reads the sync
databases pacman last downloaded (`tools/repo_layout.py`, straight from `/var/lib/pacman/sync`), so
it fails on the first run after the `pacman -Sy` that brings a change. Two checks: every official
package name in a sysforge list still exists (`NAMED`; a new list gets a row), and each watched
pkgbase (gcc, llvm, mesa, the kernels, rust, the NVIDIA driver, the lib32 LLVM and mesa) builds
exactly the packages in `tests/data/repo_layout.json`. The second is what catches a split, which
leaves every old name in place. After fixing what assumed the old layout, `make repo-layout` rewrites
the snapshot. It is skipped without an Arch sync database, and its multilib packages without
`[multilib]` (CI's container has none). It runs in the required `gates` job, so an upstream change
fails every pull request until the snapshot is updated.

**Which tier a test belongs in.** Every fix and feature ships unit tests. A fix also ships a
test in a higher tier when the defect crossed a boundary the unit suite stubs, since a stub encodes
the same assumption the bug broke:

| The defect crossed | Tier |
|--------------------|------|
| root versus the user, group membership, sudo | `make e2e` scenario |
| state one command leaves for the next (sentinels, `build_state.toml`, the local repo) | `make e2e` scenario |
| a real terminal (prompts, progress, line discipline) | `make e2e` (prompts answered by `tools/e2e/answer.py`) or the terminal-replay tests (`3.5.0-DEV22`) |
| a build inside the sandbox (the chroot, its local repo) | `make vm-e2e`: a container cannot start it |
| which official packages exist and which pkgbase builds them (a split, rename or removal) | a `NAMED` row or watched pkgbase in the repo-layout check (`make test`) |
| what the live repos or mirrors hold inside a package or PKGBUILD (a file move; a stale sync DB) | `make test-live` |
| nothing: logic inside a seam the unit tests exercise for real | unit tests only |

When a boundary applies but a higher-tier test is impractical (a precondition that costs an
hours-long build, as `bench toolchain` itself has), test the boundary at the narrowest point that
still crosses it, as the live tier tests the bench's stock fetch without the bench. The pull
request names the tier, or says why only unit tests apply.

The toolchain-to-kernel chain is the case the e2e tier can only stand in for:
`96-toolchain-kernel-handoff` hands a registered clang to `run kernel`, but whether the kernel is
compiled by the toolchain sysforge just built, and recorded that way, shows only after a real
build (`3.5.0-DEV26`). `tools/toolchain-kernel-provenance.sh` (`make release-provenance`, stage
4c of the checklist, minor and major releases) runs `run toolchain` then `run kernel` on the
workstation and checks provenance, never speed: the kernel's `.comment` names the clang version
the toolchain stage recorded, the kernel record carries the `toolchain_variant` that stage left in
`pipeline_state.toml`, and `update --dry-run --include-stage-owned --json` (without the flag
`update` never looks at a kernel) shows no toolchain drift for it, then shows drift once the stock
LLVM suite is swapped in. When the stage installed the repos' LLVM there is no suite to swap, so
that last step is skipped. An `EXIT` trap puts the sysforge suite back from its
archives in PKGDEST whether the checks pass or not; without them the leg refuses before it swaps
anything.

**CI** (`.github/workflows/ci.yml`, `3.4.0-DEV1`) runs every `pre-release` gate on each pull request (a newer push to
it cancels the superseded run) and on each push to `main`, in a fresh `archlinux:base-devel` container, as an unprivileged user, with only the
core dev tier (`make dev-deps-core`) installed. Its job is
to catch a test or gate that passes only because of the workstation (clang-forced shell, live
config, installed extras, one hardware profile); it is not a release gate and holds no signing key.
The gate list is the Makefile's `GATES` variable, which `pre-release` depends on and the job reads
through `make print-gates`, so the two run the same gates by construction (`3.5.0-DEV8`); `make test`
runs pytest in a uv overlay that supplies `tomlkit`, so no test module skips for a missing package
on either. The job runs each gate in turn and keeps going past a failure (`make -k`'s behaviour);
inside Actions it wraps each in a log group, appends a pass/fail table to the step summary
(`3.5.0-DEV5`), and annotates each failing test with its file and line from the suite's JUnit
report (`tools/junit_annotate.py`, `3.5.0-DEV6`). It opens with the container's environment
(package count, LLVM and `tomlkit` presence, Python, pytest and uv versions) so a CI-only failure
compares against the local machine (`3.5.0-DEV7`).
The job body is `tools/ci.sh`, and `make ci-local` replays it under podman against the working tree
(read-only mount, `CI=true` set as on the runner), so a red run reproduces without a push. Its `gates`
job is a **required status check**: a ruleset on `main` requires pull requests and a green `gates`
run before merge, so every check below binds every contributor, not only those who run it locally. Because it runs the
`pre-release` set in a strictly cleaner environment, the checklist's static-gate stage uses `make
ci-local`, with `pre-release` as the fallback where podman is unavailable.

**`make preflight`** (`tools/preflight.sh`) is neither runner nor gate: a read-only readiness report
over the checklist's first four stages (branch and tree, version markers, lint, chroot, coverage
ratchet, and the VM and derivative smokes when that infrastructure is up). It never runs
`typecheck` or the `check-*` gates, and it only warns on missing infrastructure, so its policy stays
uniform and the version-sensitive cadence rules live in the checklist. The name is easy to confuse
with the release script's own preflight, which is the blocking gate.

### AUR publishing process

Releases are driven by three Makefile targets — `make release-major`, `make release-minor`, `make release-patch` — each of which calls `tools/release.sh --bump=<level>`. The script handles the full flow end-to-end with a single up-front summary + approval prompt and one mid-run pause for the manual tag push. Phases:

Every release is cut on its own `release/vX.Y.Z` branch, never pushed to `main` directly: the `main` ruleset requires a pull request (see the CI paragraph above). That release PR is the one merge into `main` made with a **merge commit**, not a squash. A squash would rewrite the signed `release:` commit, leaving the signed tag on a commit `main` never contains. `git describe` in `PKGBUILD-git`'s `pkgver()` would then keep naming the previous tag, and `--resume`'s ancestor check would fail. The ruleset therefore allows both `squash` (ordinary PRs) and `merge` (release PRs).

1. **Bump, commit, tag.** Runs on `release/vX.Y.Z`. The `/release-notes` skill normally cuts that branch from `main` with the reconciled accumulator as its first commit, and preflight accepts it only when it contains `main` and changes nothing but `docs/release-notes/unreleased.md`: any other edit would reach `main` through the release PR without a review of its own (`4.0.0-DEV12`). Started from `main` instead, Phase 1 cuts the branch itself, and preflight refuses if it already exists. Phase 1 then rewrites `pyproject.toml` (the single source of truth for version), `PKGBUILD` `pkgver=`, `PKGBUILD-git` `pkgver=` (leading `X.Y.Z` only — the `.r0.g0000000` suffix is preserved as the placeholder for the dynamic `pkgver()`), the `<!--version-->vX.Y.Z<!--/version-->` markers in `README.md`, `DESIGN.md`, **and the generated marker's source `docs/design/00-header.md`** (DESIGN.md is generated — rewriting only the output would be reverted by the next `make design`), regenerates `uv.lock` (via `uv lock`) and `man/sysforge.1` (via `make man`), renames the release-notes accumulator `docs/release-notes/unreleased.md` to `vX.Y.Z.md` (title stamped with version + date) and reseeds a fresh accumulator, then makes a single **GPG-signed** `release: vX.Y.Z` commit (which includes both the renamed `docs/release-notes/vX.Y.Z.md` and the reseeded `unreleased.md` — see *Release notes* below) and creates a **signed annotated tag** (`git tag -s`, immediately verified with `git tag -v`).
2. **Push pause.** Prints `git push -u origin release/vX.Y.Z && git push origin vX.Y.Z` and waits on ENTER. The user pushes manually (releases are deliberate, not background events). The script verifies the tag is on `origin` before continuing. Phase 3 only needs the tag on `origin` (it fetches `archive/vX.Y.Z.tar.gz`), not the commit on `main`, so the release proceeds before the PR merges. Tags are outside the branch ruleset.
3. **Post-tag artifacts + signed release.** Downloads the GitHub tarball, records its sha256 **and GPG-signs it** (detached armored `.asc`), updates `sha256sums=` in `PKGBUILD` to the two-element form (tarball hash + `SKIP` for the signature source), **publishes the GitHub release** (`gh release create`, or `gh release upload --clobber` on resume) with the `.asc` + `SHA256SUMS` + `SHA256SUMS.asc` assets (GitHub caps a release body at 125,000 characters, so a longer `vX.Y.Z.md` is published as its summary, everything above the first `## `, plus a link to the full file at the tag), then **validates both `PKGBUILD` and `PKGBUILD-git` in a clean chroot** (the release must exist first — the stable PKGBUILD's signature source points at the release download URL, so `makepkg` fetches and verifies the `.asc` during validation), regenerates `.SRCINFO` and `.SRCINFO-git` (both gitignored — local artifacts only), and makes a second signed `release: vX.Y.Z sha256` commit (the `.SRCINFO` files do not get committed).
4. **Final instructions.** Confirms the signed GitHub release is published, then points at RELEASE-CHECKLIST Stage 7 and its three targets: `make release-pr` pushes `release/vX.Y.Z` (now carrying the sha256 commit) and opens the release PR, `make release-merge` merges it with `gh pr merge --merge` once `gates` is green and checks the tag is an ancestor of `main`, and `make release-aur` pushes the `sysforge` and `sysforge-git` AUR repos from fresh temp clones, refusing a `PKGBUILD` or `.SRCINFO` not at the released version. The user runs those manually. Every other multi-line block of the checklist is likewise one `make release-<step>` target backed by `tools/release_steps.sh` (`4.0.1-DEV1`), so a step runs as a unit and stops at its first failure rather than half-running a paste that broke mid-line. If `main` moves while the PR is open, the strict status-check rule asks for an up-to-date branch: update it with a merge from `main`, never a rebase, which would rewrite the tagged commit.

**Release signing & downstream verification.** From this release onward every release is GPG-signed end to end with the maintainer key: the commit, the annotated tag, and the source tarball. `tools/release.sh` preflight hard-fails before touching any file if signing is not usable — `git user.signingkey` unset, `commit.gpgsign` not `true`, the secret key not in the keyring, or `gh` missing — so an *unsigned* or unpublishable release can never be produced. The stable `PKGBUILD` declares the maintainer fingerprint in `validpgpkeys` and adds the detached signature as a second `source` entry (`…releases/download/vX.Y.Z/sysforge-X.Y.Z.tar.gz.asc`, paired with `SKIP` in `sha256sums`), so `makepkg` verifies the maintainer signature at install time — closing the gap where the only integrity link was a hash the release script computed itself. The repo ships a placeholder fingerprint sentinel (`REPLACE_WITH_MAINTAINER_KEY_FINGERPRINT`); `check_shipped` tolerates it so dev gates pass before a key exists, but the release preflight refuses to publish while it is present. The `-git` (VCS) package tracks a git clone rather than a release tarball, so it carries no `validpgpkeys`/`.asc` (its provenance is the signed tag); `check_shipped pkgbuild_parity` allows `validpgpkeys` to be stable-only, and the `pkgbuild` group permits `SKIP` only when paired with a `.asc`/`.sig` source. Users verify releases per the *Verifying releases* section of `README.md`.

**Release notes.** Notes are authored **incrementally**, not reconstructed at release time. Each landing commit that completes a ROADMAP item appends its entry — under the [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) category headings (`Added` / `Changed` / `Deprecated` / `Removed` / `Fixed` / `Security`) — to the running accumulator `docs/release-notes/unreleased.md` in that same commit. An entry carries ROADMAP.md's own entry shape: it leads with its roadmap ID (``- **`<ID>` — <title sentence>.** <body>``) and is separated from its neighbour by a `---` rule, so one item reads on its own rather than running into the next. **Which behaviour a sentence describes is never left to tense**: the title states the behaviour *after* the change, so a bug's ROADMAP title (which names the defect) is rewritten when it moves into the notes, and the body labels its parts `**Before:**` (what it did; required on a `B` entry, otherwise when the change replaces a behaviour) then `**Now:**` (what it does; required on every entry), each a nested bullet of its own under the title (`4.2.0-DEV5`), since the two are hard to tell apart in one paragraph. Entries had been written both ways, a fix's title naming the bug above a body that drifted from the old behaviour into the new with "now" as the only marker. One item routinely ships several distinct user-visible changes, so when its ID files more than one entry **within the same section** each lead carries a `(n/N)` facet suffix (``- **`<ID>` (n/N) — <title sentence>.**``), numbered in document order — the entry then states up front that it is one facet of a larger item rather than reading as a duplicate filing. Cross-section repeats carry none: one Keep a Changelog entry cannot span `Changed` and `Removed`, and a `(2/3)` under a heading the reader arrives at with no memory of `(1/3)` explains nothing. `make check-standards` lints the accumulator under the same vocabulary — plus the ID-first lead, the `**Before:**`/`**Now:**` labels and their layout (`_check_before_now`), the facet suffix (present iff the ID repeats in-section, `1..N` once each, denominator matching the actual count) and the ascending-ID ordering, with the facet as the same-ID tiebreak — so entries are validated as they land. The pre-flight in `tools/release.sh` **hard-fails** when the accumulator is missing or holds no authored `## ` sections, mirroring the check-shipped/check-personal/check-design gates. Phase 1 **renames** the accumulator to `docs/release-notes/vX.Y.Z.md`, stamps its `# ` title with the version + ISO date, reseeds a fresh accumulator, and commits both as part of the `release: vX.Y.Z` commit; Phase 4 prints the `gh release create` command that publishes the versioned file. Before releasing, the `/release-notes` repo skill reconciles/lints the accumulated entries against this section's framing (a hookify rule reminds before any `make release-*` invocation); it no longer authors the file from scratch, and it commits the result as the first commit of `release/vX.Y.Z` so the release starts from reviewed notes.

If interrupted between phases (Ctrl-C at the push pause, or a transient failure), re-running the same `make release-*` command resumes correctly: the script detects that the tag for the *current* `pyproject.toml` version already exists at HEAD and skips Phase 1. That auto-detection cannot fire once a post-tag failure (e.g. chroot validation) needs fix commits *on top of* the release commit — the tag is no longer at HEAD, and re-running a `--bump` invocation would compute a fresh bump from the already-bumped version. For that case `make release-resume` (`tools/release.sh --resume`) explicitly finishes the release for the current version: it requires the `vX.Y.Z` tag to exist and be an *ancestor* of a clean HEAD (`git merge-base --is-ancestor`) on `release/vX.Y.Z` (fix commits belong there so they reach `main` through the release PR), performs no bump, and re-enters at Phase 3. Its clean-tree check tolerates one edit: a `PKGBUILD` whose only change is its `sha256sums` array, which is what a Phase 3 failing after the sha256 rewrite leaves behind and what Phase 3 rewrites again. Both sides are compared with that array removed, so any other `PKGBUILD` edit still blocks the resume. The ancestor check is deliberately gated behind the explicit flag: after any *completed* release its tag is also an ancestor of HEAD, so ancestor-based auto-detection would misclassify every subsequent fresh release as a resume. To keep a transient post-tag failure from reading as an unrecoverable one, the script arms an `ERR` trap the moment the release becomes *in-flight* (a `--resume`/auto-detected-resume run, or the instant Phase 1 creates the signed tag): any later non-zero exit prints an advisory that the bump/commit/tag are already in place (and possibly pushed/published) and that `make release-resume` finishes it idempotently — so `make`'s bare `Error 255` is reframed rather than mistaken for a from-scratch failure. Failures *before* the tag exists (bad args, pre-flight, version bump) keep the trap silent and exit plainly, since there is nothing tagged to resume.

The version markers in `README.md` and `DESIGN.md` wrap the single live version token (`<!--version-->vX.Y.Z<!--/version-->`); only it rotates per release. Each document must carry exactly one such marker. The `versions` check group below enforces lockstep across all marker locations; release pre-flight refuses to run if the markers (or the `pkgver` lines, or any other version-bearing field) are out of sync.

**Shipped-file pre-release checks.** Phase 1 of `tools/release.sh` (and the standalone `make check-shipped` / `make pre-release` targets) gate on `tools/check_shipped.py`, which validates every artifact the PKGBUILD ships:

- **`configs`** — every `etc/sysforge/*.toml` is parsed through its real runtime loader (`load_config`, `load_sysforge_toml`, `load_bootstrap`, the stage `_load_*` helpers); unknown top-level sections/keys against a per-file allowlist (`_KNOWN_SECTIONS` / `_KNOWN_TOP_KEYS`) are an error; missing `tests/data/etc/sysforge/` counterpart for every shipped TOML (except per-host `bootstrap.toml`) is an error. **Fixture↔shipped key-inventory lockstep** (`_check_fixture_lockstep`): for the flat stage/global configs (`_LOCKSTEP_FILES` = `kernel.toml`, `toolchain.toml`, `sysforge.toml`), the *set* of documented keys (active assignments + commented `# key =` examples + section headers) must match between the shipped file and its fixture — values may differ, the key set may not. This is the only cross-check tying the tracked fixtures to shipped reality now that the personal live config is fully decoupled; the rich-body configs (`packages.toml`, `profiles.toml`) are excluded because their fixtures legitimately carry test-specific `[[package]]` / profile bodies. The complementary **allowlist↔stage-code parity** guard lives in `tests/test_check_shipped.py` (`TestAllowlistCodeParity`): the allowlist must equal the keys each stage actually reads via `kernel_cfg.get(...)` / `tcfg.get(...)` (helper-resolved keys like `pgo_store` accounted for), and every read key must be documented in the shipped file — this is what catches a new config key that the code reads but nobody allowlisted or documented (the `base_config` class of regression).
- **`pkgbuild`** — every `install -Dm…` source in `PKGBUILD` must exist in the working tree; every `$pkgdir/etc/…` install target must be declared in `backup=()`, and vice versa (no stale `backup=` entries); each `sha256sums` entry is paired with its `source` and may only be `SKIP` when that source is a detached signature (`.asc`/`.sig`) — an all-zero/`DRYRUN…` value, or a `SKIP` on a hashable source, is a placeholder error; `validpgpkeys` must be declared and each entry must be a 40-hex fingerprint (or the `REPLACE_WITH_MAINTAINER_KEY_FINGERPRINT` dev sentinel); and `package()` must install `LICENSE` to `$pkgdir/usr/share/licenses/$pkgname/LICENSE` (`3.5.0-B115`), since MIT is not one of the common licenses Arch ships under `/usr/share/licenses/common` and a package under any other license must carry its own text.
- **`pkgbuild_parity`** — `PKGBUILD` and `PKGBUILD-git` parse to the same dict (via `pkgbuild_meta.parse_pkgbuild`) except for a tightly-scoped allowlist of keys that are *supposed* to differ (`pkgname`, `pkgver`, `pkgrel`, `pkgdesc`, `source`, `sha256sums`, `conflicts`, `provides`, `validpgpkeys` — stable-only, since the VCS package has no release `.asc`). `depends` / `makedepends` / `optdepends` / `backup` arrays must be byte-identical, and both `package()` bodies must install the same set of targets (`_parse_pkgbuild_install_targets`), which is how a `pkgbuild`-group rule checked on the stable file, such as the license install, reaches `PKGBUILD-git`.
- **`hooks`** — every `etc/pacman.d/hooks/sysforge-*.hook` `Exec` line must invoke `tools/pacman-hook-helper.sh` and pass a subcommand the helper documents (`kernel`, `toolchain`, `buildstate`).
- **`completions`** — every verb and every long-flag in the argparse parser tree (reached via `sysforge.verbs.registry.build_parser`) must appear in both `completions/_sysforge` and `completions/sysforge.bash`; stale top-level verb entries in the zsh case statement (function-suffix matches case-word but parser doesn't know the verb) are an error. Mirrors the `completions-cli-parity` subagent's audit; this is the mechanical layer that runs every release.
- **`completion_commands`** (`3.5.0-DEV14`) — `completions` only walked top-level commands, so after `3.5.0-F15` left group parents with no flags, no subcommand flag was checked at all, and a flag counted as present if it appeared anywhere in the file. This group checks each command where it is completed: its zsh function (`_sysforge_state_orphans`, description text excluded) and its bash `case` arm. Every long flag must be offered there, nothing the command lacks may be, every argparse `choices` value must be offered (bash keeps values in `_sysforge_flag_arg` keyed by flag, or in the command's own body), and lists copied from code constants (`_MIRRORED_LISTS`: the desktop catalog, `PROFILE_METHODS`) must equal them. Its first run found bash offering no values for `run toolchain --rebuild-soname-consumers` (`3.5.0-B127`).
- **`completion_widths`** — every description in `completions/_sysforge` must fit an 80-column listing (`COMPLETION_TARGET_COLUMNS`). zsh renders a match as `<match><pad>  -- <description>`, padding the match column to the longest match in that generator call; once a row exceeds the terminal width zsh abandons the inline two-column table and emits every description as its own list entry, so the whole block renders with names and descriptions detached (the 3.0.0-B2 symptom). The budget is therefore per-call and shared: `COLUMNS - (longest match in the block) - 4`, computed separately for each `_arguments` spec list and each `_describe` array (`_completion_blocks`). One over-wide row degrades every row beside it, and adding a long *option name* to a verb tightens the budget for every *description* in it — `update` is the tightest block in the file at 48 characters, bounded by `--rebuild-on-toolchain-drift`. `completions/sysforge.bash` is not checked: it emits bare `compgen -W` word lists with no descriptions and cannot exhibit this failure.
- **`versions`** — `pyproject.toml` `[project] version` must equal `PKGBUILD` `pkgver=`, the leading `X.Y.Z` of `PKGBUILD-git` `pkgver=`, and every `<!--version-->vX.Y.Z<!--/version-->` marker in `README.md` and `DESIGN.md` (literal `vX.Y.Z` placeholder strings in prose are filtered out by the `\d+\.\d+\.\d+` constraint).
- **`manpage`** — regenerates `man/sysforge.1` via the scdoc-hybrid pipeline `make man` uses (`tools/gen_options.py` splices the argparse-derived COMMANDS sections into `man/sysforge.1.scd.in`, then `scdoc` renders) into temp files and diffs against the committed page; any difference is an error, with the fix `make man && git add man/sysforge.1`. Both sides are passed through `_normalize_roff` before diffing, so scdoc-version-specific artifacts aren't findings: the `.TH … "DATE"` header (daily date change), the `.\" Generated by scdoc <version>` banner, and hyphen escaping (`\-` vs `-`, functionally inert in roff). This keeps the gate coupled to the CLI surface rather than to the local scdoc build. Skipped with a `warn` if `scdoc` isn't on PATH. See the Man Pages section.

Findings default to hard fail (non-zero exit); pass `--warn` for a report-only mode. The `--check=<group>` flag scopes the run (repeatable). The script accepts `--repo=<path>` so the tests in `tests/test_check_shipped.py` can point it at synthetic trees in `tmp_path` to verify each drift case still fires.

**Documentation consistency guards.** Large sweeps (renames, removals, moved sections) leave stale references behind in places no parser reads: prose, comments, completions. A guard per kind of reference:

- **The surface snapshot** (`tools/surface.py`, `make surface` / `make check-surface`, `3.5.0-DEV18`) — `tests/data/surface.json` lists every user-facing surface: each command's flags (every long spelling, so `--headers` beside `--no-headers` and each alias count on their own, `4.0.0-DEV10`) and their allowed values, the environment variables and journal fields, each config file's sections and keys (open sections as `null`), each `--json` document's fields, and the run-log names. It is generated like `DESIGN.md`, so a surface change is one reviewable diff. The gate, which `pre-release`, CI and the release preflight all run, fails when the snapshot is stale, and compares it with the base (the merge-base with `main`, or on `main` the previous commit, since a squash merge lands as one): every added or removed entry must be named in text the change adds to `unreleased.md`, and a flag, command, environment variable or config key that leaves the product entirely must be registered as retired (`tools/retired_names.toml`, or `RETIRED_KEYS`). These are the two things the checks above could not see: a removal nobody registered, and a change with no release note. `CONTRIBUTING.md`'s surface table and `.github/pull_request_template.md` carry the same rules for human contributors, and `make install-hooks` adds a pre-commit hook (`tools/pre-commit.sh`) running the fast gates.
- **Unused code** (`tools/check_dead_code.py`, `make check-dead-code`, `4.2.0-DEV10`) — a helper whose last caller goes away keeps its own tests, so it looks used and counts as covered. The gate, which `pre-release`, CI and the release preflight all run, reports every top-level function, class and constant in `sysforge/` that no code in `sysforge/` or `tools/` refers to. A string holding the name counts as a use (`getattr`, a registry, a lazy import path); an import or an `__all__` entry alone does not, so a re-export nobody calls is reported too. It matches names, not definitions, so two modules' same-named helpers hide each other: it can miss dead code, not report live code. `tools/dead_code_allow.toml` holds the exceptions, each with a reason, and an entry that is no longer needed fails.
- **`design_refs`** (`check_standards`, `3.5.0-DEV10`) — every `§Section` in `docs/design/`, both CLAUDE.md files and `sysforge/` code must name something that exists: a DESIGN.md heading or bold run-in lead, matched by word-prefix so `§CLI Verb` and `§Drift detection → *Toolchain drift*` resolve; a design file number or slug (`§07`, `§primitives-layer`); a design `.md` file; or a standards row. External citations (`RFC 7231 §7.1.3`, `§§6–8`) are skipped. Its first run found nine dangling references, among them six `§Reconvergence` (design 18's heading is *Drift detection*) and a `§1242–1264` that cited DESIGN.md line numbers.
- **Written-down commands** (`tests/test_verb_registry.py`, `3.5.0-DEV11`, generalising `3.5.0-B3`'s doctor-only check) — every `sysforge …` in string literals, docstrings and comments under `sysforge/`, the README, both CLAUDE.md files, the man source, guides, concept pages and shipped config comments is walked through the real parser: each long flag must exist on its subcommand or be global (a flag's value is skipped), and an unknown word close to a real subcommand is a typo or a rename. A nested subcommand written without its namespace (`pipeline` for `run pipeline`) is reported when it stands alone or is followed by a flag, since "the sysforge kernel stage" is prose (`4.0.0-DEV8`). Short flags are not judged (`build`/`update` pass makepkg's through), and any other word that matches no subcommand is prose or a positional. The design docs are scanned too since `4.0.0-DEV8`: they had dropped `run` from `run pipeline` in five places and the pre-split `sysforge doctor --<axis>` form (now `doctor system --<axis>`) in seventeen, and a `storage` remediation named a `clean` command that never existed (`4.0.0-B9`). ROADMAP and release notes name old spellings on purpose and are not scanned; a design passage that names a retired spelling writes it as a bare flag, which `retired_names` and its `allow` list govern.
- **`retired_names`** (`check_standards`, `3.5.0-DEV12`) — `tools/retired_names.toml` lists names sysforge no longer has (each with the ID that retired it and what to use instead), and none may appear in a tracked file outside release notes, ROADMAP, tests (which check the old names are refused), the generated DESIGN.md and the entry's own `allow` list (the migration code that still reads an old value). Whole-word match, comments and completions included. Only names that cannot mean anything else are listed: a spelling still valid on another command (`--force`) or common in other tools (`--prune`) is left to the per-command check above. Its first run found design 08 citing a function `3.5.0-F17` removed, and standards row 24 still describing the deprecation record `3.5.0-F16` removed as live.
- **`citations`** (`check_standards`, `3.5.0-DEV15`) — the `claude_md` resolver, run over `docs/design/` and the tracked `.claude/` agents, skills and rules, which steer contributors and agents as much as CLAUDE.md does. It learned `path/module.symbol` citations, placeholders (`vX.Y.Z`), a symbol in any same-named module, and `make` targets (missing counts only as a near miss of one of ours, since the kernel's `make nconfig` is quoted on purpose); paths are checked only when their first segment is in the repo, and bare `.sh` names are skipped. A bare code name (private, snake case or camel case) with no module to resolve against must at least appear in a tracked non-doc file, and in a Python file only where code uses it: an identifier, or a string literal outside `tests/`, never a comment or docstring (`_py_words`, `4.0.0-DEV5`). A renamed helper's old name otherwise lived on in a stale docstring or a test fixture string, and kept the design's citation of it passing: that change found seven private names still cited two months after the `3.2.0` split made them public, plus a phantom `[cache]` table in design 15. Names from other software and deliberate history are listed (`_CITATION_EXTERNAL`, `_CITATION_HISTORY`). That rule found 48 private names design 07 still used after the `3.2.0` split made them public, a removed editor prompt, and a cache setting design 15 described that never existed. A `file.py:NN` line citation is an error (`4.0.0-DEV9`): only its path was ever resolved, and both in the design pointed at moved code; cite `file.py::symbol`, which is. Inline code is now paired per line with fenced blocks dropped (both groups): a ```` ``` ```` fence had paired with the next lone backtick and hidden a stale path. Its first run found, besides false positives, a design passage on the prompt module with a removed stage file, a removed function, inverted `eof_default` facts and per-file call counts that were all wrong, a symbol under the wrong module, `make vm-install`, and two `.claude` files citing a removed verb module and a test file that never existed.
- **`design_examples`** (`check_standards`, `4.0.0-DEV6`) — a ```` ```toml ```` block in `docs/design/` preceded by `<!-- shipped-example: etc/sysforge/<file>.toml -->` may show only keys the shipped file has, at the shipped value; the shipped file's commented-out defaults (`#key = value`, no space after `#`) count as set. A line commented `# example` (or a `[[table]]  # example` header) keeps its illustrative value; adding `complete` to the marker also requires every shipped key. The citation scan drops fenced blocks and `check-shipped` compares `etc/` only with the test fixtures, so nothing had compared these examples with the files they show: the first run found the toolchain example's pre-`3.5.0-F2` package lists and eight missing keys, a kernel example still using `interactive` (renamed `review_config` in `3.5.0-F22`), and a bootstrap ESP default of 512 MiB where the code uses 1024. Since `4.0.0-DEV9` every ```` ```toml ```` block carries a marker, `shipped-example` or `<!-- illustrative -->` (state files, runtime-written rows, placeholders), so an unchecked block is a decision; and a commented-out default that spans lines (`#packages = [` …) is uncommented line by line until its bracket closes, without which `packages.toml` never parsed. Marking the remaining blocks found design 10's conflict-group example still using `[conflict_groups]`, a table the loader does not read (it is `[append_conflict_groups]`), and design 05 calling `repo_mode = "build_from_source"` the default (it is `"pacman"`).
- **`design_tree`** (`check_standards`, `4.0.0-DEV7`) — design 04's *Installed* layout names every path the PKGBUILD installs, every directory its tmpfiles.d lines create, and every file the code joins onto the state dir (an AST scan for `<…state…> / "name"` or `/ CONSTANT`; a join it cannot see goes unchecked, never falsely reported). The `sysforge/` tree above it is no longer kept by hand: `tools/build_design.py` expands `<!--MODULE-TREE-->` from each module's first docstring paragraph, so `make check-design` fails on a new, removed or re-described module, and a module without a docstring fails the build. The hand-kept tree had fallen 80 modules behind, listed two stage modules that had become packages, and the installed layout lacked three of the six shipped configs, the hooks, completions, man page and most state files.
- **`design_flags`** (`check_standards`, `4.0.0-DEV8`) — a long flag the design names, alone in a code span or in a `sysforge …` span, must be a real flag (from the surface snapshot), a retired name, a flag the code or tooling passes to another program (a string literal outside docstrings in `sysforge/` or `tools/`, or `tools/` shell and the Makefile), or one of the few other tools' flags listed in `_EXTERNAL_FLAGS`. A span opening with another command (`git merge-base --is-ancestor`) is that command's. Docstrings do not count because that is how a phantom reads as real: its first run found `update --check-drift` (design and two docstrings; the route is `--explain-drift`), `build --track-deps` (documented, never implemented) and a standalone flag for what is an options field (`options.standalone`).
- **Concept pages** (`tests/test_concept_pages.py`, `3.5.0-DEV16`) — each page but the glossary closes with *Further reading* (at least one upstream link) then *In sysforge*, and nothing before *In sysforge* uses sysforge's own vocabulary (its name, its config files, `build_state`). Upstream tools' flags stay allowed, since they are the technique. The rest of the rule (no numbers measured on one machine) stays a review item.
- **`flag_negation`** (`check_standards`, `4.0.1-B7`) — a flag `config.resolve_flag_default` resolves against a config default (`store_true`, so it can only say yes) has its opposite (`--no-X`, or `--X` for a `--no-X` flag) on every command that has it, or globally, from the surface snapshot; otherwise a config that sets it cannot be undone for one run, as six flags could not. The fix is a `BooleanOptionalAction` (`default=None`) resolved by `config.resolve_tristate_flag`. `_ON_ONLY_FLAGS` lists the exceptions, each with its reason; it is empty since `4.0.1-F2` gave `--no-llvm-preflight` its `--llvm-preflight`. A dest that no command has as a flag fails too, so a renamed dest cannot slip past.
- **Flags reach the code** (`tests/test_flags_reach_code.py`, `3.5.0-DEV17`) — a field read on an options object (`options`, `opts`, ...; by attribute or `getattr` with a literal, method calls excluded) must be a `RunOptions` or `BuildOptions` field, since a missing one silently returns its default: the shape of `3.5.0-B129`, which this reports on the pre-fix code. And every command's parsed flag must be read through its argument object (`args.x`, `run.args.x`, `getattr(args, "x")`, `resolve_flag_default(args, "x")`) somewhere in the package, except the namespace dispatch fields and two indirect readers named in the test (doctor's `_AXIS_FLAGS`, pinned to the axis flags exactly, and `PKG_KEY_BUILD_FROM_SOURCE`). With `test_every_run_stage_flag_reaches_the_stage` this covers the hop from parsed arguments to the options a stage reads.
- **Stand-ins** (`tests/test_stand_ins.py`, `3.5.0-DEV13`) — a `SimpleNamespace` in place of `BuildOptions`, `RunOptions` or a parsed command line breaks every test at once when the code reads a new field, and keeps passing on a renamed one. Tests build the real thing: both dataclasses default every field and reject unknown names, and `tests/cli_args.cli_args(*argv, **fields)` parses a real command line, then sets fields the command has (a name it lacks fails). Options stand-ins (a field on the dataclass that is no CLI destination) are refused; argument stand-ins (fields all one command's flags) may appear only in `_ARGS_STAND_INS`, which is empty and pinned so (`test_stand_in_allowlist_is_empty`); its last entry tested a `getattr` fallback in `make_build_options` no caller needed, and both went. Converting the 31 others found `run kernel --keep-hotplug-drivers` parsed and dropped (`3.5.0-B129`, now guarded by `test_every_run_stage_flag_reaches_the_stage`) and sentinel-gate tests exercising `build --dry-run` and `setup --dry-run`, which do not exist.

**Clean chroot validation.** The release gate catches underspecified `depends`/`makedepends` that a host build would silently accept because the dep is already installed. It uses `makechrootpkg` from `devtools` and is a hard prerequisite for the release flow — not the everyday `sysforge build` path, which remains a direct host-side `makepkg` invocation for speed.

One-time setup on the release machine:

```bash
sudo pacman -S --needed devtools
sudo mkarchroot /var/lib/archbuild/extra-x86_64/root base-devel
```

Per-release, the script runs (for each of `PKGBUILD` and `PKGBUILD-git`, in a tmpdir so no build artifacts land in the working tree):

```bash
makechrootpkg -c -u -r "$SYSFORGE_CHROOT"
```

- `-c` snapshots a clean copy of the root chroot for every build, so state from a prior release cannot leak in.
- `-u` updates the root chroot against current `core`/`extra` before the snapshot, so validation runs against what an AUR user will actually hit.
- The build never installs to the host; the release machine stays clean.
- A missing or empty `*.pkg.tar.zst` in the build tmpdir is a hard failure.

Escape hatches:

- `--skip-chroot` — bypass the chroot gate when iterating on `release.sh` itself. Never use for a real publish.
- `SYSFORGE_CHROOT` — override the chroot root (default `/var/lib/archbuild/extra-x86_64`) for CI or VM release runs.
- `--dry-run` — walk through every step without writing files, committing, hitting the network, or running the chroot build. Implies `--skip-chroot`.

`makechrootpkg` bind-mounts require root; the script assumes passwordless sudo is configured for it and fails fast with a clear message otherwise.

---


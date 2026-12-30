# SysForge End-to-End Tier

The documented paths, run the way a new user meets them: on a fresh Arch system, as an
unprivileged user, one command after another. The unit suite stubs out exactly the places this
tier exercises: root versus the user, group membership that applies only at the next login, the
state one command leaves for the next, and a real terminal.

```bash
make e2e                          # every scenario, each in its own container (needs podman)
make e2e SCENARIO="drift optin"   # only the named ones
make e2e E2E_HERE=1               # as root on this system, no podman: what CI runs
```

sysforge is built from the checkout's committed `HEAD`. Uncommitted edits under `sysforge/` are
not in the build; edits to the scenarios are, since they run from the working tree. To find when a
scenario broke, build an older revision with today's scenarios:
`make e2e E2E_COMMIT=<rev> SCENARIO=quickstart`.

## How it runs

`run.sh` builds the demo image (`tools/demo/`, shared with `make demo-gif`), installs sysforge in
it as the `demo` user (`tools/demo/install.sh`) and saves two start states:

| Start state | What is done | Scenarios |
|-------------|--------------|-----------|
| `installed` | Quick start step 1: the package installed | the Quick start itself |
| `ready` | the one-time setup too (`run reconfigure`, `run hardware`) | everything else |

A scenario whose header says `# needs: systemd` needs a booted system, which a container is not: the
build sandbox starts `systemd-nspawn`. `make e2e` reports it as `SKIP`, and `make vm-e2e` runs it in
the test VM ([`tools/vm/README.md`](../vm/README.md)).

Each scenario then gets a fresh container from its start state and runs in one `podman exec`,
that is one login session. With `--here` every scenario shares the one system in order, and the
first `ready` scenario runs the setup itself when the Quick start did not.

The scenarios assert on exit codes, `pacman -Qi`, `build_state.toml`, `packages.toml` and leftover
sentinels (`lib.sh`), not on rendered output. Prompts are answered on a pseudo-terminal
(`answer.py`), so `build` takes the same interactive paths it takes at a real terminal. That
terminal has no size, so sysforge draws for 80x24; `answer.py` copies its text but drops cursor
placement, scroll regions and progress-bar paints, which would otherwise draw over the terminal
running `make e2e`.

## Scenarios

| Scenario | Covers |
|----------|--------|
| `10-quickstart` | the README Quick start in one login: setup, an AUR build through the review gate, `update` |
| `20-repo-optin` | a repo package refused without a terminal, the opt-in prompt, the saved answer |
| `30-flag-drift` | a default-profile change reported by `update --dry-run` and rebuilt by `--rebuild-on-flag-drift` |
| `35-update-devel` | `update --devel` on a `-git` package: nothing rebuilt with no new commit, the new `pkgver()` built after one, the built commit recorded |
| `40-pre-install-failure` | a build failing before any install leaves no sentinel |
| `44-config-ui` | a full-screen config UI in an interactive build gets the whole terminal, and the progress bar is back on the bottom row once it closes |
| `45-interactive` | `update --interactive` and `build --interactive` put pacman's conflict question to the user; without the flag the install stops and nothing changes |
| `46-dropin-batch` | a drop-in replacement installed beside an unrelated conflict stops instead of removing the unrelated package; alone, it replaces its target without a question |
| `47-unattended` | with stdin closed and no terminal, `--unattended` and `update --yes` refuse a change awaiting review and an un-opted-in repo package, say why and install nothing; `uninstall --yes` completes |
| `48-sandbox` | `[security] sandbox_builds` in the VM (`make vm-e2e`): a plain build, one whose dependency only the local repo has, a `-git` build and an AUR build, each from the chroot and recorded as sandboxed; `--no-sandbox` builds on the host |
| `50-maintain` | `state list`, `resolve`, `log`, `packages add`/`list`/`remove`/`add-group`, `state forget` and `uninstall` on a source-built package |
| `60-revert-to-stock` | a source-built repo package replaced by the stock one, its record dropped |
| `70-config` | `config check`, `clean` and `reset`, and `setup --preset` undone by `config reset` |
| `65-external-install` | a source-built package reinstalled with `pacman -S` is demoted by `update`, not rebuilt; a toolchain package changed outside sysforge leaves one reminder |
| `67-sysupgrade-order` | `update --sysupgrade` upgrades a repo library before it builds the program that links it; a repo package needing a newer version of a sysforge build waits for the run's own build instead of taking the repo's |
| `75-config-merge` | a `.sfnew` beside an edited config merged by the `[ui] merge` tool, the user's edit kept, the `.sfnew` removed |
| `80-inspect` | the read-only commands (`state` reports, `doctor`, `env`, `fetch`) change nothing |
| `85-artifacts` | user-authored scripts under management: found, adopted, edited, compared, deployed (one with `sudo`, keeping its permissions), removed, and unadopted with the live file left in place |
| `86-artifact-units` | an adopted systemd unit in the VM (`make vm-e2e`): `remove` unloads it, `deploy --all` leaves it removed, `deploy NAME` puts it back and says it was enabled |
| `90-source-policy` | `[aur] enabled = false` and `freeze_sources` refuse before any checkout; `--frozen`, `--no-frozen` and `--thaw` for one run; `search` with the AUR off; a PKGBUILD directory of your own still builds with the AUR off |
| `95-stage-dry-run` | `run toolchain`/`run kernel --dry-run` with non-default configs change nothing, and the kernel's shows its plan |
| `96-toolchain-kernel-handoff` | the compiler `run toolchain` registers (`skip_build`, llvm then gcc) is the one `run kernel --dry-run` plans with |
| `97-toolchain-bolt` | the BOLT sequence on a stand-in `llvm`: a full run, `--bolt-only` on the tree it left, a plain run that reuses the build, then `[bolt]` off |
| `98-package-pgo` | the PGO guide's path on a stand-in program: `build --pgo=record`, a run, `--pgo=use`, a plain rebuild that keeps the profile, then the profile and package deleted |
| `99-self-uninstall` | a repo package reverted, a local one kept, then the package, its data, group and `IgnoreGroup` entry gone; last, since nothing runs after it |

Packages come from `pkgs/`, local PKGBUILDs with no network sources, so an outage can't flake the
tier. Eight scenarios need the network, because it is the point: `10-quickstart` (the AUR, and
pacman for build dependencies), `48-sandbox` (the chroot's packages and an AUR package), `60-revert-to-stock`, `65-external-install`, `97-toolchain-bolt`, `98-package-pgo` and
`99-self-uninstall` (stock packages from the mirrors) and `90-source-policy` (the AUR lookup a frozen build makes before refusing the
clone).
`pkgs/tree` is a stand-in named after a repo package, which puts `build` on its repo opt-in path
without fetching Arch's packaging repo. `pkgs/e2e-hello-git` is a VCS package whose source is a git
repository its scenario creates, so `update --devel` runs `git ls-remote` and `pkgver()` offline.
`pkgs/e2e-hello-alt` conflicts with `e2e-hello` without providing it, so installing either over
the other raises pacman's conflict question. `pkgs/e2e-hello-dropin` conflicts with and provides `e2e-hello` (a drop-in)
and also conflicts with `e2e-hello-alt`, so one install raises both kinds of question.
`pkgs/llvm` stands in for the repos' `llvm`: it builds a three-file library shaped like the tree the
BOLT step reads, for the repos' own `llvm-bolt` to rewrite, and repackages the installed clang so the
compiler still works once the stage has installed it.

A scenario can't catch a change in what the live repos contain, because `pkgs/` stands in for
them. That is the live-mirror tier's job (`make test-live`, `tests/test_live_stock_toolchain.py`).
DESIGN.md §Release Process has the rubric for which tier a test belongs in.

## Coverage

Every command in `tests/data/surface.json` is either run by a scenario or listed in
`uncovered.toml` with the reason none can run it (a disk install, a multi-hour build, a
bootloader the container lacks). `tests/test_e2e_coverage.py` fails the suite on a command in
neither, and on a listing a scenario has since made redundant, so a new command cannot go
untested unnoticed. `make e2e-coverage` prints both sets. A command counts once a scenario line
runs it (`sysforge <command>`, also inside `answer`, `expect_exit` or `output_has`), however
little it checks: the check finds a missing scenario, not a weak one.

## Writing a scenario

A scenario is a bash fragment in `scenarios/`, sourced with `set -euo pipefail` after `lib.sh`,
running as `demo` in `~`. Its header names where it starts, and optionally that it needs the
VM and a roadmap item it fails until fixed:

```bash
# What the scenario shows, in a sentence or two.
# start: ready
# needs: systemd
# xfail: <roadmap ID>
```

An `xfail` scenario's failure reports `XFAIL` and keeps the run green; once it passes it reports
`XPASS` and fails the run, so the marker comes off in the fix's own change. When only one check of a
scenario fails for an open item, wrap that check instead: `known_failure <roadmap ID> <command>`. Keep it local: build
from `stage_pkg <name>`, not a networked package, unless the network is the point.

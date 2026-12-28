# Everyday Commands

The commands you will use most, grouped by what you are trying to do. For the complete
reference (every verb, subcommand and flag) use `sysforge --help` (or `sysforge help <command>`)
and the [man page](../../man/sysforge.1); [DESIGN.md](../../DESIGN.md) documents the semantics
behind them.

---

## How SysForge fits with makepkg and pacman

- **`makepkg`:** `build` and `update` wrap it (with flag passthrough) to build the packages
  SysForge manages, injecting your compiler-flag profile via a temporary `makepkg.conf`.
  A profiled front-end for those packages, not a general `makepkg` replacement.
- **`pacman`:** SysForge wraps *part* of the surface: search/query, install (through
  `build`/`update`/`packages`), and uninstall (`sudo pacman -R` plus build-state demotion).
  It deliberately does not cover all of pacman; pacman remains the package-database authority.

---

## Build and maintain packages

```bash
sysforge build PKG [-si]        # build (and install) with the resolved profile
sysforge build PKG --rebuild    # rebuild even if the same version is already built
sysforge update                 # rebuild outdated managed packages
sysforge fetch PKG              # download a PKGBUILD without building
sysforge resolve PKG            # show which profile applies to PKG, and why
```

## Repair what an upgrade broke

```bash
sysforge repair                 # rebuild every AUR or source-built package missing a library or symbol
sysforge repair PKG             # only this one
sysforge repair --dry-run       # list what is broken; build nothing
sysforge repair --prepare       # build the repairs now, install them with the next sysforge repair
```

It needs no setup and doesn't take a package over: one that SysForge didn't build is rebuilt with your
system's `makepkg.conf` flags and stays with the tool that installed it.

## Everyday package lifecycle

```bash
sysforge search cosmic          # search installed, repo, and AUR for a term
sysforge uninstall mesa         # remove a package (demotes it out of build state)
sysforge revert-to-stock mesa   # undo a source-built package back to the repo version
sysforge self-uninstall         # revert everything to stock, then remove SysForge itself
```

## Manifest and build state

```bash
sysforge packages list          # manage the package manifest
sysforge state list             # inspect build state
```

To see why a package got its flags, whether `update` would rebuild it, and how to stop that:

![sysforge resolve cbonsai --show-flags lists the profile and compiler flags the package gets, sysforge update --dry-run finds nothing to change, and after sysforge state forget cbonsai, sysforge state list shows it as opted out](../assets/inspect.gif)

## Inspect and diagnose

```bash
sysforge doctor                 # fast full system health sweep
sysforge doctor pkg mesa-git    # health-check one package's deps + linkage
sysforge doctor pkg --all --deep  # every package, programs included (a minute or more)
sysforge log [PKG]              # page the unified log, or one package's build log
sysforge log --verb update      # page the log a verb's last run left
sysforge env                    # show the inherited build environment and its sources
sysforge bench toolchain        # time the installed clang against the stock repo clang
sysforge bench package mesa     # time one package's build with the stock clang and yours
sysforge help [COMMAND]         # help for sysforge or one command (same as --help)
```

Which check to run depends on what is wrong:

```mermaid
flowchart LR
    accTitle: Which check to run for which symptom
    accDescr: For one program that will not start, run doctor pkg. For a black screen, stutter or missing acceleration, run graphics check. For the machine in general, run doctor system. For a build that failed, run state failed and then log.
    q{"What is wrong?"}
    q -- "One program won't start" --> pkg["sysforge doctor pkg PKG"]
    q -- "Desktop, driver or game trouble" --> gfx["sysforge graphics check<br/>(--perf for stutter)"]
    q -- "Something after an update,<br/>or you're not sure" --> sys["sysforge doctor"]
    q -- "A build failed" --> failed["sysforge state failed,<br/>then sysforge log PKG"]
    pkg --> pkgl["Its dependencies, the libraries it links,<br/>its Rust toolchain and its files on disk"]
    gfx --> gfxl["Driver, Wayland and session, plus the<br/>libraries every graphics package links"]
    sys --> sysl["Toolchain, hardware, boot, storage,<br/>services, pacman, config and more"]
    failed --> faill["What failed or was refused,<br/>the likely fix, and the build output"]
```

## The graphics stack

Every installed package with a graphics role (compositor, mesa, Vulkan drivers, loader and
layers, EGL, Wayland and XWayland, VA-API, the kernel driver), `lib32` builds included, found
from the files each package installs:

```bash
sysforge graphics                       # list them: version, built by SysForge or stock, role
sysforge graphics list --source-built   # only the ones SysForge built
sysforge graphics check                 # graphics checks plus each graphics package's linkage
sysforge graphics check --perf          # ... and the advisory graphics-performance checks
sysforge graphics drivers               # mesa drivers the next build keeps ([mesa] filter_drivers)
sysforge graphics revert-to-stock       # every source-built graphics package back to the repo
```

`graphics revert-to-stock` takes `--dry-run` and `--yes` like `revert-to-stock`, and touches
nothing without a graphics role: a source-built `llvm-libs` stays. An AUR `-git` build goes back
to the repo package it stands in for (`vulkan-icd-loader-git` to `vulkan-icd-loader`); one that
stands in for none is left installed, and the plan says so. So is one that another installed
package still needs by name (a `lib32-` build with no repo package pins its 64-bit sibling): the
plan names the package to revert or uninstall first, rather than stopping halfway.

Both revert commands run one `pacman -S` per package by default, and stop at the first one that
fails, keeping the ones before it reverted. To revert everything in one transaction instead, so
a failure changes nothing, set this in `sysforge.toml`:

```toml
[revert]
transaction = "single"
```

## What this machine doesn't need

```bash
sysforge extras                 # graphics, desktop, toolchain and kernel packages
sysforge extras graphics        # one of them only (or: desktop, toolchain, kernel)
```

`extras` changes nothing. It sorts what it finds into three groups:

- **Not needed on this machine:** Vulkan drivers for a GPU you don't have, headers for a kernel
  that isn't installed, and what building LLVM left behind once you no longer build it. Each
  comes with the `pacman -Rs` command that removes it and the space that frees. pacman confirms
  first that nothing you keep would break. If the GPU, the installed kernels or sysforge's config
  can't be read, nothing that depends on it is listed here.
- **Optional, installed:** packages nothing else depends on, each with when it is useful, such as
  software Vulkan, your desktop's media player or LLVM's debugger. sysforge can't see whether you
  use them yourself.
- **Worth considering, not installed:** a few extras that fit your GPU, desktop or Wi-Fi.

Keep a driver you don't need today if you move the disk between machines or attach an external
GPU. Add-ons whose packages don't name your desktop can't be found and aren't listed.

## Output for scripts

For scripts, status bars and timers, `state list`, `graphics list`, `graphics check`, `graphics drivers`, `extras`, `doctor` and
`update --dry-run` take `--json`:
stdout then carries one JSON document with a top-level `"schema"` version and nothing else.
Fields may be added in a minor release; a renamed or removed field bumps `"schema"`.

## Config and your own artifacts

```bash
sysforge config check           # settings sysforge retired or does not know
sysforge config clean           # rewrite the retired ones (--unknown: drop unknown ones)
sysforge config reset FILE [KEY]  # back to the shipped default (whole file: keeps a backup)
sysforge config merge           # adopt shipped config-default drift (.sfnew)
sysforge setup                  # pacman integration (IgnoreGroup + hooks), a preset, update preferences
sysforge artifact list          # inventory your scripts, systemd units, pacman hooks
sysforge artifact review        # offer newly-discovered ones for adoption
sysforge artifact deploy NAME   # push a managed artifact to the live system
```

Adopted artifacts are drift-tracked: `deploy` and `remove` both refuse when the live copy
changed outside SysForge, until you pick a winner (`--force`, or `--adopt-live` to fold the
live copy back in).

To override system defaults without touching `/etc/sysforge/`, create user copies in
`~/.config/sysforge/`.

## Freezing source downloads

```bash
sysforge update --frozen              # refuse new AUR/VCS source egress for this run
sysforge update --thaw mesa-git       # ...except mesa-git
sysforge update --no-frozen           # lift an [security] freeze_sources = true default
```

`--frozen` (or `[security] freeze_sources = true` in `sysforge.toml`) blocks new AUR clones,
official-repo (`pkgctl`) checkouts, source-sync fetches, and VCS version probes; existing
checkouts still build. `--thaw` and `--no-frozen` are both run-scoped lifts only; nothing
persists. The [freeze guide](freeze.md) covers the details.

To keep sysforge away from the AUR altogether, set `[aur] enabled = false` in `sysforge.toml`:
no clones, lookups, search results or package-list downloads. AUR-tracked packages are
reported as `AUR disabled` and left alone; repo and local packages work as before.

---

## Everything else

For the rest (`--cleansrc`, `--install-only`, throttling, profiling/`--timings`, the `doctor`
axes, `run <stage>`, and profile/rule semantics), see `sysforge --help`, the
[man page](../../man/sysforge.1), and [DESIGN.md](../../DESIGN.md) (`glow -p DESIGN.md` to render
in-shell).

# SysForge

SysForge is a package health checker and AUR helper for Arch Linux that finds and repairs what library updates break. After every `pacman` transaction it names the AUR packages, and the ones it built, that lost a library they need. It also diagnoses graphics stack issues, and builds packages with the compiler flags you choose.

![A PKGBUILD from the AUR, the repos or your own gets the profile a rule picks for it, is built with those compiler flags and installed by pacman; sysforge update repeats the build when the source moves on or an upgrade removes a library the build needs; sysforge graphics check and sysforge doctor check the installed system](docs/assets/loop.svg)

More charts: [what `build` and `update` do](docs/guides/getting-started.md#what-a-build-does),
[a library breakage](docs/guides/drift.md#when-an-upgrade-removes-a-library-a-build-needs),
[which check to run](docs/guides/commands.md#inspect-and-diagnose),
[undoing things](docs/guides/what-sysforge-touches.md#undoing-it),
[a kernel build](docs/guides/kernel.md#what-a-run-does) and
[a fresh install](docs/guides/fresh-install.md#4-run-the-bootstrap-pipeline).

**Build and maintain a package.** Review the PKGBUILD, build it for your CPU, install it, and let `update` keep it current:

![On a fresh install, sysforge build cbonsai -si reviews the AUR package's PKGBUILD, builds it with -march=native and installs it; sysforge update then finds nothing to rebuild](docs/assets/quickstart.gif)

**Change your flags, and SysForge knows what is out of date.** It shows which flags differ from the ones a package was built with, then rebuilds it:

![After the default profile changes from standard to optimized, sysforge update --dry-run --explain-drift lists the flags that differ for cbonsai, and sysforge update --rebuild-on-flag-drift rebuilds it](docs/assets/drift.gif)

**Find what an update broke, before you reboot.** When a system upgrade removes a library that one of your
AUR or source-built packages still needs, SysForge names the package as `pacman` finishes, and the next
`update` rebuilds the ones it tracks. You can also check by hand:

```bash
sysforge graphics check      # driver, Wayland and session checks, plus the libraries each graphics package links
sysforge doctor pkg mesa-git # one package's dependencies and libraries
```

A library can also break a package without changing its version. `doctor` compares the versioned symbols
a package's shared libraries need with the ones their dependencies export, and names what is missing
([what it checks](docs/guides/drift.md#when-a-library-drops-a-symbol)):

![demo-render was rebuilt at the same version, and demo-app stops with a symbol lookup error; sysforge doctor pkg demo-plugin names the missing std::string symbol; after sysforge build --rebuild, demo-app runs and doctor finds nothing](docs/assets/symbols.gif)

<sub><!--version-->v4.2.0<!--/version--></sub>

---

## Quick start

Install from the AUR, run the one-time setup, then build. Anything you build is maintained from
then on: `sysforge update` rebuilds it as upstream moves, repo packages included.

```bash
git clone https://aur.archlinux.org/sysforge.git && cd sysforge && makepkg -si
sudo sysforge run reconfigure && sudo sysforge run hardware   # one-time setup
sysforge build neovim-git -si                                 # build and install with your profile
sysforge update                                               # later: rebuild what has moved on
```

[Getting started](docs/guides/getting-started.md) (**▶ recording**) walks through each step, from
the requirements to choosing gcc or LLVM.

---

## Everyday use

`build`, `update` and `resolve` cover most days; `doctor`, `log` and `state` explain what
happened. [Everyday commands](docs/guides/commands.md) (**▶ recording**) lists them all by task, and shows how
SysForge fits alongside `makepkg` and `pacman`.

---

## Guides

Every package gets `-march=native`, link-time optimization (LTO) or whichever profile matches it.
The guides cover that and what goes further, one feature each (**▶ recording** marks a page that
shows it running):

- [Drift and rebuilds](docs/guides/drift.md) (**▶ recording**): what `update` rebuilds on its own
  after a profile or compiler change, and what it only reports.
- [Profile-guided optimization (PGO)](docs/guides/pgo.md): for a package, and for the kernel with
  AutoFDO and Propeller, including how to collect a profile that actually helps.
- [Sandboxed builds](docs/guides/sandbox.md): running PKGBUILDs in a clean chroot instead of as you.
- [Freezing sources](docs/guides/freeze.md): `--frozen`, `--thaw`, reviewing changed sources and
  PGP key fetches.
- [Custom kernels](docs/guides/kernel.md) and [boot entries](docs/guides/boot-entries.md):
  `sysforge run kernel` from config review to boot-safety checks, and the loader entries it writes.

The [concept pages](docs/concepts/) explain the techniques themselves, independent of SysForge, and
the [glossary](docs/concepts/glossary.md) defines the terms.

---

## What SysForge touches

SysForge installs packages and edits a few system files, always through `sudo` and only for the
command that needs it. [What SysForge touches](docs/guides/what-sysforge-touches.md) lists every
file it writes, every root command it runs, and how to undo it, for one package or entirely.

---

## Fresh install from the Arch ISO

SysForge can also install a whole system from the Arch ISO, then build everything in your package
list with your profile. [Fresh install](docs/guides/fresh-install.md) covers it from connecting
to the network to the first boot.

---

## About

SysForge started as a tool to streamline its author's own Arch Linux build and maintenance workflow on a daily-driver machine, and grew into a general-purpose AUR helper. The codebase is developed essentially end-to-end with Claude Code, but it is deliberately structured to stay hand-editable: the modular design docs under `docs/design/` are the source of truth, every module has a documented owner and API, and the full test suite gates every change. Planned features live in [ROADMAP.md](ROADMAP.md).

Issues are the best channel for bug reports and feedback; pull requests are welcome too. See
[CONTRIBUTING.md](CONTRIBUTING.md), or [run SysForge from a git checkout](docs/guides/from-a-checkout.md)
to try changes without the AUR.

Releases are GPG-signed; [Verifying releases](docs/guides/verifying-releases.md) shows how to
check one. SysForge follows XDG, FHS, SemVer, Keep a Changelog and REUSE, among others; the full
list with how each is enforced is in [DESIGN.md](DESIGN.md) (§Standards & Specifications).

MIT licensed. See [LICENSE](LICENSE).

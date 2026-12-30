# SysForge

SysForge tells you when an update has broken one of your AUR packages, and rebuilds it. Install it and keep updating Arch Linux as you do now, with `pacman` or any AUR helper:

![After sudo pacman -Syu upgrades demo-render, the hook says that demo-player needs a library that is no longer installed, and demo-player fails to start; sysforge repair rebuilds it, and it runs again](docs/assets/repair.gif)

After every `pacman` transaction it checks your AUR packages, and any package it built itself, for libraries that are no longer installed. The warning comes at the end of `pacman`'s output and as a desktop notification, which returns at each login until the package works. `sysforge repair` rebuilds what broke and leaves it to the tool that installed it.

The automatic check finds missing libraries only, and finds them after the update: it doesn't stop one from breaking something. It lets you repair it before you reboot into it.

<sub><!--version-->v4.2.0<!--/version--></sub>

---

## Use as much of it as you want

| | You | SysForge |
| --- | --- | --- |
| **1. Get told** | install it and update as before | names each package an update broke |
| **2. Repair and diagnose** | run a command when something is wrong | finds the cause, rebuilds the package, or puts the repo's version back |
| **3. Build with it** | let it manage your builds | builds AUR and repo packages with your compiler flags, and keeps them current |

The first two need no setup, and neither takes over a package that another tool installed.

---

## Quick start

```bash
git clone https://aur.archlinux.org/sysforge.git && cd sysforge && makepkg -si
```

That is all the automatic check needs. The notifications start at your next login. To have repairs
built in the background, ready to install, or to turn notifications off, see
[the drift guide](docs/guides/drift.md#when-an-upgrade-removes-a-library-a-build-needs).

To build packages with SysForge too, run its one-time setup first:

```bash
sudo sysforge run reconfigure && sudo sysforge run hardware
sysforge build neovim-git -si     # build and install with your profile
sysforge update                   # later: rebuild what has moved on
```

[Getting started](docs/guides/getting-started.md) (**▶ recording**) walks through each step, from
the requirements to choosing gcc or LLVM, and says what to expect
[beside another AUR helper](docs/guides/getting-started.md#beside-another-aur-helper).

---

## When something is wrong

```bash
sysforge repair               # rebuild every AUR package that is broken
sysforge doctor pkg PKG       # one package: its dependencies, libraries and files
sysforge graphics check       # driver, Wayland, session and libraries
sysforge doctor               # boot, storage, services, pacman and more
sysforge revert-to-stock PKG  # put the repo's build back
sysforge extras               # optional packages: what fits, what isn't needed
```

`graphics check` has been tested on Nvidia hardware only.

A library can also break a package without changing its version. `doctor pkg` compares the symbols a
package's libraries need with the ones installed, and names what is missing; `--deep` checks programs
the same way ([what it checks](docs/guides/drift.md#when-a-library-drops-a-symbol)):

![demo-render was rebuilt at the same version, and demo-app stops with a symbol lookup error; sysforge doctor pkg demo-plugin names the missing std::string symbol; after sysforge repair demo-plugin, demo-app runs again](docs/assets/symbols.gif)

[Which check to run](docs/guides/commands.md#inspect-and-diagnose) (**▶ recording**) goes from the
symptom to the command.

---

## Build with it

SysForge is also a full AUR helper. It shows you a PKGBUILD before the first build and each change
after that, builds with the compiler flags of the profile you choose (`-march=native` by default), and
works for repo packages as well as the AUR:

![On a fresh install, sysforge build cbonsai -si reviews the AUR package's PKGBUILD, builds it with -march=native and installs it; pacman -Qi shows it in the sf-build group; sysforge update then finds nothing to rebuild](docs/assets/quickstart.gif)

`sysforge update` can upgrade the system in the same run (`--sysupgrade`). Before it starts, it lists
the rebuilds that upgrade will cause and the libraries that change under each one, and asks. When you
change your flags, it shows which packages were built with the old ones and rebuilds them
[when you say so](docs/guides/drift.md) (**▶ recording**).

![A PKGBUILD from the AUR, the repos or your own gets the profile a rule picks for it, is built with those compiler flags and installed by pacman; sysforge update repeats the build when the source moves on or an upgrade removes a library the build needs; sysforge graphics check and sysforge doctor check the installed system](docs/assets/loop.svg)

[Everyday commands](docs/guides/commands.md) (**▶ recording**) lists the commands by task.

---

## Going further

One guide each:

- [Profile-guided optimization (PGO)](docs/guides/pgo.md): for a package, and for the kernel with
  AutoFDO and Propeller, with `sysforge bench` to measure what it gained.
- [Sandboxed builds](docs/guides/sandbox.md) in a clean chroot, and
  [freezing sources](docs/guides/freeze.md) so nothing new is fetched without your say.
- [Your own scripts, units and hooks](docs/guides/own-files.md): notice when one changes, and put it
  back.
- [Custom kernels](docs/guides/kernel.md) and [boot entries](docs/guides/boot-entries.md).
- [A fresh install from the Arch ISO](docs/guides/fresh-install.md), with your package list built from
  source.

The [concept pages](docs/concepts/) explain the techniques themselves, independent of SysForge, and
the [glossary](docs/concepts/glossary.md) defines the terms.

---

## What SysForge touches

SysForge installs packages and edits a few system files, always through `sudo` and only for the
command that needs it. [What SysForge touches](docs/guides/what-sysforge-touches.md) lists every
file it writes, every root command it runs, and how to undo it, for one package or entirely.

---

## Documentation

Every guide is in [docs/guides](docs/guides/), some with a recording or a diagram of what they
describe. [Getting started](docs/guides/getting-started.md) is the first one to read,
[Everyday commands](docs/guides/commands.md) the one to come back to. In a terminal,
`sysforge help` and `man sysforge` cover every command and option.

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

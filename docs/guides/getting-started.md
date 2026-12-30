# Getting Started with SysForge

What SysForge does once it is installed, then your first optimized build and what happens to that
package afterwards. The [README](../../README.md#quick-start) has the short version.

---

## Requirements

- Arch Linux, the primary supported base. CachyOS is validated each minor release for
  packaging, dependency resolution, `makepkg.conf` handling and version comparison; other Arch
  derivatives are expected to work but are unvalidated. The bootstrap, kernel-staging and
  graphics/DKMS features are validated on Arch only. `sysforge doctor system --distro` reports
  which tier the machine you are on falls in.
- Python 3.11+, plus `makepkg`, `pacman` and `sudo`.
- Nothing else for the AUR: SysForge builds AUR packages itself. It also
  [works beside another AUR helper](#beside-another-aur-helper).

SysForge's writable runtime directories (`/var/lib/sysforge`, `/var/cache/sysforge`) are owned by
the `sysforge` group. The package install creates the group; the first privileged run also adds
your user to it. Group membership only takes effect after you log out and back in. Until then
SysForge gives your user access to those directories directly (an ACL), so nothing breaks; you
may just be prompted for `sudo` once more than usual.

---

## How much of it to use

There is one package and nothing to choose when you install it:

1. **Get told.** Installing is enough. After every `pacman` transaction SysForge checks your AUR
   packages and names each one that broke. Desktop notifications start at your next login.
2. **Repair and diagnose.** When something is wrong, run `sysforge repair`, `sysforge doctor` or
   `sysforge graphics check`. They need no setup.
3. **Build with it.** `sysforge build` and `sysforge update` build packages with your compiler flags
   and keep them current. This is the part that has a setup, below.

You can stop at any of them, and go further later by running the next command. The first two never
take over a package that another tool installed.

---

## Building with it, in five steps

For the check and the repair commands, step 1 is all you need.

```bash
# 1. Install from the AUR
git clone https://aur.archlinux.org/sysforge.git
cd sysforge && makepkg -si

# 2. One-time setup (build and update offer it until both complete)
sudo sysforge run reconfigure   # adopt system/toolchain defaults
sudo sysforge run hardware      # detect CPU/GPU, write the hardware profile

# 3. Edit the shipped config (self-documented)
sudo vim /etc/sysforge/profiles.toml

# 4. Build and install a package with your active profile
#    (bare makepkg short flags pass straight through)
sysforge build neovim-git -si

# 5. Rebuild outdated installed AUR packages
sysforge update
sysforge update --devel       # VCS packages too
sysforge update --dry-run     # preview only
sysforge update --sysupgrade  # run `pacman -Syu` before the rebuilds
```

Before step 1, [What SysForge touches](what-sysforge-touches.md) lists every file it writes,
when it uses `sudo`, and how to undo it.

---

## Choosing a compiler

The default build profile uses the system gcc. LLVM (clang/lld) is fully supported but opt-in:
install the LLVM `optdepends` (`clang`, which pulls in `llvm` and `compiler-rt`, and `lld`) and
set `toolchain = "llvm"` in `[defaults]` or a profile. To have sysforge install
the repos' LLVM and make it the default compiler, set `enabled = true`, `compiler = "llvm"` and
`pgo = false` in `toolchain.toml` and run `sysforge run toolchain`. Its own PGO build of LLVM is
[deprecated](pgo.md#toolchain-pgo-optimized-clang): the repos' clang is already built that way.

---

## What a build does

![The PKGBUILD is found and its profile picked, you review a changed source, dependencies are installed, makepkg builds the package and pacman installs it when you passed -i. A refused review or a failed build is recorded for build --failed.](../assets/quickstart.svg)

`sysforge resolve <pkg>` shows which profile that step picks, and why, without building.

---

## What happens after a build

Anything you `build` is then *maintained*: `sysforge update` rebuilds it from source as upstream
advances. This works for repo packages too: `sysforge build mesa` keeps your optimized mesa
current. The first time, `build` asks before it builds a repo package from source, and saves
your answer in `packages.toml`:

![The first time you build a package that Arch's repos carry, sysforge asks before it builds it from source and saves the answer. Then it checks out Arch's own PKGBUILD, builds it with your profile, installs it in the sf-build group and maintains it. Answering no builds nothing.](../assets/repo-build.svg)

![sysforge build tree -si asks whether to build the repo package tree from source, compiles it with -march=native, and pacman -Qi then shows it in the sf-build group](../assets/repo-build.gif)

To stop maintaining one:

- `sysforge state forget <pkg>` drops it from build state, leaves the installed build alone.
- `sysforge revert-to-stock <pkg>` reinstalls the repo build over it and demotes it in one step.
- `sudo pacman -S <pkg>` works too; the next `update` reconciles it back to stock.

`forget` and `revert-to-stock` are remembered: `update` will not pick the package back up
through a `packages.toml` entry or `repo_mode = "build_from_source"` (`sysforge state list`
shows these). `sysforge build <pkg>`, `sysforge update <pkg>` or `sysforge packages add <pkg>`
takes it back.

When a profile or the compiler changes, `update` also notices packages built the old way. The
[drift guide](drift.md) explains what it rebuilds on its own and what it only reports.

---

## Beside another AUR helper

You can keep the helper you have. SysForge's hooks run after every `pacman` transaction, whichever tool
started it, and name any AUR package it broke. `sysforge repair` rebuilds that package and leaves it to
the tool that installed it.

`sysforge update` goes further: it covers every installed AUR package, and one it rebuilds becomes a
SysForge build, which `update` then maintains. To keep the other helper from replacing those builds, let
`sysforge setup` add `IgnoreGroup = sf-build` to `/etc/pacman.conf`: they are all in that group, and
`pacman` and tools that follow its configuration skip them.

---

## Reviewing and confirming

Before a changed source is built, `update` and `build` show you what changed since the last
change you accepted and ask. With no terminal (a timer, cron, a pipe) that package is refused
instead: the rest of the run still builds, the summary lists it and the run exits 1. Changes
from Arch's own packaging repos are accepted without asking. For unattended runs, set
`[build] review = "accept"` in `packages.toml` (accepted changes are listed in the summary)
or pass `--no-review`; the [freeze guide](freeze.md) explains the trade-off.

### Finishing what a run left behind

sysforge remembers every package whose build failed and every package it refused at review,
until it builds. `sysforge state failed` lists them, with the fix sysforge diagnosed when it
recognised the failure. A package skipped because an AUR dependency failed to build is listed
too, with that dependency named. Once you have dealt with them (reviewed the change, added an override
in `profiles.toml` or `packages.toml`, installed a missing key), build exactly those again:

```bash
sysforge build --failed
```

At a terminal that also shows you each refused change to review. Nothing else is rebuilt, and
each entry clears as its package builds. With nothing recorded it does nothing. This is the
usual follow-up to an unattended `update`.

At a terminal, `update` asks its questions before it changes anything. It shows each changed
source for review, then prints its plan (what it will rebuild and why, how long each build
should take going by earlier ones, the total, the libraries each rebuild links that the system
upgrade changes, what it will upgrade, and the protections in force) and asks `Proceed? [Y/n]`.
One question can come later: when the system upgrade turns out to need a rebuild the plan didn't
foresee, and you haven't reviewed that package's source, it asks before building it. `--yes`, or
`confirm_plan = false` in `packages.toml`, skips the question. `sysforge setup` asks about these
choices (confirmation, review, AUR, build sandbox) and saves the ones you change.

![Update previews the system upgrade, syncs sources, compares versions, asks for review and then for confirmation. Only after that does it upgrade the system, check again for packages that now need a rebuild, build and install. A package found by that second check can still ask for review.](../assets/update.svg)

![cbonsai 1.4.0 is installed; sysforge update finds 1.4.2, shows its PKGBUILD for review, prints the plan, asks to proceed, and builds and installs it](../assets/update.gif)

To stop sysforge asking anything at all, even at a terminal (an overnight `update` left
running, an `ssh -t` script), pass `--unattended`, or set `unattended = true` under `[ui]` in
`sysforge.toml` (`--no-unattended` or `SYSFORGE_UNATTENDED=0` gets the questions back for one
run). Every question
then gets the answer it would get with no terminal: an unreviewed change is refused, no PGP key
is imported, `update` goes ahead without asking `Proceed?`, and a removal refuses unless you
pass `--yes`. Apart from the plan question, which only confirms what you asked for, it never
answers yes for you. It does not ask for your sudo password either, so a run that installs
anything needs sudo credentials that are already cached or a `NOPASSWD` rule; without them it
stops before changing anything.

If you have one clear goal, `sysforge setup` first offers a preset that sets several of these at
once, showing each change before it writes anything: `performance` (the LLVM toolchain and the
`optimized` profile), `low-friction` (no plan confirmation and no source review) or `secure`
(the `hardened` flag profile, review and confirmation on, clean-chroot builds once a chroot
exists, and kernel hardening). The values it writes are ordinary settings you can change later.
`sysforge setup --preset NAME` applies one without asking.

---

## How much it prints

By default sysforge prints errors plus the primary output only; `-v`/`-vv`/`-vvv` add
warnings/info/debug. To raise that baseline permanently set `sysforge.toml [log] verbosity`
(0–3), for example `verbosity = 2` to always see progress narration. A CLI flag always wins, and
`--quiet` forces silence (verbosity 0) for a single run.

Next: [Everyday commands](commands.md).

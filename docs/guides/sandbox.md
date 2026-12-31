# Sandboxed Builds with SysForge

A PKGBUILD's `prepare()`/`build()`/`package()` are arbitrary code, and by default they run as
you, with read access to `~/.ssh`, your GPG material and your browser profiles. Turn on the
build sandbox to run them inside a clean container instead.

![Each build gets a fresh copy of the chroot. The dependencies the PKGBUILD declares are installed in it: your own builds at the versions you run, and the rest from the repos. If one can be found nowhere, sysforge stops before the container starts. The PKGBUILD's code then runs in the container, which sees the PKGBUILD's directory but not your home directory. The finished package is left in PKGDEST on your system.](../assets/sandbox.svg)

---

## Turning it on

```bash
sudo pacman -S devtools                        # one-time
mkarchroot ~/chroot/root base-devel            # one-time
```

```toml
# /etc/sysforge/sysforge.toml (or ~/.config/sysforge/sysforge.toml)
[security]
sandbox_builds = true
sandbox_chroot_dir = "~/chroot"
```

Builds then run through `makechrootpkg`; artifacts still land in your usual `PKGDEST`, or beside the
PKGBUILD when you have not set one. Keep them there: a later sandboxed build that depends on one
takes it from that place.
Freezing gates what code comes *in* ([freeze guide](freeze.md)), sandboxing gates what a build
can *reach*. They are independent and can be used together. A single profile can override the
switch either way with `sandbox_builds` in `profiles.toml`. For one run, `sysforge build
--no-sandbox <pkg>` (or `--sandbox`, and the same on `update`) decides it for every package,
whatever the config and profiles say: the quickest way to check whether the sandbox is what
breaks a build. Builds that cannot be isolated stop
with an error rather than quietly running unsandboxed, and `run toolchain` / `run kernel` are
never sandboxed, since both build against the host they are upgrading.

The first sandboxed build of a run also updates the chroot itself (`~/chroot/root`), so you don't
have to. If that fails, for example because a mirror is down, sysforge warns and carries on: each
build still updates its own copy. Set `sandbox_update = false` under `[security]` to turn both
updates off.

---

## How dependencies resolve

The container has its own `pacman.conf`, so on its own it would resolve build dependencies from
the stock repos rather than from what you have installed. sysforge closes that gap two ways:

- Packages built earlier *in the same run* are injected into the container directly.
- Everything else you built from source is published to a local pacman repo,
  `[sysforge-local]`, at the versions you actually have installed. The chroot lists it ahead of
  the stock repos and mounts it read-only, so a sandboxed build links against what your host
  runs, including your own toolchain. This is on by default whenever the sandbox is on; set
  `sandbox_local_repo = false` under `[security]` to resolve those dependencies from the stock
  repos instead. It adds a `[sysforge-local]` block to `<sandbox_chroot_dir>/root/etc/pacman.conf`.
  Other tools that use the same chroot see that repo too (read-only), so keep sysforge's state
  directory in place while the block is there; turning the setting off removes the block on the
  next sandboxed build.

AUR packages installed some other way are in no stock repo either, so they reach the container
the same way, from their built package files. A package a repo has since dropped (for example
one that moved from `[multilib]` to the AUR) is taken from pacman's cache when the signed file
of the version you run is still there. If a build needs such a package and no copy of it exists
anywhere, sysforge stops before starting the container and names the package to build first,
for example `sysforge build lib32-tdb`.

---

## What differs from a host build

A sandboxed build still differs from a host build in one way that is a feature: only the
dependencies a PKGBUILD declares are installed, so a package can't silently pick up an optional
library that merely happens to be on your system. `build_state.toml` records whether each
package was built in the sandbox, and `sysforge update --explain-drift` lists packages built
the other way after you change the setting (`--rebuild-on-flag-drift` rebuilds them; see the
[drift guide](drift.md)).

# Drift and Rebuilds with SysForge

What `sysforge update` rebuilds on its own, what it only reports, and how to act on what it
reports. "Drift" means a package you built is no longer what a fresh build would produce: a
newer version upstream, a different compiler, or different flags.

For the internals see [DESIGN.md](../../DESIGN.md) (§Drift detection, §`update`). This guide
only describes how to use it.

---

## Three kinds of drift

| Kind | What changed | What `update` does |
| --- | --- | --- |
| **Version** | The PKGBUILD's version is newer than the installed one | Rebuilds it |
| **Toolchain** | The package was built with a different compiler than a fresh build would use | Reports it |
| **Flag** | The package's flags now resolve differently than when it was built | Reports it |

Version drift is the ordinary "there is an update" case and needs nothing from you. The other
two are reported on a single line at the end of the version check and left alone unless you
ask for a rebuild. A package that needs a library an upgrade removed is a separate case, below.

---

## When an upgrade removes a library a build needs

After every `pacman` transaction, whoever ran it, a hook checks the packages SysForge can rebuild
(AUR and other foreign packages, and the repo packages it builds from source). The transaction
itself is never blocked or undone:

![After a pacman transaction a hook checks whether any AUR or source-built package needs a library that is gone. If one does, pacman's output ends with the package, the library and the repair command, and the desktop shows a notification. sysforge repair rebuilds the package; if you don't run it, the next sysforge update rebuilds the ones it maintains.](../assets/repair.svg)

![After sudo pacman -Syu upgrades demo-render, the hook says that demo-player needs a library that is no longer installed, and demo-player fails to start; sysforge repair rebuilds it, and it runs again](../assets/repair.gif)

On a desktop with notifications you also get one naming the package and the repair command, and again
at each login while it is still broken. In `/etc/sysforge/sysforge.toml`:

<!-- illustrative -->
```toml
[repair]
notify = "on"        # "off" for none; "prepare" to also build the repair in the background
```

With `"prepare"`, `sysforge repair` only has to install the finished build. It builds nothing newer than
the source you last accepted at review, and nothing is installed until you run the command. A package
that can't be built that way (never reviewed, a missing build dependency, a sandboxed build) gets the
ordinary notification with the reason.

The hook looks for missing libraries only. `sysforge doctor pkg --all` checks every installed
package for them, and also finds dropped symbols.

### When a library drops a symbol

A library can be rebuilt at the same version, with the same soname, and still lose a symbol that
something you built needs. `pacman` and the hook see nothing wrong; the program fails when it starts:

![Before, a plugin needs two symbols and the library exports both. After the library is rebuilt at the same version and soname, it no longer exports std::string::~basic_string. pacman sees no change; sysforge doctor pkg names the missing symbol](../assets/symbols.svg)

`sysforge doctor pkg` names the symbol, and rebuilding the package that needs it fixes it:
`sysforge repair <pkg>`, the command `doctor` prints. `doctor` also queues the package, so the next
`sysforge update` rebuilds it if you don't (`--no-queue` turns that off).

![demo-render was rebuilt at the same version, and demo-app stops with a symbol lookup error; sysforge doctor pkg demo-plugin names the missing std::string symbol; after sysforge repair demo-plugin, demo-app runs again](../assets/symbols.gif)

This check reads the shared libraries (`.so` files) a package installs, and only the symbols that carry a
[version tag](../concepts/shared-libraries-and-abi.md#symbol-versioning), such as `memcpy@GLIBC_2.14`.
A program's own file gets the missing-library check only, unless you ask for the deep scan:

```bash
sysforge doctor pkg PKG --deep      # one package and what it depends on
sysforge doctor pkg --all --deep    # every package; takes a minute or more
```

It also checks programs for dropped symbols, and packages for an interpreter that is gone, modules built
for a Python, Perl or kernel version that is no longer installed, and a CPU level your machine lacks.

[Shared libraries and ABI](../concepts/shared-libraries-and-abi.md) explains how both breakages happen.

---

## I changed a profile: what rebuilds?

Nothing, until you say so. An edit to `profiles.toml` can change the flags of every package
you build from source, so an unattended `update` that rebuilt on flag drift could start a
full-system rebuild from one line. Instead the next `update` prints:

```text
flag drift: 12 package(s) resolve to different flags than when built: mesa, llvm, ffmpeg (+9 more).
Pass --rebuild-on-flag-drift to rebuild, or --explain-drift to list.
```

See exactly what changed, without building or downloading anything:

```bash
sysforge update --explain-drift
```

`--explain-drift` lists both axes and exits. Each flag-drifted package gets a per-key diff
(`+` for a flag key that is new, `-` for one that is gone, `old → new` for one that changed):

```text
[SYSFORGE] No toolchain drift. Active variant: stock_llvm.
[SYSFORGE] 2 package(s) resolve to different flags than when built:
  mesa
  CFLAGS: '-O2 -march=native ...' → '-O3 -march=native ...'
  ffmpeg
  CFLAGS: '-O2 -march=native ...' → '-O3 -march=native ...'
```

The report never touches the network: it skips the source sync and every version lookup, because
both axes compare your local PKGBUILD, config and toolchain against what `build_state.toml`
recorded.

When the diff is what you meant, rebuild the drifted packages:

```bash
sysforge update --rebuild-on-flag-drift
```

To rebuild a single package instead, use `sysforge build <pkg> --rebuild -si`. Without `--rebuild`,
`build` can take the package file from the earlier build again, because the version hasn't changed;
`-si` installs the result.

![You change a profile. The next sysforge update compares the flags each package was built with against the flags it would get now, and reports the ones that differ without rebuilding them. With --explain-drift it lists each difference; with --rebuild-on-flag-drift it rebuilds them.](../assets/drift.svg)

The whole cycle on a fresh install: a package built with the shipped `standard` profile, the
default switched to `optimized`, the drift reported, then rebuilt with the new flags.

![After the default profile changes to optimized, sysforge update --dry-run --explain-drift lists the CFLAGS and LDFLAGS a package built with the standard profile would change to under optimized, then sysforge update --rebuild-on-flag-drift rebuilds it with -O3](../assets/drift.gif)

---

## What counts as flag drift

Flag drift compares the **effective** flags (what makepkg would actually be handed) against
the effective flags recorded at build time. So beyond a profile edit, all of these drift a
package:

- a `[[rules]]` change that matches the package to a different profile;
- a change to `[preserved_system_tokens]` or `[append_conflict_groups]` in `profiles.toml`;
- a change to the hardening baseline in `/etc/makepkg.conf`;
- turning the build sandbox (`[security] sandbox_builds`, or a profile's `sandbox_builds`) on or
  off, since a sandboxed build links against different dependency versions. This one shows up
  as its own diff line: `sandboxed: False → True`.
- a change to a build input that never passes through a profile. Each shows up as its own
  diff line, named by the input:
  - `python`: the Python minor version for a package that depends on Python at runtime, so
    `[build] python` in `sysforge.toml` or a distro Python upgrade (`3.13 → 3.14`). A patch
    release such as 3.13.1 → 3.13.2 does not count;
  - `mesa_gallium` / `mesa_vulkan`: mesa's driver lists, with `[mesa] filter_drivers` on, after
    you change `[mesa] gallium`/`vulkan` or swap the GPU they are detected from;
  - `llvm_targets`: LLVM's target list, after a `toolchain.toml [llvm] targets` change or a
    GPU swap. LLVM belongs to the toolchain stage, so this is reported with a
    `sysforge run toolchain` hint rather than rebuilt by `update`;
  - `pgo_profile`: the PGO profile an `update` rebuild would reuse from the package's store, so
    one that appeared (`+pgo_profile`) or was deleted (`-pgo_profile`) since the build. A package
    built with `--pgo=use` is checked for these inputs too, though not for its profile flags.

  A package built before sysforge recorded its build inputs shows no build-input drift until
  its next rebuild.

Three cases never show flag drift:

- A PKGBUILD with `options=('!buildflags')`: makepkg ignores the configured flags, so a flag
  change cannot affect it. The sandbox and build-input lines above still apply.
- A package whose build compiles nothing, such as a prebuilt `-bin` package that only unpacks
  and copies files: no compiler sees the flags. sysforge decides this when it builds the package,
  and only when the PKGBUILD has no `build()` step, no build-system makedepends and no compile
  command; anything less clear counts as compiling. The sandbox and build-input lines still apply,
  and so does toolchain drift. A package built before sysforge made this check is still judged
  on its flags until its next rebuild.
- A package built before sysforge recorded flags. Rebuild it once and it is tracked from then on.

---

## Toolchain drift

Every source build records which toolchain built it (`gcc` or `stock_llvm`; `pgo_llvm`
marks a clang from the PGO build that 5.0.0 removed) and a fingerprint of the compiler. A package drifts when either one differs from the active
toolchain:

- **different variant:** you switched `toolchain.toml` from `compiler = "gcc"` to LLVM, and
  older packages still carry `gcc`;
- **same variant, rebuilt toolchain:** `sysforge run toolchain` rebuilt clang (other targets
  or flags, same version), so packages built with the old binary differ from what you would
  get now.

```text
toolchain drift: 40 package(s) built under a different toolchain than active (stock_llvm): mesa (gcc), ...
Pass --rebuild-on-toolchain-drift to rebuild, or --explain-drift to list.
```

This is off by default for a different reason than flag drift: most C and C++ packages gain
nothing measurable from being rebuilt by a newer clang. Where it does pay off is libraries
that link libLLVM (mesa is the usual one), so rebuilding those by name is often better than a
blanket rebuild:

```bash
sysforge build mesa
```

How the fingerprint is taken is set by `[toolchain] drift_detect` in `toolchain.toml`.
`"fingerprint"` (the default) is fast. Reinstalling an identical compiler package can flag
everything once, and the next rebuild clears it. `"content_hash"` hashes libLLVM itself, which
is exact but reads a file of more than 100 MB on every check.

Packages installed straight from the repos have no recorded toolchain and never drift. Nothing
drifts until the toolchain stage has run at least once.

### Building one package with the other toolchain

Some packages build or run better with the other compiler. `build --toolchain` swaps the whole
toolchain for the packages you name: compilers, archiver, linker and the flags tied to them.

```bash
sysforge build foo --toolchain gcc                    # this build only
sysforge build foo --toolchain gcc --save-toolchain   # and keep it for later builds
sysforge build foo --toolchain llvm --reset-toolchain # back to the profile's choice
```

The package records the toolchain that actually built it, so `sysforge state list --json` gives
`"toolchain_variant": "gcc"` for it on an LLVM system. Whether `update` calls that drift depends on how the choice was made:

| How `foo` got gcc | Next `update` |
|---|---|
| `--toolchain gcc --save-toolchain`, a `[package_compiler_overrides]` row or a profile | No drift. A rebuild would use gcc again. |
| `--toolchain gcc` alone | Toolchain drift and flag drift (`CC: 'gcc' → 'clang'`). A rebuild returns it to the profile's toolchain. |
| `--reset-toolchain` after a saved choice | Both, for the same reason: the profile picks clang again. |

So use `--save-toolchain` for a choice you mean to keep. A one-off build is for trying the
other compiler, and `update --rebuild-on-drift` will undo it.

`--toolchain` covers only the packages you name. Dependencies built on the way keep their own
profile. A `--cc`/`--cxx` pair that is exactly gcc/g++ or clang/clang++ counts as
`--toolchain`; any other pair sets only the compilers and reaches dependencies too.

---

## Rebuilding on drift

| Flag | Rebuilds |
| --- | --- |
| `--rebuild-on-flag-drift` | flag-drifted packages |
| `--rebuild-on-toolchain-drift` | toolchain-drifted packages |
| `--rebuild-on-drift` | both |

Each flag also has a `--no-` form, which skips that rebuild for one run when `[update]` in
`sysforge.toml` turns it on. A kind's own flag beats `--rebuild-on-drift`/`--no-rebuild-on-drift`.

A drift rebuild runs at an unchanged version, so sysforge forces makepkg to build even though
a package with that version already sits in `PKGDEST`.

To make one of these your standing default, set it in the `[update]` table of `sysforge.toml`.
A flag on the command line still wins.

```toml
[update]
rebuild_on_drift = false
rebuild_on_toolchain_drift = false
rebuild_on_flag_drift = true
```

---

## Packages `update` reports but cannot rebuild

`update` checks flag drift for every source-built package in `build_state.toml`, including
packages outside this run:

- **stage-owned packages:** the kernel built by `sysforge run kernel` and the LLVM packages
  built by `sysforge run toolchain`. `update` never rebuilds these;
- **packages excluded by name**, when you ran `sysforge update <pkg> ...`.

These show up in the drift line and in `--explain-drift` like any other package. (The kernel
takes its optimization from Kconfig, not from `CFLAGS`, so a profile's compiler flags never
drift it.) Under a
rebuild flag they are listed as `not queued`, each with the command that would rebuild it:

```text
flag drift: 3 package(s) resolve to different flags than when built.
rebuilding (--rebuild-on-flag-drift): mesa, ffmpeg; not queued: linux-sysforge (`sysforge run kernel`)
```

---

## Quick reference

| I want to... | Run |
| --- | --- |
| see all drift, touching nothing | `sysforge update --explain-drift` |
| rebuild what my profile change affected | `sysforge update --rebuild-on-flag-drift` |
| rebuild after switching compilers | `sysforge update --rebuild-on-toolchain-drift` |
| rebuild one package | `sysforge build <pkg> --rebuild -si` |
| keep one package on the other compiler | `sysforge build <pkg> --toolchain gcc --save-toolchain` |
| rebuild a drifted kernel or LLVM package | the `sysforge run` command the drift line names |
| check for broken library links | `sysforge doctor pkg --all` |

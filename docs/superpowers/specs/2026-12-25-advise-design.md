# `sysforge advise`: what this machine doesn't need, and which extras are useful

Roadmap ID: `4.1.0-F7`. Status: awaiting approval.

## Intent

A cleanup report first, advice on useful extras second. Keith asked for it after finding
that nothing says which optional packages of a stack matter on a given machine. On his
workstation (one RTX 5070) 10 Vulkan driver packages for other hardware are installed,
165 MiB, and `pacman -Qdt` reports none of them, because they were installed explicitly.

## Goals

- Name installed packages that this machine's hardware rules out, with one command to remove them.
- List the optional packages that are installed, each with when it is useful.
- Suggest a few extras that are not installed and fit this machine.
- Cover graphics and desktop now, and let toolchain and kernel be added without a new command.

## Non-goals

- Removing anything. The report prints a pacman command and the user runs it.
- Toolchain and kernel advice (second step, its own roadmap item).
- Orphans (`doctor system --pacman` lists them) and a saved "keep" list.

## Anti-goals

- Calling a package unneeded when that is only a guess.
- Printing a removal command that pacman would refuse.
- A long list of every optional dependency (this workstation has about 3,400 of them).

## Approaches

| | For | Against |
|---|---|---|
| **A. `sysforge advise [STACK]` (picked by Keith)** | one place to look; a stack is added without a new command | one more top-level command |
| B. a subcommand per stack (`graphics extras`) | smallest first step | desktop and toolchain have no command group |
| C. a `doctor` section | no new command | doctor reports faults; advice would change its warning count and verdict |

## What the user sees

`sysforge advise` covers every stack; `advise graphics` and `advise desktop` cover one.

    GRAPHICS   GPU: nvidia
    Not needed on this machine
      vulkan-asahi       Apple GPUs (ARM only)
      vulkan-radeon      AMD GPUs; none found
      vulkan-virtio      only inside a virtual machine
      ...
      Frees 165 MiB:  sudo pacman -Rs vulkan-asahi vulkan-radeon vulkan-virtio ...
      Keep a driver if you move this disk between machines or attach an external GPU.
    Optional, installed
      vulkan-nouveau            open-source NVIDIA driver; unused while the nvidia driver is loaded
      vulkan-swrast             software Vulkan, a fallback when the GPU driver fails
      vulkan-validation-layers  for developing Vulkan programs
    Worth considering
      nothing for this machine

    DESKTOP   COSMIC (cosmic-session-git)
    Optional, installed
      cosmic-player-git   COSMIC media player
      weston              another desktop session; not the one you are using
    Worth considering
      orca                screen reader

Exit code 0 whatever it finds; 1 only when the package database cannot be read. `--json`
prints one document (kind `advise`) with the same groups. It needs no root and no network.

## Rules

**Three groups.** *Not needed*: hardware rules it out and pacman can remove it. *Optional,
installed*: works without it, with a reason. *Worth considering*: not installed, fits this
machine. Core packages are not listed; the header counts them.

**Graphics: not needed.** Decided per Vulkan driver manifest (the ICD file name), never per
package name, so `-git` builds classify the same.

| Driver manifest | Ruled out when |
|---|---|
| `asahi`, `broadcom`, `freedreno`, `panfrost`, `powervr_mesa` | the host is x86_64 |
| `radeon` / `intel`, `intel_hasvk` | no AMD / no Intel GPU found |
| `virtio`, `gfxstream_vk`, `dzn` | not running in a virtual machine (`systemd-detect-virt`) |
| `nouveau` | no NVIDIA GPU found; otherwise optional |
| `lvp` (software) | never; optional |
| anything unknown | never; not mentioned |

- A package is not needed only if all of its manifests are ruled out and it has no other
  graphics role. A mesa build that bundles every driver is therefore never listed.
- GPUs are read live with `lspci`, not from the recorded hardware profile, which goes stale
  when a card is swapped. If `lspci` fails, finds no GPU, or finds one of vendor `other`, the
  *not needed* group is replaced by a line saying why.

**The removal check.** "Required by" cannot be used as is: `steam` counts as requiring every
Vulkan driver, because each provides `vulkan-driver`. A candidate stays only if every package
that depends on it is still satisfied once the whole set is gone. Then `pacman -Rsp` (print
only, no root) runs over the set. Its output gives the size and any extra packages `-Rs` takes
along, which the report names. If pacman refuses, no command is printed and the report says why.

**Graphics: optional and suggested.** A small table in code, keyed by role or manifest where
one exists and by package name otherwise. First entries: software Vulkan, nouveau, Vulkan
layers, validation layers, `opencl-mesa`; suggested: `libva-nvidia-driver` (NVIDIA) and
`intel-media-driver` (Intel) for video decoding.

**Desktop.** The desktop is the installed session file whose `DesktopNames` matches
`XDG_CURRENT_DESKTOP`; without that variable (SSH), the only installed one; otherwise all of
them, saying so. Core is everything the session's package requires, directly or not. Extras are
the optional dependencies of that package, with the packager's own descriptions, matched
through `provides` so `cosmic-term-git` counts as `cosmic-terminal`. Installed members of the
desktop's repo group that are not core are extras too. Other installed sessions are listed as
optional. Nothing on the desktop is ever *not needed*: no hardware fact can prove it.

Known gap: add-ons with no metadata link (`cosmic-ext-tweaks-git`) are not listed.

## Structure

- `primitives/advise.py`: the shared report types, the removal check, one function per stack.
  Pure functions over package data passed in, as `graphics_packages()` does, so tests need no
  live system. `graphics_stack.py` stays the only definition of the graphics stack.
- `advise_cmd.py`: the verb and its output, in the "Inspect" help tier.
- Docs: `20-scope.md` gains the line between the two (doctor reports faults, `advise` reports
  choices); the verb's design page, `commands.md`, completions, man page, surface snapshot and
  release note follow the usual order.

## Tests

- Each manifest row with and without its hardware; hybrid GPUs; `lspci` failing; a virtual
  machine; a mesa that bundles all drivers.
- The `steam` case: with `nvidia-utils` staying the drivers go; with no other provider left,
  they are kept.
- pacman refusing the set prints no command.
- Desktop: matched by variable, by single session, several sessions, `-git` names.
- Package names in the advice table get a `NAMED` row in `tests/test_repo_layout.py`.
- An end-to-end scenario runs `advise` in the container, where no GPU is found.

## Calls made here, not by Keith

Read-only with no removal prompt; always exit 0; live `lspci` over the recorded profile; no
"keep" list; nouveau optional rather than not needed on NVIDIA; `advise` in the Inspect tier.

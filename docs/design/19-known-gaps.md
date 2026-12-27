## Known Gaps

Implemented behaviour that is incomplete or has known limitations. These are not deferred features — they are holes in currently active code. Planned and abandoned work is tracked in `/ROADMAP.md` and `docs/ROADMAP-ABANDONED.md`, not here; how the working parts behave is described in their own sections.

**Repairing a package takes it over.** By the rules in §Philosophy "Levels of use", a repair should leave a package with the tool that installed it. Two things break that. `sysforge build` and `update` install every rebuild as a SysForge build: it gets the resolved profile's flags, joins `sf-build` (so `IgnoreGroup = sf-build` hides it from another helper's upgrades) and is tracked from then on. And `update`, the command that rebuilds what the linkage hook flagged, covers every installed foreign package, so it also builds their ordinary updates; only `sysforge build --rebuild <pkg>` repairs one package alone.

**The repair command a check prints does not always repair.** The linkage hook and `doctor` name `sysforge build <pkg>`. When the package file from the earlier build is still there, `build` installs that file again and reports success; `sysforge build --rebuild <pkg>` compiles it. For a dropped symbol, `doctor pkg --suggest` names the library's package rather than the broken one.

**Level 2 code depends on level 3 code.** `doctor --apply` rebuilds by running `update`, which does not force the rebuild, so a package at its current version is left alone. The boot check in `doctor` loads the whole `pipeline.stages` package to read one kernel setting. The linkage hook (level 1) crosses no level, but loads AUR, git and prompt modules it never uses. No test enforces the level rules.

**The first-install notice asks for level 3 setup.** Until `run reconfigure` and `run hardware` have both completed, every command warns (at `-v`) that they should run "before other commands". Levels 1 and 2 need neither.

**`doctor` fails a healthy system that has no `[multilib]`.** `multilib_enabled` is an error on any machine with an NVIDIA, AMD or Intel GPU, so bare `doctor` and `graphics check` exit 1 for a user with no 32-bit software.

**Hook notes pile up when `update` is never run.** The kernel, toolchain, buildstate and artifacts hooks append to files that only `update` clears, so at levels 1 and 2 the files grow with every transaction. They hold timestamps and package names, so the growth is slow.

**A repo package installed with plain `pacman -S` is not source-tracked.** `sysforge update` walks every installed AUR package, every package sysforge source-built (`build_state.toml`) and every repo package with a behaviour-changing override (§`sysforge update` → Phase 1). A repo package sysforge never built and has no override for is outside that set, so it gets no drift detection and no source rebuild, unless you build it once (`sysforge build <pkg>`), add an override in `packages.toml`, or set `[build] repo_mode = "build_from_source"`, which pulls every installed repo package into the walk.

---

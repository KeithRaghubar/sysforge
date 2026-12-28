## Known Gaps

Implemented behaviour that is incomplete or has known limitations. These are not deferred features — they are holes in currently active code. Planned and abandoned work is tracked in `/ROADMAP.md` and `docs/ROADMAP-ABANDONED.md`, not here; how the working parts behave is described in their own sections.

**Repairing a package takes it over.** By the rules in §Philosophy "Levels of use", a repair should leave a package with the tool that installed it. Two things break that. `sysforge build` and `update` install every rebuild as a SysForge build: it gets the resolved profile's flags, joins `sf-build` (so `IgnoreGroup = sf-build` hides it from another helper's upgrades) and is tracked from then on. And `update`, the command that rebuilds what the linkage hook flagged, covers every installed foreign package, so it also builds their ordinary updates; only `sysforge build --rebuild <pkg>` repairs one package alone.

**Level 2 code depends on level 3 code.** `doctor --apply` rebuilds by running `update`, which does not force the rebuild, so a package at its current version is left alone.

**A repo package installed with plain `pacman -S` is not source-tracked.** `sysforge update` walks every installed AUR package, every package sysforge source-built (`build_state.toml`) and every repo package with a behaviour-changing override (§`sysforge update` → Phase 1). A repo package sysforge never built and has no override for is outside that set, so it gets no drift detection and no source rebuild, unless you build it once (`sysforge build <pkg>`), add an override in `packages.toml`, or set `[build] repo_mode = "build_from_source"`, which pulls every installed repo package into the walk.

---

## Philosophy

SysForge keeps an Arch system working through its updates, and builds packages the way the user wants them. The two are offered as levels, so a user can stop at the one they need (below).

The building side was motivated by source-based distros' compile-time control and performance tuning, without their fragility and maintenance overhead. The core insight is that source-based systems conflate several concerns that are better separated:

- **Hardware profiling** — what the machine has
- **Compiler flags** — how to build for it
- **Feature selection** — what to enable

SysForge separates these into distinct config layers and produces a standard mutable Arch system as output. It is not a distro. There is no ISO, no divergence from upstream Arch, no custom package ecosystem.

### Levels of use

| Level | The user | SysForge | Main parts |
|---|---|---|---|
| **1. Passive check** | installs it and updates as before, with `pacman` or another AUR helper | names each foreign or source-built package a transaction left without a library it needs | the linkage hook (§Primitives Layer), the desktop notification (§CLI Verb Framework → `repair`) |
| **2. Repair and diagnose** | runs a command when something is wrong | finds the cause, rebuilds what broke, goes back to the repo version | `doctor`, `graphics check`, `repair`, `build --rebuild`, `revert-to-stock`, `extras` |
| **3. Full suite** | lets SysForge manage builds | builds AUR and repo packages with chosen flags, tracks drift, upgrades the system and rebuilds in one run | `update`, `fetch`, profiles, PGO, `bench`, the sandbox, `run kernel`, `run toolchain`, the bootstrap |

`setup`, `config`, `state`, `log` and the other supporting commands belong to no level.

The user never picks a level: there is one package, and the level is which commands they run. `sysforge.install` prints on a first install that the check is on, and names the first command of the other two.

**A lower level never depends on a higher one:**

- Level 1 needs no command, setup or config. Of the five pacman hooks only the linkage hook belongs to it; the other four leave notes for `update`. The notification loads primitives only, and `[repair] notify` only tunes it. The linkage hook reads only pacman's local database and the packages' files. It never prompts, builds, or fails the transaction.
- Level 2 needs no level 3 choice. It works on the shipped defaults, on packages SysForge did not build, and before `setup` or `run reconfigure` has run. (`revert-to-stock` is the exception by nature: it undoes SysForge's own builds.)
- A level 1 or 2 feature may offer a higher level, but never moves the user there unasked.
- Levels 1 and 2 leave other tools' packages to those tools. A check reports a package whoever installed it.

A new feature names its level. One that needs something from a higher level belongs to that level, or needs a different design. `tests/test_use_levels.py` holds each command's level and fails when a level 2 command imports `update` or a pipeline stage, directly or through another module, or when the linkage hook loads a module that isn't on its list.

This document describes only **implemented** design. Planned features, candidate enhancements, and the rationale for purposely-excluded or abandoned ideas live in `/ROADMAP.md`. Roadmap items carry version-prefixed IDs (`<version>-<TYPE><n>`, counter reset only on a major/minor bump, not patch) that appear only in the roadmap and release notes — never here.

---


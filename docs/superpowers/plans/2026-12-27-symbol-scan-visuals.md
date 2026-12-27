# Symbol Scan Visuals Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Show `doctor` catching a symbol that vanished behind an unchanged version and soname.

**Architecture:** Two demo packages under `tools/demo/pkgs/` stage the libLLVM/mesa failure. A new
tape records it through the existing `make demo-gif`; a hand-written SVG explains it.

**Tech Stack:** vhs, podman, makepkg, C++, SVG.

**Spec:** `docs/superpowers/specs/2026-12-27-symbol-scan-visuals-design.md`

## Global Constraints

- Package names: `demo-render` (library), `demo-plugin` (plugin and the `demo-app` program).
- Library soname `libdemo-render.so.1`, version node `DEMO_1`, version `1.0-1` before and after.
- No sysforge vocabulary in the concept page outside "In sysforge".
- No em-dashes in commit messages. `make demo-gif` builds committed HEAD, so commit before recording.

## Review Focus

- The compiler inlines the `std::string` call, so nothing breaks: the tape waits for the error text.
- Lazy binding hides the failure at startup: `demo-app` is linked with makepkg's `-z now`.
- The scan's long line is unreadable at README width: check a frame at 900 px.
- `sysforge build` stops at a prompt: the tape waits for the shell prompt, and times out.
- The SVG is unreadable on GitHub's light theme: it draws its own dark panel, like `loop.svg`.

### Task 1: Demo packages and recording

**Files:**
- Create: `tools/demo/pkgs/demo-render/{PKGBUILD,render.cpp,render.map}`
- Create: `tools/demo/pkgs/demo-plugin/{PKGBUILD,plugin.cpp,app.cpp}`
- Create: `docs/assets/symbols.tape`, `docs/assets/symbols.gif`
- Modify: `tools/demo/prepare.sh` (copy `pkgs/` to the demo user's `~/demo-pkgs`)

**Interfaces:**
- Produces: `docs/assets/symbols.gif`; the symbol `std::string::_M_assign`, version `DEMO_1`.

- [ ] **Step 1: Write `demo-render`.** `render.map` is `DEMO_1 { global: *; };`. `render.cpp` defines
  `extern "C" int demo_render(const char *)` and, under `#ifdef EXPORT_STD`,
  `template class std::basic_string<char>;`. The PKGBUILD has `_std=1`, which adds `-DEXPORT_STD`;
  changing it to `0` is the rebuild that drops the symbols.
- [ ] **Step 2: Write `demo-plugin`.** `libdemo-plugin.so` exports `demo_draw(const std::string &)`,
  which copy-assigns the string (one `_M_assign` import) and calls `demo_render`. Link
  `-ldemo-render` explicitly, so it comes before libstdc++. `demo-app` calls `demo_draw` and prints
  `window opened`. `depends=('demo-render')`.
- [ ] **Step 3: Write `symbols.tape`** with `drift.tape`'s settings. Off camera: `makepkg -si` the
  library, `sysforge build` the plugin with `-si`, then set `_std=0`, rebuild and reinstall the library.
  On camera, in order: `pacman -Q demo-render   # rebuilt: same version, same soname`; `demo-app`,
  waiting for `symbol lookup error`; `sysforge doctor pkg demo-plugin --abi --shallow`, waiting for
  `undefined versioned symbol`; `sysforge build` on the plugin's directory with `-si`; `demo-app`, waiting for
  `window opened`; the same `doctor` command, clean.
- [ ] **Step 4: Check.** Run `make lint-sh`, then commit.
- [ ] **Step 5: Record.** Run `make demo-gif TAPE=docs/assets/symbols.tape`. Expected: exit 0, no
  wait timeout. Extract frames with ffmpeg and check that every command and the symbol are readable.
- [ ] **Step 6: Commit** the GIF.

### Task 2: Diagram, placement and wording

**Files:**
- Create: `docs/assets/symbols.svg`
- Modify: `README.md` ("Find what an update broke"), `docs/guides/drift.md:43-47`,
  `docs/concepts/shared-libraries-and-abi.md` ("In sysforge")
- Modify: `docs/release-notes/unreleased.md` (`## Changed`, after `4.2.0-DEV1`)

**Interfaces:**
- Consumes: `docs/assets/symbols.gif` and the names in Global Constraints.

- [ ] **Step 1: Draw `symbols.svg`** with `loop.svg`'s palette, fonts, `<title>` and `<desc>`. Two
  panels, "Before" and "After the library is rebuilt", each with the plugin's needs on the left and
  the library's exports on the right. Both exports boxes say `libdemo-render.so.1` and `1.0-1`. In
  the second, `std::string::_M_assign@DEMO_1` is a red gap. Below it: `pacman: nothing changed` and
  `sysforge doctor pkg: names the missing symbol`.
- [ ] **Step 2: Render it** with `rsvg-convert -w 900` and check for overlaps and clipping.
- [ ] **Step 3: Place both.** README: the GIF. Drift guide: a subsection "When a library drops a
  symbol", with the SVG and then the GIF. Concept page: the SVG. Each has alt text saying what it shows.
- [ ] **Step 4: Correct the drift guide.** The scan "also finds a library that is present but no
  longer has a symbol version one of the package's own libraries needs. Programs get the
  missing-library check only."
- [ ] **Step 5: Add the `4.2.0-DOC1` release note** with `**Before:**` and `**Now:**`.
- [ ] **Step 6: Verify.** Run `make check-standards`, `make check-design`, `make check-roadmap-table`
  and `make test ARGS="tests/test_concept_pages.py"`. Expected: all pass, and the `4.2.0-DOC1` gap
  warning is gone.
- [ ] **Step 7: Delete this plan and its spec, commit, push and open the PR.**

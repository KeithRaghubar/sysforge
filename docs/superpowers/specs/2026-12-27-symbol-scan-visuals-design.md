# Visuals for doctor's symbol scan (4.2.0-DOC1)

Approved by Keith 2026-12-27.

**Why:** finding a dropped symbol behind an unchanged version and soname is one of the best things
sysforge does, and nothing user-facing shows it.

**Goals**
- `docs/assets/symbols.gif`: real commands in the demo container. The library's version is
  unchanged, the program fails, `doctor pkg` names the symbol, a rebuild fixes it, `doctor` is clean.
- `docs/assets/symbols.svg`, in `loop.svg`'s style: what the plugin needs beside what the library
  exports, before and after, with the missing symbol in red.
- The drift guide stops claiming the scan covers programs: it covers a package's `.so` files and
  versioned symbols. Programs get the missing-library check only.

**Non-goals:** scanning executables (`4.2.0-F1`); pairs for the other scenarios, or the diagram
inside the recording (`4.2.0-DOC2`).

**Constraints:** the demo packages are plainly named as demos. The concept page keeps sysforge
vocabulary in its closing "In sysforge" section.

**Approaches**
- *Recording and diagram (picked):* one proves the tool catches it, the other shows why it happens.
- *One of them alone:* loses the proof or the reason.
- *Real mesa and LLVM:* more dramatic, far too slow to re-record.

**Left to the builder:** pauses, SVG layout, exact captions.

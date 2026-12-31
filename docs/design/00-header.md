# SysForge Design Document

SysForge keeps an Arch Linux system working through its updates, and builds packages the way the user wants them. It is used at three levels (§Philosophy "Levels of use"): a passive check that runs after every `pacman` transaction, commands that find and repair what broke, and a full suite that builds and updates AUR and repo packages with chosen compiler flags, up to the toolchain, the kernel and a fresh install from the ISO.

Pacman owns the package database. SysForge owns the build configuration above it, and the record of what it built. Most of this document describes the third level, because that is where most of the code is; the first two must work without it. Current release is **<!--version-->v4.3.0<!--/version-->**; per-release changes are recorded in `docs/release-notes/`.

---

## Table of Contents

<!--TOC-->

---


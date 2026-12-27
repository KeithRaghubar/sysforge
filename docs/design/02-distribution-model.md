## Distribution Model

SysForge ships as an AUR package. The PKGBUILD points at the GitHub repo as its source.

**On an installed system** (every level): install the package. Its pacman hooks are active from the next transaction, with nothing to run or configure. The commands work on the shipped defaults; `setup` and `run reconfigure` are for users who let SysForge manage their builds.

**From the ISO** (level 3):
1. Boot vanilla Arch ISO
2. Install SysForge from AUR
3. Run the bootstrap pipeline (§Pipeline Layer)

SysForge lives in the Arch ecosystem and produces a standard Arch system as output.

**Installed paths:**
- `/etc/sysforge/` — system defaults (owned by the package)
- `~/.config/sysforge/` — user overrides
- `/usr/bin/sysforge` — CLI entry point

---


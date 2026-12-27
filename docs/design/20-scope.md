## Scope & Non-Goals

SysForge's lane is **the health of the packages on the system, and building them
well**. It checks what an update broke, repairs it, and builds and maintains
packages with the user's flags, in the three levels §Philosophy describes. It is
not a general configuration-management, backup, or system-provisioning tool. This boundary is what keeps the project focused; it is stated here (rather
than rediscovered per feature) so proposed work can be measured against it.

**In scope.** Anything that affects the health of the installed packages, whoever
installed them, or what SysForge builds and installs:

- full-system upgrade / partial-upgrade avoidance (owned by the `update` verb);
- orphan and unused-package cleanup, package-cache reclaim (`paccache`);
- `.pacnew` / `.pacsave` handling (the analogue of the `.sfnew` config-merge verb);
- failed systemd units and boot/journal errors surfaced read-only;
- mirror and keyring freshness — both directly affect what gets built/installed.

Read-only health checks of the above belong on `doctor` axes. `doctor` reports
faults and `extras` reports choices: a package the machine could do without is
advice, and must not count as a warning. Anything that
mutates the system stays behind an explicit verb with the same sentinel/gate
discipline the rest of SysForge uses.

**Out of scope.** Concerns that belong to general system administration rather
than to its packages:

- backups, snapshot-as-policy, and disk-space *strategy* (the user's own
  btrfs/snapshot/backup tooling — the only adjacency is an optional pre-build
  snapshot);
- user-data hygiene;
- the broader general-recommendations territory — networking, user management,
  locale/input configuration, and **runtime** security hardening (`sysctl.d`,
  the kernel command line, `kptr_restrict`/`unprivileged_bpf_disabled`-style
  sysctls), which is system policy. The **compile-time** half is in scope,
  because the kernel stage already decides the kernel config: `kernel.toml
  hardening` (`3.4.0-F3`) merges a curated `CONFIG_*` set, opt-in and DKMS-safe.

**Distribution support tiers.** SysForge assumes `pacman`/`makepkg` and nothing
narrower. Three tiers, mirroring the tested-hardware tier language:

| Tier | Distro | What is validated |
|------|--------|-------------------|
| primary | **Arch Linux** | everything, including the VM-only concerns: bootstrap/install, kernel staging, graphics/DKMS probes, restart detection |
| validated derivative | **CachyOS** | each minor, via the container tier: packaging invariants, dependency resolution, the `makepkg.conf` merge, version compare and already-built fingerprints (Standards row 23). The VM-only concerns above are **not** validated here |
| expected | **other Arch derivatives** | unvalidated, but expected to work: Standards row 23 forbids the repo-name, toolchain-default, and distro-identity assumptions that would break them |

Non-Arch-derived distributions are out of scope. So is distro-conditional
*behaviour*: row 23 forbids assumptions, it does not introduce per-distro code
paths. A genuine behavioural divergence is a new roadmap item, not a branch.

**North star.** When deciding what SysForge should help *set up, monitor, and
debug*, the Arch wiki's
[System maintenance](https://wiki.archlinux.org/title/System_maintenance) and
[General recommendations](https://wiki.archlinux.org/title/General_recommendations)
pages are the reference (with [Security](https://wiki.archlinux.org/title/Security)
for the compile-time kernel hardening half only, `3.4.0-F3`) for which maintenance topics are worth covering — filtered
through the in/out-of-scope boundary above. New maintenance work should trace back
to a concrete topic on those pages rather than diverging from them.

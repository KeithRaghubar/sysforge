#!/usr/bin/env bash
# reset-sysforge.sh -- as root in the test VM: remove an installed sysforge, its
# config and its state, so the end-to-end scenarios start from a system without
# one. Run there by e2e.sh, before it installs the package built from HEAD:
# `makepkg -si --noconfirm` answers no to replacing the other flavor, and an
# older version's leftovers are not the fresh install the scenarios expect.
#
# Destructive: only for the VM, booted with `make vm-snapshot`.
set -euo pipefail

# Exact names from the full list: `pacman -Q sysforge` also matches sysforge-git,
# which provides it.
mapfile -t installed < <(pacman -Qq | grep -xE 'sysforge(-git)?' || true)
if [[ ${#installed[@]} -gt 0 ]]; then
    echo "==> Removing the VM's ${installed[*]}"
    pacman -Rn --noconfirm "${installed[@]}"
fi
rm -rf /etc/sysforge /var/lib/sysforge /var/cache/sysforge

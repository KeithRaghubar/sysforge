#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 Keith Raghubar
# SPDX-License-Identifier: MIT
#
# dev_install.sh — install sysforge from this git checkout for a quick trial,
# WITHOUT going through the AUR. Mirrors the PKGBUILD package() layout as
# symlinks into the real system paths (sudo), plus an editable venv entry point.
# Fully reversible: `uninstall` removes only symlinks that point back into this
# checkout, never a real packaged file.
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

# Single source of truth: checkout-relative source | absolute system target.
# Must match tools/check_shipped.py's packaged set (enforced by check-shipped).
MAPPING=(
  "man/sysforge.1|/usr/share/man/man1/sysforge.1"
  "completions/sysforge.bash|/usr/share/bash-completion/completions/sysforge"
  "completions/_sysforge|/usr/share/zsh/site-functions/_sysforge"
  "etc/sysforge/sysforge.toml|/etc/sysforge/sysforge.toml"
  "etc/sysforge/profiles.toml|/etc/sysforge/profiles.toml"
  "etc/sysforge/packages.toml|/etc/sysforge/packages.toml"
  "etc/sysforge/kernel.toml|/etc/sysforge/kernel.toml"
  "etc/sysforge/toolchain.toml|/etc/sysforge/toolchain.toml"
  "etc/pacman.d/hooks/sysforge-kernel.hook|/usr/share/libalpm/hooks/sysforge-kernel.hook"
  "etc/pacman.d/hooks/sysforge-toolchain.hook|/usr/share/libalpm/hooks/sysforge-toolchain.hook"
  "etc/pacman.d/hooks/sysforge-buildstate.hook|/usr/share/libalpm/hooks/sysforge-buildstate.hook"
  "etc/pacman.d/hooks/sysforge-artifacts.hook|/usr/share/libalpm/hooks/sysforge-artifacts.hook"
  "etc/pacman.d/hooks/sysforge-linkage.hook|/usr/share/libalpm/hooks/sysforge-linkage.hook"
  "tools/pacman-hook-helper.sh|/usr/lib/sysforge/pacman-hook-helper.sh"
  "etc/systemd/user/sysforge-notify.path|/usr/lib/systemd/user/sysforge-notify.path"
  "etc/systemd/user/sysforge-notify.service|/usr/lib/systemd/user/sysforge-notify.service"
  "etc/systemd/user/sysforge-notify-login.service|/usr/lib/systemd/user/sysforge-notify-login.service"
  "etc/systemd/user/sysforge-prepare.service|/usr/lib/systemd/user/sysforge-prepare.service"
  "tools/notify-helper.sh|/usr/lib/sysforge/notify-helper.sh"
)

# The units the PKGBUILD enables for every user, with the same symlinks.
WANTS_DIR=/usr/lib/systemd/user/default.target.wants
ENABLED_UNITS=(sysforge-notify.path sysforge-notify-login.service)

# classify_existing SRC TGT: what to do with a real (non-symlink) file at TGT.
# Prints one word: `owned` (a package owns it: never touched), `same` (no
# owner, identical to the checkout file), `generated` (no owner, one of the
# hooks or the helper `sysforge setup` copies into place; regenerable, never
# hand-edited) or `edited` (no owner and different: a config with local edits,
# left alone). Only `same` and `generated` are replaced by the symlink, so a
# stale setup copy no longer blocks a dev install (4.1.0-DEV1).
classify_existing() {
  local src="$1" tgt="$2"
  if pacman -Qqo "$tgt" >/dev/null 2>&1; then
    echo owned
  elif cmp -s "$src" "$tgt"; then
    echo same
  elif [[ $tgt == /usr/share/libalpm/hooks/sysforge-*.hook || $tgt == /usr/lib/sysforge/* ]]; then
    echo generated
  else
    echo edited
  fi
}

link_one() {
  local src="$REPO/$1" tgt="$2"
  if [[ -e "$tgt" && ! -L "$tgt" ]]; then
    case "$(classify_existing "$src" "$tgt")" in
      owned)
        echo "! skip $tgt — owned by $(pacman -Qqo "$tgt" 2>/dev/null); not clobbering"
        return 0 ;;
      edited)
        echo "! skip $tgt — not package-owned but differs from the checkout (local edits?); not clobbering"
        return 0 ;;
      same) echo "~ replace $tgt — unowned copy identical to the checkout" ;;
      generated) echo "~ replace $tgt — unowned copy \`sysforge setup\` wrote (stale)" ;;
    esac
  fi
  # Only (re)link an absent target or one that is already OUR symlink (points
  # into this checkout). A symlink resolving elsewhere — a foreign or broken
  # link — is left alone rather than silently overwritten.
  if [[ -L "$tgt" && "$(readlink -f "$tgt")" != "$REPO/"* ]]; then
    echo "! skip $tgt — foreign symlink, not clobbering"
    return 0
  fi
  echo "+ symlink $tgt -> $src"
  sudo install -d "$(dirname "$tgt")"
  sudo ln -sfn "$src" "$tgt"
}

unlink_one() {
  local tgt="$2"
  if [[ -L "$tgt" && "$(readlink -f "$tgt")" == "$REPO/"* ]]; then
    echo "- remove $tgt"
    sudo rm -f "$tgt"
  fi
}

# The sysusers.d/tmpfiles.d configs are generated inline in the PKGBUILD (no
# checkout file to symlink), so a dev-install must reproduce their effect here:
# create the sysforge group + the root:sysforge 2775 runtime dirs. Without this
# the libalpm hooks (root) create /var/lib/sysforge as root:root before anything
# provisions the group, and the unprivileged fast-path heal in fs_provision.py
# has no group to heal to (2.2.0-B6). Kept in lockstep with the PKGBUILD block.
provision_runtime_dirs() {
  echo "-- provision sysforge group + runtime dirs (sysusers.d/tmpfiles.d analogue) --"
  if ! getent group sysforge >/dev/null; then
    echo "+ groupadd -r sysforge"
    sudo groupadd -r sysforge
  fi
  local user="${SUDO_USER:-$USER}"
  if [[ -n "$user" && "$user" != "root" ]] && ! grep -qx sysforge < <(id -nG "$user" | tr ' ' '\n'); then
    echo "+ usermod -aG sysforge $user (takes effect next login)"
    sudo usermod -aG sysforge "$user"
  fi
  local d
  for d in /var/lib/sysforge /var/lib/sysforge/sentinels \
           /var/cache/sysforge /var/cache/sysforge/llvm-pgo; do
    echo "+ install -d -m 2775 -g sysforge $d"
    sudo install -d -m 2775 -g sysforge "$d"
    sudo chgrp sysforge "$d"; sudo chmod 2775 "$d"  # heal a pre-existing root:root dir
  done
}

do_install() {
  echo "== dev-install from $REPO =="
  echo "-- editable venv entry point (uv pip install -e .) --"
  uv pip install -e "$REPO"
  for pair in "${MAPPING[@]}"; do link_one "${pair%%|*}" "${pair##*|}"; done
  local unit
  for unit in "${ENABLED_UNITS[@]}"; do
    [[ -e "$WANTS_DIR/$unit" ]] && continue
    echo "+ enable $unit for every user (from the next login)"
    sudo install -d "$WANTS_DIR"
    sudo ln -sfn "../$unit" "$WANTS_DIR/$unit"
  done
  provision_runtime_dirs
  echo "== done =="
}

do_uninstall() {
  echo "== dev-uninstall from $REPO =="
  local unit
  for unit in "${ENABLED_UNITS[@]}"; do unlink_one - "$WANTS_DIR/$unit"; done
  for pair in "${MAPPING[@]}"; do unlink_one "${pair%%|*}" "${pair##*|}"; done
  echo "-- uv pip uninstall sysforge --"
  uv pip uninstall sysforge || true
  echo "== done =="
}

case "${1:-}" in
  install) do_install ;;
  uninstall) do_uninstall ;;
  print-targets)  # used by check_shipped parity test
    for pair in "${MAPPING[@]}"; do echo "${pair##*|}"; done ;;
  classify)  # classify SRC TGT: link_one's decision for an existing file (tests)
    classify_existing "$2" "$3" ;;
  *) echo "usage: $0 {install|uninstall|print-targets}" >&2; exit 2 ;;
esac

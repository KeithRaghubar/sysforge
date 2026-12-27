#!/usr/bin/env bash
# Run the end-to-end scenarios (tools/e2e/) inside the running VM (3.5.0-DEV29).
# The VM has what a container lacks: a booted systemd, which the build sandbox's
# systemd-nspawn needs. Driven by `make vm-e2e`.
#
# Copies this checkout into the VM and runs `tools/e2e/run.sh --here` there as
# root. That removes the VM's own sysforge with its config and state
# (reset-sysforge.sh), provisions a `demo` user and installs sysforge built from
# HEAD, so boot with `make vm-snapshot`, whose writes are discarded.
#
# Usage: e2e.sh [SCENARIO...]     default: the ones that need the VM
#
# VM_SSH_KEY names a private key to log in with, for a VM set up with its own.
set -euo pipefail

repo=$(cd "$(dirname "$0")/../.." && pwd)
VM_DIR=${SYSFORGE_VM_DIR:-$HOME/.local/share/sysforge-vm}
VM_PORT=10022

scenarios=("$@")
if [[ ${#scenarios[@]} -eq 0 ]]; then
    mapfile -t files < <(grep -l '^# needs: systemd' "$repo"/tools/e2e/scenarios/*.sh)
    scenarios=("${files[@]##*/}")
fi

if ! timeout 3 bash -c "</dev/tcp/localhost/$VM_PORT" 2>/dev/null; then
    echo "ERROR: VM SSH port $VM_PORT not reachable. Is the VM running? Try: make vm-snapshot" >&2
    exit 1
fi
# A reinstalled VM has new host keys (see install-pkg.sh).
ssh-keygen -R "[localhost]:$VM_PORT" -f "$VM_DIR/known_hosts" 2>/dev/null || true

# One connection for the copy and the run, so a VM that asks for a password asks
# once.
control=$(mktemp -d)
ssh_opts=(-p "$VM_PORT"
    -o "UserKnownHostsFile=$VM_DIR/known_hosts" -o StrictHostKeyChecking=accept-new
    -o ControlMaster=auto -o "ControlPath=$control/ssh" -o ControlPersist=yes)
[[ -n ${VM_SSH_KEY:-} ]] && ssh_opts+=(-i "$VM_SSH_KEY" -o IdentitiesOnly=yes)
trap 'ssh "${ssh_opts[@]}" -O exit root@localhost 2>/dev/null || true; rm -rf "$control"' EXIT

echo "==> Copying the checkout to the VM"
cd "$repo"
{ printf '.git\0'; git ls-files -z --cached --others --exclude-standard --deduplicate; } |
    tar --null --ignore-failed-read -cf - -T - |
    ssh "${ssh_opts[@]}" root@localhost \
        'rm -rf /root/sysforge && mkdir -p /root/sysforge && tar -C /root/sysforge --no-same-owner -xf - &&
         { command -v git >/dev/null || pacman -Syu --noconfirm --needed git; }'

echo "==> Running in the VM: ${scenarios[*]}"
ssh -t "${ssh_opts[@]}" root@localhost \
    "bash /root/sysforge/tools/vm/reset-sysforge.sh &&
     bash /root/sysforge/tools/e2e/run.sh --here $(printf '%q ' "${scenarios[@]}")"

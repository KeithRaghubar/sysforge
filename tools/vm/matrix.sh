#!/usr/bin/env bash
# matrix.sh — boot the VM once per CPU model and disk bus, and check in each that
# the hardware stage records what the VM was given and that the smoke checks
# pass (4.0.1-DEV5). Driven by `make vm-matrix`.
#
# Every boot is ephemeral (boot.sh --snapshot). A changed identity proves
# detection and the kernel option it picks, not that a kernel built for it runs
# well. The installed VM's initramfs must have the bus's driver: README.md,
# "Other CPUs and disks".
#
# Usage: matrix.sh [CELL...]    default: all; a CELL is a name from the table
# Env: VM_SSH_KEY  a private key for the VM (make vm-key); without one, every cell
#                  asks for root's password several times
set -euo pipefail

here=$(cd "$(dirname "$0")" && pwd)
VM_DIR=${SYSFORGE_VM_DIR:-$HOME/.local/share/sysforge-vm}
VM_PORT=10022

# name | VM_CPU_MODEL | bus | expected vendor (host: this machine's), family,
# model | root disk | a [kconfig] option it must pick, or -
CELLS=(
    "zen2-nvme|EPYC-Rome|nvme|AuthenticAMD|23|49|nvme0n1|CONFIG_BLK_DEV_NVME"
    "zen4-sata|host,family=25,model=97|sata|host|25|97|sda|CONFIG_MZEN4"
    "intel-emmc|Skylake-Client|emmc|GenuineIntel|6|94|mmcblk0|-"
)

host_vendor=$(awk -F': *' '/^vendor_id/ { print $2; exit }' /proc/cpuinfo)
ssh_opts=(-p "$VM_PORT" -o "UserKnownHostsFile=$VM_DIR/known_hosts"
    -o StrictHostKeyChecking=accept-new -o ConnectTimeout=30)
[[ -n ${VM_SSH_KEY:-} ]] && ssh_opts+=(-i "$VM_SSH_KEY" -o IdentitiesOnly=yes)

# The forwarded port accepts before the guest listens, so wait for sshd's banner.
wait_for_ssh() {
    local deadline=$((SECONDS + $1)) banner
    while (( SECONDS < deadline )); do
        banner=$(timeout 5 bash -c "exec 3<>/dev/tcp/localhost/$VM_PORT && head -c4 <&3" 2>/dev/null || true)
        [[ $banner == SSH- ]] && return 0
        sleep 1
    done
    return 1
}

# check_profile VENDOR FAMILY MODEL DISK KCONFIG < "DISK\nhardware_profile.toml"
check_profile() {
    python3 -c '
import sys, tomllib
vendor, family, model, disk, option = sys.argv[1:]
root, _, text = sys.stdin.read().partition("\n")
profile = tomllib.loads(text)
hw, kconfig = profile["hardware"], profile.get("kconfig", {})
want = {"cpu_vendor": vendor, "cpu_family": int(family), "cpu_model": int(model),
        "nvme": disk.startswith("nvme")}
bad = [f"{k} = {hw.get(k)!r}, expected {v!r}" for k, v in want.items() if hw.get(k) != v]
if root != disk:
    bad.append(f"the root disk is {root!r}, expected {disk!r}")
if option != "-" and kconfig.get(option) != "y":
    bad.append(f"{option} is not set to y")
for line in bad:
    print(f"  FAIL  {line}")
if not bad:
    print(f"  ok    {vendor} family {family} model {model}, root on {disk}")
sys.exit(bool(bad))
' "$@"
}

# The step a cell is in, for the summary. A file, since a cell is a subshell.
step_file=$(mktemp)
trap 'rm -f "$step_file"' EXIT
step() { echo "$1" >"$step_file"; }

run_cell() {
    local cpu=$1 bus=$2 vendor=$3 family=$4 model=$5 disk=$6 option=$7 out limit=120
    [[ $vendor == host ]] && vendor=$host_vendor
    [[ $vendor == "$host_vendor" ]] || limit=900   # emulated
    if [[ $option == CONFIG_MZEN* && $vendor != AuthenticAMD ]]; then option=-; fi
    step "starting the VM"
    VM_CPU_MODEL=$cpu VM_DISK_BUS=$bus "$here/boot.sh" --snapshot || return 1
    trap 'make -s -C "$here/../.." vm-stop' EXIT
    step "waiting for SSH"
    if ! wait_for_ssh "$limit"; then
        echo "  FAIL  no SSH after ${limit}s. If the disk was not found (make vm-console), the VM's" >&2
        echo "        initramfs lacks the $bus driver: tools/vm/README.md, \"Other CPUs and disks\"." >&2
        return 1
    fi
    ssh-keygen -R "[localhost]:$VM_PORT" -f "$VM_DIR/known_hosts" >/dev/null 2>&1 || true
    step "logging in and installing the package"
    "$here/install-pkg.sh" stable --pkg-dir="$VM_DIR/build" || return 1
    step "sysforge run hardware"
    out=$(ssh "${ssh_opts[@]}" root@localhost '
        sysforge run hardware >&2 &&
        lsblk -nsro NAME,TYPE "$(findmnt -nvo SOURCE /)" | awk "\$2 == \"disk\" { print \$1; exit }" &&
        cat "${SYSFORGE_STATE_DIR:-/var/lib/sysforge}/hardware_profile.toml"') || return 1
    step "checking hardware_profile.toml"
    check_profile "$vendor" "$family" "$model" "$disk" "$option" <<<"$out" || return 1
    step "the smoke checks"
    "$here/../smoke.sh"
}

wanted=("$@")
summary=() failed=0
if [[ -z ${VM_SSH_KEY:-} ]]; then
    echo "No SSH key for the VM: each cell asks for root's password several times, and a prompt"
    echo "left for two minutes fails it. 'make vm-key' creates one."
fi
for cell in "${CELLS[@]}"; do
    IFS='|' read -r name cpu bus vendor family model disk option <<<"$cell"
    [[ ${#wanted[@]} -eq 0 || " ${wanted[*]} " == *" $name "* ]] || continue
    printf '\n==> %s: %s on %s\n' "$name" "$cpu" "$bus"
    # A subshell, so its EXIT trap stops this cell's VM whatever happened.
    if (set +e; run_cell "$cpu" "$bus" "$vendor" "$family" "$model" "$disk" "$option"); then
        summary+=("PASS  $name")
    else
        summary+=("FAIL  $name, at: $(<"$step_file")"); failed=1
    fi
done
if [[ ${#summary[@]} -eq 0 ]]; then
    echo "no such cell: ${wanted[*]} (known: $(printf '%s\n' "${CELLS[@]%%|*}" | paste -sd' '))" >&2
    exit 2
fi
echo
printf '%s\n' "${summary[@]}"
exit "$failed"

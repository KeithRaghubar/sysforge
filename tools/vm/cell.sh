# shellcheck shell=bash disable=SC2034  # the arrays are read by boot.sh
# cell.sh — the CPU model and disk bus the VM boots with (4.0.1-DEV5), sourced
# by boot.sh. Each function fills an array for QEMU, or prints why the choice
# cannot boot and returns 1, so QEMU never fails on it with an opaque error.
#
#   vm_cpu_args MODEL        -> CPU_ARGS, and CPU_NOTE when there is one
#   vm_disk_args BUS IMAGE   -> DISK_ARGS
#   vm_key_args KEY          -> KEY_ARGS, for a guest that accepts KEY as root

VM_CPUINFO=${VM_CPUINFO:-/proc/cpuinfo}

# _model_vendor NAME: the vendor of a QEMU CPU model, from QEMU's own list. An
# alias (EPYC-Rome) has no description, so its -v1 is read instead.
_model_vendor() {
    qemu-system-x86_64 -cpu help 2>/dev/null | awk -v name="$1" '
        $1 == name || $1 == name "-v1" {
            if (/ AMD /)   { print "AuthenticAMD"; exit }
            if (/ Intel /) { print "GenuineIntel"; exit }
        }'
}

# _kvm_problems MODEL: what stops this host from running MODEL under KVM; nothing
# when it can. `enforce` makes QEMU refuse a model it would otherwise trim.
_kvm_problems() {
    local out
    out=$(echo quit | qemu-system-x86_64 -accel kvm -cpu "$1,enforce" -nodefaults \
        -display none -S -monitor stdio 2>&1) && return 0
    grep '^qemu-system-x86_64:' <<<"$out" | sed 's/^qemu-system-x86_64: \(warning: \)\?/  /'
}

# A model is one of three kinds:
#   host[,family=N,model=N]  the host's features, under its own or another identity
#   a model of the host's vendor   KVM, if the host has every feature it needs
#   a model of another vendor      TCG: KVM would report the host's vendor instead
vm_cpu_args() {
    local model=$1 name=${1%%,*} vendor host_vendor problems
    CPU_ARGS=() CPU_NOTE=""
    if [[ $model == host ]]; then
        CPU_ARGS=(-accel kvm -cpu host)
        return 0
    fi
    if [[ $name != host ]]; then
        vendor=$(_model_vendor "$name")
        if [[ -z $vendor ]]; then
            echo "VM_CPU_MODEL: '$name' is not an AMD or Intel model QEMU knows." >&2
            echo "List them with: qemu-system-x86_64 -cpu help" >&2
            return 1
        fi
        host_vendor=$(awk -F': *' '/^vendor_id/ { print $2; exit }' "$VM_CPUINFO")
        if [[ $vendor != "$host_vendor" ]]; then
            CPU_ARGS=(-accel "tcg,thread=multi" -cpu "$model")
            CPU_NOTE="$name is a $vendor model and this host is $host_vendor, so it runs without KVM: very slow, enough for detection and the smoke checks."
            return 0
        fi
    fi
    problems=$(_kvm_problems "$model")
    if [[ -n $problems ]]; then
        echo "VM_CPU_MODEL: this host cannot run '$model':" >&2
        printf '%s\n' "$problems" >&2
        echo "Turn a missing feature off in the model (VM_CPU_MODEL=$model,FEATURE=off), or pick an older model." >&2
        return 1
    fi
    CPU_ARGS=(-accel kvm -cpu "$model")
}

vm_disk_args() {
    local bus=$1 image=$2
    DISK_ARGS=(-drive "file=$image,if=none,id=disk0,format=qcow2,discard=unmap")
    case $bus in
        # One -drive, as every snapshot saved before VM_DISK_BUS existed.
        virtio) DISK_ARGS=(-drive "file=$image,if=virtio,format=qcow2,discard=unmap") ;;
        nvme)   DISK_ARGS+=(-device "nvme,drive=disk0,serial=sysforge") ;;
        sata)   DISK_ARGS+=(-device "ich9-ahci,id=ahci" -device "ide-hd,drive=disk0,bus=ahci.0") ;;
        emmc)   DISK_ARGS+=(-device sdhci-pci -device "emmc,drive=disk0") ;;
        *)      echo "VM_DISK_BUS: '$bus' is not one of virtio, nvme, sata, emmc." >&2
                return 1 ;;
    esac
}

# systemd reads the credential from the firmware tables and its tmpfiles.d
# writes root's authorized_keys at boot, unless the VM already has that file.
vm_key_args() {
    local public
    KEY_ARGS=()
    [[ -n $1 ]] || return 0
    if [[ ! -r $1.pub ]]; then
        echo "VM_SSH_KEY: no public key at $1.pub, so the VM is not given one." >&2
        return 0
    fi
    public=$(base64 -w0 <"$1.pub")
    KEY_ARGS=(-smbios "type=11,value=io.systemd.credential.binary:ssh.authorized_keys.root=$public")
}

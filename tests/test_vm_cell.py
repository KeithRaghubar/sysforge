# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""tools/vm/cell.sh and boot.sh's snapshot check (4.0.1-DEV5), with QEMU
stubbed: which accelerator a CPU model gets, and what is refused. That each
combination really boots is `make vm-matrix`."""
import base64
import os
import subprocess
from pathlib import Path

import pytest

VM = Path(__file__).parent.parent / "tools" / "vm"

QEMU = """#!/bin/sh
case "$*" in
    "-cpu help") printf '%s\\n' \
        '  EPYC-Rome             (alias configured by machine type)' \
        '  EPYC-Rome-v1          AMD EPYC-Rome Processor' \
        '  EPYC-Genoa-v1         AMD EPYC-Genoa Processor' \
        '  Skylake-Client-v1     Intel Core Processor (Skylake)' ;;
    *EPYC-Genoa,enforce*)
        echo "qemu-system-x86_64: warning: host doesn't support requested feature: avx512f" >&2
        echo "qemu-system-x86_64: Host doesn't support requested features" >&2
        exit 1 ;;
esac
"""


@pytest.fixture
def cell(tmp_path):
    qemu = tmp_path / "qemu-system-x86_64"
    qemu.write_text(QEMU)
    qemu.chmod(0o755)
    cpuinfo = tmp_path / "cpuinfo"

    def run(call, host="AuthenticAMD"):
        cpuinfo.write_text(f"processor\t: 0\nvendor_id\t: {host}\n")
        return subprocess.run(
            ["bash", "-euc", f'. "{VM}/cell.sh"; {call}; '
             'echo "${CPU_ARGS[*]-}${DISK_ARGS[*]-}|${CPU_NOTE-}"'],
            env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}",
                 "VM_CPUINFO": str(cpuinfo)},
            capture_output=True, text=True, check=False)
    return run


@pytest.mark.parametrize(("model", "host", "args"), [
    ("host", "AuthenticAMD", "-accel kvm -cpu host|"),
    ("host,family=25,model=97", "AuthenticAMD", "-accel kvm -cpu host,family=25,model=97|"),
    ("EPYC-Rome", "AuthenticAMD", "-accel kvm -cpu EPYC-Rome|"),
    ("Skylake-Client", "GenuineIntel", "-accel kvm -cpu Skylake-Client|"),
])
def test_a_model_the_host_can_run_uses_kvm(cell, model, host, args):
    assert cell(f"vm_cpu_args {model}", host).stdout.strip() == args


@pytest.mark.parametrize(("model", "host"), [
    ("Skylake-Client", "AuthenticAMD"), ("EPYC-Rome", "GenuineIntel")])
def test_another_vendors_model_is_emulated(cell, model, host):
    """KVM would report the host's vendor, so detection would see nothing new."""
    out = cell(f"vm_cpu_args {model}", host).stdout
    assert out.startswith(f"-accel tcg,thread=multi -cpu {model}|")
    assert "without KVM" in out


@pytest.mark.parametrize(("call", "why"), [
    ("vm_cpu_args EPYC-Genoa", "requested feature: avx512f"),
    ("vm_cpu_args Pentium-9", "not an AMD or Intel model QEMU knows"),
    ("vm_disk_args floppy disk.qcow2", "not one of virtio, nvme, sata, emmc"),
])
def test_what_cannot_boot_is_refused_with_the_reason(cell, call, why):
    proc = cell(call)
    assert proc.returncode == 1 and why in proc.stderr


@pytest.mark.parametrize(("bus", "device"), [
    ("virtio", "if=virtio"), ("nvme", "-device nvme,drive=disk0"),
    ("sata", "-device ide-hd,drive=disk0"), ("emmc", "-device emmc,drive=disk0")])
def test_each_bus_attaches_the_disk(cell, bus, device):
    out = cell(f"vm_disk_args {bus} disk.qcow2").stdout
    assert "file=disk.qcow2" in out and device in out


@pytest.mark.parametrize(("saved", "env", "refused"), [
    (None, {}, False),
    (None, {"VM_CPU_MODEL": "EPYC-Rome"}, True),
    ("EPYC-Rome nvme", {"VM_CPU_MODEL": "EPYC-Rome", "VM_DISK_BUS": "nvme"}, False),
    ("EPYC-Rome nvme", {}, True),
])
def test_a_snapshot_restores_only_on_the_hardware_it_was_saved_with(
        tmp_path, saved, env, refused):
    if saved:
        (tmp_path / "snapshot-clean.cell").write_text(saved + "\n")
    base = {k: v for k, v in os.environ.items() if not k.startswith("VM_")}
    proc = subprocess.run(
        ["bash", str(VM / "boot.sh"), "--loadvm", "clean"],
        env={**base, "SYSFORGE_VM_DIR": str(tmp_path), **env},
        capture_output=True, text=True, check=False)
    # No disk image in tmp_path, so a snapshot that is accepted stops there.
    assert proc.returncode == 1
    assert ("restores only with the same ones" in proc.stderr) is refused
    assert ("Disk image not found" in proc.stdout) is not refused


def test_the_key_reaches_the_guest_as_a_credential(cell, tmp_path):
    (tmp_path / "key.pub").write_text("ssh-ed25519 AAAA sysforge-vm\n")
    out = cell(f'vm_key_args "{tmp_path}/key"; echo "${{KEY_ARGS[*]}}"').stdout
    name, _, value = out.splitlines()[0].rpartition("root=")
    assert name.endswith("io.systemd.credential.binary:ssh.authorized_keys.")
    assert base64.b64decode(value) == b"ssh-ed25519 AAAA sysforge-vm\n"


@pytest.mark.parametrize(("key", "said"), [("", False), ("/nonexistent/key", True)])
def test_without_a_public_key_the_vm_boots_as_before(cell, key, said):
    proc = cell(f'vm_key_args "{key}"; echo "${{#KEY_ARGS[@]}}"')
    assert proc.returncode == 0 and proc.stdout.startswith("0\n")
    assert ("no public key" in proc.stderr) is said


def test_vm_key_never_replaces_a_key(tmp_path):
    """ssh-keygen is stubbed: CI has no openssh."""
    stub = tmp_path / "bin" / "ssh-keygen"
    stub.parent.mkdir()
    stub.write_text('#!/bin/sh\nwhile [ "$1" != -f ]; do shift; done\necho made >>"$2"\n')
    stub.chmod(0o755)
    env = {**os.environ, "PATH": f"{stub.parent}:{os.environ['PATH']}"}
    for _ in range(2):
        subprocess.run(["make", "-s", "vm-key", f"VM_DIR={tmp_path}/vm"],
                       cwd=VM.parent.parent, env=env, check=True, capture_output=True)
    assert (tmp_path / "vm" / "key").read_text() == "made\n"

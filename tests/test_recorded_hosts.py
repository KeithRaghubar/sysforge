"""What hardware detection makes of each recorded machine (4.0.1-DEV4).

The expected values record today's behaviour on hardware nobody here owns: a
change to one is a change for that machine. Add a host with
``tools/add_host.py``, then its row here.
"""
import subprocess
from dataclasses import dataclass, field

import pytest

from sysforge import doctor
from sysforge.pipeline.stages import hardware
from sysforge.primitives import device_probe, hardware_probe, kernel_fdo
from tests.recorded_hosts import HOSTS, pci_devices, plain_lspci, write_sysfs
from tools.add_host import main as add_host


@dataclass
class Cpu:
    kconfig: set[str]           # the options set to y
    branch_sampling: bool


@dataclass
class Pci:
    gpus: list[str]
    llvm: list[str]
    gallium: list[str]          # before the software drivers every host gets
    nvme: bool
    # Devices the audit reports on that machine: {address: module}.
    unsupported: dict[str, str] = field(default_factory=dict)


EXPECTED: dict[str, tuple[Cpu | None, Pci | None]] = {
    "reference-ryzen-5800x3d": (
        # Client Zen 3 has no branch stack although its server siblings do.
        Cpu({"CONFIG_X86_AMD_PSTATE", "CONFIG_MZEN3"}, branch_sampling=False),
        Pci(["nvidia"], ["X86", "NVPTX", "AMDGPU"], ["nouveau"], nvme=True)),
    "framework-13-ryzen-7840u": (
        Cpu({"CONFIG_X86_AMD_PSTATE", "CONFIG_MZEN4"}, branch_sampling=True),
        Pci(["amd"], ["X86", "AMDGPU"], ["radeonsi"], nvme=True,
            unsupported={"0000:c2:00.1": "amdxdna"})),
    "ryzen-9-9950x": (
        Cpu({"CONFIG_X86_AMD_PSTATE", "CONFIG_MZEN5"}, branch_sampling=True), None),
    "thinkpad-t14-ryzen-4750u": (
        # Zen 2: no CPU option, so the kernel keeps CONFIG_GENERIC_CPU.
        Cpu(set(), branch_sampling=False),
        Pci(["amd"], ["X86", "AMDGPU"], ["radeonsi"], nvme=True,
            unsupported={"0000:02:00.3": "ipmi_si"})),
    "core-ultra-9-285": (
        # Intel has no CPU mapping either.
        Cpu(set(), branch_sampling=True), None),
    "intel-alder-lake-laptop": (
        None, Pci(["intel"], ["X86", "AMDGPU"], ["iris", "crocus"], nvme=True)),
    "asus-px13-hybrid-gpu": (
        None, Pci(["nvidia", "amd"], ["X86", "NVPTX", "AMDGPU"], ["nouveau", "radeonsi"],
                  nvme=True, unsupported={"0000:c6:00.1": "amdxdna"})),
    "neoverse-v2": (Cpu(set(), branch_sampling=False), None),
    "huawei-taishan-server": (
        None, Pci(["other"], ["AArch64", "AMDGPU"], [], nvme=False)),
}

WITH_CPU = [n for n, (cpu, _) in EXPECTED.items() if cpu]
WITH_PCI = [n for n, (_, pci) in EXPECTED.items() if pci]


def _read(name: str, what: str) -> str:
    return (HOSTS / name / what).read_text()


def test_every_recorded_host_is_checked():
    """A host added without a row, or a row without its capture, checks nothing."""
    recorded = {d.name: ((d / "cpuinfo").exists(), (d / "lspci").exists())
                for d in HOSTS.iterdir() if d.is_dir()}
    assert recorded == {n: (cpu is not None, pci is not None)
                        for n, (cpu, pci) in EXPECTED.items()}


@pytest.mark.parametrize("name", WITH_CPU)
def test_cpu(name):
    cpu = EXPECTED[name][0]
    assert cpu is not None
    text = _read(name, "cpuinfo")
    entries = hardware._cpu_kconfig(hardware._parse_cpuinfo(text))
    assert entries == dict.fromkeys(cpu.kconfig, "y")
    assert kernel_fdo.detect_branch_sampling(text).supported is cpu.branch_sampling


@pytest.mark.parametrize("name", WITH_PCI)
def test_gpu_and_storage(name):
    pci = EXPECTED[name][1]
    assert pci is not None
    text = plain_lspci(_read(name, "lspci"))
    gpus = hardware_probe.parse_gpu_vendors(text)
    assert gpus == pci.gpus
    assert hardware_probe.derive_llvm_targets(_read(name, "uname").strip(), gpus) == pci.llvm
    software = hardware_probe.derive_mesa_drivers([])["gallium"]
    assert hardware_probe.derive_mesa_drivers(gpus)["gallium"] == pci.gallium + software
    assert hardware._has_nvme(text) is pci.nvme


@pytest.mark.parametrize("name", WITH_PCI)
def test_doctor_reads_the_same_vendors(name, monkeypatch):
    """Its fallback without a hardware profile; a vendor with no packages is left out."""
    monkeypatch.setattr(doctor.run, "probe", lambda cmd, **_: subprocess.CompletedProcess(
        cmd, 0, _read(name, "lspci"), ""))
    pci = EXPECTED[name][1]
    assert pci is not None
    assert doctor._detect_gpu_vendors_via_lspci() == [g for g in pci.gpus if g != "other"]


@pytest.fixture
def audited(tmp_path, monkeypatch):
    """Enumerate a recorded host's devices from a sysfs rebuilt from its capture."""
    def run(name):
        devices = pci_devices(_read(name, "lspci"))
        monkeypatch.setattr(device_probe, "_SYS_BUS", write_sysfs(tmp_path, devices))
        monkeypatch.setattr(device_probe, "find_reference_modules_dir", lambda: HOSTS)
        monkeypatch.setattr(device_probe, "_pci_descriptions", dict)
        return devices, device_probe.enumerate_devices(buses=("pci",))
    return run


@pytest.mark.parametrize("name", WITH_PCI)
def test_device_audit(name, audited):
    pci = EXPECTED[name][1]
    assert pci is not None
    captured, found = audited(name)
    assert len(found) == len(captured)
    findings = device_probe.check_unsupported_devices(devices=found)
    modules = {d.address: d.expected_modules for d in found}
    assert {a: modules[a][0] for a in pci.unsupported} == pci.unsupported
    assert len(findings) == len(pci.unsupported)
    for address in pci.unsupported:
        assert any(address in f.message for f in findings)


@pytest.mark.parametrize("name", [n for n in WITH_PCI if _read(n, "uname") == "x86_64\n"
                                  and "Kernel modules: " in _read(n, "lspci")])
def test_expected_modules_agree_with_that_hosts_own_kernel(name, audited):
    """``Kernel modules:`` is the answer modprobe gave on the real machine, from its
    own kernel's table. x86_64 only: the stock table here is that architecture's."""
    captured, found = audited(name)
    ours = {d.address: set(d.expected_modules) for d in found}
    offered = {d.address: set(d.modules) for d in captured if d.modules}
    assert [a for a, mods in offered.items() if not mods & ours[a]] == []


def test_add_host_keeps_only_what_detection_reads(tmp_path, monkeypatch):
    """A capture names its machine: serial numbers must not reach the repository."""
    monkeypatch.setattr("tools.add_host.HOSTS", tmp_path / "hosts")
    (tmp_path / "pci").write_text(
        "00:01.0 Ethernet controller [0200]: Acme NIC [8086:10d3] (rev 01)\n"
        "\tSubsystem: Acme Device [8086:0001]\n"
        "\tCapabilities: [140 v1] Device Serial Number 00-11-22-ff-ff-33-44-55\n"
        "\tKernel driver in use: e1000e\n")
    (tmp_path / "cpu").write_text("processor\t: 0\nmodel\t: 1\n\nprocessor\t: 1\nmodel\t: 1\n")
    ref = tmp_path / "7.0-arch1-1"
    ref.mkdir()
    (ref / "modules.alias").write_text(
        "alias pci:v00008086d000010D3sv*sd*bc*sc*i* e1000e\n"
        "alias pci:v00001234d*sv*sd*bc*sc*i* absent\n")
    (ref / "modules.builtin.modinfo").write_bytes(b"")
    assert add_host(["box", "--uname", "x86_64", "--source", "test", "--modules", str(ref),
                     "--lspci", str(tmp_path / "pci"), "--cpuinfo", str(tmp_path / "cpu")]) == 0
    host = tmp_path / "hosts" / "box"
    assert "Serial" not in (host / "lspci").read_text()
    assert (host / "cpuinfo").read_text() == "processor\t: 0\nmodel\t: 1\n"
    [dev] = pci_devices((host / "lspci").read_text())
    assert (dev.modalias, dev.driver) == (
        "pci:v00008086d000010D3sv00008086sd00000001bc02sc00i00", "e1000e")
    assert [ln for ln in (tmp_path / "hosts" / "modules.alias").read_text().splitlines()
            if not ln.startswith("#")] == ["alias pci:v00008086d000010D3sv*sd*bc*sc*i* e1000e"]

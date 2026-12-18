"""Recorded hosts: real machines' captures, replayed for hardware detection (4.0.1-DEV4).

``tests/data/hosts/<name>/`` holds what one machine printed, trimmed by
``tools/add_host.py`` and never edited by hand:

- ``cpuinfo``: the first processor block of ``/proc/cpuinfo``.
- ``lspci``: the header, ``Subsystem``, ``Kernel driver`` and ``Kernel modules``
  lines of ``lspci -vvnn``.
- ``uname``: ``uname -m``.
- ``source``: where the capture came from.

A host whose source published only one of ``lspci`` and ``cpuinfo`` has only that
one; two machines are never combined into one host.

``lspci -nn`` names the vendor, device, subsystem, class and bound driver of every
device, which is all a PCI modalias and its sysfs entry hold, so
:func:`write_sysfs` rebuilds the tree from it instead of storing one.
"""
import re
from dataclasses import dataclass, field
from pathlib import Path

HOSTS = Path(__file__).parent / "data" / "hosts"

_HEADER = re.compile(
    r"^(?P<addr>(?:[0-9a-f]{4}:)?[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]) .*? \[(?P<cls>[0-9a-f]{4})\]: "
    r".*\[(?P<ven>[0-9a-f]{4}):(?P<dev>[0-9a-f]{4})\](?P<rest>.*)$")
_IDS = re.compile(r"\[([0-9a-f]{4}):([0-9a-f]{4})\]$")
_PROG_IF = re.compile(r"\(prog-if ([0-9a-f]{2})")
_BRACKETED_ID = re.compile(r" \[[0-9a-f]{4}(?::[0-9a-f]{4})?\]")


@dataclass
class PciDevice:
    address: str                     # as sysfs names it, domain included
    modalias: str
    class_id: str
    driver: str | None = None
    modules: list[str] = field(default_factory=list)  # what that host's kmod offered


def pci_devices(lspci_text: str) -> list[PciDevice]:
    """The devices in an ``lspci -vvnn`` capture."""
    out: list[PciDevice] = []
    ids: dict = {}

    def alias() -> str:
        return ("pci:v0000{ven}d0000{dev}sv0000{sv}sd0000{sd}".format(
            **{k: v.upper() for k, v in ids.items() if k != "cls"})
            + "bc{}sc{}i{}".format(*(ids["cls"][i:i + 2].upper() for i in (0, 2, 4))))

    for line in lspci_text.splitlines():
        if m := _HEADER.match(line):
            pi = _PROG_IF.search(m["rest"])
            ids = {"ven": m["ven"], "dev": m["dev"], "sv": "0000", "sd": "0000",
                   "cls": m["cls"] + (pi[1] if pi else "00")}
            addr = m["addr"] if m["addr"].count(":") == 2 else "0000:" + m["addr"]
            out.append(PciDevice(addr, alias(), "0x" + ids["cls"]))
            continue
        key, _, value = line.strip().partition(": ")
        if key == "Subsystem" and (s := _IDS.search(value)):
            ids["sv"], ids["sd"] = s[1], s[2]
            out[-1].modalias = alias()
        elif key == "Kernel driver in use":
            out[-1].driver = value
        elif key == "Kernel modules":
            out[-1].modules = [m.replace("-", "_") for m in value.split(", ")]
    return out


def plain_lspci(lspci_text: str) -> str:
    """What bare ``lspci`` prints on that host: one line a device, no numeric IDs."""
    return "\n".join(_BRACKETED_ID.sub("", ln) for ln in lspci_text.splitlines()
                     if _HEADER.match(ln)) + "\n"


def write_sysfs(root: Path, devices: list[PciDevice]) -> Path:
    """A ``/sys/bus`` holding *devices*; returns *root*."""
    for dev in devices:
        d = root / "pci" / "devices" / dev.address
        d.mkdir(parents=True)
        (d / "modalias").write_text(dev.modalias + "\n")
        (d / "class").write_text(dev.class_id + "\n")
        if dev.driver:
            drv = root / "pci" / "drivers" / dev.driver
            drv.mkdir(parents=True, exist_ok=True)
            (d / "driver").symlink_to(drv)
    return root

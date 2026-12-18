#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT
"""Add a recorded host to tests/data/hosts/, or refresh the shared alias table.

A recorded host stands in for hardware nobody here owns (§Tested hardware
scope). Run it on what the machine printed:

    uname -m; lspci -vvnn > lspci.txt; cat /proc/cpuinfo > cpuinfo.txt
    uv run --no-sync python tools/add_host.py NAME --uname x86_64 \\
        --lspci lspci.txt --cpuinfo cpuinfo.txt --source "issue #12"

Either capture may be left out when there is none: never pair two machines'.
It keeps only the lines detection reads, which also drops serial numbers, then
rewrites ``modules.alias``: the lines of a stock kernel's table (``--modules``,
default the newest installed one) that match a recorded device. With no NAME it
only does that. Add the host's expected results to ``tests/test_recorded_hosts.py``.
"""
from __future__ import annotations

import argparse
import fnmatch
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sysforge.primitives import device_probe  # noqa: E402
from tests.recorded_hosts import HOSTS, pci_devices  # noqa: E402

_KEPT_LSPCI = re.compile(
    r"^(?:[0-9a-f]{4}:)?[0-9a-f]{2}:[0-9a-f]{2}\.[0-7] |"
    r"^\s+(?:Subsystem|Kernel driver in use|Kernel modules): ")


def trim_lspci(text: str) -> str:
    """The lines of ``lspci -vvnn`` that describe a device's identity and driver."""
    return "\n".join(ln.rstrip() for ln in text.splitlines() if _KEPT_LSPCI.match(ln)) + "\n"


def trim_cpuinfo(text: str) -> str:
    """The first processor block: every CPU repeats the fields detection reads."""
    return text.strip().replace("\r\n", "\n").split("\n\n", 1)[0] + "\n"


def alias_lines(ref_dir: Path, modaliases: set[str]) -> list[str]:
    """``alias <pattern> <module>`` for each entry of *ref_dir* matching a device.

    Built-in drivers' entries come out in the same form, so one file serves.
    """
    records: list[tuple[str, str]] = []
    for line in (ref_dir / "modules.alias").read_text().splitlines():
        if line.startswith("alias pci:"):
            _, pattern, module = line.split()
            records.append((pattern, module))
    for record in (ref_dir / "modules.builtin.modinfo").read_bytes().split(b"\0"):
        module, sep, pattern = record.decode("utf-8", "replace").partition(".alias=")
        if sep and pattern.startswith("pci:"):
            records.append((pattern, module))
    return [f"alias {p} {m}" for p, m in records
            if any(map(re.compile(fnmatch.translate(p)).match, modaliases))]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("name", nargs="?")
    ap.add_argument("--uname")
    ap.add_argument("--lspci", type=Path)
    ap.add_argument("--cpuinfo", type=Path)
    ap.add_argument("--source", help="where the capture came from")
    ap.add_argument("--modules", type=Path, help="a stock kernel's /lib/modules/<version>")
    args = ap.parse_args(argv)
    if args.name:
        if not (args.uname and args.source and (args.lspci or args.cpuinfo)):
            ap.error("NAME needs --uname, --source and at least one of --lspci and --cpuinfo")
        host = HOSTS / args.name
        host.mkdir(parents=True, exist_ok=True)
        if args.lspci:
            (host / "lspci").write_text(trim_lspci(args.lspci.read_text()))
        if args.cpuinfo:
            (host / "cpuinfo").write_text(trim_cpuinfo(args.cpuinfo.read_text()))
        (host / "uname").write_text(args.uname + "\n")
        (host / "source").write_text(args.source + "\n")
    ref = args.modules or device_probe.find_reference_modules_dir()
    if ref is None:
        ap.error("no stock kernel installed; name one with --modules")
    aliases = {d.modalias for h in sorted(HOSTS.glob("*/lspci"))
               for d in pci_devices(h.read_text())}
    lines = alias_lines(ref, aliases)
    (HOSTS / "modules.alias").write_text(
        f"# The entries of {ref.name}'s modules.alias and modules.builtin.modinfo that match\n"
        "# a recorded host's device. Written by tools/add_host.py.\n" + "\n".join(lines) + "\n")
    print(f"{len(lines)} alias lines from {ref.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

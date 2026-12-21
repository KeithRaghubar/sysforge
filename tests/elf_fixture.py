# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""Build minimal real ELF files for tests that read dynamic sections.

``write_elf(path, needed=[...], runpath=...)`` writes a little-endian ELF64
(or ELF32 with ``elf32=True``) carrying only a ``.dynstr`` and a ``.dynamic``
section: enough for ``abi_check.read_elf_dynamic`` and ``readelf -d`` to see
its NEEDED and RUNPATH entries, with no compiler needed (4.1.0-B5).
"""

from __future__ import annotations

import struct
from pathlib import Path

_DT_NEEDED, _DT_RUNPATH = 1, 29
_SHT_STRTAB, _SHT_DYNAMIC = 3, 6


def write_elf(path: Path, *, needed: tuple[str, ...] | list[str] = (), runpath: str | None = None,
              elf32: bool = False, executable: bool = True) -> Path:
    """Write the ELF file and return *path*."""
    strtab = b"\0"
    offsets: list[int] = []
    for name in needed:
        offsets.append(len(strtab))
        strtab += name.encode() + b"\0"
    rp_off = None
    if runpath is not None:
        rp_off = len(strtab)
        strtab += runpath.encode() + b"\0"

    ent = "<iI" if elf32 else "<qQ"
    dyn = b"".join(struct.pack(ent, _DT_NEEDED, o) for o in offsets)
    if rp_off is not None:
        dyn += struct.pack(ent, _DT_RUNPATH, rp_off)
    dyn += struct.pack(ent, 0, 0)

    ehsize = 52 if elf32 else 64
    strtab_off = ehsize
    dyn_off = strtab_off + len(strtab)
    shoff = dyn_off + len(dyn)
    sh_fmt = "<IIIIIIIIII" if elf32 else "<IIQQQQIIQQ"
    shentsize = struct.calcsize(sh_fmt)
    sections = [
        struct.pack(sh_fmt, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0),
        struct.pack(sh_fmt, 0, _SHT_STRTAB, 0, 0, strtab_off, len(strtab), 0, 0, 1, 0),
        struct.pack(sh_fmt, 0, _SHT_DYNAMIC, 0, 0, dyn_off, len(dyn), 1, 0, 8,
                    struct.calcsize(ent)),
    ]

    ident = b"\x7fELF" + bytes([1 if elf32 else 2, 1, 1]) + b"\0" * 9
    if elf32:
        header = ident + struct.pack("<HHIIIIIHHHHHH", 3, 3, 1, 0, 0, shoff, 0,
                                     ehsize, 0, 0, shentsize, len(sections), 0)
    else:
        header = ident + struct.pack("<HHIQQQIHHHHHH", 3, 62, 1, 0, 0, shoff, 0,
                                     ehsize, 0, 0, shentsize, len(sections), 0)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(header + strtab + dyn + b"".join(sections))
    path.chmod(0o755 if executable else 0o644)
    return path

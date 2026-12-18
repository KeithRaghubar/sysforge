"""Copy libbolt_rt_instr.a, turning its calls through the GOT into direct ones.

The repo's runtime is built by GCC with -fno-plt, and llvm-bolt's linker rejects
the relocations that leaves (R_X86_64_GOTPCRELX), as sysforge's
``bolt.runtime_linkable`` check says; a runtime built in an llvm tree by clang has
none. This makes the rewrite a linker makes when it relaxes them. Every
instruction keeps its length, so the archive is edited in place.

Usage: relax_runtime.py IN OUT
"""
import struct
import sys
from pathlib import Path

PC32, PLT32, GOTPCRELX, REX_GOTPCRELX = 2, 4, 41, 42
SHT_RELA = 4


def relax_object(data: bytearray, base: int) -> None:
    """Relax every GOTPCRELX relocation of the ELF64 object at *base*."""
    shoff = struct.unpack_from("<Q", data, base + 0x28)[0]
    shentsize, shnum = struct.unpack_from("<HH", data, base + 0x3A)
    sections = [struct.unpack_from("<IIQQQQIIQQ", data, base + shoff + i * shentsize)
                for i in range(shnum)]
    for _name, kind, _flags, _addr, offset, size, _link, info, _align, entsize in sections:
        if kind != SHT_RELA:
            continue
        code = base + sections[info][4]
        for rela in range(base + offset, base + offset + size, entsize):
            where, sym_type = struct.unpack_from("<QQ", data, rela)
            if sym_type & 0xFFFFFFFF not in (GOTPCRELX, REX_GOTPCRELX):
                continue
            at = code + where
            op = bytes(data[at - 2:at])
            if op == b"\xff\x15":      # call *f@GOTPCREL(%rip) -> addr32 call f
                data[at - 2:at], new = b"\x67\xe8", PLT32
            elif op[0] == 0x8B:        # mov f@GOTPCREL(%rip), %reg -> lea f(%rip), %reg
                data[at - 2], new = 0x8D, PC32
            else:
                sys.exit(f"relax_runtime: no relaxation for {op.hex()}")
            struct.pack_into("<Q", data, rela + 8, (sym_type & ~0xFFFFFFFF) | new)


def main() -> None:
    data = bytearray(Path(sys.argv[1]).read_bytes())
    pos = 8  # past "!<arch>\n"
    while pos < len(data):
        size = int(data[pos + 48:pos + 58])
        if data[pos + 60:pos + 64] == b"\x7fELF":
            relax_object(data, pos + 60)
        pos += 60 + size + size % 2
    Path(sys.argv[2]).write_bytes(data)


if __name__ == "__main__":
    main()

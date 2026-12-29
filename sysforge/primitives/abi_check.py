# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""
abi_check.py — ABI compatibility checker

For each shared library (.so.*), cross-references undefined versioned symbol
references against the exported versioned symbols of its NEEDED runtime
libraries as currently installed on the system.

This catches ABI breakage — e.g. a library built against a newer libfoo that
exports sym@@FOO_2.0, but the system still has libfoo exporting only
sym@@FOO_1.0.

Resolution is symbol-version precise to avoid false positives:
  - Exports are captured at BOTH the default (sym@@VER) and non-default
    (sym@VER) version forms — the glibc back-compat pattern; the linker
    resolves an undefined sym@VER against either.
  - Each undefined sym@VER is bound to the specific NEEDED soname that provides
    VER via the .gnu.version_r (Verneed) section, so host/loader-provided
    versions are not mis-attributed to a NEEDED lib.
  - When the bound lib defines VER but not the symbol, and the symbol is an
    optional LLVM target-init entry point (reduced-target libLLVM), it is
    demoted as benign rather than reported. A genuine symbol-within-version
    break (e.g. _ZNSt*@LLVM_*) is still flagged.

Public API:
    check_so_files(so_paths, *, benign_sink=None, cache=None) -> list[str]
        Pure .so-level core. Takes any list of on-disk shared libraries and
        returns warning strings. Used by the build path (via check_package_abi)
        and by doctor.py on installed .so files. ``benign_sink``, if given,
        accumulates demoted optional-symbol cases for a caller summary line.

    check_package_abi(pkg_path: Path) -> list[str]
        Archive wrapper. Extracts .so.* members from a built .pkg.tar.zst
        and calls check_so_files on the extracted files.

    find_abi_issues / package_abi_findings -> list[AbiFinding]
        Structured forms of the two above; each finding carries the NEEDED
        libs it binds to.

    find_missing_needed(paths, *, ldconfig_map=None, installed_names=None)
        -> list[AbiFinding]
        Any ELF file, executable or library: each NEEDED soname the loader
        cannot find (4.1.0-B5). Read by doctor and the linkage hook
        (primitives/linkage.py). read_elf_dynamic / is_elf are its
        subprocess-free ELF reader.

    source_built_skew_findings(pkg_paths, source_built) -> list[AbiFinding]
        The blocking pre-install gate: findings against libraries owned by a
        source-built package (3.2.0-B20).
"""

from __future__ import annotations

import os
import re
import stat
import struct
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from sysforge import log
from sysforge.primitives import run
_log = log.get_logger("ABI")


# ---------------------------------------------------------------------------
# Regex helpers
# ---------------------------------------------------------------------------

# readelf -d NEEDED line: " 0x... (NEEDED)  Shared library: [libfoo.so.1]"
_RE_NEEDED = re.compile(r"\(NEEDED\)\s+Shared library:\s+\[([^\]]+)\]")

# `readelf --version-info` Verneed (.gnu.version_r) lines. Each entry opens with
# a "File: <soname>" line naming the NEEDED library the version requirement was
# bound to at link time, followed by one or more "Name: <version>" lines:
#
#   000000: Version: 1  File: libLLVM.so.22.1  Cnt: 1
#   0x0010:   Name: LLVM_22.1  Flags: none  Version: 12
#
# Parsing this lets us bind an undefined "sym@VER" to the *specific* NEEDED
# soname that provides VER, instead of checking against the union of every
# NEEDED lib's exports (which over-reports when a version is host/loader
# provided and under-attributes which lib is at fault).
_RE_VERNEED_FILE = re.compile(r"\bFile:\s+(\S+)")
_RE_VERNEED_NAME = re.compile(r"\bName:\s+(\S+)")

# LLVM optional target-init entry points. A libLLVM built with a reduced
# LLVM_TARGETS_TO_BUILD (e.g. a hand-built or older lib32-llvm restricted to
# X86/NVPTX — sysforge itself no longer reduces lib32's target set; see the
# toolchain stage's _maybe_patch_llvm_targets lib32 exemption) leaves
# target-registration symbols for un-built backends —
# LLVMInitialize<Target>{Target,TargetInfo,TargetMC,AsmParser,AsmPrinter,
# Disassembler} — simply absent. Mesa's gallium drivers reference all of
# them, but each is lazily bound and only dereferenced when that GPU target is
# the active driver, so the absence is benign on hardware that never selects it.
# When such a symbol is missing but its version node IS present in the bound
# libLLVM, it is demoted to an info-level note rather than flagged as drift.
# This is deliberately narrow: a genuine ABI break (e.g. a C++ stdlib symbol
# _ZNSt*@LLVM_* bound to the wrong version namespace) does not match this
# pattern and stays a hard finding.
_RE_LLVM_TARGET_INIT = re.compile(
    r"^LLVMInitialize.+?"
    r"(?:TargetInfo|TargetMC|Target|AsmParser|AsmPrinter|Disassembler)$"
)

# ldconfig -p line: "  libfoo.so.1 (libc6,x86-64) => /usr/lib/libfoo.so.1"
# Also capture the tag so we can distinguish 32-bit (libc6) from 64-bit
# (libc6,x86-64) variants — they share a soname but export differently-mangled
# symbols, so a 32-bit .so must only resolve NEEDED references against 32-bit
# libs.
_RE_LDCONFIG = re.compile(r"^\s+(\S+)\s+\(([^)]+)\)\s+=>\s+(\S+)$", re.MULTILINE)


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

# `bsdtar -tv` line: mode string, then link count/owner/group/size/date fields,
# then the member name (and " -> target" / " link to target" for links).
_RE_TV_LINE = re.compile(r"^([-dlhcbps])[rwxsStT-]{9}\S*\s+(?:\S+\s+){7}(.+)$")


# Basename ends in `.so` or `.so.N[.M…]` — anchored, so `foo.so.txt.gz` is not one.
_RE_SO_NAME = re.compile(r"\.so(?:\.\d+)*$")


def _is_shared_object_name(name: str) -> bool:
    return bool(_RE_SO_NAME.search(name.rsplit("/", 1)[-1]))


def _list_sos_in_pkg(pkg_path: Path) -> list[str]:
    """Return archive member paths for shared libraries in the package.

    Both ``libfoo.so.N[.M]`` and unversioned ``*.so`` regular files count: mesa
    ships ``libgallium-<ver>.so`` and its DRI/VA drivers with no soname suffix,
    and a ``.so.``-only filter never scanned the one library that broke
    (3.2.0-B20). Symlinks and hardlinks are skipped — a dev ``libfoo.so ->
    libfoo.so.1`` link, or a hardlinked driver alias, is the same ELF as a
    member already listed.
    """
    result = run.probe(["bsdtar", "-t", "-v", "-f", str(pkg_path)], stdin=subprocess.DEVNULL)
    if result.returncode != 0:
        _log.warn(f"bsdtar list failed for {pkg_path.name}: {result.stderr.strip()}")
        return []
    entries = []
    for raw in result.stdout.splitlines():
        m = _RE_TV_LINE.match(raw)
        if m:
            if m.group(1) != "-":
                continue  # directory, symlink, hardlink, device
            name = m.group(2)
            if " link to " in name:
                continue  # hardlink rendered with a regular-file mode
        else:
            # Non-verbose listing (older bsdtar output / test doubles): names only.
            name = raw
        name = name.rstrip("/")
        if _is_shared_object_name(name):
            entries.append(name)
    return entries


def _extract_sos(pkg_path: Path, members: list[str], dest: Path) -> list[Path]:
    """Extract the given archive members to dest, return their extracted paths."""
    if not members:
        return []
    # bsdtar's -C chdir's into dest and fails ("could not chdir to '<dest>'") if
    # it does not exist. check_package_abi passes an existing TemporaryDirectory,
    # but scan_abi_hazards passes a per-package subdir (tmp/pkg.name) to avoid
    # same-named .so collisions across packages — create it here so the audit
    # actually extracts (otherwise Gate 2 sees zero shared objects and passes
    # vacuously). exist_ok keeps the existing-dir caller working.
    dest.mkdir(parents=True, exist_ok=True)
    result = run.probe(
        ["bsdtar", "-x", "-f", str(pkg_path), "-C", str(dest)] + members,
        stdin=subprocess.DEVNULL,
    )
    if result.returncode != 0:
        _log.warn(f"bsdtar extract failed: {result.stderr.strip()}")
    extracted = []
    for member in members:
        p = dest / member
        if p.exists() and p.is_file():
            extracted.append(p)
    return extracted


def _parse_nm_undefined(nm_output: str) -> set[tuple[str, str]]:
    """Parse `nm -D` output for strong undefined versioned references.

    An undefined symbol prints with an empty address column, so its line splits
    into exactly two tokens: ``<type> <name>``. We keep only strong undefined
    references (``U``) — weak undefined (``w``/``v``) are optional by design and
    resolve to 0 when absent, so they are never a linkage hazard. The name must
    carry a single-``@`` version requirement (``sym@VER``); ``@@`` is the
    defined-default form and never appears on an undefined line.
    """
    out: set[tuple[str, str]] = set()
    for line in nm_output.splitlines():
        toks = line.split()
        if len(toks) != 2:
            continue
        typ, name = toks
        if typ != "U":
            continue
        if "@" not in name or "@@" in name:
            continue
        sym, _, ver = name.partition("@")
        if sym and ver:
            out.add((sym, ver))
    return out


def _undefined_versioned(so_path: Path) -> set[tuple[str, str]]:
    """Return set of (symbol, version) pairs that are undefined with a version requirement."""
    result = run.probe(["nm", "-D", str(so_path)], stdin=subprocess.DEVNULL)
    if result.returncode != 0:
        return set()
    return _parse_nm_undefined(result.stdout)


def needed_sonames(so_path: Path) -> list[str]:
    """Return NEEDED sonames from the dynamic section of so_path."""
    result = run.probe(["readelf", "-d", str(so_path)], stdin=subprocess.DEVNULL)
    if result.returncode != 0:
        return []
    return _RE_NEEDED.findall(result.stdout)


_RE_RUNPATH = re.compile(r"\(RUNPATH\)\s+Library runpath: \[([^\]]*)\]")
_RE_RPATH = re.compile(r"\(RPATH\)\s+Library rpath: \[([^\]]*)\]")


def _dynamic_deps(so_path: Path) -> tuple[list[str], list[str]]:
    """(NEEDED sonames, search dirs) from one ``readelf -d`` of so_path.

    The dirs are DT_RUNPATH, else DT_RPATH (the loader ignores RPATH when
    RUNPATH is set), with ``$ORIGIN`` expanded to so_path's directory: the
    loader searches them before the ldconfig cache (4.1.0-B4). systemd keeps
    ``libsystemd-shared-*.so`` in ``/usr/lib/systemd``, reachable only this way.
    """
    dyn = read_elf_dynamic(Path(so_path))
    if dyn is not None:
        return list(dyn.needed), list(dyn.search_dirs)
    result = run.probe(["readelf", "-d", str(so_path)], stdin=subprocess.DEVNULL)
    if result.returncode != 0:
        return [], []
    m = _RE_RUNPATH.search(result.stdout) or _RE_RPATH.search(result.stdout)
    origin = str(Path(so_path).parent)
    dirs = [d.replace("${ORIGIN}", origin).replace("$ORIGIN", origin)
            for d in (m.group(1).split(":") if m else []) if d]
    return _RE_NEEDED.findall(result.stdout), dirs


def _resolve_soname(soname: str, so_class: str, dirs: list[str],
                    ldconfig_map: dict[tuple[str, str], str],
                    own_dir: str | None = None) -> str | None:
    """Where the loader finds *soname*: a RUNPATH dir first, then the cache,
    then *own_dir*, the needing library's own directory. A library in a
    private dir (``/usr/lib/systemd``) is loaded by programs whose RUNPATH
    already loaded its siblings, and the loader matches a loaded soname by
    name (``libsystemd-core`` has no RUNPATH of its own, 4.1.0-B4)."""
    def _at(d: str) -> str | None:
        cand = Path(os.path.normpath(Path(d) / soname))
        if cand.is_file() and _elf_class(cand) in ("", so_class):
            return str(cand)
        return None

    for d in dirs:
        if found := _at(d):
            return found
    return ldconfig_map.get((soname, so_class)) or (_at(own_dir) if own_dir else None)


def _dependency_closure(lib_paths: list[str], so_class: str,
                        ldconfig_map: dict[tuple[str, str], str],
                        deps_cache: dict[str, list[str]]) -> list[str]:
    """*lib_paths* plus every lib they load in turn, resolved as the loader
    would. A versioned reference binds to the first lib in the whole load
    scope that defines it, not only the NEEDED lib Verneed names: glibc's
    ``libdl.so.2`` stub defines ``GLIBC_2.2.5`` but ``dlopen`` lives in the
    ``libc.so.6`` it NEEDs (4.1.0-B4)."""
    seen: list[str] = []
    queue = list(lib_paths)
    while queue:
        lib = queue.pop(0)
        if lib in seen:
            continue
        seen.append(lib)
        if lib not in deps_cache:
            needed, dirs = _dynamic_deps(Path(lib))
            deps_cache[lib] = [r for r in (_resolve_soname(n, so_class, dirs, ldconfig_map,
                                                           str(Path(lib).parent))
                                           for n in needed) if r]
        queue.extend(deps_cache[lib])
    return seen


# ---------------------------------------------------------------------------
# NEEDED resolution over any ELF file (4.1.0-B5)
# ---------------------------------------------------------------------------

_ELF_MAGIC = b"\x7fELF"
_SHT_DYNAMIC = 6
_DT_NULL, _DT_NEEDED, _DT_RPATH, _DT_RUNPATH = 0, 1, 15, 29

# Where the loader looks when neither RUNPATH nor the ld.so cache has the
# soname: its trusted default dirs, so a library installed after the last
# `ldconfig` still resolves.
_DEFAULT_LIB_DIRS = {"ELF64": ("/usr/lib",), "ELF32": ("/usr/lib32",)}


@dataclass(frozen=True)
class ElfDynamic:
    """An ELF file's dynamic linking needs: its class, its NEEDED sonames and
    the dirs its DT_RUNPATH (else DT_RPATH) names, ``$ORIGIN`` expanded."""

    elf_class: str
    needed: tuple[str, ...]
    search_dirs: tuple[str, ...]


# Trees that hold no loadable code; skipping them before any syscall keeps a
# whole-package scan fast (icon themes are most of a desktop's files).
_NON_CODE_PREFIXES = ("usr/share/", "usr/include/", "/usr/share/", "/usr/include/")


def is_elf(path: Path) -> bool:
    """True for a regular file (not a symlink) that starts with the ELF magic.

    Only an executable file or one named like a shared object (``.so``,
    ``.so.N``; ``.node`` addons) is opened: a program is installed with an
    execute bit, and a library without one still carries a ``.so`` name."""
    try:
        st = path.lstat()
    except OSError:
        return False
    if not stat.S_ISREG(st.st_mode):
        return False
    if not (st.st_mode & 0o111 or _is_shared_object_name(path.name)
            or path.name.endswith(".node")):
        return False
    try:
        with path.open("rb") as f:
            return f.read(4) == _ELF_MAGIC
    except OSError:
        return False


def package_elf_files(owned: list[str], root: Path = Path("/")) -> list[Path]:
    """The ELF files among a package's owned paths (as the local DB lists
    them, no leading slash), resolved under *root*."""
    return [root / rel for rel in owned
            if not rel.startswith(_NON_CODE_PREFIXES) and is_elf(root / rel)]


def _read_cstr(f, offset: int) -> str:
    f.seek(offset)
    buf = b""
    while b"\0" not in buf:
        chunk = f.read(256)
        if not chunk:
            break
        buf += chunk
    return buf.split(b"\0", 1)[0].decode("utf-8", "replace")


def read_elf_dynamic(path: Path) -> ElfDynamic | None:
    """Parse *path*'s dynamic section from its section headers, without a
    subprocess: the linkage hook reads thousands of files, and a ``readelf``
    per file costs seconds. ``None`` when the file is not ELF or has no
    section headers to read (a ``sstrip``-ed file); callers then fall back to
    ``readelf``. A static binary returns an empty ``needed``."""
    try:
        with path.open("rb") as f:
            ident = f.read(16)
            if len(ident) < 16 or ident[:4] != _ELF_MAGIC or ident[4] not in (1, 2):
                return None
            is64 = ident[4] == 2
            end = "<" if ident[5] == 1 else ">"
            if is64:
                f.seek(0x28)
                (shoff,) = struct.unpack(end + "Q", f.read(8))
                f.seek(0x3A)
            else:
                f.seek(0x20)
                (shoff,) = struct.unpack(end + "I", f.read(4))
                f.seek(0x2E)
            shentsize, shnum = struct.unpack(end + "HH", f.read(4))
            if not shoff or not shentsize:
                return None
            sh_fmt = end + ("IIQQQQIIQQ" if is64 else "IIIIIIIIII")
            sh_size = struct.calcsize(sh_fmt)

            def section(i: int) -> tuple:
                f.seek(shoff + i * shentsize)
                return struct.unpack(sh_fmt, f.read(sh_size))

            if shnum == 0:  # more sections than fit in e_shnum: count in [0].sh_size
                shnum = section(0)[5]
            klass = "ELF64" if is64 else "ELF32"
            for i in range(shnum):
                sh = section(i)
                if sh[1] != _SHT_DYNAMIC:
                    continue
                dyn_off, dyn_size, link = sh[4], sh[5], sh[6]
                str_off = section(link)[4]
                ent_fmt = end + ("qQ" if is64 else "iI")
                ent_size = struct.calcsize(ent_fmt)
                f.seek(dyn_off)
                raw = f.read(dyn_size)
                needed_offs: list[int] = []
                runpath = rpath = None
                for pos in range(0, len(raw) - ent_size + 1, ent_size):
                    tag, val = struct.unpack_from(ent_fmt, raw, pos)
                    if tag == _DT_NULL:
                        break
                    if tag == _DT_NEEDED:
                        needed_offs.append(val)
                    elif tag == _DT_RUNPATH:
                        runpath = val
                    elif tag == _DT_RPATH:
                        rpath = val
                needed = tuple(_read_cstr(f, str_off + o) for o in needed_offs)
                # The loader ignores DT_RPATH when DT_RUNPATH is set.
                chosen = runpath if runpath is not None else rpath
                dirs: tuple[str, ...] = ()
                if chosen is not None:
                    origin = str(path.parent)
                    dirs = tuple(d.replace("${ORIGIN}", origin).replace("$ORIGIN", origin)
                                 for d in _read_cstr(f, str_off + chosen).split(":") if d)
                return ElfDynamic(klass, needed, dirs)
            return ElfDynamic(klass, (), ())
    except (OSError, struct.error):
        return None


def missing_needed_message(name: str, soname: str) -> str:
    """The one wording of a NEEDED lib the loader cannot find; doctor's
    ``_ABI_NEEDED_ISSUE_RE`` parses it."""
    return (f"{name}: NEEDED lib {soname!r} not found in ldconfig cache; "
            "may not be installed or ldconfig not yet run")


def find_missing_needed(paths: list[Path], *,
                        ldconfig_map: dict[tuple[str, str], str] | None = None,
                        installed_names: Callable[[], set[str]] | None = None,
                        ) -> list[AbiFinding]:
    """A ``missing_needed`` finding for every NEEDED soname of each ELF file in
    *paths* (executables and libraries alike) that the loader cannot find:
    not in its RUNPATH dirs, the ld.so cache, its own dir or the default lib
    dir (4.1.0-B5). This is how a repo soname bump strands a local build:
    ``libdisplay-info`` 0.3 → 0.4 removed ``.so.3`` and ``cosmic-comp`` could
    no longer start. Unlike :func:`find_abi_issues` it needs no versioned
    symbol to bind the soname to, so an unversioned library counts too.

    ``installed_names``, when given, returns the basenames of every installed
    package file; a soname found there is taken as resolvable, since such a
    library lives in a private dir a host program's RUNPATH or launcher puts
    on the path. It is called at most once, and only for an unresolved soname.
    """
    if ldconfig_map is None:
        ldconfig_map = _build_ldconfig_map()
    known: set[str] | None = None
    out: list[AbiFinding] = []
    for path in paths:
        if _is_shim_lib(path):
            continue
        dyn = read_elf_dynamic(path)
        if dyn is None:
            needed_list, dirs_list = _dynamic_deps(path)
            klass = _elf_class(path) or "ELF64"
            dyn = ElfDynamic(klass, tuple(needed_list), tuple(dirs_list))
        own_dir = str(path.parent)
        for soname in dyn.needed:
            if "/" in soname:
                # A NEEDED with a slash is a path the loader opens as written,
                # after the same $ORIGIN expansion RUNPATH gets.
                target = soname.replace("${ORIGIN}", own_dir).replace("$ORIGIN", own_dir)
                if Path(own_dir, target).is_file():
                    continue
            elif _resolve_soname(soname, dyn.elf_class, list(dyn.search_dirs),
                                 ldconfig_map, own_dir):
                continue
            if any(Path(d, soname).is_file()
                   for d in _DEFAULT_LIB_DIRS.get(dyn.elf_class, ())):
                continue
            if installed_names is not None:
                known = installed_names() if known is None else known
                if soname in known:
                    continue
            out.append(AbiFinding(so=str(path), kind="missing_needed", soname=soname,
                                  message=missing_needed_message(path.name, soname)))
    return out


def _parse_verneed(version_info: str) -> dict[str, set[str]]:
    """Parse `readelf --version-info` Verneed entries into {version: {soname}}.

    Only the ``.gnu.version_r`` (Version needs) section is consulted; the
    Version-definition and Version-symbols sections also carry ``Name:`` lines
    and must not bleed in. Each requirement version maps to the NEEDED soname(s)
    the linker recorded as its provider.
    """
    mapping: dict[str, set[str]] = {}
    current_file: str | None = None
    in_verneed = False
    for line in version_info.splitlines():
        if "Version needs section" in line:
            in_verneed = True
            current_file = None
            continue
        if ("Version definition section" in line
                or "Version symbols section" in line):
            in_verneed = False
            continue
        if not in_verneed:
            continue
        fm = _RE_VERNEED_FILE.search(line)
        if fm:
            current_file = fm.group(1)
            continue
        nm = _RE_VERNEED_NAME.search(line)
        if nm and current_file is not None:
            mapping.setdefault(nm.group(1), set()).add(current_file)
    return mapping


def _verneed_map(so_path: Path) -> dict[str, set[str]]:
    """Return {version_name: {bound NEEDED soname}} for so_path, or {} on failure."""
    result = run.probe(["readelf", "--version-info", str(so_path)], stdin=subprocess.DEVNULL)
    if result.returncode != 0:
        return {}
    return _parse_verneed(result.stdout)


def _is_optional_llvm_target_init(sym: str, ver: str) -> bool:
    """True if (sym, ver) is an optional LLVM target-registration entry point.

    These are absent whenever libLLVM was built without that target backend
    (routine for the reduced-target multilib lib32-llvm). Bound to the
    ``LLVM_*`` version namespace and lazily dereferenced, their absence is
    benign — see ``_RE_LLVM_TARGET_INIT``.
    """
    return ver.startswith("LLVM_") and bool(_RE_LLVM_TARGET_INIT.match(sym))


def _elf_class(so_path: Path) -> str:
    """Return 'ELF32' or 'ELF64' for so_path; empty string on failure.

    Reads the class byte (EI_CLASS) directly, and asks ``readelf -h`` only
    when the file is too short to carry an ELF header."""
    try:
        with Path(so_path).open("rb") as f:
            ident = f.read(16)
        if len(ident) == 16 and ident[:4] == _ELF_MAGIC and ident[4] in (1, 2):
            return "ELF64" if ident[4] == 2 else "ELF32"
    except OSError:
        pass
    result = run.probe(["readelf", "-h", str(so_path)], stdin=subprocess.DEVNULL)
    if result.returncode != 0:
        return ""
    for line in result.stdout.splitlines():
        line = line.strip()
        if line.startswith("Class:"):
            parts = line.split()
            if len(parts) >= 2:
                return parts[-1]
    return ""


def _ldconfig_tag_class(tag: str) -> str:
    """Map an ldconfig -p tag like 'libc6,x86-64' to 'ELF64' or 'ELF32'."""
    # 64-bit markers ldconfig emits for our supported arches.
    if any(m in tag for m in ("x86-64", "AArch64", "aarch64", "64bit")):
        return "ELF64"
    return "ELF32"


def _build_ldconfig_map() -> dict[tuple[str, str], str]:
    """
    Run ldconfig -p and return {(soname, elf_class): /path/to/lib}.

    The elf_class key ('ELF32' or 'ELF64') ensures 32-bit and 64-bit variants
    of the same soname don't collide — without it a 32-bit .so would resolve
    its NEEDED references against 64-bit exports, producing a storm of
    false-positive "undefined symbol" findings (different mangling for
    unsigned int vs unsigned long).
    """
    result = run.probe(["ldconfig", "-p"], stdin=subprocess.DEVNULL)
    if result.returncode != 0:
        return {}
    mapping: dict[tuple[str, str], str] = {}
    for m in _RE_LDCONFIG.finditer(result.stdout):
        soname, tag, path = m.group(1), m.group(2), m.group(3)
        klass = _ldconfig_tag_class(tag)
        mapping.setdefault((soname, klass), path)  # first hit wins
    return mapping


def build_ldconfig_map() -> dict[tuple[str, str], str]:
    """Public form of the ld.so cache map, for a caller checking many packages
    with :func:`find_missing_needed` from one ``ldconfig -p``."""
    return _build_ldconfig_map()


def _parse_nm_exports(nm_output: str) -> set[tuple[str, str]]:
    """Parse `nm -D` output for *defined* versioned exports.

    A defined symbol prints ``<addr> <type> <name>`` (three tokens; the address
    column is non-empty). We capture both the default-version form ``sym@@VER``
    AND the non-default form ``sym@VER`` (single ``@``). The latter is the glibc
    back-compat pattern (e.g. ``realpath@GLIBC_2.2.5``, ``dlopen@GLIBC_2.1``):
    the dynamic linker resolves an undefined ``sym@VER`` against *any* defined
    ``sym@VER``, default or not, so an export set that captured only ``@@``
    under-reported real exports and produced a storm of false positives.
    """
    exports: set[tuple[str, str]] = set()
    for line in nm_output.splitlines():
        toks = line.split()
        if len(toks) < 3:
            # Two-token lines are undefined symbols; not exports.
            continue
        name = toks[2]
        if "@@" in name:
            sym, _, ver = name.partition("@@")
        elif "@" in name:
            sym, _, ver = name.partition("@")
        else:
            continue
        if sym and ver:
            exports.add((sym, ver))
    return exports


def _exported_versioned(lib_path: str,
                        cache: dict[str, set[tuple[str, str]]]) -> set[tuple[str, str]]:
    """Return set of (symbol, version) exported by lib_path; results are cached."""
    if lib_path in cache:
        return cache[lib_path]
    result = run.probe(["nm", "-D", lib_path], stdin=subprocess.DEVNULL)
    exports: set[tuple[str, str]] = set()
    if result.returncode == 0:
        exports = _parse_nm_exports(result.stdout)
    cache[lib_path] = exports
    return exports


def _demangle(symbols: list[str]) -> dict[str, str]:
    """Run c++filt on a list of mangled names; return {mangled: demangled}."""
    if not symbols:
        return {}
    result = run.probe(["c++filt"] + symbols, stdin=subprocess.DEVNULL)
    if result.returncode != 0:
        return {s: s for s in symbols}
    demangled = result.stdout.splitlines()
    # strict=False: c++filt can collapse/split lines on malformed input; pair what
    # lines up and let any unpaired symbol fall through to the caller's
    # dm.get(sym, sym) identity fallback (the original bare-zip behavior).
    return {s: d for s, d in zip(symbols, demangled, strict=False)}


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

# Shared libraries whose "undefined versioned symbol" reports are inherent
# to the library's design rather than linkage bugs. Skipping these avoids
# drowning real findings under known-benign noise:
#
#   libnsl.so.1           — glibc RPC compat shim; xdr_*/svc_*/clnt_* symbols
#                           are actually implemented in libtirpc at runtime
#                           but libnsl doesn't declare libtirpc as NEEDED.
#   libc_malloc_debug.so  — weak __malloc_initialize_hook override pattern.
#
# Matches on the .so file basename (with or without version suffix).
_ABI_CHECK_SHIM_LIBS = {
    "libnsl.so.1",
    "libc_malloc_debug.so",
    "libc_malloc_debug.so.0",
}


# Packages that ship vendored prebuilt binaries compiled against a fixed
# distro (typically Ubuntu/Debian steam-runtime). Their undefined versioned
# symbols mirror that baked-in toolchain, not the host system — reinstalling
# cannot fix it and the findings overwhelm real signal. Skipped at the
# package level in doctor's ABI pass. Depends check still runs.
#
# Keep this list conservative: only packages that ship a self-contained
# bundle under their own prefix. Do NOT add metapackages (e.g.
# steam-native-runtime) whose closures pull real system libs we want
# checked.
_ABI_CHECK_SKIP_PACKAGES = {
    "steam",
    "discord",
    "brave-bin",
}


def _is_shim_lib(so_path: Path) -> bool:
    """True if so_path is a known-benign compat shim that should be skipped."""
    return so_path.name in _ABI_CHECK_SHIM_LIBS


def is_abi_check_skipped_package(pkgname: str) -> bool:
    """True if pkgname is in the bundled-binary skip list."""
    return pkgname in _ABI_CHECK_SKIP_PACKAGES


@dataclass(frozen=True)
class AbiFinding:
    """One ABI finding, with the libraries it is attributed to.

    ``kind`` is ``"symbol"`` (a versioned requirement no NEEDED lib satisfies)
    or ``"missing_needed"`` (a NEEDED soname absent from the ldconfig cache);
    ``primitives/deep_scan.py`` adds ``"deep"`` for its own checks.
    ``libs`` are the resolved on-disk paths of the NEEDED libraries the
    requirement binds to — the ones defining its version node, or, when none
    does, the ones Verneed recorded — so a caller can ask *whose* library is
    short (3.2.0-B20). Empty for ``missing_needed``, whose ``soname`` names
    the library that is missing (4.1.0-F6).
    """

    so: str
    kind: str
    message: str
    libs: tuple[str, ...] = ()
    soname: str = ""


def check_so_files(so_paths: list[Path], *,
                   benign_sink: list[str] | None = None,
                   cache: AbiCache | None = None) -> list[str]:
    """Message-string view of :func:`find_abi_issues` (doctor and the advisory
    post-build report consume strings)."""
    return [f.message for f in find_abi_issues(so_paths, benign_sink=benign_sink,
                                                 cache=cache)]


@dataclass
class AbiCache:
    """What the checks look up about the system's libraries, kept across calls
    of :func:`find_abi_issues` and :func:`load_closure`. Filling an entry twice
    is harmless, so threads may share one."""
    ldconfig_map: dict[tuple[str, str], str] = field(
        default_factory=lambda: _build_ldconfig_map())
    exports: dict[str, set[tuple[str, str]]] = field(default_factory=dict)
    deps: dict[str, list[str]] = field(default_factory=dict)
    #: ``nm -D`` output per file, for the files :meth:`prime` read together.
    symbols: dict[str, str] = field(default_factory=dict)

    def prime(self, paths: list[Path]) -> None:
        """Read the symbols of *paths* with one ``nm``: starting a process per
        file is most of what a scan of the whole system would cost."""
        names = [n for p in paths if (n := str(p)) not in self.symbols]
        if len(names) == 1:  # nm names the file only when given several
            self.symbols[names[0]] = self.nm(names[0])
        if len(names) < 2:
            return
        r = run.probe(["nm", "-D", *names], stdin=subprocess.DEVNULL)
        wanted, current = set(names), ""
        blocks: dict[str, list[str]] = {}
        for line in r.stdout.splitlines():
            if line.endswith(":") and line[:-1] in wanted:
                current = line[:-1]
                blocks[current] = []
            elif current:
                blocks[current].append(line)
        self.symbols.update((n, "\n".join(b)) for n, b in blocks.items())

    def forget(self, paths: list[Path]) -> None:
        for p in paths:
            self.symbols.pop(str(p), None)

    def nm(self, path: Path | str) -> str:
        """``nm -D`` of *path*; empty when it can't be read."""
        primed = self.symbols.get(str(path))
        if primed is not None:
            return primed
        r = run.probe(["nm", "-D", str(path)], stdin=subprocess.DEVNULL)
        return r.stdout if r.returncode == 0 else ""


def load_closure(path: Path, cache: AbiCache) -> list[str] | None:
    """Every library *path* loads, or None when one it needs is missing."""
    needed, dirs = _dynamic_deps(path)
    so_class = _elf_class(path) or "ELF64"
    libs = [_resolve_soname(n, so_class, dirs, cache.ldconfig_map, str(path.parent))
            for n in needed]
    found = [lib for lib in libs if lib is not None]
    if len(found) < len(libs):
        return None
    return _dependency_closure(found, so_class, cache.ldconfig_map, cache.deps)


def find_abi_issues(so_paths: list[Path], *,
                    benign_sink: list[str] | None = None,
                    cache: AbiCache | None = None) -> list[AbiFinding]:
    """
    Check ABI compatibility of a list of on-disk shared libraries, or programs.

    For each library:
    - Collects strong undefined versioned requirements (nm -D, ``U sym@VER``)
    - Collects NEEDED sonames (readelf -d) and binds each required version to
      the specific NEEDED soname that provides it (readelf --version-info /
      ``.gnu.version_r``); falls back to the union of NEEDED exports when the
      Verneed section can't be parsed
    - Resolves bound sonames to on-disk libs the way the loader does: the
      library's RUNPATH (``$ORIGIN`` expanded), then ``ldconfig -p``,
      arch-matched; a symbol may come from any lib in that load closure
    - Captures both default (``sym@@VER``) and non-default (``sym@VER``) exports

    A requirement is reported as a hard finding only when the bound NEEDED lib
    fails to provide it AND the failure is not a benign optional case:
    - a version bound to no NEEDED soname is host/loader-provided → skipped;
    - an absent LLVM optional target-init symbol whose version node IS present
      in the bound libLLVM (reduced-target build) is demoted to ``benign_sink``
      and logged at info, not reported.

    ``benign_sink`` (when provided) accumulates ``"<so>: <sym>@<ver>"`` strings
    for the demoted optional-symbol cases so a caller can render a single
    summary line instead of per-symbol noise.

    Returns an :class:`AbiFinding` per genuine unsatisfied reference or NEEDED
    lib missing from the ldconfig cache. Empty list if clean.
    """
    if not so_paths:
        return []

    issues: list[AbiFinding] = []
    cache = cache if cache is not None else AbiCache()
    ldconfig_map, export_cache, deps_cache = cache.ldconfig_map, cache.exports, cache.deps

    for so_path in so_paths:
        if _is_shim_lib(so_path):
            continue

        undef = _parse_nm_undefined(cache.nm(so_path))
        if not undef:
            continue

        needed, search_dirs = _dynamic_deps(so_path)
        if not needed:
            continue

        so_class = _elf_class(so_path) or "ELF64"
        needed_set = set(needed)

        # Resolve NEEDED sonames to arch-matched on-disk libs.
        needed_paths: dict[str, str] = {}
        missing_libs: set[str] = set()
        for soname in needed:
            lib_path = _resolve_soname(soname, so_class, search_dirs, ldconfig_map,
                                       str(Path(so_path).parent))
            if lib_path is None:
                missing_libs.add(soname)
            else:
                needed_paths[soname] = lib_path

        # Union of exports and defined version nodes across all resolvable
        # NEEDED libs. Satisfaction is checked against the UNION rather than a
        # single Verneed-bound lib: a GLIBC_*-versioned symbol can legitimately
        # resolve from any glibc-family NEEDED lib (libc/librt/libpthread/libdl
        # have merged over time, so a binary's recorded Verneed soname may no
        # longer be the actual exporter). The version-node set distinguishes
        # "no NEEDED lib ever had version V" (drift / soname skew) from
        # "V exists but this one symbol is absent" (optional/conditional).
        union_exports: set[tuple[str, str]] = set()
        union_versions: set[str] = set()
        lib_versions: dict[str, set[str]] = {}
        for lib_path in _dependency_closure(list(needed_paths.values()), so_class,
                                            ldconfig_map, deps_cache):
            if lib_path not in export_cache:
                export_cache[lib_path] = _parse_nm_exports(cache.nm(lib_path))
            exp = export_cache[lib_path]
            union_exports |= exp
            lib_versions[lib_path] = {ver for _, ver in exp}
            union_versions |= lib_versions[lib_path]

        # Verneed binds each required version to the NEEDED soname(s) the linker
        # recorded. We use it only to (a) skip versions provided by the host /
        # loader (bound to no NEEDED lib) and (b) attribute a genuinely-absent
        # version to the specific missing NEEDED lib — not to restrict where a
        # symbol may be satisfied from.
        unsatisfied = undef - union_exports
        if not unsatisfied:
            continue
        verneed = _verneed_map(so_path)

        hard: list[tuple[str, str]] = []
        needed_missing: set[str] = set()
        for sym, ver in unsatisfied:
            if verneed:
                bound = verneed.get(ver)
                if not bound or not (bound & needed_set):
                    # Version declared by no NEEDED lib → host/loader provided.
                    continue
                bound_missing = bound & missing_libs
            else:
                bound_missing = missing_libs

            if verneed and bound_missing:
                # The library that has it is missing. Another one defining the
                # same version node says nothing: every Qt library has a
                # Qt_5_PRIVATE_API.
                needed_missing |= bound_missing
            elif ver in union_versions:
                # Version node exists but this symbol is absent from it.
                if _is_optional_llvm_target_init(sym, ver):
                    _log.info(
                        f"{so_path.name}: optional LLVM target-init symbol absent "
                        f"(benign; reduced-target libLLVM): {sym}@{ver}"
                    )
                    if benign_sink is not None:
                        benign_sink.append(f"{so_path.name}: {sym}@{ver}")
                    continue
                # A real symbol removal within an existing version (e.g. a C++
                # stdlib symbol bound to the wrong version namespace).
                hard.append((sym, ver))
            elif bound_missing:
                # Version node absent here, but a NEEDED lib that should provide
                # it is missing from ldconfig — attribute to the missing lib.
                needed_missing |= bound_missing
            else:
                # Version node provided by no resolvable NEEDED lib — drift.
                hard.append((sym, ver))

        if hard:
            dm = _demangle([sym for sym, _ in hard])
            for sym, ver in sorted(hard):
                readable = dm.get(sym, sym)
                label = f"{readable} ({sym})" if readable != sym else sym
                # Attribution: the libs defining the version node (the symbol
                # went missing *within* it), else the Verneed-bound ones.
                libs = sorted(lp for lp, vers in lib_versions.items() if ver in vers)
                if not libs:
                    libs = sorted(needed_paths[sn] for sn in verneed.get(ver, set())
                                  if sn in needed_paths)
                issues.append(AbiFinding(
                    so=so_path.name, kind="symbol", libs=tuple(libs),
                    message=(
                        f"{so_path.name}: undefined versioned symbol not found in any "
                        f"NEEDED lib: {label}@{ver}"
                    ),
                ))

        for soname in sorted(needed_missing):
            issues.append(AbiFinding(
                so=so_path.name, kind="missing_needed", soname=soname,
                message=missing_needed_message(so_path.name, soname),
            ))

    return issues


def check_package_abi(pkg_path: Path) -> list[str]:
    """
    Check ABI compatibility of shared libraries in a built package archive.

    Message-string view of :func:`package_abi_findings`.
    Returns an empty list if the package has no shared libraries (no-op).
    """
    return [f.message for f in package_abi_findings(pkg_path)]


def package_abi_findings(pkg_path: Path) -> list[AbiFinding]:
    """
    Extract a built package's .so.* members with bsdtar and run
    :func:`find_abi_issues` on them. Empty if it ships no shared libraries.
    """
    so_members = _list_sos_in_pkg(pkg_path)
    if not so_members:
        _log.info(f"{pkg_path.name}: no shared libraries; skipping ABI check")
        return []

    _log.info(
        f"{pkg_path.name}: checking {len(so_members)} shared "
        f"librar{'y' if len(so_members) == 1 else 'ies'}"
    )

    with tempfile.TemporaryDirectory(prefix="sysforge-abi-") as tmpdir:
        extracted = _extract_sos(pkg_path, so_members, Path(tmpdir))
        return find_abi_issues(extracted)


def source_built_skew_findings(pkg_paths: list, source_built: set) -> list[AbiFinding]:
    """Findings that must block installing *pkg_paths* (3.2.0-B20).

    A built package whose versioned requirement is unsatisfied **by a library
    the user built from source** was linked against a different build of that
    library than the host runs. The same pkgver says nothing about exports: a
    PGO libLLVM inlines away weak ``std::`` copies the repo build exports under
    ``LLVM_<ver>``, so a mesa linked against the repo one (a sandbox container
    resolving deps from the stock repos) fails to load on the host, and the
    desktop black-screens on the next boot. Unlike the advisory
    ``--abi-check`` report this is always on and blocking — but scoped to
    source-built owners, so repo-vs-repo noise (which pacman's own dependency
    versioning already governs) never fails a build.

    Only ``"symbol"`` findings with an attributed lib qualify; a missing NEEDED
    soname is a dependency problem, not skew. Ownership that cannot be
    determined (``owners_of`` omits the path) does not block.
    """
    if not source_built:
        return []
    candidates: list[AbiFinding] = []
    for pkg in pkg_paths:
        pkg = Path(pkg)
        if pkg.name.endswith(".sig"):
            continue
        candidates.extend(
            f for f in package_abi_findings(pkg) if f.kind == "symbol" and f.libs)
    if not candidates:
        return []

    from sysforge.primitives import pacman

    owners = pacman.owners_of(sorted({Path(lib) for f in candidates for lib in f.libs}))
    return [
        f for f in candidates
        if any(owners.get(Path(lib)) in source_built for lib in f.libs)
    ]


def report_post_build_abi(built_pkgs: list) -> None:
    """Run non-fatal post-build ABI checks on freshly built packages.

    Advisory only: each finding is logged under the ABI tag and any error is
    swallowed (the build already succeeded, so a checker failure must not turn
    a green build red).  Called by the build orchestrator after a successful
    build when ``BuildOptions.abi_check`` is set.
    """
    try:
        if not built_pkgs:
            _log.info("No built packages found for ABI check")
        for pkg in built_pkgs:
            issues = check_package_abi(pkg)
            if issues:
                for issue in issues:
                    _log.warn(issue)
            else:
                _log.info(f"{pkg.name}: OK")
    except Exception as e:
        _log.warn(f"ABI check failed: {e}")

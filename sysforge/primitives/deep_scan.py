# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""
deep_scan.py — every check of whether an installed package can still run (4.2.0-F1).

``linkage.broken_packages`` looks for missing libraries only, which is fast
enough for a pacman hook. This adds what takes longer, behind ``doctor pkg
--deep`` and, for the packages it is asked about, behind ``repair``, ``update``
and the notification, so a repair is checked for whatever made it necessary.

  - a versioned symbol that a library or program needs and no library provides
    (``abi_check.find_abi_issues``)
  - an unversioned one, for programs linked with ``BIND_NOW``: the loader
    resolves everything before such a program starts, so it can't start. A
    plugin takes symbols from the program that loads it, and a lazily bound
    program may never call the function, so neither is judged
  - a program interpreter, or a command's ``#!`` interpreter, that is gone
  - an x86-64 level the binary needs and this CPU lacks
  - Python, Perl and kernel modules installed for a version that is gone

Every check reads files; none runs one, which rules out ``ldd``. ``RUNPATH``
directories that don't exist are not reported: a trial over a full system found
them in two dozen working packages, left over from build trees.

Public API:
    Scanner(files_by_pkg, file_root).findings(pkgname) -> list[AbiFinding]
    scan(pkgnames, ...) -> {pkgname: findings}, in parallel
    in_parallel(check, pkgnames) -> (pkgname, result) pairs; doctor's walk uses it too
    broken_packages(pkgnames, ...), broken_archives(archives)
"""
from __future__ import annotations

import os
import re
import subprocess
import tempfile
from collections.abc import Callable, Container, Iterable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from functools import cached_property
from pathlib import Path
from typing import TypeVar

from sysforge.primitives import abi_check, linkage, pacman, run
from sysforge.primitives.abi_check import AbiFinding

T = TypeVar("T")

#: Each worker mostly waits for `nm` or `readelf`.
_WORKERS = min(8, os.cpu_count() or 1)

_INTERP_RE = re.compile(r"program interpreter: ([^\]]+)\]")
_ISA_RE = re.compile(r"x86 ISA needed: ((?:x86-64-\w+(?:, )?)+)")
_BIND_NOW_RE = re.compile(r"\((?:BIND_NOW|FLAGS)\).*\bBIND_NOW\b|\(BIND_NOW\)|\(FLAGS_1\).*\bNOW\b")

_MODULE_DIRS = (
    # (pattern on an owned path, what is gone, a file its owner always has)
    (re.compile(r"usr/lib/python(3\.\d+)/site-packages/[^/]"), "Python",
     "usr/bin/python{}"),
    (re.compile(r"usr/lib/perl5/(5\.\d+)/[^/]"), "Perl",
     "usr/lib/perl5/{}/core_perl/Config.pm"),
    (re.compile(r"usr/lib/modules/([^/]+)/.*\.ko(?:\.\w+)?$"), "kernel",
     "usr/lib/modules/{}/modules.builtin"),
)
_COMMAND_RE = re.compile(r"usr/(?:local/)?s?bin/[^/]+")

# The CPU flags each level adds, as /proc/cpuinfo spells them.
_LEVEL_FLAGS = {
    "v2": {"cx16", "lahf_lm", "popcnt", "sse4_1", "sse4_2", "ssse3"},
    "v3": {"avx", "avx2", "bmi1", "bmi2", "f16c", "fma", "abm", "movbe", "xsave"},
    "v4": {"avx512f", "avx512bw", "avx512cd", "avx512dq", "avx512vl"},
}


def cpu_levels(cpuinfo: str) -> set[str] | None:
    """The x86-64 levels *cpuinfo* (``/proc/cpuinfo``) has, or None when it
    lists no flags."""
    m = re.search(r"^flags\s*:(.*)$", cpuinfo, re.M)
    if m is None:
        return None
    have, levels = set(m[1].split()), {"baseline"}
    for level, flags in _LEVEL_FLAGS.items():
        if not flags <= have:
            break
        levels.add(level)
    return levels


class Scanner:
    """The checks over one set of installed files, sharing what they look up:
    most programs link the same few libraries."""

    def __init__(self, files_by_pkg: Mapping[str, list[str]], file_root: Path = Path("/"),
                 cache: abi_check.AbiCache | None = None):
        self.files = files_by_pkg
        self.root = file_root
        self.cache = cache if cache is not None else abi_check.AbiCache()
        self._names: dict[str, set[str]] = {}

    @cached_property
    def _levels(self) -> set[str] | None:
        try:
            return cpu_levels(Path("/proc/cpuinfo").read_text(encoding="utf-8"))
        except OSError:
            return None

    def _exists(self, path: str) -> bool:
        """On the system, or in the archive being checked."""
        rel = path.lstrip("/")
        return (Path("/") / rel).exists() or (self.root / rel).exists()

    def _exported_names(self, lib: str) -> set[str]:
        if lib not in self._names:
            self._names[lib] = {
                w[-1].partition("@")[0] for line in self.cache.nm(lib).splitlines()
                if len(w := line.split()) >= 3 and w[-2] not in ("U", "w", "v")}
        return self._names[lib]

    def _unprovided(self, path: Path) -> list[str]:
        """The unversioned symbols of a program that none of its libraries has."""
        undefined = {w[1] for line in self.cache.nm(path).splitlines()
                     if len(w := line.split()) == 2 and w[0] == "U" and "@" not in w[1]}
        if not undefined:
            return []
        libs = abi_check.load_closure(path, self.cache)
        if libs is None:
            return []  # a library is missing, which is reported as that
        for lib in libs:
            undefined -= self._exported_names(lib)
        return sorted(undefined)

    @staticmethod
    def _headers(paths: list[Path]) -> dict[Path, str]:
        """``readelf``'s program headers, notes and dynamic section per file."""
        if not paths:
            return {}
        # With several files each one's output starts with its name; the
        # second mention of the first makes sure there are several.
        r = run.probe(["readelf", "-lndW", *map(str, paths), str(paths[0])],
                      stdin=subprocess.DEVNULL)
        blocks = re.split(r"^File: (.*)$", r.stdout, flags=re.M)
        texts = dict(zip(blocks[1::2], blocks[2::2], strict=True))
        return {p: texts.get(str(p), "") for p in paths}

    def _elf(self, path: Path, text: str) -> list[AbiFinding]:
        name, out = path.name, []
        interp = _INTERP_RE.search(text)
        if interp and not self._exists(interp[1]):
            out.append(f"program interpreter {interp[1]} does not exist")
        elif interp and _BIND_NOW_RE.search(text) and (gone := self._unprovided(path)):
            more = f" (and {len(gone) - 1} more)" if len(gone) > 1 else ""
            out.append(f"no library it loads provides the symbol {gone[0]}{more}")
        needed = _ISA_RE.search(text)
        if needed and self._levels is not None:
            lacking = [lv for lv in re.findall(r"x86-64-(\w+)", needed[1])
                       if lv not in self._levels]
            if lacking:
                out.append(f"needs an x86-64-{lacking[-1]} CPU, which this is not")
        return [AbiFinding(so=str(path), kind="deep", message=f"{name}: {m}") for m in out]

    def _modules(self, owned: Iterable[str]) -> list[AbiFinding]:
        seen: dict[tuple[str, str], str] = {}
        for f in owned:
            for pattern, what, owner_file in _MODULE_DIRS:
                m = pattern.match(f)
                if m and (what, m[1]) not in seen and not self._exists(owner_file.format(m[1])):
                    seen[what, m[1]] = f
        return [AbiFinding(so=f"/{f}", kind="deep",
                           message=f"{Path(f).name}: installed for {what} {version}, "
                                   "which is not installed")
                for (what, version), f in seen.items()]

    def _scripts(self, owned: Iterable[str]) -> list[AbiFinding]:
        out = []
        for f in owned:
            if not _COMMAND_RE.fullmatch(f):
                continue
            path = self.root / f
            try:
                with path.open("rb") as fh:
                    first = fh.readline(256)
            except OSError:
                continue
            words = first[2:].decode("utf-8", "replace").split()
            if first.startswith(b"#!") and words and not self._exists(words[0]):
                out.append(AbiFinding(
                    so=f"/{f}", kind="deep",
                    message=f"{path.name}: its interpreter {words[0]} does not exist"))
        return out

    def findings(self, pkgname: str, elfs: list[Path] | None = None,
                 symbols_checked: Container[Path] = ()) -> list[AbiFinding]:
        """Everything wrong with *pkgname* but missing libraries. A caller that
        knows its ELF files passes them, and those it has already put through
        ``find_abi_issues``."""
        if abi_check.is_abi_check_skipped_package(pkgname):
            return []
        owned = self.files.get(pkgname, [])
        if elfs is None:
            elfs = abi_check.package_elf_files(owned, self.root)
        self.cache.prime(elfs)
        unchecked = [p for p in elfs if p not in symbols_checked]
        out = [f for f in abi_check.find_abi_issues(unchecked, cache=self.cache)
               if f.kind == "symbol"]
        for path, headers in self._headers(elfs).items():
            out += self._elf(path, headers)
        self.cache.forget(elfs)
        return out + self._modules(owned) + self._scripts(owned)


def in_parallel(check: Callable[[str], T], pkgnames: list[str]) -> Iterator[tuple[str, T]]:
    """``(pkgname, check(pkgname))`` for each package, in order. Stopping early
    drops the ones that haven't started."""
    pool = ThreadPoolExecutor(_WORKERS)
    try:
        yield from zip(pkgnames, pool.map(check, pkgnames), strict=True)
    finally:
        pool.shutdown(cancel_futures=True)


def scan(pkgnames: Iterable[str], *, files_by_pkg: Mapping[str, list[str]],
         file_root: Path = Path("/")) -> dict[str, list[AbiFinding]]:
    """``{pkgname: findings}`` for the packages with any."""
    scanner = Scanner(files_by_pkg, file_root)
    return {name: found for name, found in in_parallel(scanner.findings, sorted(pkgnames)) if found}


def broken_packages(pkgnames: Iterable[str], *, files_by_pkg: dict[str, list[str]] | None = None,
                    file_root: Path = Path("/")) -> dict[str, list[AbiFinding]]:
    """:func:`linkage.broken_packages` and :func:`scan` together."""
    files = files_by_pkg if files_by_pkg is not None else pacman.get_all_package_files()
    names = set(pkgnames)
    missing = linkage.broken_packages(names, files_by_pkg=files, file_root=file_root)
    deep = scan(names, files_by_pkg=files, file_root=file_root)
    return {n: missing.get(n, []) + deep.get(n, []) for n in sorted(missing.keys() | deep.keys())}


def broken_archives(archives: Iterable[Path]) -> dict[str, list[AbiFinding]]:
    """:func:`broken_packages` for built package files, as if installed over
    what is on the system now (4.2.0-F5). One that can't be unpacked counts as
    broken."""
    files = pacman.get_all_package_files()
    names: list[str] = []
    with tempfile.TemporaryDirectory(prefix="sysforge-fit-") as tmp:
        for archive in archives:
            name = pacman.read_pkgname_from_file(archive) or archive.name
            listing = run.probe(["bsdtar", "-tf", str(archive)])
            unpacked = run.probe(["bsdtar", "-xf", str(archive), "-C", tmp])
            if listing.returncode or unpacked.returncode:
                return {name: [AbiFinding(so=str(archive), kind="deep",
                                          message=f"{archive.name} cannot be unpacked")]}
            files[name] = [m.removeprefix("./") for m in listing.stdout.splitlines()
                           if not m.endswith("/")]
            names.append(name)
        return broken_packages(names, files_by_pkg=files, file_root=Path(tmp))

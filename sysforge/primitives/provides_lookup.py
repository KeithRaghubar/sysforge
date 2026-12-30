# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""
provides_lookup.py — reverse-lookup which packages own a soname file

Thin wrapper around `pacman -F` for `sysforge doctor pkg --suggest` so the
user can see which package would satisfy an unsatisfied soname or a
missing NEEDED runtime library.

Public API:
    files_db_present()                                       -> bool
    suggest_for_soname(entry, *, lib32=False, run_fn=None,
                       installed_names=None)                 -> list[str]
"""
from __future__ import annotations

import re
import shutil
import subprocess
from collections.abc import Iterable
from pathlib import Path

from sysforge import log
from sysforge.primitives.privilege import privileged_argv
from sysforge.primitives import run
from sysforge.primitives.resource_guard import lift_for_child

_log = log.get_logger("PROV")


def _seam_run(cmd, **kwargs):
    """Default ``run_fn``: the run seam, keeping the injectable contract that
    a missing binary raises ``FileNotFoundError`` (3.2.0-F13)."""
    result = run.capture(cmd, **kwargs)
    if result is None:
        raise FileNotFoundError(cmd[0])
    return result

# Accepts both a raw depends entry (libfoo.so[=N[.M][-ARCH]]) and an
# already-resolved soname (libfoo.so.2). Same shape as dep_analysis._SONAME_RE
# but kept local so this module has no cross-dependency.
_SONAME_ENTRY_RE = re.compile(
    r"^(?P<base>[^=\s]+\.so)(?:=(?P<ver>[^=\s]+?))?(?:-(?P<arch>\d+))?$"
)

_FILES_DB_DIR = Path("/var/lib/pacman/sync")


def files_db_present() -> bool:
    """True if the pacman files db has been synced at least once."""
    if not _FILES_DB_DIR.is_dir():
        return False
    return any(_FILES_DB_DIR.glob("*.files"))


def sync_files_db() -> bool:
    """Sync the pacman files database (``sudo pacman -Fy``).

    Returns True on success. This is **install-bearing** (touches the system
    via sudo); read-only callers such as ``doctor`` must use
    :func:`files_db_present` to gate behaviour and must not call this. The
    intended caller is the reconfigure editor-install flow, which needs the
    files db to map an editor binary to its providing package.
    """
    if not shutil.which("pacman"):
        return False
    try:
        # mutates=False: a files-DB download, no installed package changes.
        argv = privileged_argv(["pacman", "-Fy"], mutates=False)
        result = subprocess.run(argv, preexec_fn=lift_for_child)  # noqa: TID251 — privileged files-DB refresh streams, status inspected
    except FileNotFoundError:
        return False
    return result.returncode == 0


def _soname_query_path(entry: str, lib32: bool) -> str | None:
    """
    Translate a soname depends entry or resolved soname to a partial file
    path suitable for `pacman -Fq`. Returns None for non-soname inputs.
    """
    m = _SONAME_ENTRY_RE.match(entry)
    if m:
        base = m.group("base")
        ver = m.group("ver")
        # `libfoo.so=libfoo.so-64`: the soname has no version (4.2.0-B19).
        soname = f"{base}.{ver}" if ver and ver != base else base
    elif ".so" in entry:
        soname = entry
    else:
        return None
    libdir = "usr/lib32" if lib32 else "usr/lib"
    return f"{libdir}/{soname}"


def _bare_pkgname(candidate: str) -> str:
    """Strip the optional ``repo/`` prefix that `pacman -Fq` emits."""
    return candidate.split("/", 1)[1] if "/" in candidate else candidate


def suggest_for_soname(entry: str, *, lib32: bool = False,
                       run_fn=None,
                       installed_names: set[str] | None = None) -> list[str]:
    """
    Return deduped ``repo/pkgname`` candidates whose files db entries match
    the soname. Empty list if no match or the entry isn't a soname.
    Callers should gate on files_db_present() so stale-db messaging is
    surfaced once rather than per-issue.

    When ``installed_names`` is provided, candidates already present in the
    set (compared by bare pkgname, with the ``repo/`` prefix stripped) are
    dropped — useful for "install candidate" suggestions which shouldn't
    re-recommend packages the user already has installed.
    """
    if run_fn is None:
        run_fn = _seam_run

    query = _soname_query_path(entry, lib32)
    if query is None:
        return []

    try:
        result = run_fn(
            ["pacman", "-Fq", query],
            capture_output=True, text=True,
        )
    except FileNotFoundError:
        _log.warn("pacman not found: cannot suggest candidates")
        return []

    # 0 = hits; 1 = no match (normal); other = error, skip.
    if result.returncode not in (0, 1):
        return []

    seen: set[str] = set()
    out: list[str] = []
    for line in result.stdout.splitlines():
        line = line.strip()
        if not line or line.startswith("error:"):
            continue
        if line in seen:
            continue
        seen.add(line)
        if installed_names and _bare_pkgname(line) in installed_names:
            continue
        out.append(line)
    return out


def packages_with_libraries(wanted: Iterable[tuple[str, bool]]) -> dict[tuple[str, bool], set[str]]:
    """The repo packages that have each ``(soname, lib32)``, from one search:
    ``pacman -F`` reads the whole files db however few names it gets. A package
    with the library in the lib dir itself comes before one that keeps it in a
    private directory. Callers gate on :func:`files_db_present`."""
    names = sorted({soname for soname, _ in wanted})
    if not names:
        return {}
    # The names come from ELF files, so one could look like an option.
    r = run.probe(["pacman", "-F", "--machinereadable", "--", *names])
    found: dict[tuple[str, bool], dict[bool, set[str]]] = {}
    for line in r.stdout.splitlines():
        fields = line.split("\0")
        if len(fields) != 4:
            continue
        _repo, pkgname, _version, path = fields
        folder, _, soname = path.rpartition("/")
        by_place = found.setdefault((soname, folder.startswith("usr/lib32")), {})
        by_place.setdefault(folder in ("usr/lib", "usr/lib32"), set()).add(pkgname)
    return {key: by_place.get(True) or by_place[False] for key, by_place in found.items()}

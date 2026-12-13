# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""
installed_artifacts.py — which package file each install came from, and its digest.

Without ``PKGDEST``, as on a stock Arch, makepkg leaves a package beside its
PKGBUILD, and the build sandbox takes it from there for a later build that
needs it (4.0.1-B21). That directory is writable inside the package's own
sandbox, so a later build the user then declines could put another file under
the installed version's name. Each install therefore records the file's path and
SHA-256 here, after the build's container is gone, and only a file that still
matches is used.

Public API:
    record(pkg_paths)               best-effort; nothing when PKGDEST is set
    lookup(pkgname) -> Path | None  the recorded file, if unchanged
"""
from __future__ import annotations

import functools
import json
from pathlib import Path

from sysforge import log
from sysforge.primitives import paths
from sysforge.primitives.atomic_write import write_state
from sysforge.primitives.build_fingerprint import hash_file

_log = log.get_logger("REPO")

STORE_NAME = "installed_artifacts.json"


def _store() -> Path:
    return paths.resolve_state_dir(None, provision=False)[0] / STORE_NAME


def _read() -> dict:
    try:
        data = json.loads(_store().read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def record(pkg_paths) -> None:
    """Remember *pkg_paths*, just installed. A failure never fails the install."""
    from sysforge.primitives import pacman

    if pacman.get_pkgdest() is not None:
        return
    data = _read()
    for path in pkg_paths:
        path = Path(path).absolute()
        name = pacman.read_pkgname_from_file(path)
        digest = hash_file(path)
        if name and digest:
            data[name] = {"path": str(path), "sha256": digest}
    try:
        write_state(_store(), json.dumps(data, indent=1, sort_keys=True) + "\n")
    except OSError as exc:
        _log.warn(f"could not record the installed package files ({exc}); a sandboxed "
                  "build that needs them will not find them")


@functools.lru_cache(maxsize=1024)
def _digest(path: str, _identity: tuple) -> str | None:
    return hash_file(path)


def lookup(pkgname: str) -> Path | None:
    """The file *pkgname* was installed from, or None when gone or changed."""
    entry = _read().get(pkgname)
    if not isinstance(entry, dict):
        return None
    path = Path(entry.get("path", ""))
    if path.is_symlink() or not path.is_file():
        return None
    st = path.stat()
    # ctime is in the key: unlike the mtime, a writer cannot set it back.
    identity = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
    if _digest(str(path), identity) != entry.get("sha256"):
        _log.warn(f"{path} is not the file {pkgname} was installed from; not using it "
                  "in the build sandbox")
        return None
    return path

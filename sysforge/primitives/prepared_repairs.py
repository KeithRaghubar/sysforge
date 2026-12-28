# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""
prepared_repairs.py — repairs built in the background and not yet installed (4.2.0-F5).

``sysforge repair --prepare`` writes ``prepared-repairs.toml``: per pkgbase
either the package files it built, or why it built none. ``sysforge repair``
installs from it and the notification reads it.

It lives in the user's own state dir (``paths.USER_STATE_DIR``), not in
``/var/lib/sysforge``: the files it names are installed as root, and any member
of the ``sysforge`` group can write there. Each file's SHA-256 is checked
again before use, since a later build can replace it under the same name.

A foreground command and the background build must not share a build directory:
the background one holds :func:`lock_path` for as long as it runs, and
:func:`stop_background_build` ends it.
"""
from __future__ import annotations

import hashlib
import subprocess
import time
import tomllib
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

from sysforge import log
from sysforge.primitives import atomic_write, build_lock, paths, run

FILE_NAME = "prepared-repairs.toml"
UNIT = "sysforge-prepare.service"

_log = log.get_logger("REPAIR")


@dataclass(frozen=True)
class Prepared:
    """One pkgbase's background repair. ``why_not`` is set, and ``files``
    empty, when it could not be built."""
    #: pkgname -> the version installed when it was built.
    installed: dict[str, str]
    #: package file -> its SHA-256.
    files: dict[str, str] = field(default_factory=dict)
    why_not: str = ""

    def intact(self) -> bool:
        """The files are there and are the ones that were built."""
        try:
            return bool(self.files) and all(
                sha256(Path(f)) == digest for f, digest in self.files.items())
        except OSError:
            return False


def path() -> Path:
    return paths.USER_STATE_DIR / FILE_NAME


def lock_path() -> Path:
    return paths.USER_STATE_DIR / "prepare.lock"


def sha256(file: Path) -> str:
    with file.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def load() -> dict[str, Prepared]:
    """``{pkgbase: Prepared}``. An unreadable file reads as empty: the repair
    is then built when the user asks for it."""
    try:
        rows = tomllib.loads(path().read_text(encoding="utf-8")).get("prepared", {})
        return {str(base): Prepared(dict(row["installed"]), dict(row.get("files", {})),
                                    str(row.get("why_not", "")))
                for base, row in rows.items()}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
        _log.info(f"{path()} could not be read ({e}); treating it as empty")
        return {}


def _quote(text: str) -> str:
    text = "".join(c if c.isprintable() else " " for c in text)
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _table(rows: dict[str, str]) -> str:
    return "{ " + ", ".join(f"{_quote(k)} = {_quote(v)}" for k, v in sorted(rows.items())) + " }"


def save(entries: dict[str, Prepared]) -> None:
    """Replace the record. Raises ``OSError``."""
    if not entries:
        path().unlink(missing_ok=True)
        return
    lines = ["# Repairs `sysforge repair --prepare` built; `sysforge repair` installs them."]
    for base, p in sorted(entries.items()):
        lines += ["", f"[prepared.{_quote(base)}]", f"installed = {_table(p.installed)}"]
        lines.append(f"why_not = {_quote(p.why_not)}" if p.why_not
                     else f"files = {_table(p.files)}")
    atomic_write.write_state(path(), "\n".join(lines) + "\n")


def discard(pkgbases: Iterable[str]) -> None:
    """Forget *pkgbases*. The package files stay, like any other build's."""
    entries = load()
    kept = {b: p for b, p in entries.items() if b not in set(pkgbases)}
    if kept != entries:
        try:
            save(kept)
        except OSError as e:
            _log.info(f"prepared repairs not updated: {e}")


def stop_background_build() -> None:
    """End a running background build, so the caller can build. Raises
    ``RuntimeError`` when one started by hand is still running."""
    if not build_lock.is_held(lock_path()):
        return
    _log.ui("Stopping the repair being built in the background.")
    try:
        run.probe(["systemctl", "--user", "stop", UNIT], timeout=120)
    except (OSError, subprocess.SubprocessError) as e:
        _log.info(f"{UNIT} not stopped: {e}")
    for _ in range(20):
        if not build_lock.is_held(lock_path()):
            return
        time.sleep(0.1)
    raise RuntimeError("`sysforge repair --prepare` is still building; stop it or let it finish")

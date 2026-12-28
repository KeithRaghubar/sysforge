# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""
repair_queue.py — the packages known to be broken and not yet repaired (4.2.0-F2).

Two things find a broken package: the linkage hook, as root, right after a
transaction, and ``doctor``, when the user runs it. The hook appends names to
the ``linkage`` sentinel (``install_reconcile.linkage_targets``); ``doctor``
adds them to ``<state_dir>/repair-queue.toml``. :func:`pending` reads both, for
``repair``, ``update``, ``build`` and the notification.

An entry is a claim to check, not a fact: whoever acts on it scans the package
again and calls :func:`settle` with the result, which drops the ones that are
fixed or removed and keeps the rest, the hook's included. So an entry leaves
the queue when its package works, never because a rebuild was tried.

The file only repeats what a scan can find again, so an unreadable one counts
as empty.
"""
from __future__ import annotations

import tomllib
from collections.abc import Iterable, Mapping
from pathlib import Path

from sysforge import log
from sysforge.primitives import atomic_write, install_reconcile

FILE_NAME = "repair-queue.toml"

#: The reason shown for a package the hook flagged; its sentinel holds names only.
HOOK_REASON = "needs a library that is gone"

_log = log.get_logger("REPAIR")


def _load(state_dir) -> dict[str, str]:
    path = Path(state_dir) / FILE_NAME
    try:
        rows = tomllib.loads(path.read_text(encoding="utf-8")).get("queued", {})
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        _log.warn(f"{path} could not be read ({e}); treating it as empty")
        return {}
    return {str(n): str(why) for n, why in rows.items()} if isinstance(rows, dict) else {}


def _quote(text: str) -> str:
    text = "".join(c if c.isprintable() else " " for c in text)
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _save(state_dir, entries: Mapping[str, str]) -> None:
    path = Path(state_dir) / FILE_NAME
    if not entries:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = ["# Broken packages waiting for `sysforge repair` or `sysforge update`.",
             "[queued]"]
    lines += [f"{_quote(n)} = {_quote(entries[n])}" for n in sorted(entries)]
    atomic_write.write_state(path, "\n".join(lines) + "\n")


def pending(state_dir) -> dict[str, str]:
    """``{pkgname: why}`` for every package waiting for a repair."""
    return dict.fromkeys(install_reconcile.linkage_targets(), HOOK_REASON) | _load(state_dir)


def add(state_dir, broken: Mapping[str, str]) -> list[str]:
    """Queue *broken* (``{pkgname: why}``); return the names not queued before.
    Raises ``OSError`` when the state directory isn't writable."""
    entries = _load(state_dir)
    new = sorted(broken.keys() - pending(state_dir).keys())
    if any(entries.get(n) != why for n, why in broken.items()):
        _save(state_dir, entries | dict(broken))
    return new


def settle(state_dir, checked: Iterable[str], broken: Mapping[str, str]) -> None:
    """Record a re-check of *checked*, of which *broken* still are.

    The hook's flags move into the file, so its sentinel is cleared without
    losing a package this check didn't cover. Best-effort: with the file
    unwritable everything stays queued and is checked again next time.
    """
    entries = pending(state_dir)
    before = _load(state_dir)
    for name in checked:
        entries.pop(name, None)
        if name in broken:
            entries[name] = broken[name]
    try:
        if entries != before:
            _save(state_dir, entries)
    except OSError as e:
        _log.info(f"repair queue not updated: {e}")
        return
    install_reconcile.clear_linkage_sentinel()

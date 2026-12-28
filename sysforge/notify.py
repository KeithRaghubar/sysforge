# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""
notify.py — a desktop notification for the packages an upgrade broke (4.2.0-F4).

The linkage hook runs as root with no desktop session, so it only writes the
``linkage`` sentinel. The systemd user unit ``sysforge-notify.path`` watches
that file and runs this module as the logged-in user; at login
``sysforge-notify-login.service`` runs it with ``--login`` for what is still
broken. It is level 1 (§Philosophy "Levels of use"): it needs no setup and
loads none of the build code.

It only reads. Clearing the sentinel would also trigger the path unit, and a
user outside the ``sysforge`` group couldn't. For the same reason a triggered
run acts only on names in the sentinel: ``update`` and ``repair`` delete that
file while they work, which must not raise a notification.

Every package is checked again first, after any running sysforge install ends,
so an upgrade that sysforge repairs itself is never announced. With no
notification service it gives up quietly; the hook's own warning stands.

With ``notify = "prepare"`` it also starts ``sysforge-prepare.service``, which
runs ``sysforge repair --prepare`` (4.2.0-F5) and then this module with
``--prepared`` to say what came of it.
"""
from __future__ import annotations

import html
import subprocess
import sys
import time
from collections.abc import Iterable
from pathlib import Path

from sysforge.primitives import (
    build_lock, config, install_reconcile, linkage, pacman, paths, prepared_repairs, repair_queue,
    run, stage_sentinel,
)

NOTIFY_ON = "on"
NOTIFY_PREPARE = "prepare"
NOTIFY_OFF = "off"
_MODES = {m: m for m in (NOTIFY_ON, NOTIFY_PREPARE, NOTIFY_OFF)}

#: At login the notification service may start after this does.
SEND_TRIES = 12
_RETRY_SECONDS = 10
_POLL_SECONDS = 5
#: More names than this don't fit a notification.
_NAMES_SHOWN = 5


def resolve_mode(sysforge_cfg: dict) -> str:
    """``[repair] notify``: ``on`` (default), ``prepare`` or ``off``."""
    raw = (sysforge_cfg.get("repair") or {}).get("notify", NOTIFY_ON)
    if isinstance(raw, bool):
        return NOTIFY_ON if raw else NOTIFY_OFF
    return config.resolve_enum(raw, _MODES, NOTIFY_ON, key="sysforge.toml [repair].notify")


def name_list(names: Iterable[str]) -> str:
    """The names, shortened to what a notification has room for."""
    ordered = sorted(names)
    more = len(ordered) - _NAMES_SHOWN
    return ", ".join(ordered[:_NAMES_SHOWN]) + (f" and {more} more" if more > 0 else "")


def send(summary: str, body: str, *, tries: int = 1) -> bool:
    """Show a notification that stays until dismissed. ``busctl`` is part of
    systemd, so this needs no package of its own. False when none was shown."""
    # The body is markup in the desktop notification specification.
    argv = ["busctl", "--user", "--timeout=10", "call", "--",
            "org.freedesktop.Notifications", "/org/freedesktop/Notifications",
            "org.freedesktop.Notifications", "Notify", "susssasa{sv}i",
            "sysforge", "0", "dialog-warning", summary, html.escape(body, quote=False),
            "0", "1", "urgency", "y", "2", "0"]
    for attempt in range(tries):
        if attempt:
            time.sleep(_RETRY_SECONDS)
        try:
            if run.probe(argv, timeout=15).returncode == 0:
                return True
        except (OSError, subprocess.SubprocessError):
            pass
    return False


def still_broken(names: Iterable[str]) -> set[str]:
    """Which of *names* are installed and still need a missing library or symbol."""
    files = pacman.get_all_package_files()
    return set(linkage.broken_packages(set(names) & files.keys(), files_by_pkg=files,
                                       symbols=True))


def _wait_for_installs(state_dir: Path) -> None:
    while build_lock.is_held(stage_sentinel.lock_path(state_dir)):
        time.sleep(_POLL_SECONDS)


def _start_prepare() -> bool:
    try:
        return run.probe(["systemctl", "--user", "start", "--no-block", prepared_repairs.UNIT],
                         timeout=15).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _message(broken: set[str], mode: str, *, may_build: bool) -> tuple[str, str]:
    """The notification for *broken*; starts the background build when the
    mode asks for one and there is something to build."""
    command = linkage.repair_command()
    prepared = prepared_repairs.load().values()
    ready = {n for p in prepared if p.files and all(Path(f).is_file() for f in p.files)
             for n in p.installed}
    failed = {n: p.why_not for p in prepared if p.why_not for n in p.installed}
    rest = broken - ready
    if not rest:
        return (f"The repair of {name_list(broken)} is ready",
                f"An upgrade broke it. Install the repair before you reboot: {command}")
    summary, body = f"An upgrade broke {name_list(broken)}", f"Repair before you reboot: {command}"
    if mode == NOTIFY_PREPARE:
        if may_build and _start_prepare():
            body += ("\nThe repair is being built in the background; "
                     "you will be told when it is ready.")
        else:
            body += "".join(f"\n{n} was not built in the background: {failed[n]}."
                            for n in sorted(rest & failed.keys())[:_NAMES_SHOWN])
    return summary, body


def main(argv: list[str] | None = None) -> int:
    """Check, then notify. Returns 0 whatever happens short of a crash: a
    failed user unit would be one more thing for the user to look into."""
    argv = sys.argv[1:] if argv is None else argv
    login, prepared = "--login" in argv, "--prepared" in argv
    mode = resolve_mode(config.load_sysforge_toml())
    if mode == NOTIFY_OFF:
        return 0
    state_dir, _ = paths.resolve_state_dir(None, provision=False)
    names = (set(repair_queue.pending(state_dir)) if login or prepared
             else install_reconcile.linkage_targets())
    if not names:
        return 0
    _wait_for_installs(Path(state_dir))
    broken = still_broken(names)
    if not broken:
        return 0
    # A login doesn't retry what already failed; the next transaction does.
    tried = {n for p in prepared_repairs.load().values() if p.why_not for n in p.installed}
    summary, body = _message(broken, mode,
                             may_build=not prepared and not (login and broken <= tried))
    send(summary, body, tries=SEND_TRIES)
    return 0


if __name__ == "__main__":
    sys.exit(main())

# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""
bootloader.py — which bootloader this machine uses, as ``kernel.toml`` names it.

The kernel stage resolves it together with its ``--bootloader`` flag
(``pipeline/stages/kernel/config.py``); ``doctor``'s boot check needs only the
setting, and must not load every pipeline stage to read it (4.2.0-B10).
"""
from __future__ import annotations

import tomllib

from sysforge.primitives import paths

VALID_BOOTLOADERS = ("systemd-boot", "grub", "none")
DEFAULT_BOOTLOADER = "systemd-boot"


def validate(value: str, source: str) -> str:
    """*value*, or ``RuntimeError`` naming *source* when it is not a bootloader."""
    if value not in VALID_BOOTLOADERS:
        raise RuntimeError(f"[KERNEL] invalid {source} value {value!r}: "
                           f"must be one of {VALID_BOOTLOADERS}")
    return value


def configured() -> str | None:
    """``kernel.toml``'s ``bootloader`` (the default when the key is unset), or
    ``None`` when the file does not exist. Raises ``OSError``,
    ``TOMLDecodeError`` or ``RuntimeError`` for a file or value it can't use."""
    if not paths.KERNEL_PATH.exists():
        return None
    with paths.KERNEL_PATH.open("rb") as f:
        data = tomllib.load(f)
    return validate(str(data.get("bootloader", DEFAULT_BOOTLOADER)), "kernel.toml bootloader")

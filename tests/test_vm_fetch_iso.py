# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""tools/vm/fetch-iso.sh (4.0.1-DEV3) against a file:// mirror, with pacman-key
stubbed: what it keeps, what it removes and what it refuses."""
import hashlib
import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parent.parent / "tools" / "vm" / "fetch-iso.sh"


@pytest.fixture
def vm(tmp_path):
    """``(publish(date), run(signed=True), vm_dir)``."""
    mirror, vm_dir, bindir = tmp_path / "mirror", tmp_path / "vm", tmp_path / "bin"
    for d in (mirror, vm_dir, bindir):
        d.mkdir()

    def publish(date, checksum=None):
        name = f"archlinux-{date}-x86_64.iso"
        body = f"installer {date}".encode()
        (mirror / name).write_bytes(body)
        (mirror / f"{name}.sig").write_bytes(b"sig")
        digest = checksum or hashlib.sha256(body).hexdigest()
        (mirror / "sha256sums.txt").write_text(
            f"{digest}  {name}\n{digest}  archlinux-x86_64.iso\n"
            f"{'0' * 64}  archlinux-bootstrap-{date}-x86_64.tar.zst\n")
        return name

    def run(signed=True):
        key = bindir / "pacman-key"
        key.write_text(f'#!/bin/sh\n[ "$1" = --verify ] && [ -f "$2" ] && [ -f "$3" ] || exit 9\n'
                       f"exit {0 if signed else 1}\n")
        key.chmod(0o755)
        env = {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}",
               "SYSFORGE_VM_DIR": str(vm_dir), "VM_ISO_MIRROR": f"file://{mirror}/"}
        return subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True,
                              text=True, check=False)
    return publish, run, vm_dir


def _isos(vm_dir):
    return sorted(p.name for p in vm_dir.glob("*.iso"))


def test_a_new_release_replaces_the_one_fetched_before(vm):
    publish, run, vm_dir = vm
    old = publish("2026.11.01")
    assert run().returncode == 0
    assert _isos(vm_dir) == [old]

    again = run()
    assert again.returncode == 0
    assert "is the current release" in again.stdout and "Downloading" not in again.stdout

    new = publish("2026.12.01")
    proc = run()
    assert proc.returncode == 0, proc.stderr
    assert _isos(vm_dir) == [new]
    assert f"Removed the older {old}" in proc.stdout


@pytest.mark.parametrize(("checksum", "signed", "why"), [
    ("f" * 64, True, "does not match the mirror's checksum"),
    (None, False, "no valid signature"),
])
def test_an_iso_that_fails_a_check_is_not_kept(vm, checksum, signed, why):
    publish, run, vm_dir = vm
    old = publish("2026.11.01")
    run()
    publish("2026.12.01", checksum=checksum)
    proc = run(signed=signed)
    assert proc.returncode == 1 and why in proc.stderr
    assert _isos(vm_dir) == [old]
    assert not list(vm_dir.glob(".fetch-iso.*"))


def test_an_iso_placed_by_hand_stops_it_before_the_download(vm):
    publish, run, vm_dir = vm
    publish("2026.12.01")
    (vm_dir / "archlinux.iso").write_text("mine")
    proc = run()
    assert proc.returncode == 1
    assert "archlinux.iso" in proc.stderr and "Downloading" not in proc.stdout
    assert (vm_dir / "archlinux.iso").read_text() == "mine"


def test_a_mirror_without_an_iso_is_an_error(vm):
    _, run, vm_dir = vm
    proc = run()
    assert proc.returncode == 1 and "could not read" in proc.stderr
    assert _isos(vm_dir) == []

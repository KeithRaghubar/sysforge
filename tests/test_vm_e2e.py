"""`make vm-e2e` starts from a VM without sysforge (4.0.1-DEV9).

The VM image can have either flavor installed. `makepkg -si --noconfirm` answers
no to replacing the other one, so the run failed before its first scenario.
pacman, the package list and the paths are the VM's, so the script itself is
checked by running the tier; here, only the order and the name match.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
VM = ROOT / "tools" / "vm"


def test_reset_runs_before_the_scenarios() -> None:
    text = (VM / "e2e.sh").read_text()
    assert re.search(
        r"^\s*\"bash /root/sysforge/tools/vm/reset-sysforge\.sh &&\s*"
        r"bash /root/sysforge/tools/e2e/run\.sh --here",
        text,
        re.M,
    )


def _removed(tmp_path: Path, installed: str) -> str:
    """The `pacman -R` arguments the reset issues with INSTALLED on the system."""
    log = tmp_path / "log"
    log.touch()
    pacman = tmp_path / "pacman"
    pacman.write_text(
        "#!/usr/bin/env bash\n"
        f'if [[ $1 == -Qq ]]; then printf "%s\\n" {installed}; else echo "$*" >> "{log}"; fi\n'
    )
    # The real one deletes /etc/sysforge: never let the test reach it.
    rm = tmp_path / "rm"
    rm.write_text("#!/usr/bin/env bash\n")
    for stub in (pacman, rm):
        stub.chmod(0o755)
    subprocess.run(
        ["bash", str(VM / "reset-sysforge.sh")],
        check=True,
        capture_output=True,
        env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"},
    )
    return log.read_text().strip()


def test_reset_removes_either_flavor(tmp_path: Path) -> None:
    assert _removed(tmp_path, "git sysforge zsh") == "-Rn --noconfirm sysforge"
    (tmp_path / "log").unlink()
    assert _removed(tmp_path, "git sysforge-git zsh") == "-Rn --noconfirm sysforge-git"


def test_reset_without_sysforge_removes_nothing(tmp_path: Path) -> None:
    assert _removed(tmp_path, "git sysforge-extras zsh") == ""

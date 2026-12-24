#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""Snapshot which packages the Arch PKGBUILDs sysforge handles produce
(4.1.0-DEV3).

    python tools/repo_layout.py --write    (make repo-layout)

``tests/test_repo_layout.py`` compares ``tests/data/repo_layout.json`` with the
sync databases pacman last downloaded, so a split, merge or removal upstream
fails the suite after the first ``pacman -Sy`` that brings it. A name list alone
would miss a split: when clang 23.1.3-4 split out ``clang-libs``, every old name
still existed.

Reads ``/var/lib/pacman/sync`` directly: no network, no pacman process. Only the
official repos count; a derivative's own repos are ignored.
"""
import json
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

SYNC_DIR = Path("/var/lib/pacman/sync")
REPOS = ("core", "extra", "multilib")
SNAPSHOT = Path(__file__).resolve().parent.parent / "tests/data/repo_layout.json"

# The pkgbases whose exact member list sysforge depends on: it patches, builds,
# version-locks or hooks them as a set.
WATCHED = {
    "core": ("gcc", "linux", "linux-lts"),
    "extra": ("llvm", "spirv-llvm-translator", "mesa", "nvidia-open",
              "nvidia-utils", "rust", "linux-zen", "linux-hardened"),
    "multilib": ("lib32-llvm", "lib32-clang", "lib32-spirv-llvm-translator",
                 "lib32-mesa", "multilib-devel"),
}


@dataclass
class Layout:
    repos: set = field(default_factory=set)      # the REPOS with a sync DB
    names: set = field(default_factory=set)      # pkgnames
    groups: set = field(default_factory=set)
    provides: set = field(default_factory=set)   # unversioned
    members: dict = field(default_factory=dict)  # (repo, pkgbase) -> {pkgname}


def read(sync_dir: Path = SYNC_DIR) -> Layout:
    layout = Layout()
    for repo in REPOS:
        db = sync_dir / f"{repo}.db"
        if not db.is_file():
            continue
        layout.repos.add(repo)
        text = subprocess.run(["bsdtar", "-xOf", str(db), "*/desc"], check=True,
                              capture_output=True, text=True).stdout
        # %FILENAME% opens every entry.
        for entry in text.split("%FILENAME%\n")[1:]:
            fields = {}
            for block in entry.split("\n\n"):
                key, _, body = block.strip().partition("\n")
                fields[key] = body.split("\n")
            name = fields["%NAME%"][0]
            base = fields.get("%BASE%", [name])[0]
            layout.names.add(name)
            layout.groups.update(fields.get("%GROUPS%", ()))
            layout.provides.update(p.partition("=")[0] for p in fields.get("%PROVIDES%", ()))
            layout.members.setdefault((repo, base), set()).add(name)
    return layout


def watched(layout: Layout) -> dict:
    """``{"repo/pkgbase": [members]}`` for every watched pkgbase whose repo has a DB."""
    return {f"{repo}/{base}": sorted(layout.members.get((repo, base), ()))
            for repo, bases in WATCHED.items() if repo in layout.repos
            for base in bases}


def main(argv: list) -> int:
    if argv != ["--write"]:
        print("usage: repo_layout.py --write", file=sys.stderr)
        return 2
    layout = read()
    if missing := set(REPOS) - layout.repos:
        print(f"no sync database for {', '.join(sorted(missing))}: enable the repo and "
              "run pacman -Sy, or the snapshot would lose its packages", file=sys.stderr)
        return 1
    SNAPSHOT.write_text(json.dumps(watched(layout), indent=2) + "\n", encoding="utf-8")
    print(f"wrote {SNAPSHOT}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

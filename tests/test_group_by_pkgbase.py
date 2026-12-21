"""4.1.0-B8: a pkgbase's representative entry is a member's source-built
record when one has it, whatever order the members come in."""
import pytest

from sysforge.primitives.build_state import group_by_pkgbase

RECORD = {"pkgbase": "e2e-hello", "build_mode": "source_built",
          "pkgbuild_dir": "/home/demo/e2e/e2e-hello"}
# What update_assemble gives a member with no source-built record.
STAND_IN = {"pkgbase": "e2e-hello", "pkgbuild_dir": "/home/demo/src/e2e-hello"}


@pytest.mark.parametrize("order", [
    ["e2e-hello", "e2e-hello-debug"],
    ["e2e-hello-debug", "e2e-hello"],
])
def test_the_record_wins_in_either_order(order):
    """update iterates a set: the stand-in came first on some runs, and its
    directory (which does not exist) made update skip the package."""
    members = {"e2e-hello": RECORD, "e2e-hello-debug": STAND_IN}
    packages = {name: members[name] for name in order}
    pkgbase_map, pkgbase_entry = group_by_pkgbase(packages)
    assert pkgbase_entry["e2e-hello"]["pkgbuild_dir"] == "/home/demo/e2e/e2e-hello"
    assert sorted(pkgbase_map["e2e-hello"]) == ["e2e-hello", "e2e-hello-debug"]


def test_a_pacman_marker_does_not_outrank_a_stand_in():
    marker = {"pkgbase": "e2e-hello", "build_mode": "pacman", "pkgbuild_dir": ""}
    _, entry = group_by_pkgbase({"a": STAND_IN, "b": marker})
    assert entry["e2e-hello"] is STAND_IN


def test_with_no_record_the_first_member_still_wins():
    other = {"pkgbase": "e2e-hello", "pkgbuild_dir": "/elsewhere"}
    _, entry = group_by_pkgbase({"a": STAND_IN, "b": other})
    assert entry["e2e-hello"] is STAND_IN

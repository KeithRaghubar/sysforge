# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""The recordings and diagrams in docs/assets/ (4.2.0-DOC2, 4.1.0-DOC3).

Each scenario has a tape, the recording made from it and a diagram; the
diagrams match what diagrams.toml says, and all of them are used somewhere.
"""
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import diagrams  # noqa: E402

ASSETS = ROOT / "docs" / "assets"
CHARTS = diagrams.load()
DRAWN = {n: c for n, c in CHARTS.items() if "title" in c}
PAGES = [ROOT / "README.md", *sorted((ROOT / "docs").glob("guides/*.md")),
         *sorted((ROOT / "docs").glob("concepts/*.md"))]

NO_RECORDING = {
    "kernel": "installs a kernel, which a container can't boot; the build takes an hour",
    "fresh-install": "partitions a disk from the Arch ISO and reboots",
    "pgo": "its middle step is days of normal use",
    "pgo-kernel": "boots kernels, which a container can't; its middle step is normal use",
    "sandbox": "the build container can't be started inside the recording's container",
    "loop": "the overview: quickstart and repair record what it shows",
}


def _names(suffix: str) -> set[str]:
    return {p.stem for p in ASSETS.glob(f"*{suffix}")}


def test_every_scenario_is_a_complete_set():
    scenarios = _names(".tape") | _names(".gif") | _names(".svg")
    assert NO_RECORDING.keys() <= scenarios
    missing = [f"{name}{suffix}" for name in sorted(scenarios)
               for suffix in (".svg", *(() if name in NO_RECORDING else (".tape", ".gif")))
               if not (ASSETS / f"{name}{suffix}").is_file()]
    assert not missing
    assert not NO_RECORDING.keys() & (_names(".tape") | _names(".gif"))


@pytest.mark.parametrize("name", sorted(DRAWN))
def test_the_svg_matches_its_description(name):
    assert (ASSETS / f"{name}.svg").read_text(encoding="utf-8") == diagrams.render(DRAWN[name]), \
        "run `make diagrams`"


@pytest.mark.parametrize("path", sorted(ASSETS.glob("*.svg")), ids=lambda p: p.stem)
def test_an_svg_has_a_title_and_a_description(path):
    """A reader who can't see it gets these, and nothing without them."""
    text = path.read_text(encoding="utf-8")
    for tag in ("title", "desc"):
        assert re.search(rf"<{tag} id=\"\w+\">[^<]+</{tag}>", text), f"no <{tag}>"
    assert 'role="img"' in text


@pytest.mark.parametrize("name", sorted(_names(".tape")))
def test_a_tape_records_its_own_scenario_with_steps(name):
    tape = (ASSETS / f"{name}.tape").read_text(encoding="utf-8")
    assert f"Output docs/assets/{name}.gif\n" in tape
    assert CHARTS[name]["strip"]
    assert name in ("quickstart", "repo-build") or \
        re.search(rf"^    {name}\)$", (ROOT / "tools/demo/stage.sh").read_text(), re.M)


def test_every_picture_is_on_a_page_with_alt_text():
    shown = {}
    for page in PAGES:
        for alt, name in re.findall(r"!\[([^\]]*)\]\((?:\.\./|docs/)assets/([^)]+)\)",
                                    page.read_text(encoding="utf-8")):
            shown[name] = alt
    assert set(shown) == {p.name for p in ASSETS.iterdir() if p.suffix in (".gif", ".svg")}
    assert all(len(alt) > 40 for alt in shown.values())


def test_no_page_has_a_mermaid_chart():
    """GitHub themes those by itself, so they look nothing like the rest."""
    assert not [p.name for p in PAGES if "```mermaid" in p.read_text(encoding="utf-8")]


def test_a_word_too_long_for_its_box_is_refused():
    with pytest.raises(SystemExit, match="wider than its box"):
        diagrams.wrap("x" * 80, 200, 16, 0.6)

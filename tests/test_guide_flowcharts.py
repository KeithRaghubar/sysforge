# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""Each guide flowchart has a title and a description (4.1.0-DOC3).

GitHub renders a ```mermaid block as an SVG and takes its accessible name and
description from ``accTitle`` and ``accDescr``; without them a screen reader
gets nothing.
"""
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
CHARTS = [(p, block) for p in sorted((ROOT / "docs" / "guides").glob("*.md"))
          for block in re.findall(r"^```mermaid\n(.*?)^```$", p.read_text(encoding="utf-8"),
                                  re.M | re.S)]


def test_the_guides_have_charts():
    assert {p.stem for p, _ in CHARTS} == {
        "commands", "drift", "fresh-install", "getting-started", "kernel",
        "what-sysforge-touches"}


@pytest.mark.parametrize("path, block", CHARTS, ids=lambda v: getattr(v, "stem", ""))
def test_chart_has_a_title_and_a_description(path, block):
    for key in ("accTitle", "accDescr"):
        assert re.search(rf"^    {key}: \S", block, re.M), f"{path.name}: no {key}"

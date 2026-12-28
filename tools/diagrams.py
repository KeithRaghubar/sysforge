#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""diagrams.py -- draw the flowcharts in docs/assets/ from docs/assets/diagrams.toml.

Usage: diagrams.py [--check]

The TOML says what the steps are; this places them, so changing a step means
editing one line and running `make diagrams`. The colours and fonts are those of
the hand-drawn loop.svg and symbols.svg. ``--check`` writes nothing and fails
when a committed SVG differs from what its description gives.

A chart is one of two shapes:

  steps    a column of boxes joined top to bottom. A step may have a `side`
           box to its right (`label` names the arrow to it), and a side box may
           lead `back` to the next step, or `down` to a side box further on.
           A step whose `side` is only a name points at that later side box.
  choices  rows of "this situation -> this command -> this result".

`kind` colours a box: question (blue border), command (blue, monospace),
stop (red border), done (green border).
"""
from __future__ import annotations

import argparse
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path
from xml.sax.saxutils import escape, quoteattr

ASSETS = Path(__file__).resolve().parent.parent / "docs" / "assets"

WIDTH, MARGIN = 1000, 36
GROUND, BOX, BORDER = "#0d1117", "#161b22", "#30363d"
TEXT, DETAIL, LINE = "#f0f6fc", "#b1bac4", "#8b949e"
BLUE, GREEN, RED = "#58a6ff", "#3fb950", "#f85149"
SANS = "ui-sans-serif, -apple-system, 'Segoe UI', 'Noto Sans', Helvetica, Arial, sans-serif"
MONO = "ui-monospace, 'SF Mono', Menlo, Consolas, monospace"

TITLE_PX, DETAIL_PX, COMMAND_PX, LABEL_PX = 18, 16, 16, 15
LINE_H, PAD_Y, GAP = 23, 16, 44
# The space a character takes, as a share of the font size: a little more than
# the fonts above need, so text fits whichever of them a reader has.
SANS_EM, MONO_EM = 0.54, 0.61

STROKE = {"question": BLUE, "command": BORDER, "stop": RED, "done": GREEN, "": BORDER}


@dataclass
class Box:
    x: float
    y: float
    w: float
    title: list[str]
    detail: list[str]
    kind: str = ""

    @property
    def h(self) -> float:
        return 2 * PAD_Y + LINE_H * (len(self.title) + len(self.detail)) - 4

    @property
    def cx(self) -> float:
        return self.x + self.w / 2

    @property
    def cy(self) -> float:
        return self.y + self.h / 2

    @property
    def bottom(self) -> float:
        return self.y + self.h

    def svg(self) -> str:
        out = [f'<rect x="{self.x:g}" y="{self.y:g}" width="{self.w:g}" height="{self.h:g}" '
               f'rx="8" fill="{BOX}" stroke="{STROKE[self.kind]}" stroke-width="1.5"/>']
        y = self.y + PAD_Y + 14
        command = self.kind == "command"
        for line in self.title:
            out.append(_text(self.cx, y, line, BLUE if command else TEXT,
                             COMMAND_PX if command else TITLE_PX, bold=True, mono=command))
            y += LINE_H
        for line in self.detail:
            out.append(_text(self.cx, y, line, DETAIL, DETAIL_PX))
            y += LINE_H
        return "\n  ".join(out)


def _text(x: float, y: float, s: str, fill: str, px: int, *, bold: bool = False,
          mono: bool = False, anchor: str = "middle") -> str:
    extra = ' font-weight="600"' if bold else ""
    extra += f' font-family="{MONO}"' if mono else ""
    return (f'<text x="{x:g}" y="{y:g}" fill="{fill}" font-size="{px}" '
            f'text-anchor="{anchor}"{extra}>{escape(s)}</text>')


def wrap(text: str, width: float, px: int, em: float) -> list[str]:
    """*text* in lines no wider than *width*, broken evenly at spaces."""
    room = int(width / (px * em))
    words = text.split()
    if any(len(w) > room for w in words):
        raise SystemExit(f"diagrams: a word in {text!r} is wider than its box")

    def fill(limit: int) -> list[str]:
        lines = [words[0]]
        for w in words[1:]:
            if len(lines[-1]) + 1 + len(w) <= limit:
                lines[-1] += " " + w
            else:
                lines.append(w)
        return lines
    if not words:
        return []
    best = fill(room)
    for limit in range(room, max(map(len, words)) - 1, -1):
        lines = fill(limit)
        if len(lines) > len(best):
            break
        best = lines
    return best


def _box(spec: dict, x: float, y: float, w: float) -> Box:
    kind = spec.get("kind", "")
    px, em = (COMMAND_PX, MONO_EM) if kind == "command" else (TITLE_PX, SANS_EM)
    return Box(x, y, w, wrap(spec["text"], w - 24, px, em),
               wrap(spec.get("detail", ""), w - 24, DETAIL_PX, SANS_EM), kind)


def _arrow(points: str) -> str:
    return f'<path d="{points}" stroke="{LINE}" stroke-width="2" fill="none" marker-end="url(#a)"/>'


def _label(x: float, y: float, s: str, anchor: str = "start") -> str:
    return _text(x, y, s, DETAIL, LABEL_PX, anchor=anchor)


def draw_steps(chart: dict) -> tuple[list[str], float]:
    steps = chart["step"]
    has_side = any("side" in s for s in steps)
    main_w, side_w = (450, 356) if has_side else (560, 0)
    main_x = MARGIN if has_side else (WIDTH - main_w) / 2
    side_x = WIDTH - MARGIN - side_w

    boxes: list[Box] = []
    sides: dict[str, Box] = {}
    side_of: dict[int, dict] = {}
    y = float(MARGIN)
    for i, step in enumerate(steps):
        box = _box(step, main_x, y, main_w)
        height = box.h
        if isinstance(step.get("side"), dict):
            side = _box(step["side"], side_x, y, side_w)
            height = max(height, side.h)
            side.y = y + (height - side.h) / 2
            sides[step["side"].get("id", f"#{i}")] = side
            side_of[i] = step["side"]
        box.y = y + (height - box.h) / 2
        boxes.append(box)
        y += height + GAP

    out: list[str] = []
    for i, (step, box) in enumerate(zip(steps, boxes, strict=True)):
        if i + 1 < len(boxes):
            below = boxes[i + 1]
            out.append(_arrow(f"M{box.cx:g} {box.bottom + 2:g}V{below.y - 3:g}"))
            if "next" in step:
                out.append(_label(box.cx + 12, below.y - GAP / 2 + 2, step["next"]))
        if "side" not in step:
            continue
        label = step.get("label", "")
        mid = (box.x + box.w + side_x) / 2
        if isinstance(step["side"], str):
            target = sides[step["side"]]
            out.append(_arrow(f"M{box.x + box.w + 2:g} {box.cy:g}H{target.cx:g}V{target.y - 3:g}"))
        else:
            out.append(_arrow(f"M{box.x + box.w + 2:g} {box.cy:g}H{side_x - 3:g}"))
        if label:
            out.append(_label(mid, box.cy - 9, label, "middle"))
        if i not in side_of:
            continue
        spec, side = side_of[i], sides[step["side"].get("id", f"#{i}")]
        if "back" in spec:
            below = boxes[i + 1]
            turn, x0, x1 = below.y - GAP / 2, side.x + 70, below.x + below.w - 60
            out.append(_arrow(f"M{x0:g} {side.bottom + 2:g}V{turn:g}H{x1:g}V{below.y - 3:g}"))
            if spec["back"]:
                out.append(_label(x1 + 14, turn - 6, spec["back"]))
        if "down" in spec:
            target = sides[spec["down"]]
            out.append(_arrow(f"M{side.cx:g} {side.bottom + 2:g}V{target.y - 3:g}"))
            if spec.get("down_label"):
                out.append(_label(side.cx + 12, side.bottom + 28, spec["down_label"]))
    out += [b.svg() for b in (*boxes, *sides.values())]
    return out, y - GAP + MARGIN


def draw_choices(chart: dict) -> tuple[list[str], float]:
    gap = 36
    w = (WIDTH - 2 * MARGIN - 2 * gap) / 3
    out: list[str] = []
    y = float(MARGIN)
    if "columns" in chart:
        for i, head in enumerate(chart["columns"]):
            out.append(_text(MARGIN + i * (w + gap), y + 10, head, DETAIL, DETAIL_PX,
                             bold=True, anchor="start"))
        y += 28
    for row in chart["choice"]:
        cells = [_box({"text": row["when"]}, 0, 0, w),
                 _box({"text": row["run"], "kind": "command", "detail": row.get("detail", "")},
                      0, 0, w),
                 _box({"text": "", "detail": row["gives"]}, 0, 0, w)]
        height = max(c.h for c in cells)
        for i, cell in enumerate(cells):
            cell.x, cell.y = MARGIN + i * (w + gap), y + (height - cell.h) / 2
        mid = y + height / 2
        for left, right in zip(cells, cells[1:], strict=False):
            out.append(_arrow(f"M{left.x + w + 2:g} {mid:g}H{right.x - 3:g}"))
        out += [c.svg() for c in cells]
        y += height + 22
    return out, y - 22 + MARGIN


_MARKER = ('<marker id="a" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" '
           f'markerHeight="7" orient="auto"><path d="M0 0L10 5L0 10z" fill="{LINE}"/></marker>')


def render(chart: dict) -> str:
    body, height = (draw_choices if "choice" in chart else draw_steps)(chart)
    lines = "\n  ".join(body)
    return f"""\
<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {WIDTH} {height:g}" width="{WIDTH}" \
height="{height:g}" role="img" aria-labelledby="t d" font-family={quoteattr(SANS)}>
  <!-- Generated by `make diagrams` from diagrams.toml: edit that. -->
  <title id="t">{escape(chart["title"])}</title>
  <desc id="d">{escape(chart["desc"])}</desc>
  <defs>
    {_MARKER}
  </defs>
  <rect x="1" y="1" width="{WIDTH - 2}" height="{height - 2:g}" rx="12" fill="{GROUND}" \
stroke="{BORDER}" stroke-width="2"/>
  {lines}
</svg>
"""


def render_strip(steps: list[str], active: int, width: int) -> str:
    """The steps of a recording in one row, *active* (from 0) highlighted."""
    gap, height = 34, 92
    w = (width - 2 * 24 - gap * (len(steps) - 1)) / len(steps)
    out = []
    for i, step in enumerate(steps):
        x, on = 24 + i * (w + gap), i == active
        out.append(f'<rect x="{x:g}" y="18" width="{w:g}" height="56" rx="8" '
                   f'fill="{"#1f6feb" if on else BOX}" stroke="{BLUE if on else BORDER}" '
                   'stroke-width="1.5"/>')
        lines = wrap(step, w - 20, TITLE_PX, SANS_EM)
        for n, line in enumerate(lines):
            y = 52 - (len(lines) - 1) * 11 + n * 22
            out.append(_text(x + w / 2, y, line, "#ffffff" if on else DETAIL, TITLE_PX, bold=on))
        if i:
            out.append(_arrow(f"M{x - gap + 3:g} 46H{x - 4:g}"))
    body = "\n  ".join(out)
    return f"""\
<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" width="{width}" \
height="{height}" font-family={quoteattr(SANS)}>
  <defs>{_MARKER}</defs>
  <rect width="{width}" height="{height}" fill="#101216"/>
  {body}
</svg>
"""


def load() -> dict[str, dict]:
    return tomllib.loads((ASSETS / "diagrams.toml").read_text(encoding="utf-8"))["chart"]


def main() -> int:
    ap = argparse.ArgumentParser(description="Draw docs/assets/*.svg from diagrams.toml.")
    ap.add_argument("--check", action="store_true", help="only report SVGs that are out of date")
    check = ap.parse_args().check
    stale = []
    for name, chart in load().items():
        if "title" not in chart:
            continue  # hand-drawn: only its recording's steps are listed
        path, svg = ASSETS / f"{name}.svg", render(chart)
        if path.is_file() and path.read_text(encoding="utf-8") == svg:
            continue
        stale.append(path.name)
        if not check:
            path.write_text(svg, encoding="utf-8")
    if check and stale:
        print(f"diagrams: out of date, run `make diagrams`: {', '.join(stale)}", file=sys.stderr)
        return 1
    print(f"diagrams: {'wrote ' + ', '.join(stale) if stale else 'up to date'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

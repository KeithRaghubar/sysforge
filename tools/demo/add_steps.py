#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""add_steps.py -- put a recording's steps above it, the running one highlighted.

Usage: add_steps.py NAME FRAMES_DIR GIF OUT

vhs records only the terminal, and a tape waits for real commands, so when a
step starts is known only from the recording. stage.sh marks each prompt with
a background that counts the finished commands; this looks for those colours in
the frames vhs saved, and a step starts when something is typed after its
prompt, so the last output stays under the step that printed it. It draws the
strip of steps (`strip` in diagrams.toml) once per step and stacks it on the
GIF. Fails when the marks and the steps disagree.
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from diagrams import load, render_strip  # noqa: E402

FPS = 20
GROUND = bytes((16, 18, 22))  # the theme's background


def mark(step: int) -> bytes:
    """Part of the top row of the prompt cell stage.sh marks once *step*
    commands have finished."""
    return bytes((16, 18, 26 + 2 * step)) * 6


def _typed(frame: bytes, width: int, step: int) -> bool:
    """Whether a command follows the prompt marked *step*."""
    at = frame.find(mark(step))
    if at < 0:
        return False
    # *at* is the top left corner of the marked cell, which is blank and about
    # 10 by 19 pixels at the tapes' font size. The command starts in the next.
    stride = width * 3
    return any(frame[line + 12 * 3:line + 28 * 3] != GROUND * 16
               for line in range(at + stride, at + 16 * stride, stride))


def step_starts(frames: Path, steps: int) -> tuple[list[int], int]:
    """(the frame each step's command is typed in, the number of frames)."""
    names = sorted(frames.glob("frame-text-*.png"))
    width, height = (int(n) for n in subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "stream=width,height", "-of", "csv=p=0",
         str(names[0])], check=True, capture_output=True, text=True).stdout.strip().split(","))
    starts, count, finished, size = [0], 0, 0, width * height * 3
    with subprocess.Popen(
            ["ffmpeg", "-v", "error", "-pattern_type", "glob", "-i", f"{frames}/frame-text-*.png",
             "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], stdout=subprocess.PIPE) as proc:
        while proc.stdout and len(frame := proc.stdout.read(size)) == size:
            if _typed(frame, width, len(starts)):
                starts.append(count)
            finished = max(finished, len(starts) - (mark(len(starts)) not in frame))
            count += 1
    if len(starts) != steps or finished != steps:
        raise SystemExit(f"add_steps: {steps} steps, but {len(starts)} command(s) were typed "
                         f"and {finished} finished")
    return starts, count


def main() -> int:
    name, frames, gif, out = sys.argv[1], Path(sys.argv[2]), sys.argv[3], sys.argv[4]
    steps = load().get(name, {}).get("strip")
    if not steps:
        shutil.copyfile(gif, out)
        return 0
    width = int(subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "stream=width", "-of", "csv=p=0", gif],
        check=True, capture_output=True, text=True).stdout.strip())
    starts, count = step_starts(frames, len(steps))
    with tempfile.TemporaryDirectory(prefix="sysforge-steps-") as tmp:
        lines = []
        for i, (start, end) in enumerate(zip(starts, [*starts[1:], count], strict=True)):
            svg, png = Path(tmp, f"{i}.svg"), Path(tmp, f"{i}.png")
            svg.write_text(render_strip(steps, i, width), encoding="utf-8")
            subprocess.run(["rsvg-convert", "-o", str(png), str(svg)], check=True)
            lines += [f"file '{png}'", f"duration {(end - start) / FPS}"]
        listing = Path(tmp, "strips.txt")
        listing.write_text("\n".join([*lines, lines[-2]]) + "\n", encoding="utf-8")
        subprocess.run(
            ["ffmpeg", "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", str(listing),
             "-i", gif, "-filter_complex",
             f"[0:v]fps={FPS},format=rgb24[s];[1:v]fps={FPS},format=rgb24[g];"
             "[s][g]vstack=shortest=1,split[a][b];[a]palettegen=stats_mode=full[p];"
             "[b][p]paletteuse=dither=none:diff_mode=rectangle", out], check=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())

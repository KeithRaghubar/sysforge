# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""
pty_runner.py — run a subprocess attached to a pseudo-terminal.

Allocates a pty for the child's stdout+stderr so tools that gate live UI on
isatty() (cargo, configure scripts with spinners) emit their progress
animation. Reads raw bytes from the pty master in the parent and:

  - forwards them to sys.stdout.buffer when forward_bytes=True (so \\r-based
    progress redraws render live) — verbatim, except that terminal queries
    and title-sets are dropped when the child does not own the real stdin
    (see _TerminalQueryFilter), and
  - decodes + splits on \\n and delivers each clean line to line_callback,
    regardless of forward_bytes.

Line splitting is on \\n only: cargo's progress bar uses \\r to redraw the
current row in place, so treating \\r as a line boundary would deliver
every redraw as a separate "line". rstrip("\\r") strips redraw remnants
before invoking line_callback.

Heartbeat: when idle_callback is set, the runner uses select() to wake up
every idle_timeout_s seconds. If no line has been delivered in that window,
idle_callback is invoked with either the most recent \\r-overwritten buffer
segment (so tools like ninja that redraw a status line in place still report
progress) or None (the child is producing no output at all). The buffer is
not consumed by idle_callback — subsequent \\n still delivers the original
inter-newline content unchanged to line_callback.

Progress bar: while forwarding raw bytes the runner is the bar's scheduled
painter (3.3.0-F2). It enters ``progress_hooks.hooks().forwarding_output()``
so the display's ticker stands down, and calls ``refresh()`` at most every
``_REFRESH_S`` — only when ``_StreamBoundary`` says the forwarded stream sits
between escape sequences and UTF-8 characters, so a bar frame can never land
inside one.

Public API:
    run_with_pty(cmd, *, cwd, env, line_callback, forward_bytes,
                 preexec_fn=None, idle_callback=None, idle_timeout_s=30.0,
                 reserve_bottom_rows=0, interactive=False,
                 on_screen_released=None, prompt_re=None) -> int
"""
import codecs
import contextlib
import errno
import fcntl
import os
import pty
import re
import select
import shutil
import signal
import struct
import subprocess
import sys
import termios
import threading
import time
import tty
from pathlib import Path
from typing import Callable, Optional

from sysforge.primitives import progress_hooks
from sysforge.primitives.resource_guard import lift_for_child

# Terminal escape sequences a pty child may embed in its output. Because the
# child sees a tty, compilers emit SGR colors, erase-line (CSI K), and OSC-8
# hyperlinks even in "non-interactive" builds — GCC >= 16 wraps quoted option
# names in OSC-8 links, splitting the visible text mid-token. Order matters:
# OSC must precede the bare two-byte branch (ESC ] would otherwise match it).
#
# The nF branch is not optional decoration: makepkg's message helpers close
# every line with ``ESC ( B`` (designate ASCII into G0) alongside the SGR
# reset. Its second byte is an *intermediate* (0x20-0x2F), which none of the
# other three branches accept, so the sequence used to survive whole — and
# because ESC does not print, what reached the terminal and the log was a bare
# ``(B`` glued to the text (3.2.0-B8).
_ANSI_ESCAPE_RE = re.compile(
    r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?"  # OSC (hyperlinks, titles), BEL/ST-terminated
    r"|\x1b\[[0-9;:?]*[ -/]*[@-~]"         # CSI (SGR colors, erase-line K)
    r"|\x1b[ -/]+[0-~]"                     # nF (charset designation, e.g. ESC ( B)
    r"|\x1b[@-Z\\-_]"                      # remaining two-byte C1 escapes
)


def strip_ansi(text: str) -> str:
    """Remove ANSI/OSC terminal escape sequences from *text*.

    Use this before substring-matching pty-captured output: escape bytes can
    sit inside the token being matched (e.g. GCC's OSC-8-hyperlinked
    ``'-flto='``), so patterns must run against the visible text only.
    """
    return _ANSI_ESCAPE_RE.sub("", text)


# Reply-soliciting sequences a child may write toward the terminal, plus the
# window/icon title sets that ride alongside them (3.2.0-B17).
#
# These are only filtered on the forwarded byte stream, and only when we have
# taken the real stdin away from the child (see ``reserve_bottom_rows`` below).
# ``systemd-nspawn`` opens every container by asking the terminal for its
# background colour (``ESC ] 11 ; ? ST``) and pushing a title. Forwarded
# verbatim, the *real* terminal answers on sysforge's fd 0 — which nobody
# reads, because the asker was handed our pty slave instead. The reply then
# sits in the tty input queue until the line discipline echoes it back with
# ECHOCTL, printing a literal ``^[]11;rgb:1b1b/1b1b/1b1b^[\`` into the build
# output. Dropping the question is what stops the answer.
#
# A terminator is *required* in every branch: a chunk boundary can land
# mid-sequence, and matching a prefix would drop the head while letting the
# tail through as garbage. Incomplete sequences are held instead (see
# ``_PENDING_TAIL_RE``).
_TERMINAL_QUERY_RE = re.compile(
    rb"\x1b\][0-9;]*\?(?:\x07|\x1b\\)"          # OSC colour/palette query
    rb"|\x1b\][012];[^\x07\x1b]*(?:\x07|\x1b\\)"  # OSC window/icon title
    rb"|\x1b\[[0-9;?>]*[tnc]"                     # CSI window ops, DSR, DA
)

# A trailing run that could still grow into one of the above: a lone ESC, an
# OSC whose terminator has not arrived, or a CSI whose final byte has not.
_PENDING_TAIL_RE = re.compile(
    rb"\x1b$"
    rb"|\x1b\][^\x07\x1b]*\x1b?$"
    rb"|\x1b\[[0-9;?>]*$"
)

# Ceiling on held-back bytes. Holding is normally sub-millisecond (the next
# read completes the sequence), but a child that opens an OSC and never
# terminates it must not stall the live progress animation forever — past this
# the pending run is released verbatim, unfiltered.
_MAX_PENDING = 4096

# How much of the unfinished last line ``prompt_re`` is matched against: a
# prompt ends the line, and progress redraws can make the line itself long.
_PROMPT_TAIL = 512


class _TerminalQueryFilter:
    """Drop terminal queries/title-sets from a byte stream, across chunks.

    ``os.read`` boundaries fall wherever the kernel puts them, so a sequence
    can arrive split at any byte. ``feed`` returns what is safe to forward now
    and retains any partial trailing sequence; ``flush`` releases whatever is
    still held, so the filter never loses bytes.
    """

    def __init__(self) -> None:
        self._pending = b""

    def feed(self, chunk: bytes) -> bytes:
        data = self._pending + chunk
        self._pending = b""
        data = _TERMINAL_QUERY_RE.sub(b"", data)
        m = _PENDING_TAIL_RE.search(data)
        if m and len(data) - m.start() <= _MAX_PENDING:
            self._pending = data[m.start():]
            data = data[:m.start()]
        return data

    def flush(self) -> bytes:
        out, self._pending = self._pending, b""
        return out


# A cargo progress frame, ANSI-stripped: `    Building [====>   ] 12/431: a, b`
# (or `Cleaning`, `Downloading`, ...): an indented status word, then the bar.
_CARGO_FRAME_RE = re.compile(r" +[A-Z][a-z]+ \[")
# What the start of a line may look like while it could still become one.
_CARGO_FRAME_PREFIX_RE = re.compile(r" *(?:[A-Z][a-z]*(?: \[?)?)?")
# An escape sequence cut off at the end of what has arrived so far.
_PARTIAL_ESCAPE_RE = re.compile(r"\x1b(?:\[[0-9;:?]*[ -/]*)?$")
# A line longer than this is not a frame; stop holding it back.
_CARGO_FRAME_MAX = 4096
# Erase from the cursor to the end of the line (EL 0), as cargo clears a frame.
_ERASE_LINE = b"\x1b[K"


def _clip_visible(seg: bytes, width: int) -> bytes:
    """``seg`` cut to ``width`` visible characters; escapes cost nothing, and
    a cut segment ends with an SGR reset so no colour leaks past it."""
    text = seg.decode("utf-8", "replace")
    out, seen, pos = [], 0, 0
    for m in _ANSI_ESCAPE_RE.finditer(text):
        plain = text[pos:m.start()]
        if seen + len(plain) > width:
            out.append(plain[: width - seen])
            return ("".join(out) + "\x1b[0m").encode()
        out += [plain, m.group()]
        seen += len(plain)
        pos = m.end()
    plain = text[pos:]
    if seen + len(plain) > width:
        return ("".join(out) + plain[: width - seen] + "\x1b[0m").encode()
    return seg


class _CargoFrameClip:
    """Clip cargo's progress frames to the terminal's current width (3.5.0-B121).

    In the sandbox cargo writes to a pipe, so it cannot measure the terminal
    and draws every frame at the width it was given when the build started
    (``CARGO_TERM_PROGRESS_WIDTH``, 3.5.0-B9). Once the window is narrower, a
    frame wraps and the ``\\r`` that should redraw it returns only to the
    wrapped row, so every frame left its first row behind under the build's
    output. Each line that starts like a frame is held until its ``\\r`` or
    ``\\n`` and forwarded cut to ``cols - 1`` columns; any other line passes
    through as it arrives. Display only: ``line_callback`` sees the stream
    unchanged.

    Cargo erases a frame (``ESC[K``) only when it may colour its output, which
    the sandbox's piped cargo may not: the next line is just written over the
    frame, and a ``Compiling`` line shorter than it left the frame's
    ``] 12/431: a, b`` tail behind. So the line after a frame starts with that
    erase, unless cargo sent it itself.
    """

    def __init__(self, cols: int) -> None:
        self.cols = cols        # updated on SIGWINCH
        self._line = b""        # held start of the current line
        self._holding = True    # the current line may still be a frame
        self._frame_shown = False  # the cursor sits on a frame's row (after its \r)

    def feed(self, chunk: bytes) -> bytes:
        out = bytearray()
        for piece in re.split(rb"([\r\n])", chunk):
            if piece in (b"\r", b"\n"):
                frame = self._holding and self._is_frame()
                if self._holding:
                    out += self._release(frame=frame)
                out += piece
                self._line, self._holding = b"", True
                self._frame_shown = frame and piece == b"\r"
            elif piece:
                if not self._holding:
                    out += piece
                    continue
                self._line += piece
                if self._is_frame():
                    if len(self._line) > _CARGO_FRAME_MAX:
                        out += self._release(frame=False)
                elif not self._could_be_frame():
                    out += self._release(frame=False)
        return bytes(out)

    def flush(self) -> bytes:
        return self._release(frame=False) if self._holding else b""

    def _visible_head(self) -> str:
        text = self._line[:256].decode("utf-8", "replace")
        return _ANSI_ESCAPE_RE.sub("", _PARTIAL_ESCAPE_RE.sub("", text))

    def _is_frame(self) -> bool:
        return bool(_CARGO_FRAME_RE.match(self._visible_head()))

    def _could_be_frame(self) -> bool:
        return bool(_CARGO_FRAME_PREFIX_RE.fullmatch(self._visible_head()))

    def _release(self, *, frame: bool) -> bytes:
        held, self._line, self._holding = self._line, b"", False
        erase = self._frame_shown and not held.startswith(_ERASE_LINE)
        self._frame_shown = False
        out = _clip_visible(held, max(1, self.cols - 1)) if frame else held
        return _ERASE_LINE + out if erase else out


# How often the progress bar may be repainted while we forward a raw stream
# (3.3.0-F2). While forwarding, run_with_pty is the bar's only scheduled
# painter: the display's own ticker stands down for the duration.
_REFRESH_S = 1.0

# _StreamBoundary states.
_GROUND, _ESC_SEEN, _ESC_INTER, _CSI, _STRING, _STRING_ESC = range(6)


class _StreamBoundary:
    """Whether a forwarded byte stream currently sits between sequences.

    A bar frame is a single write, so line-oriented writers can't split one —
    but a raw byte forwarder can be anywhere: inside a CSI, an OSC/DCS/APC/PM/
    SOS string, a two-byte ``ESC (`` designation, or a multi-byte UTF-8
    character. Writing a frame there would corrupt both. This tracks just
    enough of ECMA-48 and UTF-8 to tell; it filters nothing. It is not derived
    from ``_PENDING_TAIL_RE``, which only has to recognise the few query shapes
    ``_TerminalQueryFilter`` drops and misses two-byte ESC, DCS and UTF-8.
    """

    def __init__(self) -> None:
        self._state = _GROUND
        self._osc = False
        self._utf8_need = 0

    @property
    def at_boundary(self) -> bool:
        return self._state == _GROUND and self._utf8_need == 0

    def feed(self, data: bytes) -> None:
        for byte in data:
            self._step(byte)

    def _step(self, b: int) -> None:  # noqa: C901 — one branch per ECMA-48 state
        state = self._state
        if state == _GROUND:
            if b == 0x1B:
                self._utf8_need = 0
                self._state = _ESC_SEEN
            elif 0x80 <= b <= 0xBF:
                if self._utf8_need:
                    self._utf8_need -= 1
            elif 0xC0 <= b <= 0xDF:
                self._utf8_need = 1
            elif 0xE0 <= b <= 0xEF:
                self._utf8_need = 2
            elif 0xF0 <= b <= 0xF7:
                self._utf8_need = 3
            else:
                self._utf8_need = 0      # ASCII (or invalid): any partial is abandoned
        elif state == _ESC_SEEN:
            if b == 0x5B:                # [
                self._state = _CSI
            elif b in (0x5D, 0x50, 0x58, 0x5E, 0x5F):  # ] P X ^ _
                self._osc = b == 0x5D
                self._state = _STRING
            elif 0x20 <= b <= 0x2F:      # nF intermediate, e.g. ESC ( B
                self._state = _ESC_INTER
            elif b != 0x1B:
                self._state = _GROUND    # two-byte escape (ESC 7, ESC D, …)
        elif state == _ESC_INTER:
            if b == 0x1B:
                self._state = _ESC_SEEN
            elif b >= 0x30:
                self._state = _GROUND
        elif state == _CSI:
            if b == 0x1B:
                self._state = _ESC_SEEN
            elif 0x40 <= b <= 0x7E:
                self._state = _GROUND
        elif state == _STRING:
            if b == 0x1B:
                self._state = _STRING_ESC
            elif b == 0x07 and self._osc:
                self._state = _GROUND
        elif state == _STRING_ESC:
            if b == 0x5C:                # ESC \ — string terminator
                self._state = _GROUND
            else:                        # ESC ends the string and starts anew
                self._state = _ESC_SEEN
                self._step(b)


# Entering (h) or leaving (l) the alternate screen: DECSET 1049, or the older
# 47 and 1047, alone or among other private modes.
_ALT_SCREEN_RE = re.compile(rb"\x1b\[\?(?:\d+;)*(?:47|1047|1049)(?:;\d+)*([hl])")
# A private-mode sequence cut off at the end of what has arrived so far.
_PARTIAL_MODE_RE = re.compile(rb"\x1b(?:\[(?:\?[0-9;]{0,32})?)?$")


class _AltScreenWatch:
    """Spot a full-screen program closing in a byte stream (4.0.1-F6).

    A curses UI enters the alternate screen when it opens and leaves it when it
    closes. ``feed`` returns True for the chunk that completes a leave which
    followed an enter; a leave on its own is a reset, not a UI closing.
    """

    def __init__(self) -> None:
        self._pending = b""
        self._entered = False

    def feed(self, chunk: bytes) -> bool:
        data = self._pending + chunk
        partial = _PARTIAL_MODE_RE.search(data)
        self._pending = partial.group() if partial else b""
        closed = False
        for m in _ALT_SCREEN_RE.finditer(data):
            if m.group(1) == b"h":
                self._entered, closed = True, False
            elif self._entered:
                self._entered, closed = False, True
        return closed


def _set_winsize(fd: int, rows: int, cols: int) -> None:
    with contextlib.suppress(OSError):
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))


# Opt-in raw-stream dump for diagnosing terminal-state bugs (3.2.0-B9).
# Set SYSFORGE_PTY_RAW_DUMP=<path> to append every byte the child emits,
# *before* strip_ansi runs. The normal log cannot answer questions about
# terminal state because it is written post-strip: a child that resets the
# DECSTBM scroll region, issues RIS, or switches to the alternate screen
# would have that erased from the record by the very filter whose output we
# are reading. The dump also leads with the winsize actually handed to the
# pty, which is what says whether the progress bar's row reservation reached
# the child or was lost across the nested-pty layer.
_RAW_DUMP_ENV = "SYSFORGE_PTY_RAW_DUMP"


def _open_raw_dump(rows: int, cols: int, reserve: int):
    """Return an append-mode handle for the raw dump, or None.

    Every failure is swallowed: this is a diagnostic, and a bad path must
    never be the reason a build stops.
    """
    path = os.environ.get(_RAW_DUMP_ENV)
    if not path:
        return None
    try:
        # Deliberately not a context manager: the handle spans the child's
        # whole lifetime and is closed in run_with_pty's finally.
        fh = Path(path).open("ab", buffering=0)  # noqa: SIM115
        fh.write(
            f"--- sysforge pty winsize rows={rows} cols={cols} "
            f"reserve={reserve} pid={os.getpid()}\n".encode()
        )
        return fh
    except Exception:  # noqa: BLE001 — diagnostics are strictly best-effort
        return None


def _controlling_tty_preexec(inner: Callable[[], None]) -> Callable[[], None]:
    """Child-side: make the pty on fd 0 the controlling terminal, then run
    ``inner``. Runs after ``start_new_session``'s ``setsid()`` and after the
    stdio ``dup2``s, so fd 0 is already the pty slave."""
    def _preexec() -> None:
        fcntl.ioctl(0, termios.TIOCSCTTY, 0)
        inner()
    return _preexec


def _enter_raw_stdin() -> tuple[Optional[int], Optional[tuple]]:
    """Parent-side: the stdin fd to pump into the child, and the saved terminal
    attributes to restore (``(fd, attrs)``), or ``None`` when stdin is not a
    terminal. No usable stdin (a test harness, a closed fd) means no pump."""
    try:
        fd = sys.stdin.fileno()
    except (AttributeError, OSError, ValueError):
        return None, None
    if not os.isatty(fd):
        return fd, None
    try:
        attrs = termios.tcgetattr(fd)
        tty.setraw(fd)
    except termios.error:
        return fd, None
    return fd, (fd, attrs)


def run_with_pty(
    cmd: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    line_callback: Callable[[str], None],
    forward_bytes: bool,
    preexec_fn: Optional[Callable[[], None]] = None,
    idle_callback: Optional[Callable[[Optional[str]], None]] = None,
    idle_timeout_s: float = 30.0,
    reserve_bottom_rows: int = 0,
    interactive: bool = False,
    clip_cargo_frames: bool = False,
    on_screen_released: Optional[Callable[[], int]] = None,
    prompt_re: Optional[re.Pattern[str]] = None,
) -> int:
    """Spawn cmd with stdout+stderr attached to a pty. Returns the child's
    return code.

    ``reserve_bottom_rows`` shrinks the child's pty by that many rows (the
    parent's progress bar reserves the bottom row via a DECSTBM region). The
    child then believes the screen is that much shorter and confines its
    full-screen redraws/scrolling to the rows above the bar — so the bar stays
    permanently visible during the build instead of the child scrolling over
    it. Pass ``progress.reserved_rows()``.

    That reservation also decides where stdin comes from. With rows reserved
    the child's stdin is *the same pty*, so both descriptors report the
    reserved height and a child that allocates a nested pty (the sandbox's
    ``systemd-nspawn``) inherits the reservation instead of the real terminal's
    full height. With no rows reserved stdin is inherited from the parent
    (DEVNULL if unavailable).

    If idle_callback is set, it is invoked when no line has been delivered for
    idle_timeout_s seconds. It receives either the latest ``\\r``-overwritten
    buffer segment (so tools like ninja that redraw a status line in place
    still surface progress) or ``None`` when the child has produced no output
    at all in the window. The buffer is not mutated by the heartbeat path.

    ``interactive`` (3.2.0-F19) makes this a full two-way proxy, like
    ``script(1)``: the pty is the child's stdin, stdout, stderr *and*
    controlling terminal (``setsid`` + ``TIOCSCTTY``), and the parent copies
    its own stdin into the pty, with a terminal stdin switched to raw mode for
    the duration (always restored). Prompts and full-screen tools (``nconfig``)
    keep working, Ctrl-C reaches the child through the pty's line discipline,
    and ``line_callback`` still sees every line, which is how an interactive
    build's output reaches the logs. No rows are reserved (the child owns the
    screen; the caller yields the terminal) and every byte is forwarded.

    ``on_screen_released`` (4.0.1-F6, interactive only) is called once, when a
    full-screen UI the child opened closes (it leaves the alternate screen).
    The caller takes the terminal back there and returns the rows it reserved;
    the child's pty shrinks by that many, as under ``reserve_bottom_rows``, and
    the rest of the run keeps a visible progress bar. Stdin stays proxied, so a
    later prompt still works. A child that never leaves an alternate screen
    keeps the whole screen to the end.

    ``clip_cargo_frames`` is for a child whose cargo draws its progress bar at
    a fixed width it was handed (the sandbox, 3.5.0-B9): forwarded frames are
    cut to the terminal's current width, so a narrower window does not leave
    wrapped frames behind (``_CargoFrameClip``, 3.5.0-B121).

    ``prompt_re`` (4.1.0-B16) recognizes the child asking a question: when it
    matches the unfinished last line (ANSI-stripped), the terminal is yielded
    as for sysforge's own prompts, so the bar is hidden and its clock stopped,
    until the child writes again. For a child whose stdin is the real terminal,
    where nothing else shows that it is waiting for the user."""
    if interactive:
        reserve_bottom_rows = 0
        forward_bytes = True
    master_fd, slave_fd = pty.openpty()

    sz = shutil.get_terminal_size(fallback=(80, 24))
    _pty_rows = max(1, sz.lines - reserve_bottom_rows)
    _set_winsize(slave_fd, _pty_rows, sz.columns)
    raw_dump = _open_raw_dump(_pty_rows, sz.columns, reserve_bottom_rows)

    if interactive:
        stdin_arg = slave_fd
    elif reserve_bottom_rows:
        # 3.2.0-B3: hand the child *our* pty as stdin too, rather than the
        # inherited terminal. A window size is a property of the tty device,
        # not of the fd, so inheriting real stdin leaves fd0 reporting the full
        # terminal height while fd1 reports the reserved one. A child that
        # merely writes never notices, but one that allocates a *nested* pty
        # sizes it from stdin — which is exactly the sandbox path
        # (makechrootpkg -> sudo -> arch-nspawn -> systemd-nspawn
        # --console=autopipe, itself picked because stdin is a tty). The
        # container then believes it owns the bottom row, scrolls over the
        # progress bar and the bar never comes back. Sharing the pty makes both
        # descriptors agree, so the reservation survives the extra layer.
        #
        # Only the non-interactive branch reaches here (it runs with
        # --noconfirm and is documented as trading prompts for classification),
        # so nothing is expected to read stdin; sharing it also stops a child
        # from stealing the user's keystrokes.
        stdin_arg = slave_fd
    else:
        try:
            stdin_arg = (
                sys.stdin.fileno() if sys.stdin and sys.stdin.fileno() >= 0 else subprocess.DEVNULL
            )
        except (OSError, ValueError):
            stdin_arg = subprocess.DEVNULL

    prev_winch = None
    is_main_thread = threading.current_thread() is threading.main_thread()
    # Set by _on_winch, consumed by the forward loop: a resize resets the
    # emulator's scroll region, so the bar is repainted before the next chunk
    # rather than after up to _REFRESH_S of full-screen scrolling.
    winched = False
    frame_clip = _CargoFrameClip(sz.columns) if (forward_bytes and clip_cargo_frames) else None

    def _on_winch(sig, frame):
        nonlocal winched
        winched = True
        new_sz = shutil.get_terminal_size(fallback=(80, 24))
        if frame_clip is not None:
            frame_clip.cols = new_sz.columns
        _set_winsize(master_fd, max(1, new_sz.lines - reserve_bottom_rows), new_sz.columns)
        if callable(prev_winch):
            prev_winch(sig, frame)

    proc: Optional[subprocess.Popen] = None
    stdin_fd: Optional[int] = None
    saved_tty = None
    asking = contextlib.ExitStack()  # holds the yield while the child's question waits
    try:
        if is_main_thread:
            try:
                prev_winch = signal.signal(signal.SIGWINCH, _on_winch)
            except (OSError, ValueError):
                prev_winch = None

        base_preexec = preexec_fn or lift_for_child
        child_preexec = (
            _controlling_tty_preexec(base_preexec) if interactive else base_preexec
        )
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd),
            env=env,
            stdin=stdin_arg,
            stdout=slave_fd,
            stderr=slave_fd,
            close_fds=True,
            # Interactive: a session of its own, so the pty can become its
            # controlling terminal (see _controlling_tty_preexec).
            start_new_session=interactive,
            # 3.4.0-B11: default to lifting the controller's RLIMIT_AS cap.
            preexec_fn=child_preexec,
        )
        os.close(slave_fd)
        slave_fd = -1
        if interactive:
            stdin_fd, saved_tty = _enter_raw_stdin()

        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        # 3.2.0-B17: only when the child's stdin is *our* pty rather than the
        # real terminal. With no reservation the child keeps the real stdin and
        # can complete a query/reply exchange itself, so filtering there would
        # break a conversation that actually works.
        query_filter = (
            _TerminalQueryFilter() if (forward_bytes and reserve_bottom_rows) else None
        )
        # 3.3.0-F2: while raw bytes are forwarded, this loop is the progress
        # bar's scheduled painter — at most every _REFRESH_S, and only when the
        # forwarded stream sits between sequences. At -vvv (forward_bytes off)
        # output arrives as whole log lines and the display's ticker stays in
        # charge.
        hooks = progress_hooks.hooks()
        boundary = _StreamBoundary() if forward_bytes else None
        forwarding = hooks.forwarding_output() if forward_bytes else contextlib.nullcontext()
        screen_watch = (
            _AltScreenWatch() if (interactive and on_screen_released is not None) else None
        )
        screen_released = False
        buf = ""
        last_activity = time.monotonic()
        last_refresh = last_activity

        def _maybe_refresh() -> None:
            nonlocal last_refresh, winched
            if boundary is None or not boundary.at_boundary:
                return
            if not winched and time.monotonic() - last_refresh < _REFRESH_S:
                return
            winched = False
            # A repaint must never be the reason a build stops.
            with contextlib.suppress(Exception):
                hooks.refresh()
            last_refresh = time.monotonic()

        with forwarding:
            while True:
                now = time.monotonic()
                waits = []
                if idle_callback is not None:
                    waits.append(max(0.0, idle_timeout_s - (now - last_activity)))
                # Only wait for a refresh we could actually make: mid-sequence,
                # a zero timeout would spin until the child next writes.
                if boundary is not None and boundary.at_boundary:
                    waits.append(max(0.0, _REFRESH_S - (now - last_refresh)))
                wait = min(waits) if waits else None
                watch = [master_fd] if stdin_fd is None else [master_fd, stdin_fd]
                try:
                    ready, _, _ = select.select(watch, [], [], wait)
                except (OSError, ValueError):
                    break
                if stdin_fd is not None and stdin_fd in ready:
                    # Keystrokes (and terminal replies) go to the child.
                    try:
                        data = os.read(stdin_fd, 4096)
                    except OSError:
                        data = b""
                    if data:
                        with contextlib.suppress(OSError):
                            os.write(master_fd, data)
                    else:
                        stdin_fd = None  # our stdin hit EOF: stop watching it
                    if master_fd not in ready:
                        continue
                if not ready:
                    # Idle timeout: surface progress without consuming the buffer.
                    # buf may hold an incomplete line (no \n yet); pass only the
                    # latest \r-overwritten segment so ninja-style status redraws
                    # report the current step instead of the whole redraw history.
                    if (idle_callback is not None
                            and time.monotonic() - last_activity >= idle_timeout_s):
                        idle_callback(buf.split("\r")[-1] if buf else None)
                        last_activity = time.monotonic()
                else:
                    try:
                        chunk = os.read(master_fd, 4096)
                    except OSError as e:
                        if e.errno == errno.EIO:
                            break
                        raise
                    if not chunk:
                        break
                    asking.close()
                    if raw_dump is not None:
                        # Never fail a build for a diagnostic write.
                        with contextlib.suppress(Exception):
                            raw_dump.write(chunk)
                    if winched:
                        _maybe_refresh()
                    if forward_bytes:
                        # Display only — line_callback below still receives every
                        # byte, so classification and the filter can't drift apart.
                        out = query_filter.feed(chunk) if query_filter is not None else chunk
                        if frame_clip is not None:
                            out = frame_clip.feed(out)
                        if out:
                            try:
                                sys.stdout.buffer.write(out)
                                sys.stdout.buffer.flush()
                            except (BrokenPipeError, AttributeError):
                                pass
                            if boundary is not None:
                                boundary.feed(out)
                    if screen_watch is not None and screen_watch.feed(chunk):
                        screen_released = True
                    # The caller's first frame must not land inside a sequence.
                    if (screen_released and boundary is not None and boundary.at_boundary
                            and on_screen_released is not None):
                        screen_released, screen_watch = False, None
                        # The bar must never be the reason a build stops.
                        with contextlib.suppress(Exception):
                            # Read by _on_winch too, so a later resize keeps it.
                            reserve_bottom_rows = on_screen_released()
                        if reserve_bottom_rows:
                            # The kernel sends the child's foreground group SIGWINCH.
                            new_sz = shutil.get_terminal_size(fallback=(80, 24))
                            _set_winsize(master_fd, max(1, new_sz.lines - reserve_bottom_rows),
                                         new_sz.columns)
                    buf += decoder.decode(chunk)
                    while (idx := buf.find("\n")) != -1:
                        line, buf = buf[:idx], buf[idx + 1:]
                        line_callback(line.rstrip("\r"))
                        last_activity = time.monotonic()
                    if (prompt_re is not None and buf
                            and (boundary is None or boundary.at_boundary)
                            and prompt_re.search(strip_ansi(buf[-_PROMPT_TAIL:]))):
                        asking.enter_context(hooks.yield_terminal("prompt"))
                _maybe_refresh()

        tail = query_filter.flush() if query_filter is not None else b""
        if frame_clip is not None:
            tail = frame_clip.feed(tail) + frame_clip.flush()
        if tail:
            with contextlib.suppress(BrokenPipeError, AttributeError):
                sys.stdout.buffer.write(tail)
                sys.stdout.buffer.flush()

        buf += decoder.decode(b"", final=True)
        if buf:
            line_callback(buf.rstrip("\r"))

        proc.wait()
        return proc.returncode
    finally:
        asking.close()
        if saved_tty is not None:
            # Always give the user their terminal back in cooked mode.
            with contextlib.suppress(Exception):
                termios.tcsetattr(saved_tty[0], termios.TCSADRAIN, saved_tty[1])
        if raw_dump is not None:
            with contextlib.suppress(Exception):
                raw_dump.close()
        if is_main_thread and prev_winch is not None:
            with contextlib.suppress(OSError, ValueError):
                signal.signal(signal.SIGWINCH, prev_winch)
        if slave_fd >= 0:
            with contextlib.suppress(OSError):
                os.close(slave_fd)
        with contextlib.suppress(OSError):
            os.close(master_fd)
        if proc is not None and proc.returncode is None:
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=5)
                except Exception:  # noqa: S110 — best-effort process teardown, failure is non-fatal
                    pass

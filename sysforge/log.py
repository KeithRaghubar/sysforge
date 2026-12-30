# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""
log.py — SysForge structured logging

All output goes to stderr. Verbosity controls which levels are shown on stderr:
  0 (default) — ERROR only
  1 (-v)       — ERROR + WARN
  2 (-vv)      — ERROR + WARN + INFO
  3 (-vvv)     — ERROR + WARN + INFO + DEBUG (full config/profile/conf dumps)

File logging (always full verbosity, all levels):
  Unified log — one file for the entire run, managed by the pipeline runner.
                Default: <state_dir>/sysforge.log
                Persists across runs until a successful pipeline completion,
                then truncated. --truncate-log truncates before the run starts.
                --persist-log suppresses truncation on success.
  Per-package log — one file per package build, written alongside the PKGBUILD.
                    Path: <pkgbuild_dir>/<pkgname>/sysforge_<pkgname>.log
                    Same lifecycle as the unified log.

Format: [SYSFORGE][LEVEL][TAG] message
File lines carry a date and time: YYYY-MM-DD HH:MM:SS [SYSFORGE][LEVEL][TAG]
message (3.5.0-F5, 4.0.1-B16), so a line found by grep places itself. The
terminal copy never does.

Colour: when the output stream is a TTY and ``NO_COLOR`` is unset, the LEVEL
token is coloured by severity (red for ERROR, yellow for WARN, dim for DEBUG)
and the TAG is coloured cyan. File logs are never coloured.

Usage:
    from sysforge import log

    log.info("[CONF]", f"Wrote temp conf: {path}")
    log.warn("[DEP]", "soname mismatch — continuing")
    log.error("[FAILURE]", "aborting build")

    # Set once at CLI entry point:
    log.set_verbosity(args.verbose)  # 0, 1, 2, or 3

    # Pipeline runner manages the unified log:
    log.open_unified_log(path, purge=False)
    log.close_unified_log(success=True, persist=False)

    # makepkg_wrapper manages per-package logs:
    log.open_pkg_log(path)
    log.close_pkg_log(success=True, persist=False)
"""
import contextlib
import os
import re
import sys
import threading
from datetime import datetime
from pathlib import Path
from typing import NoReturn

_VERBOSITY = 0
_DRY_RUN = False
_COLOR_MODE = "auto"  # one of {"auto", "always", "never"}; see use_color()
_UNICODE_MODE = "auto"  # one of {"auto", "always", "never"}; see use_unicode()
_unified_log_fh = None
_pkg_log_fh = None
# Guards both handles: worker threads (the profraw
# merge daemon, the sudo keepalive) log too, and without it a line could hit
# a closed handle, or land between a close's truncate and its cleared marker
# (3.5.0-B87). Re-entrant: open_* write their
# header through _write_to_files while holding it.
_FILE_LOCK = threading.RLock()

# ---------------------------------------------------------------------------
# ANSI colour support — the single colour authority for all sysforge output.
#
# Every output site (structured logging here, ui/headers, ui/progress, doctor
# findings, state tables, build summaries, the review diff) gates on use_color()
# and wraps text with the helpers below — no site hand-writes escape codes.
# ---------------------------------------------------------------------------

_ANSI_RESET  = "\033[0m"
_ANSI_BOLD   = "\033[1m"
_ANSI_DIM    = "\033[2m"
_ANSI_RED    = "\033[31m"
_ANSI_GREEN  = "\033[32m"
_ANSI_YELLOW = "\033[33m"
_ANSI_BLUE   = "\033[34m"
_ANSI_CYAN   = "\033[36m"

_LEVEL_SGR = {
    "ERROR": _ANSI_BOLD + _ANSI_RED,
    "WARN":  _ANSI_YELLOW,
    "INFO":  _ANSI_BLUE,
    "DEBUG": _ANSI_DIM,
}

# Log file names, shared by the writers and `sysforge log` (3.5.0-F13). Each
# lives in the state dir unless the writer was given --log-dir. Which verbs
# write one is declared on the verb (`Verb.run_log_name`).
PIPELINE_LOG = "sysforge.log"


def verb_log_name(name: str) -> str:
    """A verb's consolidated log file name: ``sysforge-<name>.log``."""
    return f"sysforge-{name}.log"


def pkg_log_name(pkgbase: str) -> str:
    """Per-package log file name, next to the PKGBUILD or under --log-dir."""
    return f"sysforge_{pkgbase}.log"


_CLEARED_MARKER = "# log cleared after successful run\n"
_SEP = "# " + "─" * 60 + "\n"


def _session_header(label: str) -> str:
    return f"{_SEP}# {label}: {datetime.now():%Y-%m-%d %H:%M:%S}\n{_SEP}"


def _stamp(line: str) -> str:
    """Prefix a file line with ``YYYY-MM-DD HH:MM:SS `` (3.5.0-F5).

    The date is on every line (4.0.1-B16): the logs append across runs and
    days, and a line read out of context was taken for the wrong day's.
    """
    return f"{datetime.now():%Y-%m-%d %H:%M:%S} {line}"


def set_verbosity(level: int) -> None:
    global _VERBOSITY
    _VERBOSITY = max(0, int(level))


def set_dry_run_mode() -> None:
    """Redirect all output to stdout for dry-run mode.

    Verbosity is deliberately *not* touched. A dry-run preview is the answer
    the user asked for, so it goes through ``ui()`` and is visible at the
    shipped default; ``info()``/``warn()``/``debug()`` stay narration gated
    behind ``-vv``/``-v``/``-vvv`` exactly as in a real run (log-level rubric,
    docs/design/12-logging.md; standards row 25).

    This used to force ``_VERBOSITY = 3``, which predates the ``ui()`` level —
    back then max verbosity was the only way a dry-run printed anything, and it
    silently overrode both ``-v`` and ``--quiet`` (3.1.0-B6).
    """
    global _DRY_RUN
    _DRY_RUN = True


def set_color_mode(mode: str) -> None:
    """Set the global colour mode consulted by :func:`use_color`.

    ``mode`` is one of ``"auto"`` (TTY + NO_COLOR/FORCE_COLOR gated), ``"always"``
    (force colour on, even when piped — e.g. into a pager), or ``"never"`` (force
    plain). An unrecognised value degrades to ``"auto"`` rather than raising, so a
    bad config/CLI value never aborts startup.
    """
    global _COLOR_MODE
    _COLOR_MODE = mode if mode in ("auto", "always", "never") else "auto"


def get_verbosity() -> int:
    return _VERBOSITY


def _out():
    return sys.stdout if _DRY_RUN else sys.stderr


def use_color(stream=None) -> bool:
    """Return True iff *stream* (default: the active output stream) should
    receive ANSI colour.

    Precedence (single source of truth for the whole codebase):
      * colour mode ``"never"`` → False; ``"always"`` → True. An explicit mode
        wins over the environment, so ``--color=always`` colours output even when
        it is piped (e.g. into a pager or a colour-aware tool).
      * mode ``"auto"`` (the default): NO_COLOR (any non-empty value) disables;
        FORCE_COLOR (any non-empty value) forces on; otherwise colour follows
        whether the destination is a TTY.

    Checked per-call so redirecting output mid-run is respected and test captures
    (pytest's capsys) stay plain.

    *stream* exists for the one caller that does not write to the log's active
    stream: the progress renderer targets stderr unconditionally, while ``_out()``
    swings to stdout under ``--dry-run``. Passing the stream explicitly keeps the
    mode/env precedence above in its single home rather than re-deriving it there.
    """
    if _COLOR_MODE == "never":
        return False
    if _COLOR_MODE == "always":
        return True
    if os.environ.get("NO_COLOR"):
        return False
    if os.environ.get("FORCE_COLOR"):
        return True
    if stream is None:
        stream = _out()
    isatty = getattr(stream, "isatty", None)
    return bool(isatty and isatty())


# Shared colour helpers — wrap *text* in an SGR sequence when use_color() is on,
# otherwise return it unchanged. The whole codebase routes through these so the
# gating stays in one place; no caller hand-writes escape codes.
def _wrap(text: str, sgr: str) -> str:
    return f"{sgr}{text}{_ANSI_RESET}" if use_color() else text


def bold(text: str) -> str:
    return _wrap(text, _ANSI_BOLD)


def dim(text: str) -> str:
    return _wrap(text, _ANSI_DIM)


def red(text: str) -> str:
    return _wrap(text, _ANSI_RED)


def green(text: str) -> str:
    return _wrap(text, _ANSI_GREEN)


def yellow(text: str) -> str:
    return _wrap(text, _ANSI_YELLOW)


def cyan(text: str) -> str:
    return _wrap(text, _ANSI_CYAN)


# ---------------------------------------------------------------------------
# Unicode glyph gating — single source of truth, parallel to use_color().
#
# Terminal output may include decorative non-ASCII glyphs (status marks like
# ✓/✗, arrows, box-drawing rules, ellipses). The Linux framebuffer/VT console
# (TERM=linux, what a bare-metal or QEMU-graphical install sees) loads a
# console font that maps only a subset of code points, so those glyphs render
# as a missing-glyph box. A non-UTF-8 stream (C/POSIX locale) can't encode them
# at all. use_unicode() decides whether to keep the glyphs; downgrade_glyphs()
# rewrites them to ASCII when not. File logs are always UTF-8 and bypass this.
# ---------------------------------------------------------------------------

def set_unicode_mode(mode: str) -> None:
    """Set the global glyph mode consulted by :func:`use_unicode`.

    ``mode`` is ``"auto"`` (TERM/encoding/SYSFORGE_ASCII gated), ``"always"``
    (force Unicode glyphs), or ``"never"`` (force ASCII). Unknown values degrade
    to ``"auto"`` rather than raising, mirroring :func:`set_color_mode`.
    """
    global _UNICODE_MODE
    _UNICODE_MODE = mode if mode in ("auto", "always", "never") else "auto"


def use_unicode() -> bool:
    """Return True iff the active output stream can render decorative glyphs.

    Precedence (single source of truth for the whole codebase):
      * mode ``"never"`` → False; ``"always"`` → True.
      * mode ``"auto"`` (the default): ``SYSFORGE_ASCII`` (any non-empty value)
        forces ASCII; a *known* non-UTF stream encoding forces ASCII; the Linux
        VT console (``TERM=linux``) forces ASCII; otherwise glyphs are kept.

    An unknown/``None`` stream encoding does *not* downgrade — capture sinks and
    odd streams stay Unicode rather than being needlessly stripped. Checked
    per-call so a mid-run redirect is respected.
    """
    if _UNICODE_MODE == "never":
        return False
    if _UNICODE_MODE == "always":
        return True
    if os.environ.get("SYSFORGE_ASCII"):
        return False
    enc = (getattr(_out(), "encoding", None) or "").lower()
    if enc and "utf" not in enc:
        return False
    return os.environ.get("TERM") != "linux"


# Decorative glyph → ASCII fallback. Applied only to terminal-bound text when
# use_unicode() is False. Keep replacements width-frugal and unambiguous.
_GLYPH_FALLBACKS = {
    # arrows
    "→": "->", "←": "<-", "↔": "<->", "↳": "->", "↷": ">>", "▸": ">",
    # status marks
    "✓": "[OK]", "✗": "[X]", "⚠": "(!)", "•": "*", "·": "-",
    # punctuation
    "…": "...", "—": "--", "–": "-", "−": "-", "×": "x", "≥": ">=", "≈": "~=",
    # box-drawing rules / junctions
    "─": "-", "═": "=", "│": "|", "┤": "+", "├": "+", "┬": "+", "┴": "+",
    "┼": "+", "┌": "+", "┐": "+", "└": "+", "┘": "+",
    # block elements (progress bars)
    "█": "#", "▏": "#", "▎": "#", "▍": "#", "▌": "#", "▋": "#", "▊": "#",
    "▉": "#",
}
_GLYPH_TABLE = {ord(k): v for k, v in _GLYPH_FALLBACKS.items()}


def downgrade_glyphs(text: str) -> str:
    """Return *text* with decorative glyphs rewritten to ASCII when the active
    terminal can't render them (``use_unicode()`` is False); otherwise unchanged.

    The single chokepoint for terminal glyph safety — call sites keep writing the
    pretty Unicode and this strips it only where it would corrupt the display.
    """
    if use_unicode():
        return text
    return text.translate(_GLYPH_TABLE)


# What decorate() colours, tried in this order at each point of a line. Shapes
# the text already has, never a word's meaning: "failed" in a sentence stays plain.
_SHAPE_RE = re.compile(
    r"(?P<sgr>\x1b\[[0-9;]*m)"
    r"|(?P<own>^\[SYSFORGE\])"
    r"|(?P<heading>^(?:== [^\x1b\n]+ ==|─── [^\x1b\n]+)$)"
    r"|(?P<command>`[^`\x1b\n]+`)"
    r"|(?P<good>✓)|(?P<bad>✗)|(?P<caution>⚠)",
    re.MULTILINE,
)
_SHAPE_SGR = {
    "own": _ANSI_DIM,
    "heading": _ANSI_BOLD,
    "command": _ANSI_CYAN,
    "good": _ANSI_GREEN,
    "bad": _ANSI_RED,
    "caution": _ANSI_YELLOW,
}


def decorate(text: str) -> str:
    """Colour the shapes every message shares: a `` `command` ``, a status mark
    (``✓ ✗ ⚠``), a section heading and a leading ``[SYSFORGE]`` (4.2.0-F15).

    Ungated: each output function calls it for a stream that takes colour, so
    no call site has to. Text a caller already coloured is left alone, since a
    reset inside it would end the caller's colour early.
    """
    active = False

    def paint(m: re.Match) -> str:
        nonlocal active
        kind = m.lastgroup or ""
        if kind == "sgr":
            active = m.group() != _ANSI_RESET
            return m.group()
        return m.group() if active else f"{_SHAPE_SGR[kind]}{m.group()}{_ANSI_RESET}"

    return _SHAPE_RE.sub(paint, text)


def _format_line(level: str, tag: str, message: str) -> str:
    """Return a ``[SYSFORGE][LEVEL]<tag> <message>\\n`` line, with ANSI colour
    applied when the output stream is a colour-capable TTY."""
    # Terminal-only path: downgrade decorative glyphs the console can't render.
    # The UTF-8 file logs are written separately from the caller's own `plain`.
    # A DEBUG body is often a dumped file, whose backticks are not commands.
    if level != "DEBUG" and use_color():
        message = decorate(message)
    return f"{prompt_prefix(level, tag)}{downgrade_glyphs(message)}\n"


# ---------------------------------------------------------------------------
# File log management
# ---------------------------------------------------------------------------

def open_unified_log(path, purge: bool = False, *, label: str = "sysforge") -> None:
    """
    Open (or create) the unified log file.
    purge=True truncates the file before writing, regardless of prior content.
    ``label`` heads the session (``# <label>: <time>``): the command that
    opened it, e.g. ``sysforge run toolchain`` (3.5.0-B36).
    """
    global _unified_log_fh
    path = Path(path)
    # The unified log lives in the state dir; create its parent group-consistently
    # (root:sysforge) when creatable. Lazy import avoids a log<->fs_provision cycle;
    # allow_sudo=False keeps logging from ever prompting — fall back to a plain
    # mkdir, matching the prior best-effort behaviour.
    try:
        from sysforge.primitives import fs_provision

        fs_provision.ensure_writable_dir(path.parent, allow_sudo=False)
    except Exception:
        path.parent.mkdir(parents=True, exist_ok=True)
    mode = "w" if purge else "a"
    with _FILE_LOCK:
        _unified_log_fh = path.open(mode, buffering=1)  # noqa: SIM115 — line-buffered handle held open across calls, closed by close_unified_log
        # Group-writable so other sysforge-group members (e.g. post-reboot
        # primary user) can append on subsequent invocations. Best-effort:
        # silently skip if we don't own the file (e.g. an existing root-owned log).
        with contextlib.suppress(OSError):
            path.chmod(0o664)
        _write_to_files(_session_header(label), raw=True)


def close_unified_log(success: bool = True, persist: bool = False) -> None:
    """
    Close the unified log. Truncates on success unless persist=True.
    """
    global _unified_log_fh
    with _FILE_LOCK:
        if _unified_log_fh is None:
            return
        if success and not persist:
            _unified_log_fh.seek(0)
            _unified_log_fh.truncate()
            _unified_log_fh.write(_CLEARED_MARKER)
        _unified_log_fh.close()
        _unified_log_fh = None


def open_pkg_log(path, argv=None) -> None:
    """Open (or create) the per-package log file, appending.
    argv: if provided, written as the first line after the session header."""
    global _pkg_log_fh
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with _FILE_LOCK:
        _pkg_log_fh = path.open("a", encoding="utf-8", buffering=1)  # noqa: SIM115 — line-buffered handle held open across calls, closed by close_pkg_log
        _write_to_files(_session_header(f"sysforge build {path.parent.name}"), raw=True)
        if argv:
            _write_to_files(f"# invocation: {' '.join(str(a) for a in argv)}\n", raw=True)


def close_pkg_log(success: bool = True, persist: bool = False) -> None:
    """
    Close the per-package log. Truncates on success unless persist=True.
    """
    global _pkg_log_fh
    with _FILE_LOCK:
        if _pkg_log_fh is None:
            return
        if success and not persist:
            _pkg_log_fh.seek(0)
            _pkg_log_fh.truncate()
            _pkg_log_fh.write(_CLEARED_MARKER)
        _pkg_log_fh.close()
        _pkg_log_fh = None


def write_pkg_log(line: str) -> None:
    """Append one raw line to the per-package log only (no-op when none is open).

    For streams too verbose for the unified run log: an interactive makepkg's
    whole output is teed here, and only its failure tail is repeated through a
    normal logger into both files (3.2.0-F19).
    """
    with _FILE_LOCK:
        if _pkg_log_fh is not None:
            with contextlib.suppress(Exception):
                _pkg_log_fh.write(line if line.endswith("\n") else line + "\n")


def _write_to_files(line: str, raw: bool = False) -> None:
    """Write a line to all open file handles. raw=True skips formatting,
    including the time stamp (session headers carry their own date+time)."""
    with _FILE_LOCK:
        if _unified_log_fh is None and _pkg_log_fh is None:
            return
        if not raw:
            line = _stamp(line)
        for fh in (_unified_log_fh, _pkg_log_fh):
            if fh is not None:
                with contextlib.suppress(Exception):
                    fh.write(line)  # never let file I/O break the build


# ---------------------------------------------------------------------------
# Log functions
# ---------------------------------------------------------------------------

def prompt_prefix(level: str, tag: str) -> str:
    """Return a formatted '[SYSFORGE][LEVEL][TAG] ' prefix for use in input() prompts.

    The one home of the prefix, for log lines too. In colour the level carries
    its severity and the tag is cyan; the program's name and the brackets,
    which are the same on every line, are dimmed.
    """
    if not use_color():
        return f"[SYSFORGE][{level}]{tag} "
    d, r = _ANSI_DIM, _ANSI_RESET
    tag_fmt = f"{_ANSI_CYAN}{tag}{r}" if tag else ""
    return f"{d}[SYSFORGE][{r}{_LEVEL_SGR.get(level, '')}{level}{r}{d}]{r}{tag_fmt} "


# ---------------------------------------------------------------------------
# Logger — bound logger with a fixed tag
# ---------------------------------------------------------------------------

class Logger:
    """A logger bound to a fixed tag.  Create via get_logger()."""

    __slots__ = ("_tag",)

    def __init__(self, tag: str) -> None:
        self._tag = f"[{tag}]"

    def ui(self, message: str) -> None:
        ui(self._tag, message)

    def fatal(self, message: str, exit_code: int = 1) -> NoReturn:
        fatal(self._tag, message, exit_code)

    def error(self, message: str) -> None:
        error(self._tag, message)

    def warn(self, message: str) -> None:
        warn(self._tag, message)

    def info(self, message: str) -> None:
        info(self._tag, message)

    def debug(self, message: str) -> None:
        debug(self._tag, message)

    def newline(self) -> None:
        newline()

    def prompt_prefix(self, level: str) -> str:
        return prompt_prefix(level, self._tag)


def get_logger(tag: str) -> Logger:
    """Return a Logger bound to the given tag (e.g. get_logger("UPDATE"))."""
    return Logger(tag)


# Facts narrated once per process (3.5.0-B27): key -> value last narrated.
_narrated: dict[str, object] = {}


def first_or_changed(key: str, value: object = None) -> bool:
    """True the first time ``key`` is seen this process, or when ``value``
    differs from the value it was last seen with.

    For narration a run repeats many times over (a config file parsed by every
    helper, the state-dir resolution): guard the log call with this so the run
    log carries the fact once, and again only when it changes.
    """
    if key in _narrated and _narrated[key] == value:
        return False
    _narrated[key] = value
    return True


def _reset_narrated() -> None:
    """Forget what was narrated (test isolation)."""
    _narrated.clear()


def newline() -> None:
    """Emit a blank line to the output stream. Use before async log messages to
    avoid mid-line appends."""
    print("", file=_out())


# SGR sequences, the only escapes the colour helpers above emit.
_SGR_RE = re.compile(r"\x1b\[[0-9;]*m")


def ui(tag: str, message: str) -> None:
    """Always printed regardless of verbosity. Always written to log files.
    For interactive output.

    The file copy is stripped of colour (3.5.0-B1): ``ui()`` is the surface
    colour is allowed on, and its mirror into the run log must stay plain.
    """
    shown = decorate(message) if use_color() else message
    print(downgrade_glyphs(shown), file=_out())
    _write_to_files(f"[SYSFORGE][UI]{tag} {_SGR_RE.sub('', message)}\n")


# Whether the pager that has taken stdout's place takes colour; None when stdout
# is itself.
_PAGED_COLOR: bool | None = None


@contextlib.contextmanager
def paged_stdout():
    """While the body runs, :func:`result` colours for the stdout there is now,
    although a pager's pipe is about to take its place."""
    global _PAGED_COLOR
    before, _PAGED_COLOR = _PAGED_COLOR, use_color(sys.stdout)
    try:
        yield
    finally:
        _PAGED_COLOR = before


def result(message: str = "", *, verbatim: bool = False, flush: bool = False) -> None:
    """Print an answer on stdout, where a pipe can read it. Never logged.

    :func:`ui`'s counterpart for a command whose output is its product (a table
    of `state list`). The colour helpers ask about the log's stream, which is
    stderr, so colour they added is removed here when stdout itself is not a
    terminal: `state list | grep` must not match escape codes (4.2.0-B26).

    ``verbatim`` leaves the text as it is, for content that isn't sysforge's own
    words, such as a patch.
    """
    if not (use_color(sys.stdout) if _PAGED_COLOR is None else _PAGED_COLOR):
        message = _SGR_RE.sub("", message)
    elif not verbatim:
        message = decorate(message)
    print(message if verbatim else downgrade_glyphs(message), flush=flush)


def transcript(tag: str, line: str) -> None:
    """Never printed; always written to log files.

    For a child's output that already reached the terminal raw (forwarded
    through a pty), so the run log keeps a copy without echoing it twice at
    any verbosity — e.g. pacman's hook output during an install (3.3.0-B21).
    """
    _write_to_files(f"[SYSFORGE][OUT]{tag} {line}\n")


def fatal(tag: str, message: str, exit_code: int = 1) -> NoReturn:
    """Print an error message, write to log files, and terminate the process.

    The ``SystemExit`` unwinds through ``cli.main``'s ``progress.session()``,
    which releases the progress bar on the way out (3.3.0-F2).
    """
    error(tag, message)
    sys.exit(exit_code)


def error(tag: str, message: str) -> None:
    """Always printed regardless of verbosity. Always written to log files."""
    plain = f"[SYSFORGE][ERROR]{tag} {message}\n"
    print(_format_line("ERROR", tag, message), end="", file=_out())
    _write_to_files(plain)


def warn(tag: str, message: str) -> None:
    """Printed at verbosity >= 1 (-v). Always written to log files."""
    plain = f"[SYSFORGE][WARN]{tag} {message}\n"
    if _VERBOSITY >= 1:
        print(_format_line("WARN", tag, message), end="", file=_out())
    _write_to_files(plain)


def info(tag: str, message: str) -> None:
    """Printed at verbosity >= 2 (-vv). Always written to log files."""
    plain = f"[SYSFORGE][INFO]{tag} {message}\n"
    if _VERBOSITY >= 2:
        print(_format_line("INFO", tag, message), end="", file=_out())
    _write_to_files(plain)


def debug(tag: str, message: str) -> None:
    """
    Printed at verbosity >= 3 (-vvv). Always written to log files.
    Multi-line messages are split and each line is emitted with its own prefix.
    Use for full config/profile/conf body dumps.
    """
    for part in (message.splitlines() or [""]):
        plain = f"[SYSFORGE][DEBUG]{tag} {part}\n"
        if _VERBOSITY >= 3:
            print(_format_line("DEBUG", tag, part), end="", file=_out())
        _write_to_files(plain)

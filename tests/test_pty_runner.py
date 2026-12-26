"""
test_pty_runner.py — unit tests for the pty_runner helper.

These tests spawn small bash/python subprocesses, so they require a working
shell on PATH but no sysforge state.
"""
import io
import os
import sys
import threading
from types import SimpleNamespace

from sysforge.primitives.pty_runner import run_with_pty, strip_ansi


def _capture_stdout_buffer(monkeypatch) -> io.BytesIO:
    """Redirect sys.stdout to an object whose .buffer is an in-memory sink."""
    sink = io.BytesIO()
    fake_stdout = SimpleNamespace(buffer=sink, isatty=lambda: True)
    monkeypatch.setattr(sys, "stdout", fake_stdout)
    return sink


def test_emits_lines_on_newline(tmp_path):
    lines: list[str] = []
    rc = run_with_pty(
        ["bash", "-c", "printf 'a\\nb\\nc\\n'"],
        cwd=tmp_path,
        env={"PATH": "/usr/bin:/bin"},
        line_callback=lines.append,
        forward_bytes=False,
    )
    assert rc == 0
    assert lines == ["a", "b", "c"]


def test_preserves_cr_for_progress_bar_bytes(tmp_path, monkeypatch):
    sink = _capture_stdout_buffer(monkeypatch)
    lines: list[str] = []
    rc = run_with_pty(
        ["bash", "-c", "printf 'x\\rprog 1/3\\rprog 2/3\\nDone\\n'"],
        cwd=tmp_path,
        env={"PATH": "/usr/bin:/bin"},
        line_callback=lines.append,
        forward_bytes=True,
    )
    assert rc == 0
    # Bytes forwarded verbatim include the \r redraws.
    forwarded = sink.getvalue()
    assert b"\r" in forwarded
    assert b"prog 1/3" in forwarded
    assert b"prog 2/3" in forwarded
    # Line callback receives whatever was between newlines, minus trailing \r;
    # intermediate \r-separated segments stay in the string (terminal display
    # semantics don't apply to a captured byte stream — patterns matched via
    # `in` still find their needles regardless of intermediate \r).
    assert lines == ["x\rprog 1/3\rprog 2/3", "Done"]


def test_flushes_trailing_partial_line(tmp_path):
    lines: list[str] = []
    rc = run_with_pty(
        ["bash", "-c", "printf 'final-no-newline'"],
        cwd=tmp_path,
        env={"PATH": "/usr/bin:/bin"},
        line_callback=lines.append,
        forward_bytes=False,
    )
    assert rc == 0
    assert lines == ["final-no-newline"]


def test_isatty_in_child(tmp_path):
    lines: list[str] = []
    rc = run_with_pty(
        [sys.executable, "-c", "import sys; print(sys.stdout.isatty())"],
        cwd=tmp_path,
        env={"PATH": "/usr/bin:/bin"},
        line_callback=lines.append,
        forward_bytes=False,
    )
    assert rc == 0
    assert lines == ["True"]


def _child_rows_cmd() -> list[str]:
    return [
        sys.executable, "-c",
        "import os, sys; print(os.get_terminal_size(sys.stdout.fileno()).lines)",
    ]


def test_no_reserve_gives_child_full_height(tmp_path, monkeypatch):
    # With reserve_bottom_rows defaulting to 0 the child sees the full terminal.
    monkeypatch.setattr(
        "sysforge.primitives.pty_runner.shutil.get_terminal_size",
        lambda fallback=(80, 24): os.terminal_size((80, 30)),
    )
    lines: list[str] = []
    rc = run_with_pty(
        _child_rows_cmd(),
        cwd=tmp_path, env={"PATH": "/usr/bin:/bin"},
        line_callback=lines.append, forward_bytes=False,
    )
    assert rc == 0
    assert lines == ["30"]


def test_reserve_bottom_rows_shrinks_child_winsize(tmp_path, monkeypatch):
    # The progress bar reserves the bottom row; the child must be sized one row
    # shorter so its full-screen redraws never touch the bar row.
    monkeypatch.setattr(
        "sysforge.primitives.pty_runner.shutil.get_terminal_size",
        lambda fallback=(80, 24): os.terminal_size((80, 30)),
    )
    lines: list[str] = []
    rc = run_with_pty(
        _child_rows_cmd(),
        cwd=tmp_path, env={"PATH": "/usr/bin:/bin"},
        line_callback=lines.append, forward_bytes=False,
        reserve_bottom_rows=1,
    )
    assert rc == 0
    assert lines == ["29"]


def _stdin_rows_cmd() -> list[str]:
    return [
        sys.executable, "-c",
        "import os\n"
        "try:\n"
        "    print(os.get_terminal_size(0).lines)\n"
        "except OSError:\n"
        "    print('NOTTY')\n",
    ]


def test_reserve_bottom_rows_also_sizes_child_stdin(tmp_path, monkeypatch):
    # 3.2.0-B3: a winsize belongs to the tty device, not the fd, so sizing only
    # stdout leaves stdin reporting the *unreserved* height of the inherited
    # terminal. Under a reservation the child's stdin must be our pty too.
    monkeypatch.setattr(
        "sysforge.primitives.pty_runner.shutil.get_terminal_size",
        lambda fallback=(80, 24): os.terminal_size((80, 30)),
    )
    lines: list[str] = []
    rc = run_with_pty(
        _stdin_rows_cmd(),
        cwd=tmp_path, env={"PATH": "/usr/bin:/bin"},
        line_callback=lines.append, forward_bytes=False,
        reserve_bottom_rows=1,
    )
    assert rc == 0
    assert lines == ["29"]


def test_no_reserve_leaves_child_stdin_inherited(tmp_path, monkeypatch):
    # Without a reservation there is nothing to protect, so stdin keeps the
    # documented inherit-from-parent behaviour (DEVNULL under pytest capture).
    monkeypatch.setattr(
        "sysforge.primitives.pty_runner.shutil.get_terminal_size",
        lambda fallback=(80, 24): os.terminal_size((80, 30)),
    )
    lines: list[str] = []
    rc = run_with_pty(
        _stdin_rows_cmd(),
        cwd=tmp_path, env={"PATH": "/usr/bin:/bin"},
        line_callback=lines.append, forward_bytes=False,
    )
    assert rc == 0
    assert lines == ["NOTTY"]


# The sandbox shape: makechrootpkg -> sudo -> arch-nspawn -> systemd-nspawn
# --console=autopipe each allocate a *nested* pty, and that inner pty is sized
# from stdin. This child stands in for that whole stack -- it opens its own pty
# and reports the size the innermost process sees, which is the size the
# container's build output actually scrolls within.
_NESTED_PTY_CHILD = """
import os, pty, subprocess, sys
m, s = pty.openpty()
# Mirror what a pty-allocating wrapper does: seed the new pty from stdin.
try:
    import fcntl, struct, termios
    fcntl.ioctl(s, termios.TIOCSWINSZ,
                fcntl.ioctl(0, termios.TIOCGWINSZ, b"\\0" * 8))
except OSError:
    pass
p = subprocess.Popen(
    [sys.executable, "-c",
     "import os; print(os.get_terminal_size(1).lines)"],
    stdin=s, stdout=s, stderr=s, close_fds=True)
os.close(s)
p.wait()
out = b""
while True:
    try:
        c = os.read(m, 4096)
    except OSError:
        break
    if not c:
        break
    out += c
sys.stdout.write(out.decode().strip() + "\\n")
"""


def test_reservation_survives_a_nested_pty(tmp_path, monkeypatch):
    # The regression itself: with stdin inherited the nested pty was sized from
    # the real terminal, so the container scrolled over the reserved bar row and
    # the progress indicator vanished for the whole sandboxed build.
    monkeypatch.setattr(
        "sysforge.primitives.pty_runner.shutil.get_terminal_size",
        lambda fallback=(80, 24): os.terminal_size((80, 30)),
    )
    lines: list[str] = []
    rc = run_with_pty(
        [sys.executable, "-c", _NESTED_PTY_CHILD],
        cwd=tmp_path, env={"PATH": "/usr/bin:/bin"},
        line_callback=lines.append, forward_bytes=False,
        reserve_bottom_rows=1,
    )
    assert rc == 0
    assert [ln for ln in lines if ln.strip()] == ["29"]


def test_returns_nonzero(tmp_path):
    rc = run_with_pty(
        ["bash", "-c", "exit 7"],
        cwd=tmp_path,
        env={"PATH": "/usr/bin:/bin"},
        line_callback=lambda _line: None,
        forward_bytes=False,
    )
    assert rc == 7


def test_forward_bytes_false_does_not_write_stdout(tmp_path, monkeypatch):
    sink = _capture_stdout_buffer(monkeypatch)
    lines: list[str] = []
    rc = run_with_pty(
        ["bash", "-c", "printf 'a\\rb\\rc\\nDone\\n'"],
        cwd=tmp_path,
        env={"PATH": "/usr/bin:/bin"},
        line_callback=lines.append,
        forward_bytes=False,
    )
    assert rc == 0
    assert sink.getvalue() == b""
    assert lines == ["a\rb\rc", "Done"]


def test_off_main_thread_no_signal_install(tmp_path):
    """SIGWINCH install is main-thread-only; off-thread calls must still work."""
    result: dict = {}

    def _worker():
        lines: list[str] = []
        try:
            result["rc"] = run_with_pty(
                ["bash", "-c", "printf 'thread\\n'"],
                cwd=tmp_path,
                env={"PATH": "/usr/bin:/bin"},
                line_callback=lines.append,
                forward_bytes=False,
            )
            result["lines"] = lines
        except Exception as e:
            result["error"] = e

    t = threading.Thread(target=_worker)
    t.start()
    t.join(timeout=10)
    assert "error" not in result, f"unexpected error: {result.get('error')}"
    assert result["rc"] == 0
    assert result["lines"] == ["thread"]


def test_utf8_split_across_chunks(tmp_path):
    """Multi-byte codepoint at a chunk boundary must not crash decoding."""
    lines: list[str] = []
    # Build a long line that crosses the 4096-byte read boundary at a
    # multi-byte codepoint. 4094 ASCII 'a's + 'é' (2 bytes UTF-8) + \n
    # means the byte at offset 4095 (the second byte of é) is in chunk 2.
    payload = "a" * 4094 + "é"
    rc = run_with_pty(
        [sys.executable, "-c",
         f"import sys; sys.stdout.write({payload!r}); sys.stdout.write('\\n')"],
        cwd=tmp_path,
        env={"PATH": "/usr/bin:/bin"},
        line_callback=lines.append,
        forward_bytes=False,
    )
    assert rc == 0
    assert lines == [payload]


def test_idle_callback_flushes_latest_cr_segment(tmp_path):
    """Mimics ninja: emit a few \\r-redrawn status lines, then go quiet."""
    idle: list[str | None] = []
    rc = run_with_pty(
        # printf flushes by default; sleep keeps the pty open while idle.
        ["bash", "-c", "printf 'a\\rb\\rc'; sleep 0.4"],
        cwd=tmp_path,
        env={"PATH": "/usr/bin:/bin"},
        line_callback=lambda _line: None,
        forward_bytes=False,
        idle_callback=idle.append,
        idle_timeout_s=0.05,
    )
    assert rc == 0
    # At least one heartbeat fired during the sleep with the latest
    # \r-overwritten segment ("c"), not the full redraw history.
    assert "c" in idle
    # Every heartbeat is either the latest segment "c" or None (if it fired
    # before any data arrived); we never leak the redraw history.
    assert all(s in (None, "c") for s in idle)


def test_idle_callback_fires_with_none_on_silence(tmp_path):
    """When the child produces no output, idle_callback gets None."""
    idle: list[str | None] = []
    rc = run_with_pty(
        ["bash", "-c", "sleep 0.3"],
        cwd=tmp_path,
        env={"PATH": "/usr/bin:/bin"},
        line_callback=lambda _line: None,
        forward_bytes=False,
        idle_callback=idle.append,
        idle_timeout_s=0.05,
    )
    assert rc == 0
    assert None in idle


def test_strip_ansi_removes_osc8_hyperlinks_inside_tokens():
    """GCC >= 16 wraps quoted option names in OSC-8 hyperlinks under a pty;
    the visible token must survive contiguously for substring matching."""
    line = (
        "cc1plus: error: unrecognized argument to ‘\x1b[K"
        "\x1b]8;;https://gcc.gnu.org/onlinedocs/gcc-16.1.0/gcc/"
        "Optimize-Options.html#index-flto\x1b\\-flto=\x1b]8;;\x1b\\"
        "\x1b[K’ option: ‘\x1b[Kthin\x1b[K’"
    )
    assert strip_ansi(line) == (
        "cc1plus: error: unrecognized argument to "
        "‘-flto=’ option: ‘thin’"
    )


def test_strip_ansi_removes_csi_and_plain_text_passthrough():
    # SGR colors + erase-line, as makepkg emits them.
    assert strip_ansi("\x1b[1m\x1b[31m==> ERROR:\x1b[0m done") == "==> ERROR: done"
    # Text without escapes is returned unchanged.
    assert strip_ansi("plain text 'quoted'") == "plain text 'quoted'"


def test_strip_ansi_tolerates_unterminated_osc():
    # An OSC split across read chunks can reach the matcher unterminated;
    # stripping must not swallow the rest of the line or raise.
    assert strip_ansi("before \x1b]8;;https://example.com") == "before "


def test_strip_ansi_removes_charset_designation_escapes():
    """The exact 3.2.0-B8 corruption. makepkg's message helpers close every
    line with ``ESC ( B`` (designate ASCII into G0) beside the SGR reset. It
    is an nF-class escape — ESC, an intermediate byte, a final byte — which
    none of the OSC/CSI/two-byte-C1 branches match, so the whole sequence
    survived and the non-printing ESC left a bare ``(B`` in the output."""
    assert strip_ansi("==>\x1b(B Retrieving sources...\x1b(B") == "==> Retrieving sources..."
    assert strip_ansi("\x1b(B\x1b[m==> ERROR:\x1b(B") == "==> ERROR:"


def test_strip_ansi_removes_the_other_nf_designations():
    """G1/G2/G3 and the line-drawing set are the same escape class; a fix
    that special-cases ``ESC ( B`` alone just moves the corruption."""
    for seq in ("\x1b(0", "\x1b)B", "\x1b*A", "\x1b+B", "\x1b(1"):
        assert strip_ansi(f"a{seq}b") == "ab", f"{seq!r} survived"


def test_strip_ansi_keeps_an_ordinary_parenthesis():
    """The final byte is only special after ESC — bare text must not lose it."""
    assert strip_ansi("f(x) == (B)") == "f(x) == (B)"


def test_raw_dump_captures_pre_strip_bytes(tmp_path, monkeypatch):
    """3.2.0-B9 instrumentation. The bar's disappearance cannot be diagnosed
    from the normal log: that is written after strip_ansi, so the very
    sequences under suspicion (DECSTBM reset, RIS, alt-screen) are gone by the
    time anything is recorded. The dump is the raw child stream, untouched."""
    dump = tmp_path / "raw.bin"
    monkeypatch.setenv("SYSFORGE_PTY_RAW_DUMP", str(dump))
    lines = []
    rc = run_with_pty(
        ["printf", "a\\033[1;40rb\\033(Bc\\n"],
        cwd=tmp_path, env=dict(os.environ), line_callback=lines.append,
        forward_bytes=False,
    )
    assert rc == 0
    raw = dump.read_bytes()
    assert b"\x1b[1;40r" in raw, f"escape did not survive into the dump: {raw!r}"
    assert b"\x1b(B" in raw
    # The callback is unaffected: run_with_pty relays verbatim and stripping
    # is the caller's job, which is exactly why the dump has to sit here.
    assert lines == ["a\x1b[1;40rb\x1b(Bc"]


def test_raw_dump_records_the_negotiated_winsize(tmp_path, monkeypatch):
    """The other half of the B9 question: whether the reservation actually
    reached the pty, or was lost across the nested-pty layer."""
    dump = tmp_path / "raw.bin"
    monkeypatch.setenv("SYSFORGE_PTY_RAW_DUMP", str(dump))
    run_with_pty(
        ["true"], cwd=tmp_path, env=dict(os.environ),
        line_callback=lambda _l: None, forward_bytes=False,
        reserve_bottom_rows=1,
    )
    header = dump.read_bytes().split(b"\n", 1)[0]
    assert b"winsize" in header and b"reserve=1" in header, header


def test_raw_dump_is_off_without_the_env_var(tmp_path, monkeypatch):
    monkeypatch.delenv("SYSFORGE_PTY_RAW_DUMP", raising=False)
    run_with_pty(["true"], cwd=tmp_path, env=dict(os.environ),
                 line_callback=lambda _l: None, forward_bytes=False)
    assert list(tmp_path.iterdir()) == []


def test_raw_dump_failure_never_breaks_the_build(tmp_path, monkeypatch):
    """Diagnostics are best-effort: an unwritable path must not take the
    build down with it."""
    monkeypatch.setenv("SYSFORGE_PTY_RAW_DUMP", str(tmp_path / "nope" / "x.bin"))
    lines = []
    rc = run_with_pty(["printf", "ok\\n"], cwd=tmp_path, env=dict(os.environ),
                      line_callback=lines.append, forward_bytes=False)
    assert rc == 0 and lines == ["ok"]


# --- 3.2.0-B17: terminal-query forwarding ---------------------------------
#
# A child that queries the terminal (systemd-nspawn asks OSC 11 "what is your
# background colour?") only gets an answer if it owns the real terminal's
# stdin. In the sandbox path it does not — run_with_pty hands it our pty slave
# so the row reservation survives the nested pty (3.2.0-B3). The reply then
# lands unread on sysforge's fd 0 and the tty line discipline echoes it back
# with ECHOCTL, printing `^[]11;rgb:1b1b/1b1b/1b1b^[\` into the build output.


def _osc_query_cmd() -> list[str]:
    """Child emitting nspawn's real query packet, then ordinary text."""
    return [
        "bash", "-c",
        r"printf '\033]11;?\033\\\033[22;2t\033]2;Container foo\033\\"
        r"\033[1;32mbuilding\033[0m\n'",
    ]


def test_terminal_query_not_forwarded_when_child_stdin_is_ours(tmp_path, monkeypatch):
    sink = _capture_stdout_buffer(monkeypatch)
    lines: list[str] = []
    rc = run_with_pty(
        _osc_query_cmd(),
        cwd=tmp_path,
        env={"PATH": "/usr/bin:/bin"},
        line_callback=lines.append,
        forward_bytes=True,
        reserve_bottom_rows=1,
    )
    assert rc == 0
    forwarded = sink.getvalue()
    # The query the terminal would answer into an fd nobody reads.
    assert b"]11;?" not in forwarded
    # Window-manipulation push and the container title that renames the tab.
    assert b"[22;2t" not in forwarded
    assert b"Container foo" not in forwarded
    # Ordinary decoration and text are untouched.
    assert b"\x1b[1;32m" in forwarded
    assert b"building" in forwarded


def test_terminal_query_is_forwarded_when_child_owns_stdin(tmp_path, monkeypatch):
    """With no reservation the child keeps the real stdin, so its query works.

    Filtering there would break a legitimate exchange the child *can* complete,
    so the filter is gated on the same condition that creates the mismatch.
    """
    sink = _capture_stdout_buffer(monkeypatch)
    rc = run_with_pty(
        _osc_query_cmd(),
        cwd=tmp_path,
        env={"PATH": "/usr/bin:/bin"},
        line_callback=lambda _l: None,
        forward_bytes=True,
        reserve_bottom_rows=0,
    )
    assert rc == 0
    assert b"]11;?" in sink.getvalue()


def test_line_callback_still_sees_the_raw_query(tmp_path):
    """Filtering is display-only — classification keeps seeing every byte.

    strip_ansi already removes these on the line path; the two must not become
    two different notions of "what the child said".
    """
    lines: list[str] = []
    run_with_pty(
        _osc_query_cmd(),
        cwd=tmp_path,
        env={"PATH": "/usr/bin:/bin"},
        line_callback=lines.append,
        forward_bytes=False,
        reserve_bottom_rows=1,
    )
    assert any("]11;?" in ln for ln in lines)
    assert strip_ansi("".join(lines)).strip() == "building"


def test_query_filter_handles_a_sequence_split_across_chunks():
    """os.read() boundaries fall wherever the kernel says — byte-at-a-time is
    the worst case, and must drop the query just the same."""
    from sysforge.primitives.pty_runner import _TerminalQueryFilter

    f = _TerminalQueryFilter()
    payload = b"a\x1b]11;?\x1b\\b\x1b[22;2tc"
    out = b"".join(f.feed(bytes([byte])) for byte in payload) + f.flush()
    assert out == b"abc"


def test_query_filter_never_loses_bytes():
    from sysforge.primitives.pty_runner import _TerminalQueryFilter

    f = _TerminalQueryFilter()
    # Dangling ESC with no continuation: held, then released by flush.
    assert f.feed(b"tail\x1b") == b"tail"
    assert f.flush() == b"\x1b"


def test_query_filter_releases_an_overlong_pending_run():
    """A child that opens an OSC and never terminates it must not stall the
    live byte stream forever."""
    from sysforge.primitives.pty_runner import _TerminalQueryFilter, _MAX_PENDING

    f = _TerminalQueryFilter()
    out = f.feed(b"\x1b]0;" + b"x" * (_MAX_PENDING * 2))
    assert out.endswith(b"x")


def test_query_filter_keeps_ordinary_escapes():
    from sysforge.primitives.pty_runner import _TerminalQueryFilter

    f = _TerminalQueryFilter()
    seq = b"\x1b[1;32mgreen\x1b[0m\x1b[2K\x1b]8;;http://x\x07link\x1b(B"
    assert f.feed(seq) + f.flush() == seq


# --- Repaint at stream boundaries while forwarding (3.3.0-F2) ---------------
#
# While a raw byte stream is forwarded the terminal can be mid-escape or
# mid-UTF-8 at any moment, and a bar frame written there would corrupt both.
# _StreamBoundary tracks whether the forwarded stream sits between sequences;
# run_with_pty only asks the display to repaint when it does.

import contextlib  # noqa: E402
import itertools  # noqa: E402
import time  # noqa: E402

import pytest  # noqa: E402

from sysforge.primitives import pacman, progress_hooks, pty_runner  # noqa: E402
from sysforge.primitives.pty_runner import _StreamBoundary  # noqa: E402

_COMPLETE_SEQUENCES = [
    pytest.param(b"\x1b[31m", id="csi-sgr"),
    pytest.param(b"\x1b[?25l", id="csi-private"),
    pytest.param(b"\x1b]8;;https://example.org\x07", id="osc-bel"),
    pytest.param(b"\x1b]0;title\x1b\\", id="osc-st"),
    pytest.param(b"\x1bP1$r0m\x1b\\", id="dcs"),
    pytest.param(b"\x1b_payload\x1b\\", id="apc"),
    pytest.param(b"\x1b(B", id="nf-charset"),
    pytest.param(b"\x1b7", id="two-byte-esc"),
    pytest.param("é".encode(), id="utf8-2"),
    pytest.param("€".encode(), id="utf8-3"),
    pytest.param("😀".encode(), id="utf8-4"),
]


def test_plain_text_is_at_a_boundary():
    b = _StreamBoundary()
    assert b.at_boundary
    b.feed(b"hello\r\nworld [1/9] ninja")
    assert b.at_boundary


@pytest.mark.parametrize("seq", _COMPLETE_SEQUENCES)
def test_a_sequence_split_at_every_byte_is_mid_sequence(seq):
    for k in range(1, len(seq)):
        b = _StreamBoundary()
        b.feed(b"x" + seq[:k])
        assert not b.at_boundary, (seq, k)
        b.feed(seq[k:] + b"y")
        assert b.at_boundary, (seq, k)


@pytest.mark.parametrize("seq", _COMPLETE_SEQUENCES)
def test_byte_at_a_time_reaches_a_boundary_only_at_the_end(seq):
    b = _StreamBoundary()
    for i, byte in enumerate(seq):
        b.feed(bytes([byte]))
        assert b.at_boundary == (i == len(seq) - 1), (seq, i)


def test_an_escape_inside_a_csi_starts_a_new_sequence():
    b = _StreamBoundary()
    b.feed(b"\x1b[3\x1b[0m")
    assert b.at_boundary


class _RecordingHooks:
    """A display that records when it is asked to repaint, and what the
    forwarded stream held at that moment."""

    def __init__(self, sink: io.BytesIO) -> None:
        self.sink = sink
        self.events: list[str] = []
        self.refreshes: list[tuple[float, bytes]] = []

    @contextlib.contextmanager
    def forwarding_output(self):
        self.events.append("forwarding-enter")
        try:
            yield
        finally:
            self.events.append("forwarding-exit")

    def refresh(self) -> None:
        self.events.append("refresh")
        self.refreshes.append((time.monotonic(), self.sink.getvalue()))

    def reserved_rows(self) -> int:
        return 0


@pytest.fixture
def recording_hooks(monkeypatch):
    # The stdout sink is installed by each test body, not here: pytest puts
    # its own sys.stdout back between fixture setup and the test call.
    rec = _RecordingHooks(io.BytesIO())
    prior = progress_hooks.hooks()
    progress_hooks.register(rec)
    monkeypatch.setattr(pty_runner, "_REFRESH_S", 0.05)
    yield rec
    progress_hooks.register(prior)


_SPLIT_CHILD = (
    "import os, time\n"
    "os.write(1, b'A\\x1b[3'); time.sleep(0.3)\n"          # mid-CSI
    "os.write(1, b'1mB\\xe2\\x82'); time.sleep(0.3)\n"     # mid-codepoint
    "os.write(1, b'\\xacC\\n'); time.sleep(0.3)\n"         # at a boundary
)


def test_refresh_happens_only_at_stream_boundaries(tmp_path, recording_hooks, monkeypatch):
    rec = recording_hooks
    rec.sink = _capture_stdout_buffer(monkeypatch)
    rc = run_with_pty(
        [sys.executable, "-c", _SPLIT_CHILD],
        cwd=tmp_path, env={"PATH": "/usr/bin:/bin"},
        line_callback=lambda _l: None, forward_bytes=True,
    )
    assert rc == 0
    assert rec.refreshes, rec.events
    for _when, forwarded in rec.refreshes:
        b = _StreamBoundary()
        b.feed(forwarded)
        assert b.at_boundary, forwarded
    # The stream did reach a boundary, and a refresh followed it.
    assert any(f.endswith(b"C\r\n") for _w, f in rec.refreshes), rec.refreshes[-3:]
    times = [w for w, _f in rec.refreshes]
    assert all(b - a >= 0.045 for a, b in itertools.pairwise(times))
    assert rec.events[0] == "forwarding-enter"
    assert rec.events[-1] == "forwarding-exit"


def test_resize_repaints_before_the_next_chunk_is_forwarded(tmp_path, recording_hooks, monkeypatch):
    """A resize resets the emulator's scroll region to the full screen, so
    every forwarded line until the next repaint can scroll the bar row into
    the output. Don't wait out the refresh throttle: repaint before the
    first chunk that follows the resize."""
    monkeypatch.setattr(pty_runner, "_REFRESH_S", 30.0)
    rec = recording_hooks
    rec.sink = _capture_stdout_buffer(monkeypatch)
    child = (
        "import os, signal, time\n"
        "os.write(1, b'A\\n'); time.sleep(0.3)\n"
        "os.kill(os.getppid(), signal.SIGWINCH); time.sleep(0.3)\n"
        "os.write(1, b'B\\n'); time.sleep(0.3)\n"
    )
    rc = run_with_pty(
        [sys.executable, "-c", child],
        cwd=tmp_path, env={"PATH": "/usr/bin:/bin"},
        line_callback=lambda _l: None, forward_bytes=True,
    )
    assert rc == 0
    assert [f for _w, f in rec.refreshes] == [b"A\r\n"], rec.refreshes


def test_no_forwarding_hooks_without_forward_bytes(tmp_path, recording_hooks, monkeypatch):
    recording_hooks.sink = _capture_stdout_buffer(monkeypatch)
    rc = run_with_pty(
        [sys.executable, "-c", _SPLIT_CHILD],
        cwd=tmp_path, env={"PATH": "/usr/bin:/bin"},
        line_callback=lambda _l: None, forward_bytes=False,
    )
    assert rc == 0
    assert recording_hooks.events == []


def test_a_child_stuck_mid_escape_does_not_spin(tmp_path, recording_hooks, monkeypatch):
    """Refresh is deferred, never forced — and deferring must not turn the
    select loop into a busy wait while the stream sits mid-sequence."""
    calls = []
    real_select = pty_runner.select.select

    def counting_select(*args, **kwargs):
        calls.append(1)
        return real_select(*args, **kwargs)

    monkeypatch.setattr(pty_runner.select, "select", counting_select)
    recording_hooks.sink = _capture_stdout_buffer(monkeypatch)
    rc = run_with_pty(
        [sys.executable, "-c", "import os, time; os.write(1, b'\\x1b[3'); time.sleep(0.5)"],
        cwd=tmp_path, env={"PATH": "/usr/bin:/bin"},
        line_callback=lambda _l: None, forward_bytes=True,
    )
    assert rc == 0
    assert len(calls) < 50, len(calls)
    assert all(not f.endswith(b"\x1b[3") for _w, f in recording_hooks.refreshes)


def test_a_failing_refresh_never_breaks_the_build(tmp_path, recording_hooks, monkeypatch):
    def boom():
        raise RuntimeError("display gone")

    monkeypatch.setattr(recording_hooks, "refresh", boom)
    recording_hooks.sink = _capture_stdout_buffer(monkeypatch)
    rc = run_with_pty(
        [sys.executable, "-c", "import time; print('a', flush=True); time.sleep(0.2); print('b')"],
        cwd=tmp_path, env={"PATH": "/usr/bin:/bin"},
        line_callback=lambda _l: None, forward_bytes=True,
    )
    assert rc == 0


# ---------------------------------------------------------------------------
# interactive=True: the two-way proxy (3.2.0-F19)
# ---------------------------------------------------------------------------

_INTERACTIVE_CHILD = (
    "import os, sys\n"
    "print('tty' if os.isatty(0) else 'notty', flush=True)\n"
    "fd = os.open('/dev/tty', os.O_RDWR)\n"  # needs a controlling terminal
    "os.close(fd)\n"
    "print('ctty-ok', flush=True)\n"
    "line = sys.stdin.readline().strip()\n"
    "print('got ' + line, flush=True)\n"
    "sys.exit(3)\n"
)


def _pipe_stdin(monkeypatch, data: bytes):
    r, w = os.pipe()
    os.write(w, data)
    os.close(w)
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(fileno=lambda: r))
    return r


def test_interactive_proxy_pumps_stdin_and_owns_a_controlling_tty(tmp_path, monkeypatch):
    sink = _capture_stdout_buffer(monkeypatch)
    _pipe_stdin(monkeypatch, b"typed-answer\n")
    lines: list[str] = []
    rc = run_with_pty(
        [sys.executable, "-c", _INTERACTIVE_CHILD],
        cwd=tmp_path, env={"PATH": "/usr/bin:/bin"},
        line_callback=lines.append, forward_bytes=False, interactive=True,
    )
    assert rc == 3
    # The child's stdin is the pty, it can open /dev/tty, and it read what
    # the parent's stdin carried. The pty also echoes the typed line, and
    # since the pipe is pumped at once that echo may come first.
    assert "tty" in lines and "notty" not in lines
    assert "ctty-ok" in lines
    assert "got typed-answer" in lines
    # interactive forces forwarding even when the caller passed False.
    assert b"got typed-answer" in sink.getvalue()


def test_interactive_proxy_restores_a_terminal_stdin(tmp_path, monkeypatch):
    import pty as _pty
    import termios
    _capture_stdout_buffer(monkeypatch)
    master, slave = _pty.openpty()
    try:
        before = termios.tcgetattr(slave)
        monkeypatch.setattr(sys, "stdin", SimpleNamespace(fileno=lambda: slave))
        rc = run_with_pty(
            [sys.executable, "-c", "print('done')"],
            cwd=tmp_path, env={"PATH": "/usr/bin:/bin"},
            line_callback=lambda _l: None, forward_bytes=True, interactive=True,
        )
        assert rc == 0
        # Raw mode for the run, cooked mode restored after it.
        assert termios.tcgetattr(slave) == before
    finally:
        os.close(master)
        os.close(slave)


# ---------------------------------------------------------------------------
# 4.0.1-F6: the terminal is taken back when a full-screen UI closes
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("enter, leave", [
    (b"\x1b[?1049h", b"\x1b[?1049l"),
    (b"\x1b[?47h", b"\x1b[?47l"),
    (b"\x1b[?1;1049h", b"\x1b[?1049;25l"),
])
def test_alt_screen_exit_is_seen_wherever_the_reads_split_it(enter, leave):
    stream = b"make nconfig\r\n" + enter + b"\x1b[Hmenu" + leave + b"  CC  a.o\r\n"
    for cut in range(len(stream) + 1):
        watch = pty_runner._AltScreenWatch()
        assert [watch.feed(stream[:cut]), watch.feed(stream[cut:])].count(True) == 1, cut


def test_alt_screen_exit_needs_an_enter_and_ignores_an_open_ui():
    assert not pty_runner._AltScreenWatch().feed(b"\x1b[?1049l\x1b[?25l text")
    assert not pty_runner._AltScreenWatch().feed(b"\x1b[?1049h menu \x1b[?25h")


_UI_CHILD = (
    "import os, sys, time\n"
    "def rows(): return os.get_terminal_size(1).lines\n"
    "print('before', rows(), flush=True)\n"
    "if 'ui' in sys.argv:\n"
    "    os.write(1, b'\\x1b[?1049hmenu\\x1b[?10'); time.sleep(0.2)\n"
    "    os.write(1, b'49l'); time.sleep(0.3)\n"
    "print('after', rows(), flush=True)\n"
    "print('got', sys.stdin.readline().strip(), flush=True)\n"
)


@pytest.mark.parametrize("ui, after, calls", [("ui", "after 23", 1), ("no-ui", "after 24", 0)])
def test_closing_a_ui_hands_the_bottom_row_back(tmp_path, monkeypatch, ui, after, calls):
    """The child loses a row only once its UI has closed, and its stdin is
    still the user's afterwards."""
    monkeypatch.setattr(pty_runner.shutil, "get_terminal_size",
                        lambda fallback=None: os.terminal_size((80, 24)))
    sink = _capture_stdout_buffer(monkeypatch)
    _pipe_stdin(monkeypatch, b"typed\n")
    seen: list[bytes] = []
    lines: list[str] = []

    def released() -> int:
        seen.append(sink.getvalue())
        return 1

    rc = run_with_pty(
        [sys.executable, "-c", _UI_CHILD, ui], cwd=tmp_path, env={"PATH": "/usr/bin:/bin"},
        line_callback=lambda line: lines.append(strip_ansi(line)),
        forward_bytes=True, interactive=True, on_screen_released=released,
    )
    assert rc == 0
    assert any("before 24" in line for line in lines), lines
    assert any(after in line for line in lines), lines
    assert "got typed" in lines
    assert len(seen) == calls
    # Called after the whole exit sequence went out, never inside it.
    assert all(out.endswith(b"\x1b[?1049l") for out in seen)


def test_a_failing_release_callback_never_breaks_the_build(tmp_path, monkeypatch):
    _capture_stdout_buffer(monkeypatch)
    _pipe_stdin(monkeypatch, b"typed\n")

    def boom() -> int:
        raise RuntimeError("display gone")

    assert run_with_pty(
        [sys.executable, "-c", _UI_CHILD, "ui"], cwd=tmp_path, env={"PATH": "/usr/bin:/bin"},
        line_callback=lambda _l: None, forward_bytes=True, interactive=True,
        on_screen_released=boom,
    ) == 0


# ---------------------------------------------------------------------------
# 3.5.0-B121: cargo frames drawn at a fixed width, clipped to the live width
# ---------------------------------------------------------------------------

def _frame(done: int, total: int = 31, width: int = 100) -> bytes:
    """One cargo progress frame as the sandbox's forced width draws it."""
    bar = ("=" * done + ">").ljust(28)[:28]
    text = f"    Building [{bar}] {done}/{total}: c{done}, c{done + 1}"
    return (b"\x1b[1m\x1b[96m    Building\x1b[0m"
            + text[len("    Building"):].ljust(width - 2).encode() + b"\r")


def _compiling(n: int, colour: bool = True) -> bytes:
    if not colour:
        return b"   Compiling c%d v0.1.0\r\n" % n
    return b"\x1b[K\x1b[1m\x1b[92m   Compiling\x1b[0m c%d v0.1.0\r\n" % n


def _cargo_stream(width: int = 100, colour: bool = True) -> bytes:
    """Cargo erases a frame (``ESC[K``) only when it may colour its output; the
    sandbox's piped, uncoloured cargo just lets the next line overwrite it."""
    out = b""
    for n in range(1, 12):
        out += _compiling(n, colour) + _frame(n, width=width)
    return out + (b"\x1b[K" if colour else b"") + b"    Finished `dev` profile\r\n"


def _screen(stream: bytes, cols: int) -> list[str]:
    """A minimal terminal: autowrap, \\r, \\n, ESC[K; other escapes ignored.
    Returns every row written, scrollback included."""
    from sysforge.primitives.pty_runner import _ANSI_ESCAPE_RE
    rows, row, col = [[]], 0, 0
    text = stream.decode()
    pos = 0
    while pos < len(text):
        m = _ANSI_ESCAPE_RE.match(text, pos)
        if m:
            if m.group() == "\x1b[K":
                del rows[row][col:]
            pos = m.end()
            continue
        ch = text[pos]
        pos += 1
        if ch == "\r":
            col = 0
        elif ch == "\n":
            row += 1
            if row == len(rows):
                rows.append([])
        else:
            if col == cols:  # pending wrap
                row, col = row + 1, 0
                if row == len(rows):
                    rows.append([])
            line = rows[row]
            line.extend(" " * (col + 1 - len(line)))
            line[col] = ch
            col += 1
    return ["".join(r).rstrip() for r in rows]


def _frame_rows(rows):
    return [r for r in rows if "Building" in r or "=>" in r or "/31" in r]


def test_unclipped_frames_wider_than_the_window_leave_rows_behind():
    """The bug, in the model: frames drawn for 100 columns on a 70-column
    terminal wrap, and each \\r redraws only the wrapped half."""
    rows = _screen(_cargo_stream(width=100), cols=70)
    assert len(_frame_rows(rows)) > 1


def test_clipped_frames_leave_no_fragment_above_the_live_row():
    from sysforge.primitives.pty_runner import _CargoFrameClip
    clip = _CargoFrameClip(cols=70)
    out = clip.feed(_cargo_stream(width=100)) + clip.flush()
    rows = _screen(out, cols=70)
    assert _frame_rows(rows) == []          # the last frame was erased by Finished
    assert sum("Compiling" in r for r in rows) == 11


def test_uncoloured_frames_are_erased_before_the_next_line():
    """Uncoloured cargo never sends ESC[K: a shorter `Compiling` line written
    over a frame left its `] 3/31: c3, c4` tail on screen."""
    from sysforge.primitives.pty_runner import _CargoFrameClip
    stream = _cargo_stream(width=100, colour=False)
    assert any("] " in r for r in _screen(stream, cols=100))   # the bug, in the model
    for cols in (70, 100, 140):
        clip = _CargoFrameClip(cols=cols)
        rows = _screen(clip.feed(stream) + clip.flush(), cols=cols)
        assert _frame_rows(rows) == [] and not any("] " in r for r in rows), cols
        assert sum("Compiling" in r for r in rows) == 11


def test_a_frame_still_on_screen_at_the_end_is_erased():
    from sysforge.primitives.pty_runner import _CargoFrameClip
    clip = _CargoFrameClip(cols=100)
    rows = _screen(clip.feed(_compiling(1, colour=False) + _frame(1)) + clip.flush(), cols=100)
    assert _frame_rows(rows) == []


def test_clip_is_independent_of_where_reads_split():
    from sysforge.primitives.pty_runner import _CargoFrameClip
    for colour in (True, False):
        stream = _cargo_stream(width=100, colour=colour)
        whole = _CargoFrameClip(cols=70)
        want = whole.feed(stream) + whole.flush()
        for step in (1, 2, 3, 7, 64):
            clip = _CargoFrameClip(cols=70)
            got = b"".join(clip.feed(stream[i:i + step]) for i in range(0, len(stream), step))
            assert got + clip.flush() == want, (colour, step)


def test_clip_leaves_frames_that_fit_and_other_lines_alone():
    from sysforge.primitives.pty_runner import _CargoFrameClip
    stream = _cargo_stream(width=60) + b"==> Leaving fakeroot environment.\r\n"
    clip = _CargoFrameClip(cols=100)
    assert clip.feed(stream) + clip.flush() == stream


def test_clip_does_not_hold_back_a_line_that_cannot_be_a_frame():
    """A prompt or a partial line must reach the terminal as it arrives."""
    from sysforge.primitives.pty_runner import _CargoFrameClip
    clip = _CargoFrameClip(cols=40)
    assert clip.feed(b"==> Validating source files") == b"==> Validating source files"
    assert clip.feed(b"   Compiling c1") == b"   Compiling c1"


def test_clip_visible_counts_only_printing_characters():
    from sysforge.primitives.pty_runner import _clip_visible
    seg = b"\x1b[1mBuilding\x1b[0m [====]"
    assert _clip_visible(seg, 100) == seg
    assert _clip_visible(seg, 8) == b"\x1b[1mBuilding\x1b[0m\x1b[0m"
    assert _clip_visible(seg, 10) == b"\x1b[1mBuilding\x1b[0m [\x1b[0m"


def test_run_with_pty_clips_only_when_asked(tmp_path, monkeypatch):
    frame = "    Building [=====>      ] 3/9: " + "x" * 200
    for clip, wide in ((False, True), (True, False)):
        sink = _capture_stdout_buffer(monkeypatch)
        run_with_pty(["bash", "-c", f"printf '{frame}\\r'"], cwd=tmp_path,
                     env={"PATH": "/usr/bin:/bin"}, line_callback=lambda _l: None,
                     forward_bytes=True, clip_cargo_frames=clip)
        assert ("x" * 150 in sink.getvalue().decode()) is wide


# ---------------------------------------------------------------------------
# 4.1.0-B16: a child's own question pauses the clock
# ---------------------------------------------------------------------------

class _PromptHooks:
    """Records when the terminal is yielded, against what was forwarded."""

    def __init__(self, out: io.BytesIO):
        self.out = out
        self.events: list[tuple[str, bytes]] = []

    def refresh(self):
        pass

    def forwarding_output(self):
        return contextlib.nullcontext()

    @contextlib.contextmanager
    def yield_terminal(self, kind="prompt"):
        self.events.append((f"yield {kind}", self.out.getvalue()))
        try:
            yield
        finally:
            self.events.append(("back", self.out.getvalue()))


_ASKING_CHILD = """
import sys, time
print("Total Installed Size:  173.24 MiB")
sys.stdout.write(sys.argv[1]); sys.stdout.flush()
time.sleep(0.3)
print("(1/2) installing", flush=True)
"""


def _ask(tmp_path, monkeypatch, prompt):
    out = _capture_stdout_buffer(monkeypatch)
    hooks = _PromptHooks(out)
    monkeypatch.setattr(progress_hooks, "_impl", hooks)
    lines: list[str] = []
    rc = run_with_pty(
        [sys.executable, "-c", _ASKING_CHILD, prompt], cwd=tmp_path,
        env=os.environ.copy(), line_callback=lines.append, forward_bytes=True,
        prompt_re=pacman._PROMPT_RE)
    return rc, hooks.events, lines


@pytest.mark.parametrize("prompt", [
    ":: Proceed with installation? [Y/n] ",
    "\x1b[1;34m::\x1b[0m\x1b[1m Proceed with installation? [Y/n] \x1b[0m",
    ":: Procéder à l'installation ? [O/n] ",
    "Enter a number (default=1): ",
])
def test_a_child_waiting_for_an_answer_yields_the_terminal(tmp_path, monkeypatch, prompt):
    rc, events, lines = _ask(tmp_path, monkeypatch, prompt)
    assert rc == 0
    assert [e for e, _ in events] == ["yield prompt", "back"]
    # From the question being on screen until the child's next output.
    assert all(b"installing" not in seen for _, seen in events)
    assert "173.24" in events[0][1].decode()
    assert any("installing" in line for line in lines)


@pytest.mark.parametrize("text", [
    "(1/2) checking keys in keyring  [####----]  50%",
    "compiling [3/7] foo.c",
    "[Y/n] answered\n",
])
def test_ordinary_unfinished_output_is_not_a_question(tmp_path, monkeypatch, text):
    _rc, events, _lines = _ask(tmp_path, monkeypatch, text)
    assert events == []


def test_a_child_that_dies_at_its_question_gives_the_terminal_back(tmp_path, monkeypatch):
    out = _capture_stdout_buffer(monkeypatch)
    hooks = _PromptHooks(out)
    monkeypatch.setattr(progress_hooks, "_impl", hooks)
    rc = run_with_pty(
        [sys.executable, "-c",
         "import sys; sys.stdout.write('Proceed? [Y/n] '); sys.stdout.flush(); sys.exit(1)"],
        cwd=tmp_path, env=os.environ.copy(), line_callback=lambda _l: None,
        forward_bytes=True, prompt_re=pacman._PROMPT_RE)
    assert rc == 1
    assert [e for e, _ in hooks.events] == ["yield prompt", "back"]

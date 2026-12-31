"""
test_log.py — unit tests for sysforge.log structured logging.

Covers:
    set_verbosity / get_verbosity   — clamping, get/set round-trip
    error / warn / info / debug     — verbosity gating on stderr,
                                      unconditional write to log files,
                                      correct [SYSFORGE][LEVEL][TAG] format
    debug                           — multiline split, empty string
    open/close_unified_log          — file creation, parent mkdir, session header,
                                      purge mode, success+persist combos
    open/close_pkg_log              — same lifecycle, append mode
    _write_to_files                 — both handles written simultaneously,
                                      no crash when handle is None
    simultaneous unified + pkg log  — message written to both files
"""
import contextlib
import re
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import sysforge.log as log


# ---------------------------------------------------------------------------
# Fixture: reset module-level state around every test
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _log_reset():
    """Close any open handles and restore verbosity after each test."""
    saved = log.get_verbosity()
    yield
    # Close handles defensively (tests may leave them open on failure)
    if log._unified_log_fh is not None:
        with contextlib.suppress(Exception):
            log._unified_log_fh.close()
        log._unified_log_fh = None
    if log._pkg_log_fh is not None:
        with contextlib.suppress(Exception):
            log._pkg_log_fh.close()
        log._pkg_log_fh = None
    log.set_verbosity(saved)
    log._DRY_RUN = False


# ---------------------------------------------------------------------------
# set_verbosity / get_verbosity
# ---------------------------------------------------------------------------

def test_set_get_verbosity():
    log.set_verbosity(2)
    assert log.get_verbosity() == 2


def test_set_verbosity_clamps_negative():
    log.set_verbosity(-5)
    assert log.get_verbosity() == 0


def test_set_verbosity_zero():
    log.set_verbosity(0)
    assert log.get_verbosity() == 0


def test_set_verbosity_high():
    log.set_verbosity(3)
    assert log.get_verbosity() == 3


# ---------------------------------------------------------------------------
# Log format
# ---------------------------------------------------------------------------

def test_error_format(capsys):
    log.set_verbosity(0)
    log.error("[TAG]", "something broke")
    out = capsys.readouterr().err
    assert out == "[SYSFORGE][ERROR][TAG] something broke\n"


def test_warn_format(capsys):
    log.set_verbosity(1)
    log.warn("[TAG]", "careful")
    out = capsys.readouterr().err
    assert out == "[SYSFORGE][WARN][TAG] careful\n"


def test_info_format(capsys):
    log.set_verbosity(2)
    log.info("[TAG]", "hello")
    out = capsys.readouterr().err
    assert out == "[SYSFORGE][INFO][TAG] hello\n"


def test_debug_format(capsys):
    log.set_verbosity(3)
    log.debug("[TAG]", "verbose")
    out = capsys.readouterr().err
    assert out == "[SYSFORGE][DEBUG][TAG] verbose\n"


# ---------------------------------------------------------------------------
# Verbosity gating on stderr
# ---------------------------------------------------------------------------

def test_error_always_shown(capsys):
    log.set_verbosity(0)
    log.error("[X]", "msg")
    assert "[SYSFORGE][ERROR]" in capsys.readouterr().err


def test_warn_suppressed_at_v0(capsys):
    log.set_verbosity(0)
    log.warn("[X]", "msg")
    assert capsys.readouterr().err == ""


def test_warn_shown_at_v1(capsys):
    log.set_verbosity(1)
    log.warn("[X]", "msg")
    assert "[SYSFORGE][WARN]" in capsys.readouterr().err


def test_info_suppressed_at_v1(capsys):
    log.set_verbosity(1)
    log.info("[X]", "msg")
    assert capsys.readouterr().err == ""


def test_info_shown_at_v2(capsys):
    log.set_verbosity(2)
    log.info("[X]", "msg")
    assert "[SYSFORGE][INFO]" in capsys.readouterr().err


def test_debug_suppressed_at_v2(capsys):
    log.set_verbosity(2)
    log.debug("[X]", "msg")
    assert capsys.readouterr().err == ""


def test_debug_shown_at_v3(capsys):
    log.set_verbosity(3)
    log.debug("[X]", "msg")
    assert "[SYSFORGE][DEBUG]" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# debug — multiline splitting
# ---------------------------------------------------------------------------

def test_debug_multiline_splits_lines(capsys):
    log.set_verbosity(3)
    log.debug("[X]", "line1\nline2\nline3")
    out = capsys.readouterr().err
    lines = out.splitlines()
    assert len(lines) == 3
    assert all("[SYSFORGE][DEBUG][X]" in ln for ln in lines)
    assert "line1" in lines[0]
    assert "line2" in lines[1]
    assert "line3" in lines[2]


def test_debug_empty_string(capsys):
    log.set_verbosity(3)
    log.debug("[X]", "")
    out = capsys.readouterr().err
    assert out == "[SYSFORGE][DEBUG][X] \n"


# ---------------------------------------------------------------------------
# open / close unified log
# ---------------------------------------------------------------------------

def test_open_unified_log_creates_file(tmp_path):
    path = tmp_path / "sub" / "sysforge.log"
    log.open_unified_log(path)
    assert path.exists()
    log.close_unified_log(success=False, persist=True)


def test_open_unified_log_creates_parent_dirs(tmp_path):
    path = tmp_path / "a" / "b" / "c" / "sysforge.log"
    log.open_unified_log(path)
    assert path.parent.is_dir()
    log.close_unified_log(success=False, persist=True)


def test_open_unified_log_writes_session_header(tmp_path):
    path = tmp_path / "sysforge.log"
    log.open_unified_log(path, label="sysforge run toolchain")
    log.close_unified_log(success=False, persist=True)
    content = path.read_text()
    assert "# sysforge run toolchain:" in content  # 3.5.0-B36: the command, not "pipeline"
    assert "─" in content  # separator line


def test_open_unified_log_appends_by_default(tmp_path):
    path = tmp_path / "sysforge.log"
    path.write_text("existing\n")
    log.open_unified_log(path, purge=False)
    log.close_unified_log(success=False, persist=True)
    content = path.read_text()
    assert content.startswith("existing\n")


def test_open_unified_log_purge_truncates(tmp_path):
    path = tmp_path / "sysforge.log"
    path.write_text("old content\n")
    log.open_unified_log(path, purge=True)
    log.close_unified_log(success=False, persist=True)
    content = path.read_text()
    assert "old content" not in content


def test_close_unified_log_success_no_persist_leaves_marker(tmp_path):
    path = tmp_path / "sysforge.log"
    log.open_unified_log(path)
    log.info("[X]", "some message")
    log.close_unified_log(success=True, persist=False)
    content = path.read_text()
    assert content == log._CLEARED_MARKER


def test_close_unified_log_success_persist_keeps_content(tmp_path):
    path = tmp_path / "sysforge.log"
    log.set_verbosity(2)
    log.open_unified_log(path)
    log.info("[X]", "important")
    log.close_unified_log(success=True, persist=True)
    content = path.read_text()
    assert "important" in content


def test_close_unified_log_failure_keeps_content(tmp_path):
    path = tmp_path / "sysforge.log"
    log.set_verbosity(2)
    log.open_unified_log(path)
    log.info("[X]", "debug info")
    log.close_unified_log(success=False, persist=False)
    content = path.read_text()
    assert "debug info" in content


def test_close_unified_log_noop_when_not_open():
    # Should not raise
    log.close_unified_log(success=True)
    log.close_unified_log(success=False)


def test_unified_log_handle_none_after_close(tmp_path):
    path = tmp_path / "sysforge.log"
    log.open_unified_log(path)
    log.close_unified_log(success=False, persist=True)
    assert log._unified_log_fh is None


# ---------------------------------------------------------------------------
# open / close per-package log
# ---------------------------------------------------------------------------

def test_open_pkg_log_creates_file(tmp_path):
    path = tmp_path / "mypkg" / "sysforge_mypkg.log"
    log.open_pkg_log(path)
    assert path.exists()
    log.close_pkg_log(success=False, persist=True)


def test_open_pkg_log_appends(tmp_path):
    path = tmp_path / "pkg" / "sysforge_pkg.log"
    path.parent.mkdir()
    path.write_text("prior\n")
    log.open_pkg_log(path)
    log.close_pkg_log(success=False, persist=True)
    content = path.read_text()
    assert content.startswith("prior\n")


def test_open_pkg_log_writes_session_header(tmp_path):
    path = tmp_path / "mypkg" / "sysforge_mypkg.log"
    log.open_pkg_log(path)
    log.close_pkg_log(success=False, persist=True)
    content = path.read_text()
    assert "sysforge build" in content


def test_close_pkg_log_success_no_persist_leaves_marker(tmp_path):
    path = tmp_path / "pkg" / "sysforge_pkg.log"
    log.open_pkg_log(path)
    log.close_pkg_log(success=True, persist=False)
    assert path.read_text() == log._CLEARED_MARKER


def test_close_pkg_log_success_persist_keeps_content(tmp_path):
    path = tmp_path / "pkg" / "sysforge_pkg.log"
    log.set_verbosity(2)
    log.open_pkg_log(path)
    log.info("[X]", "keepme")
    log.close_pkg_log(success=True, persist=True)
    assert "keepme" in path.read_text()


def test_close_pkg_log_failure_keeps_content(tmp_path):
    path = tmp_path / "pkg" / "sysforge_pkg.log"
    log.set_verbosity(2)
    log.open_pkg_log(path)
    log.info("[X]", "diag")
    log.close_pkg_log(success=False, persist=False)
    assert "diag" in path.read_text()


def test_close_pkg_log_noop_when_not_open():
    log.close_pkg_log(success=True)
    log.close_pkg_log(success=False)


# ---------------------------------------------------------------------------
# Messages written to log files (always, regardless of verbosity)
# ---------------------------------------------------------------------------

def test_messages_written_to_unified_log_at_any_verbosity(tmp_path):
    path = tmp_path / "sysforge.log"
    log.set_verbosity(0)   # only errors on stderr
    log.open_unified_log(path)
    log.warn("[X]", "warnmsg")
    log.info("[X]", "infomsg")
    log.debug("[X]", "debugmsg")
    log.close_unified_log(success=False, persist=True)
    content = path.read_text()
    assert "warnmsg" in content
    assert "infomsg" in content
    assert "debugmsg" in content


def test_messages_written_to_pkg_log_at_any_verbosity(tmp_path):
    path = tmp_path / "pkg" / "sysforge_pkg.log"
    log.set_verbosity(0)
    log.open_pkg_log(path)
    log.debug("[X]", "deepdebug")
    log.close_pkg_log(success=False, persist=True)
    assert "deepdebug" in path.read_text()


# ---------------------------------------------------------------------------
# Simultaneous unified + per-package log
# ---------------------------------------------------------------------------

def test_message_written_to_both_logs(tmp_path):
    upath = tmp_path / "sysforge.log"
    ppath = tmp_path / "pkg" / "sysforge_pkg.log"
    log.set_verbosity(0)
    log.open_unified_log(upath)
    log.open_pkg_log(ppath)
    log.error("[X]", "bothsides")
    log.close_unified_log(success=False, persist=True)
    log.close_pkg_log(success=False, persist=True)
    assert "bothsides" in upath.read_text()
    assert "bothsides" in ppath.read_text()


# ---------------------------------------------------------------------------
# Per-line date and time stamp in file logs (3.5.0-F5, 4.0.1-B16)
# ---------------------------------------------------------------------------

_STAMPED = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} \[SYSFORGE\]\[(\w+)\](\[\w+\]) (.*)$")


def _body_lines(path):
    return [ln for ln in path.read_text().splitlines() if not ln.startswith("#")]


def test_file_lines_carry_time_stamp_in_both_logs(tmp_path):
    upath = tmp_path / "sysforge.log"
    ppath = tmp_path / "pkg" / "sysforge_pkg.log"
    log.open_unified_log(upath)
    log.open_pkg_log(ppath)
    log.info("[GATE2]", "nm sweep start")
    log.ui("[RUN]", "answer")
    log.transcript("[PACMAN]", "hook out")
    log.debug("[X]", "a\nb")
    log.close_unified_log(success=False)
    log.close_pkg_log(success=False)
    for path in (upath, ppath):
        lines = _body_lines(path)
        assert len(lines) == 5
        assert all(_STAMPED.match(ln) for ln in lines), lines


def test_stamp_keeps_level_tag_shape_for_greps(tmp_path):
    path = tmp_path / "sysforge.log"
    log.open_unified_log(path)
    log.warn("[TOOLCHAIN]", "gate 3 slow")
    log.close_unified_log(success=False)
    (line,) = _body_lines(path)
    m = _STAMPED.match(line)
    assert m.groups() == ("WARN", "[TOOLCHAIN]", "gate 3 slow")
    # The tag search a user runs against the file still hits.
    assert "[SYSFORGE][WARN][TOOLCHAIN] gate 3 slow" in line


def test_terminal_output_has_no_time_stamp(tmp_path, capsys):
    log.set_verbosity(3)
    log.open_unified_log(tmp_path / "sysforge.log")
    log.info("[X]", "hello")
    log.ui("[X]", "answer")
    log.close_unified_log(success=False)
    err = capsys.readouterr().err
    assert err.splitlines() == ["[SYSFORGE][INFO][X] hello", "answer"]


def test_session_header_is_not_stamped(tmp_path):
    path = tmp_path / "sysforge.log"
    log.open_unified_log(path, label="sysforge run toolchain")
    log.close_unified_log(success=False)
    assert path.read_text().splitlines()[1].startswith("# sysforge run toolchain: ")


def test_every_line_carries_its_own_date(tmp_path, monkeypatch):
    from datetime import datetime as real_dt

    clock = [real_dt(2026, 10, 18, 23, 59, 58)]

    class _Clock(real_dt):
        @classmethod
        def now(cls, tz=None):
            return clock[0]

    monkeypatch.setattr(log, "datetime", _Clock)
    path = tmp_path / "sysforge.log"
    log.open_unified_log(path)
    log.info("[X]", "before")
    clock[0] = real_dt(2026, 10, 19, 0, 0, 3)
    log.info("[X]", "after")
    log.info("[X]", "same day")
    log.close_unified_log(success=False)
    tail = path.read_text().splitlines()[3:]
    assert tail == [
        "2026-10-18 23:59:58 [SYSFORGE][INFO][X] before",
        "2026-10-19 00:00:03 [SYSFORGE][INFO][X] after",
        "2026-10-19 00:00:03 [SYSFORGE][INFO][X] same day",
    ]


# ---------------------------------------------------------------------------
# Logger class and get_logger()
# ---------------------------------------------------------------------------

def test_get_logger_returns_logger_instance():
    logger = log.get_logger("UPDATE")
    assert isinstance(logger, log.Logger)


def test_get_logger_stores_tag():
    assert log.get_logger("UPDATE")._tag == "[UPDATE]"


def test_get_logger_two_distinct_loggers_have_distinct_tags():
    assert log.get_logger("CONF")._tag != log.get_logger("BUILD")._tag


# Format — each level

def test_logger_error_format(capsys):
    log.set_verbosity(0)
    log.get_logger("UPDATE").error("something broke")
    assert capsys.readouterr().err == "[SYSFORGE][ERROR][UPDATE] something broke\n"


def test_logger_warn_format(capsys):
    log.set_verbosity(1)
    log.get_logger("UPDATE").warn("careful")
    assert capsys.readouterr().err == "[SYSFORGE][WARN][UPDATE] careful\n"


def test_logger_info_format(capsys):
    log.set_verbosity(2)
    log.get_logger("UPDATE").info("hello")
    assert capsys.readouterr().err == "[SYSFORGE][INFO][UPDATE] hello\n"


def test_logger_debug_format(capsys):
    log.set_verbosity(3)
    log.get_logger("UPDATE").debug("verbose")
    assert capsys.readouterr().err == "[SYSFORGE][DEBUG][UPDATE] verbose\n"


def test_logger_ui_format(capsys):
    log.set_verbosity(0)
    log.get_logger("UPDATE").ui("status message")
    assert capsys.readouterr().err == "status message\n"


# Verbosity gating via Logger

def test_logger_warn_suppressed_at_v0(capsys):
    log.set_verbosity(0)
    log.get_logger("X").warn("msg")
    assert capsys.readouterr().err == ""


def test_logger_info_suppressed_at_v1(capsys):
    log.set_verbosity(1)
    log.get_logger("X").info("msg")
    assert capsys.readouterr().err == ""


def test_logger_debug_suppressed_at_v2(capsys):
    log.set_verbosity(2)
    log.get_logger("X").debug("msg")
    assert capsys.readouterr().err == ""


def test_logger_ui_always_shown_at_v0(capsys):
    log.set_verbosity(0)
    log.get_logger("X").ui("always")
    assert "always" in capsys.readouterr().err


def test_logger_error_always_shown_at_v0(capsys):
    log.set_verbosity(0)
    log.get_logger("X").error("err")
    assert "[SYSFORGE][ERROR]" in capsys.readouterr().err


# Logger writes to log files (always, regardless of verbosity)

def test_logger_info_written_to_unified_log_at_v0(tmp_path):
    path = tmp_path / "sysforge.log"
    log.set_verbosity(0)
    log.open_unified_log(path)
    log.get_logger("UPDATE").info("logged at v0")
    log.close_unified_log(success=False, persist=True)
    content = path.read_text()
    assert "[UPDATE]" in content
    assert "logged at v0" in content


def test_logger_warn_written_to_pkg_log_at_v0(tmp_path):
    path = tmp_path / "pkg" / "sysforge_pkg.log"
    log.set_verbosity(0)
    log.open_pkg_log(path)
    log.get_logger("CONF").warn("conf issue")
    log.close_pkg_log(success=False, persist=True)
    content = path.read_text()
    assert "[CONF]" in content
    assert "conf issue" in content


# Logger.prompt_prefix

def test_logger_prompt_prefix_error():
    assert log.get_logger("UPDATE").prompt_prefix("ERROR") == "[SYSFORGE][ERROR][UPDATE] "


def test_logger_prompt_prefix_warn():
    assert log.get_logger("CONF").prompt_prefix("WARN") == "[SYSFORGE][WARN][CONF] "


# Logger.debug — multiline splitting

def test_logger_debug_multiline(capsys):
    log.set_verbosity(3)
    log.get_logger("CONF").debug("line1\nline2\nline3")
    lines = capsys.readouterr().err.splitlines()
    assert len(lines) == 3
    assert all("[SYSFORGE][DEBUG][CONF]" in ln for ln in lines)


# Multiple loggers are independent

def test_multiple_loggers_independent(capsys):
    log.set_verbosity(2)
    log.get_logger("CONF").info("conf msg")
    log.get_logger("BUILD").info("build msg")
    out = capsys.readouterr().err
    assert "[SYSFORGE][INFO][CONF] conf msg" in out
    assert "[SYSFORGE][INFO][BUILD] build msg" in out


# ---------------------------------------------------------------------------
# Colour — TTY + NO_COLOR gating
# ---------------------------------------------------------------------------

class _FakeTTY:
    """Stand-in stream that reports isatty()=True. Discards writes."""
    def isatty(self): return True
    def write(self, _): pass
    def flush(self): pass


def test_use_color_false_under_capsys():
    # Pytest captures stderr via a non-TTY buffer, so colour is off by default.
    assert log.use_color() is False


def test_use_color_false_when_no_color_set(monkeypatch):
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setattr(log, "_out", lambda: _FakeTTY())
    assert log.use_color() is False


def test_use_color_false_when_no_color_empty_string(monkeypatch):
    # NO_COLOR standard: empty value does NOT disable; only non-empty does.
    monkeypatch.setenv("NO_COLOR", "")
    monkeypatch.setattr(log, "_out", lambda: _FakeTTY())
    assert log.use_color() is True


def test_use_color_true_on_tty_without_no_color(monkeypatch):
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setattr(log, "_out", lambda: _FakeTTY())
    assert log.use_color() is True


def test_format_line_plain_when_color_disabled(monkeypatch):
    monkeypatch.setenv("NO_COLOR", "1")
    assert log._format_line("ERROR", "[TAG]", "boom") == "[SYSFORGE][ERROR][TAG] boom\n"


def test_format_line_colored_when_color_enabled(monkeypatch):
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setattr(log, "_out", lambda: _FakeTTY())
    line = log._format_line("ERROR", "[TAG]", "boom")
    # Bold + red wraps ERROR; cyan wraps tag; reset after each.
    assert log._ANSI_RED in line and log._ANSI_BOLD in line
    assert log._ANSI_CYAN in line
    assert line.endswith("boom\n")
    assert "ERROR" in line and "[TAG]" in line


def test_format_line_warn_uses_yellow(monkeypatch):
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setattr(log, "_out", lambda: _FakeTTY())
    line = log._format_line("WARN", "[UPDATE]", "careful")
    assert log._ANSI_YELLOW in line


def test_format_line_debug_uses_dim(monkeypatch):
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setattr(log, "_out", lambda: _FakeTTY())
    line = log._format_line("DEBUG", "[X]", "deep")
    assert log._ANSI_DIM in line


def test_stream_output_plain_under_capsys(capsys):
    # Regression: capsys captures non-TTY, so existing exact-match assertions
    # around the rest of this file must keep working.
    log.set_verbosity(0)
    log.error("[TAG]", "boom")
    out = capsys.readouterr().err
    assert out == "[SYSFORGE][ERROR][TAG] boom\n"
    assert "\033[" not in out


def test_file_log_has_no_ansi_even_on_tty(tmp_path, monkeypatch):
    # Even if the current output stream is a TTY, log files must stay plain.
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setattr(log, "_out", lambda: _FakeTTY())
    path = tmp_path / "sysforge.log"
    log.set_verbosity(2)
    log.open_unified_log(path)
    log.error("[TAG]", "redline")
    log.warn("[TAG]", "yellowline")
    log.info("[TAG]", "plainline")
    log.close_unified_log(success=False, persist=True)
    content = path.read_text()
    assert "redline" in content
    assert "yellowline" in content
    assert "plainline" in content
    assert "\033[" not in content


# ---------------------------------------------------------------------------
# Colour mode — --color / [ui] color precedence over TTY + env
# ---------------------------------------------------------------------------

def test_color_mode_always_beats_no_color_and_non_tty(monkeypatch):
    # --color=always forces colour on even with NO_COLOR set and a non-TTY sink.
    monkeypatch.setattr(log, "_COLOR_MODE", "always")
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setattr(log, "_out", lambda: object())  # no isatty → non-TTY
    assert log.use_color() is True


def test_color_mode_never_beats_tty_and_force_color(monkeypatch):
    # --color=never forces colour off even on a TTY with FORCE_COLOR set.
    monkeypatch.setattr(log, "_COLOR_MODE", "never")
    monkeypatch.setenv("FORCE_COLOR", "1")
    monkeypatch.setattr(log, "_out", lambda: _FakeTTY())
    assert log.use_color() is False


def test_color_mode_auto_honors_force_color_on_non_tty(monkeypatch):
    # auto: FORCE_COLOR forces colour on even when the sink isn't a TTY.
    monkeypatch.setattr(log, "_COLOR_MODE", "auto")
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("FORCE_COLOR", "1")
    monkeypatch.setattr(log, "_out", lambda: object())
    assert log.use_color() is True


def test_color_mode_auto_no_color_beats_force_color(monkeypatch):
    # auto: NO_COLOR is checked before FORCE_COLOR, so it wins when both are set.
    monkeypatch.setattr(log, "_COLOR_MODE", "auto")
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setenv("FORCE_COLOR", "1")
    monkeypatch.setattr(log, "_out", lambda: _FakeTTY())
    assert log.use_color() is False


def test_set_color_mode_rejects_unknown_value(monkeypatch):
    monkeypatch.setattr(log, "_COLOR_MODE", "auto")
    log.set_color_mode("bogus")
    assert log._COLOR_MODE == "auto"
    log.set_color_mode("never")
    assert log._COLOR_MODE == "never"


def test_color_helpers_wrap_only_when_enabled(monkeypatch):
    monkeypatch.setattr(log, "_COLOR_MODE", "always")
    assert log.red("x") == f"{log._ANSI_RED}x{log._ANSI_RESET}"
    assert log.green("x") == f"{log._ANSI_GREEN}x{log._ANSI_RESET}"
    assert log.bold("x") == f"{log._ANSI_BOLD}x{log._ANSI_RESET}"
    monkeypatch.setattr(log, "_COLOR_MODE", "never")
    for fn in (log.red, log.green, log.yellow, log.cyan, log.bold, log.dim):
        assert fn("x") == "x"


# ---------------------------------------------------------------------------
# Unicode glyph gating — VT/serial console font fallback to ASCII
# ---------------------------------------------------------------------------

class _FakeUtfTTY:
    """TTY-like sink that advertises a UTF-8 encoding."""
    encoding = "utf-8"
    def isatty(self): return True
    def write(self, _): pass
    def flush(self): pass


def test_use_unicode_true_on_utf8_tty(monkeypatch):
    monkeypatch.setattr(log, "_UNICODE_MODE", "auto")
    monkeypatch.delenv("SYSFORGE_ASCII", raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setattr(log, "_out", lambda: _FakeUtfTTY())
    assert log.use_unicode() is True


def test_use_unicode_false_on_linux_vt_console(monkeypatch):
    # The Linux framebuffer/VT console (TERM=linux) loads a console font that
    # maps only a subset of code points — arrows/checks/ellipsis render as a
    # missing-glyph box. Downgrade to ASCII there.
    monkeypatch.setattr(log, "_UNICODE_MODE", "auto")
    monkeypatch.delenv("SYSFORGE_ASCII", raising=False)
    monkeypatch.setenv("TERM", "linux")
    monkeypatch.setattr(log, "_out", lambda: _FakeUtfTTY())
    assert log.use_unicode() is False


def test_use_unicode_false_when_stream_not_utf(monkeypatch):
    class _AsciiTTY(_FakeUtfTTY):
        encoding = "ANSI_X3.4-1968"  # POSIX/C locale ascii
    monkeypatch.setattr(log, "_UNICODE_MODE", "auto")
    monkeypatch.delenv("SYSFORGE_ASCII", raising=False)
    monkeypatch.setenv("TERM", "xterm")
    monkeypatch.setattr(log, "_out", lambda: _AsciiTTY())
    assert log.use_unicode() is False


def test_use_unicode_unknown_encoding_defaults_to_unicode(monkeypatch):
    # Unknown/None encoding must not force ASCII — only a *known* non-UTF
    # encoding downgrades, so capture sinks (encoding=None) stay unicode.
    class _NoEnc(_FakeUtfTTY):
        encoding = None
    monkeypatch.setattr(log, "_UNICODE_MODE", "auto")
    monkeypatch.delenv("SYSFORGE_ASCII", raising=False)
    monkeypatch.setenv("TERM", "xterm")
    monkeypatch.setattr(log, "_out", lambda: _NoEnc())
    assert log.use_unicode() is True


def test_use_unicode_env_override_forces_ascii(monkeypatch):
    monkeypatch.setattr(log, "_UNICODE_MODE", "auto")
    monkeypatch.setenv("SYSFORGE_ASCII", "1")
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setattr(log, "_out", lambda: _FakeUtfTTY())
    assert log.use_unicode() is False


def test_unicode_mode_never_and_always(monkeypatch):
    monkeypatch.setattr(log, "_UNICODE_MODE", "always")
    monkeypatch.setenv("TERM", "linux")  # would normally downgrade
    monkeypatch.setattr(log, "_out", lambda: _FakeUtfTTY())
    assert log.use_unicode() is True
    monkeypatch.setattr(log, "_UNICODE_MODE", "never")
    monkeypatch.delenv("TERM", raising=False)
    assert log.use_unicode() is False


def test_set_unicode_mode_rejects_unknown_value():
    log.set_unicode_mode("bogus")
    assert log._UNICODE_MODE == "auto"
    log.set_unicode_mode("never")
    assert log._UNICODE_MODE == "never"
    log.set_unicode_mode("auto")  # restore


def test_downgrade_glyphs_passthrough_when_unicode(monkeypatch):
    monkeypatch.setattr(log, "_UNICODE_MODE", "always")
    s = "running → done ✓ skipped ↷ … ─── 80% █"
    assert log.downgrade_glyphs(s) == s


def test_downgrade_glyphs_maps_known_glyphs_to_ascii(monkeypatch):
    monkeypatch.setattr(log, "_UNICODE_MODE", "never")
    out = log.downgrade_glyphs("a → b ✓ c ✗ d ⚠ e … f")
    assert out == "a -> b [OK] c [X] d (!) e ... f"
    # Box-drawing headers degrade to ASCII rules, no replacement-glyph boxes.
    assert log.downgrade_glyphs("───") == "---"
    # Every char in the result is plain ASCII.
    assert all(ord(ch) < 128 for ch in out)


def test_ui_downgrades_glyphs_on_linux_console(monkeypatch, capsys):
    monkeypatch.setattr(log, "_UNICODE_MODE", "never")
    log.set_verbosity(3)
    log.ui("[TAG]", "build → mesa ✓")
    # ui() writes to _out() which is stderr outside dry-run mode.
    out = capsys.readouterr().err
    assert "build -> mesa [OK]" in out
    assert "→" not in out and "✓" not in out


def test_format_line_downgrades_glyphs_when_ascii(monkeypatch):
    monkeypatch.setattr(log, "_UNICODE_MODE", "never")
    monkeypatch.setenv("NO_COLOR", "1")
    line = log._format_line("WARN", "[TAG]", "drift → reflag")
    assert line == "[SYSFORGE][WARN][TAG] drift -> reflag\n"


def test_file_logs_keep_unicode_even_when_terminal_is_ascii(tmp_path, monkeypatch):
    # Downgrade is terminal-only — the UTF-8 log files must keep the real glyphs.
    monkeypatch.setattr(log, "_UNICODE_MODE", "never")
    path = tmp_path / "sysforge.log"
    log.set_verbosity(3)
    log.open_unified_log(path)
    log.ui("[TAG]", "phase → done ✓")
    log.close_unified_log(success=False, persist=True)
    content = path.read_text()
    assert "phase → done ✓" in content


# ---------------------------------------------------------------------------
# quiet_at_default fixture (standards row 25 shared guard)
# ---------------------------------------------------------------------------

def test_quiet_at_default_returns_both_captures(quiet_at_default):
    """The shared STD-row-25 guard runs the callable at v0 and v2 and hands
    back both stderr captures."""
    def emit():
        log.info("[TEST]", "narration")   # signature is (tag, message)
        log.ui("[TEST]", "the answer")

    err_v0, err_v2 = quiet_at_default(emit)
    # The point of the guard: narration is gated, the answer is not.
    assert "[INFO]" not in err_v0
    assert "the answer" in err_v0
    assert "[SYSFORGE][INFO][TEST] narration" in err_v2


def test_quiet_at_default_fails_when_narration_leaks(quiet_at_default):
    """A stage that emits INFO at the shipped default trips the guard."""
    def leaky():
        log.set_verbosity(2)   # simulates a stage that forces its own level
        log.info("[TEST]", "leaked")

    with pytest.raises(AssertionError, match=r"\[INFO\]"):
        quiet_at_default(leaky)


def test_quiet_at_default_restores_verbosity(quiet_at_default):
    """Verbosity is process-global; the fixture must not leak it."""
    saved = log.get_verbosity()
    quiet_at_default(lambda: None)
    assert log.get_verbosity() == saved


# ---------------------------------------------------------------------------
# set_dry_run_mode (3.1.0-B6)
# ---------------------------------------------------------------------------

def test_set_dry_run_mode_redirects_to_stdout(capsys):
    """Dry-run output is the answer, so it belongs on stdout, not stderr."""
    log.set_verbosity(0)
    log.set_dry_run_mode()
    log.ui("[TEST]", "would remove /tmp/x")
    cap = capsys.readouterr()
    assert "would remove /tmp/x" in cap.out
    assert "would remove /tmp/x" not in cap.err


def test_set_dry_run_mode_preserves_verbosity():
    """Dry-run must not force max verbosity over the user's -v choice."""
    log.set_verbosity(1)
    log.set_dry_run_mode()
    assert log.get_verbosity() == 1


def test_set_dry_run_mode_preserves_default_verbosity():
    """The shipped default survives dry-run: no unconditional relevel to 3."""
    log.set_verbosity(0)
    log.set_dry_run_mode()
    assert log.get_verbosity() == 0


def test_set_dry_run_mode_suppresses_debug_at_default(capsys):
    """The 1700-line firehose: DEBUG stays gated behind -vvv under --dry-run."""
    log.set_verbosity(0)
    log.set_dry_run_mode()
    log.debug("[TEST]", "resolved profile dump")
    log.info("[TEST]", "narration")
    cap = capsys.readouterr()
    assert "[DEBUG]" not in cap.out + cap.err
    assert "[INFO]" not in cap.out + cap.err


def test_set_dry_run_mode_honours_quiet(capsys):
    """--quiet --dry-run is quiet."""
    log.set_verbosity(0)
    log.set_dry_run_mode()
    log.warn("[TEST]", "narration")
    cap = capsys.readouterr()
    assert "[WARN]" not in cap.out + cap.err


def test_ui_colour_reaches_the_terminal_but_not_the_file_log(tmp_path, monkeypatch, capsys):
    """3.5.0-B1: ui() mirrors its message into the run log, so colour applied
    with log.green()/red()/... must be stripped there, or the log carries raw
    escape sequences."""
    monkeypatch.setenv("FORCE_COLOR", "1")
    monkeypatch.delenv("NO_COLOR", raising=False)
    path = tmp_path / "run.log"
    log.open_unified_log(path)
    try:
        log.ui("[T]", f"{log.green('Built:')} foo")
    finally:
        log.close_unified_log(success=False, persist=True)
    assert "\x1b[" in capsys.readouterr().err
    text = path.read_text()
    assert "Built: foo" in text and "\x1b" not in text


# ---------------------------------------------------------------------------
# 3.5.0-B27: first_or_changed — narrate a repeated fact once per run
# ---------------------------------------------------------------------------

def test_first_or_changed_is_true_once_then_on_change():
    from sysforge import log
    assert log.first_or_changed("k", 1)
    assert not log.first_or_changed("k", 1)
    assert log.first_or_changed("k", 2)
    assert log.first_or_changed("other", 1)


def test_concurrent_writes_during_close_leave_a_clean_cleared_file(tmp_path):
    """3.5.0-B87: a worker thread's line lands before the close or not at all,
    never between the truncate and the cleared marker."""
    import threading
    from sysforge import log
    path = tmp_path / "run.log"
    log.open_unified_log(path, purge=True)
    stop = threading.Event()

    def spam():
        while not stop.is_set():
            log._write_to_files("[INFO] worker line\n")
    t = threading.Thread(target=spam)
    t.start()
    try:
        log.close_unified_log(success=True)
    finally:
        stop.set()
        t.join()
    assert path.read_text() == log._CLEARED_MARKER


# ---------------------------------------------------------------------------
# 4.2.0-F15 / 4.2.0-B26: shared colours, and stdout answers
# ---------------------------------------------------------------------------

D, B, C, X = log._ANSI_DIM, log._ANSI_BLUE, log._ANSI_CYAN, log._ANSI_RESET


def test_the_whole_prefix_is_styled(monkeypatch):
    """Only the tag was coloured on an INFO line, which looked like a mistake."""
    monkeypatch.setattr(log, "_COLOR_MODE", "always")
    want = f"{D}[SYSFORGE][{X}{B}INFO{X}{D}]{X}{C}[TAG]{X} "
    assert log.prompt_prefix("INFO", "[TAG]") == want
    assert log._format_line("INFO", "[TAG]", "hi") == want + "hi\n"


@pytest.mark.parametrize("text, want", [
    ("run `sysforge setup` now", f"run {C}`sysforge setup`{X} now"),
    ("[SYSFORGE] Nothing changed.", f"{D}[SYSFORGE]{X} Nothing changed."),
    ("  ✓ a\n  ✗ b", f"  {log._ANSI_GREEN}✓{X} a\n  {log._ANSI_RED}✗{X} b"),
    ("== graphics ==", f"{log._ANSI_BOLD}== graphics =={X}"),
    # Not shapes: a lone backtick, compiler quotes, ordinary words, a mid-line tag.
    ("a ` b", "a ` b"), ("`foo' failed", "`foo' failed"),
    ("error: x failed", "error: x failed"), ("see [SYSFORGE]", "see [SYSFORGE]"),
    # A caller's own colour is left whole.
    (f"{log._ANSI_RED}use `x` ✓{X} and `y`", f"{log._ANSI_RED}use `x` ✓{X} and {C}`y`{X}"),
])
def test_decorate(text, want):
    assert log.decorate(text) == want
    assert log._SGR_RE.sub("", log.decorate(text)) == log._SGR_RE.sub("", text)


def test_messages_are_plain_when_colour_is_off_and_in_the_file_log(tmp_path, monkeypatch, capsys):
    msg = "✓ done: run `sysforge update`"
    monkeypatch.setattr(log, "_COLOR_MODE", "never")
    log.ui("[T]", msg)
    log.result(msg)
    cap = capsys.readouterr()
    assert cap.out == cap.err == msg + "\n"

    monkeypatch.setattr(log, "_COLOR_MODE", "always")
    path = tmp_path / "run.log"
    log.open_unified_log(path)
    try:
        log.ui("[T]", msg)
        log.info("[T]", msg)
    finally:
        log.close_unified_log(success=False, persist=True)
    assert "\x1b" in capsys.readouterr().err
    assert path.read_text().count(msg) == 2 and "\x1b" not in path.read_text()


def test_a_debug_body_is_not_decorated(monkeypatch):
    monkeypatch.setattr(log, "_COLOR_MODE", "always")
    assert log._format_line("DEBUG", "[T]", "# uses `x`").endswith(" # uses `x`\n")


def test_result_drops_colour_when_only_stderr_is_a_terminal(monkeypatch, capsys):
    """`state list | grep`: the helpers colour for stderr, the pipe gets none."""
    monkeypatch.setattr(log, "_COLOR_MODE", "auto")
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setattr(log, "_out", lambda: _FakeTTY())
    log.result(log.bold("NAME") + " `x`")
    assert capsys.readouterr().out == "NAME `x`\n"


def test_result_keeps_colour_for_a_pager(monkeypatch, capsys):
    monkeypatch.setattr(log, "use_color", lambda stream=None: True)
    with log.paged_stdout():
        monkeypatch.setattr(log, "use_color", lambda stream=None: False)
        log.result("`x`")
    log.result("`x`")
    assert capsys.readouterr().out == f"{C}`x`{X}\n`x`\n"


def test_result_verbatim_leaves_a_patch_alone(monkeypatch, capsys):
    monkeypatch.setattr(log, "_COLOR_MODE", "always")
    log.result("+use `x`", verbatim=True)
    assert capsys.readouterr().out == "+use `x`\n"


# Modules whose bare print() is deliberate: the output functions themselves,
# and data written for another program or copied from a file.
_PRINTS = {"log.py", "log_cmd.py", "fetch.py", "self_uninstall_cmd.py",
           "primitives/json_out.py", "primitives/archinstall_invoke.py"}


def test_answers_go_through_log_result():
    """A bare print() to stdout skips the colour gate and the glyph fallback."""
    import ast
    from pathlib import Path

    root = Path(log.__file__).parent
    found = []
    for path in root.rglob("*.py"):
        rel = str(path.relative_to(root))
        if rel in _PRINTS:
            continue
        found += [f"{rel}:{n.lineno}" for n in ast.walk(ast.parse(path.read_text()))
                  if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
                  and n.func.id == "print" and "file" not in {k.arg for k in n.keywords}]
    assert found == [], "use log.result()"

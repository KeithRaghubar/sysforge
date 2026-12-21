"""4.1.0-B7: started with stdin closed (`<&-`), Python sets ``sys.stdin`` to
``None``; ``prompt.is_interactive`` called ``.isatty()`` on it and every
command that asks whether it may prompt crashed with a traceback."""
import os
import subprocess
import sys

from sysforge.primitives import prompt


def test_is_interactive_is_false_with_no_stdin(monkeypatch):
    monkeypatch.setattr(sys, "stdin", None)
    assert prompt.is_interactive() is False


def test_a_closed_stdin_is_reopened_on_dev_null():
    """In a real process started with fd 0 closed: after the entry point's
    reopen, fd 0 is /dev/null (not the next file opened) and nothing asks."""
    code = (
        "import os, sys\n"
        "assert sys.stdin is None\n"
        "from sysforge import cli\n"
        "cli._reopen_closed_stdin()\n"
        "from sysforge.primitives import prompt\n"
        "print(os.readlink('/proc/self/fd/0'), prompt.is_interactive())\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=False,
        preexec_fn=lambda: os.close(0),  # noqa: PLW1509 — test-only child
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.split() == [os.devnull, "False"]

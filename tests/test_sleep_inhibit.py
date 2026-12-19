"""
test_sleep_inhibit.py — the logind sleep inhibitor a long verb holds (4.0.0-F1).

``hold`` runs against a stand-in ``systemd-inhibit`` on PATH: a script that
records its argv and then runs the command it was given, the way the real one
does, so the lock's lifetime (the stdin pipe) is exercised for real.
"""
from __future__ import annotations

import argparse
import os
import stat
import time

import pytest

from sysforge.primitives import sleep_inhibit
from sysforge.verbs import ExecResult, PreCheckResult, Verb, run_verb


def _fake_inhibit(tmp_path, monkeypatch, *, body='exec "$@"'):
    """Put a stand-in systemd-inhibit first on PATH; return its argv log."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    argv_log = tmp_path / "argv"
    script = bindir / "systemd-inhibit"
    script.write_text(
        "#!/bin/sh\n"
        f'printf "%s\\n" "$@" > "{argv_log}"\n'
        # Drop the leading --options and run the trailing command (cat).
        'while [ "${1#--}" != "$1" ]; do shift; done\n'
        f"{body}\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    return argv_log


def _wait_for(path, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not path.exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    return path.exists()


def test_hold_runs_a_block_lock_for_the_body_and_releases_it(tmp_path, monkeypatch):
    argv_log = _fake_inhibit(tmp_path, monkeypatch)
    procs = []
    real_popen = sleep_inhibit.subprocess.Popen

    def spy(*a, **k):
        p = real_popen(*a, **k)
        procs.append(p)
        return p

    monkeypatch.setattr(sleep_inhibit.subprocess, "Popen", spy)
    with sleep_inhibit.hold(sleep_inhibit.WHAT_SLEEP, "sysforge build") as held:
        assert held is True
        assert _wait_for(argv_log)
        # The lock holder is alive for the whole body.
        assert procs[0].poll() is None
    # --no-ask-password: over SSH, polkit would otherwise ask for a password on
    # the terminal and read the keys meant for sysforge's own prompts (4.0.1-B27).
    assert argv_log.read_text().splitlines() == [
        "--no-ask-password", "--what=sleep:idle", "--who=sysforge", "--why=sysforge build",
        "--mode=block", "cat",
    ]
    # Closing the pipe ended it: the lock is gone with the body.
    assert procs[0].returncode == 0


def test_hold_releases_on_an_exception(tmp_path, monkeypatch):
    _fake_inhibit(tmp_path, monkeypatch)
    procs = []
    real_popen = sleep_inhibit.subprocess.Popen
    monkeypatch.setattr(sleep_inhibit.subprocess, "Popen",
                        lambda *a, **k: procs.append(real_popen(*a, **k)) or procs[-1])
    with pytest.raises(RuntimeError, match="boom"):
        with sleep_inhibit.hold(sleep_inhibit.WHAT_IDLE, "sysforge bench"):
            raise RuntimeError("boom")
    assert procs[0].returncode is not None


def test_hold_without_systemd_inhibit_runs_unprotected(monkeypatch):
    monkeypatch.setattr(sleep_inhibit.shutil, "which", lambda _n: None)
    ran = []
    with sleep_inhibit.hold(sleep_inhibit.WHAT_SLEEP, "x") as held:
        ran.append(held)
    assert ran == [False]


def test_a_refused_lock_is_a_debug_line_not_an_error(tmp_path, monkeypatch, capsys):
    """polkit refusing a block lock (an SSH session) never stops the verb."""
    _fake_inhibit(tmp_path, monkeypatch,
                  body='echo "Failed to inhibit: Access denied" >&2; exit 1')
    ran = []
    with sleep_inhibit.hold(sleep_inhibit.WHAT_SLEEP, "x"):
        ran.append(True)
    assert ran == [True]
    err = capsys.readouterr().err
    assert "Access denied" not in err  # debug only: hidden at default verbosity


def test_describe_held_names_the_lock_while_it_is_held(tmp_path, monkeypatch):
    argv_log = _fake_inhibit(tmp_path, monkeypatch)
    assert sleep_inhibit.describe_held() == []
    with sleep_inhibit.hold(sleep_inhibit.WHAT_SLEEP, "sysforge run-toolchain"):
        assert _wait_for(argv_log)
        assert sleep_inhibit.describe_held() == [
            "Sleep inhibitor: holding a logind sleep:idle block lock "
            "(sysforge run-toolchain)"]
    assert sleep_inhibit.describe_held() == []


def test_describe_held_reports_a_refused_lock(tmp_path, monkeypatch):
    """polkit refused: systemd-inhibit has exited, so the header says so."""
    _fake_inhibit(tmp_path, monkeypatch, body="exit 1")
    with sleep_inhibit.hold(sleep_inhibit.WHAT_SLEEP, "sysforge run-toolchain"):
        deadline = time.monotonic() + 5
        while (sleep_inhibit._held[0][2].poll() is None
               and time.monotonic() < deadline):
            time.sleep(0.01)
        (line,) = sleep_inhibit.describe_held()
    assert line.startswith("Sleep inhibitor: not held, systemd-inhibit exited 1")
    assert "the machine may suspend during sysforge run-toolchain" in line


@pytest.mark.parametrize(("flag", "cfg", "want"), [
    (None, {}, True),
    (None, {"build": {"inhibit_sleep": True}}, True),
    (None, {"build": {"inhibit_sleep": False}}, False),
    (None, {"build": {"inhibit_sleep": "no"}}, True),  # non-bool: ignored
    (False, {"build": {"inhibit_sleep": True}}, False),  # --no-inhibit-sleep wins
    (True, {"build": {"inhibit_sleep": False}}, True),  # --inhibit-sleep wins (4.0.1-F2)
])
def test_enabled_precedence(flag, cfg, want):
    args = argparse.Namespace(inhibit_sleep=flag)
    assert sleep_inhibit.enabled(args, cfg) is want


# ---------------------------------------------------------------------------
# The runner holds it around execute + post_validate for opted-in verbs
# ---------------------------------------------------------------------------

class _LongVerb(Verb):
    name = "long"
    inhibit = sleep_inhibit.WHAT_SLEEP

    def __init__(self, events):
        self.events = events

    def pre_check(self, args) -> PreCheckResult:
        self.events.append("pre_check")
        return PreCheckResult()

    def execute(self, args, pre) -> ExecResult:
        self.events.append("execute")
        return ExecResult()

    def post_validate(self, args, pre, result) -> None:
        self.events.append("post_validate")


def _record_hold(monkeypatch, events):
    from contextlib import contextmanager

    @contextmanager
    def fake_hold(what, why):
        events.append(("hold", what, why))
        yield True
        events.append("release")

    monkeypatch.setattr(sleep_inhibit, "hold", fake_hold)
    monkeypatch.setattr(sleep_inhibit, "enabled", lambda args, cfg=None:
                        getattr(args, "inhibit_sleep", None) is not False)


def test_runner_holds_the_inhibitor_around_execute(monkeypatch):
    events: list = []
    _record_hold(monkeypatch, events)
    assert run_verb(_LongVerb(events), argparse.Namespace(state_dir=None)) == 0
    assert events == ["pre_check", ("hold", "sleep:idle", "sysforge long"),
                      "execute", "post_validate", "release"]


@pytest.mark.parametrize("args", [
    argparse.Namespace(state_dir=None, dry_run=True),
    argparse.Namespace(state_dir=None, inhibit_sleep=False),
], ids=["dry-run", "no-inhibit-sleep"])
def test_runner_skips_the_inhibitor(monkeypatch, args):
    events: list = []
    _record_hold(monkeypatch, events)
    run_verb(_LongVerb(events), args)
    assert not any(isinstance(e, tuple) for e in events)


def test_a_verb_that_does_not_opt_in_holds_nothing(monkeypatch):
    events: list = []
    _record_hold(monkeypatch, events)

    class _Quick(_LongVerb):
        inhibit = None

    run_verb(_Quick(events), argparse.Namespace(state_dir=None))
    assert events == ["pre_check", "execute", "post_validate"]


def test_the_long_verbs_opt_in():
    from sysforge.bench_cmd import BenchToolchainVerb
    from sysforge.build_cmd import BuildVerb
    from sysforge.run_cmd import (
        RunHardwareVerb, RunKernelVerb, RunPackagesVerb, RunPipelineVerb,
        RunToolchainVerb,
    )
    from sysforge.update import UpdateVerb
    for cls in (BuildVerb, UpdateVerb, RunToolchainVerb, RunKernelVerb,
                RunPackagesVerb, RunPipelineVerb):
        assert cls.inhibit == sleep_inhibit.WHAT_SLEEP, cls.__name__
    # A suspend mid-bench costs a round, not hours: idle only.
    assert BenchToolchainVerb.inhibit == sleep_inhibit.WHAT_IDLE
    assert RunHardwareVerb.inhibit is None

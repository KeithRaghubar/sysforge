# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""Tests for the uninstall verb."""
from sysforge.primitives.build_state import BuildState
from sysforge import uninstall_cmd
from sysforge.verbs.base import PreCheckResult
from tests.cli_args import cli_args


def _bs(tmp_path, entries):
    bs = BuildState(tmp_path)
    for name, entry in entries.items():
        bs._data[name] = entry
    return bs


def test_requires_sentinel():
    assert uninstall_cmd.UninstallVerb.requires_sentinel is True


def test_plan_resolves_renamed_and_flags_tracked(tmp_path):
    bs = _bs(tmp_path, {
        "mesa-sysforge": {"build_mode": "fdo", "pkgbase": "mesa-sysforge",
                          "origin_pkgbase": "mesa"},
    })
    (item,) = uninstall_cmd.plan_uninstall(bs, ["mesa"])
    assert item.installed_name == "mesa-sysforge"
    assert item.tracked is True


def test_plan_untracked_passes_through(tmp_path):
    bs = _bs(tmp_path, {})
    (item,) = uninstall_cmd.plan_uninstall(bs, ["nano"])
    assert item.installed_name == "nano"
    assert item.tracked is False


def test_execute_removes_then_forgets_and_reconciles(tmp_path, monkeypatch):
    bs = _bs(tmp_path, {
        "mesa-sysforge": {"build_mode": "fdo", "pkgbase": "mesa-sysforge",
                          "origin_pkgbase": "mesa"},
    })
    order = []
    monkeypatch.setattr(uninstall_cmd.pacman, "uninstall_pkgs",
                        lambda names, extra_flags=None: order.append(
                            ("remove", names, extra_flags)))
    monkeypatch.setattr(uninstall_cmd, "forget_packages",
                        lambda state_dir, pkgnames: order.append(
                            ("forget", list(pkgnames))))
    monkeypatch.setattr(uninstall_cmd.install_reconcile, "consume_external_installs",
                        lambda bs: uninstall_cmd.install_reconcile.Reconciled([], []))

    verb = uninstall_cmd.UninstallVerb()
    monkeypatch.setattr(uninstall_cmd.prompt, "is_interactive", lambda: True)
    args = cli_args("uninstall", "mesa", "--state-dir", str(tmp_path))
    pre = PreCheckResult(ctx={"items": uninstall_cmd.plan_uninstall(bs, ["mesa"]),
                              "state_dir": str(tmp_path)})
    res = verb.execute(args, pre)

    assert res.exit_code == 0
    assert order[0] == ("remove", ["mesa-sysforge"], [])
    assert order[1] == ("forget", ["mesa-sysforge"])  # forget runs after removal


def test_execute_names_a_profile_store_the_uninstall_leaves_behind(
        tmp_path, monkeypatch, capsys):
    from sysforge.primitives import profile_store

    bs = _bs(tmp_path, {
        "mesa-sysforge": {"build_mode": "pgo", "pkgbase": "mesa-sysforge",
                          "origin_pkgbase": "mesa"},
    })
    bs.save()
    monkeypatch.setattr(uninstall_cmd.pacman, "uninstall_pkgs",
                        lambda names, extra_flags=None: None)
    monkeypatch.setattr(uninstall_cmd, "forget_packages", lambda state_dir, pkgnames: None)
    monkeypatch.setattr(uninstall_cmd.install_reconcile, "consume_external_installs",
                        lambda bs: uninstall_cmd.install_reconcile.Reconciled([], []))
    seen = []
    monkeypatch.setattr(profile_store, "orphaned_profile_lines",
                        lambda names: seen.append(set(names)) or ["profile store kept: /s"])
    verb = uninstall_cmd.UninstallVerb()
    monkeypatch.setattr(uninstall_cmd.prompt, "is_interactive", lambda: True)
    args = cli_args("uninstall", "mesa", "--state-dir", str(tmp_path))
    pre = PreCheckResult(ctx={"items": uninstall_cmd.plan_uninstall(bs, ["mesa"]),
                              "state_dir": str(tmp_path)})
    verb.execute(args, pre)
    assert seen and "mesa" in seen[0]
    assert "profile store kept: /s" in "".join(capsys.readouterr())


# 3.5.0-B143: without a terminal pacman's own [Y/n] read EOF and aborted, after
# printing the transaction; --yes confirms up front, and without it the verb
# refuses before anything runs.

def _run(tmp_path, monkeypatch, *, yes, tty):
    calls = []
    monkeypatch.setattr(uninstall_cmd.pacman, "uninstall_pkgs",
                        lambda names, extra_flags=None: calls.append(extra_flags))
    monkeypatch.setattr(uninstall_cmd.prompt, "is_interactive", lambda: tty)
    monkeypatch.setattr(uninstall_cmd.install_reconcile, "consume_external_installs",
                        lambda bs: uninstall_cmd.install_reconcile.Reconciled([], []))
    argv = ["uninstall", "nano", "--state-dir", str(tmp_path)] + (["--yes"] if yes else [])
    args = cli_args(*argv)
    verb = uninstall_cmd.UninstallVerb()
    res = verb.execute(args, verb.pre_check(args))
    return res, calls


def test_yes_removes_without_asking(tmp_path, monkeypatch):
    res, calls = _run(tmp_path, monkeypatch, yes=True, tty=False)
    assert res.exit_code == 0
    assert calls == [["--noconfirm"]]


def test_without_yes_or_a_terminal_it_refuses_before_pacman(tmp_path, monkeypatch, capsys):
    res, calls = _run(tmp_path, monkeypatch, yes=False, tty=False)
    assert res.exit_code == 2
    assert calls == []
    assert "--yes" in capsys.readouterr().err


def test_at_a_terminal_pacman_asks(tmp_path, monkeypatch):
    res, calls = _run(tmp_path, monkeypatch, yes=False, tty=True)
    assert res.exit_code == 0
    assert calls == [[]]


def test_unattended_refusal_says_unattended_not_no_terminal(tmp_path, monkeypatch, capsys):
    """At a terminal, "no terminal" would read as wrong (3.5.0-F21)."""
    monkeypatch.setattr(uninstall_cmd.prompt.sys.stdin, "isatty", lambda: True,
                        raising=False)
    uninstall_cmd.prompt.set_unattended(True)
    monkeypatch.setattr(uninstall_cmd.pacman, "uninstall_pkgs",
                        lambda names, extra_flags=None: None)
    monkeypatch.setattr(uninstall_cmd.install_reconcile, "consume_external_installs",
                        lambda bs: uninstall_cmd.install_reconcile.Reconciled([], []))
    args = cli_args("uninstall", "nano", "--state-dir", str(tmp_path))
    verb = uninstall_cmd.UninstallVerb()
    res = verb.execute(args, verb.pre_check(args))
    err = capsys.readouterr().err
    assert res.exit_code == 2
    assert "unattended run" in err and "no terminal" not in err

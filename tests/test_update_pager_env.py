"""
test_update_pager_env.py — $PAGER scrub at the top of cmd_update and in
the per-build makepkg env.

cmd_update calls _suppress_pagers_in_env(interactive) so no subprocess
(pacman post-install hooks, makepkg subshells, git invocations in
PKGBUILDs, meson configure, systemd tools called by hooks, etc.)
inherits a $PAGER that would put the terminal into alt-screen mode
mid-update. The user-facing symptom of a regression is a less(1) UI
appearing during update and broken shell scrollback after CTRL+C.

The scrub overrides unconditionally (not setdefault) — an exported
PAGER=less from .zshrc is a preference for interactive shells, not
consent to be paged inside a batch update. The only opt-in for paging
is `sysforge update --interactive`.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from sysforge.update.command import _suppress_pagers_in_env


_KEYS = ("PAGER", "GIT_PAGER", "SYSTEMD_PAGER", "LESS")


def _clear_pager_env(monkeypatch):
    for k in _KEYS:
        monkeypatch.delenv(k, raising=False)


def test_unset_env_gets_no_pager_defaults(monkeypatch):
    """Clean env: the scrub fills in cat for the three pager keys and a
    sensible LESS for any tool that bypasses $PAGER and invokes less directly."""
    _clear_pager_env(monkeypatch)

    _suppress_pagers_in_env(interactive=False)

    assert os.environ["PAGER"] == "cat"
    assert os.environ["GIT_PAGER"] == "cat"
    assert os.environ["SYSTEMD_PAGER"] == "cat"
    assert os.environ["LESS"] == "-RFX"


def test_inherited_pager_less_is_overridden(monkeypatch):
    """Regression for the libinput-git pager-hang bug: a user with
    `export PAGER=less` in .zshrc still gets PAGER=cat inside a
    non-interactive `sysforge update`. setdefault semantics here were
    the original bug — the scrub must override."""
    _clear_pager_env(monkeypatch)
    monkeypatch.setenv("PAGER", "less")
    monkeypatch.setenv("GIT_PAGER", "less")
    monkeypatch.setenv("SYSTEMD_PAGER", "less")
    monkeypatch.setenv("LESS", "-R")

    _suppress_pagers_in_env(interactive=False)

    assert os.environ["PAGER"] == "cat"
    assert os.environ["GIT_PAGER"] == "cat"
    assert os.environ["SYSTEMD_PAGER"] == "cat"
    assert os.environ["LESS"] == "-RFX"


def test_interactive_run_leaves_env_untouched(monkeypatch):
    """``sysforge update --interactive`` is the single documented opt-in
    for paging. With --interactive set, the user's exported PAGER wins."""
    _clear_pager_env(monkeypatch)
    monkeypatch.setenv("PAGER", "less")

    _suppress_pagers_in_env(interactive=True)

    assert os.environ["PAGER"] == "less"
    assert "GIT_PAGER" not in os.environ
    assert "SYSTEMD_PAGER" not in os.environ
    assert "LESS" not in os.environ


def test_unusual_pager_choice_still_overridden(monkeypatch):
    """`PAGER=most sysforge update` (no --interactive) was previously
    preserved by setdefault. New contract: the scrub overrides regardless
    of value; the only way to keep a custom pager active during update is
    `--interactive`. Documents the behavior change from commit dd77c54."""
    _clear_pager_env(monkeypatch)
    monkeypatch.setenv("PAGER", "most")

    _suppress_pagers_in_env(interactive=False)

    assert os.environ["PAGER"] == "cat"
    assert os.environ["GIT_PAGER"] == "cat"
    assert os.environ["SYSTEMD_PAGER"] == "cat"
    assert os.environ["LESS"] == "-RFX"


def test_scrub_keeps_users_pager_for_sysforges_own_paging(monkeypatch):
    """3.5.0-B7: the scrub is for subprocesses, not for sysforge's own pager.

    The review gate's ``[v]iew diff`` pages through ``maybe_pager``, which
    read the scrubbed ``PAGER=cat`` and dumped every diff inline. The user's
    PAGER/LESS are remembered before the override and used by ``maybe_pager``,
    while children still inherit ``cat``.
    """
    from sysforge.primitives import pager

    _clear_pager_env(monkeypatch)
    monkeypatch.setenv("PAGER", "less")
    monkeypatch.setenv("LESS", "-R")

    _suppress_pagers_in_env(interactive=False)

    assert os.environ["PAGER"] == "cat"
    assert pager._pager_candidates()[0] == ["less"]
    env = pager._sanitized_pager_env()
    assert env is not None and env["LESS"] == "-R"


def test_scrub_with_no_user_pager_falls_back_to_less(monkeypatch):
    """No exported PAGER: sysforge's own pager uses the built-in ``less -RF``,
    never the scrub's ``cat``, and the scrub's ``LESS=-RFX`` is dropped."""
    from sysforge.primitives import pager

    _clear_pager_env(monkeypatch)

    _suppress_pagers_in_env(interactive=False)

    assert pager._pager_candidates()[0] == ["less", "-RF"]
    env = pager._sanitized_pager_env()
    assert env is not None and "LESS" not in env


def test_terminal_reset_saves_cursor_before_leaving_alt_screen():
    """3.5.0-B132: ``?1049l`` restores the cursor as DECRC does even when the
    alternate screen was never entered (xterm, xterm.js). The progress bar's
    frames leave a stale DECSC position behind, so a bare ``?1049l`` at the end
    of every TTY ``update`` sent the cursor back up the screen and the shell
    prompt overwrote the run's output. A DECSC right before it makes that
    restore a no-op on the normal screen, while a real alt-screen exit still
    gets the cursor its ``?1049h`` saved (the saved cursor is per buffer)."""
    from sysforge.update.command import _TERMINAL_RESET

    assert "\x1b7\x1b[?1049l" in _TERMINAL_RESET

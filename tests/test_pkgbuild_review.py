"""
test_pkgbuild_review.py — unit tests for primitives/pkgbuild_review.py.

Drives the review gate against real git repos in tmp_path (git is a hard
dependency of sysforge's source handling, so it is available wherever the
suite runs). TTY-dependent paths monkeypatch the isatty probes and input();
the pager is stubbed in the view test so nothing spawns.
"""
import io
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sysforge.primitives.pkgbuild_review import (
    DECISION_ABORT,
    DECISION_ACCEPT,
    DECISION_CLEAN,
    DECISION_NO_GIT,
    DECISION_REFUSED,
    DECISION_SKIP,
    MODE_ACCEPT,
    MODE_OFF,
    MODE_PROMPT,
    ReviewPolicy,
    change_summary,
    head_commit,
    commit_exists,
    review_deps,
    resolve_review_policy,
    review_target,
)


# ---------------------------------------------------------------------------
# git fixtures
# ---------------------------------------------------------------------------

_GIT_ID = ["-c", "user.email=test@test", "-c", "user.name=test"]


def _git(d, *args):
    subprocess.run(
        ["git", "-C", str(d), *_GIT_ID, *args],
        check=True, capture_output=True, text=True,
    )


def _repo(tmp_path, name="htop", pkgbuild="pkgname=htop\npkgver=1.0\n"):
    d = tmp_path / name
    d.mkdir()
    subprocess.run(["git", "init", "-q", str(d)], check=True)
    (d / "PKGBUILD").write_text(pkgbuild)
    _git(d, "add", "-A")
    _git(d, "commit", "-q", "-m", "initial")
    return d


def _commit(d, fname, content, msg="change"):
    (d / fname).write_text(content)
    _git(d, "add", "-A")
    _git(d, "commit", "-q", "-m", msg)
    return head_commit(d)


def _tty(monkeypatch, answers):
    """Pretend stdin+stdout are TTYs and feed canned prompt answers."""
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("sys.stdout.isatty", lambda: True)
    it = iter(answers)
    monkeypatch.setattr("builtins.input", lambda *a: next(it))


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def test_head_commit_non_repo_is_none(tmp_path):
    d = tmp_path / "plain"
    d.mkdir()
    assert head_commit(d) is None


def test_commit_exists(tmp_path):
    d = _repo(tmp_path)
    sha = head_commit(d)
    assert commit_exists(d, sha)
    assert not commit_exists(d, "0" * 40)


# ---------------------------------------------------------------------------
# review_target — non-interactive decisions
# ---------------------------------------------------------------------------

def test_non_git_dir(tmp_path):
    d = tmp_path / "local-pkg"
    d.mkdir()
    (d / "PKGBUILD").write_text("pkgname=local-pkg\n")
    assert review_target("local-pkg", d, None) == DECISION_NO_GIT


def test_clean_when_head_matches_reviewed(tmp_path):
    d = _repo(tmp_path)
    assert review_target("htop", d, head_commit(d)) == DECISION_CLEAN


def _no_prompt(monkeypatch):
    monkeypatch.setattr(
        "builtins.input",
        lambda *a: (_ for _ in ()).throw(AssertionError("prompted")),
    )


def test_non_tty_prompt_mode_refuses_change(tmp_path, monkeypatch):
    """No terminal is no answer, and no answer is not consent (3.0.0-F3)."""
    d = _repo(tmp_path)
    old = head_commit(d)
    _commit(d, "PKGBUILD", "pkgname=htop\npkgver=2.0\n")
    _no_prompt(monkeypatch)
    assert review_target("htop", d, old) == DECISION_REFUSED


def test_stdout_piped_refuses_even_with_tty_stdin(tmp_path, monkeypatch):
    """`sysforge update | tee log`: stdin is a TTY, stdout is not."""
    d = _repo(tmp_path)
    old = head_commit(d)
    _commit(d, "PKGBUILD", "pkgname=htop\npkgver=2.0\n")
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("sys.stdout.isatty", lambda: False)
    _no_prompt(monkeypatch)
    assert review_target("htop", d, old) == DECISION_REFUSED


def test_accept_mode_accepts_without_prompt_even_on_tty(tmp_path, monkeypatch):
    d = _repo(tmp_path)
    old = head_commit(d)
    _commit(d, "PKGBUILD", "pkgname=htop\npkgver=2.0\n")
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("sys.stdout.isatty", lambda: True)
    _no_prompt(monkeypatch)
    assert review_target("htop", d, old, mode=MODE_ACCEPT) == DECISION_ACCEPT


def test_trusted_source_accepts_off_tty(tmp_path, monkeypatch):
    d = _repo(tmp_path)
    old = head_commit(d)
    _commit(d, "PKGBUILD", "pkgname=htop\npkgver=2.0\n")
    _no_prompt(monkeypatch)
    assert review_target("htop", d, old, trusted=True) == DECISION_ACCEPT


def test_change_summary(tmp_path):
    d = _repo(tmp_path)
    old = head_commit(d)
    assert change_summary(d, old) is None
    new = _commit(d, "PKGBUILD", "pkgname=htop\npkgver=2.0\n")
    assert change_summary(d, old) == (
        f"unreviewed source change ({old[:7]} → {new[:7]})")
    assert change_summary(d, None) == f"unreviewed source (first review, HEAD {new[:7]})"
    plain = tmp_path / "plain"
    plain.mkdir()
    assert change_summary(plain, None) is None


# ---------------------------------------------------------------------------
# resolve_review_policy
# ---------------------------------------------------------------------------

def _pargs(**kw):
    return SimpleNamespace(**{"review": False, "no_review": False, **kw})


@pytest.mark.parametrize("cfg, mode", [
    ({}, MODE_PROMPT),
    ({"review": True}, MODE_PROMPT),
    ({"review": "accept"}, MODE_ACCEPT),
    ({"review": "Accept"}, MODE_ACCEPT),
    ({"review": False}, MODE_OFF),
    ({"review": "yes"}, MODE_PROMPT),   # unknown: fail safe, never off
    ({"review": 1}, MODE_PROMPT),
])
def test_policy_mode_from_config(cfg, mode):
    assert resolve_review_policy(_pargs(), cfg).mode == mode


def test_policy_flags_win_over_config():
    cfg = {"review": "accept", "review_trusted_sources": ["repo", "git"]}
    assert resolve_review_policy(_pargs(no_review=True), cfg).mode == MODE_OFF
    pol = resolve_review_policy(_pargs(review=True), cfg)
    assert (pol.mode, pol.trusted) == (MODE_PROMPT, frozenset())


def test_policy_trusted_sources():
    assert resolve_review_policy(_pargs(), None).trusted == frozenset({"repo"})
    cfg = {"review_trusted_sources": ["git", "bogus", 3]}
    assert resolve_review_policy(_pargs(), cfg).trusted == frozenset({"git"})
    assert resolve_review_policy(_pargs(), {"review_trusted_sources": "repo"}).trusted \
        == frozenset({"repo"})
    assert resolve_review_policy(_pargs(), {"review_trusted_sources": []}).trusted \
        == frozenset()


def test_policy_trusts_defaults_unknown_source_to_aur():
    pol = ReviewPolicy(trusted=frozenset({"repo"}))
    assert pol.trusts("repo") and not pol.trusts(None) and not pol.trusts("aur")


def test_policy_describe():
    assert ReviewPolicy().describe() == "prompt (trusted: repo)"
    assert ReviewPolicy(trusted=frozenset()).describe() == "prompt"
    assert ReviewPolicy(mode=MODE_ACCEPT).describe() == "accept"
    assert ReviewPolicy(mode=MODE_OFF).describe() == "off"


# ---------------------------------------------------------------------------
# review_target — interactive prompt
# ---------------------------------------------------------------------------

def test_prompt_accept(tmp_path, monkeypatch, capsys):
    d = _repo(tmp_path)
    old = head_commit(d)
    _commit(d, "PKGBUILD", "pkgname=htop\npkgver=2.0\n")
    _tty(monkeypatch, ["a"])
    assert review_target("htop", d, old) == DECISION_ACCEPT
    out = capsys.readouterr().out
    assert "source changed since last accepted review" in out
    assert "PKGBUILD" in out  # --stat names the changed file


def test_prompt_skip(tmp_path, monkeypatch):
    d = _repo(tmp_path)
    old = head_commit(d)
    _commit(d, "PKGBUILD", "pkgname=htop\npkgver=2.0\n")
    _tty(monkeypatch, ["s"])
    assert review_target("htop", d, old) == DECISION_SKIP


def test_prompt_abort(tmp_path, monkeypatch):
    d = _repo(tmp_path)
    old = head_commit(d)
    _commit(d, "PKGBUILD", "pkgname=htop\npkgver=2.0\n")
    _tty(monkeypatch, ["b"])
    assert review_target("htop", d, old) == DECISION_ABORT


def test_prompt_view_then_accept(tmp_path, monkeypatch, capsys):
    """'v' pages the full patch (pager stubbed) and re-prompts."""
    d = _repo(tmp_path)
    old = head_commit(d)
    _commit(d, "evil.install", "post_install() { :; }\n")

    @contextmanager
    def _no_pager(use_pager):
        yield

    monkeypatch.setattr(
        "sysforge.primitives.pkgbuild_review.maybe_pager", _no_pager)
    _tty(monkeypatch, ["v", "a"])
    assert review_target("htop", d, old) == DECISION_ACCEPT
    out = capsys.readouterr().out
    # The full-tree patch surfaces the new .install file, not just PKGBUILD.
    assert "evil.install" in out
    assert "post_install" in out


def _capturing_pager(monkeypatch) -> list[str]:
    """Stub ``maybe_pager`` and return what was written inside each pager."""
    pages: list[str] = []

    @contextmanager
    def _pager(use_pager):
        buf, old = io.StringIO(), sys.stdout
        sys.stdout = buf
        try:
            yield
        finally:
            sys.stdout = old
            pages.append(buf.getvalue())

    monkeypatch.setattr(
        "sysforge.primitives.pkgbuild_review.maybe_pager", _pager)
    return pages


def test_view_page_opens_with_package_header(tmp_path, monkeypatch):
    """3.5.0-B7: the paged patch names its package on the first line."""
    d = _repo(tmp_path)
    old = head_commit(d)
    _commit(d, "PKGBUILD", "pkgname=htop\npkgver=2.0\n")
    pages = _capturing_pager(monkeypatch)
    _tty(monkeypatch, ["v", "a"])
    assert review_target("htop", d, old) == DECISION_ACCEPT
    assert pages and pages[0].splitlines()[0].startswith("[REVIEW] htop: ")


def _stub_pager(monkeypatch):
    @contextmanager
    def _no_pager(use_pager):
        yield
    monkeypatch.setattr(
        "sysforge.primitives.pkgbuild_review.maybe_pager", _no_pager)


def test_view_diff_coloured_when_color_on(tmp_path, monkeypatch, capsys):
    """With colour forced on, the paged patch carries ANSI from git --color=always."""
    from sysforge import log
    monkeypatch.setattr(log, "_COLOR_MODE", "always")
    d = _repo(tmp_path)
    old = head_commit(d)
    _commit(d, "PKGBUILD", "pkgname=htop\npkgver=2.0\n")
    _stub_pager(monkeypatch)
    _tty(monkeypatch, ["v", "a"])
    assert review_target("htop", d, old) == DECISION_ACCEPT
    out = capsys.readouterr().out
    assert "\033[" in out  # git emitted SGR colour codes


def test_view_diff_plain_when_color_off(tmp_path, monkeypatch, capsys):
    """--color=never keeps the patch plain even on a (faked) interactive TTY."""
    from sysforge import log
    monkeypatch.setattr(log, "_COLOR_MODE", "never")
    d = _repo(tmp_path)
    old = head_commit(d)
    _commit(d, "PKGBUILD", "pkgname=htop\npkgver=2.0\n")
    _stub_pager(monkeypatch)
    _tty(monkeypatch, ["v", "a"])
    assert review_target("htop", d, old) == DECISION_ACCEPT
    out = capsys.readouterr().out
    assert "\033[" not in out
    assert "pkgver" in out  # patch still shown, just uncoloured


def test_color_flag_tracks_use_color(monkeypatch):
    from sysforge import log
    from sysforge.primitives.pkgbuild_review import _color_flag
    monkeypatch.setattr(log, "_COLOR_MODE", "always")
    assert _color_flag() == "--color=always"
    monkeypatch.setattr(log, "_COLOR_MODE", "never")
    assert _color_flag() == "--color=never"


def test_prompt_reprompts_on_invalid_input(tmp_path, monkeypatch):
    d = _repo(tmp_path)
    old = head_commit(d)
    _commit(d, "PKGBUILD", "pkgname=htop\npkgver=2.0\n")
    _tty(monkeypatch, ["x", "", "a"])
    assert review_target("htop", d, old) == DECISION_ACCEPT


def test_prompt_eof_aborts(tmp_path, monkeypatch):
    """No answer is not consent: EOF at the prompt aborts the run."""
    d = _repo(tmp_path)
    old = head_commit(d)
    _commit(d, "PKGBUILD", "pkgname=htop\npkgver=2.0\n")
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("sys.stdout.isatty", lambda: True)

    def _eof(*a):
        raise EOFError

    monkeypatch.setattr("builtins.input", _eof)
    assert review_target("htop", d, old) == DECISION_ABORT


# ---------------------------------------------------------------------------
# review_target — diff-base selection
# ---------------------------------------------------------------------------

def test_first_review_is_full_content(tmp_path, monkeypatch, capsys):
    """No recorded reviewed_commit → review against git's empty tree, so the
    user sees the whole content of a brand-new clone."""
    d = _repo(tmp_path)
    _tty(monkeypatch, ["a"])
    assert review_target("htop", d, None) == DECISION_ACCEPT
    out = capsys.readouterr().out
    assert "first review" in out
    assert "PKGBUILD" in out


def test_vanished_reviewed_commit_falls_back_to_full_review(
        tmp_path, monkeypatch, capsys):
    """A recorded sha that no longer exists (purge + re-clone) must not crash
    or silently pass — it degrades to the full-content review."""
    d = _repo(tmp_path)
    _tty(monkeypatch, ["a"])
    assert review_target("htop", d, "0" * 40) == DECISION_ACCEPT
    out = capsys.readouterr().out
    assert "first review" in out


# ---------------------------------------------------------------------------
# review_deps — batched dependency gate
# ---------------------------------------------------------------------------

def test_review_deps_clean_when_nothing_changed(tmp_path):
    d = _repo(tmp_path, "libdep")
    assert review_deps([("libdep", d, head_commit(d))]) == DECISION_CLEAN


def test_review_deps_skips_non_git_dirs(tmp_path):
    plain = tmp_path / "local-dep"
    plain.mkdir()
    (plain / "PKGBUILD").write_text("pkgname=local-dep\n")
    assert review_deps([("local-dep", plain, None)]) == DECISION_CLEAN


def test_review_deps_accept_mode(tmp_path):
    d = _repo(tmp_path, "libdep")
    old = head_commit(d)
    _commit(d, "PKGBUILD", "pkgname=libdep\npkgver=2.0\n")
    changed = []
    assert review_deps([("libdep", d, old)], mode=MODE_ACCEPT,
                       changed_out=changed) == DECISION_ACCEPT
    assert changed == ["libdep"]


def test_review_deps_non_tty_refuses(tmp_path, monkeypatch):
    d = _repo(tmp_path, "libdep")
    old = head_commit(d)
    _commit(d, "PKGBUILD", "pkgname=libdep\npkgver=2.0\n")
    _no_prompt(monkeypatch)
    changed = []
    assert review_deps([("libdep", d, old)], changed_out=changed) == DECISION_REFUSED
    assert changed == ["libdep"]


def test_review_deps_trusted_accepts(tmp_path):
    d = _repo(tmp_path, "libdep")
    old = head_commit(d)
    _commit(d, "PKGBUILD", "pkgname=libdep\npkgver=2.0\n")
    assert review_deps([("libdep", d, old)], trusted=True) == DECISION_ACCEPT


def test_review_deps_prompt_accept_all(tmp_path, monkeypatch, capsys):
    a = _repo(tmp_path, "depa")
    olda = head_commit(a)
    _commit(a, "PKGBUILD", "pkgname=depa\npkgver=2.0\n")
    b = _repo(tmp_path, "depb")  # unchanged — must not appear in the summary
    _tty(monkeypatch, ["a"])
    deps = [("depa", a, olda), ("depb", b, head_commit(b))]
    assert review_deps(deps) == DECISION_ACCEPT
    out = capsys.readouterr().out
    assert "depa" in out
    assert "1 dependency source change" in out


def test_review_deps_prompt_abort(tmp_path, monkeypatch):
    d = _repo(tmp_path, "libdep")
    old = head_commit(d)
    _commit(d, "PKGBUILD", "pkgname=libdep\npkgver=2.0\n")
    _tty(monkeypatch, ["b"])
    assert review_deps([("libdep", d, old)]) == DECISION_ABORT


def test_review_deps_prompt_view_then_accept(tmp_path, monkeypatch, capsys):
    """'v' pages every changed dep's full patch, then re-prompts."""
    d = _repo(tmp_path, "libdep")
    old = head_commit(d)
    _commit(d, "evil.install", "post_install() { :; }\n")

    @contextmanager
    def _no_pager(use_pager):
        yield

    monkeypatch.setattr(
        "sysforge.primitives.pkgbuild_review.maybe_pager", _no_pager)
    _tty(monkeypatch, ["v", "a"])
    assert review_deps([("libdep", d, old)]) == DECISION_ACCEPT
    out = capsys.readouterr().out
    assert "evil.install" in out
    assert "post_install" in out


def test_review_deps_view_labels_each_dep(tmp_path, monkeypatch, capsys):
    """3.5.0-B7: each paged patch opens with the dep's name and position."""
    a = _repo(tmp_path, "depa")
    olda = head_commit(a)
    _commit(a, "PKGBUILD", "pkgname=depa\npkgver=2.0\n")
    b = _repo(tmp_path, "depb")
    oldb = head_commit(b)
    _commit(b, "PKGBUILD", "pkgname=depb\npkgver=2.0\n")

    @contextmanager
    def _no_pager(use_pager):
        yield

    monkeypatch.setattr(
        "sysforge.primitives.pkgbuild_review.maybe_pager", _no_pager)
    _tty(monkeypatch, ["v", "a"])
    assert review_deps([("depa", a, olda), ("depb", b, oldb)]) == DECISION_ACCEPT
    out = capsys.readouterr().out
    assert "[REVIEW] depa (1/2):" in out
    assert "[REVIEW] depb (2/2):" in out


def test_review_deps_lists_changed_files_before_prompt(tmp_path, monkeypatch, capsys):
    """4.0.0-B19: each dep's changed files are listed under its line, before
    the single batch prompt, so a new install script is visible without
    paging every patch."""
    a = _repo(tmp_path, "depa")
    olda = head_commit(a)
    _commit(a, "depa.install", "post_install() { :; }\n")
    b = _repo(tmp_path, "depb")
    oldb = head_commit(b)
    _commit(b, ".SRCINFO", "pkgbase = depb\n")

    seen: list[str] = []

    def _answer(*_a):
        seen.append(capsys.readouterr().out)
        return "a"

    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("sys.stdout.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", _answer)
    assert review_deps([("depa", a, olda), ("depb", b, oldb)]) == DECISION_ACCEPT
    before_prompt = seen[0]
    assert len(seen) == 1
    lines = before_prompt.splitlines()
    depa_at = next(i for i, ln in enumerate(lines) if ln.startswith("  depa:"))
    depb_at = next(i for i, ln in enumerate(lines) if ln.startswith("  depb:"))
    assert any("depa.install" in ln for ln in lines[depa_at + 1:depb_at])
    assert any(".SRCINFO" in ln for ln in lines[depb_at + 1:])
    # The stat block is indented under its dep's line.
    assert all(ln.startswith("    ")
               for ln in lines[depa_at + 1:depb_at] if ln.strip())


def test_review_deps_first_build_uses_empty_tree(tmp_path, monkeypatch, capsys):
    """A dep with no recorded reviewed_commit gets a full-content review."""
    d = _repo(tmp_path, "libdep")
    _tty(monkeypatch, ["a"])
    assert review_deps([("libdep", d, None)]) == DECISION_ACCEPT
    assert "first review" in capsys.readouterr().out


def test_review_deps_eof_aborts(tmp_path, monkeypatch):
    """No answer is not consent — same contract as review_target."""
    d = _repo(tmp_path, "libdep")
    old = head_commit(d)
    _commit(d, "PKGBUILD", "pkgname=libdep\npkgver=2.0\n")
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("sys.stdout.isatty", lambda: True)
    monkeypatch.setattr(
        "builtins.input", lambda *a: (_ for _ in ()).throw(EOFError))
    assert review_deps([("libdep", d, old)]) == DECISION_ABORT

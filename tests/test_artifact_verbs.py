# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT
import argparse
from pathlib import Path

import pytest

from sysforge.primitives import artifacts, pacman_hooks


def test_unified_rows_include_sysforge_owned_rows(tmp_path, monkeypatch):
    reg = artifacts.ArtifactRegistry(
        state_dir=tmp_path / "state", data_dir=tmp_path / "data"
    )
    art = pacman_hooks.HookArtifact(
        dest=Path("/usr/share/libalpm/hooks/sysforge-kernel.hook"),
        content=b"x",
        mode=0o644,
    )
    monkeypatch.setattr(
        pacman_hooks, "diff_status", lambda: [(art, pacman_hooks.STATE_STALE)]
    )
    monkeypatch.setattr(artifacts, "scan", lambda roots=None: [])

    rows = artifacts.unified_rows(reg)
    sysforge_rows = [r for r in rows if r["owner"] == artifacts.OWNER_SYSFORGE]
    assert len(sysforge_rows) == 1
    assert sysforge_rows[0]["status"] == "drifted"
    assert sysforge_rows[0]["name"] == "sysforge-kernel.hook"


def test_unified_rows_maps_all_pacman_hook_states(tmp_path, monkeypatch):
    reg = artifacts.ArtifactRegistry(
        state_dir=tmp_path / "state", data_dir=tmp_path / "data"
    )
    def mk(n):
        return pacman_hooks.HookArtifact(
            dest=Path("/usr/share/libalpm/hooks") / n, content=b"x", mode=0o644
        )
    monkeypatch.setattr(pacman_hooks, "diff_status", lambda: [
        (mk("a.hook"), pacman_hooks.STATE_OK),
        (mk("b.hook"), pacman_hooks.STATE_STALE),
        (mk("c.hook"), pacman_hooks.STATE_MISSING),
    ])
    monkeypatch.setattr(artifacts, "scan", lambda roots=None: [])

    got = {r["name"]: r["status"] for r in artifacts.unified_rows(reg)}
    assert got == {"a.hook": "ok", "b.hook": "drifted", "c.hook": "missing"}


def test_artifact_list_verb_is_read_only():
    from sysforge.verbs.artifact import ArtifactListVerb

    assert ArtifactListVerb.requires_sentinel is False


def test_list_warns_once_when_script_root_off_path(tmp_path, monkeypatch, capsys):
    from sysforge.verbs.artifact import ArtifactListVerb

    monkeypatch.setattr(artifacts, "unified_rows", lambda reg, roots=None: [])
    monkeypatch.setattr(artifacts, "script_root_on_path", lambda root=None: False)
    monkeypatch.setattr(
        artifacts, "default_script_root", lambda: tmp_path / "scripts"
    )

    args = argparse.Namespace(unmanaged=False, state_dir=tmp_path)
    ArtifactListVerb().execute(args, None)

    out = capsys.readouterr()
    assert "not on PATH" in (out.out + out.err)


@pytest.mark.parametrize("verdict", [True, None])
def test_list_stays_quiet_when_on_path_or_unknown(
    tmp_path, monkeypatch, capsys, verdict
):
    from sysforge.verbs.artifact import ArtifactListVerb

    monkeypatch.setattr(artifacts, "unified_rows", lambda reg, roots=None: [])
    monkeypatch.setattr(artifacts, "script_root_on_path", lambda root=None: verdict)

    args = argparse.Namespace(unmanaged=False, state_dir=tmp_path)
    ArtifactListVerb().execute(args, None)

    out = capsys.readouterr()
    assert "not on PATH" not in (out.out + out.err)


def test_deploy_verb_requires_sentinel_and_names_target():
    from sysforge.verbs.artifact import ArtifactDeployVerb

    assert ArtifactDeployVerb.requires_sentinel is True
    args = argparse.Namespace(name="s.sh")
    assert ArtifactDeployVerb().journal_target(args) == "s.sh"


def test_deploy_warns_once_for_scripts_off_path(tmp_path, monkeypatch, capsys):
    from sysforge.verbs.artifact import ArtifactDeployVerb

    reg = artifacts.ArtifactRegistry(state_dir=tmp_path / "s", data_dir=tmp_path / "d")
    src = tmp_path / "live" / "a.sh"
    src.parent.mkdir(parents=True)
    src.write_text("x")
    artifacts.adopt(reg, src, cls=artifacts.CLASS_SCRIPT)
    src2 = tmp_path / "live" / "b.sh"
    src2.write_text("y")
    artifacts.adopt(reg, src2, cls=artifacts.CLASS_SCRIPT)

    monkeypatch.setattr(artifacts, "deploy", lambda *a, **k: artifacts.STATUS_OK)
    monkeypatch.setattr(artifacts, "script_root_on_path", lambda root=None: False)
    monkeypatch.setattr(
        artifacts, "default_script_root", lambda: tmp_path / "scripts"
    )

    args = argparse.Namespace(
        name=None, all=True, force=False, adopt_live=False, state_dir=tmp_path / "s"
    )
    ArtifactDeployVerb().execute(args, None)

    combined = "".join(capsys.readouterr())
    assert combined.count("not on PATH") == 1, "warn once per run, not per artifact"


def test_deploy_does_not_warn_for_non_script_classes(tmp_path, monkeypatch, capsys):
    from sysforge.verbs.artifact import ArtifactDeployVerb

    reg = artifacts.ArtifactRegistry(state_dir=tmp_path / "s", data_dir=tmp_path / "d")
    src = tmp_path / "live" / "a.hook"
    src.parent.mkdir(parents=True)
    src.write_text("x")
    artifacts.adopt(reg, src, cls=artifacts.CLASS_HOOK)

    monkeypatch.setattr(artifacts, "deploy", lambda *a, **k: artifacts.STATUS_OK)
    monkeypatch.setattr(artifacts, "script_root_on_path", lambda root=None: False)

    args = argparse.Namespace(
        name="a.hook", all=False, force=False, adopt_live=False,
        state_dir=tmp_path / "s",
    )
    ArtifactDeployVerb().execute(args, None)

    assert "not on PATH" not in "".join(capsys.readouterr())


def test_deploy_verb_exit_code_1_on_failure(tmp_path):
    from sysforge.verbs.artifact import ArtifactDeployVerb

    args = argparse.Namespace(
        name="missing.sh", all=False, force=False, adopt_live=False,
        state_dir=tmp_path / "s",
    )
    result = ArtifactDeployVerb().execute(args, None)
    assert result.exit_code == 1


def test_list_verb_corrupt_registry_exits_1_not_traceback(tmp_path, capsys):
    # A corrupt artifacts.toml must surface as a clean exit-1 with the repair
    # guidance (ArtifactRegistryError subclasses ArtifactError, which the verb
    # catches), never as an uncaught traceback.
    from sysforge.verbs.artifact import ArtifactListVerb

    reg = artifacts.ArtifactRegistry(state_dir=tmp_path / "s", data_dir=tmp_path / "d")
    reg.path.parent.mkdir(parents=True, exist_ok=True)
    reg.path.write_text("not [valid toml")

    result = ArtifactListVerb().execute(
        argparse.Namespace(unmanaged=False, state_dir=tmp_path / "s"), None
    )
    assert result.exit_code == 1
    assert "corrupt" in "".join(capsys.readouterr())


def test_remove_verb_passes_force_through(tmp_path, monkeypatch):
    from sysforge.verbs.artifact import ArtifactRemoveVerb

    reg = artifacts.ArtifactRegistry(state_dir=tmp_path / "s", data_dir=tmp_path / "d")
    src = tmp_path / "live" / "a.sh"
    src.parent.mkdir(parents=True)
    src.write_text("x")
    artifacts.adopt(reg, src, cls=artifacts.CLASS_SCRIPT)
    src.write_text("hand-edited")  # drift

    captured = {}
    real_remove = artifacts.remove
    monkeypatch.setattr(
        artifacts, "remove",
        lambda r, n, **kw: captured.update(kw) or real_remove(r, n, **kw),
    )
    args = argparse.Namespace(
        name="a.sh", purge=False, force=True, state_dir=tmp_path / "s"
    )
    result = ArtifactRemoveVerb().execute(args, None)
    assert captured.get("force") is True
    assert result.exit_code == 0
    assert not src.exists()


def _review_args(tmp_path, **kw):
    ns = argparse.Namespace(
        state_dir=tmp_path / "state", all=False, include_unknown=False
    )
    for k, v in kw.items():
        setattr(ns, k, v)
    return ns


def _mk_live(tmp_path, name, body="x"):
    p = tmp_path / name
    p.write_text(body)
    return p


def test_review_verb_is_read_only():
    from sysforge.verbs.artifact import ArtifactReviewVerb

    assert ArtifactReviewVerb.requires_sentinel is False


def test_review_adopts_on_a(tmp_path, monkeypatch):
    from sysforge.primitives import prompt
    from sysforge.verbs.artifact import ArtifactReviewVerb

    live = _mk_live(tmp_path, "hello.sh")
    monkeypatch.setattr(artifacts, "scan", lambda roots=None: [
        artifacts.Candidate(path=live, cls=artifacts.CLASS_SCRIPT,
                            owner=artifacts.OWNER_YOU)
    ])
    monkeypatch.setattr(prompt, "is_interactive", lambda: True)
    monkeypatch.setattr(prompt, "prompt_choice", lambda *a, **k: "a")

    rc = ArtifactReviewVerb().execute(_review_args(tmp_path), None)

    assert rc.exit_code == 0
    reg = artifacts.ArtifactRegistry(state_dir=tmp_path / "state")
    assert "hello.sh" in reg.load()


def test_review_ignores_on_i(tmp_path, monkeypatch):
    from sysforge.primitives import prompt
    from sysforge.verbs.artifact import ArtifactReviewVerb

    live = _mk_live(tmp_path, "skip.sh", "body")
    monkeypatch.setattr(artifacts, "scan", lambda roots=None: [
        artifacts.Candidate(path=live, cls=artifacts.CLASS_SCRIPT,
                            owner=artifacts.OWNER_YOU)
    ])
    monkeypatch.setattr(prompt, "is_interactive", lambda: True)
    monkeypatch.setattr(prompt, "prompt_choice", lambda *a, **k: "i")

    rc = ArtifactReviewVerb().execute(_review_args(tmp_path), None)

    assert rc.exit_code == 0
    ig = artifacts.IgnoreList(state_dir=tmp_path / "state")
    assert ig.load() == {live: artifacts.hash_file(live)}
    # Not adopted.
    assert "skip.sh" not in artifacts.ArtifactRegistry(
        state_dir=tmp_path / "state").load()


def test_review_ignore_skips_gone_file(tmp_path, monkeypatch):
    # TOCTOU: file vanishes between scan and the user's [i]gnore answer —
    # hash_file returns None; must not persist a junk "None" hash row.
    from sysforge.primitives import prompt
    from sysforge.verbs.artifact import ArtifactReviewVerb

    live = _mk_live(tmp_path, "gone.sh")
    monkeypatch.setattr(artifacts, "scan", lambda roots=None: [
        artifacts.Candidate(path=live, cls=artifacts.CLASS_SCRIPT,
                            owner=artifacts.OWNER_YOU)
    ])
    monkeypatch.setattr(prompt, "is_interactive", lambda: True)
    monkeypatch.setattr(prompt, "prompt_choice", lambda *a, **k: "i")
    monkeypatch.setattr(artifacts, "hash_file", lambda path: None)

    rc = ArtifactReviewVerb().execute(_review_args(tmp_path), None)

    assert rc.exit_code == 0
    ig = artifacts.IgnoreList(state_dir=tmp_path / "state")
    assert ig.load() == {}
    assert "gone.sh" not in artifacts.ArtifactRegistry(
        state_dir=tmp_path / "state").load()


def test_review_non_tty_flags_ownership_unknown(tmp_path, monkeypatch, capsys):
    from sysforge.primitives import prompt
    from sysforge.verbs.artifact import ArtifactReviewVerb

    live = _mk_live(tmp_path, "mystery.sh")
    monkeypatch.setattr(artifacts, "scan", lambda roots=None: [
        artifacts.Candidate(path=live, cls=artifacts.CLASS_SCRIPT,
                            owner=artifacts.OWNER_UNKNOWN)
    ])
    monkeypatch.setattr(prompt, "is_interactive", lambda: False)

    rc = ArtifactReviewVerb().execute(_review_args(tmp_path), None)

    assert rc.exit_code == 0
    out = "".join(capsys.readouterr())
    assert "mystery.sh" in out
    assert "[ownership unknown]" in out


def test_review_quits_on_q_before_second_candidate(tmp_path, monkeypatch):
    from sysforge.primitives import prompt
    from sysforge.verbs.artifact import ArtifactReviewVerb

    first = _mk_live(tmp_path, "a.sh")
    second = _mk_live(tmp_path, "b.sh")
    monkeypatch.setattr(artifacts, "scan", lambda roots=None: [
        artifacts.Candidate(path=first, cls=artifacts.CLASS_SCRIPT,
                            owner=artifacts.OWNER_YOU),
        artifacts.Candidate(path=second, cls=artifacts.CLASS_SCRIPT,
                            owner=artifacts.OWNER_YOU),
    ])
    monkeypatch.setattr(prompt, "is_interactive", lambda: True)
    monkeypatch.setattr(prompt, "prompt_choice", lambda *a, **k: "q")

    rc = ArtifactReviewVerb().execute(_review_args(tmp_path), None)

    assert rc.exit_code == 0
    # Quit on the first prompt — neither adopted.
    assert artifacts.ArtifactRegistry(state_dir=tmp_path / "state").load() == {}


def test_review_non_tty_lists_and_exits_zero(tmp_path, monkeypatch, capsys):
    from sysforge.primitives import prompt
    from sysforge.verbs.artifact import ArtifactReviewVerb

    live = _mk_live(tmp_path, "hello.sh")
    monkeypatch.setattr(artifacts, "scan", lambda roots=None: [
        artifacts.Candidate(path=live, cls=artifacts.CLASS_SCRIPT,
                            owner=artifacts.OWNER_YOU)
    ])
    monkeypatch.setattr(prompt, "is_interactive", lambda: False)

    def _boom(*a, **k):
        raise AssertionError("must not prompt without a TTY")
    monkeypatch.setattr(prompt, "prompt_choice", _boom)

    rc = ArtifactReviewVerb().execute(_review_args(tmp_path), None)

    assert rc.exit_code == 0
    out = "".join(capsys.readouterr())
    assert "hello.sh" in out
    assert "artifact adopt" in out
    # Nothing adopted.
    assert artifacts.ArtifactRegistry(state_dir=tmp_path / "state").load() == {}


def test_cli_wires_artifact_review():
    from sysforge.cli import _build_parser
    from sysforge.verbs.artifact import ArtifactReviewVerb

    ns = _build_parser().parse_args(["artifact", "review"])
    assert ns.verb_cls is ArtifactReviewVerb


# ---------------------------------------------------------------------------
# 2.6.1-F28 — `artifact review --all` bulk adoption
# ---------------------------------------------------------------------------

def test_review_all_adopts_every_offerable_candidate(tmp_path, monkeypatch):
    """Bulk adopt across mixed classes: --all walks the same iter_offerable
    result the interactive loop does, so the exclusion rules cannot drift."""
    from sysforge.primitives import prompt
    from sysforge.verbs.artifact import ArtifactReviewVerb

    a = _mk_live(tmp_path, "one.sh")
    b = _mk_live(tmp_path, "two.sh", "other")
    monkeypatch.setattr(artifacts, "scan", lambda roots=None: [
        artifacts.Candidate(path=a, cls=artifacts.CLASS_SCRIPT,
                            owner=artifacts.OWNER_YOU),
        artifacts.Candidate(path=b, cls=artifacts.CLASS_SCRIPT,
                            owner=artifacts.OWNER_YOU),
    ])
    # --all must never prompt, even on a TTY.
    monkeypatch.setattr(prompt, "is_interactive", lambda: True)
    monkeypatch.setattr(prompt, "prompt_choice", lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("--all must not prompt")))

    rc = ArtifactReviewVerb().execute(_review_args(tmp_path, all=True), None)

    assert rc.exit_code == 0
    names = artifacts.ArtifactRegistry(state_dir=tmp_path / "state").load()
    assert "one.sh" in names
    assert "two.sh" in names


def test_review_all_skips_unknown_owner_by_default(tmp_path, monkeypatch, capsys):
    """owner == unknown means pacman returned no verdict, so the file may in
    fact be package-owned — a blind bulk adopt is where that mislabel does
    damage. The interactive path can ask a human; the bulk path cannot."""
    from sysforge.primitives import prompt
    from sysforge.verbs.artifact import ArtifactReviewVerb

    mine = _mk_live(tmp_path, "mine.sh")
    mystery = _mk_live(tmp_path, "mystery.sh", "who")
    monkeypatch.setattr(artifacts, "scan", lambda roots=None: [
        artifacts.Candidate(path=mine, cls=artifacts.CLASS_SCRIPT,
                            owner=artifacts.OWNER_YOU),
        artifacts.Candidate(path=mystery, cls=artifacts.CLASS_SCRIPT,
                            owner=artifacts.OWNER_UNKNOWN),
    ])
    monkeypatch.setattr(prompt, "is_interactive", lambda: False)

    rc = ArtifactReviewVerb().execute(_review_args(tmp_path, all=True), None)

    assert rc.exit_code == 0
    names = artifacts.ArtifactRegistry(state_dir=tmp_path / "state").load()
    assert "mine.sh" in names
    assert "mystery.sh" not in names
    assert "--include-unknown" in "".join(capsys.readouterr())


def test_review_all_include_unknown_adopts_them(tmp_path, monkeypatch):
    from sysforge.primitives import prompt
    from sysforge.verbs.artifact import ArtifactReviewVerb

    mystery = _mk_live(tmp_path, "mystery.sh")
    monkeypatch.setattr(artifacts, "scan", lambda roots=None: [
        artifacts.Candidate(path=mystery, cls=artifacts.CLASS_SCRIPT,
                            owner=artifacts.OWNER_UNKNOWN),
    ])
    monkeypatch.setattr(prompt, "is_interactive", lambda: False)

    rc = ArtifactReviewVerb().execute(
        _review_args(tmp_path, all=True, include_unknown=True), None
    )

    assert rc.exit_code == 0
    assert "mystery.sh" in artifacts.ArtifactRegistry(
        state_dir=tmp_path / "state").load()


def test_review_all_respects_the_ignore_list(tmp_path, monkeypatch):
    """A recorded decline is a decision. --all is a convenience over the offer
    set, not an override of it."""
    from sysforge.primitives import prompt
    from sysforge.verbs.artifact import ArtifactReviewVerb

    declined = _mk_live(tmp_path, "declined.sh", "body")
    keep = _mk_live(tmp_path, "keep.sh", "other")
    monkeypatch.setattr(artifacts, "scan", lambda roots=None: [
        artifacts.Candidate(path=declined, cls=artifacts.CLASS_SCRIPT,
                            owner=artifacts.OWNER_YOU),
        artifacts.Candidate(path=keep, cls=artifacts.CLASS_SCRIPT,
                            owner=artifacts.OWNER_YOU),
    ])
    monkeypatch.setattr(prompt, "is_interactive", lambda: False)
    ig = artifacts.IgnoreList(state_dir=tmp_path / "state")
    ig.save({declined: artifacts.hash_file(declined)})

    rc = ArtifactReviewVerb().execute(_review_args(tmp_path, all=True), None)

    assert rc.exit_code == 0
    names = artifacts.ArtifactRegistry(state_dir=tmp_path / "state").load()
    assert "declined.sh" not in names
    assert "keep.sh" in names


def test_review_all_runs_off_tty(tmp_path, monkeypatch):
    """--all needs no prompt, so it replaces the list-and-hint branch rather
    than falling into it."""
    from sysforge.primitives import prompt
    from sysforge.verbs.artifact import ArtifactReviewVerb

    live = _mk_live(tmp_path, "batch.sh")
    monkeypatch.setattr(artifacts, "scan", lambda roots=None: [
        artifacts.Candidate(path=live, cls=artifacts.CLASS_SCRIPT,
                            owner=artifacts.OWNER_YOU),
    ])
    monkeypatch.setattr(prompt, "is_interactive", lambda: False)

    rc = ArtifactReviewVerb().execute(_review_args(tmp_path, all=True), None)

    assert rc.exit_code == 0
    assert "batch.sh" in artifacts.ArtifactRegistry(
        state_dir=tmp_path / "state").load()


def test_review_all_continues_past_a_failed_adopt(tmp_path, monkeypatch, capsys):
    """A mid-run ArtifactError logs and continues, mirroring the interactive
    loop — one unreadable file must not abandon the rest of the batch."""
    from sysforge.primitives import prompt
    from sysforge.verbs.artifact import ArtifactReviewVerb

    bad = _mk_live(tmp_path, "bad.sh")
    good = _mk_live(tmp_path, "good.sh", "ok")
    monkeypatch.setattr(artifacts, "scan", lambda roots=None: [
        artifacts.Candidate(path=bad, cls=artifacts.CLASS_SCRIPT,
                            owner=artifacts.OWNER_YOU),
        artifacts.Candidate(path=good, cls=artifacts.CLASS_SCRIPT,
                            owner=artifacts.OWNER_YOU),
    ])
    monkeypatch.setattr(prompt, "is_interactive", lambda: False)

    real_adopt = artifacts.adopt

    def flaky(registry, path, cls=None):
        if path == bad:
            raise artifacts.ArtifactError("boom")
        return real_adopt(registry, path, cls=cls)
    monkeypatch.setattr(artifacts, "adopt", flaky)

    rc = ArtifactReviewVerb().execute(_review_args(tmp_path, all=True), None)

    assert rc.exit_code == 1, "a file that was not adopted fails the run (4.2.0-B25)"
    names = artifacts.ArtifactRegistry(state_dir=tmp_path / "state").load()
    assert "good.sh" in names
    assert "bad.sh" not in names
    assert "boom" in "".join(capsys.readouterr())


# --- 3.5.0-DEV2: each verb's failure and reporting paths ---

class _FakeRegistry:
    """Stands in for ArtifactRegistry: ``entries`` is what ``load()`` returns,
    or an ArtifactError to raise."""
    entries: object = {}

    def __init__(self, state_dir=None):
        self.state_dir = state_dir

    def ensure_record(self):
        pass

    def load(self):
        if isinstance(self.entries, Exception):
            raise self.entries
        return dict(self.entries)

    def content_path(self, name):
        return Path("/managed") / name


def _art(name="a.sh", cls=artifacts.CLASS_SCRIPT):
    return artifacts.Artifact(name=name, dest=Path("/live") / name, cls=cls,
                              auth_hash="h", deployed_hash="h", deployed_at=None)


@pytest.fixture
def fake_registry(monkeypatch):
    _FakeRegistry.entries = {}
    monkeypatch.setattr(artifacts, "ArtifactRegistry", _FakeRegistry)
    return _FakeRegistry


def _out(capsys):
    return "".join(capsys.readouterr())


def test_list_prints_a_row_per_artifact_and_the_unmanaged_candidates(
        fake_registry, monkeypatch, capsys):
    from sysforge.verbs.artifact import ArtifactListVerb

    monkeypatch.setattr(artifacts, "unified_rows", lambda reg: [
        {"status": "ok", "owner": "user", "cls": "script", "name": "a.sh",
         "dest": Path("/live/a.sh")}])
    monkeypatch.setattr(artifacts, "roots_from_config", lambda: (("~/tools", "script"),))
    monkeypatch.setattr(artifacts, "script_root_on_path", lambda: True)
    monkeypatch.setattr(artifacts, "iter_offerable", lambda reg: [
        artifacts.Candidate(Path("/x/b.sh"), "script", artifacts.OWNER_UNKNOWN)])
    res = ArtifactListVerb().execute(argparse.Namespace(unmanaged=True, state_dir=None), None)
    out = _out(capsys)
    assert res.exit_code == 0
    assert "STATUS" in out and "/live/a.sh" in out
    assert f"script        {Path.home()}/tools" in out, "the scanned directories"
    assert "Unmanaged candidates (1)" in out and "[ownership unknown]" in out


def test_list_with_nothing_managed_or_unmanaged(fake_registry, monkeypatch, capsys):
    from sysforge.verbs.artifact import ArtifactListVerb

    monkeypatch.setattr(artifacts, "unified_rows", lambda reg: [])
    monkeypatch.setattr(artifacts, "script_root_on_path", lambda: None)
    monkeypatch.setattr(artifacts, "iter_offerable", lambda reg: [])
    ArtifactListVerb().execute(argparse.Namespace(unmanaged=True, state_dir=None), None)
    out = _out(capsys)
    assert "No managed artifacts." in out and "No unmanaged candidates found." in out


def test_review_corrupt_ignore_list_exits_1(fake_registry, monkeypatch):
    from sysforge.verbs.artifact import ArtifactReviewVerb

    monkeypatch.setattr(artifacts, "IgnoreList", lambda state_dir=None: None)
    monkeypatch.setattr(artifacts, "iter_offerable",
                        lambda reg, ign: (_ for _ in ()).throw(artifacts.ArtifactError("bad")))
    assert ArtifactReviewVerb().execute(
        argparse.Namespace(state_dir=None), None).exit_code == 1


def test_review_with_no_candidates(fake_registry, monkeypatch, capsys):
    from sysforge.verbs.artifact import ArtifactReviewVerb

    monkeypatch.setattr(artifacts, "IgnoreList", lambda state_dir=None: None)
    monkeypatch.setattr(artifacts, "iter_offerable", lambda reg, ign: [])
    assert ArtifactReviewVerb().execute(argparse.Namespace(state_dir=None), None).exit_code == 0
    assert "No candidates to review." in _out(capsys)


def test_review_interactive_adopt_failure_moves_on(fake_registry, monkeypatch, capsys):
    from sysforge.primitives import prompt
    from sysforge.verbs.artifact import ArtifactReviewVerb

    cands = [artifacts.Candidate(Path("/x/a.sh"), "script", "user"),
             artifacts.Candidate(Path("/x/b.sh"), "script", "user")]
    monkeypatch.setattr(artifacts, "IgnoreList", lambda state_dir=None: None)
    monkeypatch.setattr(artifacts, "iter_offerable", lambda reg, ign: cands)
    monkeypatch.setattr(prompt, "is_interactive", lambda: True)
    monkeypatch.setattr(prompt, "prompt_choice", lambda *a, **k: "a")

    def adopt(reg, path, cls):
        if path.name == "a.sh":
            raise artifacts.ArtifactError("a.sh: unreadable")
        return _art("b.sh")
    monkeypatch.setattr(artifacts, "adopt", adopt)
    assert ArtifactReviewVerb().execute(
        argparse.Namespace(state_dir=None, all=False), None).exit_code == 0
    out = _out(capsys)
    assert "a.sh: unreadable" in out and "Adopted b.sh" in out


def test_adopt_verb_reports_success_and_failure(fake_registry, monkeypatch, capsys):
    from sysforge.verbs.artifact import ArtifactAdoptVerb

    monkeypatch.setattr(artifacts, "adopt", lambda reg, path, cls: _art())
    ok = ArtifactAdoptVerb().execute(argparse.Namespace(path="/live/a.sh", cls=None), None)
    assert ok.exit_code == 0 and "Adopted a.sh (script) from /live/a.sh" in _out(capsys)

    monkeypatch.setattr(artifacts, "adopt", lambda reg, path, cls: (_ for _ in ()).throw(
        artifacts.ArtifactError("no such file")))
    bad = ArtifactAdoptVerb().execute(argparse.Namespace(path="/nope", cls=None), None)
    assert bad.exit_code == 1 and "no such file" in _out(capsys)


@pytest.mark.parametrize("entries, editor_bin, rc, msg", [
    (artifacts.ArtifactError("registry corrupt"), "vi", 0, "registry corrupt"),
    ({}, "vi", 0, "is not managed"),
    ({"a.sh": _art()}, None, 0, "no editor available"),
    ({"a.sh": _art()}, "vi", 3, "editor exited with status 3; not re-hashing"),
])
def test_edit_verb_refusals(fake_registry, monkeypatch, capsys, entries, editor_bin, rc, msg):
    from sysforge.primitives import editor
    from sysforge.verbs.artifact import ArtifactEditVerb

    fake_registry.entries = entries
    monkeypatch.setattr(editor, "resolve_editor", lambda: (editor_bin, "env"))
    monkeypatch.setattr(editor, "run_tty_argv", lambda argv: rc)
    monkeypatch.setattr(artifacts, "status_of", lambda reg, art: artifacts.STATUS_OK)
    monkeypatch.setattr(artifacts, "rehash",
                        lambda reg, name: pytest.fail("re-hashed after a refusal"))
    assert ArtifactEditVerb().execute(argparse.Namespace(name="a.sh"), None).exit_code == 1
    assert msg in _out(capsys)


def test_edit_verb_rehashes_and_points_at_deploy(fake_registry, monkeypatch, capsys):
    from sysforge.primitives import editor
    from sysforge.verbs.artifact import ArtifactEditVerb

    fake_registry.entries = {"a.sh": _art()}
    seen = []
    monkeypatch.setattr(editor, "resolve_editor", lambda: ("vi", "env"))
    monkeypatch.setattr(editor, "run_tty_argv", lambda argv: seen.append(argv) or 0)
    monkeypatch.setattr(artifacts, "rehash", lambda reg, name: _art())
    monkeypatch.setattr(artifacts, "status_of", lambda reg, art: artifacts.STATUS_PENDING)
    assert ArtifactEditVerb().execute(argparse.Namespace(name="a.sh"), None).exit_code == 0
    assert seen == [["vi", "/managed/a.sh"]]
    assert "sysforge artifact deploy a.sh" in _out(capsys)


def test_deploy_corrupt_registry_exits_1(fake_registry):
    from sysforge.verbs.artifact import ArtifactDeployVerb

    fake_registry.entries = artifacts.ArtifactError("corrupt")
    args = argparse.Namespace(name="a.sh", all=False, force=False, adopt_live=False)
    assert ArtifactDeployVerb().execute(args, None).exit_code == 1


def test_deploy_all_reports_unchanged_and_written(fake_registry, monkeypatch, capsys):
    from sysforge.verbs.artifact import ArtifactDeployVerb

    fake_registry.entries = {"a.sh": _art("a.sh"), "b.sh": _art("b.sh")}
    monkeypatch.setattr(artifacts, "status_of", lambda reg, art: (
        artifacts.STATUS_OK if art.name == "a.sh" else artifacts.STATUS_PENDING))
    monkeypatch.setattr(artifacts, "deploy", lambda reg, name, **kw: None)
    monkeypatch.setattr(artifacts, "script_root_on_path", lambda: True)
    args = argparse.Namespace(name=None, all=True, force=False, adopt_live=False)
    assert ArtifactDeployVerb().execute(args, None).exit_code == 0
    out = _out(capsys)
    assert "a.sh: ok (unchanged)" in out and "Deployed b.sh" in out


def test_remove_verb_refusals_and_hook_warning(fake_registry, monkeypatch, capsys):
    from sysforge.verbs.artifact import ArtifactRemoveVerb

    args = argparse.Namespace(name="x.hook", purge=True, force=False)
    fake_registry.entries = artifacts.ArtifactError("corrupt")
    assert ArtifactRemoveVerb().execute(args, None).exit_code == 1

    fake_registry.entries = {}
    assert ArtifactRemoveVerb().execute(args, None).exit_code == 1
    assert "x.hook is not managed" in _out(capsys)

    fake_registry.entries = {"x.hook": _art("x.hook", artifacts.CLASS_HOOK)}
    monkeypatch.setattr(artifacts, "remove", lambda reg, name, **kw: (_ for _ in ()).throw(
        artifacts.ArtifactError("live file changed")))
    assert ArtifactRemoveVerb().execute(args, None).exit_code == 1
    out = _out(capsys)
    assert "is a pacman hook" in out and "live file changed" in out

    monkeypatch.setattr(artifacts, "remove", lambda reg, name, **kw: None)
    assert ArtifactRemoveVerb().execute(args, None).exit_code == 0
    assert "Removed x.hook (purged)" in _out(capsys)


# --- 4.2.0-B20..B25, F10, F11: the verbs over a real registry ---

@pytest.fixture
def managed(tmp_path):
    """One adopted script: (registry, live path, args factory)."""
    live = tmp_path / "bin" / "s.sh"
    live.parent.mkdir()
    live.write_text("v1\n")
    reg = artifacts.ArtifactRegistry(state_dir=tmp_path / "state")
    artifacts.adopt(reg, live, cls=artifacts.CLASS_SCRIPT)

    def args(**kw):
        base = dict(name="s.sh", all=False, force=False, adopt_live=False,
                    purge=False, unmanaged=False, state_dir=tmp_path / "state")
        return argparse.Namespace(**{**base, **kw})
    return reg, live, args


def test_the_default_registry_writes_nowhere_near_the_real_data_dir(tmp_path):
    """4.2.0-DEV6: isolating only state_dir put test files over real ones."""
    reg = artifacts.ArtifactRegistry(state_dir=tmp_path)
    assert Path.home() / ".local" not in reg.content_dir.parents


def test_deploy_force_on_a_matching_file_says_unchanged(managed, capsys):
    from sysforge.verbs.artifact import ArtifactDeployVerb

    _, _, args = managed
    assert ArtifactDeployVerb().execute(args(force=True), None).exit_code == 0
    out = _out(capsys)
    assert "s.sh: ok (unchanged)" in out and "Deployed" not in out


def test_deploy_all_leaves_a_removed_artifact_removed(managed, capsys):
    from sysforge.verbs.artifact import ArtifactDeployVerb

    reg, live, args = managed
    artifacts.remove(reg, "s.sh")
    assert ArtifactDeployVerb().execute(args(name=None, all=True), None).exit_code == 0
    assert not live.exists() and "skipped, you removed it" in _out(capsys)

    assert ArtifactDeployVerb().execute(args(), None).exit_code == 0
    assert live.read_text() == "v1\n", "naming it puts it back"


def test_deploy_after_remove_says_the_unit_stays_disabled(managed, monkeypatch, capsys):
    from dataclasses import replace

    from sysforge.verbs.artifact import ArtifactDeployVerb

    reg, _, args = managed
    artifacts.remove(reg, "s.sh")
    entries = reg.load()
    entries["s.sh"] = replace(entries["s.sh"], was_enabled=True)
    reg.save(entries)
    ArtifactDeployVerb().execute(args(), None)
    assert "sudo systemctl enable --now s.sh" in _out(capsys)
    assert reg.load()["s.sh"].was_enabled is False, "said once, not on every deploy"


def test_list_says_what_to_do_about_each_status(managed, monkeypatch, capsys):
    from sysforge.verbs.artifact import ArtifactListVerb

    _, live, args = managed
    monkeypatch.setattr(pacman_hooks, "diff_status", lambda: [])
    ArtifactListVerb().execute(args(), None)
    assert "sysforge artifact d" not in _out(capsys), "nothing to do, nothing said"
    live.write_text("changed\n")
    ArtifactListVerb().execute(args(), None)
    assert "drifted: the live file changed; see `sysforge artifact diff NAME`" in _out(capsys)


def test_every_status_that_needs_something_has_a_next_step():
    from sysforge.verbs.artifact import _NEXT_STEP

    every = {v for k, v in vars(artifacts).items() if k.startswith("STATUS_")}
    assert {st for st, _ in _NEXT_STEP} == every - {artifacts.STATUS_OK}


def test_edit_refuses_when_the_managed_copy_is_gone(managed, monkeypatch, capsys):
    from sysforge.primitives import editor
    from sysforge.verbs.artifact import ArtifactEditVerb

    reg, _, args = managed
    reg.content_path("s.sh").unlink()
    monkeypatch.setattr(editor, "run_tty_argv",
                        lambda argv: pytest.fail("opened an empty file"))
    assert ArtifactEditVerb().execute(args(), None).exit_code == 1
    assert "--adopt-live" in _out(capsys)


def test_diff_verb(managed, capsys):
    from sysforge.verbs.artifact import ArtifactDiffVerb

    reg, live, args = managed
    assert ArtifactDiffVerb.requires_sentinel is False
    assert ArtifactDiffVerb().execute(args(), None).exit_code == 0
    assert "matches the managed copy" in _out(capsys)
    live.write_text("v2\n")
    for a in (args(), args(name=None)):
        assert ArtifactDiffVerb().execute(a, None).exit_code == 0
        out = _out(capsys)
        assert "-v2" in out and "+v1" in out, "from the live file to the managed copy"
    assert ArtifactDiffVerb().execute(args(name="nope"), None).exit_code == 1

    artifacts.remove(reg, "s.sh", force=True)
    ArtifactDiffVerb().execute(args(name=None), None)
    assert "Every live file matches" in _out(capsys), "a removed one is not a difference"


def test_unadopt_verb(managed, capsys):
    from sysforge.verbs.artifact import ArtifactUnadoptVerb

    reg, live, args = managed
    assert ArtifactUnadoptVerb.requires_sentinel is False
    assert ArtifactUnadoptVerb().execute(args(), None).exit_code == 0
    assert live.read_text() == "v1\n" and reg.load() == {}
    assert "is no longer managed" in _out(capsys)
    assert ArtifactUnadoptVerb().execute(args(), None).exit_code == 1


# --- 4.2.0-F13: what `deploy --all` does with copies from an earlier installation ---

@pytest.fixture
def reinstalled(managed, tmp_path):
    """The `managed` script and a unit, seen from a new system's empty registry."""
    reg, live, args = managed
    unit = tmp_path / "units" / "u.service"
    unit.parent.mkdir()
    unit.write_text("[Service]\n[Install]\nWantedBy=default.target\n")
    artifacts.adopt(reg, unit, cls=artifacts.CLASS_UNIT)
    live.unlink()
    unit.unlink()
    new_state = tmp_path / "new-state"
    return live, unit, lambda **kw: args(state_dir=new_state, **kw)


def test_list_shows_saved_copies_and_what_to_do(reinstalled, capsys):
    from sysforge.verbs.artifact import ArtifactListVerb
    live, unit, args = reinstalled
    assert ArtifactListVerb().execute(args(), None).exit_code == 0
    out = _out(capsys)
    assert out.count("saved") >= 2 and str(unit) in out
    assert "earlier installation" in out


@pytest.mark.parametrize("answer, written", [("y", True), ("n", False), (None, False)])
def test_deploy_all_shows_saved_copies_and_asks(reinstalled, monkeypatch, capsys,
                                                answer, written):
    from sysforge.verbs import artifact as verb
    live, unit, args = reinstalled
    monkeypatch.setattr(verb.prompt, "is_interactive", lambda: answer is not None)
    monkeypatch.setattr(verb.prompt, "prompt_choice", lambda *a, **k: answer)
    calls = []
    monkeypatch.setattr(artifacts, "run_privileged", lambda argv, **kw: calls.append(argv))
    assert verb.ArtifactDeployVerb().execute(args(all=True, name=None), None).exit_code == 0
    out = _out(capsys)
    assert str(live) in out and str(unit) in out
    assert live.exists() is written
    assert bool(calls) is written
    assert ("sudo systemctl enable --now u.service" in out) is written

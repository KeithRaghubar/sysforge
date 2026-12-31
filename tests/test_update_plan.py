"""update/plan.py — the pure plan model behind update's confirmation (3.1.0-F4)."""
from types import SimpleNamespace

from sysforge.update import plan as up
from sysforge.primitives.build_sandbox import SandboxPolicy
from sysforge.primitives.linkage import LibChange
from sysforge.primitives.net_policy import NetPolicy
from sysforge.primitives.pkgbuild_review import ReviewPolicy


def _r(pkgbase, inst="1-1", new="2-1"):
    return SimpleNamespace(pkgbase=pkgbase, pkgnames=[pkgbase], installed_ver=inst,
                           pkgbuild_ver=new)


def test_posture_line(monkeypatch):
    monkeypatch.setenv("NO_COLOR", "1")
    line = up.posture_line(
        ReviewPolicy(),
        SandboxPolicy(enabled=True, clean=True, update=False, local_repo=True),
        NetPolicy(frozen=True, thawed=frozenset({"b", "a"}), aur_enabled=False))
    assert line == ("review: prompt (trusted: repo) | sandbox: on (clean, local-repo)"
                    " | freeze: on (thawed: a, b) | AUR: off")
    assert "sandbox: off" in up.posture_line(
        ReviewPolicy(), SandboxPolicy(enabled=False),
        NetPolicy(frozen=False, thawed=frozenset()))


def test_build_plan_rows_and_marks():
    plan = up.build_plan(
        to_build=[_r("htop"), _r("mesa", "1-1", "1-1")],
        pending_pacman_upgrade=[_r("firefox")],
        sysupgrade_pending=True,
        promoted={"mesa": "flags drifted"},
        review_marks={"htop"},
        sandbox_marks={"mesa": "host build: profile override"},
        posture="P",
    )
    assert [(r.verb, r.name) for r in plan.rows] == [
        ("rebuild", "htop"), ("rebuild", "mesa"),
        ("upgrade", "firefox"), ("sysupgrade", "pacman -Syu")]
    assert plan.rows[0].marks == ("PKGBUILD to review",)
    assert plan.rows[1].detail == "flags drifted"
    assert plan.rows[1].marks == ("host build: profile override",)
    assert not plan.is_empty()


def test_render_plan(monkeypatch):
    monkeypatch.setenv("NO_COLOR", "1")
    row = up.PlanRow("rebuild", "htop", "1 → 2", ("PKGBUILD to review",))
    plan = up.Plan(posture="P", rows=(row,))
    lines = up.render_plan(plan)
    assert "Plan: P" in lines[0] and "[UPDATE]" in lines[0]
    assert lines[1].split() == ["rebuild", "htop", "1", "→", "2", "[PKGBUILD", "to", "review]"]


def test_empty_plan():
    assert up.Plan(posture="P", rows=()).is_empty()


def test_profiles_override_sandbox():
    assert not up.profiles_override_sandbox({"profiles": {"x": {"cflags": "-O2"}}})
    assert up.profiles_override_sandbox({"profiles": {"x": {"sandbox_builds": False}}})
    assert up.profiles_override_sandbox({"defaults": {"sandbox_builds": True}})


def _plan(**kw):
    base = dict(to_build=[], pending_pacman_upgrade=[], sysupgrade_pending=False, promoted={},
                review_marks=set(), sandbox_marks={}, posture="P")
    return up.build_plan(**{**base, **kw})


def test_library_changes_follow_the_version_change(monkeypatch):
    """4.1.0-F9: libraries that move together share one version pair."""
    monkeypatch.setenv("NO_COLOR", "1")
    plan = _plan(to_build=[_r("app"), _r("other")], lib_changes={"app": [
        LibChange("libicui18n.so", "78", "79"), LibChange("libicuuc.so", "78", "79"),
        LibChange("libold.so", "1", None)]})
    app, other = up.render_plan(plan)[1:]
    assert app.split("2-1", 1)[1].strip() == (
        "libicui18n.so, libicuuc.so 78 → 79; libold.so 1 gone")
    assert ".so" not in other


def test_the_previewed_upgrade_is_counted_and_named():
    row, = _plan(sysupgrade_pending=True, sysupgrade_names=["icu", "zlib"]).rows
    assert row.detail == "2 repo package(s), before the builds: icu, zlib"
    row, = _plan(sysupgrade_pending=True, sysupgrade_deferred="why").rows
    assert "after the builds: why" in row.detail


def test_build_times_have_a_column_before_the_version(monkeypatch):
    """4.2.0-F8: only what is compiled has a time, and the total says what `?` is."""
    monkeypatch.setenv("NO_COLOR", "1")
    lines = up.render_plan(_plan(
        to_build=[_r("mesa"), _r("htop"), _r("new")], pending_pacman_upgrade=[_r("firefox")],
        review_marks={"htop"}, build_seconds={"mesa": 3725, "htop": 45, "new": None}))
    assert lines[1:] == [
        "    rebuild    mesa     ~1h 02m  1-1 → 2-1",
        "    rebuild    htop        ~45s  1-1 → 2-1  [PKGBUILD to review]",
        "    rebuild    new            ?  1-1 → 2-1",
        "    upgrade    firefox           1-1 → 2-1",
        "    Estimated build time: ~1h 02m, plus 1 package with no history (?)",
    ]


def test_no_times_without_history(monkeypatch):
    monkeypatch.setenv("NO_COLOR", "1")
    lines = up.render_plan(_plan(to_build=[_r("new")], build_seconds={"new": None}))
    assert lines[1:] == ["    rebuild    new  1-1 → 2-1"]

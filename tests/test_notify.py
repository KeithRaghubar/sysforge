# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""The notification for broken packages and its units (4.2.0-F4)."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from test_use_levels import _imports

from sysforge import notify
from sysforge.primitives import (
    build_lock, config, install_reconcile, prepared_repairs, repair_queue, stage_sentinel,
)
from sysforge.primitives.prepared_repairs import Prepared

REPO = Path(__file__).resolve().parent.parent
UNITS = REPO / "etc/systemd/user"


@pytest.fixture
def desktop(tmp_path, monkeypatch):
    """``desktop.sent`` collects notifications, ``desktop.started`` units."""
    class Desktop:
        broken: set[str] = {"foo"}
        cfg: dict = {}
        sent: list = []
        started: list = []

        def flag(self, *names):
            d = tmp_path / "sentinels"
            d.mkdir(exist_ok=True)
            (d / "linkage").write_text("2026-12-27T00:00:00Z\n" + "\n".join(names) + "\n")
    d = Desktop()
    d.sent, d.started, d.state = [], [], tmp_path / "state"
    monkeypatch.setenv("SYSFORGE_STATE_DIR", str(d.state))
    monkeypatch.setattr(prepared_repairs.paths, "USER_STATE_DIR", tmp_path / "user")
    monkeypatch.setattr(install_reconcile, "SENTINEL_DIR", tmp_path / "sentinels")
    monkeypatch.setattr(config, "load_sysforge_toml", lambda: {"repair": d.cfg})
    monkeypatch.setattr(notify, "still_broken", lambda names: set(names) & d.broken)

    def probe(argv, **kwargs):
        if argv[0] == "busctl":
            d.sent.append((argv[-8], argv[-7]))
        else:
            d.started.append(argv[-1])
        return subprocess.CompletedProcess(argv, 0, "", "")
    monkeypatch.setattr(notify.run, "probe", probe)
    return d


def test_a_flagged_package_is_named_with_its_repair(desktop):
    desktop.flag("foo", "fixed")
    assert notify.main([]) == 0
    [(summary, body)] = desktop.sent
    assert summary == "An upgrade broke foo"
    assert "sysforge repair" in body and desktop.started == []


def test_it_only_reads(desktop):
    """Deleting the sentinel would trigger the path unit again."""
    desktop.flag("foo")
    notify.main([])
    assert install_reconcile.linkage_targets() == {"foo"}
    assert not desktop.state.exists()


@pytest.mark.parametrize("argv,count", [([], 0), (["--login"], 1)])
def test_a_deleted_sentinel_does_not_notify_but_a_login_does(desktop, argv, count):
    """``update`` and ``repair`` move the flags into the queue file while they
    run, which triggers the unit; at login that file is what counts."""
    repair_queue.add(desktop.state, {"foo": "why"})
    notify.main(argv)
    assert len(desktop.sent) == count


def test_it_waits_for_a_running_install(desktop, monkeypatch):
    """An upgrade sysforge repairs in the same run is never announced."""
    desktop.flag("foo")
    lock = build_lock.build_lock(stage_sentinel.lock_path(desktop.state), label="x", noun="y")
    lock.__enter__()

    def finish(_seconds):
        desktop.broken = set()
        lock.__exit__(None, None, None)
    monkeypatch.setattr(notify.time, "sleep", finish)
    notify.main([])
    assert desktop.sent == [] and desktop.broken == set()


@pytest.mark.parametrize("raw,mode", [("on", "on"), ("prepare", "prepare"), ("off", "off"),
                                      (False, "off"), (True, "on"), ("loud", "on")])
def test_the_setting(raw, mode):
    assert notify.resolve_mode({"repair": {"notify": raw}}) == mode
    assert notify.resolve_mode({}) == "on"


def test_off_does_nothing(desktop):
    desktop.cfg = {"notify": "off"}
    desktop.flag("foo")
    assert notify.main([]) == 0 and desktop.sent == []


def test_without_a_notification_service_it_gives_up(monkeypatch):
    calls: list = []
    monkeypatch.setattr(notify.time, "sleep", lambda s: None)
    monkeypatch.setattr(notify.run, "probe", lambda argv, **k: (
        calls.append(argv), subprocess.CompletedProcess(argv, 1, "", "no owner"))[1])
    assert notify.send("s", "b", tries=3) is False and len(calls) == 3


def test_the_body_is_escaped_and_long_lists_are_cut(desktop):
    names = [f"p{i}" for i in range(8)]
    desktop.broken = set(names)
    desktop.flag(*names)
    notify.main([])
    assert desktop.sent[0][0].endswith("p4 and 3 more")
    notify.send("s", "<b>&")
    assert desktop.sent[1][1] == "&lt;b&gt;&amp;"


# --- prepare (4.2.0-F5) ---------------------------------------------------------

def test_prepare_starts_the_background_build_once(desktop):
    desktop.cfg = {"notify": "prepare"}
    desktop.flag("foo")
    notify.main([])
    assert desktop.started == [prepared_repairs.UNIT]
    assert "in the background" in desktop.sent[0][1]
    notify.main(["--prepared"])
    assert desktop.started == [prepared_repairs.UNIT]


def test_a_finished_build_is_announced(desktop, tmp_path):
    desktop.cfg = {"notify": "prepare"}
    desktop.flag("foo")
    pkg = tmp_path / "foo-1-1-any.pkg.tar"
    pkg.write_text("x")
    prepared_repairs.save({"foo": Prepared({"foo": "1-1"}, {str(pkg): "0"})})
    notify.main(["--prepared"])
    assert desktop.sent[0][0] == "The repair of foo is ready" and desktop.started == []


def test_a_build_that_could_not_be_made_says_why_and_is_not_retried_at_login(desktop):
    desktop.cfg = {"notify": "prepare"}
    desktop.flag("foo")
    prepared_repairs.save({"foo": Prepared({"foo": "1-1"}, why_not="its source has no checksum")})
    notify.main(["--login"])
    assert desktop.started == [] and "its source has no checksum" in desktop.sent[0][1]
    notify.main([])
    assert desktop.started == [prepared_repairs.UNIT]


# --- the units ------------------------------------------------------------------

def test_the_units_run_what_exists():
    text = {u.name: u.read_text() for u in UNITS.iterdir()}
    assert "PathModified=/var/lib/sysforge/sentinels/linkage\n" in text["sysforge-notify.path"]
    for name in ("sysforge-notify.service", "sysforge-notify-login.service"):
        assert "ExecStart=/usr/lib/sysforge/notify-helper.sh notify" in text[name]
    prepare = text[prepared_repairs.UNIT]
    assert "ExecStart=-/usr/lib/sysforge/notify-helper.sh prepare" in prepare
    assert "ExecStartPost=/usr/lib/sysforge/notify-helper.sh notify --prepared" in prepare
    # The enabled ones skip greeter and service accounts, and don't delay a login.
    for name in ("sysforge-notify.path", "sysforge-notify-login.service"):
        assert "ConditionUser=!@system" in text[name]
        assert "WantedBy=default.target" in text[name]
    assert "Type=exec" in text["sysforge-notify-login.service"]


@pytest.mark.parametrize("pkgbuild", ["PKGBUILD", "PKGBUILD-git"])
def test_both_packages_enable_the_units(pkgbuild):
    text = (REPO / pkgbuild).read_text()
    for unit in UNITS.iterdir():
        assert f"etc/systemd/user/{unit.name} " in text
    assert "ln -s ../sysforge-notify.path ../sysforge-notify-login.service" in text


def test_the_notifier_loads_no_build_code():
    """Level 1 (§Philosophy "Levels of use"): primitives only."""
    seen, queue = set(), ["sysforge.notify"]
    while queue:
        if (m := queue.pop()) not in seen:
            seen.add(m)
            queue += _imports(m, at_load_only=True)
    outside = {m for m in seen if not m.startswith("sysforge.primitives")}
    assert outside == {"sysforge", "sysforge.log", "sysforge.notify"}


@pytest.mark.skipif(not Path("/usr/bin/python3").exists(), reason="needs /usr/bin/python3")
def test_the_helper_runs_the_checkout_it_is_linked_from(tmp_path):
    """A dev install has no sysforge the system python can import."""
    link = tmp_path / "notify-helper.sh"
    link.symlink_to(REPO / "tools/notify-helper.sh")
    env = {"PATH": "/usr/bin", "HOME": str(tmp_path), "SYSFORGE_STATE_DIR": str(tmp_path),
           "SYSFORGE_CONFIG_DIR": str(REPO / "tests/data/etc/sysforge")}
    res = subprocess.run([str(link), "notify", "--login"], env=env, capture_output=True,
                         text=True, timeout=60)
    assert (res.returncode, res.stdout, res.stderr) == (0, "", "")
    assert subprocess.run([str(link), "bogus"], env=env, capture_output=True).returncode == 2

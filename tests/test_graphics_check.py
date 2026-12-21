"""`doctor.run_graphics_check`: the graphics system axes plus the package walk
over the graphics stack, as one report (4.1.0-F2)."""
import json
from pathlib import Path

import pytest

from cli_args import cli_args
from sysforge import doctor
from sysforge.primitives import diagnostics as diag

_SCHEMA = json.loads(
    (Path(__file__).parent / "data" / "json-schema" / "doctor.schema.json").read_text())


@pytest.fixture
def fake_axes(monkeypatch):
    """Replace the axis registry; returns the names run, in order."""
    ran: list[str] = []
    findings = {"graphics": [], "gfxperf": [], "abi": []}

    def _axis(name, label):
        def produce():
            ran.append(name)
            return diag.AxisResult(list(findings[name]), diag.Roster(ran=[f"{name}_check"]))
        return diag.Axis(name, label, produce, clean_msg=f"{name} clean")

    monkeypatch.setattr(doctor, "_system_axes", lambda config, args=None: {
        "graphics": _axis("graphics", "system graphics checks"),
        "gfxperf": _axis("gfxperf", "graphics performance checks"),
        "abi": _axis("abi", "package depends + ABI linkage"),
        "network": _axis("network", "network"),
    })
    return ran, findings


def _args(*flags):
    args = cli_args("doctor", "system", *flags)
    args.config = {}  # what DoctorSystemVerb.pre_check loads
    return args


def test_graphics_check_runs_graphics_then_abi(fake_axes, capsys):
    ran, _ = fake_axes
    assert doctor.run_graphics_check(_args(), perf=False) == 0
    assert ran == ["graphics", "abi"]
    err = capsys.readouterr().err
    assert err.index("== system graphics checks ==") < err.index(
        "== package depends + ABI linkage ==")
    assert "graphics performance checks" not in err


def test_graphics_check_perf_adds_gfxperf(fake_axes):
    ran, _ = fake_axes
    doctor.run_graphics_check(_args(), perf=True)
    assert ran == ["graphics", "gfxperf", "abi"]


def test_graphics_check_targets_the_graphics_stack(fake_axes):
    args = _args()
    doctor.run_graphics_check(args, perf=False)
    assert args.graphics is True


def test_graphics_check_walks_each_graphics_package_and_its_direct_depends(fake_axes):
    """Not the whole closure: the compositor's roots pull in the desktop and
    systemd. The full closure walk stays `doctor pkg --graphics`."""
    args = _args()
    doctor.run_graphics_check(args, perf=False)
    assert args.shallow is True


def test_graphics_check_json_is_one_document(fake_axes, capsys):
    from test_json_output import _validate
    rc = doctor.run_graphics_check(_args("--json"), perf=True)
    doc = json.loads(capsys.readouterr().out)  # raises unless exactly one document
    _validate(doc, _SCHEMA)
    assert doc["scope"] == "graphics"
    assert [a["name"] for a in doc["axes"]] == ["graphics", "gfxperf", "abi"]
    assert doc["affected"] == []
    assert rc == 0


def test_graphics_check_exit_code_is_one_on_error(fake_axes):
    _, findings = fake_axes
    findings["graphics"].append(diag.Finding("graphics", diag.SEV_ERROR, "x", "broken"))
    assert doctor.run_graphics_check(_args(), perf=False) == 1


def test_graphics_check_exit_code_is_one_when_a_package_is_affected(fake_axes, monkeypatch):
    real = doctor._abi_walk_for

    def _walk(args, config):
        walk = real(args, config)
        walk.affected = [("mesa", 2, "")]
        return walk
    monkeypatch.setattr(doctor, "_abi_walk_for", _walk)
    assert doctor.run_graphics_check(_args(), perf=False) == 1

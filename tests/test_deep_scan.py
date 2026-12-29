# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""The deep scan (4.2.0-F1), over programs a real compiler and linker made.

A scan that reports nothing looks the same as one that sees nothing, so each
check is shown a file that has the fault and one that differs only in that.
"""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
from cli_args import cli_args

from sysforge import doctor
from sysforge.primitives import deep_scan, pacman

needs_cc = pytest.mark.skipif(shutil.which("gcc") is None, reason="needs gcc")


def _cc(out: Path, source: str, *flags: str) -> Path:
    out.parent.mkdir(parents=True, exist_ok=True)
    src = out.with_name(out.name + ".c")
    src.write_text(source)
    subprocess.run(["gcc", "-o", str(out), str(src), *flags], check=True, cwd=out.parent)
    src.unlink()
    return out


def _messages(root: Path, *names: str) -> list[str]:
    owned = [str(p.relative_to(root)) for p in root.rglob("*") if p.is_file()]
    found = deep_scan.scan(names or ["app"], files_by_pkg={"app": owned}, file_root=root)
    return [f.message for f in found.get("app", [])]


def _program(root: Path, *flags: str) -> Path:
    """A program calling ``old()`` from a library that then drops it."""
    lib = root / "usr/lib"
    _cc(lib / "libdeep.so", "int old(void){return 1;} int kept(void){return 2;}",
        "-shared", "-fPIC")
    _cc(root / "usr/bin/app", "int old(void); int main(void){return old();}",
        f"-L{lib}", "-ldeep", f"-Wl,-rpath,{lib}", *flags)
    return lib


@needs_cc
def test_a_program_whose_library_dropped_a_symbol(tmp_path):
    lib = _program(tmp_path, "-Wl,-z,now")
    assert _messages(tmp_path) == []
    _cc(lib / "libdeep.so", "int kept(void){return 2;}", "-shared", "-fPIC")
    assert _messages(tmp_path) == ["app: no library it loads provides the symbol old"]


@needs_cc
def test_a_lazily_bound_program_is_not_judged(tmp_path):
    """It may never call the function (nvidia-container-toolkit does this)."""
    lib = _program(tmp_path, "-Wl,-z,lazy")
    _cc(lib / "libdeep.so", "int kept(void){return 2;}", "-shared", "-fPIC")
    assert _messages(tmp_path) == []


@needs_cc
def test_a_plugin_may_take_symbols_from_its_host(tmp_path):
    _cc(tmp_path / "usr/lib/app/plug.so", "int host(void); int go(void){return host();}",
        "-shared", "-fPIC", "-Wl,-z,now")
    assert _messages(tmp_path) == []


@needs_cc
def test_a_versioned_symbol_in_a_program(tmp_path):
    lib = tmp_path / "usr/lib"
    lib.mkdir(parents=True)
    script = tmp_path / "v.map"

    def build(body: str, names: str) -> None:
        script.write_text(f"DEEP_1 {{ global: {names} local: *; }};\n")
        _cc(lib / "libdeep.so", body, "-shared", "-fPIC", f"-Wl,--version-script={script}")
    build("int old(void){return 1;} int kept(void){return 2;}", "old; kept;")
    _cc(tmp_path / "usr/bin/app", "int old(void); int main(void){return old();}",
        f"-L{lib}", "-ldeep", f"-Wl,-rpath,{lib}")
    assert _messages(tmp_path) == []
    build("int kept(void){return 2;}", "kept;")
    [message] = _messages(tmp_path)
    assert "undefined versioned symbol" in message and "old@DEEP_1" in message


@needs_cc
def test_a_missing_library_is_not_also_a_missing_symbol(tmp_path):
    """The missing-library check reports it; naming its symbols adds nothing."""
    lib = _program(tmp_path, "-Wl,-z,now")
    (lib / "libdeep.so").unlink()
    assert _messages(tmp_path) == []


@needs_cc
def test_a_program_interpreter_that_is_gone(tmp_path):
    _cc(tmp_path / "usr/bin/app", "int main(void){return 0;}",
        "-Wl,--dynamic-linker=/lib/ld-gone.so.1")
    _cc(tmp_path / "usr/bin/fine", "int main(void){return 0;}")
    assert _messages(tmp_path) == ["app: program interpreter /lib/ld-gone.so.1 does not exist"]


@needs_cc
def test_a_cpu_level_this_machine_lacks(tmp_path, monkeypatch):
    _cc(tmp_path / "usr/bin/app", "int main(void){return 0;}", "-march=x86-64-v3",
        "-Wl,-z,x86-64-v3")
    monkeypatch.setattr(deep_scan, "cpu_levels", lambda text: {"baseline", "v2"})
    assert _messages(tmp_path) == ["app: needs an x86-64-v3 CPU, which this is not"]
    monkeypatch.setattr(deep_scan, "cpu_levels", lambda text: {"baseline", "v2", "v3"})
    assert _messages(tmp_path) == []


def test_cpu_levels_need_every_flag():
    v2 = "cx16 lahf_lm popcnt sse4_1 sse4_2 ssse3"
    v3 = "avx avx2 bmi1 bmi2 f16c fma abm movbe xsave"
    assert deep_scan.cpu_levels(f"flags\t\t: {v2}\n") == {"baseline", "v2"}
    assert deep_scan.cpu_levels(f"flags : {v2} {v3}\n") == {"baseline", "v2", "v3"}
    assert deep_scan.cpu_levels(f"flags : {v3}\n") == {"baseline"}
    assert deep_scan.cpu_levels("processor : 0\n") is None


def test_only_a_command_s_script_interpreter_counts(tmp_path):
    """Packages ship sample scripts for shells nobody installed."""
    for rel in ("usr/bin/tool", "usr/share/doc/app/sample"):
        p = tmp_path / rel
        p.parent.mkdir(parents=True)
        p.write_text("#!/usr/bin/gone-sf -x\n")
    (tmp_path / "usr/bin/ok").write_text("#!/bin/sh\n")
    assert _messages(tmp_path) == ["tool: its interpreter /usr/bin/gone-sf does not exist"]


@pytest.mark.parametrize("module,owner_file,what", [
    ("usr/lib/python3.99/site-packages/mod/a.py", "usr/bin/python3.99", "Python 3.99"),
    ("usr/lib/perl5/5.99/vendor_perl/A.pm", "usr/lib/perl5/5.99/core_perl/Config.pm",
     "Perl 5.99"),
    ("usr/lib/modules/9.9.9-sf/extra/a.ko.zst", "usr/lib/modules/9.9.9-sf/modules.builtin",
     "kernel 9.9.9-sf"),
])
def test_modules_for_a_version_that_is_gone(tmp_path, module, owner_file, what):
    path = tmp_path / module
    path.parent.mkdir(parents=True)
    path.write_text("")
    [message] = _messages(tmp_path)
    assert f"installed for {what}, which is not installed" in message
    (tmp_path / owner_file).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / owner_file).write_text("")
    assert _messages(tmp_path) == []


def test_doctor_deep_reports_what_the_scan_finds(tmp_path, monkeypatch, capsys):
    """And only then: the default check stays as fast as it was."""
    from sysforge import repair_core
    monkeypatch.setenv("SYSFORGE_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(doctor.pacman, "get_all_installed_packages", lambda: {"app": "1"})
    monkeypatch.setattr(doctor.pacman, "get_foreign_packages", lambda: {"app": "1"})
    monkeypatch.setattr(doctor, "_walk_closure", lambda roots, shallow: ["app"])
    monkeypatch.setattr(doctor, "_parse_ldconfig", lambda fn: set())
    monkeypatch.setattr(doctor, "_check_one", lambda *a, **k: ([], [], [], False))
    monkeypatch.setattr(pacman, "get_all_package_files", lambda **k: {"app": []})
    monkeypatch.setattr(deep_scan.Scanner, "findings", lambda *a, **k: [
        deep_scan.AbiFinding(so="/usr/bin/app", kind="deep", message="app: is broken")])
    monkeypatch.setattr(repair_core, "find_broken", lambda names: dict.fromkeys(names, "x"))

    def run(*flags) -> tuple[int, str]:
        args = cli_args("doctor", "pkg", "app", "--abi", *flags)
        args.config = {}
        return doctor.cmd_doctor_pkg(args), "".join(capsys.readouterr())
    assert run()[0] == 0
    code, out = run("--deep")
    assert code == 1 and "app: is broken" in out and "sysforge repair app" in out

# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""`sysforge extras` (4.1.0-F7): the rules, the removal check and the report."""
import json
import subprocess
from pathlib import Path

import pytest

from cli_args import cli_args
from sysforge import extras_cmd
from sysforge.primitives import extras
from sysforge.primitives.extras import Hardware, KernelFacts, PackageData, Removal
from sysforge.verbs.runner import run_verb
from test_json_output import _schema, _validate

PC = Hardware("x86_64", ("nvidia",), False)


def _icd(*drivers):
    return [f"usr/share/vulkan/icd.d/{d}_icd.json" for d in drivers]


def _data(**pkgs) -> PackageData:
    """``name={"depends": …, "provides": …, "opt": …, "files": …, "desc": …}``;
    ``_`` in a keyword stands for ``-``."""
    pkgs = {k.replace("_", "-"): v for k, v in pkgs.items()}
    fields = {n: {"%BASE%": [p.get("base", n)], "%DEPENDS%": p.get("depends", []),
                  "%PROVIDES%": p.get("provides", []), "%OPTDEPENDS%": p.get("opt", []),
                  "%DESC%": [p.get("desc", f"{n} description")]} for n, p in pkgs.items()}
    return PackageData(fields, {n: p.get("files", []) for n, p in pkgs.items()},
                       dict.fromkeys(pkgs, "1-1"))


def _driver(*drivers, **extra):
    return {"provides": ["vulkan-driver"], "files": _icd(*drivers), **extra}


def _names(rows):
    return [r.name for r in rows]


# --- drivers -----------------------------------------------------------------

@pytest.mark.parametrize("driver, needed_on", [
    ("asahi", Hardware("aarch64", ("nvidia",), False)),
    ("broadcom", Hardware("aarch64", ("nvidia",), False)),
    ("freedreno", Hardware("aarch64", ("nvidia",), False)),
    ("panfrost", Hardware("aarch64", ("nvidia",), False)),
    ("powervr_mesa", Hardware("aarch64", ("nvidia",), False)),
    ("radeon", Hardware("x86_64", ("nvidia", "amd"), False)),
    ("intel", Hardware("x86_64", ("intel", "nvidia"), False)),
    ("intel_hasvk", Hardware("x86_64", ("intel", "nvidia"), False)),
    ("virtio", Hardware("x86_64", ("nvidia",), True)),
    ("gfxstream_vk", Hardware("x86_64", ("nvidia",), True)),
    ("dzn", Hardware("x86_64", ("nvidia",), True)),
])
def test_a_driver_is_not_needed_only_without_its_hardware(driver, needed_on):
    data = _data(drv=_driver(driver))
    assert _names(extras.graphics_extras(data, PC).not_needed) == ["drv"]
    assert extras.graphics_extras(data, needed_on).not_needed == ()


def test_nouveau_needs_an_nvidia_gpu():
    data = _data(vulkan_nouveau=_driver("nouveau"))
    amd = Hardware("x86_64", ("amd",), False)
    assert _names(extras.graphics_extras(data, amd).not_needed) == ["vulkan-nouveau"]


def test_nouveau_is_optional_only_beside_the_nvidia_driver():
    alone = extras.graphics_extras(_data(vulkan_nouveau=_driver("nouveau")), PC)
    assert (alone.not_needed, alone.optional) == ((), ())
    both = extras.graphics_extras(
        _data(vulkan_nouveau=_driver("nouveau"), nvidia_utils=_driver("nvidia")), PC)
    assert _names(both.optional) == ["vulkan-nouveau"]


def test_unknown_virtualization_rules_out_no_guest_driver():
    unsure = Hardware("x86_64", ("nvidia",), None)
    assert extras.graphics_extras(_data(v=_driver("virtio")), unsure).not_needed == ()


def test_a_lib32_manifest_names_the_same_driver():
    data = _data(lib32_vulkan_radeon={
        "files": ["usr/share/vulkan/icd.d/radeon_icd.i686.json"]})
    assert _names(extras.graphics_extras(data, PC).not_needed) == ["lib32-vulkan-radeon"]


def test_a_mesa_that_bundles_every_driver_is_not_listed():
    bundled = _data(mesa_git=_driver("radeon", "intel", "nouveau", "lvp"))
    assert extras.graphics_extras(bundled, PC).not_needed == ()
    # Every driver ruled out, but it is also the OpenGL driver.
    files = _icd("radeon") + ["usr/lib/dri/radeonsi_dri.so"]
    assert extras.graphics_extras(_data(mesa_git={"files": files}), PC).not_needed == ()


@pytest.mark.parametrize("manifest", ["future_icd.json", "amd_icd64.json"])
def test_an_unknown_manifest_is_never_ruled_out(manifest):
    data = _data(x={"files": _icd("radeon") + [f"usr/share/vulkan/icd.d/{manifest}"]})
    assert extras.graphics_extras(data, PC).not_needed == ()


@pytest.mark.parametrize("gpus, says", [((), "no GPU was found"),
                                        (("nvidia", "other"), "unknown vendor")])
def test_without_a_sure_gpu_nothing_is_ruled_out(gpus, says):
    found = extras.graphics_extras(_data(v=_driver("asahi")), Hardware("x86_64", gpus, False))
    assert found.not_needed == ()
    assert says in (found.undecided or "")


# --- the removal check --------------------------------------------------------

def test_a_shared_virtual_dependency_does_not_pin_the_drivers():
    """steam needs `vulkan-driver`, which every driver provides."""
    data = _data(steam={"depends": ["vulkan-driver"]}, nvidia_utils=_driver("nvidia"),
                 vulkan_asahi=_driver("asahi"), vulkan_radeon=_driver("radeon"))
    assert _names(extras.graphics_extras(data, PC).not_needed) == [
        "vulkan-asahi", "vulkan-radeon"]


def test_the_last_providers_stay():
    data = _data(steam={"depends": ["vulkan-driver"]},
                 vulkan_asahi=_driver("asahi"), vulkan_radeon=_driver("radeon"))
    assert extras.graphics_extras(data, PC).not_needed == ()


def test_keeping_one_keeps_what_it_needs():
    data = _data(app={"depends": ["a"]}, a={"depends": ["b>=2"]}, b={}, c={})
    assert extras.removable({"a", "b", "c"}, data) == {"c"}


def _pacman(monkeypatch, rc, out="", err=""):
    seen = []

    def probe(cmd, **_):
        seen.append(cmd)
        return subprocess.CompletedProcess(cmd, rc, out, err)
    monkeypatch.setattr(extras.run, "probe", probe)
    return seen


def test_plan_removal_reads_the_size_and_the_extra_packages(monkeypatch):
    seen = _pacman(monkeypatch, 0, "b 1048576\nleftover 1048576\na 2097152\n")
    plan = extras.plan_removal(["b", "a"])
    assert plan == Removal(("a", "b"), ("leftover",), 4194304)
    assert "-Rsp" in seen[0]


def test_plan_removal_reports_why_pacman_refuses(monkeypatch):
    _pacman(monkeypatch, 1, err="error: failed to prepare transaction\n"
                                ":: removing a breaks dependency 'a' required by app\n")
    plan = extras.plan_removal(["a"])
    assert plan.blocked == "removing a breaks dependency 'a' required by app"


# --- optional and suggested ---------------------------------------------------

def test_optional_extras_match_git_and_lib32_builds():
    layer = "usr/share/vulkan/explicit_layer.d/x.json"
    data = _data(
        vulkan_validation_layers_git={"provides": ["vulkan-validation-layers=1.4"],
                                      "files": [layer]},
        lib32_mangohud_git={"provides": ["lib32-mangohud"], "files": [layer]},
        vulkan_swrast=_driver("lvp"))
    found = {a.name: a.reason for a in extras.graphics_extras(data, PC).optional}
    assert set(found) == {"vulkan-validation-layers-git", "lib32-mangohud-git", "vulkan-swrast"}
    assert found["lib32-mangohud-git"].endswith("(32-bit)")


def test_an_extra_something_needs_is_not_optional():
    data = _data(vulkan_swrast=_driver("lvp"), app={"depends": ["vulkan-swrast"]})
    assert extras.graphics_extras(data, PC).optional == ()


@pytest.mark.parametrize("pkgs, gpus, expected", [
    ({"nvidia_utils": _driver("nvidia")}, ("nvidia",), ["libva-nvidia-driver"]),
    ({"vulkan_nouveau": _driver("nouveau")}, ("nvidia",), []),
    ({"nvidia_utils": _driver("nvidia"),
      "x_git": {"provides": ["libva-nvidia-driver"]}}, ("nvidia",), []),
    ({"vulkan_intel": _driver("intel")}, ("intel",), ["intel-media-driver"]),
])
def test_suggestions_fit_the_gpu(pkgs, gpus, expected):
    found = extras.graphics_extras(_data(**pkgs), Hardware("x86_64", gpus, False))
    assert _names(found.suggested) == expected


# --- desktop -----------------------------------------------------------------

def _session(root: Path, stem: str, names: str | None) -> list[str]:
    rel = f"usr/share/wayland-sessions/{stem}.desktop"
    (root / rel).parent.mkdir(parents=True, exist_ok=True)
    (root / rel).write_text("[Desktop Entry]\nExec=x\n"
                            + (f"DesktopNames={names}\n" if names else ""))
    return [rel]


@pytest.fixture
def cosmic(tmp_path):
    return _data(
        cosmic_session_git={
            "provides": ["cosmic-session"], "depends": ["cosmic-comp"],
            "opt": ["cosmic-terminal: COSMIC terminal", "orca: screen reader",
                    "dconf: GTK settings", "vulkan-driver: a driver"],
            "files": _session(tmp_path, "cosmic", "COSMIC")},
        cosmic_comp_git={"provides": ["cosmic-comp"], "depends": ["cosmic-icons"]},
        cosmic_icons={}, cosmic_term_git={"provides": ["cosmic-terminal"]},
        dconf={}, gtk4={"depends": ["dconf"]}, vulkan_radeon=_driver("radeon"),
        cosmic_reader={"desc": "PDF reader"},
        weston={"files": _session(tmp_path, "weston", None)},
        unrelated={}), tmp_path


_GROUPS = {"cosmic": {"cosmic-session", "cosmic-comp", "cosmic-icons", "cosmic-reader",
                      "popsicle"}, "other": {"unrelated"}}


def test_desktop_extras_come_from_the_session_and_its_group(cosmic):
    data, root = cosmic
    found = extras.desktop_extras(data, current="COSMIC", groups=_GROUPS, root=root)
    assert found.subject == "COSMIC (cosmic-session-git)"
    assert {a.name: a.reason for a in found.optional} == {
        "cosmic-term-git": "COSMIC terminal",      # through its provides
        "cosmic-reader": "PDF reader",             # only the group knows it
        "weston": "another desktop session; not the one you are using"}
    # An uninstalled group member is not suggested; an optional dependency is.
    assert _names(found.suggested) == ["orca"]
    assert found.not_needed == ()


def test_without_the_variable_every_session_counts_as_needed(cosmic):
    data, root = cosmic
    found = extras.desktop_extras(data, current="", groups=_GROUPS, root=root)
    assert "weston" not in _names(found.optional)
    assert "Could not tell which desktop" in found.notes[0]


def test_a_single_session_needs_no_variable(tmp_path):
    data = _data(s={"files": _session(tmp_path, "s", "S")})
    found = extras.desktop_extras(data, current="", groups={}, root=tmp_path)
    assert (found.subject, found.notes) == ("S (s)", ())


def test_the_exact_desktop_wins_over_one_that_shares_a_name(tmp_path):
    data = _data(gnome_session={"files": _session(tmp_path, "gnome", "GNOME")},
                 gnome_classic={"files": _session(tmp_path, "classic", "GNOME-Classic;GNOME;")})
    found = extras.desktop_extras(data, current="GNOME", groups={}, root=tmp_path)
    assert found.subject == "GNOME (gnome-session)"
    assert _names(found.optional) == ["gnome-classic"]


def test_no_desktop(tmp_path):
    found = extras.desktop_extras(_data(a={}), current="", groups={}, root=tmp_path)
    assert found.subject == "no desktop session is installed"


# --- toolchain ----------------------------------------------------------------

LEFTOVERS = {"llvm_pgo_data": {}, "wasi_libc": {}}


def test_llvm_build_leftovers_are_not_needed_once_llvm_is_not_built():
    data = _data(clang={}, **LEFTOVERS)
    assert _names(extras.toolchain_extras(data, builds_llvm=False).not_needed) == [
        "llvm-pgo-data", "wasi-libc"]
    built = extras.toolchain_extras(data, builds_llvm=True)
    assert (built.not_needed, built.undecided) == ((), None)
    unknown = extras.toolchain_extras(data, builds_llvm=None)
    assert unknown.not_needed == () and "could not be read" in unknown.undecided


def test_wasi_libc_has_a_use_beside_its_compiler_runtime():
    data = _data(wasi_libc={}, wasi_compiler_rt={"depends": ["wasi-libc"]})
    found = extras.toolchain_extras(data, builds_llvm=False)
    assert found.not_needed == ()
    assert _names(found.optional) == ["wasi-compiler-rt"]


def test_a_leftover_something_requires_stays():
    data = _data(wasi_libc={}, app={"depends": ["wasi-libc"]})
    assert extras.toolchain_extras(data, builds_llvm=False).not_needed == ()


def test_an_optional_tool_is_never_called_unneeded():
    """pacman cannot see that someone runs lldb by hand."""
    data = _data(clang={}, lldb={}, polly={}, openmp={}, app={"depends": ["openmp"]})
    found = extras.toolchain_extras(data, builds_llvm=False)
    assert (found.not_needed, _names(found.optional)) == ((), ["lldb", "polly"])
    assert found.subject == "clang 1-1"


@pytest.fixture
def llvm_config(tmp_path, monkeypatch):
    def write(toolchain="", packages="", state=""):
        for name, text in (("toolchain", toolchain), ("packages", packages),
                           ("build_state", state)):
            (tmp_path / f"{name}.toml").write_text(text)
        monkeypatch.setattr(extras.paths, "TOOLCHAIN_PATH", tmp_path / "toolchain.toml")
        monkeypatch.setattr(extras.paths, "PACKAGES_PATH", tmp_path / "packages.toml")
        monkeypatch.setattr(extras.paths, "resolve_state_dir",
                            lambda *a, **k: (tmp_path, "test"))
        return extras.read_builds_llvm()
    return write


STAGE = 'enabled = true\ncompiler = "llvm"\n'
SOURCE = '[build]\nrepo_mode = "build_from_source"\n'


@pytest.mark.parametrize(("toolchain", "packages", "state", "builds"), [
    ("", "", "", False),
    (STAGE, "", "", False),                                    # the repos' suite
    (STAGE, SOURCE, "", True),
    (STAGE + "pgo = true\n", "", "", False),                  # retired, ignored
    (STAGE + "skip_build = true\n", "", "", False),
    ('enabled = true\ncompiler = "gcc"\n', SOURCE, "", False),
    ("", "", '[clang]\npkgbase = "llvm"\nbuild_mode = "source_built"\n', True),
    ("", "", '[clang]\npkgbase = "llvm"\nbuild_mode = "pacman"\n', False),
    ("enabled = \n", "", "", None),
])
def test_whether_llvm_is_built_here(llvm_config, toolchain, packages, state, builds):
    assert llvm_config(toolchain, packages, state) is builds


# --- kernel -------------------------------------------------------------------

def _kernel(release):
    return {"files": [f"usr/lib/modules/{release}/vmlinuz"]}


def _headers(release):
    return {"files": [f"usr/lib/modules/{release}/build/Makefile"]}


def _facts(*releases, dkms=True, sched_ext=True, wifi=True):
    return KernelFacts(frozenset(releases), dkms, sched_ext, wifi)


def test_headers_are_judged_by_the_kernel_release_not_the_name():
    data = _data(linux=_kernel("7.3"), linux_headers=_headers("7.3"),
                 linux_lts_headers=_headers("6.18"), linux_api_headers={})
    found = extras.kernel_extras(data, _facts("7.3"))
    assert _names(found.not_needed) == ["linux-lts-headers"]
    assert "6.18" in found.not_needed[0].reason
    assert found.optional == () and found.subject == "linux"


def test_headers_with_no_dkms_module_are_optional():
    """Someone may build modules by hand, so this is not "not needed"."""
    data = _data(linux=_kernel("7.3"), linux_headers=_headers("7.3"))
    found = extras.kernel_extras(data, _facts("7.3", dkms=False))
    assert (found.not_needed, _names(found.optional)) == ((), ["linux-headers"])


def test_without_a_kernel_no_headers_are_ruled_out():
    found = extras.kernel_extras(_data(linux_headers=_headers("7.3")), _facts())
    assert found.not_needed == () and "no kernel was found" in found.undecided


def test_schedulers_and_wifi_rules_follow_the_machine():
    both = _data(scx_scheds={}, wireless_regdb={})
    fits = extras.kernel_extras(both, _facts("7.3"))
    assert _names(fits.optional) == ["scx-scheds"] and fits.suggested == ()
    without = extras.kernel_extras(both, _facts("7.3", sched_ext=False, wifi=False))
    assert _names(without.optional) == ["scx-scheds", "wireless-regdb"]
    assert "does not support them" in without.optional[0].reason
    assert _names(extras.kernel_extras(_data(), _facts("7.3")).suggested) == ["wireless-regdb"]
    assert extras.kernel_extras(_data(), _facts("7.3", wifi=False)).suggested == ()


def test_kernel_facts_come_from_the_disk(tmp_path):
    assert extras.read_kernel_facts(tmp_path, "7.3") == KernelFacts(
        frozenset(), dkms=False, sched_ext=False, wifi=False)
    for d in ("usr/lib/modules/7.2/kernel", "usr/lib/modules/7.1/build",
              "usr/src/nvidia-1", "sys/kernel/sched_ext", "sys/class/net/wlan0/phy80211"):
        (tmp_path / d).mkdir(parents=True)
    (tmp_path / "usr/src/nvidia-1/dkms.conf").touch()
    assert extras.read_kernel_facts(tmp_path, "7.3") == _facts("7.2", "7.3")


# --- the command --------------------------------------------------------------

@pytest.fixture
def system(monkeypatch):
    def _set(data, removal=None):
        monkeypatch.setattr(extras, "read_packages", lambda: data)
        monkeypatch.setattr(extras, "read_hardware", lambda: PC)
        monkeypatch.setattr(extras, "read_sync_groups", dict)
        monkeypatch.setattr(extras, "read_builds_llvm", lambda: False)
        monkeypatch.setattr(extras, "read_kernel_facts", lambda: _facts("7.3"))
        monkeypatch.setattr(extras, "plan_removal",
                            lambda names: removal or Removal(tuple(names), (), 2 * 1024 ** 2))
    return _set


def test_report_gives_the_command_and_the_size(system, quiet_at_default):
    system(_data(vulkan_asahi=_driver("asahi")))
    err, _ = quiet_at_default(
        lambda: run_verb(extras_cmd.ExtrasVerb(), cli_args("extras", "graphics")))
    assert "pacman -Rs vulkan-asahi" in err
    assert "Frees 2 MiB" in err
    assert "DESKTOP" not in err


def test_a_refused_removal_prints_no_command(system, capsys):
    system(_data(vulkan_asahi=_driver("asahi")),
           Removal(("vulkan-asahi",), blocked="removing it breaks app"))
    assert run_verb(extras_cmd.ExtrasVerb(), cli_args("extras", "graphics")) == 0
    err = capsys.readouterr().err
    assert "removing it breaks app" in err
    assert "pacman -Rs" not in err


def test_json_covers_every_stack_and_matches_its_schema(system, capsys):
    system(_data(vulkan_asahi=_driver("asahi"), vulkan_swrast=_driver("lvp")))
    assert run_verb(extras_cmd.ExtrasVerb(), cli_args("extras", json=True)) == 0
    doc = json.loads(capsys.readouterr().out)
    _validate(doc, _schema("extras"))
    assert [s["stack"] for s in doc["stacks"]] == [
        "graphics", "desktop", "toolchain", "kernel"]
    assert doc["stacks"][0]["removal"]["command"][-1] == "vulkan-asahi"


def test_an_unreadable_database_is_an_error(system, capsys):
    system(PackageData({}, {}, {}))
    assert run_verb(extras_cmd.ExtrasVerb(), cli_args("extras")) == 1


def test_read_hardware(monkeypatch):
    replies = {"lspci": (0, "0b:00.0 VGA compatible controller [0300]: NVIDIA GB205 [10de:2f04]\n"),
               "systemd-detect-virt": (1, "none\n")}
    monkeypatch.setattr(extras.run, "probe", lambda cmd, **_: subprocess.CompletedProcess(
        cmd, *replies[cmd[0]], ""))
    hw = extras.read_hardware()
    assert (hw.gpus, hw.virtual) == (("nvidia",), False)
    replies.update({"lspci": (127, ""), "systemd-detect-virt": (127, "")})
    hw = extras.read_hardware()
    assert (hw.gpus, hw.virtual) == ((), None)

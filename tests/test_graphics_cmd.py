"""`sysforge graphics list | check | revert-to-stock` (4.1.0-F2)."""
import json

import pytest

from cli_args import cli_args
from sysforge import graphics_cmd
from sysforge.primitives import pacman
from sysforge.primitives.build_state import BuildState
from sysforge.primitives.graphics_stack import GraphicsPackage
from sysforge.verbs.registry import build_parser
from sysforge.verbs.runner import run_verb

_PKGS = {
    "nvidia-open-dkms": GraphicsPackage("nvidia-open-dkms", "620.85-1", ("Kernel driver",), False),
    "vulkan-icd-loader-git": GraphicsPackage(
        "vulkan-icd-loader-git", "1.4.372.r1-1", ("Vulkan loader",), False),
    "lib32-vulkan-icd-loader-git": GraphicsPackage(
        "lib32-vulkan-icd-loader-git", "1.4.372.r1-1", ("Vulkan loader (32-bit)",), True),
    "cosmic-comp-git": GraphicsPackage("cosmic-comp-git", "1.0.0.r5-1", ("compositor",), False),
    "nvidia-utils": GraphicsPackage(
        "nvidia-utils", "620.85-1", ("OpenGL/EGL driver", "Vulkan driver"), False),
}


@pytest.fixture
def state(tmp_path, monkeypatch):
    """A state dir whose build_state records *modes* ({name: build_mode})."""
    monkeypatch.setattr(pacman, "get_pacman_sync_version", lambda name: "1.0")
    monkeypatch.setattr(pacman, "get_installed_substitutes", lambda: {})

    def _seed(modes, pkgs=None):
        monkeypatch.setattr(graphics_cmd, "graphics_packages",
                            lambda: dict(_PKGS if pkgs is None else pkgs))
        bs = BuildState(tmp_path)
        for name, mode in modes.items():
            bs._data[name] = {"build_mode": mode, "pkgbase": name,
                              "pkgver": "1", "pkgrel": "1"}
        bs.save()
        return str(tmp_path)
    return _seed


def _rows(err: str) -> list[str]:
    return [line.split()[0] for line in err.splitlines()
            if line.strip() and line.split()[0] in _PKGS]


def test_list_rows_sorted_by_first_role_then_name(state, capsys):
    sd = state({"cosmic-comp-git": "source_built"})
    assert run_verb(graphics_cmd.GraphicsListVerb(),
                    cli_args("graphics", "list", state_dir=sd)) == 0
    err = capsys.readouterr().err
    header = next(line for line in err.splitlines() if "PACKAGE" in line)
    assert header.split() == ["PACKAGE", "VERSION", "BUILD", "ROLE"]
    assert _rows(err) == ["cosmic-comp-git", "nvidia-utils", "lib32-vulkan-icd-loader-git",
                          "vulkan-icd-loader-git", "nvidia-open-dkms"]
    assert "OpenGL/EGL driver, Vulkan driver" in err
    row = next(line for line in err.splitlines() if line.startswith("cosmic-comp-git"))
    assert row.split()[1:3] == ["1.0.0.r5-1", "source_built"]
    row = next(line for line in err.splitlines() if line.startswith("nvidia-utils"))
    assert row.split()[2] == "stock"


def test_list_footer_names_revert_only_when_something_is_source_built(state, capsys):
    three = {k: _PKGS[k] for k in ("cosmic-comp-git", "nvidia-utils", "nvidia-open-dkms")}
    sd = state({"cosmic-comp-git": "source_built", "nvidia-utils": "pacman"}, three)
    run_verb(graphics_cmd.GraphicsListVerb(), cli_args("graphics", "list", state_dir=sd))
    assert ("graphics: 3 package(s), 1 source-built. `sysforge graphics revert-to-stock` "
            "reverts the source-built ones.") in capsys.readouterr().err


def test_list_footer_without_source_built_omits_the_revert(state, capsys):
    three = {k: _PKGS[k] for k in ("cosmic-comp-git", "nvidia-utils", "nvidia-open-dkms")}
    sd = state({}, three)
    run_verb(graphics_cmd.GraphicsListVerb(), cli_args("graphics", "list", state_dir=sd))
    err = capsys.readouterr().err
    assert "graphics: 3 package(s), 0 source-built." in err
    assert "revert-to-stock" not in err


def test_list_source_built_filters_rows(state, capsys):
    sd = state({"cosmic-comp-git": "source_built", "vulkan-icd-loader-git": "pgo_use"})
    run_verb(graphics_cmd.GraphicsListVerb(),
             cli_args("graphics", "list", "--source-built", state_dir=sd))
    assert _rows(capsys.readouterr().err) == ["cosmic-comp-git", "vulkan-icd-loader-git"]


def test_list_json_matches_schema(state, capsys):
    from test_json_output import _schema, _validate
    sd = state({"cosmic-comp-git": "source_built", "nvidia-utils": "pacman"})
    run_verb(graphics_cmd.GraphicsListVerb(),
             cli_args("graphics", "list", "--json", state_dir=sd))
    doc = json.loads(capsys.readouterr().out)
    _validate(doc, _schema("graphics-list"))
    rows = {r["name"]: r for r in doc["packages"]}
    assert rows["cosmic-comp-git"]["build_mode"] == "source_built"
    assert rows["nvidia-utils"]["build_mode"] == "stock"
    assert rows["nvidia-open-dkms"]["build_mode"] == "stock"
    assert rows["lib32-vulkan-icd-loader-git"] == {
        "name": "lib32-vulkan-icd-loader-git", "version": "1.4.372.r1-1",
        "build_mode": "stock", "roles": ["Vulkan loader (32-bit)"], "lib32": True}


def test_bare_graphics_runs_list():
    args = build_parser().parse_args(["graphics"])
    assert args.verb_cls is graphics_cmd.GraphicsListVerb
    assert args.graphics_cmd == "list"
    assert args.source_built is False and args.json is False


def test_check_delegates_to_run_graphics_check(monkeypatch):
    from sysforge import doctor
    seen = {}

    def _fake(args, *, perf):
        seen["perf"] = perf
        seen["config"] = args.config
        return 1
    monkeypatch.setattr(doctor, "run_graphics_check", _fake)
    monkeypatch.setattr(doctor, "_load_config", lambda: {"k": "v"})
    assert run_verb(graphics_cmd.GraphicsCheckVerb(),
                    cli_args("graphics", "check", "--perf")) == 1
    assert seen == {"perf": True, "config": {"k": "v"}}


def test_revert_targets_source_built_graphics_including_lib32(state):
    sd = state({"vulkan-icd-loader-git": "source_built",
                "lib32-vulkan-icd-loader-git": "source_built",
                "nvidia-utils": "pacman", "llvm-libs": "source_built"})
    verb = graphics_cmd.GraphicsRevertVerb()
    pre = verb.pre_check(cli_args("graphics", "revert-to-stock", "--dry-run", state_dir=sd))
    assert sorted(p.target for p in pre.ctx["plans"]) == [
        "lib32-vulkan-icd-loader-git", "vulkan-icd-loader-git"]


def test_revert_dry_run_names_its_plan(state, capsys):
    sd = state({"vulkan-icd-loader-git": "source_built"})
    rc = run_verb(graphics_cmd.GraphicsRevertVerb(),
                  cli_args("graphics", "revert-to-stock", "--dry-run", state_dir=sd))
    err = capsys.readouterr().err
    assert rc == 0
    assert "[revert] vulkan-icd-loader-git:" in err
    assert "[revert] dry-run: no changes made" in err


def test_revert_with_nothing_source_built_is_a_clean_noop(state, capsys, monkeypatch):
    from sysforge.primitives import prompt
    monkeypatch.setattr(prompt, "prompt_choice",
                        lambda *a, **k: pytest.fail("prompted with nothing to revert"))
    sd = state({"nvidia-utils": "pacman"})
    rc = run_verb(graphics_cmd.GraphicsRevertVerb(),
                  cli_args("graphics", "revert-to-stock", state_dir=sd))
    assert rc == 0
    assert "[revert] no source-built graphics packages; nothing to do" in capsys.readouterr().err


def test_source_built_graphics_reads_build_mode(tmp_path):
    bs = BuildState(tmp_path)
    bs._data.update({"cosmic-comp-git": {"build_mode": "source_built"},
                     "nvidia-utils": {"build_mode": "pacman"},
                     "llvm-libs": {"build_mode": "source_built"}})
    assert graphics_cmd.source_built_graphics(bs, _PKGS) == ["cosmic-comp-git"]


def test_revert_plans_a_split_set_as_one_transaction(tmp_path, monkeypatch):
    """The pkgbase is planned before its members, so its plan carries the
    whole installed set and the members ride along (one pacman -S)."""
    monkeypatch.setattr(pacman, "get_pacman_sync_version", lambda name: "1.0")
    monkeypatch.setattr(pacman, "get_installed_substitutes", lambda: {})
    monkeypatch.setattr(pacman, "get_all_installed_packages",
                        lambda: {"wayland-git": "1", "wayland-docs-git": "1"})
    pkgs = {n: GraphicsPackage(n, "1-1", ("Wayland",), False)
            for n in ("wayland-git", "wayland-docs-git")}
    monkeypatch.setattr(graphics_cmd, "graphics_packages", lambda: pkgs)
    bs = BuildState(tmp_path)
    for n in pkgs:
        bs._data[n] = {"build_mode": "source_built", "pkgbase": "wayland-git"}
    bs.save()
    pre = graphics_cmd.GraphicsRevertVerb().pre_check(
        cli_args("graphics", "revert-to-stock", "--dry-run", state_dir=str(tmp_path)))
    first, second = pre.ctx["plans"]
    assert first.target == "wayland-git"
    assert sorted(n for n, _ in first.members) == ["wayland-docs-git", "wayland-git"]
    assert second.action == "skip"


def _egl_host(tmp_path, monkeypatch, names, depends, subs=None):
    """Installed -git builds no repo carries; each supersedes its name minus -git."""
    monkeypatch.setattr(pacman, "get_pacman_sync_version",
                        lambda name: None if name.endswith("-git") else "1.0")
    if subs is None:
        subs = {n.removesuffix("-git"): [(n, "1")] for n in names}
    monkeypatch.setattr(pacman, "get_installed_substitutes", lambda: subs)
    monkeypatch.setattr(pacman, "get_all_installed_packages", lambda: dict.fromkeys(names, "1"))
    monkeypatch.setattr(pacman, "get_all_package_fields",
                        lambda *s, **k: {n: {"%DEPENDS%": depends.get(n, [])} for n in names})
    monkeypatch.setattr(graphics_cmd, "graphics_packages", lambda: {
        n: GraphicsPackage(n, "1-1", ("EGL platform",), n.startswith("lib32-")) for n in names})
    bs = BuildState(tmp_path)
    for n in names:
        bs._data[n] = {"build_mode": "source_built", "pkgbase": n}
    bs.save()
    return graphics_cmd.GraphicsRevertVerb().pre_check(
        cli_args("graphics", "revert-to-stock", "--dry-run", state_dir=str(tmp_path)))


def test_revert_skips_a_package_a_kept_lib32_twin_pins(tmp_path, monkeypatch):
    """The host case: lib32-egl-wayland-git has no repo package and pins
    egl-wayland-git, so reverting egl-wayland-git would fail in pacman after
    earlier targets were already swapped. Planning skips it, naming the twin."""
    names = ["cosmic-comp-git", "egl-wayland-git", "lib32-egl-wayland-git"]
    subs = {"cosmic-comp": [("cosmic-comp-git", "1")], "egl-wayland": [("egl-wayland-git", "1")]}
    pre = _egl_host(tmp_path, monkeypatch, names,
                    {"lib32-egl-wayland-git": ["egl-wayland-git=1"]}, subs)
    by = {p.target: p for p in pre.ctx["plans"]}
    assert by["cosmic-comp-git"].action == "reinstall"
    assert by["egl-wayland-git"].action == "skip"
    assert "lib32-egl-wayland-git" in by["egl-wayland-git"].reason


def test_revert_orders_lib32_twins_before_their_64bit_sibling(tmp_path, monkeypatch):
    """lib32-egl-x-git pins egl-x-git: reverting egl-x-git first is refused while
    lib32-egl-x-git is still installed, so the twin goes first."""
    pre = _egl_host(tmp_path, monkeypatch, ["egl-x-git", "lib32-egl-x-git"],
                    {"lib32-egl-x-git": ["egl-x-git=1"]})
    assert [p.target for p in pre.ctx["plans"]] == ["lib32-egl-x-git", "egl-x-git"]
    assert [p.action for p in pre.ctx["plans"]] == ["reinstall", "reinstall"]


# ---------------------------------------------------------------------------
# graphics drivers (4.1.0-F3)
# ---------------------------------------------------------------------------

from sysforge.primitives import mesa_drivers  # noqa: E402


@pytest.fixture
def drivers_env(tmp_path, monkeypatch):
    """A sysforge.toml + hardware profile + build_state for `graphics drivers`."""
    toml = tmp_path / "sysforge.toml"
    monkeypatch.setattr(graphics_cmd, "SYSFORGE_TOML_PATH", toml)
    monkeypatch.setattr(mesa_drivers, "_detect_mesa_drivers_live",
                        lambda: {"gallium": ["iris", "llvmpipe", "softpipe", "zink"],
                                 "vulkan": ["intel", "swrast"]})

    def _seed(mesa=None, hw=None, mesa_build=None):
        toml.write_text(mesa or "")
        if hw:
            (tmp_path / "hardware_profile.toml").write_text(hw)
        if mesa_build is not None:
            bs = BuildState(tmp_path)
            bs._data["mesa"] = {"build_mode": "source_built", "pkgbase": "mesa",
                                "pkgver": "25.3.1", "pkgrel": "1",
                                "build_inputs": mesa_build}
            bs._data["vulkan-radeon"] = {"build_mode": "source_built", "pkgbase": "mesa",
                                         "pkgver": "25.3.1", "pkgrel": "1"}
            bs.save()
        return str(tmp_path)
    return _seed


_ON = "[mesa]\nfilter_drivers = true\n"
_HW = ('[hardware]\nmesa_gallium_drivers = ["radeonsi"]\n'
       'mesa_vulkan_drivers = ["amd"]\n')


def _drivers(sd, *extra):
    return run_verb(graphics_cmd.GraphicsDriversVerb(),
                    cli_args("graphics", "drivers", *extra, state_dir=sd))


def test_drivers_with_filtering_off_says_every_driver_is_built(drivers_env, capsys):
    assert _drivers(drivers_env()) == 0
    err = capsys.readouterr().err
    assert "filtering is off" in err and "every gallium and Vulkan driver" in err


def test_drivers_from_the_hardware_profile_mark_the_baseline(drivers_env, capsys):
    _drivers(drivers_env(_ON, _HW))
    err = capsys.readouterr().err
    gallium = next(ln for ln in err.splitlines() if "gallium:" in ln)
    assert "radeonsi, llvmpipe*, softpipe*, zink*" in gallium
    assert "the GPUs the hardware stage recorded" in gallium
    assert "software baseline, always kept" in err


def test_drivers_name_an_override_and_detection_per_axis(drivers_env, capsys):
    _drivers(drivers_env(_ON + 'vulkan = ["nouveau"]\n'))
    err = capsys.readouterr().err
    vulkan = next(ln for ln in err.splitlines() if "vulkan:" in ln)
    gallium = next(ln for ln in err.splitlines() if "gallium:" in ln)
    assert "nouveau, swrast*" in vulkan and "[mesa] vulkan override" in vulkan
    assert "iris" in gallium and "the GPUs detected now" in gallium


def test_drivers_compare_the_installed_source_built_mesa(drivers_env, capsys):
    sd = drivers_env(_ON, _HW, mesa_build=(
        "mesa_gallium=radeonsi,nouveau,llvmpipe,softpipe,zink\nmesa_vulkan=amd,swrast\n"))
    _drivers(sd)
    err = capsys.readouterr().err
    assert "installed mesa 25.3.1-1 (source-built)" in err
    assert "vulkan-radeon" not in err  # one block per pkgbase, not per member
    lines = err.split("installed mesa", 1)[1].splitlines()
    assert any("gallium:" in ln and "drops nouveau" in ln for ln in lines)
    assert any("vulkan:" in ln and "the same as the next build" in ln for ln in lines)


def test_drivers_name_an_unfiltered_installed_build(drivers_env, capsys):
    _drivers(drivers_env(_ON, _HW, mesa_build="python=3.13\n"))
    assert "built with every driver" in capsys.readouterr().err


def test_drivers_json_matches_schema(drivers_env, capsys):
    from test_json_output import _schema, _validate
    sd = drivers_env(_ON, _HW, mesa_build="mesa_gallium=radeonsi\n")
    _drivers(sd, "--json")
    doc = json.loads(capsys.readouterr().out)
    _validate(doc, _schema("graphics-drivers"))
    assert doc["filter_drivers"] is True
    assert doc["gallium"]["source"] == "hardware profile"
    assert doc["installed"] == [{"pkgbase": "mesa", "version": "25.3.1-1",
                                 "gallium": ["radeonsi"], "vulkan": None}]


def test_drivers_json_with_filtering_off(drivers_env, capsys):
    from test_json_output import _schema, _validate
    _drivers(drivers_env(), "--json")
    doc = json.loads(capsys.readouterr().out)
    _validate(doc, _schema("graphics-drivers"))
    assert doc["gallium"] is None and doc["vulkan"] is None


def test_explain_matches_the_build_resolution(tmp_path):
    """The view and the build must not disagree: same lists as
    resolve_or_detect_mesa_drivers for the same files."""
    toml = tmp_path / "s.toml"
    toml.write_text(_ON + 'gallium = ["iris"]\n')
    hw = tmp_path / "hw.toml"
    hw.write_text(_HW)
    plan = mesa_drivers.explain_mesa_drivers(toml, hw)
    got = mesa_drivers.resolve_or_detect_mesa_drivers(toml, hw)
    assert (list(plan.gallium), list(plan.vulkan)) == (got["gallium"], got["vulkan"])
    assert (plan.gallium_source, plan.vulkan_source) == ("override", "hardware profile")

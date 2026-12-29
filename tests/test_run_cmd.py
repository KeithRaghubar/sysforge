"""
test_run_cmd.py — RunVerb argument → RunOptions plumbing.

Guards the "last-mile" wiring where a CLI flag must be copied into the
``RunOptions`` the stage actually reads: a flag the parser defines and the stage
reads via ``getattr(options, ..., False)`` is silently dead when the verb never
forwards it.
"""
import pytest

from sysforge.cli import _build_parser


def _capture_options(monkeypatch):
    captured = {}

    def _fake(stage, config, options):
        captured["options"] = options

    monkeypatch.setattr(
        "sysforge.pipeline.runner.run_stage_standalone", _fake)
    return captured


def _run_toolchain(argv, monkeypatch):
    captured = _capture_options(monkeypatch)
    args = _build_parser().parse_args(["run", "toolchain", *argv])
    args.verb_cls().execute(args, pre=None)
    return captured["options"]


# --- euid == 0 guard on the standalone build verbs (1.2.0-B11, 2.1.0-B4) -----
#
# The standalone build verbs (packages/kernel/toolchain) are always run as the
# regular user and must fail fast in pre_check when re-entered as root. The
# full-pipeline verb is deliberately exempt: it spans the root-run bootstrap
# phase on the live ISO, so the runner enforces the no-root rule per stage
# (see test_pipeline_runner.py::test_makepkg_bearing_stage_refuses_root).

def _pre_check_as(euid, verb_argv, monkeypatch):
    import sysforge.run_cmd as run_cmd
    monkeypatch.setattr(run_cmd.os, "geteuid", lambda: euid)
    args = _build_parser().parse_args(["run", *verb_argv])
    return args.verb_cls().pre_check(args)


def test_standalone_build_verbs_block_as_root(monkeypatch):
    for verb in (["packages"], ["kernel"], ["toolchain"]):
        pre = _pre_check_as(0, verb, monkeypatch)
        assert pre.blocker is not None, f"run {verb[0]} must block as root"
        assert "root" in pre.blocker
        assert "sudo -u" in pre.blocker


def test_pipeline_and_bootstrap_verbs_proceed_as_root(monkeypatch):
    # pipeline must NOT block at the verb level — the runner guards per stage so
    # the root-run bootstrap phase (ISO) is allowed through.
    for verb in (["pipeline"], ["hardware"], ["reconfigure"]):
        pre = _pre_check_as(0, verb, monkeypatch)
        assert pre.blocker is None, f"run {verb[0]} must not block as root"


def test_run_verbs_proceed_as_normal_user(monkeypatch):
    for verb in (["pipeline"], ["packages"], ["kernel"], ["toolchain"]):
        pre = _pre_check_as(1000, verb, monkeypatch)
        assert pre.blocker is None


# --- Hardware/reconfigure unified logging (2.1.0-F4) -----

def test_run_hardware_enables_unified_log(monkeypatch):
    captured = _capture_options(monkeypatch)
    args = _build_parser().parse_args(["run", "hardware"])
    args.verb_cls().execute(args, pre=None)
    assert captured["options"].no_unified_log is False


def test_run_reconfigure_enables_unified_log(monkeypatch):
    captured = _capture_options(monkeypatch)
    args = _build_parser().parse_args(["run", "reconfigure"])
    args.verb_cls().execute(args, pre=None)
    assert captured["options"].no_unified_log is False


def test_cache_report_help_does_not_say_pipeline_on_every_run_verb():
    """3.5.0-B34: --cache-report is shared by every `run` subcommand; its help
    must describe the run it is on, not the bootstrap pipeline."""
    parser = _build_parser()
    run = next(a for a in parser._subparsers._group_actions[0].choices["run"]._actions
               if hasattr(a, "choices") and a.choices and "toolchain" in a.choices)
    for verb in ("pipeline", "toolchain", "packages", "kernel"):
        action = next(a for a in run.choices[verb]._actions if a.dest == "cache_report")
        assert "pipeline" not in action.help, verb


# --- 3.5.0-B35: help text outside the bootstrap says what it means -----------

def _help_strings(parser, path="sysforge"):
    import argparse
    for a in parser._actions:
        if isinstance(a, argparse._SubParsersAction):
            for ca in a._choices_actions:
                yield f"{path} {ca.dest}", ca.help or ""
            for name, sub in a.choices.items():
                yield from _help_strings(sub, f"{path} {name}")
        elif a.help:
            yield f"{path} {'/'.join(a.option_strings) or a.dest}", str(a.help)


def test_help_says_pipeline_only_for_the_bootstrap_command():
    """'pipeline' names `run pipeline`; elsewhere it was shorthand for 'a build
    stage' or 'what the last run toolchain recorded', which a steady-state
    user cannot decode."""
    import re
    offenders = []
    for where, text in _help_strings(_build_parser()):
        if where.startswith("sysforge run pipeline"):
            continue  # the bootstrap command describes itself
        text = text.replace("(pipeline, hardware, reconfigure)", "")
        if re.search(r"\bpipeline\b", text, re.IGNORECASE):
            offenders.append(f"{where}: {text}")
    assert offenders == []


def test_top_level_description_is_the_package_description():
    import tomllib
    from pathlib import Path
    project = tomllib.loads(
        (Path(__file__).parent.parent / "pyproject.toml").read_text())["project"]
    assert _build_parser().description == project["description"]


# 3.5.0-B129: `run kernel --keep-hotplug-drivers` was parsed and then dropped,
# because the verb never copied it into RunOptions (which had no such field).

def test_every_run_stage_flag_reaches_the_stage():
    """Each `run <stage>` flag is read by that verb (into RunOptions, or by
    load_config_with_overrides), so none is parsed and silently ignored."""
    import ast
    import re
    from pathlib import Path

    from sysforge.primitives.config import BUILD_RUN_FLAGS
    from sysforge.verbs.registry import build_parser
    src = (Path(__file__).resolve().parent.parent / "sysforge/run_cmd.py").read_text()
    classes = {n.name: ast.get_source_segment(src, n) for n in ast.parse(src).body
               if isinstance(n, ast.ClassDef)}
    root = build_parser()
    global_dests = {a.dest for a in root._actions} | {"command", "run_stage", "verb_cls"}
    stages = {"pipeline": "RunPipelineVerb", "hardware": "RunHardwareVerb",
              "reconfigure": "RunReconfigureVerb", "toolchain": "RunToolchainVerb",
              "packages": "RunPackagesVerb", "kernel": "RunKernelVerb"}
    dropped = {}
    for stage, cls in stages.items():
        body = classes[cls]
        execute = body[body.index("def execute"):]
        read = set(re.findall(r"args\.(\w+)", execute)) | \
            set(re.findall(r'getattr\(args, "(\w+)"', execute))
        if "load_config_with_overrides(args)" in execute:
            read |= {"packages", "profile_conf"}
        if "resolve_build_run_flags(args" in execute:
            read |= set(BUILD_RUN_FLAGS)
        lost = set(vars(root.parse_args(["run", stage]))) - global_dests - read
        if lost:
            dropped[stage] = sorted(lost)
    assert not dropped, f"flags parsed but never passed on: {dropped}"


def test_keep_hotplug_drivers_reaches_the_kernel_stage(monkeypatch):
    from sysforge import run_cmd
    from sysforge.pipeline import runner
    from sysforge.verbs.registry import build_parser
    seen = {}
    monkeypatch.setattr(run_cmd, "load_config", lambda: {})
    monkeypatch.setattr(runner, "run_stage_standalone",
                        lambda stage, config, options: seen.setdefault("o", options))
    for argv, want in ((["--keep-hotplug-drivers"], True),
                       (["--no-keep-hotplug-drivers"], False), ([], None)):
        seen.clear()
        args = build_parser().parse_args(["run", "kernel", *argv])
        run_cmd.RunKernelVerb().execute(args, None)
        assert seen["o"].keep_hotplug_drivers is want


# --- 4.0.1-F2: per-run flags for config settings -----------------------------

@pytest.mark.parametrize("argv, want", [([], None), (["--bench"], True), (["--no-bench"], False)])
def test_run_toolchain_forwards_bench(monkeypatch, argv, want):
    assert _run_toolchain(argv, monkeypatch).bench_after_build is want


@pytest.mark.parametrize("flag", ["--bolt", "--no-bolt", "--docs", "--bolt-only", "--install-only",
                                  "--rebuild-profdata", "--reuse-built"])
def test_run_toolchain_has_no_flag_of_the_removed_pgo_build(flag, capsys):
    """4.0.1-F8"""
    with pytest.raises(SystemExit):
        _build_parser().parse_args(["run", "toolchain", flag])
    assert "unrecognized arguments" in capsys.readouterr().err


def test_build_and_update_parse_sandbox_and_snapshot():
    for verb in ("build", "update"):
        extra = ["foo"] if verb == "build" else []
        args = _build_parser().parse_args([verb, "--no-sandbox", "--snapshot", *extra])
        assert (args.sandbox, args.pre_build_snapshot) == (False, True)
        args = _build_parser().parse_args([verb, *extra])
        assert (args.sandbox, args.pre_build_snapshot) == (None, None)


def test_global_inhibit_sleep_pair_parses_and_hoists():
    from sysforge.cli import _hoist_global_flags
    argv = _hoist_global_flags(["build", "foo", "--inhibit-sleep"])
    assert _build_parser().parse_args(argv).inhibit_sleep is True
    argv = _hoist_global_flags(["build", "foo", "--no-inhibit-sleep"])
    assert _build_parser().parse_args(argv).inhibit_sleep is False


# 4.0.1-B8: the `run` verbs follow packages.toml [build] like build and update.

_RUN_BUILD_VERBS = {"pipeline": "run_pipeline", "packages": "run_stage_standalone",
                    "toolchain": "run_stage_standalone", "kernel": "run_stage_standalone"}


def _run_options(monkeypatch, tmp_path, stage, argv, build_toml):
    from sysforge import run_cmd
    from sysforge.pipeline import runner
    from sysforge.verbs.registry import build_parser
    pk = tmp_path / "packages.toml"
    pk.write_text(build_toml)
    cfg = {"packages_file": str(pk)}
    monkeypatch.setattr(run_cmd, "load_config", lambda: cfg)
    monkeypatch.setattr(run_cmd, "load_config_with_overrides", lambda args: cfg)
    seen = {}
    if _RUN_BUILD_VERBS[stage] == "run_pipeline":
        monkeypatch.setattr(runner, "run_pipeline",
                            lambda config, options: seen.setdefault("o", options))
    else:
        monkeypatch.setattr(runner, "run_stage_standalone",
                            lambda st, config, options: seen.setdefault("o", options))
    args = build_parser().parse_args(["run", stage, *argv])
    args.verb_cls().execute(args, None)
    return seen["o"]


@pytest.mark.parametrize("stage", sorted(_RUN_BUILD_VERBS))
def test_run_verbs_pick_up_a_configured_true(monkeypatch, tmp_path, stage):
    o = _run_options(monkeypatch, tmp_path, stage, [],
                     "[build]\npersist_log = true\ncache_report = true\nabi_check = true\n")
    assert (o.persist_log, o.cache_report, o.abi_check) == (True, True, True)


@pytest.mark.parametrize("stage", sorted(_RUN_BUILD_VERBS))
def test_run_verbs_no_form_overrides_the_config(monkeypatch, tmp_path, stage):
    o = _run_options(monkeypatch, tmp_path, stage,
                     ["--no-persist-log", "--no-cache-report", "--no-abi-check"],
                     "[build]\npersist_log = true\ncache_report = true\nabi_check = true\n")
    assert (o.persist_log, o.cache_report, o.abi_check) == (False, False, False)


@pytest.mark.parametrize("stage", sorted(_RUN_BUILD_VERBS))
def test_run_verbs_default_off_without_the_keys(monkeypatch, tmp_path, stage):
    o = _run_options(monkeypatch, tmp_path, stage, ["--cache-report"], "")
    assert (o.persist_log, o.cache_report, o.abi_check) == (False, True, False)

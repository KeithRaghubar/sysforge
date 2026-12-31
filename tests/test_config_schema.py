# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""
Live-config checking and repair (3.5.0-F18): `config check`, `config clean`,
`config reset` and the `doctor system --config` axis, over
primitives/config_schema.py.
"""
import shutil
import tomllib
from pathlib import Path

import pytest

from sysforge import config_cmd
from sysforge.primitives import config_schema as cs
from sysforge.verbs.registry import build_parser

REPO = Path(__file__).resolve().parent.parent
SHIPPED = REPO / "etc/sysforge"


def _kinds(name, text):
    return [(i.kind, i.where) for i in cs.inspect_text(name, text)]


# --- the schema against the shipped files -----------------------------------

@pytest.mark.parametrize("d", [SHIPPED, REPO / "tests/data/etc/sysforge"])
def test_shipped_and_fixture_configs_are_clean(d):
    assert cs.inspect(d) == []


@pytest.mark.parametrize("name", ["kernel.toml", "toolchain.toml"])
def test_every_documented_top_level_key_is_known(name):
    """A key the shipped file documents (even commented out) is a real setting;
    toolchain.toml's reuse_unchanged was missing from the list until F18."""
    documented = cs._documented(cs.shipped_text(name))[""]
    assert documented <= cs.KNOWN_TOP_KEYS[name]


def test_retired_replacements_are_current_names():
    for r in cs.RETIRED_KEYS:
        if r.replacement:       # None: retired with nothing in its place
            assert r.replacement in (SHIPPED / r.file).read_text()
    for v in cs.RETIRED_VALUES:
        assert v.new in (SHIPPED / v.file).read_text()


def test_defaults_ship_in_the_wheel():
    pyproject = tomllib.loads((REPO / "pyproject.toml").read_text())
    include = pyproject["tool"]["hatch"]["build"]["targets"]["wheel"]["force-include"]
    assert include["etc/sysforge"] == "sysforge/_data/config-defaults"


# --- inspection ---------------------------------------------------------------

def test_retired_key_and_value_are_reported():
    assert ("retired_key", "[git] pull_timeout") in _kinds(
        "sysforge.toml", "[git]\npull_timeout = 45\n")
    assert ("retired_value", "[build] repo_mode") in _kinds(
        "packages.toml", '[build]\nrepo_mode = "profiled"\n')
    assert ("retired_value", "[profiles.mine] build_mode") in _kinds(
        "profiles.toml", '[profiles.mine]\nbuild_mode = "patched_pkgbuild"\n')
    assert ("retired_key", "[package] pkgbuild_patch") in _kinds(
        "packages.toml", '[[package]]\nname = "x"\npkgbuild_patch = true\n')


def test_unknown_keys_in_fixed_sections_but_not_in_open_ones():
    assert _kinds("sysforge.toml", '[ui]\ncolr = "never"\n') == [("unknown_key", "[ui] colr")]
    assert _kinds("sysforge.toml", "[nosuch]\nx = 1\n") == [("unknown_section", "[nosuch]")]
    assert _kinds("toolchain.toml", "enabld = true\n") == [("unknown_key", "enabld")]
    # User-named: a profile's flag variables, a rule, a package entry.
    assert _kinds("profiles.toml", '[profiles.mine]\nMY_VAR = "1"\n') == []
    assert _kinds("packages.toml", '[[package]]\nname = "x"\nanything = 1\n') == []


def test_a_commented_example_counts_as_known():
    assert _kinds("kernel.toml", "review_config = true\n") == []


def test_unparsable_file_is_one_parse_error():
    [(kind, _)] = _kinds("sysforge.toml", "[ui\n")
    assert kind == "parse_error"


# --- clean --------------------------------------------------------------------

def test_clean_renames_a_retired_key_and_keeps_comments():
    text = "[git]\n# my note\npull_timeout = 45  # trailing\n"
    new, fixed = cs.clean_text("sysforge.toml", text, unknown=False)
    assert new == "[git]\n# my note\nfetch_timeout = 45  # trailing\n"
    assert fixed[0][1] == "renamed to fetch_timeout"


def test_clean_drops_a_retired_key_whose_replacement_is_set():
    text = "[git]\nfetch_timeout = 30\npull_timeout = 45\n"
    new, fixed = cs.clean_text("sysforge.toml", text, unknown=False)
    assert new == "[git]\nfetch_timeout = 30\n"
    assert "already set" in fixed[0][1]


def test_clean_renames_within_each_array_table_entry():
    text = ('[[package]]\nname = "a"\npkgbuild_patch = true\n'
            '[[package]]\nname = "b"\nenable_build_from_source = false\npkgbuild_patch = true\n')
    new, _ = cs.clean_text("packages.toml", text, unknown=False)
    assert tomllib.loads(new)["package"] == [
        {"name": "a", "enable_build_from_source": True},
        {"name": "b", "enable_build_from_source": False}]


def test_clean_rewrites_a_retired_value():
    new, _ = cs.clean_text("profiles.toml",
                           '[profiles.mine]\nbuild_mode = "patched_pkgbuild"  # x\n',
                           unknown=False)
    assert new == '[profiles.mine]\nbuild_mode = "source_built"  # x\n'


def test_clean_leaves_unknown_keys_unless_asked():
    text = '[ui]\ncolr = [\n  "a",\n  "b",\n]\ncolor = "auto"\n[nosuch]\nx = 1\n'
    assert cs.clean_text("sysforge.toml", text, unknown=False) == (text, [])
    new, fixed = cs.clean_text("sysforge.toml", text, unknown=True)
    assert new == '[ui]\ncolor = "auto"\n'   # the whole multi-line array, and [nosuch]
    assert len(fixed) == 2


def test_clean_refuses_an_unparsable_file():
    with pytest.raises(cs.ConfigEditError):
        cs.clean_text("sysforge.toml", "[ui\n", unknown=True)


# --- reset --------------------------------------------------------------------

def test_reset_key_to_an_active_shipped_value():
    shipped = tomllib.loads(cs.shipped_text("sysforge.toml"))["git"]["fetch_timeout"]
    new, changes = cs.reset_keys_text("sysforge.toml", "[git]\nfetch_timeout = 999\n",
                                      ["git.fetch_timeout"])
    assert tomllib.loads(new)["git"]["fetch_timeout"] == shipped
    assert changes == ["git.fetch_timeout: set to the shipped value"]


def test_reset_key_the_default_leaves_unset_removes_it():
    new, changes = cs.reset_keys_text("sysforge.toml", "[build]\njobs = 3\n", ["build.jobs"])
    assert "jobs" not in tomllib.loads(new)["build"]
    assert "removed" in changes[0]


def test_reset_adds_a_missing_shipped_key_to_its_section():
    new, _ = cs.reset_keys_text("sysforge.toml", "[git]\n", ["git.fetch_timeout"])
    assert "fetch_timeout" in tomllib.loads(new)["git"]


def test_reset_refuses_array_table_keys():
    with pytest.raises(cs.ConfigEditError):
        cs.reset_keys_text("packages.toml", '[[package]]\nname = "x"\n', ["package.name"])


# --- the verbs ----------------------------------------------------------------

def _live(tmp_path):
    for name in cs.CONFIG_FILES:
        shutil.copy(SHIPPED / name, tmp_path / name)
    return tmp_path


def _args(*argv):
    return build_parser().parse_args(["config", *argv])


def test_check_exits_1_on_findings_and_0_when_clean(tmp_path):
    d = _live(tmp_path)
    assert config_cmd.cmd_config_check(_args("check", "--config-dir", str(d))) == 0
    (d / "sysforge.toml").write_text((d / "sysforge.toml").read_text()
                                     .replace("[git]", "[git]\npull_timeout = 1", 1))
    assert config_cmd.cmd_config_check(_args("check", "--config-dir", str(d))) == 1


def test_clean_renames_mirror_age_without_showing_a_password(tmp_path, capsys):
    """4.2.0-F17: bootstrap.toml is an install answer file that can hold
    passwords, right above [mirror]; its unknown keys are left alone."""
    f = tmp_path / "bootstrap.toml"
    f.write_text('[system]\nroot_password = "hunter2"\nodd = 1\n[mirror]\nage = 6\n')
    f.chmod(0o600)
    argv = ["clean", "--unknown", "--yes", "--config-dir", str(tmp_path)]
    assert config_cmd.cmd_config_check(_args("check", "--config-dir", str(tmp_path))) == 1
    assert config_cmd.cmd_config_clean(_args(*argv)) == 0
    assert tomllib.loads(f.read_text()) == {
        "system": {"root_password": "hunter2", "odd": 1}, "mirror": {"latest": 6}}
    assert f.stat().st_mode & 0o777 == 0o600
    out = capsys.readouterr()
    assert "[mirror] age" in out.out + out.err
    assert "hunter2" not in out.out + out.err


def test_an_unreadable_or_broken_install_file_is_skipped(tmp_path, monkeypatch):
    (tmp_path / "bootstrap.toml").write_text("[mirror\n")
    assert cs.inspect(tmp_path) == []
    assert config_cmd.cmd_config_clean(_args("clean", "--config-dir", str(tmp_path))) == 0

    def refuse(self, *a, **k):
        raise PermissionError(13, "Permission denied")
    monkeypatch.setattr(Path, "read_text", refuse)
    assert list(cs.live_texts(tmp_path)) == []


def test_clean_without_a_terminal_needs_yes(tmp_path, monkeypatch):
    d = _live(tmp_path)
    path = d / "sysforge.toml"
    path.write_text(path.read_text().replace("[ui]", "[ui]\ncolr = 1", 1))
    before = path.read_text()
    monkeypatch.setattr(config_cmd.prompt, "is_interactive", lambda: False)
    argv = ["clean", "--unknown", "--config-dir", str(d)]
    assert config_cmd.cmd_config_clean(_args(*argv)) == 2
    assert config_cmd.cmd_config_clean(_args(*argv, "--dry-run")) == 0
    assert path.read_text() == before
    assert config_cmd.cmd_config_clean(_args(*argv, "--yes")) == 0
    assert "colr" not in path.read_text()


def test_reset_whole_file_keeps_a_backup(tmp_path):
    d = _live(tmp_path)
    path = d / "kernel.toml"
    path.write_text(path.read_text() + "\n# mine\n")
    assert config_cmd.cmd_config_reset(_args("reset", "kernel.toml", "--config-dir", str(d),
                                              "--yes")) == 0
    assert path.read_text() == (SHIPPED / "kernel.toml").read_text()
    [backup] = d.glob("kernel.toml.bak-*")
    assert backup.read_text().endswith("# mine\n")


def test_doctor_config_axis_reports_retired_settings(tmp_path, monkeypatch):
    from sysforge import doctor
    d = _live(tmp_path)
    (d / "packages.toml").write_text('[build]\nrepo_mode = "profiled"\n')
    monkeypatch.setattr("sysforge.primitives.paths.CONFIG_DIR", d)
    result = doctor._collect_config_findings()
    [finding] = result.findings
    assert finding.severity == "warn" and finding.remediation == "sysforge config clean"


# --- 4.0.1-F8: the removed PGO toolchain build's settings ----------------------

_OLD_TOOLCHAIN = """\
enabled = true
# mine
pgo = true
reuse_unchanged = true

[bolt]
enabled = true
libllvm = true

[packages]
pgo = ["llvm"]
training_corpus = ["llvm", "mesa"]
"""


def test_the_removed_builds_settings_are_retired_not_unknown():
    kinds = set(_kinds("toolchain.toml", _OLD_TOOLCHAIN))
    assert kinds == {("retired_key", "pgo"), ("retired_key", "reuse_unchanged"),
                     ("retired_section", "[bolt]"),
                     ("retired_key", "[packages] pgo"),
                     ("retired_key", "[packages] training_corpus")}
    assert cs.retired_keys_in("toolchain.toml", tomllib.loads(_OLD_TOOLCHAIN)) == (
        "pgo", "reuse_unchanged", "[bolt]", "[packages] pgo", "[packages] training_corpus")


def test_clean_drops_the_removed_builds_settings_and_nothing_else():
    new, fixed = cs.clean_text("toolchain.toml", _OLD_TOOLCHAIN, unknown=False)
    assert tomllib.loads(new) == {"enabled": True, "packages": {
        "suite": ["llvm", "spirv-llvm-translator"]}}
    assert len(fixed) == 5 and _kinds("toolchain.toml", new) == []


_OLD_64 = ["llvm", "llvm-libs", "clang", "lld", "polly", "compiler-rt", "openmp"]


@pytest.mark.parametrize("old, suite", [
    ('pgo = ["llvm"]\nnon_pgo = []', ["llvm"]),
    ('non_pgo = ["clang", "spirv-llvm-translator"]\npgo = [\n  "llvm",  # mine\n  "clang",\n]',
     ["llvm", "clang", "spirv-llvm-translator"]),
    ('pgo = ["llvm"]', ["llvm", "spirv-llvm-translator"]),
    ('non_pgo = []', _OLD_64),
    ('suite = ["lld"]\npgo = ["llvm"]', ["lld"]),
])
def test_clean_merges_the_old_package_lists_into_suite(old, suite):
    """4.3.0-F1: one the file leaves out had a default, which the result keeps."""
    text = f"[packages]\n# above\n{old}\n# below\nlib32 = []\n"
    new, _ = cs.clean_text("toolchain.toml", text, unknown=False)
    assert tomllib.loads(new) == {"packages": {"suite": suite, "lib32": []}}
    assert "# above\n" in new and "# below\n" in new
    assert cs.clean_text("toolchain.toml", new, unknown=False) == (new, [])


def test_clean_refuses_an_old_package_list_that_is_no_list():
    with pytest.raises(cs.ConfigEditError, match="not a list of names"):
        cs.clean_text("toolchain.toml", '[packages]\npgo = "llvm"\n', unknown=False)


_RULE = "# " + "-" * 75


def test_clean_takes_the_shipped_descriptions_along():
    """4.3.0-F2: a file must not go on explaining settings that are gone."""
    text = f"""\
# compiler — which one
compiler = "llvm"

# pgo — LLVM only: enable the bootstrap
#   (more about it)
pgo = true

# pgo_staging1 — pass-1 staging
#pgo_staging1 = "/x"

# my own note about reuse
reuse_unchanged = true

{_RULE}
# BOLT optimization
#
[bolt]
# enabled — opt-in
enabled = false

# libllvm — also libLLVM.so
#libllvm = false
{_RULE}

{_RULE}
# Package lists
#
[packages]
#pgo     = ["llvm"]
#lib32   = []
"""
    new, _ = cs.clean_text("toolchain.toml", text, unknown=False)
    assert new == f"""\
# compiler — which one
compiler = "llvm"

# my own note about reuse

{_RULE}
# Package lists
#
[packages]
#lib32   = []
"""


def test_clean_leaves_a_file_with_only_old_comments_alone():
    text = '# pgo — LLVM only\n#pgo = false\n'
    assert cs.clean_text("toolchain.toml", text, unknown=False) == (text, [])


def test_clean_keeps_the_next_tables_comments():
    """No closing rule: what follows the table's last key is not its own."""
    text = "[bolt]\nenabled = true\n\n# about packages\n[packages]\nlib32 = []\n"
    new, _ = cs.clean_text("toolchain.toml", text, unknown=False)
    assert new.lstrip() == "# about packages\n[packages]\nlib32 = []\n"


def test_clean_turns_the_removed_build_mode_into_source_built():
    new, _ = cs.clean_text("profiles.toml",
                           '[profiles.llvm]\nbuild_mode = "pgo_llvm_toolchain"\n', unknown=False)
    assert tomllib.loads(new)["profiles"]["llvm"]["build_mode"] == "source_built"


def test_every_kind_of_finding_has_a_hint(tmp_path):
    """`config check` and doctor name the command for a retired table too."""
    from sysforge import config_cmd
    for name, text in (("toolchain.toml", _OLD_TOOLCHAIN), ("sysforge.toml", "[ui\n"),
                       ("profiles.toml", '[nope]\nx = 1\n')):
        for issue in cs.inspect_text(name, text):
            assert config_cmd._HINTS[issue.kind]

"""
test_reconfigure.py — unit tests for sysforge.pipeline.stages.reconfigure

Covers _set_repo_mode, _step_build_mode, _step_preview, _parse_step_selection,
and the new build_mode step registration. No real filesystem I/O beyond tmp_path.
"""
import os
import tomllib
from pathlib import Path
from unittest.mock import patch

import pytest

from sysforge.pipeline.stages.base import RunOptions
from sysforge.pipeline.stages.reconfigure import (
    _EDITOR_NEEDING_STEPS,
    _EDITOR_SUGGESTIONS,
    _KNOWN_EDITORS,
    _STEP_FNS,
    _STEP_KEYS,
    _adopt_editor,
    _choose_install_package,
    _confirm_unknown_editor,
    _edit_needs_sudo,
    _editor_usable,
    _format_editor_chain,
    _gate_editor_for_pipeline,
    _offer_persist_editor,
    _open_in_editor,
    _packages_providing,
    _parse_step_selection,
    _parse_target_selection,
    _require_usable_editor,
    _run_selected_steps,
    _select_new_editor,
    _set_repo_mode,
    _step_build_mode,
    _step_desktop,
    _step_editor,
    _step_preview,
    _try_install_editor,
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _files_db_present():
    """Default the pacman files db to "present" so editor-picker tests never
    trigger a real `sudo pacman -Fy`. Tests that exercise the auto-sync path
    override this with their own patch."""
    with patch(
        "sysforge.pipeline.stages.reconfigure.files_db_present",
        return_value=True,
    ):
        yield


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def make_options(**kwargs):
    defaults = dict(resume=False, start_from=None, retry_failed=False,
                    dry_run=False, state_dir=None)
    defaults.update(kwargs)
    return RunOptions(**defaults)


def make_packages_toml(tmp_path, content: str) -> Path:
    p = tmp_path / "packages.toml"
    p.write_text(content)
    return p


_BASIC_TOML = """\
[build]
pkgbuild_src_dir = "~/src"

[[package]]
name = "htop"
source = "repo"

[[package]]
name = "mesa-git"
source = "aur"
enable_build_from_source = true
"""

_REPO_MODE_PROFILED_TOML = """\
[build]
pkgbuild_src_dir = "~/src"
repo_mode = "build_from_source"

[[package]]
name = "htop"
source = "repo"

[[package]]
name = "neovim"
source = "repo"
"""

_NO_BUILD_SECTION_TOML = """\
[[package]]
name = "htop"
source = "repo"
"""


# ---------------------------------------------------------------------------
# _STEP_KEYS / _STEP_FNS registration
# ---------------------------------------------------------------------------

def test_build_mode_in_step_keys():
    assert "build_mode" in _STEP_KEYS


def test_build_mode_in_step_fns():
    assert "build_mode" in _STEP_FNS


def test_build_mode_step_order():
    """build_mode must appear after config and before makepkg."""
    keys = list(_STEP_KEYS)
    assert keys.index("build_mode") == keys.index("config") + 1
    assert keys.index("build_mode") < keys.index("makepkg")


def test_desktop_registered():
    assert "desktop" in _STEP_KEYS
    assert "desktop" in _STEP_FNS


def test_desktop_step_order():
    """desktop sits right after build_mode."""
    keys = list(_STEP_KEYS)
    assert keys.index("desktop") == keys.index("build_mode") + 1


def test_step_desktop_writes_selected_group(tmp_path):
    pkg_path = make_packages_toml(tmp_path, _BASIC_TOML)
    config = {"paths": {"packages": str(pkg_path)}}
    with patch(
        "sysforge.pipeline.stages.reconfigure.resolve_packages_path",
        return_value=pkg_path,
    ), patch(
        "sysforge.pipeline.stages.reconfigure.select_desktop",
        return_value="gnome",
    ):
        _step_desktop(config, None, make_options(), "vi")
    data = tomllib.loads(pkg_path.read_text())
    assert "gnome" in data.get("group", {})
    # Pre-existing entries survive.
    assert any(e["name"] == "htop" for e in data.get("package", []))


def test_step_desktop_no_selection_is_noop(tmp_path):
    pkg_path = make_packages_toml(tmp_path, _BASIC_TOML)
    before = pkg_path.read_text()
    with patch(
        "sysforge.pipeline.stages.reconfigure.resolve_packages_path",
        return_value=pkg_path,
    ), patch(
        "sysforge.pipeline.stages.reconfigure.select_desktop",
        return_value=None,
    ):
        _step_desktop({}, None, make_options(), "vi")
    assert pkg_path.read_text() == before


def test_step_desktop_skips_prompt_when_already_configured(tmp_path):
    """Configure stage already wrote [group.gnome]; reconfigure must not re-prompt."""
    pkg_path = make_packages_toml(tmp_path, _BASIC_TOML + '\n[group.gnome]\npackages = ["gdm"]\n')
    config = {"paths": {"packages": str(pkg_path)}}
    with patch(
        "sysforge.pipeline.stages.reconfigure.resolve_packages_path",
        return_value=pkg_path,
    ), patch(
        "sysforge.pipeline.stages.reconfigure.select_desktop",
    ) as mock_select:
        _step_desktop(config, None, make_options(), "vi")
    mock_select.assert_not_called()


def test_step_desktop_dry_run_does_not_write(tmp_path):
    pkg_path = make_packages_toml(tmp_path, _BASIC_TOML)
    before = pkg_path.read_text()
    with patch(
        "sysforge.pipeline.stages.reconfigure.resolve_packages_path",
        return_value=pkg_path,
    ), patch(
        "sysforge.pipeline.stages.reconfigure.select_desktop",
        return_value="kde",
    ):
        _step_desktop({}, None, make_options(dry_run=True), "vi")
    assert pkg_path.read_text() == before


# ---------------------------------------------------------------------------
# _parse_step_selection — build_mode name
# ---------------------------------------------------------------------------

def test_parse_step_selection_build_mode_by_name():
    selected, invalid = _parse_step_selection("build_mode")
    assert selected == ["build_mode"]
    assert invalid == []


def test_parse_step_selection_build_mode_by_number():
    # build_mode is the 3rd step (index 2, number 3)
    selected, invalid = _parse_step_selection("3")
    assert selected == ["build_mode"]
    assert invalid == []


def test_parse_step_selection_invalid_input_reports_invalid():
    """Single-letter jibberish must NOT silently fall back to 'all' — it must
    surface in the invalid list so the caller can re-prompt."""
    selected, invalid = _parse_step_selection("e")
    assert selected == []
    assert invalid == ["e"]


def test_parse_step_selection_jibberish_reports_invalid():
    selected, invalid = _parse_step_selection("xyz qqq")
    assert selected == []
    assert invalid == ["xyz", "qqq"]


def test_parse_step_selection_partial_invalid():
    """Mixing valid + invalid tokens reports the invalid ones but still
    returns the valid selection — the caller warns and proceeds."""
    selected, invalid = _parse_step_selection("editor xyz 99")
    assert selected == ["editor"]
    assert invalid == ["xyz", "99"]


def test_parse_step_selection_empty_returns_all():
    selected, invalid = _parse_step_selection("")
    assert selected == list(_STEP_KEYS)
    assert invalid == []


def test_parse_step_selection_cancel():
    selected, invalid = _parse_step_selection("0")
    assert selected == []
    assert invalid == []
    selected, invalid = _parse_step_selection("cancel")
    assert selected == []
    assert invalid == []


def test_parse_step_selection_out_of_range_number():
    selected, invalid = _parse_step_selection("99")
    assert selected == []
    assert invalid == ["99"]


def test_parse_step_selection_invalid_range():
    selected, invalid = _parse_step_selection("5-2")
    assert selected == []
    assert invalid == ["5-2"]


# ---------------------------------------------------------------------------
# _set_repo_mode
# ---------------------------------------------------------------------------

def test_set_repo_mode_replaces_existing(tmp_path):
    p = make_packages_toml(tmp_path, '[build]\nrepo_mode = "pacman"\n')
    _set_repo_mode(p, "build_from_source")
    assert 'repo_mode = "build_from_source"' in p.read_text()


def test_set_repo_mode_inserts_after_build_header(tmp_path):
    p = make_packages_toml(tmp_path, '[build]\npkgbuild_src_dir = "~/src"\n')
    _set_repo_mode(p, "build_from_source")
    text = p.read_text()
    assert 'repo_mode = "build_from_source"' in text
    # Should appear after [build]
    assert text.index("[build]") < text.index('repo_mode = "build_from_source"')


def test_set_repo_mode_no_build_section_appends(tmp_path):
    p = make_packages_toml(tmp_path, '[[package]]\nname = "htop"\nsource = "repo"\n')
    _set_repo_mode(p, "build_from_source")
    text = p.read_text()
    assert "[build]" in text
    assert 'repo_mode = "build_from_source"' in text


def test_set_repo_mode_roundtrip_valid_toml(tmp_path):
    p = make_packages_toml(tmp_path, _BASIC_TOML)
    _set_repo_mode(p, "build_from_source")
    with p.open("rb") as f:
        data = tomllib.load(f)
    assert data["build"]["repo_mode"] == "build_from_source"


def test_set_repo_mode_preserves_other_content(tmp_path):
    p = make_packages_toml(tmp_path, _BASIC_TOML)
    _set_repo_mode(p, "build_from_source")
    with p.open("rb") as f:
        data = tomllib.load(f)
    assert data["build"]["pkgbuild_src_dir"] == "~/src"
    assert any(pkg["name"] == "htop" for pkg in data["package"])


# ---------------------------------------------------------------------------
# _step_build_mode — non-interactive (dry_run / no tty)
# ---------------------------------------------------------------------------

def test_step_build_mode_shows_current_mode(tmp_path, capsys):
    p = make_packages_toml(tmp_path, _BASIC_TOML)
    config = {"packages_file": str(p)}

    with patch("sysforge.pipeline.stages.reconfigure._interactive", return_value=False):
        _step_build_mode(config, None, make_options(), "vi")

    # Just verifies it runs without error; log goes to _log not stdout


def test_step_build_mode_dry_run_does_not_write(tmp_path):
    p = make_packages_toml(
        tmp_path,
        '[build]\nrepo_mode = "pacman"\n\n[[package]]\nname = "htop"\nsource = "repo"\n',
    )
    original = p.read_text()
    config = {"packages_file": str(p)}

    with patch("sysforge.pipeline.stages.reconfigure._interactive", return_value=True), \
         patch("sysforge.pipeline.stages.reconfigure._prompt_choice", return_value="s"):
        _step_build_mode(config, None, make_options(dry_run=True), "vi")

    assert p.read_text() == original


def test_step_build_mode_missing_file_skips(tmp_path):
    config = {"packages_file": str(tmp_path / "nonexistent.toml")}
    # Should return without raising
    result = _step_build_mode(config, None, make_options(), "vi")
    assert result == "vi"


def test_step_build_mode_interactive_sets_build_from_source(tmp_path):
    p = make_packages_toml(
        tmp_path,
        '[build]\nrepo_mode = "pacman"\n\n[[package]]\nname = "htop"\nsource = "repo"\n',
    )
    config = {"packages_file": str(p)}

    with patch("sysforge.pipeline.stages.reconfigure._interactive", return_value=True), \
         patch("sysforge.pipeline.stages.reconfigure._prompt_choice", return_value="s"):
        _step_build_mode(config, None, make_options(), "vi")

    with p.open("rb") as f:
        data = tomllib.load(f)
    assert data["build"]["repo_mode"] == "build_from_source"


def test_step_build_mode_interactive_no_change_on_enter(tmp_path):
    p = make_packages_toml(
        tmp_path,
        '[build]\nrepo_mode = "pacman"\n\n[[package]]\nname = "htop"\nsource = "repo"\n',
    )
    original = p.read_text()
    config = {"packages_file": str(p)}

    with patch("sysforge.pipeline.stages.reconfigure._interactive", return_value=True), \
         patch("sysforge.pipeline.stages.reconfigure._prompt_choice", return_value=""):
        _step_build_mode(config, None, make_options(), "vi")

    assert p.read_text() == original


def test_step_build_mode_shows_pkgbuild_patch_overrides(tmp_path):
    p = make_packages_toml(tmp_path, _BASIC_TOML)
    config = {"packages_file": str(p)}
    logged = []

    with patch("sysforge.pipeline.stages.reconfigure._interactive", return_value=False), \
         patch("sysforge.log.ui", side_effect=lambda tag, msg: logged.append(msg)):
        _step_build_mode(config, None, make_options(), "vi")

    combined = " ".join(logged)
    assert "mesa-git" in combined   # enable_build_from_source package listed


# ---------------------------------------------------------------------------
# _step_preview — repo_mode reflected
# ---------------------------------------------------------------------------

def test_step_preview_repo_mode_build_from_source_shown(tmp_path):
    p = make_packages_toml(tmp_path, _REPO_MODE_PROFILED_TOML)
    config = {"packages_file": str(p), "rules": [], "defaults": {}}
    logged = []

    with patch("sysforge.log.ui", side_effect=lambda tag, msg: logged.append(msg)):
        _step_preview(config, None, make_options(), "vi")

    combined = " ".join(logged)
    assert "build_from_source" in combined
    assert "repo_mode" in combined


def test_step_preview_enable_build_from_source_shown(tmp_path):
    """A repo package with enable_build_from_source=true shows source build action."""
    toml = """\
[build]
pkgbuild_src_dir = "~/src"

[[package]]
name = "mold"
source = "repo"
enable_build_from_source = true
"""
    p = make_packages_toml(tmp_path, toml)
    config = {"packages_file": str(p), "rules": [], "defaults": {}}
    logged = []

    with patch("sysforge.log.ui", side_effect=lambda tag, msg: logged.append(msg)):
        _step_preview(config, None, make_options(), "vi")

    combined = " ".join(logged)
    assert "build_from_source" in combined
    assert "enable_build_from_source" in combined


def test_step_preview_default_repo_mode_shows_pacman(tmp_path):
    p = make_packages_toml(tmp_path, _BASIC_TOML)
    config = {"packages_file": str(p), "rules": [], "defaults": {}}
    logged = []

    with patch("sysforge.log.ui", side_effect=lambda tag, msg: logged.append(msg)):
        _step_preview(config, None, make_options(), "vi")

    combined = " ".join(logged)
    assert "pacman -S --needed" in combined  # htop has no enable_build_from_source


def test_step_preview_ignores_a_leftover_toolchain_pgo_key(tmp_path):
    """4.2.0-B29: the key does nothing since 5.0.0, so the preview must not
    announce the build it used to turn on."""
    from sysforge.pipeline.stages import reconfigure

    p = make_packages_toml(tmp_path, _BASIC_TOML)
    toolchain = tmp_path / "toolchain.toml"
    toolchain.write_text('enabled = true\ncompiler = "llvm"\npgo = true\n')
    logged = []

    with patch("sysforge.log.ui", side_effect=lambda tag, msg: logged.append(msg)), \
         patch.object(reconfigure, "TOOLCHAIN_PATH", toolchain):
        _step_preview({"packages_file": str(p), "rules": [], "defaults": {}},
                      None, make_options(), "vi")

    assert [m for m in logged if "Toolchain:" in m] == ["  Toolchain: llvm"]


def test_step_preview_shows_build_estimate(tmp_path):
    """F21: preview footer surfaces the learned build-time estimate."""
    from sysforge.primitives import build_estimate

    p = make_packages_toml(tmp_path, _BASIC_TOML)
    config = {"packages_file": str(p), "rules": [], "defaults": {}}
    logged = []

    with patch("sysforge.log.ui", side_effect=lambda tag, msg: logged.append(msg)), \
         patch.object(
             build_estimate, "format_estimate",
             lambda *a, **k: (
                 "Estimated build time: ~1h 00m"
             ),
         ):
        _step_preview(config, None, make_options(), "vi")

    combined = " ".join(logged)
    assert "Estimated build time: ~1h 00m" in combined


# ---------------------------------------------------------------------------
# Editor gate: _editor_usable / _require_usable_editor / gated _run_selected_steps
# ---------------------------------------------------------------------------

def test_editor_needing_steps_set_covers_config_and_makepkg():
    """The gate must cover the two steps that actually prompt for $EDITOR."""
    assert "config" in _EDITOR_NEEDING_STEPS
    assert "makepkg" in _EDITOR_NEEDING_STEPS


def test_editor_usable_empty_string_is_false():
    assert _editor_usable("") is False


def test_editor_usable_missing_binary_is_false():
    with patch("sysforge.pipeline.stages.reconfigure.shutil.which", return_value=None):
        assert _editor_usable("nonexistent-xyz") is False


def test_editor_usable_present_binary_is_true():
    with patch(
        "sysforge.pipeline.stages.reconfigure.shutil.which",
        return_value="/usr/bin/nano",
    ):
        assert _editor_usable("nano") is True


def test_edit_needs_sudo_when_file_not_writable(tmp_path):
    """Root-owned config files report W_OK=False → sudo required."""
    target = tmp_path / "profiles.toml"
    target.write_text("x = 1\n")

    def fake_access(path, mode):
        return False  # neither file nor parent writable

    with patch("sysforge.pipeline.stages.reconfigure.os.access", side_effect=fake_access):
        assert _edit_needs_sudo(target) is True


def test_edit_needs_sudo_when_dir_not_writable(tmp_path):
    """File bit loose but parent dir read-only → still sudo (atomic-rename save)."""
    target = tmp_path / "packages.toml"
    target.write_text("x = 1\n")

    def fake_access(path, mode):
        return Path(path) == target  # file writable, parent not

    with patch("sysforge.pipeline.stages.reconfigure.os.access", side_effect=fake_access):
        assert _edit_needs_sudo(target) is True


def test_edit_needs_no_sudo_when_writable(tmp_path):
    """A user-owned file in a writable dir needs no sudo."""
    target = tmp_path / "user.toml"
    target.write_text("x = 1\n")
    assert _edit_needs_sudo(target) is False


def test_open_in_editor_uses_sudo_for_root_owned(tmp_path):
    """The config-review launch prepends sudo when the file isn't writable."""
    target = tmp_path / "profiles.toml"
    target.write_text("x = 1\n")
    with patch(
        "sysforge.pipeline.stages.reconfigure._editor_usable", return_value=True
    ), patch(
        "sysforge.pipeline.stages.reconfigure._edit_needs_sudo", return_value=True
    ), patch(
        "sysforge.pipeline.stages.reconfigure._run_editor_argv", return_value=0
    ) as run:
        assert _open_in_editor(target, "vim") is True
    run.assert_called_once_with(["sudo", "vim", str(target)])


def test_open_in_editor_no_sudo_when_writable(tmp_path):
    """No sudo prefix for a user-writable file."""
    target = tmp_path / "user.toml"
    target.write_text("x = 1\n")
    with patch(
        "sysforge.pipeline.stages.reconfigure._editor_usable", return_value=True
    ), patch(
        "sysforge.pipeline.stages.reconfigure._edit_needs_sudo", return_value=False
    ), patch(
        "sysforge.pipeline.stages.reconfigure._run_editor_argv", return_value=0
    ) as run:
        assert _open_in_editor(target, "vim") is True
    run.assert_called_once_with(["vim", str(target)])


def test_require_usable_editor_returns_prev_when_usable():
    """Early-return path: don't prompt when editor is already fine."""
    with patch(
        "sysforge.pipeline.stages.reconfigure._editor_usable",
        return_value=True,
    ), patch(
        "sysforge.pipeline.stages.reconfigure._select_new_editor"
    ) as picker:
        result = _require_usable_editor("vim", make_options(), needed_for="config")
    assert result == "vim"
    picker.assert_not_called()


def test_require_usable_editor_picks_new_editor_and_skips_save():
    """User picks nano; declines to save as default; returns nano."""
    # _editor_usable: False for "" (initial gate check), True for "nano" (post-pick).
    def fake_usable(editor):
        return editor == "nano"

    with patch(
        "sysforge.pipeline.stages.reconfigure._editor_usable",
        side_effect=fake_usable,
    ), patch(
        "sysforge.pipeline.stages.reconfigure._select_new_editor",
        return_value="nano",
    ), patch(
        "sysforge.pipeline.stages.reconfigure._prompt_choice",
        return_value="n",
    ), patch(
        "sysforge.pipeline.stages.reconfigure._save_sysforge_toml_ui"
    ) as save:
        result = _require_usable_editor("", make_options(), needed_for="config")

    assert result == "nano"
    save.assert_not_called()


def test_require_usable_editor_saves_when_user_accepts():
    """User picks nano and accepts the save-as-default prompt."""
    def fake_usable(editor):
        return editor == "nano"

    with patch(
        "sysforge.pipeline.stages.reconfigure._editor_usable",
        side_effect=fake_usable,
    ), patch(
        "sysforge.pipeline.stages.reconfigure._select_new_editor",
        return_value="nano",
    ), patch(
        "sysforge.pipeline.stages.reconfigure._prompt",
        return_value="1",
    ), patch(
        "sysforge.pipeline.stages.reconfigure._prompt_choice",
        return_value="y",
    ), patch(
        "sysforge.pipeline.stages.reconfigure._save_sysforge_toml_ui"
    ) as save:
        result = _require_usable_editor("", make_options(), needed_for="config")

    assert result == "nano"
    save.assert_called_once_with("editor", "nano")


def test_require_usable_editor_raises_when_picker_cancels():
    """User cancels the picker; gate must raise so the stage aborts cleanly."""
    with patch(
        "sysforge.pipeline.stages.reconfigure._editor_usable",
        return_value=False,
    ), patch(
        "sysforge.pipeline.stages.reconfigure._select_new_editor",
        return_value=None,
    ), pytest.raises(RuntimeError, match="Aborted"):
        _require_usable_editor("", make_options(), needed_for="config")


def test_run_selected_steps_gates_config_when_editor_unusable():
    """Queue [config] with no usable editor → gate fires, recovers, step runs with new editor."""
    captured: list[str] = []

    def fake_config_step(config, state, options, editor):
        captured.append(editor)
        return editor

    fake_step_fns = {**_STEP_FNS, "config": fake_config_step}

    def fake_usable(editor):
        return editor == "nano"

    with patch(
        "sysforge.pipeline.stages.reconfigure._resolve_editor",
        return_value=("", "none"),
    ), patch(
        "sysforge.pipeline.stages.reconfigure._editor_usable",
        side_effect=fake_usable,
    ), patch(
        "sysforge.pipeline.stages.reconfigure._select_new_editor",
        return_value="nano",
    ), patch(
        "sysforge.pipeline.stages.reconfigure._prompt_choice",
        return_value="n",
    ), patch(
        "sysforge.pipeline.stages.reconfigure._STEP_FNS",
        fake_step_fns,
    ):
        _run_selected_steps(["config"], {}, None, make_options())

    assert captured == ["nano"]


def test_run_selected_steps_aborts_when_gate_cancelled():
    """Queue [editor, config], editor pick yields '', gate picker also cancels → RuntimeError."""
    def fake_editor_step(config, state, options, editor):
        # Simulate editor step failing to produce a usable editor.
        return ""

    fake_step_fns = {**_STEP_FNS, "editor": fake_editor_step}

    with patch(
        "sysforge.pipeline.stages.reconfigure._resolve_editor",
        return_value=("", "none"),
    ), patch(
        "sysforge.pipeline.stages.reconfigure._editor_usable",
        return_value=False,
    ), patch(
        "sysforge.pipeline.stages.reconfigure._select_new_editor",
        return_value=None,
    ), patch(
        "sysforge.pipeline.stages.reconfigure._STEP_FNS",
        fake_step_fns,
    ), pytest.raises(RuntimeError, match="Aborted"):
        _run_selected_steps(["editor", "config"], {}, None, make_options())


def test_run_selected_steps_skips_gate_for_non_editor_steps():
    """Queue [build_mode] with no editor: gate must NOT fire
    (build_mode is not in _EDITOR_NEEDING_STEPS)."""
    seen: list[str] = []

    def fake_build_mode_step(config, state, options, editor):
        seen.append(editor)
        return editor

    fake_step_fns = {**_STEP_FNS, "build_mode": fake_build_mode_step}

    with patch(
        "sysforge.pipeline.stages.reconfigure._resolve_editor",
        return_value=("", "none"),
    ), patch(
        "sysforge.pipeline.stages.reconfigure._editor_usable",
        return_value=False,
    ), patch(
        "sysforge.pipeline.stages.reconfigure._select_new_editor"
    ) as picker, patch(
        "sysforge.pipeline.stages.reconfigure._STEP_FNS",
        fake_step_fns,
    ):
        _run_selected_steps(["build_mode"], {}, None, make_options())

    assert seen == [""]
    picker.assert_not_called()


# ---------------------------------------------------------------------------
# Editor adoption: the pick must survive the stage (2.6.1-B9)
#
# Downstream stages (makepkg_invoke, artifact verb) call resolve_editor()
# fresh, so an in-memory pick that is not exported/persisted is invisible
# to them.
# ---------------------------------------------------------------------------


def test_adopt_editor_exports_sysforge_editor(monkeypatch):
    monkeypatch.delenv("SYSFORGE_EDITOR", raising=False)
    _adopt_editor("micro")
    assert os.environ["SYSFORGE_EDITOR"] == "micro"


def test_adopt_editor_ignores_empty(monkeypatch):
    monkeypatch.setenv("SYSFORGE_EDITOR", "nano")
    _adopt_editor("")
    assert os.environ["SYSFORGE_EDITOR"] == "nano"


def test_require_usable_editor_exports_even_when_save_declined(monkeypatch):
    """Declining the save prompt must still make the pick visible downstream."""
    monkeypatch.delenv("SYSFORGE_EDITOR", raising=False)

    def fake_usable(editor):
        return editor == "micro"

    with patch(
        "sysforge.pipeline.stages.reconfigure._editor_usable",
        side_effect=fake_usable,
    ), patch(
        "sysforge.pipeline.stages.reconfigure._select_new_editor",
        return_value="micro",
    ), patch(
        "sysforge.pipeline.stages.reconfigure._prompt_choice",
        return_value="n",
    ):
        assert _require_usable_editor("", make_options(), needed_for="config") == "micro"

    assert os.environ["SYSFORGE_EDITOR"] == "micro"


def test_step_editor_exports_even_when_save_declined(monkeypatch):
    monkeypatch.delenv("SYSFORGE_EDITOR", raising=False)

    with patch(
        "sysforge.pipeline.stages.reconfigure._interactive", return_value=True
    ), patch(
        "sysforge.pipeline.stages.reconfigure._resolve_editor",
        return_value=("", "none"),
    ), patch(
        "sysforge.pipeline.stages.reconfigure._editor_usable",
        side_effect=lambda e: e == "micro",
    ), patch(
        "sysforge.pipeline.stages.reconfigure._select_new_editor",
        return_value="micro",
    ), patch(
        "sysforge.pipeline.stages.reconfigure._prompt_choice",
        return_value="n",
    ):
        assert _step_editor({}, None, make_options(), "") == "micro"

    assert os.environ["SYSFORGE_EDITOR"] == "micro"


# ---------------------------------------------------------------------------
# Pipeline-continuation gate (2.6.1-B9)
#
# The per-step gate only covers config/makepkg. A step subset that skips both
# used to hand control to the build stages with no editor at all.
# ---------------------------------------------------------------------------


def test_continuation_gate_fires_for_subset_without_editor_steps():
    """[build_mode] only + no editor → gate runs before the proceed prompt."""
    with patch(
        "sysforge.pipeline.stages.reconfigure._interactive", return_value=True
    ), patch(
        "sysforge.pipeline.stages.reconfigure._editor_usable", return_value=False
    ), patch(
        "sysforge.pipeline.stages.reconfigure._require_usable_editor",
        return_value="nano",
    ) as gate:
        _gate_editor_for_pipeline(make_options())

    gate.assert_called_once()


def test_continuation_gate_skipped_when_editor_usable():
    with patch(
        "sysforge.pipeline.stages.reconfigure._interactive", return_value=True
    ), patch(
        "sysforge.pipeline.stages.reconfigure._resolve_editor",
        return_value=("nano", "detected"),
    ), patch(
        "sysforge.pipeline.stages.reconfigure._editor_usable", return_value=True
    ), patch(
        "sysforge.pipeline.stages.reconfigure._require_usable_editor"
    ) as gate:
        _gate_editor_for_pipeline(make_options())

    gate.assert_not_called()


def test_continuation_gate_skipped_when_standalone():
    """--standalone stops after reconfigure; no build stages to protect."""
    with patch(
        "sysforge.pipeline.stages.reconfigure._interactive", return_value=True
    ), patch(
        "sysforge.pipeline.stages.reconfigure._editor_usable", return_value=False
    ), patch(
        "sysforge.pipeline.stages.reconfigure._require_usable_editor"
    ) as gate:
        _gate_editor_for_pipeline(make_options(standalone=True))

    gate.assert_not_called()


def test_continuation_gate_skipped_when_non_interactive():
    """No TTY: warn rather than block on a prompt nobody can answer."""
    with patch(
        "sysforge.pipeline.stages.reconfigure._interactive", return_value=False
    ), patch(
        "sysforge.pipeline.stages.reconfigure._editor_usable", return_value=False
    ), patch(
        "sysforge.pipeline.stages.reconfigure._require_usable_editor"
    ) as gate:
        _gate_editor_for_pipeline(make_options())

    gate.assert_not_called()


# ---------------------------------------------------------------------------
# Editor install: auto-detect pacman package from binary name
# ---------------------------------------------------------------------------


def _fake_completed(stdout: str = "", returncode: int = 0):
    """Minimal subprocess.CompletedProcess stand-in for run() mocks."""

    class _R:
        pass

    r = _R()
    r.stdout = stdout
    r.stderr = ""
    r.returncode = returncode
    return r


def test_packages_providing_strips_repo_prefix_and_dedups():
    """``pacman -Fq`` returns ``repo/pkg`` lines; we want bare package names."""
    with patch(
        "sysforge.pipeline.stages.reconfigure.shutil.which",
        return_value="/usr/bin/pacman",
    ), patch(
        "sysforge.pipeline.stages.reconfigure.subprocess.run",
        return_value=_fake_completed(stdout="core/nano\nextra/orbiton-nano\ncore/nano\n"),
    ):
        result = _packages_providing("nano")
    assert result == ["nano", "orbiton-nano"]


def test_packages_providing_empty_when_no_match():
    """Exit code 1 with empty stdout (no match / stale DB) → []."""
    with patch(
        "sysforge.pipeline.stages.reconfigure.shutil.which",
        return_value="/usr/bin/pacman",
    ), patch(
        "sysforge.pipeline.stages.reconfigure.subprocess.run",
        return_value=_fake_completed(stdout="", returncode=1),
    ):
        assert _packages_providing("zzz-nonexistent") == []


def test_packages_providing_empty_when_pacman_missing():
    """Non-Arch environments without ``pacman`` on PATH → []."""
    with patch(
        "sysforge.pipeline.stages.reconfigure.shutil.which",
        return_value=None,
    ):
        assert _packages_providing("nvim") == []


def test_choose_install_package_single_match_confirm_yes():
    """One candidate, user confirms → return that package."""
    with patch(
        "sysforge.pipeline.stages.reconfigure._packages_providing",
        return_value=["neovim"],
    ), patch(
        "sysforge.pipeline.stages.reconfigure._prompt_choice",
        return_value="y",
    ):
        assert _choose_install_package("nvim") == "neovim"


def test_choose_install_package_single_match_confirm_no():
    """One candidate, user declines → None (cancel)."""
    with patch(
        "sysforge.pipeline.stages.reconfigure._packages_providing",
        return_value=["neovim"],
    ), patch(
        "sysforge.pipeline.stages.reconfigure._prompt_choice",
        return_value="n",
    ):
        assert _choose_install_package("nvim") is None


def test_choose_install_package_multi_match_picks_by_index():
    """Multiple candidates, user enters '2' → second package."""
    with patch(
        "sysforge.pipeline.stages.reconfigure._packages_providing",
        return_value=["nano", "orbiton-nano"],
    ), patch(
        "sysforge.pipeline.stages.reconfigure._prompt_key",
        return_value="2",
    ):
        assert _choose_install_package("nano") == "orbiton-nano"


def test_choose_install_package_multi_match_blank_cancels():
    """Multiple candidates, user presses Enter on blank → None."""
    with patch(
        "sysforge.pipeline.stages.reconfigure._packages_providing",
        return_value=["nano", "orbiton-nano"],
    ), patch(
        "sysforge.pipeline.stages.reconfigure._prompt_key",
        return_value="",
    ):
        assert _choose_install_package("nano") is None


def test_choose_install_package_no_match_falls_back_to_typed_name():
    """No pacman -F match → user types a package name → validated via pacman -Si."""
    with patch(
        "sysforge.pipeline.stages.reconfigure._packages_providing",
        return_value=[],
    ), patch(
        "sysforge.pipeline.stages.reconfigure._prompt",
        return_value="some-editor-pkg",
    ), patch(
        "sysforge.pipeline.stages.reconfigure.subprocess.run",
        return_value=_fake_completed(returncode=0),
    ) as run_mock:
        assert _choose_install_package("some-editor") == "some-editor-pkg"
    run_mock.assert_called_once()
    args = run_mock.call_args.args[0]
    assert args[:2] == ["pacman", "-Si"]
    assert args[2] == "some-editor-pkg"


def test_choose_install_package_no_match_rejects_invalid_typed_name():
    """No pacman -F match, typed name not in repos → None."""
    with patch(
        "sysforge.pipeline.stages.reconfigure._packages_providing",
        return_value=[],
    ), patch(
        "sysforge.pipeline.stages.reconfigure._prompt",
        return_value="not-a-real-pkg",
    ), patch(
        "sysforge.pipeline.stages.reconfigure.subprocess.run",
        return_value=_fake_completed(returncode=1),
    ):
        assert _choose_install_package("some-editor") is None


def test_choose_install_package_no_match_blank_cancels():
    """No pacman -F match, user presses Enter → None (cancel)."""
    with patch(
        "sysforge.pipeline.stages.reconfigure._packages_providing",
        return_value=[],
    ), patch(
        "sysforge.pipeline.stages.reconfigure._prompt",
        return_value="",
    ):
        assert _choose_install_package("some-editor") is None


def test_choose_install_package_syncs_files_db_when_absent():
    """Files db never synced → auto-run `sudo pacman -Fy` before the lookup."""
    with patch(
        "sysforge.pipeline.stages.reconfigure.files_db_present",
        return_value=False,
    ), patch(
        "sysforge.pipeline.stages.reconfigure.sync_files_db",
        return_value=True,
    ) as sync_mock, patch(
        "sysforge.pipeline.stages.reconfigure._packages_providing",
        return_value=["neovim"],
    ), patch(
        "sysforge.pipeline.stages.reconfigure._prompt_choice",
        return_value="y",
    ):
        assert _choose_install_package("nvim") == "neovim"
    sync_mock.assert_called_once()


def test_choose_install_package_skips_sync_when_files_db_present():
    """Files db already present → no sync attempt."""
    with patch(
        "sysforge.pipeline.stages.reconfigure.files_db_present",
        return_value=True,
    ), patch(
        "sysforge.pipeline.stages.reconfigure.sync_files_db",
    ) as sync_mock, patch(
        "sysforge.pipeline.stages.reconfigure._packages_providing",
        return_value=["neovim"],
    ), patch(
        "sysforge.pipeline.stages.reconfigure._prompt_choice",
        return_value="y",
    ):
        assert _choose_install_package("nvim") == "neovim"
    sync_mock.assert_not_called()


def test_choose_install_package_dry_run_does_not_sync():
    """Dry-run reports the sync but never runs it."""
    with patch(
        "sysforge.pipeline.stages.reconfigure.files_db_present",
        return_value=False,
    ), patch(
        "sysforge.pipeline.stages.reconfigure.sync_files_db",
    ) as sync_mock, patch(
        "sysforge.pipeline.stages.reconfigure._packages_providing",
        return_value=["neovim"],
    ), patch(
        "sysforge.pipeline.stages.reconfigure._prompt_choice",
        return_value="y",
    ):
        opts = make_options(dry_run=True)
        assert _choose_install_package("nvim", opts) == "neovim"
    sync_mock.assert_not_called()


def test_try_install_editor_cancelled_picker_returns_false():
    """User cancels package picker → no subprocess invocation, return False."""
    with patch(
        "sysforge.pipeline.stages.reconfigure._choose_install_package",
        return_value=None,
    ), patch(
        "sysforge.pipeline.stages.reconfigure.subprocess.run",
    ) as run_mock:
        assert _try_install_editor("nvim", make_options()) is False
    run_mock.assert_not_called()


def test_try_install_editor_dry_run_does_not_invoke_pacman():
    """Even with a chosen package, dry_run must short-circuit before sudo pacman."""
    with patch(
        "sysforge.pipeline.stages.reconfigure._choose_install_package",
        return_value="neovim",
    ), patch(
        "sysforge.pipeline.stages.reconfigure.subprocess.run",
    ) as run_mock:
        assert _try_install_editor("nvim", make_options(dry_run=True)) is False
    run_mock.assert_not_called()


def test_try_install_editor_success_path():
    """Picker resolves → sudo pacman succeeds → which() finds binary → True."""
    with patch(
        "sysforge.pipeline.stages.reconfigure._choose_install_package",
        return_value="neovim",
    ), patch(
        "sysforge.pipeline.stages.reconfigure.subprocess.run",
        return_value=_fake_completed(returncode=0),
    ), patch(
        "sysforge.pipeline.stages.reconfigure.shutil.which",
        return_value="/usr/bin/nvim",
    ):
        assert _try_install_editor("nvim", make_options()) is True


def test_try_install_editor_install_succeeds_but_binary_missing():
    """sudo pacman returns 0 but the binary still isn't on PATH → False."""
    with patch(
        "sysforge.pipeline.stages.reconfigure._choose_install_package",
        return_value="neovim",
    ), patch(
        "sysforge.pipeline.stages.reconfigure.subprocess.run",
        return_value=_fake_completed(returncode=0),
    ), patch(
        "sysforge.pipeline.stages.reconfigure.shutil.which",
        return_value=None,
    ):
        assert _try_install_editor("nvim", make_options()) is False


def test_try_install_editor_writes_sentinel_during_pacman_call(tmp_path):
    """The editor install is wrapped in a sentinel scope — interrupting the
    sudo pacman call leaves the sentinel for the next sysforge run to surface."""
    from sysforge.primitives.stage_sentinel import StageSentinel

    state_dir = tmp_path / "state"
    seen = {"present": False, "stage": None, "package": None}

    def check_during_pacman(*_a, **_kw):
        record = StageSentinel(state_dir).get_active()
        if record is not None:
            seen["present"] = True
            seen["stage"] = record.get("stage")
            seen["package"] = record.get("package")
        return _fake_completed(returncode=0)

    with patch(
        "sysforge.pipeline.stages.reconfigure._choose_install_package",
        return_value="neovim",
    ), patch(
        "sysforge.pipeline.stages.reconfigure.subprocess.run",
        side_effect=check_during_pacman,
    ), patch(
        "sysforge.pipeline.stages.reconfigure.shutil.which",
        return_value="/usr/bin/nvim",
    ):
        assert _try_install_editor("nvim", make_options(state_dir=state_dir)) is True

    assert seen["present"] is True
    assert seen["stage"] == "reconfigure-editor"
    assert seen["package"] == "neovim"
    # Cleared on clean exit
    assert StageSentinel(state_dir).get_active() is None


# ---------------------------------------------------------------------------
# Editor allowlist: known-editor check + override confirmation
# ---------------------------------------------------------------------------


def test_known_editors_superset_of_suggestions():
    """Drift guard: every shown-as-suggestion editor must also pass validation
    silently — otherwise users would see ``nano`` suggested then warned."""
    for name in _EDITOR_SUGGESTIONS:
        assert name in _KNOWN_EDITORS, f"{name!r} suggested but not in allowlist"


def test_confirm_unknown_editor_yes_returns_true():
    with patch(
        "sysforge.pipeline.stages.reconfigure._prompt_choice",
        return_value="y",
    ):
        assert _confirm_unknown_editor("htop") is True


def test_confirm_unknown_editor_no_returns_false():
    with patch(
        "sysforge.pipeline.stages.reconfigure._prompt_choice",
        return_value="n",
    ):
        assert _confirm_unknown_editor("htop") is False


def test_select_known_editor_on_path_no_confirm_prompt():
    """Entering 'nano' (already on PATH and known) returns without firing the
    unknown-editor confirm prompt."""
    with patch(
        "sysforge.pipeline.stages.reconfigure._prompt",
        return_value="nano",
    ), patch(
        "sysforge.pipeline.stages.reconfigure.shutil.which",
        return_value="/usr/bin/nano",
    ), patch(
        "sysforge.pipeline.stages.reconfigure._confirm_unknown_editor",
    ) as confirm_mock:
        result = _select_new_editor("", have_prev=False, options=make_options())
    assert result == "nano"
    confirm_mock.assert_not_called()


def test_select_unknown_editor_on_path_confirm_yes_returns_it():
    with patch(
        "sysforge.pipeline.stages.reconfigure._prompt",
        return_value="htop",
    ), patch(
        "sysforge.pipeline.stages.reconfigure.shutil.which",
        return_value="/usr/bin/htop",
    ), patch(
        "sysforge.pipeline.stages.reconfigure._confirm_unknown_editor",
        return_value=True,
    ) as confirm_mock:
        result = _select_new_editor("", have_prev=False, options=make_options())
    assert result == "htop"
    confirm_mock.assert_called_once_with("htop")


def test_select_unknown_editor_on_path_confirm_no_re_prompts():
    """User enters 'htop' (on PATH but off-list), declines override, then
    enters 'nano' on the next iteration."""
    prompts = iter(["htop", "nano"])
    with patch(
        "sysforge.pipeline.stages.reconfigure._prompt",
        side_effect=lambda *a, **k: next(prompts),
    ), patch(
        "sysforge.pipeline.stages.reconfigure.shutil.which",
        return_value="/usr/bin/whatever",
    ), patch(
        "sysforge.pipeline.stages.reconfigure._confirm_unknown_editor",
        return_value=False,
    ):
        result = _select_new_editor("", have_prev=False, options=make_options())
    assert result == "nano"


def test_select_unknown_editor_after_install_confirm_yes_returns_it():
    """Install path resolves 'tmux' as the user's editor; override confirmed."""
    with patch(
        "sysforge.pipeline.stages.reconfigure._prompt",
        return_value="tmux",
    ), patch(
        "sysforge.pipeline.stages.reconfigure.shutil.which",
        return_value=None,
    ), patch(
        "sysforge.pipeline.stages.reconfigure._prompt_choice",
        return_value="i",
    ), patch(
        "sysforge.pipeline.stages.reconfigure._try_install_editor",
        return_value=True,
    ), patch(
        "sysforge.pipeline.stages.reconfigure._confirm_unknown_editor",
        return_value=True,
    ) as confirm_mock:
        result = _select_new_editor("", have_prev=False, options=make_options())
    assert result == "tmux"
    confirm_mock.assert_called_once_with("tmux")


def test_select_unknown_editor_after_install_confirm_no_re_prompts():
    """Install path resolves 'tmux'; user declines override; next iteration
    types 'vim' (already on PATH after first install)."""
    prompts = iter(["tmux", "vim"])
    # which: None for tmux (triggers install), then "/usr/bin/vim" for the
    # follow-up iteration so vim takes the PATH-existing branch.
    which_results = iter([None, "/usr/bin/vim"])
    with patch(
        "sysforge.pipeline.stages.reconfigure._prompt",
        side_effect=lambda *a, **k: next(prompts),
    ), patch(
        "sysforge.pipeline.stages.reconfigure.shutil.which",
        side_effect=lambda _: next(which_results),
    ), patch(
        "sysforge.pipeline.stages.reconfigure._prompt_choice",
        return_value="i",
    ), patch(
        "sysforge.pipeline.stages.reconfigure._try_install_editor",
        return_value=True,
    ), patch(
        "sysforge.pipeline.stages.reconfigure._confirm_unknown_editor",
        return_value=False,
    ):
        result = _select_new_editor("", have_prev=False, options=make_options())
    assert result == "vim"


# ---------------------------------------------------------------------------
# _save_sysforge_toml_ui (1.2.0-B13)
# ---------------------------------------------------------------------------
#
# On an installed system SYSFORGE_TOML_PATH is the root-owned /etc/sysforge/
# sysforge.toml; a plain write_text raises PermissionError and the editor
# preference silently never persists. The save must fall back to the same
# staged-temp-file + `sudo cp` pattern the makepkg.conf step uses.


def test_save_sysforge_toml_ui_writes_directly_when_writable(tmp_path, monkeypatch):
    import sysforge.pipeline.stages.reconfigure as rc
    target = tmp_path / "sysforge.toml"
    monkeypatch.setattr(rc, "SYSFORGE_TOML_PATH", target)
    monkeypatch.setattr(rc, "load_sysforge_toml", lambda: {})
    sudo_calls = []
    monkeypatch.setattr(rc.subprocess, "run",
                        lambda argv, **kw: sudo_calls.append(argv))
    rc._save_sysforge_toml_ui("editor", "vim")
    assert sudo_calls == []
    assert tomllib.loads(target.read_text())["ui"]["editor"] == "vim"


def test_save_sysforge_toml_ui_escalates_through_atomic_write(tmp_path, monkeypatch):
    """An unwritable /etc/sysforge is written via the privilege seam as an
    install-then-rename of the staged content (2.6.1-F21)."""
    import sysforge.pipeline.stages.reconfigure as rc
    from sysforge.primitives import atomic_write
    target = tmp_path / "etc" / "sysforge.toml"
    target.parent.mkdir()
    target.write_text("")
    monkeypatch.setattr(rc, "SYSFORGE_TOML_PATH", target)
    monkeypatch.setattr(rc, "load_sysforge_toml", lambda: {})
    monkeypatch.setattr(atomic_write, "_replace_direct",
                        lambda *a, **k: (_ for _ in ()).throw(PermissionError(13, "no")))
    calls = []

    def fake(argv, **k):
        if argv[0] == "install":
            assert tomllib.loads(Path(argv[-2]).read_text())["ui"]["editor"] == "vim"
        calls.append(argv)
    monkeypatch.setattr(atomic_write, "run_privileged", fake)
    rc._save_sysforge_toml_ui("editor", "vim")
    assert [c[0] for c in calls] == ["install", "mv"]
    assert calls[1][-1] == str(target)


def test_save_sysforge_toml_ui_escalation_failure_raises(tmp_path, monkeypatch):
    import sysforge.pipeline.stages.reconfigure as rc
    from sysforge.primitives import atomic_write
    target = tmp_path / "sysforge.toml"
    target.write_text("")
    monkeypatch.setattr(rc, "SYSFORGE_TOML_PATH", target)
    monkeypatch.setattr(rc, "load_sysforge_toml", lambda: {})
    monkeypatch.setattr(atomic_write, "_replace_direct",
                        lambda *a, **k: (_ for _ in ()).throw(PermissionError(13, "no")))

    def fail(argv, **k):
        raise RuntimeError("[RECONFIGURE] install failed (exit 1)")
    monkeypatch.setattr(atomic_write, "run_privileged", fail)
    with pytest.raises(OSError):
        rc._save_sysforge_toml_ui("editor", "vim")


def test_chain_display_states_precedence_direction():
    with patch(
        "sysforge.pipeline.stages.reconfigure.describe_editor_chain",
        return_value=([], -1),
    ), patch(
        "sysforge.pipeline.stages.reconfigure.sources_defining", return_value=[]
    ):
        lines = _format_editor_chain()
    header = lines[0]
    assert "1 = highest priority if set" in header
    assert "first match wins" in header


def test_chain_display_marks_winner_and_shadowed_rungs():
    from sysforge.primitives.editor import ChainRung

    rungs = [
        ChainRung(1, "SYSFORGE_EDITOR", "SYSFORGE_EDITOR", "", False, ""),
        ChainRung(2, "sysforge.toml [ui]", "sysforge.toml", "nvim", True, ""),
        ChainRung(3, "$EDITOR", "$EDITOR", "vim", True, ""),
        ChainRung(4, "$VISUAL", "$VISUAL", "", False, ""),
        ChainRung(5, "detected on PATH", "detected", "nano", True, "nano, vi"),
    ]
    with patch(
        "sysforge.pipeline.stages.reconfigure.describe_editor_chain",
        return_value=(rungs, 1),
    ), patch(
        "sysforge.pipeline.stages.reconfigure.sources_defining", return_value=[]
    ):
        text = "\n".join(_format_editor_chain())
    assert "nvim" in text and "← in use" in text
    assert "(shadowed by 2)" in text
    assert "(unset)" in text
    assert "(last resort)" in text


def test_chain_display_shows_unusable_rung_reason():
    from sysforge.primitives.editor import ChainRung

    rungs = [
        ChainRung(1, "SYSFORGE_EDITOR", "SYSFORGE_EDITOR", "", False, ""),
        ChainRung(2, "sysforge.toml [ui]", "sysforge.toml", "", False, ""),
        ChainRung(3, "$EDITOR", "$EDITOR", "ghost", False, "not on PATH"),
        ChainRung(4, "$VISUAL", "$VISUAL", "nano", True, ""),
        ChainRung(5, "detected on PATH", "detected", "nano", True, "nano"),
    ]
    with patch(
        "sysforge.pipeline.stages.reconfigure.describe_editor_chain",
        return_value=(rungs, 3),
    ), patch(
        "sysforge.pipeline.stages.reconfigure.sources_defining", return_value=[]
    ):
        text = "\n".join(_format_editor_chain())
    assert "not on PATH" in text


def test_chain_display_lists_origin_and_not_offered_sources():
    from sysforge.primitives.editor import ChainRung
    from sysforge.primitives.env_chain import SourceRow

    rungs = [
        ChainRung(1, "SYSFORGE_EDITOR", "SYSFORGE_EDITOR", "", False, ""),
        ChainRung(2, "sysforge.toml [ui]", "sysforge.toml", "", False, ""),
        ChainRung(3, "$EDITOR", "$EDITOR", "vim", True, ""),
        ChainRung(4, "$VISUAL", "$VISUAL", "", False, ""),
        ChainRung(5, "detected on PATH", "detected", "vi", True, "vi"),
    ]
    rows = [
        SourceRow("user_zshenv", "/home/u/.zshenv", "vim", True, ""),
        SourceRow(
            "pam_env_default", "/etc/security/pam_env.conf", "ed", False,
            "PAM syntax (pam_env.conf)",
        ),
    ]
    with patch(
        "sysforge.pipeline.stages.reconfigure.describe_editor_chain",
        return_value=(rungs, 2),
    ), patch(
        "sysforge.pipeline.stages.reconfigure.sources_defining", return_value=rows
    ):
        text = "\n".join(_format_editor_chain())
    assert "from  /home/u/.zshenv" in text
    assert "also  /etc/security/pam_env.conf" in text
    assert "not offered: PAM syntax (pam_env.conf)" in text


def _chain_rungs(editor="vim", visual=""):
    from sysforge.primitives.editor import ChainRung

    return [
        ChainRung(1, "SYSFORGE_EDITOR", "SYSFORGE_EDITOR", "", False, ""),
        ChainRung(2, "sysforge.toml [ui]", "sysforge.toml", "", False, ""),
        ChainRung(3, "$EDITOR", "$EDITOR", editor, bool(editor), ""),
        ChainRung(4, "$VISUAL", "$VISUAL", visual, bool(visual), ""),
        ChainRung(5, "detected on PATH", "detected", "vi", True, "vi"),
    ]


def test_chain_display_renders_each_sources_value():
    """`2.6.1-F20` (1/3). Two files setting EDITOR differently is exactly the
    ambiguity the display exists to resolve, so the value each source
    contributes has to be on the line naming that source."""
    from sysforge.primitives.env_chain import SourceRow

    rows = [
        SourceRow("user_zshenv", "/home/u/.zshenv", "vim", True, ""),
        SourceRow("etc_environment", "/etc/environment", "nano", True, ""),
    ]
    with patch(
        "sysforge.pipeline.stages.reconfigure.describe_editor_chain",
        return_value=(_chain_rungs(), 2),
    ), patch(
        "sysforge.pipeline.stages.reconfigure.collect_env_chain", return_value=object()
    ), patch(
        "sysforge.pipeline.stages.reconfigure.sources_defining", return_value=rows
    ):
        text = "\n".join(_format_editor_chain())
    assert "/home/u/.zshenv" in text and "vim" in text
    assert "/etc/environment" in text and "nano" in text
    zshenv_line = next(ln for ln in text.splitlines() if "/home/u/.zshenv" in ln)
    assert "vim" in zshenv_line and "nano" not in zshenv_line


def test_chain_display_sub_lists_visual_sources_too():
    """`2.6.1-F20` (2/3). The feature writes VISUAL as well as EDITOR, so
    leaving rung 4 without a source listing hides half of what it wrote."""
    with patch(
        "sysforge.pipeline.stages.reconfigure.describe_editor_chain",
        return_value=(_chain_rungs(editor="vim", visual="nano"), 2),
    ), patch(
        "sysforge.pipeline.stages.reconfigure.collect_env_chain", return_value=object()
    ), patch(
        "sysforge.pipeline.stages.reconfigure.sources_defining"
    ) as sources:
        sources.return_value = []
        _format_editor_chain()
    assert [c.args[0] for c in sources.call_args_list] == ["EDITOR", "VISUAL"]


def test_chain_display_collects_one_env_snapshot_for_every_lookup():
    """`2.6.1-F20` (3/3). ``sources_defining`` collects its own snapshot when
    passed none — reading ~14 init files and spawning a systemctl probe. Two
    sub-listings must not mean two collections."""
    snap = object()
    with patch(
        "sysforge.pipeline.stages.reconfigure.describe_editor_chain",
        return_value=(_chain_rungs(editor="vim", visual="nano"), 2),
    ), patch(
        "sysforge.pipeline.stages.reconfigure.collect_env_chain", return_value=snap
    ) as collect, patch(
        "sysforge.pipeline.stages.reconfigure.sources_defining", return_value=[]
    ) as sources:
        _format_editor_chain()
    assert collect.call_count == 1
    assert [c.args[1] for c in sources.call_args_list] == [snap, snap]


def test_chain_display_single_source_uses_from_and_never_also():
    """Boundary left uncovered by F18 review: a one-element result must not
    reach the ``also`` branch."""
    from sysforge.primitives.env_chain import SourceRow

    rows = [SourceRow("user_zshenv", "/home/u/.zshenv", "vim", True, "")]
    with patch(
        "sysforge.pipeline.stages.reconfigure.describe_editor_chain",
        return_value=(_chain_rungs(), 2),
    ), patch(
        "sysforge.pipeline.stages.reconfigure.collect_env_chain", return_value=object()
    ), patch(
        "sysforge.pipeline.stages.reconfigure.sources_defining", return_value=rows
    ):
        text = "\n".join(_format_editor_chain())
    assert "from  /home/u/.zshenv" in text
    assert "also" not in text


def test_chain_display_marks_nothing_in_use_when_no_rung_resolves():
    """Boundary left uncovered by F18 review: ``winner == -1`` with a
    populated rung list must not mark a winner or claim shadowing."""
    with patch(
        "sysforge.pipeline.stages.reconfigure.describe_editor_chain",
        return_value=(_chain_rungs(editor="ghost"), -1),
    ), patch(
        "sysforge.pipeline.stages.reconfigure.collect_env_chain", return_value=object()
    ), patch(
        "sysforge.pipeline.stages.reconfigure.sources_defining", return_value=[]
    ):
        text = "\n".join(_format_editor_chain())
    assert "← in use" not in text
    assert "shadowed by" not in text


def test_parse_target_selection_accepts_numbers_and_names():
    assert _parse_target_selection("1 3", ["sysforge", "system", "user"]) == (
        ["sysforge", "user"], [],
    )
    assert _parse_target_selection("system", ["sysforge", "system", "user"]) == (
        ["system"], [],
    )


def test_parse_target_selection_reports_invalid_tokens():
    selected, invalid = _parse_target_selection("1 9 zzz", ["sysforge", "system", "user"])
    assert selected == ["sysforge"]
    assert invalid == ["9", "zzz"]


def test_parse_target_selection_empty_selects_nothing():
    assert _parse_target_selection("", ["sysforge", "system", "user"]) == ([], [])


def test_persist_adopts_editor_even_when_nothing_selected(monkeypatch):
    """Adoption is unconditional — the pick must survive for the build
    stages regardless of what is persisted (the 2.6.1-B9 lesson)."""
    monkeypatch.setenv("SYSFORGE_EDITOR", "")
    with patch(
        "sysforge.pipeline.stages.reconfigure._prompt", return_value=""
    ):
        _offer_persist_editor("nvim")
    assert os.environ["SYSFORGE_EDITOR"] == "nvim"


def test_persist_writes_both_variables_to_selected_file(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SYSFORGE_EDITOR", "")
    with patch(
        "sysforge.pipeline.stages.reconfigure._prompt", return_value="3"
    ), patch(
        "sysforge.pipeline.stages.reconfigure._prompt_choice", return_value="y"
    ):
        _offer_persist_editor("nvim")
    text = (tmp_path / ".zshenv").read_text()
    assert "export EDITOR=nvim" in text
    assert "export VISUAL=nvim" in text


def test_persist_declining_leaves_file_byte_identical(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SYSFORGE_EDITOR", "")
    zshenv = tmp_path / ".zshenv"
    zshenv.write_text("export EDITOR=vim\n")
    with patch(
        "sysforge.pipeline.stages.reconfigure._prompt", return_value="3"
    ), patch(
        "sysforge.pipeline.stages.reconfigure._prompt_choice", return_value="n"
    ):
        _offer_persist_editor("nvim")
    assert zshenv.read_text() == "export EDITOR=vim\n"


def test_persist_nochange_target_skips_the_confirm(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SYSFORGE_EDITOR", "")
    (tmp_path / ".zshenv").write_text("export EDITOR=nvim\nexport VISUAL=nvim\n")
    with patch(
        "sysforge.pipeline.stages.reconfigure._prompt", return_value="3"
    ), patch(
        "sysforge.pipeline.stages.reconfigure._prompt_choice"
    ) as confirm:
        _offer_persist_editor("nvim")
    confirm.assert_not_called()


def test_persist_warns_when_sysforge_toml_will_shadow_the_new_editor(
    tmp_path, monkeypatch, capsys,
):
    """`2.6.1-F19`. ``[ui] editor`` is rung 2 and ``$EDITOR`` is rung 3, so
    persisting to a file target while ``[ui] editor`` holds a different value
    writes a system-wide EDITOR sysforge itself ignores. The write path must
    say so — leaving it silent undercuts the chain display F18 added."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SYSFORGE_EDITOR", "")
    with patch(
        "sysforge.pipeline.stages.reconfigure.load_sysforge_toml",
        return_value={"ui": {"editor": "emacs"}},
    ), patch(
        "sysforge.pipeline.stages.reconfigure._prompt", return_value="3"
    ), patch(
        "sysforge.pipeline.stages.reconfigure._prompt_choice", return_value="y"
    ):
        _offer_persist_editor("nvim")
    out = capsys.readouterr().err
    assert "emacs" in out and "nvim" in out
    assert "[ui] editor" in out


def test_persist_does_not_warn_when_sysforge_is_among_the_targets(
    tmp_path, monkeypatch, capsys,
):
    """Selecting target 1 rewrites ``[ui] editor`` itself, so there is no
    shadowing left to warn about."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SYSFORGE_EDITOR", "")
    with patch(
        "sysforge.pipeline.stages.reconfigure.load_sysforge_toml",
        return_value={"ui": {"editor": "emacs"}},
    ), patch(
        "sysforge.pipeline.stages.reconfigure._save_sysforge_toml_ui"
    ), patch(
        "sysforge.pipeline.stages.reconfigure._prompt", return_value="1 3"
    ), patch(
        "sysforge.pipeline.stages.reconfigure._prompt_choice", return_value="y"
    ):
        _offer_persist_editor("nvim")
    assert "will be ignored" not in capsys.readouterr().err


def test_persist_does_not_warn_when_sysforge_toml_already_agrees(
    tmp_path, monkeypatch, capsys,
):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SYSFORGE_EDITOR", "")
    with patch(
        "sysforge.pipeline.stages.reconfigure.load_sysforge_toml",
        return_value={"ui": {"editor": "nvim"}},
    ), patch(
        "sysforge.pipeline.stages.reconfigure._prompt", return_value="3"
    ), patch(
        "sysforge.pipeline.stages.reconfigure._prompt_choice", return_value="y"
    ):
        _offer_persist_editor("nvim")
    assert "will be ignored" not in capsys.readouterr().err


def test_persist_failure_on_one_target_does_not_skip_the_next(tmp_path, monkeypatch):
    """Never read the real /etc/environment here — whether this machine
    already sets EDITOR there would decide the plan action and make the
    test host-dependent. Redirect the system target at a temp file."""
    from sysforge.primitives.env_persist import EnvTarget

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SYSFORGE_EDITOR", "")
    fake_system = EnvTarget(
        key="system", label="system-wide", path=tmp_path / "environment",
        syntax="bare", scope_note="all users, next login", needs_root=True,
    )
    with patch(
        "sysforge.pipeline.stages.reconfigure.system_target", return_value=fake_system
    ), patch(
        "sysforge.pipeline.stages.reconfigure._prompt", return_value="2 3"
    ), patch(
        "sysforge.pipeline.stages.reconfigure._prompt_choice", return_value="y"
    ), patch(
        "sysforge.pipeline.stages.reconfigure.apply_write",
        side_effect=[OSError("boom"), None],
    ) as applied:
        _offer_persist_editor("nvim")
    assert applied.call_count == 2


def test_persist_read_failure_does_not_truncate_existing_file(tmp_path, monkeypatch):
    """A non-FileNotFoundError read failure must not be treated as "file
    absent" — plan_write's existing_text=None means "create", so silently
    falling through would overwrite real content with just EDITOR/VISUAL."""
    from pathlib import Path

    from sysforge.primitives.env_persist import EnvTarget

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SYSFORGE_EDITOR", "")
    system_path = tmp_path / "environment"
    original_bytes = b"SOME_OTHER_VAR=keep-me\n"
    system_path.write_bytes(original_bytes)
    fake_system = EnvTarget(
        key="system", label="system-wide", path=system_path,
        syntax="bare", scope_note="all users, next login", needs_root=True,
    )
    with patch(
        "sysforge.pipeline.stages.reconfigure.system_target", return_value=fake_system
    ), patch(
        "sysforge.pipeline.stages.reconfigure._prompt", return_value="2"
    ), patch(
        "sysforge.pipeline.stages.reconfigure._prompt_choice"
    ) as confirm, patch(
        "sysforge.pipeline.stages.reconfigure.apply_write"
    ) as applied, patch.object(
        Path, "read_text", side_effect=PermissionError("denied"),
    ):
        _offer_persist_editor("nvim")
    applied.assert_not_called()
    confirm.assert_not_called()
    assert system_path.read_bytes() == original_bytes


def test_persist_absent_file_still_produces_a_create_plan(tmp_path, monkeypatch):
    """A genuinely absent file (FileNotFoundError) is the one case that
    should still fall through to existing=None and produce a create plan."""
    from sysforge.primitives.env_persist import EnvTarget

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SYSFORGE_EDITOR", "")
    system_path = tmp_path / "does-not-exist" / "environment"
    fake_system = EnvTarget(
        key="system", label="system-wide", path=system_path,
        syntax="bare", scope_note="all users, next login", needs_root=True,
    )
    with patch(
        "sysforge.pipeline.stages.reconfigure.system_target", return_value=fake_system
    ), patch(
        "sysforge.pipeline.stages.reconfigure._prompt", return_value="2"
    ), patch(
        "sysforge.pipeline.stages.reconfigure._prompt_choice", return_value="y"
    ), patch(
        "sysforge.pipeline.stages.reconfigure.apply_write"
    ) as applied:
        _offer_persist_editor("nvim")
    applied.assert_called_once()


def test_persist_sysforge_target_uses_the_existing_toml_writer(monkeypatch):
    monkeypatch.setenv("SYSFORGE_EDITOR", "")
    with patch(
        "sysforge.pipeline.stages.reconfigure._prompt", return_value="1"
    ), patch(
        "sysforge.pipeline.stages.reconfigure._prompt_choice", return_value="y"
    ), patch(
        "sysforge.pipeline.stages.reconfigure._save_sysforge_toml_ui"
    ) as save:
        _offer_persist_editor("nvim")
    save.assert_called_once_with("editor", "nvim")


def test_set_repo_mode_goes_through_set_toml_key(tmp_path, monkeypatch):
    """3.5.0-B47: atomic and escalating, not a bare write_text."""
    from sysforge.primitives import config
    calls = []
    monkeypatch.setattr(config, "set_toml_key", lambda *a: calls.append(a))
    p = tmp_path / "packages.toml"
    _set_repo_mode(p, "pacman")
    assert calls == [(p, "build", "repo_mode", "pacman")]


# ---------------------------------------------------------------------------
# 3.5.0-DEV2: the makepkg / sudo / disk / network / gpg steps
# ---------------------------------------------------------------------------

import subprocess as _subprocess  # noqa: E402
from types import SimpleNamespace as _NS  # noqa: E402

from sysforge.pipeline.stages import reconfigure as _rc  # noqa: E402


class _Log:
    def __init__(self):
        self.lines = []

    def _rec(self, level):
        return lambda msg: self.lines.append((level, msg))

    def __getattr__(self, level):
        return self._rec(level)

    def text(self, level=None):
        return "\n".join(m for lv, m in self.lines if level in (None, lv))


@pytest.fixture
def rlog(monkeypatch):
    log = _Log()
    monkeypatch.setattr(_rc, "_log", log)
    return log


def _proc(rc=0, out="", err=""):
    return _subprocess.CompletedProcess([], rc, stdout=out, stderr=err)


@pytest.mark.parametrize("answers, expected", [
    ({"user.name": "Ada", "user.email": "a@x"}, "Ada <a@x>"),
    ({"user.name": "Ada"}, "Ada"),
    ({}, ""),
])
def test_git_packager_default(monkeypatch, answers, expected):
    def probe(argv, **kw):
        key = argv[-1]
        return _proc(0, answers[key] + "\n") if key in answers else _proc(1)
    monkeypatch.setattr(_rc.run, "probe", probe)
    assert _rc._git_packager_default() == expected


def test_git_packager_default_without_git(monkeypatch):
    monkeypatch.setattr(_rc.run, "probe", lambda argv, **kw: (_ for _ in ()).throw(OSError()))
    assert _rc._git_packager_default() == ""


def test_offer_makepkg_defaults_writes_packager_and_makeflags(tmp_path, monkeypatch, rlog):
    monkeypatch.setattr(_rc, "_git_packager_default", lambda: "Ada <a@x>")
    monkeypatch.setattr(_rc, "_prompt", lambda msg, default="": default)
    monkeypatch.setattr(_rc, "_prompt_choice", lambda *a, **k: "y")
    monkeypatch.setattr(_rc.os, "cpu_count", lambda: 16)
    written = []
    monkeypatch.setattr(_rc, "set_makepkg_conf_keys", lambda path, keys: written.append(keys))
    _rc._offer_makepkg_defaults({"PACKAGER": '"Unknown Packager"'}, tmp_path / "makepkg.conf")
    assert written == [{"PACKAGER": "Ada <a@x>", "MAKEFLAGS": "-j16"}]


def test_offer_makepkg_defaults_skips_what_is_already_set(tmp_path, monkeypatch, rlog):
    monkeypatch.setattr(_rc, "_prompt", lambda *a, **k: pytest.fail("prompted for PACKAGER"))
    monkeypatch.setattr(_rc, "_prompt_choice", lambda *a, **k: pytest.fail("prompted"))
    monkeypatch.setattr(_rc, "set_makepkg_conf_keys", lambda *a: pytest.fail("wrote"))
    _rc._offer_makepkg_defaults({"PACKAGER": "Ada <a@x>", "MAKEFLAGS": "-j8"},
                                tmp_path / "makepkg.conf")


def test_offer_makepkg_defaults_write_failure_warns(tmp_path, monkeypatch, rlog):
    monkeypatch.setattr(_rc, "_prompt", lambda *a, **k: "")
    monkeypatch.setattr(_rc, "_prompt_choice", lambda *a, **k: "y")

    def denied(path, keys):
        raise OSError("permission denied")
    monkeypatch.setattr(_rc, "set_makepkg_conf_keys", denied)
    _rc._offer_makepkg_defaults({"PACKAGER": "Ada"}, tmp_path / "makepkg.conf")
    assert "permission denied" in rlog.text("warn")


@pytest.fixture
def makepkg_conf(monkeypatch):
    conf = {}
    monkeypatch.setattr("sysforge.primitives.config.parse_system_makepkg_conf", lambda: conf)
    return conf


def test_step_makepkg_unreadable_conf_warns(makepkg_conf, rlog):
    assert _rc._step_makepkg({}, None, make_options(), "vi") == "vi"
    assert "Could not read" in rlog.text("warn")


def test_step_makepkg_flags_a_missing_builddir(makepkg_conf, rlog, tmp_path, monkeypatch):
    makepkg_conf.update({"CFLAGS": "-O2", "BUILDDIR": f'"{tmp_path / "gone"}"'})
    monkeypatch.setattr(_rc, "_interactive", lambda: False)
    _rc._step_makepkg({}, None, make_options(), "vi")
    assert "does not exist" in rlog.text("warn")
    assert "CFLAGS" in rlog.text("ui")


def test_step_makepkg_reports_builddir_free_space(makepkg_conf, rlog, tmp_path, monkeypatch):
    makepkg_conf["BUILDDIR"] = str(tmp_path)
    monkeypatch.setattr(_rc.storage_probe, "probe_free_space", lambda p: (42.0, 100.0))
    monkeypatch.setattr(_rc, "_interactive", lambda: False)
    _rc._step_makepkg({}, None, make_options(), "vi")
    assert "BUILDDIR free: 42.0 GB" in rlog.text("ui")


@pytest.mark.parametrize("usable, rc, msg", [
    (False, 0, "is not on PATH"),
    (True, -1, "Editor not found"),
    (True, 2, "exited with code 2"),
])
def test_step_makepkg_edit_failures_warn(makepkg_conf, rlog, monkeypatch, usable, rc, msg):
    makepkg_conf["CFLAGS"] = "-O2"
    monkeypatch.setattr(_rc, "_interactive", lambda: True)
    monkeypatch.setattr(_rc, "_offer_makepkg_defaults", lambda conf, path: None)
    monkeypatch.setattr(_rc, "_prompt_choice", lambda *a, **k: "e")
    monkeypatch.setattr(_rc, "_editor_usable", lambda e: usable)
    monkeypatch.setattr(_rc, "_run_editor_argv", lambda argv: rc)
    _rc._step_makepkg({}, None, make_options(), "vi")
    assert msg in rlog.text("warn")


def test_step_sudo_as_root_warns(monkeypatch, rlog):
    monkeypatch.setattr(_rc.os, "geteuid", lambda: 0)
    _rc._step_sudo({}, None, make_options(), "vi")
    assert "Running as root" in rlog.text("warn")


@pytest.mark.parametrize("sudo_rc, groups, level, msg", [
    (0, "", "ui", "passwordless"),
    (1, "keith wheel", "ui", "requires password"),
    (1, "keith users", "warn", "is not in wheel or sudo group"),
])
def test_step_sudo_classifies_access(monkeypatch, rlog, sudo_rc, groups, level, msg):
    monkeypatch.setattr(_rc.os, "geteuid", lambda: 1000)
    monkeypatch.setenv("USER", "keith")
    monkeypatch.delenv("SUDO_USER", raising=False)
    monkeypatch.setattr(_rc.run, "probe", lambda argv, **kw: (
        _proc(sudo_rc) if argv[0] == "sudo" else _proc(0, groups)))
    _rc._step_sudo({}, None, make_options(), "vi")
    assert msg in rlog.text(level)


@pytest.mark.parametrize("space, n_aur, level, msg", [
    (None, 0, "warn", "Could not check disk space"),
    ((5.0, 100.0), 0, "warn", "Only 5.0 GB free"),
    ((25.0, 100.0), 10, "warn", "exceeds available space"),
    ((500.0, 1000.0), 2, "ui", "Disk space: OK"),
])
def test_step_disk(tmp_path, monkeypatch, rlog, space, n_aur, level, msg):
    pkgs = tmp_path / "packages.toml"
    pkgs.write_text("".join(f'[[package]]\nname = "p{i}"\nsource = "aur"\n'
                            for i in range(n_aur)))
    monkeypatch.setattr(_rc.storage_probe, "probe_free_space", lambda p: space)
    monkeypatch.setattr(_rc, "resolve_packages_path", lambda cfg: pkgs)
    _rc._step_disk({"paths": {"pkgbuild_src_dir": str(tmp_path)}}, None, make_options(), "vi")
    assert msg in rlog.text(level)


def test_step_disk_survives_an_unreadable_packages_toml(tmp_path, monkeypatch, rlog):
    pkgs = tmp_path / "packages.toml"
    pkgs.write_text("not [toml")
    monkeypatch.setattr(_rc.storage_probe, "probe_free_space", lambda p: (500.0, 1000.0))
    monkeypatch.setattr(_rc, "resolve_packages_path", lambda cfg: pkgs)
    _rc._step_disk({}, None, make_options(), "vi")
    assert "Disk space: OK" in rlog.text("ui")


def test_probe_host_answers_false_when_unreachable(monkeypatch):
    def refuse(addr, timeout):
        raise OSError("refused")
    monkeypatch.setattr(_rc.socket, "create_connection", refuse)
    assert _rc._probe_host("example.invalid") is False


def test_step_network_warns_on_an_unreachable_endpoint(monkeypatch, rlog):
    monkeypatch.setattr(_rc, "_probe_host", lambda host, port: host != "github.com")
    _rc._step_network({}, None, make_options(), "vi")
    assert "GitHub (github.com): unreachable" in rlog.text("warn")
    assert "AUR (aur.archlinux.org)" in rlog.text("ui")


@pytest.fixture
def gpg(tmp_path, monkeypatch):
    world = _NS(calls=[], import_rc=0, refresh_rc=0, interactive=False, answer="n")
    monkeypatch.setattr(_rc.shutil, "which", lambda n: "/usr/bin/gpg")
    monkeypatch.setattr(_rc, "CONFIG_DIR", tmp_path)

    def probe(argv, **kw):
        world.calls.append(argv)
        if "--list-keys" in argv:
            return _proc(0, "tru:\npub:a\npub:b\n")
        return _proc(world.import_rc, err="bad key")
    monkeypatch.setattr(_rc.run, "probe", probe)
    monkeypatch.setattr(_rc.subprocess, "run", lambda argv, **kw: (
        world.calls.append(argv), _proc(world.refresh_rc))[1])
    monkeypatch.setattr(_rc, "_interactive", lambda: world.interactive)
    monkeypatch.setattr(_rc, "_prompt_choice", lambda *a, **k: world.answer)
    world.keys = tmp_path / "keys" / "pgp"
    return world


def test_step_gpg_without_gpg_warns(monkeypatch, rlog):
    monkeypatch.setattr(_rc.shutil, "which", lambda n: None)
    _rc._step_gpg({}, None, make_options(), "vi")
    assert "gpg not found" in rlog.text("warn")


def test_step_gpg_counts_keys_and_notes_a_missing_store(gpg, rlog):
    _rc._step_gpg({}, None, make_options(), "vi")
    assert "2 public key(s)" in rlog.text("ui") and "No global key store" in rlog.text("ui")


def test_step_gpg_empty_store_imports_nothing(gpg, rlog):
    gpg.keys.mkdir(parents=True)
    _rc._step_gpg({}, None, make_options(), "vi")
    assert "no .asc files" in rlog.text("ui")


@pytest.mark.parametrize("import_rc, level, msg", [
    (0, "ui", "global key import succeeded"),
    (2, "warn", "GPG import failed"),
])
def test_step_gpg_imports_the_store(gpg, rlog, import_rc, level, msg):
    gpg.keys.mkdir(parents=True)
    (gpg.keys / "a.asc").write_text("key")
    gpg.import_rc = import_rc
    _rc._step_gpg({}, None, make_options(), "vi")
    assert msg in rlog.text(level)
    assert any("--import" in c for c in gpg.calls)


def test_step_gpg_dry_run_imports_nothing(gpg, rlog):
    gpg.keys.mkdir(parents=True)
    (gpg.keys / "a.asc").write_text("key")
    _rc._step_gpg({}, None, make_options(dry_run=True), "vi")
    assert not any("--import" in c for c in gpg.calls)


@pytest.mark.parametrize("refresh_rc, level, msg", [
    (0, "info", "refresh complete"),
    (1, "warn", "--refresh-keys failed"),
])
def test_step_gpg_refresh_on_request(gpg, rlog, refresh_rc, level, msg):
    gpg.interactive, gpg.answer, gpg.refresh_rc = True, "y", refresh_rc
    _rc._step_gpg({}, None, make_options(), "vi")
    assert ["gpg", "--refresh-keys"] in gpg.calls
    assert msg in rlog.text(level)


# ---------------------------------------------------------------------------
# GPG / sudo steps (3.5.0-B119)
# ---------------------------------------------------------------------------

def _gpg_step_env(tmp_path):
    from contextlib import ExitStack
    from types import SimpleNamespace
    stack = ExitStack()
    mod = "sysforge.pipeline.stages.reconfigure"
    stack.enter_context(patch(f"{mod}.shutil.which", return_value="/usr/bin/gpg"))
    stack.enter_context(patch(f"{mod}.run.probe",
                              return_value=SimpleNamespace(returncode=0, stdout="", stderr="")))
    stack.enter_context(patch(f"{mod}.CONFIG_DIR", tmp_path))
    stack.enter_context(patch(f"{mod}._interactive", return_value=True))
    return stack


def test_gpg_refresh_is_skipped_under_a_source_freeze(tmp_path, frozen_policy, capsys):
    from sysforge.pipeline.stages.reconfigure import _step_gpg
    with _gpg_step_env(tmp_path), \
         patch("sysforge.pipeline.stages.reconfigure._prompt_choice") as prompt, \
         patch("sysforge.pipeline.stages.reconfigure.subprocess.run") as gpg_run:
        _step_gpg({}, None, make_options(), "vim")
    prompt.assert_not_called()
    gpg_run.assert_not_called()
    out = capsys.readouterr()
    assert "Keyserver refresh skipped" in out.out + out.err


def test_gpg_refresh_runs_when_not_frozen(tmp_path):
    from types import SimpleNamespace
    from sysforge.pipeline.stages.reconfigure import _step_gpg
    with _gpg_step_env(tmp_path), \
         patch("sysforge.pipeline.stages.reconfigure._prompt_choice", return_value="y"), \
         patch("sysforge.pipeline.stages.reconfigure.subprocess.run",
               return_value=SimpleNamespace(returncode=0)) as gpg_run:
        _step_gpg({}, None, make_options(), "vim")
    assert gpg_run.call_args.args[0] == ["gpg", "--refresh-keys"]


def test_sudo_warning_names_sysforges_install_step(monkeypatch, capsys):
    from types import SimpleNamespace
    from sysforge.pipeline.stages.reconfigure import _step_sudo
    monkeypatch.setenv("USER", "builder")
    monkeypatch.delenv("SUDO_USER", raising=False)

    def probe(argv, **_k):
        if argv[:2] == ["sudo", "-n"]:
            return SimpleNamespace(returncode=1, stdout="", stderr="")
        return SimpleNamespace(returncode=0, stdout="builder users\n", stderr="")

    with patch("sysforge.pipeline.stages.reconfigure.os.geteuid", return_value=1000), \
         patch("sysforge.pipeline.stages.reconfigure.run.probe", side_effect=probe):
        _step_sudo({}, None, make_options(), "vim")
    out = capsys.readouterr()
    text = out.out + out.err
    assert "makepkg -si" not in text
    assert "sysforge's install step" in text

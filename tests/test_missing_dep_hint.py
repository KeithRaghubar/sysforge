"""4.0.1-B14: the hint after a failed dependency install splits the missing
names into repo-carried ones (version skew) and ones no repo carries (an AUR
dependency that is not built or installed)."""

from sysforge.primitives import makepkg_invoke
from sysforge.primitives.build_state import BuildState


def _hints(monkeypatch, tmp_path, lines, repo, *, sandboxed=False):
    monkeypatch.setattr(makepkg_invoke.aur, "repo_packages",
                        lambda names: {n for n in names if n in repo})
    return makepkg_invoke.missing_dep_hints(lines, sandboxed=sandboxed, state_dir=tmp_path)


def _text(hints):
    return "\n".join(msg for _lvl, msg in hints)


def test_names_are_read_from_pacman_target_not_found_lines():
    assert makepkg_invoke.missing_dep_names([
        "error: target not found: lib32-libxfoo",
        "==> ERROR: 'pacman' failed to install missing dependencies.",
        "error: target not found: lib32-libxbar>=2",
    ]) == ["lib32-libxfoo", "lib32-libxbar"]


def test_a_name_no_repo_carries_is_an_unbuilt_aur_dependency(monkeypatch, tmp_path):
    """The 2026-12-06 lib32-imlib2 case: four AUR makedepends never built."""
    hints = _hints(monkeypatch, tmp_path,
                   ["error: target not found: lib32-libid3tag"], repo=set())
    text = _text(hints)
    assert "not built or installed" in text
    assert "sysforge build lib32-libid3tag" in text
    assert "different versions" not in text


def test_only_repo_carried_names_keep_the_version_skew_hint(monkeypatch, tmp_path):
    hints = _hints(monkeypatch, tmp_path,
                   ["error: target not found: llvm-libs=23.1.7-3",
                    "error: target not found: lib32-foo"], repo={"llvm-libs"})
    text = _text(hints)
    assert "different versions" in text and "llvm-libs" in text
    assert "sysforge build lib32-foo" in text
    skew = next(m for _l, m in hints if "different versions" in m)
    assert "lib32-foo" not in skew


def test_an_aur_dependency_with_a_recorded_failure_names_it(monkeypatch, tmp_path):
    bs = BuildState(tmp_path)
    bs.record_failure("lib32-libid3tag", error="build() failed")
    bs.save()
    text = _text(_hints(monkeypatch, tmp_path,
                        ["error: target not found: lib32-libid3tag"], repo=set()))
    assert "failed to build" in text
    assert "sysforge state failed" in text


def test_sandboxed_build_also_names_the_local_repo(monkeypatch, tmp_path):
    """In the container a host-built package missing from the local repo is
    `target not found` too."""
    text = _text(_hints(monkeypatch, tmp_path,
                        ["error: target not found: foo-git"], repo=set(), sandboxed=True))
    assert "local repo" in text


def test_exit_8_without_names_keeps_the_generic_hint(monkeypatch, tmp_path):
    text = _text(_hints(monkeypatch, tmp_path, [], repo=set()))
    assert "different versions" in text


def test_an_unreadable_build_state_still_gives_the_hint(monkeypatch, tmp_path):
    """The failure lookup is advice: a build_state that cannot be read is
    logged, not raised (it called the module-level log.debug without a tag,
    a TypeError inside the except)."""
    def _boom(self):
        raise OSError("unreadable")
    monkeypatch.setattr(BuildState, "all_failures", _boom)
    hints = _hints(monkeypatch, tmp_path,
                   ["error: target not found: lib32-libid3tag"], repo=set())
    assert "sysforge build lib32-libid3tag" in _text(hints)

# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""Tests for makepkg_wrapper.install_built_packages — the split build/install
path that installs .pkg.tar* artifacts via ``pacman -U`` through the F10
privilege seam (2.3.0-F10)."""
from pathlib import Path

import pytest

from sysforge.build import makepkg_wrapper


@pytest.fixture(autouse=True)
def _force_non_root(monkeypatch):
    """Pin euid non-root so the seam's ``sudo`` prefix is deterministic
    regardless of the test runner's uid."""
    monkeypatch.setattr("sysforge.primitives.privilege.os.geteuid", lambda: 1000)


@pytest.fixture
def _capture_run(monkeypatch):
    """Replace the pacman transaction (``pacman.run_logged_transaction``, the
    pty seam since 3.3.0-B21) with a capturing stub.

    Returns a dict the test reads: ``cmd`` (the argv passed) and a settable
    ``rc`` (the returncode the stub reports, default 0)."""
    box = {"cmd": None, "rc": 0, "calls": 0}

    def _fake_tx(cmd):
        box["cmd"] = cmd
        box["calls"] += 1
        return box["rc"], []

    monkeypatch.setattr(makepkg_wrapper._pacman, "run_logged_transaction", _fake_tx)
    return box


def _fake_artifacts(monkeypatch, pkgs):
    monkeypatch.setattr(
        makepkg_wrapper, "_artifacts_for_pkgbuild", lambda _d: list(pkgs)
    )


def test_install_built_packages_escalates_via_seam(monkeypatch, _capture_run, tmp_path):
    pkg = Path("/pkgdest/foo-1-1-x86_64.pkg.tar.zst")
    _fake_artifacts(monkeypatch, [pkg])

    result = makepkg_wrapper.install_built_packages(tmp_path)

    assert result == [pkg]
    # non-root → sudo-prefixed; noconfirm default True → --noconfirm present
    assert _capture_run["cmd"] == [
        "sudo", "pacman", "-U", "--noconfirm", str(pkg),
    ]


def test_install_built_packages_records_a_self_install(monkeypatch, _capture_run, tmp_path):
    """3.5.0-B64: the kernel stage's install path, which used to look external
    to the next update's reconcile."""
    pkg = Path("/pkgdest/foo-1-1-x86_64.pkg.tar.zst")
    _fake_artifacts(monkeypatch, [pkg])
    seen = []
    monkeypatch.setattr(makepkg_wrapper._pacman, "record_installed_artifacts",
                        lambda pkgs: seen.append(list(pkgs)))
    makepkg_wrapper.install_built_packages(tmp_path)
    assert seen == [[pkg]]


def test_install_built_packages_failure_records_nothing(monkeypatch, _capture_run, tmp_path):
    _capture_run["rc"] = 1
    _fake_artifacts(monkeypatch, [Path("/pkgdest/foo-1-1-x86_64.pkg.tar.zst")])
    seen = []
    monkeypatch.setattr(makepkg_wrapper._pacman, "record_installed_artifacts",
                        lambda pkgs: seen.append(pkgs))
    with pytest.raises(RuntimeError):
        makepkg_wrapper.install_built_packages(tmp_path)
    assert seen == []


def test_install_built_packages_no_noconfirm(monkeypatch, _capture_run, tmp_path):
    pkg = Path("/pkgdest/foo-1-1-x86_64.pkg.tar.zst")
    _fake_artifacts(monkeypatch, [pkg])

    makepkg_wrapper.install_built_packages(tmp_path, noconfirm=False)

    assert _capture_run["cmd"] == ["sudo", "pacman", "-U", str(pkg)]


def test_install_built_packages_bare_when_root(monkeypatch, _capture_run, tmp_path):
    monkeypatch.setattr("sysforge.primitives.privilege.os.geteuid", lambda: 0)
    pkg = Path("/pkgdest/foo-1-1-x86_64.pkg.tar.zst")
    _fake_artifacts(monkeypatch, [pkg])

    makepkg_wrapper.install_built_packages(tmp_path)

    # already root → no sudo prefix
    assert _capture_run["cmd"] == ["pacman", "-U", "--noconfirm", str(pkg)]


def test_install_built_packages_no_artifacts_raises(monkeypatch, _capture_run, tmp_path):
    _fake_artifacts(monkeypatch, [])

    with pytest.raises(RuntimeError, match="nothing to install"):
        makepkg_wrapper.install_built_packages(tmp_path)

    # nothing was executed
    assert _capture_run["calls"] == 0


def test_install_built_packages_pacman_failure_raises(monkeypatch, _capture_run, tmp_path):
    _capture_run["rc"] = 1
    pkg = Path("/pkgdest/foo-1-1-x86_64.pkg.tar.zst")
    _fake_artifacts(monkeypatch, [pkg])

    with pytest.raises(RuntimeError, match="pacman -U failed"):
        makepkg_wrapper.install_built_packages(tmp_path)


def test_install_built_packages_drops_manifest_on_success(
    monkeypatch, _capture_run, tmp_path
):
    # a stale build-time manifest must be removed after a successful install so
    # a later unrelated build in the same dir can't read it (B9).
    manifest = tmp_path / makepkg_wrapper._BUILT_MANIFEST_NAME
    manifest.write_text("foo-1-1-x86_64.pkg.tar.zst\n", encoding="utf-8")
    pkg = Path("/pkgdest/foo-1-1-x86_64.pkg.tar.zst")
    _fake_artifacts(monkeypatch, [pkg])

    makepkg_wrapper.install_built_packages(tmp_path)

    assert not manifest.exists()


def test_install_built_packages_failure_names_artifacts(
        monkeypatch, _capture_run, tmp_path):
    """B7: the failure names what it tried to install — the exit code alone
    is undiagnosable after the fact."""
    _capture_run["rc"] = 1
    pkg = Path("/pkgdest/foo-1-1-x86_64.pkg.tar.zst")
    _fake_artifacts(monkeypatch, [pkg])

    with pytest.raises(RuntimeError, match="foo-1-1-x86_64"):
        makepkg_wrapper.install_built_packages(tmp_path)


def test_install_built_packages_interactive_failure_carries_captured_tail(
        monkeypatch, tmp_path):
    """3.3.0-B21 (supersedes B7's "went to the terminal" note): the install
    runs on a pty that tees into the run log, so the error carries pacman's
    last output, and still says a declined prompt exits 1."""
    from sysforge.primitives import pacman
    monkeypatch.setattr(pacman, "run_logged_transaction",
                        lambda cmd: (1, ["error: target not found: foo"]))
    pkg = Path("/pkgdest/foo-1-1-x86_64.pkg.tar.zst")
    _fake_artifacts(monkeypatch, [pkg])

    with pytest.raises(RuntimeError, match="declined") as ei:
        makepkg_wrapper.install_built_packages(tmp_path, noconfirm=False)
    assert "target not found: foo" in str(ei.value)


# --- Failure-tail selection (3.2.0-B14) -------------------------------------

from sysforge.primitives.makepkg_invoke import select_failure_tail  # noqa: E402


def test_failure_tail_anchors_on_the_last_error_block():
    """3.2.0-B14. mesa's PGO run emitted hundreds of `-Wbackend-plugin` skew
    warnings after ninja's `FAILED:` block, so a blind last-80 window held
    nothing but warnings and the real error never reached the log — the whole
    point of persisting a tail is post-hoc diagnosis without a -vvv re-run."""
    lines = (["FAILED: libmesa_rust_gen.rlib", "error[E0605]: non-primitive cast"]
             + [f"warning: hash mismatch {i} [-Wbackend-plugin]" for i in range(200)])
    tail = select_failure_tail(lines, limit=20)
    assert any("FAILED:" in ln for ln in tail), tail
    assert any("E0605" in ln for ln in tail), tail


def test_failure_tail_keeps_the_final_lines_too():
    """makepkg's own verdict (`==> ERROR: A failure occurred in build()`) is
    always last, and it names the failing phase — re-anchoring must not drop
    it."""
    lines = (["FAILED: target.o", "error: boom"]
             + [f"warning: {i}" for i in range(200)]
             + ["==> ERROR: A failure occurred in build()."])
    tail = select_failure_tail(lines, limit=20)
    assert any("FAILED:" in ln for ln in tail)
    assert any("A failure occurred" in ln for ln in tail)


def test_failure_tail_is_unchanged_when_the_error_is_already_in_window():
    """The common case must keep today's behaviour exactly: a contiguous last-N
    slice, no elision marker, no reordering."""
    lines = [f"line {i}" for i in range(50)] + ["FAILED: x", "error: boom"]
    tail = select_failure_tail(lines, limit=20)
    assert tail == lines[-20:]


def test_failure_tail_without_any_marker_falls_back_to_the_last_lines():
    lines = [f"line {i}" for i in range(100)]
    assert select_failure_tail(lines, limit=10) == lines[-10:]


def test_failure_tail_never_exceeds_the_limit():
    lines = (["FAILED: x"] + [f"warning: {i}" for i in range(500)]
             + ["==> ERROR: done"])
    assert len(select_failure_tail(lines, limit=30)) <= 30


def test_failure_tail_marks_the_elision():
    """A reader must be able to tell the two segments are not contiguous."""
    lines = (["FAILED: x", "error: boom"] + [f"warning: {i}" for i in range(200)]
             + ["==> ERROR: A failure occurred in build()."])
    tail = select_failure_tail(lines, limit=20)
    assert any("omitted" in ln for ln in tail), tail


def test_failure_tail_recognizes_the_common_markers():
    for marker in ("FAILED: x.o", "error: boom", "error[E0605]: cast",
                   "x.c:1:1: fatal error: no.h", "==> ERROR: build failed"):
        lines = [marker] + [f"warning: {i}" for i in range(100)]
        tail = select_failure_tail(lines, limit=10)
        assert any(marker in ln for ln in tail), marker


_PROFILE_WARN = ("LLVM Profile Warning: Unable to track new values: Running out "
                 "of static counters.")


def test_failure_tail_anchors_on_a_cmake_error():
    """4.0.0-B13: a failed configure says `CMake Error at …`, which no marker
    matched, so the window never re-anchored on it."""
    lines = (["-- Performing Test LLVM_LIBSTDCXX_MIN - Failed",
              "CMake Error at cmake/modules/CheckCompilerVersion.cmake:88 (message):",
              "  libstdc++ version must be at least 7.4."]
             + [f"[{i}/900] Building CXX object x{i}.o" for i in range(200)])
    tail = select_failure_tail(lines, limit=20)
    assert any("CMake Error" in ln for ln in tail), tail
    assert any("libstdc++ version" in ln for ln in tail), tail


def test_failure_tail_collapses_a_repeated_warning_flood():
    """4.0.0-B13, the 2026-11-21 Pass 1 shape: runs of one identical
    instrumented-clang warning, broken only by ninja progress lines, filled
    the whole window and pushed the configure's real error out of it."""
    lines = ["-- Looking for pthread_create in pthreads",
             "CMake Error at /usr/share/cmake/Modules/FindThreads.cmake:1 (message):",
             "  Could NOT find Threads (missing: Threads_FOUND)"]
    for step in range(12):
        lines += [_PROFILE_WARN] * 10 + [f"[{7700 + step}/10023] Building Opts.inc..."]
    lines += ["FAILED: [code=1] runtimes/runtimes-stamps/runtimes-configure",
              "ninja: build stopped: subcommand failed.",
              "==> ERROR: A failure occurred in build()."]
    tail = select_failure_tail(lines, limit=40)
    assert len(tail) <= 40
    assert any("Could NOT find Threads" in ln for ln in tail), tail
    assert any("FAILED:" in ln for ln in tail), tail
    # One line per run, carrying its count, never ten copies.
    warn_lines = [ln for ln in tail if _PROFILE_WARN in ln]
    assert warn_lines and all("repeated 10 times" in ln for ln in warn_lines)


def test_failure_tail_leaves_single_lines_alone():
    lines = ["a", "b", "a", "b"]
    assert select_failure_tail(lines, limit=80) == lines


def test_failure_tail_handles_short_input():
    assert select_failure_tail(["a", "b"], limit=80) == ["a", "b"]
    assert select_failure_tail([], limit=80) == []


def test_suffix_layer_stands_down_for_named_coexist_build():
    # The kernel stage names the final coexist pkgbase itself (linux-sysforge-fdo);
    # stacking -sysforge on it would yield linux-sysforge-fdo-sysforge.
    assert not makepkg_wrapper._suffix_layer_applies("autofdo_kernel", "linux-sysforge-fdo")
    assert not makepkg_wrapper._suffix_layer_applies(
        "propeller_kernel", "linux-mine-sysforge-propeller")


def test_suffix_layer_still_applies_without_explicit_target():
    assert makepkg_wrapper._suffix_layer_applies("autofdo_kernel", None)
    assert makepkg_wrapper._suffix_layer_applies("pgo", None)
    # Conflict-mode builds never take the explicit-target exemption.
    assert makepkg_wrapper._suffix_layer_applies("pgo", "whatever")
    assert not makepkg_wrapper._suffix_layer_applies(None, None)

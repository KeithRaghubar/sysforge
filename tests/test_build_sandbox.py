"""
test_build_sandbox.py — the opt-in build sandbox (3.1.0-F7)

Covers the four things that decide whether a sandboxed build is actually
isolated, plus the seam that swaps the argv:

  1. Policy resolution
     - defaults are off, with the documented chroot location
     - [security] keys read; per-profile override wins both ways
     - suppressed() forces host builds and restores the policy

  2. Preflight (refuse rather than silently downgrade)
     - missing makechrootpkg / missing chroot root / stale upstream stash
     - a non-canonical filename is admitted (the swap reconciles it)
     - clean pass when all of them hold

  3. Argv + conf derivation
     - makechrootpkg shape, no sudo prefix, no -p, flags after --
     - -c/-u honour the policy; -I seeds the run's own artifacts
     - container conf repoints the dest keys and re-exports the env-only keys
     - dest env is read from the emitted conf, unquoted

  4. The invocation seam
     - policy off  → plain `makepkg -p PKGBUILD`
     - policy on   → makechrootpkg, scratch conf written then removed
     - RLIMIT_AS cap dropped (it would cap the wrapper, not the build)
     - cpu_quota/mem_limit held on the devtools slice for the build only
       (3.5.0-B131), stale caps from a killed run cleared
     - session registry: dedupe, .sig skip, vanished files filtered

  5. Canonical-PKGBUILD swap (3.2.0-B1)
     - the patched sidecar occupies ./PKGBUILD for the build, and only for it
     - the checkout is restored on success, on failure, and on exception
     - a stale stash from an interrupted run is refused, never clobbered
"""
import io
import os
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from sysforge.primitives import build_sandbox as bs
from sysforge.primitives.build_throttle import BuildThrottle
from sysforge.primitives.makepkg_invoke import invoke_makepkg


@pytest.fixture(autouse=True)
def _clean_policy():
    """Every test starts from the default (host-build) policy and registry."""
    bs.reset_policy()
    bs.reset_session()
    yield
    bs.reset_policy()
    bs.reset_session()


@pytest.fixture(autouse=True)
def _no_host_foreign_or_provides():
    """Keep the resolver off this machine's real ``pacman -Qm``, local-DB
    provides and artifact .PKGINFO reads; tests that need any of them patch
    them explicitly. The pacman cache too: a test that wants a cached build
    patches ``get_pacman_cache_dirs`` to its own directory."""
    with patch("sysforge.primitives.pacman.get_foreign_packages", return_value={}), \
            patch("sysforge.primitives.pacman.get_pacman_cache_dirs", return_value=[]), \
            patch("sysforge.primitives.pacman.get_provider_map", return_value={}), \
            patch("sysforge.primitives.pacman.read_pkginfo_relations",
                  return_value={"depend": set(), "provides": set()}):
        yield


@pytest.fixture(autouse=True)
def _no_host_slice_dropins(tmp_path, monkeypatch):
    """Keep slice_limits' stale-cap probe off this machine's real
    /run/systemd/system.control, whose contents would otherwise decide
    whether a test escalates."""
    monkeypatch.setattr(bs, "_CONTROL_DIR", tmp_path / "system.control")


def _chroot(tmp_path: Path) -> Path:
    """A chroot dir that passes preflight (only <dir>/root must exist)."""
    root = tmp_path / "chroot" / "root"
    root.mkdir(parents=True, exist_ok=True)
    return tmp_path / "chroot"


def _policy(tmp_path: Path, **kw) -> bs.SandboxPolicy:
    return bs.SandboxPolicy(
        enabled=True, chroot_dir=_chroot(tmp_path),
        clean=kw.pop("clean", True), update=kw.pop("update", True),
    )


# ---------------------------------------------------------------------------
# 1. Policy resolution
# ---------------------------------------------------------------------------

def test_default_policy_is_off():
    pol = bs.resolve_sandbox({})
    assert pol.enabled is False
    assert pol.chroot_dir == Path(bs.DEFAULT_CHROOT_DIR).expanduser()


def test_unset_policy_is_permissive():
    """A library caller that never calls set_policy still builds on the host."""
    assert bs.get_policy().enabled is False


def test_policy_read_from_security_section(tmp_path):
    pol = bs.resolve_sandbox({
        "sandbox_builds": True,
        "sandbox_chroot_dir": str(tmp_path / "cr"),
        "sandbox_clean": False,
        "sandbox_update": False,
    })
    assert pol.enabled is True
    assert pol.chroot_dir == tmp_path / "cr"
    assert pol.clean is False and pol.update is False


def test_chroot_dir_tilde_expanded():
    pol = bs.resolve_sandbox({"sandbox_chroot_dir": "~/somewhere"})
    assert not str(pol.chroot_dir).startswith("~")


def test_profile_can_opt_in_over_global_off():
    pol = bs.resolve_sandbox({})
    assert bs.for_profile(pol, {"sandbox_builds": True}).enabled is True


def test_profile_can_opt_out_over_global_on():
    pol = bs.resolve_sandbox({"sandbox_builds": True})
    assert bs.for_profile(pol, {"sandbox_builds": False}).enabled is False


def test_profile_without_the_key_leaves_policy_alone():
    pol = bs.resolve_sandbox({"sandbox_builds": True})
    assert bs.for_profile(pol, {"CC": "clang"}).enabled is True
    assert bs.for_profile(pol, None).enabled is True


def test_suppressed_forces_host_build_and_restores(tmp_path):
    bs.set_policy(_policy(tmp_path))
    with bs.suppressed(True):
        assert bs.get_policy().enabled is False
    assert bs.get_policy().enabled is True


def test_suppressed_inactive_is_a_noop(tmp_path):
    bs.set_policy(_policy(tmp_path))
    with bs.suppressed(False):
        assert bs.get_policy().enabled is True


def test_suppressed_restores_on_exception(tmp_path):
    bs.set_policy(_policy(tmp_path))
    with pytest.raises(RuntimeError), bs.suppressed(True):
        raise RuntimeError("build failed")
    assert bs.get_policy().enabled is True


# ---------------------------------------------------------------------------
# 2. Preflight
# ---------------------------------------------------------------------------

def test_preflight_noop_when_disabled(tmp_path):
    # No chroot, no makechrootpkg — and no complaint, because nothing is
    # being isolated.
    bs.preflight(bs.SandboxPolicy(enabled=False), tmp_path / "PKGBUILD")


def test_preflight_requires_makechrootpkg(tmp_path):
    with patch("sysforge.primitives.build_sandbox.shutil.which", return_value=None):
        with pytest.raises(bs.SandboxUnavailable) as e:
            bs.preflight(_policy(tmp_path), tmp_path / "PKGBUILD")
    assert "devtools" in str(e.value)


def test_preflight_requires_chroot_root(tmp_path):
    pol = bs.SandboxPolicy(enabled=True, chroot_dir=tmp_path / "absent")
    with patch("sysforge.primitives.build_sandbox.shutil.which",
               return_value="/usr/bin/makechrootpkg"):
        with pytest.raises(bs.SandboxUnavailable) as e:
            bs.preflight(pol, tmp_path / "PKGBUILD")
    assert "mkarchroot" in str(e.value)


def test_preflight_admits_a_non_canonical_filename(tmp_path):
    """makechrootpkg reads pkgbase from ./PKGBUILD regardless of -p, but that
    is reconciled by the scoped swap (3.2.0-B1) rather than by refusing the
    build — sysforge never hands the seam the canonical name."""
    with patch("sysforge.primitives.build_sandbox.shutil.which",
               return_value="/usr/bin/makechrootpkg"):
        bs.preflight(_policy(tmp_path), tmp_path / "PKGBUILD-git")


def test_preflight_refuses_a_stale_upstream_stash(tmp_path):
    """An interrupted run's stash means the canonical name holds a *patched*
    file; swapping again would lose the upstream one for good."""
    (tmp_path / bs.UPSTREAM_STASH_NAME).write_text("# real upstream\n")
    with patch("sysforge.primitives.build_sandbox.shutil.which",
               return_value="/usr/bin/makechrootpkg"):
        with pytest.raises(bs.SandboxUnavailable) as e:
            bs.preflight(_policy(tmp_path), tmp_path / "PKGBUILD.sysforge")
    assert "interrupted" in str(e.value)


def test_preflight_passes_when_everything_is_in_place(tmp_path):
    with patch("sysforge.primitives.build_sandbox.shutil.which",
               return_value="/usr/bin/makechrootpkg"):
        bs.preflight(_policy(tmp_path), tmp_path / "PKGBUILD")


# ---------------------------------------------------------------------------
# 3. Argv + conf derivation
# ---------------------------------------------------------------------------

def test_build_argv_shape(tmp_path):
    argv = bs.build_argv(_policy(tmp_path), ["--noconfirm", "-C"],
                         conf_dir_name=".sysforge-chroot-abc")
    assert argv[0] == "makechrootpkg"
    assert argv[1:3] == ["-r", str(_chroot(tmp_path))]
    assert argv[3:5] == ["-l", "sysforge"]  # the named working copy (3.4.0-B3)
    assert "-c" in argv and "-u" in argv
    sep = argv.index("--")
    assert argv[sep + 1] == (
        "--config=/startdir/.sysforge-chroot-abc/.sysforge-chroot-makepkg.conf"
    )
    assert argv[sep + 2:] == ["--noconfirm", "-C"]


def test_build_argv_never_prefixes_sudo(tmp_path):
    """makechrootpkg escalates itself and would lose its preserved env
    (PKGDEST & co) if wrapped in a sudo of ours."""
    argv = bs.build_argv(_policy(tmp_path), [], conf_dir_name="d")
    assert "sudo" not in argv


def test_build_argv_never_passes_dash_p(tmp_path):
    argv = bs.build_argv(_policy(tmp_path), [], conf_dir_name="d")
    assert "-p" not in argv


def test_build_argv_honours_clean_and_update_off(tmp_path):
    argv = bs.build_argv(_policy(tmp_path, clean=False, update=False), [],
                         conf_dir_name="d")
    assert "-c" not in argv and "-u" not in argv


def test_build_argv_seeds_install_pkgs(tmp_path):
    a = tmp_path / "a-1-1-x86_64.pkg.tar.zst"
    b = tmp_path / "b-1-1-x86_64.pkg.tar.zst"
    argv = bs.build_argv(_policy(tmp_path), [], conf_dir_name="d",
                         install_pkgs=[a, b])
    assert argv.count("-I") == 2
    assert str(a) in argv and str(b) in argv
    # Seeds must precede the makepkg args separator.
    assert argv.index(str(b)) < argv.index("--")


def test_chroot_conf_repoints_dest_keys(tmp_path):
    conf = tmp_path / "makepkg.conf"
    conf.write_text('CFLAGS="-O2"\nPKGDEST="/home/u/packages"\nBUILDDIR="/home/u/builds"\n')
    text = bs.chroot_conf_text(conf)
    assert 'CFLAGS="-O2"' in text          # original body kept
    # Re-assigned after the body, so the container values win when sourced.
    for key, value in (("PKGDEST", "/pkgdest"), ("BUILDDIR", "/build"),
                       ("SRCDEST", "/srcdest"), ("LOGDEST", "/logdest"),
                       ("SRCPKGDEST", "/srcpkgdest")):
        assert text.index(f"{key}={value}") > text.index('CFLAGS="-O2"')


def test_chroot_conf_exports_env_only_keys(tmp_path):
    """CC/CXX are deliberately absent from the conf on the host path (they are
    delivered via the invocation env). Inside the container there is no
    invocation env, so the conf is the only channel left."""
    conf = tmp_path / "makepkg.conf"
    conf.write_text('CFLAGS="-O2"\n')
    text = bs.chroot_conf_text(conf, exports={"CC": "clang", "CXX": "clang++"})
    assert "export CC=clang" in text
    assert "export CXX=clang++" in text


def test_chroot_conf_quotes_export_values(tmp_path):
    conf = tmp_path / "makepkg.conf"
    conf.write_text("")
    text = bs.chroot_conf_text(conf, exports={"RUSTFLAGS": "-C target-cpu=native"})
    assert "export RUSTFLAGS='-C target-cpu=native'" in text


def test_chroot_conf_drops_host_specific_exports(tmp_path):
    """The user's shell is not a build input and must not cross the boundary."""
    conf = tmp_path / "makepkg.conf"
    conf.write_text("")
    text = bs.chroot_conf_text(conf, exports={
        "PATH": "/home/u/.local/bin", "HOME": "/home/u",
        "MAKEPKG_CONF": "/tmp/x.conf", "PKGDEST": "/home/u/packages",
        "CC": "gcc",
    })
    assert "export CC=gcc" in text
    for denied in ("PATH", "HOME", "MAKEPKG_CONF"):
        assert f"export {denied}=" not in text
    assert "export PKGDEST=" not in text
    assert "PKGDEST=/pkgdest" in text


# --- cargo's progress line under makepkg --log (3.5.0-B9) -------------------
#
# makechrootpkg always passes --log, and makepkg then runs build() with its
# stdout+stderr on a tee FIFO, so cargo never sees a terminal and draws no
# `Building [==> ] N/M` line. The conf is the channel that reaches it.

def test_chroot_conf_forces_cargo_progress_with_width(tmp_path):
    conf = tmp_path / "makepkg.conf"
    conf.write_text("")
    text = bs.chroot_conf_text(conf, progress_width=118)
    assert "export CARGO_TERM_PROGRESS_WHEN=always" in text
    # Cargo refuses `always` without a width when its stderr is not a tty.
    assert "export CARGO_TERM_PROGRESS_WIDTH=118" in text


def test_chroot_conf_leaves_cargo_progress_alone_by_default(tmp_path):
    conf = tmp_path / "makepkg.conf"
    conf.write_text("")
    assert "CARGO_TERM_PROGRESS" not in bs.chroot_conf_text(conf)


def test_chroot_conf_profile_cargo_progress_wins(tmp_path):
    conf = tmp_path / "makepkg.conf"
    conf.write_text("")
    text = bs.chroot_conf_text(
        conf, exports={"CARGO_TERM_PROGRESS_WHEN": "never"}, progress_width=118)
    assert "export CARGO_TERM_PROGRESS_WHEN=never" in text
    assert "CARGO_TERM_PROGRESS_WHEN=always" not in text
    assert "CARGO_TERM_PROGRESS_WIDTH" not in text


# --- host-only build accelerators (3.2.0-B2) -------------------------------
#
# The clean chroot is base-devel only. A BUILDENV naming ccache/distcc, or a
# RUSTC_WRAPPER naming sccache, points at host binaries that are not in there,
# and makepkg hard-errors before build() ever runs.


def test_chroot_conf_disables_host_only_buildenv(tmp_path):
    conf = tmp_path / "makepkg.conf"
    conf.write_text("BUILDENV=(!distcc color ccache !check !sign)\n")
    text = bs.chroot_conf_text(conf)
    tail = text[text.index("# --- sysforge build sandbox ---"):]
    assert "BUILDENV=(!distcc color !ccache !check !sign)" in tail


def test_chroot_conf_buildenv_preserves_unrelated_options(tmp_path):
    """Only the accelerators are touched: check/sign are policy, not tooling."""
    conf = tmp_path / "makepkg.conf"
    conf.write_text("BUILDENV=(distcc color ccache check sign)\n")
    text = bs.chroot_conf_text(conf)
    tail = text[text.index("# --- sysforge build sandbox ---"):]
    assert "BUILDENV=(!distcc color !ccache check sign)" in tail


def test_chroot_conf_buildenv_already_disabled_is_untouched(tmp_path):
    conf = tmp_path / "makepkg.conf"
    conf.write_text("BUILDENV=(!distcc color !ccache !check !sign)\n")
    text = bs.chroot_conf_text(conf)
    tail = text[text.index("# --- sysforge build sandbox ---"):]
    assert "BUILDENV=(!distcc color !ccache !check !sign)" in tail


def test_chroot_conf_omits_buildenv_when_the_conf_has_none(tmp_path):
    """No host BUILDENV to correct: makepkg's own default already disables
    both accelerators, so inventing a line here would be noise."""
    conf = tmp_path / "makepkg.conf"
    conf.write_text('CFLAGS="-O2"\n')
    text = bs.chroot_conf_text(conf)
    assert "BUILDENV=" not in text


def test_chroot_conf_drops_host_only_wrapper_exports(tmp_path):
    """RUSTC_WRAPPER=sccache would break every Rust build in the container
    exactly as BUILDENV's ccache breaks every C one."""
    conf = tmp_path / "makepkg.conf"
    conf.write_text("")
    text = bs.chroot_conf_text(conf, exports={
        "RUSTC_WRAPPER": "sccache", "CCACHE_DIR": "/home/u/.ccache",
        "SCCACHE_DIR": "/home/u/.cache/sccache", "RUSTFLAGS": "-C opt-level=3",
    })
    assert "export RUSTFLAGS=" in text
    for denied in ("RUSTC_WRAPPER", "CCACHE_DIR", "SCCACHE_DIR"):
        assert f"export {denied}=" not in text


def test_chroot_conf_drops_cargo_git_cli_fetch(tmp_path):
    """4.1.0-B14: the clean chroot has no git, so telling cargo to fetch with
    it fails every crate with a git dependency ("git is not available")
    unless the PKGBUILD happens to list git in makedepends."""
    conf = tmp_path / "makepkg.conf"
    conf.write_text("")
    text = bs.chroot_conf_text(conf, exports={
        "CARGO_NET_GIT_FETCH_WITH_CLI": "true", "RUSTFLAGS": "-C opt-level=3",
    })
    assert "export RUSTFLAGS=" in text
    assert "CARGO_NET_GIT_FETCH_WITH_CLI" not in text


def test_dest_env_from_conf_unquotes(tmp_path):
    conf = tmp_path / "makepkg.conf"
    conf.write_text('PKGDEST="/home/u/packages"\nLOGDEST="/home/u/logs"\n')
    env = bs.dest_env_from_conf(conf)
    assert env["PKGDEST"] == "/home/u/packages"
    assert env["LOGDEST"] == "/home/u/logs"
    # Absent keys stay absent — makechrootpkg then falls back to $PWD, which
    # is where the host path leaves them too.
    assert "SRCPKGDEST" not in env


def test_chroot_env_drops_makepkg_conf(tmp_path):
    assert "MAKEPKG_CONF" not in bs.chroot_env({"MAKEPKG_CONF": "/tmp/x", "LANG": "C"})
    assert bs.chroot_env({"LANG": "C"})["LANG"] == "C"


def test_mem_cap_does_not_apply_under_sandbox(tmp_path):
    assert bs.mem_cap_applies(bs.SandboxPolicy(enabled=False)) is True
    assert bs.mem_cap_applies(_policy(tmp_path)) is False


# -- slice_limits (3.5.0-B131) ----------------------------------------------
#
# arch-nspawn runs the container in a scope of its own under
# devtools-<user>.slice, so a cgroup ceiling only binds the build when it sits
# on that slice.

_SLICE = "devtools-me.slice"


def test_systemd_escape_matches_the_tool():
    assert bs._systemd_escape("keith") == "keith"
    assert bs._systemd_escape("a-b") == "a\\x2db"
    assert bs._systemd_escape(".x") == "\\x2ex"
    assert bs._systemd_escape("a.b_c:d") == "a.b_c:d"


def test_devtools_slice_names_the_invoking_user():
    """makechrootpkg re-execs under sudo, so arch-nspawn reads SUDO_USER: the
    user sysforge runs as, whatever the environment says."""
    with patch.object(bs.os, "geteuid", return_value=1000), \
            patch.object(bs.os, "getuid", return_value=1000), \
            patch.object(bs.pwd, "getpwuid",
                         return_value=MagicMock(pw_name="me")):
        assert bs.devtools_slice({"USER": "other"}) == "devtools-me.slice"


def test_devtools_slice_as_root_reads_sudo_user_then_user():
    with patch.object(bs.os, "geteuid", return_value=0):
        assert bs.devtools_slice({"SUDO_USER": "me", "USER": "root"}) == "devtools-me.slice"
        assert bs.devtools_slice({"USER": "root"}) == "devtools-root.slice"


def _slice_calls(tmp_path, throttle, *, body=None, policy=None, fail=False):
    calls = []

    def fake_priv(argv, **_kw):
        calls.append(argv[4:])
        if fail:
            raise RuntimeError("sudo: a password is required")

    with patch.object(bs, "run_privileged", side_effect=fake_priv), \
            patch.object(bs, "devtools_slice", return_value=_SLICE):
        with bs.slice_limits(policy or _policy(tmp_path), throttle, {}):
            if body:
                body()
    return calls


def test_slice_limits_apply_then_reset(tmp_path):
    calls = _slice_calls(tmp_path, BuildThrottle(cpu_quota="600%", mem_limit_bytes=1024))
    assert calls == [["CPUQuota=600%", "MemoryMax=1024"],
                     ["CPUQuota=", "MemoryMax=infinity"]]


def test_slice_limits_reset_only_what_they_set(tmp_path):
    calls = _slice_calls(tmp_path, BuildThrottle(mem_limit_bytes=1024))
    assert calls == [["MemoryMax=1024"], ["MemoryMax=infinity"]]


def test_slice_limits_reset_when_the_build_raises(tmp_path):
    calls = []
    with patch.object(bs, "run_privileged",
                      side_effect=lambda argv, **_kw: calls.append(argv[4:])), \
            patch.object(bs, "devtools_slice", return_value=_SLICE):
        with pytest.raises(OSError):
            with bs.slice_limits(_policy(tmp_path), BuildThrottle(cpu_quota="600%"), {}):
                raise OSError("pty blew up")
    assert calls == [["CPUQuota=600%"], ["CPUQuota="]]


def test_slice_limits_noop_without_ceilings_or_sandbox(tmp_path):
    assert _slice_calls(tmp_path, BuildThrottle(nice=19)) == []
    assert _slice_calls(tmp_path, BuildThrottle(cpu_quota="600%"),
                        policy=bs.SandboxPolicy(enabled=False)) == []


def test_slice_limits_failure_warns_and_builds_uncapped(tmp_path, capsys):
    """Throttling is best-effort: an unapplied cap is reported, never fatal,
    and there is nothing to reset afterwards."""
    ran = []
    calls = _slice_calls(tmp_path, BuildThrottle(cpu_quota="600%"),
                         body=lambda: ran.append(1), fail=True)
    assert ran == [1]
    assert calls == [["CPUQuota=600%"]]
    assert "devtools-me.slice" in capsys.readouterr().err


def _stale(tmp_path, key, value):
    d = tmp_path / "system.control" / f"{_SLICE}.d"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"50-{key}.conf").write_text(
        f"# This is a drop-in unit file extension, created via \"systemctl set-property\"\n"
        f"# or an equivalent operation. Do not edit.\n[Slice]\n{key}={value}\n")


def test_slice_limits_clear_a_cap_left_by_a_killed_run(tmp_path):
    """A run killed mid-build never reached its reset; the runtime drop-in it
    left would quietly cap every later uncapped sandboxed build."""
    _stale(tmp_path, "CPUQuota", "600%")
    _stale(tmp_path, "MemoryMax", "infinity")
    assert _slice_calls(tmp_path, BuildThrottle()) == [["CPUQuota="]]


def test_slice_limits_fold_a_stale_reset_into_the_apply(tmp_path):
    _stale(tmp_path, "CPUQuota", "600%")
    calls = _slice_calls(tmp_path, BuildThrottle(mem_limit_bytes=1024))
    assert calls == [["CPUQuota=", "MemoryMax=1024"], ["MemoryMax=infinity"]]


def test_slice_limits_ignore_a_reset_drop_in(tmp_path):
    _stale(tmp_path, "CPUQuota", "")
    _stale(tmp_path, "MemoryMax", "infinity")
    assert _slice_calls(tmp_path, BuildThrottle()) == []


# ---------------------------------------------------------------------------
# 4. Session artifact registry
# ---------------------------------------------------------------------------

def _artifact(tmp_path: Path, name: str) -> Path:
    p = tmp_path / name
    p.write_text("pkg")
    return p


def test_registry_dedupes_and_preserves_order(tmp_path):
    a = _artifact(tmp_path, "a-1-1-x86_64.pkg.tar.zst")
    b = _artifact(tmp_path, "b-1-1-x86_64.pkg.tar.zst")
    bs.register_artifacts([a, b])
    bs.register_artifacts([a])
    assert bs.install_args() == [a, b]


def test_registry_skips_signatures(tmp_path):
    a = _artifact(tmp_path, "a-1-1-x86_64.pkg.tar.zst")
    sig = _artifact(tmp_path, "a-1-1-x86_64.pkg.tar.zst.sig")
    bs.register_artifacts([a, sig])
    assert bs.install_args() == [a]


def test_registry_filters_vanished_artifacts(tmp_path):
    a = _artifact(tmp_path, "a-1-1-x86_64.pkg.tar.zst")
    bs.register_artifacts([a])
    a.unlink()
    assert bs.install_args() == []


def test_reset_session_clears_registry(tmp_path):
    bs.register_artifacts([_artifact(tmp_path, "a-1-1-x86_64.pkg.tar.zst")])
    bs.reset_session()
    assert bs.install_args() == []


# ---------------------------------------------------------------------------
# 5. The invocation seam
# ---------------------------------------------------------------------------

def _invoke(pkgbuild, conf, profile, *, events=None, **kwargs):
    """Run invoke_makepkg with the subprocess seams stubbed; return capture.

    ``events``, when given, gets ``"build"`` appended as makepkg runs, so a
    test can order other recorded calls around the build."""
    captured = {}

    def fake_pty(cmd, *, cwd, env, line_callback, forward_bytes,
                 preexec_fn=None, **_kw):
        if events is not None:
            events.append("build")
        captured["cmd"] = list(cmd)
        captured["env"] = dict(env)
        captured["preexec"] = preexec_fn
        captured["clip_cargo_frames"] = _kw.get("clip_cargo_frames", False)
        # Snapshot what exists in the build dir *during* the run, so the
        # scratch-conf lifetime is observable.
        captured["during"] = sorted(p.name for p in Path(cwd).iterdir())
        # What ./PKGBUILD actually held while makepkg ran: under the sandbox
        # that must be the *patched* sidecar's text, not the upstream file.
        _canonical = Path(cwd) / "PKGBUILD"
        captured["during_pkgbuild"] = (
            _canonical.read_text() if _canonical.exists() else None)
        confs = list(Path(cwd).glob(f"{bs.CHROOT_CONF_DIR_PREFIX}*/{bs.CHROOT_CONF_NAME}"))
        captured["chroot_conf"] = confs[0].read_text() if confs else None
        return 0

    def fake_popen(cmd, **kw):
        captured["cmd"] = list(cmd)
        captured["env"] = dict(kw.get("env") or {})
        m = MagicMock()
        m.wait.return_value = 0
        return m

    with patch.dict(os.environ, {"PATH": "/usr/bin", "HOME": "/root"}, clear=True), \
            patch("sysforge.primitives.makepkg_invoke.run_with_pty", side_effect=fake_pty), \
            patch("sysforge.primitives.makepkg_invoke.subprocess.Popen", side_effect=fake_popen), \
            patch("sysforge.primitives.build_sandbox.shutil.which",
                  return_value="/usr/bin/makechrootpkg"):
        invoke_makepkg(pkgbuild, conf, profile, **kwargs)
    return captured


def _pkg_and_conf(tmp_path: Path):
    src = tmp_path / "src"
    src.mkdir()
    pb = src / "PKGBUILD"
    pb.write_text("# fake\n")
    conf = tmp_path / "makepkg.conf"
    conf.write_text('CFLAGS="-O2"\nPKGDEST="%s"\n' % (tmp_path / "packages"))
    return pb, conf


def test_seam_runs_plain_makepkg_when_policy_off(tmp_path):
    pb, conf = _pkg_and_conf(tmp_path)
    cap = _invoke(pb, conf, {})
    assert cap["cmd"][:3] == ["makepkg", "-p", "PKGBUILD"]
    assert cap["env"]["MAKEPKG_CONF"] == str(conf)


def test_seam_runs_makechrootpkg_when_policy_on(tmp_path):
    pb, conf = _pkg_and_conf(tmp_path)
    bs.set_policy(_policy(tmp_path))
    cap = _invoke(pb, conf, {"makepkg_flags": ["--noconfirm"]})
    assert cap["cmd"][0] == "makechrootpkg"
    assert "--noconfirm" in cap["cmd"]
    assert "sudo" not in cap["cmd"]


def test_seam_exports_dest_env_for_makechrootpkg(tmp_path):
    """makechrootpkg moves artifacts back to $PKGDEST — without this the
    sandbox path would drop them somewhere _find_built_packages never looks."""
    pb, conf = _pkg_and_conf(tmp_path)
    bs.set_policy(_policy(tmp_path))
    cap = _invoke(pb, conf, {})
    assert cap["env"]["PKGDEST"] == str(tmp_path / "packages")
    assert "MAKEPKG_CONF" not in cap["env"]


def test_seam_forces_cargo_progress_when_forwarding_to_a_tty(tmp_path):
    """3.5.0-B9: the bar is only worth drawing when its bytes reach a terminal."""
    pb, conf = _pkg_and_conf(tmp_path)
    bs.set_policy(_policy(tmp_path))
    with patch("sysforge.primitives.makepkg_invoke.sys.stdout.isatty", return_value=True), \
            patch("sysforge.primitives.makepkg_invoke.shutil.get_terminal_size",
                  return_value=os.terminal_size((97, 30))):
        cap = _invoke(pb, conf, {})
    assert "export CARGO_TERM_PROGRESS_WHEN=always" in cap["chroot_conf"]
    assert "export CARGO_TERM_PROGRESS_WIDTH=97" in cap["chroot_conf"]
    # 3.5.0-B121: a fixed width is clipped to the live one as it is forwarded.
    assert cap["clip_cargo_frames"] is True


def test_seam_no_cargo_progress_when_output_is_piped(tmp_path):
    """`sysforge update | tee` keeps the stream free of \\r redraws."""
    pb, conf = _pkg_and_conf(tmp_path)
    bs.set_policy(_policy(tmp_path))
    with patch("sysforge.primitives.makepkg_invoke.sys.stdout.isatty", return_value=False):
        cap = _invoke(pb, conf, {})
    assert "CARGO_TERM_PROGRESS" not in cap["chroot_conf"]
    assert cap["clip_cargo_frames"] is False


def test_seam_writes_then_removes_the_scratch_conf(tmp_path):
    pb, conf = _pkg_and_conf(tmp_path)
    bs.set_policy(_policy(tmp_path))
    cap = _invoke(pb, conf, {})
    scratch = [n for n in cap["during"] if n.startswith(bs.CHROOT_CONF_DIR_PREFIX)]
    assert len(scratch) == 1, "container conf must exist while makepkg runs"
    assert cap["cmd"][cap["cmd"].index("--") + 1] == (
        f"--config=/startdir/{scratch[0]}/{bs.CHROOT_CONF_NAME}"
    )
    # ...and is gone afterwards: it lives in the user's checkout.
    assert [p.name for p in pb.parent.iterdir()] == ["PKGBUILD"]


def test_seam_scratch_conf_removed_when_build_fails(tmp_path):
    pb, conf = _pkg_and_conf(tmp_path)
    bs.set_policy(_policy(tmp_path))

    def boom(*_a, **_kw):
        raise OSError("pty blew up")

    with patch.dict(os.environ, {"PATH": "/usr/bin", "HOME": "/root"}, clear=True), \
            patch("sysforge.primitives.makepkg_invoke.run_with_pty", side_effect=boom), \
            patch("sysforge.primitives.build_sandbox.shutil.which",
                  return_value="/usr/bin/makechrootpkg"):
        with pytest.raises(OSError):
            invoke_makepkg(pb, conf, {})

    assert [p.name for p in pb.parent.iterdir()] == ["PKGBUILD"]


def test_seam_seeds_artifacts_built_this_run(tmp_path):
    pb, conf = _pkg_and_conf(tmp_path)
    dep = _artifact(tmp_path, "dep-1-1-x86_64.pkg.tar.zst")
    bs.register_artifacts([dep])
    bs.set_policy(_policy(tmp_path))
    with patch("sysforge.primitives.pacman.collect_builddeps", return_value=["dep"]), \
            patch("sysforge.primitives.pacman.get_all_package_depends", return_value={}):
        cap = _invoke(pb, conf, {})
    assert "-I" in cap["cmd"]
    assert str(dep) in cap["cmd"]


def test_seam_resolves_deps_before_the_canonical_swap(tmp_path):
    """3.2.0-B18: the resolver used to be handed the sidecar path *after* the
    swap had renamed it to ./PKGBUILD, so it read a missing file and injected
    nothing — mesa then linked the container's repo libLLVM."""
    pb, conf = _pkg_and_conf(tmp_path)
    sidecar = pb.parent / "PKGBUILD.sysforge"
    sidecar.write_text("# patched\n")
    dep = _artifact(tmp_path, "llvm-libs-22.1.8-2-x86_64.pkg.tar.zst")
    bs.set_policy(_policy(tmp_path))
    seen = []

    def fake_resolve(pkgbuild_path, **_kw):
        seen.append((Path(pkgbuild_path).name, Path(pkgbuild_path).read_text()))
        return [dep]

    with patch("sysforge.primitives.build_sandbox.resolve_dep_artifacts",
               side_effect=fake_resolve):
        cap = _invoke(sidecar, conf, {})

    assert seen == [("PKGBUILD.sysforge", "# patched\n")]
    assert str(dep) in cap["cmd"]


def test_seam_resolver_refusal_leaves_the_checkout_untouched(tmp_path):
    """3.2.0-B19 raises from the resolver; resolving before the swap and the
    scratch conf means there is nothing to undo when it does."""
    pb, conf = _pkg_and_conf(tmp_path)
    sidecar = pb.parent / "PKGBUILD.sysforge"
    sidecar.write_text("# patched\n")
    bs.set_policy(_policy(tmp_path))

    with patch("sysforge.primitives.build_sandbox.resolve_dep_artifacts",
               side_effect=bs.SandboxUnavailable("cannot resolve deps")):
        with pytest.raises(bs.SandboxUnavailable):
            _invoke(sidecar, conf, {})

    assert sorted(p.name for p in pb.parent.iterdir()) == [
        "PKGBUILD", "PKGBUILD.sysforge"]
    assert pb.read_text() == "# fake\n"


def test_seam_refuses_rather_than_downgrading(tmp_path):
    """No chroot → the build stops. Falling back to a host build would hand
    the user the exact exposure they opted out of."""
    pb, conf = _pkg_and_conf(tmp_path)
    bs.set_policy(bs.SandboxPolicy(enabled=True, chroot_dir=tmp_path / "absent"))
    with pytest.raises(bs.SandboxUnavailable):
        _invoke(pb, conf, {})


def test_seam_drops_rlimit_cap_under_sandbox(tmp_path):
    """RLIMIT_AS on the child would cap makechrootpkg, not the build; the
    slice carries the memory ceiling instead."""
    pb, conf = _pkg_and_conf(tmp_path)
    profile = {"mem_limit": "8G"}
    bs.set_policy(_policy(tmp_path))
    with patch("sysforge.primitives.makepkg_invoke.resolve_child_mem_cap",
               return_value=8 * 1024**3), \
            patch("sysforge.primitives.makepkg_invoke.make_child_preexec") as preexec, \
            patch("sysforge.primitives.build_sandbox.run_privileged"):
        _invoke(pb, conf, profile)
    preexec.assert_called_once_with(None)


def test_seam_caps_the_devtools_slice_around_the_build(tmp_path):
    """3.5.0-B131: the container runs in a scope arch-nspawn allocates under
    devtools-<user>.slice, outside any systemd-run --user scope wrapping
    makechrootpkg. The ceilings go on that slice, for the build only."""
    pb, conf = _pkg_and_conf(tmp_path)
    bs.set_policy(_policy(tmp_path))
    events = []
    with patch("sysforge.primitives.build_sandbox.run_privileged",
               side_effect=lambda argv, **_kw: events.append(argv)), \
            patch("sysforge.primitives.build_sandbox.devtools_slice",
                  return_value="devtools-me.slice"):
        cap = _invoke(pb, conf, {"cpu_quota": "600%", "mem_limit": "8G"},
                      events=events)
    assert "systemd-run" not in cap["cmd"]
    assert events == [
        ["systemctl", "set-property", "--runtime", "devtools-me.slice",
         "CPUQuota=600%", f"MemoryMax={8 * 1024**3}"],
        "build",
        ["systemctl", "set-property", "--runtime", "devtools-me.slice",
         "CPUQuota=", "MemoryMax=infinity"],
    ]


def test_seam_keeps_rlimit_cap_on_the_host_path(tmp_path):
    pb, conf = _pkg_and_conf(tmp_path)
    with patch("sysforge.primitives.makepkg_invoke.resolve_child_mem_cap",
               return_value=8 * 1024**3), \
            patch("sysforge.primitives.makepkg_invoke.make_child_preexec") as preexec:
        _invoke(pb, conf, {"mem_limit": "8G"})
    preexec.assert_called_once_with(8 * 1024**3)


def test_seam_honours_the_profile_override(tmp_path):
    """A profile opting out builds on the host even with the global on."""
    pb, conf = _pkg_and_conf(tmp_path)
    bs.set_policy(_policy(tmp_path))
    cap = _invoke(pb, conf, {"sandbox_builds": False})
    assert cap["cmd"][0] == "makepkg"


def test_seam_profile_opt_in_over_global_off(tmp_path):
    pb, conf = _pkg_and_conf(tmp_path)
    bs.set_policy(bs.SandboxPolicy(enabled=False, chroot_dir=_chroot(tmp_path)))
    cap = _invoke(pb, conf, {"sandbox_builds": True})
    assert cap["cmd"][0] == "makechrootpkg"


def test_seam_throttle_prefix_stays_outside_the_container(tmp_path):
    """nice/ionice must wrap makechrootpkg — inside, they would only bind the
    wrapper's own short-lived process."""
    pb, conf = _pkg_and_conf(tmp_path)
    bs.set_policy(_policy(tmp_path))
    with patch("sysforge.primitives.makepkg_invoke.wrapper_argv",
               return_value=["nice", "-n", "19"]):
        cap = _invoke(pb, conf, {})
    assert cap["cmd"][:4] == ["nice", "-n", "19", "makechrootpkg"]


# ---------------------------------------------------------------------------
# 5. Canonical-PKGBUILD swap (3.2.0-B1)
# ---------------------------------------------------------------------------
#
# sysforge never builds the upstream PKGBUILD: every route through
# makepkg_wrapper._run_build reassigns pkgbuild_path to the patched sidecar
# PKGBUILD.sysforge. makechrootpkg can only build a file named PKGBUILD, so
# without a swap the sandbox refused every package it was ever pointed at.


def _patched_pair(tmp_path: Path):
    """The realistic seam input: an upstream PKGBUILD *and* its sidecar."""
    src = tmp_path / "src"
    src.mkdir()
    (src / "PKGBUILD").write_text("# upstream\n")
    sidecar = src / "PKGBUILD.sysforge"
    sidecar.write_text("# patched by sysforge\n")
    conf = tmp_path / "makepkg.conf"
    conf.write_text('CFLAGS="-O2"\nPKGDEST="%s"\n' % (tmp_path / "packages"))
    return sidecar, conf


def test_canonical_swap_puts_the_sidecar_at_pkgbuild(tmp_path):
    sidecar, _ = _patched_pair(tmp_path)
    with bs.as_canonical_pkgbuild(sidecar) as canonical:
        assert canonical.name == "PKGBUILD"
        assert canonical.read_text() == "# patched by sysforge\n"
        assert not sidecar.exists()


def test_canonical_swap_restores_both_names(tmp_path):
    sidecar, _ = _patched_pair(tmp_path)
    before = sorted(p.name for p in sidecar.parent.iterdir())
    with bs.as_canonical_pkgbuild(sidecar):
        pass
    assert sorted(p.name for p in sidecar.parent.iterdir()) == before
    assert (sidecar.parent / "PKGBUILD").read_text() == "# upstream\n"
    assert sidecar.read_text() == "# patched by sysforge\n"


def test_canonical_swap_restores_on_exception(tmp_path):
    sidecar, _ = _patched_pair(tmp_path)
    with pytest.raises(RuntimeError), bs.as_canonical_pkgbuild(sidecar):
        raise RuntimeError("build blew up")
    assert (sidecar.parent / "PKGBUILD").read_text() == "# upstream\n"
    assert sidecar.read_text() == "# patched by sysforge\n"


def test_canonical_swap_is_a_noop_for_an_already_canonical_name(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    pb = src / "PKGBUILD"
    pb.write_text("# upstream\n")
    with bs.as_canonical_pkgbuild(pb) as canonical:
        assert canonical == pb
        assert [p.name for p in src.iterdir()] == ["PKGBUILD"]


def test_canonical_swap_without_an_upstream_sibling(tmp_path):
    """A sidecar whose upstream was already cleaned away still builds."""
    src = tmp_path / "src"
    src.mkdir()
    sidecar = src / "PKGBUILD.sysforge"
    sidecar.write_text("# patched\n")
    with bs.as_canonical_pkgbuild(sidecar) as canonical:
        assert canonical.read_text() == "# patched\n"
    assert [p.name for p in src.iterdir()] == ["PKGBUILD.sysforge"]


def test_canonical_swap_refuses_a_stale_stash(tmp_path):
    """An interrupted earlier run left the upstream stashed; clobbering it
    would destroy the user's checkout, so refuse instead."""
    sidecar, _ = _patched_pair(tmp_path)
    (sidecar.parent / bs.UPSTREAM_STASH_NAME).write_text("# real upstream\n")
    with pytest.raises(bs.SandboxUnavailable) as e:
        with bs.as_canonical_pkgbuild(sidecar):
            pass
    assert bs.UPSTREAM_STASH_NAME in str(e.value)


def test_preflight_accepts_the_patched_sidecar(tmp_path):
    """The regression: this is the only filename the real pipeline ever
    hands the seam, and preflight used to refuse it outright."""
    sidecar, _ = _patched_pair(tmp_path)
    with patch("sysforge.primitives.build_sandbox.shutil.which",
               return_value="/usr/bin/makechrootpkg"):
        bs.preflight(_policy(tmp_path), sidecar)


def test_seam_sandboxes_the_patched_sidecar(tmp_path):
    """End-to-end at the seam: the sandbox path must build the *patched*
    file, under the canonical name, and leave the checkout as it found it."""
    sidecar, conf = _patched_pair(tmp_path)
    bs.set_policy(_policy(tmp_path))
    cap = _invoke(sidecar, conf, {})
    assert cap["cmd"][0] == "makechrootpkg"
    assert "-p" not in cap["cmd"]
    # While makepkg ran, ./PKGBUILD was the patched text.
    assert cap["during_pkgbuild"] == "# patched by sysforge\n"
    assert sorted(p.name for p in sidecar.parent.iterdir()) == [
        "PKGBUILD", "PKGBUILD.sysforge"]
    assert (sidecar.parent / "PKGBUILD").read_text() == "# upstream\n"


def test_seam_restores_the_checkout_when_the_build_fails(tmp_path):
    sidecar, conf = _patched_pair(tmp_path)
    bs.set_policy(_policy(tmp_path))

    def boom(*_a, **_kw):
        raise OSError("pty blew up")

    with patch.dict(os.environ, {"PATH": "/usr/bin", "HOME": "/root"}, clear=True), \
            patch("sysforge.primitives.makepkg_invoke.run_with_pty", side_effect=boom), \
            patch("sysforge.primitives.build_sandbox.shutil.which",
                  return_value="/usr/bin/makechrootpkg"):
        with pytest.raises(OSError):
            invoke_makepkg(sidecar, conf, {})

    assert sorted(p.name for p in sidecar.parent.iterdir()) == [
        "PKGBUILD", "PKGBUILD.sysforge"]
    assert (sidecar.parent / "PKGBUILD").read_text() == "# upstream\n"


# ---------------------------------------------------------------------------
# Chroot toolchain provisioning (3.2.0-B4)
# ---------------------------------------------------------------------------


def _chroot_with(tmp_path: Path, *binaries: str) -> Path:
    """A chroot root whose /usr/bin holds exactly *binaries*."""
    bindir = tmp_path / "chroot" / "root" / "usr" / "bin"
    bindir.mkdir(parents=True, exist_ok=True)
    for name in binaries:
        (bindir / name).write_text("#!/bin/sh\n")
    return tmp_path / "chroot"


def test_missing_toolchain_flags_a_compiler_the_chroot_lacks(tmp_path):
    """The exact 3.2.0-B4 failure: the profile exports CC=clang and the
    base-devel chroot ships only gcc, so every C build dies in configure."""
    pol = bs.SandboxPolicy(enabled=True, chroot_dir=_chroot_with(tmp_path, "gcc", "g++"))
    missing = bs.missing_toolchain(pol, {"CC": "clang", "CXX": "clang++"})
    assert missing == {"clang": "clang", "clang++": "clang"}


def test_missing_toolchain_is_empty_when_the_chroot_has_them(tmp_path):
    pol = bs.SandboxPolicy(enabled=True, chroot_dir=_chroot_with(tmp_path, "gcc", "g++"))
    assert bs.missing_toolchain(pol, {"CC": "gcc", "CXX": "g++"}) == {}


def test_missing_toolchain_maps_the_llvm_binutils(tmp_path):
    """LD/AR/NM/RANLIB name binaries too, and they come from two more
    packages than the compiler does."""
    pol = bs.SandboxPolicy(enabled=True, chroot_dir=_chroot_with(tmp_path, "gcc"))
    missing = bs.missing_toolchain(pol, {
        "LD": "ld.lld", "AR": "llvm-ar", "NM": "llvm-nm", "RANLIB": "llvm-ranlib",
    })
    assert missing == {
        "ld.lld": "lld", "llvm-ar": "llvm", "llvm-nm": "llvm", "llvm-ranlib": "llvm",
    }


def test_missing_toolchain_ignores_non_toolchain_exports(tmp_path):
    """CFLAGS names flags, not a binary — only the binary-valued keys are
    checkable against the chroot's filesystem."""
    pol = bs.SandboxPolicy(enabled=True, chroot_dir=_chroot_with(tmp_path, "gcc"))
    assert bs.missing_toolchain(pol, {"CFLAGS": "-O3 -march=native"}) == {}


def test_missing_toolchain_takes_the_binary_out_of_a_wrapped_value(tmp_path):
    """CC='clang -m32' is a legal makepkg value; the binary is the first word."""
    pol = bs.SandboxPolicy(enabled=True, chroot_dir=_chroot_with(tmp_path, "gcc"))
    assert bs.missing_toolchain(pol, {"CC": "clang -m32"}) == {"clang": "clang"}


def test_missing_toolchain_resolves_an_absolute_value_inside_the_chroot(tmp_path):
    """An absolute CC is a path *in the container*, so it must be probed
    relative to the chroot root, never against the host filesystem."""
    pol = bs.SandboxPolicy(enabled=True, chroot_dir=_chroot_with(tmp_path, "clang"))
    assert bs.missing_toolchain(pol, {"CC": "/usr/bin/clang"}) == {}


def test_missing_toolchain_sees_the_linker_named_by_fuse_ld(tmp_path):
    """The exact 3.2.0-B6 failure: the profile picks its linker with
    ``LDFLAGS=-fuse-ld=lld`` and never sets ``LD``, so the binary probe saw
    only the compiler and the chroot got clang without lld — every build then
    died with ``clang: error: invalid linker name in argument '-fuse-ld=lld'``."""
    pol = bs.SandboxPolicy(enabled=True, chroot_dir=_chroot_with(tmp_path, "gcc"))
    missing = bs.missing_toolchain(pol, {
        "CC": "clang", "LDFLAGS": "-Wl,-O1 -fuse-ld=lld -Wl,--as-needed",
    })
    assert missing == {"clang": "clang", "ld.lld": "lld"}


def test_missing_toolchain_fuse_ld_is_satisfied_when_the_chroot_has_it(tmp_path):
    pol = bs.SandboxPolicy(enabled=True, chroot_dir=_chroot_with(tmp_path, "ld.lld"))
    assert bs.missing_toolchain(pol, {"LDFLAGS": "-fuse-ld=lld"}) == {}


def test_missing_toolchain_fuse_ld_maps_the_other_linkers(tmp_path):
    """``-fuse-ld=<name>`` makes the driver look for ``ld.<name>``, which is a
    different binary name than the value written in the flag."""
    pol = bs.SandboxPolicy(enabled=True, chroot_dir=_chroot_with(tmp_path, "gcc"))
    assert bs.missing_toolchain(pol, {"LDFLAGS": "-fuse-ld=mold"}) == {"ld.mold": "mold"}
    assert bs.missing_toolchain(pol, {"LDFLAGS": "-fuse-ld=gold"}) == {"ld.gold": "binutils"}


def test_missing_toolchain_reads_fuse_ld_out_of_the_compiler_flags_too(tmp_path):
    """``-fuse-ld`` is a driver flag, so it is equally legal in CFLAGS or
    CXXFLAGS; a profile that puts it there needs the same linker present."""
    pol = bs.SandboxPolicy(enabled=True, chroot_dir=_chroot_with(tmp_path, "gcc"))
    assert bs.missing_toolchain(pol, {"CFLAGS": "-O3 -fuse-ld=lld"}) == {"ld.lld": "lld"}
    assert bs.missing_toolchain(pol, {"CXXFLAGS": "-O3 -fuse-ld=lld"}) == {"ld.lld": "lld"}


def test_missing_toolchain_flag_values_still_carry_no_other_binary(tmp_path):
    """Only ``-fuse-ld`` names a binary; the rest of a flag string must stay
    invisible to the probe, or every ``-march`` value becomes a lookup."""
    pol = bs.SandboxPolicy(enabled=True, chroot_dir=_chroot_with(tmp_path, "gcc"))
    assert bs.missing_toolchain(pol, {"CFLAGS": "-march=native -O3 -flto=thin"}) == {}


def test_provision_toolchain_installs_the_fuse_ld_linker(tmp_path):
    pol = bs.SandboxPolicy(enabled=True, chroot_dir=_chroot_with(tmp_path, "gcc"))
    with patch("sysforge.primitives.build_sandbox.run_privileged") as run:
        bs.provision_toolchain(pol, {"CC": "clang", "LDFLAGS": "-fuse-ld=lld"})
    argv = run.call_args[0][0]
    assert argv[-2:] == ["clang", "lld"]


def test_provision_toolchain_installs_the_missing_packages_once(tmp_path):
    pol = bs.SandboxPolicy(enabled=True, chroot_dir=_chroot_with(tmp_path, "gcc"))
    with patch("sysforge.primitives.build_sandbox.run_privileged") as run:
        bs.provision_toolchain(pol, {"CC": "clang", "CXX": "clang++", "LD": "ld.lld"})
    argv = run.call_args[0][0]
    assert argv[0] == "arch-nspawn"
    assert str(pol.chroot_dir / "root") in argv
    # Deduplicated and deterministic: clang++ and clang are one package.
    assert argv[-2:] == ["clang", "lld"]
    assert "--noconfirm" in argv


def test_provision_toolchain_refreshes_the_chroot_databases(tmp_path):
    """The chroot's own sync databases age indefinitely: ``makechrootpkg -c``
    resets the working copy from ``root/`` but never re-syncs ``root/``. A bare
    ``pacman -S`` there resolves filenames from a months-old database, and
    every mirror 404s the rotated-off tarball, so the install fails on a chroot
    that is otherwise fine (3.2.0-B5)."""
    pol = bs.SandboxPolicy(enabled=True, chroot_dir=_chroot_with(tmp_path, "gcc"))
    with patch("sysforge.primitives.build_sandbox.run_privileged") as run:
        bs.provision_toolchain(pol, {"CC": "clang"})
    argv = run.call_args[0][0]
    assert "-Syu" in argv, f"expected a refreshing, full-upgrade install, got {argv}"


def test_provision_toolchain_never_partially_upgrades_the_chroot(tmp_path):
    """``-Sy`` would refresh the databases and then install a current package
    against months-old dependencies — the classic partial upgrade, which
    breaks the chroot rather than the build."""
    pol = bs.SandboxPolicy(enabled=True, chroot_dir=_chroot_with(tmp_path, "gcc"))
    with patch("sysforge.primitives.build_sandbox.run_privileged") as run:
        bs.provision_toolchain(pol, {"CC": "clang"})
    argv = run.call_args[0][0]
    assert "-Sy" not in argv
    assert "-S" not in argv


def test_provision_toolchain_is_a_noop_when_nothing_is_missing(tmp_path):
    pol = bs.SandboxPolicy(enabled=True, chroot_dir=_chroot_with(tmp_path, "gcc"))
    with patch("sysforge.primitives.build_sandbox.run_privileged") as run:
        bs.provision_toolchain(pol, {"CC": "gcc"})
    run.assert_not_called()


def test_provision_toolchain_noop_when_the_sandbox_is_off(tmp_path):
    pol = bs.SandboxPolicy(enabled=False, chroot_dir=_chroot_with(tmp_path, "gcc"))
    with patch("sysforge.primitives.build_sandbox.run_privileged") as run:
        bs.provision_toolchain(pol, {"CC": "clang"})
    run.assert_not_called()


def test_provision_toolchain_refuses_an_unmappable_binary(tmp_path):
    """No package known for it, so it cannot be installed — stop with an
    actionable message rather than spending the build to reach a cryptic
    'compiler cannot compile programs' several minutes in."""
    pol = bs.SandboxPolicy(enabled=True, chroot_dir=_chroot_with(tmp_path, "gcc"))
    with patch("sysforge.primitives.build_sandbox.run_privileged") as run:
        with pytest.raises(bs.SandboxUnavailable) as e:
            bs.provision_toolchain(pol, {"CC": "zapcc"})
    run.assert_not_called()
    assert "zapcc" in str(e.value)
    assert "arch-nspawn" in str(e.value)


def test_provision_toolchain_reports_a_failed_install(tmp_path):
    pol = bs.SandboxPolicy(enabled=True, chroot_dir=_chroot_with(tmp_path, "gcc"))
    with patch("sysforge.primitives.build_sandbox.run_privileged",
               side_effect=RuntimeError("boom")):
        with pytest.raises(bs.SandboxUnavailable) as e:
            bs.provision_toolchain(pol, {"CC": "clang"})
    assert "clang" in str(e.value)


def test_seam_installs_the_missing_toolchain_into_the_chroot(tmp_path):
    """End-to-end 3.2.0-B4: a clang profile against a gcc-only chroot
    provisions clang before makechrootpkg runs, instead of reaching a
    'compiler cannot compile programs' failure minutes into the build."""
    pb, conf = _pkg_and_conf(tmp_path)
    pol = _policy(tmp_path)
    (pol.chroot_dir / "root" / "usr" / "bin").mkdir(parents=True, exist_ok=True)
    (pol.chroot_dir / "root" / "usr" / "bin" / "gcc").write_text("#!/bin/sh\n")
    bs.set_policy(pol)

    def _install(argv, **_kw):
        # What the real `pacman -S clang` leaves behind: the audit (3.4.0-F2)
        # runs after provisioning and checks the chroot actually has them.
        for name in ("clang", "clang++"):
            (pol.chroot_dir / "root" / "usr" / "bin" / name).write_text("#!/bin/sh\n")

    with patch("sysforge.primitives.build_sandbox.run_privileged",
               side_effect=_install) as run:
        cap = _invoke(pb, conf, {}, extra_env={"CC": "clang", "CXX": "clang++"})

    argv = run.call_args[0][0]
    assert argv[0] == "arch-nspawn"
    assert argv[-1] == "clang"
    # ...and the build still ran, with the same toolchain in its container conf.
    assert cap["cmd"][0] == "makechrootpkg"


def test_seam_refuses_before_building_when_the_toolchain_cannot_be_installed(tmp_path):
    """The refusal must land *before* makechrootpkg is spawned — its whole
    value over the status quo is not paying for the build first."""
    pb, conf = _pkg_and_conf(tmp_path)
    pol = _policy(tmp_path)
    (pol.chroot_dir / "root" / "usr" / "bin").mkdir(parents=True, exist_ok=True)
    bs.set_policy(pol)

    with patch("sysforge.primitives.build_sandbox.run_privileged",
               side_effect=RuntimeError("no network")):
        with pytest.raises(bs.SandboxUnavailable):
            _invoke(pb, conf, {}, extra_env={"CC": "clang"})

    # The checkout is left exactly as it was found.
    assert [p.name for p in pb.parent.iterdir()] == ["PKGBUILD"]


# ---------------------------------------------------------------------------
# Dependency injection from build state (3.1.0-F9)
# ---------------------------------------------------------------------------
#
# The container resolves deps from the stock repos only, so a source-built dep
# that exists solely as an installed *host* package is `target not found` in
# there. These cover the resolver that seeds `-I` from build_state.toml.


def _dep_fixture(tmp_path: Path, *, pkgbuild_deps, installed, source_built, artifacts):
    """Build the four inputs the resolver reads, and return its kwargs.

    pkgbuild_deps  — the target's own depends, as collect_builddeps yields them
    installed      — {pkgname: (version, [deps])} for the host's local DB
    source_built   — pkgnames build_state records as not-from-pacman
    artifacts      — filenames to create in the PKGDEST archive
    """
    src = tmp_path / "src"
    src.mkdir(exist_ok=True)
    pb = src / "PKGBUILD"
    pb.write_text("# fake\n")

    dest = tmp_path / "pkgdest"
    dest.mkdir(exist_ok=True)
    for name in artifacts:
        (dest / name).write_text("")

    graph = {name: deps for name, (_v, deps) in installed.items()}
    versions = {name: v for name, (v, _d) in installed.items()}
    state = {name: {"build_mode": ("source_built" if name in source_built
                                   else "pacman")}
             for name in installed}

    return pb, dest, graph, versions, state


def _resolve(pb, dest, graph, versions, state, pkgbuild_deps):
    with patch("sysforge.primitives.pacman.collect_builddeps",
               return_value=pkgbuild_deps), \
         patch("sysforge.primitives.pacman.get_all_package_depends",
               return_value=graph), \
         patch("sysforge.primitives.pacman.get_installed_version",
               side_effect=lambda n: versions.get(n)), \
         patch("sysforge.primitives.build_sandbox._source_built_packages",
               return_value=state):
        return bs.resolve_dep_artifacts(pb, search_dir=dest, state_dir=None)


def test_resolver_injects_a_source_built_direct_dep(tmp_path):
    pb, dest, graph, versions, state = _dep_fixture(
        tmp_path,
        pkgbuild_deps=["libfoo"],
        installed={"libfoo": ("1.0.0-1", [])},
        source_built={"libfoo"},
        artifacts=["libfoo-1.0.0-1-x86_64.pkg.tar.zst"],
    )
    got = _resolve(pb, dest, graph, versions,
                   {"libfoo"}, ["libfoo"])
    assert [p.name for p in got] == ["libfoo-1.0.0-1-x86_64.pkg.tar.zst"]


def test_resolver_without_pkgdest_looks_where_the_dep_was_built(tmp_path):
    """4.0.1-B21: with PKGDEST unset, the resolver returned no dependency at all."""
    pb, dest, graph, versions, _ = _dep_fixture(
        tmp_path,
        pkgbuild_deps=["libfoo"],
        installed={"libfoo": ("1.0.0-1", [])},
        source_built={"libfoo"},
        artifacts=["libfoo-1.0.0-1-x86_64.pkg.tar.zst"],
    )
    art = dest / "libfoo-1.0.0-1-x86_64.pkg.tar.zst"
    with patch("sysforge.primitives.installed_artifacts.lookup", return_value=art):
        got = _resolve(pb, None, graph, versions, {"libfoo"}, ["libfoo"])
    assert got == [dest / "libfoo-1.0.0-1-x86_64.pkg.tar.zst"]


def test_resolver_skips_repo_packages(tmp_path):
    """A dep pacman installed is resolvable inside the container already;
    injecting it would copy the whole repo set into every build."""
    pb, dest, *_ = _dep_fixture(
        tmp_path,
        pkgbuild_deps=["zlib"],
        installed={"zlib": ("1.3-1", [])},
        source_built=set(),
        artifacts=["zlib-1.3-1-x86_64.pkg.tar.zst"],
    )
    got = _resolve(pb, dest, {"zlib": []}, {"zlib": "1.3-1"}, set(), ["zlib"])
    assert got == []


def test_resolver_walks_transitively(tmp_path):
    """build_state records no deps, so the host's local DB is the authority
    on what a source-built package itself needs."""
    pb, dest, *_ = _dep_fixture(
        tmp_path,
        pkgbuild_deps=["libfoo"],
        installed={},
        source_built=set(),
        artifacts=["libfoo-1.0.0-1-x86_64.pkg.tar.zst",
                   "libbar-2.0.0-1-x86_64.pkg.tar.zst"],
    )
    graph = {"libfoo": ["libbar>=2.0"], "libbar": []}
    versions = {"libfoo": "1.0.0-1", "libbar": "2.0.0-1"}
    got = _resolve(pb, dest, graph, versions, {"libfoo", "libbar"}, ["libfoo"])
    assert sorted(p.name for p in got) == [
        "libbar-2.0.0-1-x86_64.pkg.tar.zst",
        "libfoo-1.0.0-1-x86_64.pkg.tar.zst",
    ]


def test_resolver_survives_a_dependency_cycle(tmp_path):
    pb, dest, *_ = _dep_fixture(
        tmp_path, pkgbuild_deps=["a"], installed={}, source_built=set(),
        artifacts=["a-1-1-x86_64.pkg.tar.zst", "b-1-1-x86_64.pkg.tar.zst"],
    )
    graph = {"a": ["b"], "b": ["a"]}
    got = _resolve(pb, dest, graph, {"a": "1-1", "b": "1-1"}, {"a", "b"}, ["a"])
    assert sorted(p.name for p in got) == [
        "a-1-1-x86_64.pkg.tar.zst", "b-1-1-x86_64.pkg.tar.zst"]


def test_resolver_picks_the_installed_version_not_the_newest(tmp_path):
    """PKGDEST is a historical archive; the newest file there is very often
    a version the host does not run."""
    pb, dest, *_ = _dep_fixture(
        tmp_path, pkgbuild_deps=["libfoo"], installed={}, source_built=set(),
        artifacts=["libfoo-1.0.0-1-x86_64.pkg.tar.zst",
                   "libfoo-9.9.9-1-x86_64.pkg.tar.zst"],
    )
    got = _resolve(pb, dest, {"libfoo": []}, {"libfoo": "1.0.0-1"},
                   {"libfoo"}, ["libfoo"])
    assert [p.name for p in got] == ["libfoo-1.0.0-1-x86_64.pkg.tar.zst"]


def test_resolver_warns_and_continues_when_the_artifact_was_pruned(tmp_path, capsys):
    """A build-fidelity mismatch, not a security one — the container falls
    back to the repo version and the user is told which one and why."""
    pb, dest, *_ = _dep_fixture(
        tmp_path, pkgbuild_deps=["libfoo", "libbar"], installed={},
        source_built=set(), artifacts=["libbar-2.0.0-1-x86_64.pkg.tar.zst"],
    )
    got = _resolve(pb, dest, {"libfoo": [], "libbar": []},
                   {"libfoo": "1.0.0-1", "libbar": "2.0.0-1"},
                   {"libfoo", "libbar"}, ["libfoo", "libbar"])
    # The one that still exists is still injected.
    assert [p.name for p in got] == ["libbar-2.0.0-1-x86_64.pkg.tar.zst"]
    warned = capsys.readouterr().err
    assert "libfoo" in warned
    assert "1.0.0-1" in warned


def test_resolver_skips_a_dep_that_is_not_installed(tmp_path):
    pb, dest, *_ = _dep_fixture(
        tmp_path, pkgbuild_deps=["ghost"], installed={}, source_built=set(),
        artifacts=[],
    )
    assert _resolve(pb, dest, {}, {}, set(), ["ghost"]) == []


def test_resolver_refuses_when_the_pkgbuild_is_missing(tmp_path):
    """3.2.0-B19: a missing PKGBUILD used to read as "no source-built deps"."""
    with patch("sysforge.primitives.build_sandbox._source_built_packages",
               return_value={"llvm-libs"}):
        with pytest.raises(bs.SandboxUnavailable, match="does not exist"):
            bs.resolve_dep_artifacts(tmp_path / "PKGBUILD.sysforge",
                                     search_dir=tmp_path)


def test_resolver_refuses_when_deps_cannot_be_read(tmp_path):
    pb = tmp_path / "PKGBUILD"
    pb.write_text("# fake\n")
    with patch("sysforge.primitives.build_sandbox._source_built_packages",
               return_value={"llvm-libs"}), \
         patch("sysforge.primitives.pacman.collect_builddeps",
               side_effect=ValueError("unparseable")):
        with pytest.raises(bs.SandboxUnavailable, match="unparseable"):
            bs.resolve_dep_artifacts(pb, search_dir=tmp_path)


def test_resolver_refuses_when_the_local_db_cannot_be_read(tmp_path):
    pb = tmp_path / "PKGBUILD"
    pb.write_text("# fake\n")
    with patch("sysforge.primitives.build_sandbox._source_built_packages",
               return_value={"llvm-libs"}), \
         patch("sysforge.primitives.pacman.collect_builddeps",
               return_value=["llvm-libs"]), \
         patch("sysforge.primitives.pacman.get_all_package_depends",
               side_effect=OSError("db locked")):
        with pytest.raises(bs.SandboxUnavailable, match="db locked"):
            bs.resolve_dep_artifacts(pb, search_dir=tmp_path)


def test_resolver_reads_deps_strictly(tmp_path):
    pb = tmp_path / "PKGBUILD"
    pb.write_text("# fake\n")
    with patch("sysforge.primitives.build_sandbox._source_built_packages",
               return_value={"llvm-libs"}), \
         patch("sysforge.primitives.pacman.collect_builddeps",
               return_value=[]) as collect:
        assert bs.resolve_dep_artifacts(pb, search_dir=tmp_path) == []
    assert collect.call_args.kwargs == {"strict": True}


def test_resolver_without_source_built_packages_never_refuses(tmp_path):
    """Nothing to inject means nothing to lose: a stock host is unaffected."""
    with patch("sysforge.primitives.build_sandbox._source_built_packages",
               return_value=set()):
        assert bs.resolve_dep_artifacts(tmp_path / "missing",
                                        search_dir=tmp_path) == []


def test_install_args_unions_the_session_registry_over_the_resolver(tmp_path):
    """The run's own freshly-built artifact is newer than anything the store
    points at, so the registry wins and lands last."""
    bs.reset_session()
    fresh = tmp_path / "libfoo-2.0.0-1-x86_64.pkg.tar.zst"
    fresh.write_text("")
    bs.register_artifacts([fresh])
    stale = tmp_path / "libbar-1.0.0-1-x86_64.pkg.tar.zst"
    stale.write_text("")
    pb = tmp_path / "PKGBUILD"
    pb.write_text("# fake\n")

    with patch("sysforge.primitives.build_sandbox.resolve_dep_artifacts",
               return_value=[stale, fresh]), \
            patch("sysforge.primitives.pacman.collect_builddeps",
                  return_value=["libfoo", "libbar"]), \
            patch("sysforge.primitives.pacman.get_all_package_depends", return_value={}):
        got = bs.install_args(pb, search_dir=tmp_path)

    assert got == [stale, fresh]
    assert got.count(fresh) == 1


def test_install_args_without_a_pkgbuild_is_the_session_registry_only(tmp_path):
    """Back-compatible: the resolver is opt-in per call site."""
    bs.reset_session()
    fresh = tmp_path / "libfoo-2.0.0-1-x86_64.pkg.tar.zst"
    fresh.write_text("")
    bs.register_artifacts([fresh])
    assert bs.install_args() == [fresh]


def _session_world(tmp_path, relations):
    """Register one artifact per *relations* key; return {pkgname: path}."""
    bs.reset_session()
    arts = {}
    for name in relations:
        arts[name] = _artifact(tmp_path, f"{name}-1.0-1-x86_64.pkg.tar")
    bs.register_artifacts(arts.values())
    return arts


def _relations_of(relations, arts):
    by_path = {arts[n]: rel for n, rel in relations.items()}
    return lambda path: {"depend": set(by_path[path].get("depend", ())),
                         "provides": set(by_path[path].get("provides", ()))}


def test_install_args_seeds_only_session_artifacts_in_the_target_closure(tmp_path):
    """2026-10-10: every artifact built this run went into every later
    container's ``pacman -U``. One the container could not install
    (pop-shell-plugin-system76-power-git, whose system76-power is nowhere)
    failed that whole transaction — makechrootpkg carries on regardless — so
    the repo LLVM rust needs never landed and cosmic-app-library-git's rustc
    died on the host libLLVM."""
    relations = {"libfoo": {}, "plugin-git": {"depend": ["system76-power"]}}
    arts = _session_world(tmp_path, relations)
    pb = tmp_path / "PKGBUILD"
    pb.write_text("# fake\n")
    with patch("sysforge.primitives.pacman.collect_builddeps", return_value=["libfoo"]), \
            patch("sysforge.primitives.pacman.get_all_package_depends", return_value={}), \
            patch("sysforge.primitives.pacman.read_pkginfo_relations",
                  side_effect=_relations_of(relations, arts)):
        out = bs.install_args(pb, search_dir=tmp_path)
    assert out == [arts["libfoo"]]


def test_install_args_walks_a_session_artifact_s_own_depends(tmp_path):
    """Batch mode installs on the host only after the batch, so a dep that is
    new this run has no edges in the host's local DB — its .PKGINFO does."""
    relations = {"app-lib": {"depend": ["new-dep"]}, "new-dep": {}, "other": {}}
    arts = _session_world(tmp_path, relations)
    pb = tmp_path / "PKGBUILD"
    pb.write_text("# fake\n")
    with patch("sysforge.primitives.pacman.collect_builddeps", return_value=["app-lib"]), \
            patch("sysforge.primitives.pacman.get_all_package_depends",
                  return_value={"app-lib": []}), \
            patch("sysforge.primitives.pacman.read_pkginfo_relations",
                  side_effect=_relations_of(relations, arts)):
        out = bs.install_args(pb, search_dir=tmp_path)
    assert out == [arts["app-lib"], arts["new-dep"]]


def test_install_args_resolves_session_artifacts_through_provides(tmp_path):
    relations = {"vulkan-headers-git": {"provides": ["vulkan-headers"]}, "other": {}}
    arts = _session_world(tmp_path, relations)
    pb = tmp_path / "PKGBUILD"
    pb.write_text("# fake\n")
    with patch("sysforge.primitives.pacman.collect_builddeps",
               return_value=["vulkan-headers"]), \
            patch("sysforge.primitives.pacman.get_all_package_depends", return_value={}), \
            patch("sysforge.primitives.pacman.read_pkginfo_relations",
                  side_effect=_relations_of(relations, arts)):
        out = bs.install_args(pb, search_dir=tmp_path)
    assert out == [arts["vulkan-headers-git"]]


def _pol(chroot: Path) -> "bs.SandboxPolicy":
    return bs.SandboxPolicy(enabled=True, chroot_dir=chroot)


def _conf_with(tmp_path: Path, body: str) -> Path:
    conf = tmp_path / "makepkg.conf"
    conf.write_text(body)
    return conf


def test_missing_toolchain_reads_fuse_ld_out_of_the_emitted_conf(tmp_path):
    """The exact 3.2.0-B7 failure. ``LDFLAGS`` never travels in the export
    dict — the profile delivers it in the makepkg conf body that
    ``chroot_conf_text`` copies wholesale — so a probe that consults only
    ``exports`` is asking the one dict that cannot hold the answer, and the
    container gets clang with no linker behind it."""
    pol = bs.SandboxPolicy(enabled=True, chroot_dir=_chroot_with(tmp_path, "gcc"))
    conf = _conf_with(tmp_path, 'LDFLAGS="-Wl,-O1 -Wl,--as-needed -fuse-ld=lld"\n')
    missing = bs.missing_toolchain(pol, {"CC": "clang"}, conf_path=conf)
    assert missing == {"clang": "clang", "ld.lld": "lld"}


def test_missing_toolchain_conf_flag_values_are_unquoted(tmp_path):
    """``parse_system_makepkg_conf`` returns the value verbatim, quotes and
    all, so a naive ``\\S+`` capture yields ``lld"`` and maps to no package."""
    pol = bs.SandboxPolicy(enabled=True, chroot_dir=_chroot_with(tmp_path, "gcc"))
    for body in ('LDFLAGS="-fuse-ld=lld"\n', "LDFLAGS='-fuse-ld=lld'\n",
                 "LDFLAGS=-fuse-ld=lld\n"):
        conf = _conf_with(tmp_path, body)
        assert bs.missing_toolchain(pol, {}, conf_path=conf) == {"ld.lld": "lld"}


def test_missing_toolchain_conf_compiler_flags_carry_fuse_ld_too(tmp_path):
    pol = bs.SandboxPolicy(enabled=True, chroot_dir=_chroot_with(tmp_path, "gcc"))
    conf = _conf_with(tmp_path, 'CFLAGS="-O3 -fuse-ld=mold"\n')
    assert bs.missing_toolchain(pol, {}, conf_path=conf) == {"ld.mold": "mold"}


def test_missing_toolchain_conf_is_satisfied_when_the_chroot_has_it(tmp_path):
    pol = bs.SandboxPolicy(enabled=True,
                           chroot_dir=_chroot_with(tmp_path, "gcc", "ld.lld"))
    conf = _conf_with(tmp_path, 'LDFLAGS="-fuse-ld=lld"\n')
    assert bs.missing_toolchain(pol, {}, conf_path=conf) == {}


def test_missing_toolchain_without_a_conf_is_unchanged(tmp_path):
    """conf_path is optional: every existing caller and test passes none."""
    pol = bs.SandboxPolicy(enabled=True, chroot_dir=_chroot_with(tmp_path, "gcc"))
    assert bs.missing_toolchain(pol, {"CC": "clang"}) == {"clang": "clang"}


def test_missing_toolchain_conf_other_flags_name_no_binary(tmp_path):
    pol = bs.SandboxPolicy(enabled=True, chroot_dir=_chroot_with(tmp_path, "gcc"))
    conf = _conf_with(tmp_path, 'CFLAGS="-march=native -O3 -flto=thin"\n')
    assert bs.missing_toolchain(pol, {}, conf_path=conf) == {}


def test_provision_toolchain_installs_the_conf_named_linker(tmp_path):
    """End of the B7 chain: the conf-sourced linker must reach pacman."""
    pol = bs.SandboxPolicy(enabled=True, chroot_dir=_chroot_with(tmp_path, "gcc"))
    conf = _conf_with(tmp_path, 'LDFLAGS="-fuse-ld=lld"\n')
    with patch("sysforge.primitives.build_sandbox.run_privileged") as run:
        bs.provision_toolchain(pol, {"CC": "clang"}, conf_path=conf)
    argv = run.call_args[0][0]
    assert argv[-2:] == ["clang", "lld"]


def test_host_profile_data_finds_the_referenced_profdata(tmp_path):
    """The exact 3.2.0-B10 failure. The PGO stage injects
    ``-fprofile-use=/var/cache/sysforge/pgo/mesa/mesa.profdata`` into the
    flags, that path exists only on the host, and clang treats an unreadable
    profile as a hard error — which meson reports as ``Compiler clang cannot
    compile programs``, indistinguishable from having no compiler at all."""
    prof = tmp_path / "store" / "mesa.profdata"
    prof.parent.mkdir(parents=True)
    prof.write_bytes(b"profile")
    conf = _conf_with(tmp_path, f'CFLAGS="-O3 -fprofile-use={prof}"\n')
    assert bs.host_profile_data(None, conf_path=conf) == [prof]


def test_host_profile_data_ignores_a_path_absent_on_the_host(tmp_path):
    """Nothing to copy, and the host build would fail identically — so the
    sandbox must not invent a distinct failure mode for it."""
    conf = _conf_with(tmp_path, 'CFLAGS="-fprofile-use=/nowhere/x.profdata"\n')
    assert bs.host_profile_data(None, conf_path=conf) == []


def test_host_profile_data_covers_the_other_use_flags(tmp_path):
    prof = tmp_path / "p.profdata"
    prof.write_bytes(b"p")
    for flag in ("-fprofile-use", "-fprofile-instr-use", "-fprofile-sample-use"):
        conf = _conf_with(tmp_path, f'CFLAGS="{flag}={prof}"\n')
        assert bs.host_profile_data(None, conf_path=conf) == [prof], flag


def test_host_profile_data_ignores_generate_flags(tmp_path):
    """``-fprofile-generate`` names an output directory, not an input file:
    there is nothing to copy in, and a run that writes profiles inside a
    container that is then torn down is a separate problem."""
    d = tmp_path / "gen"
    d.mkdir()
    conf = _conf_with(tmp_path, f'CFLAGS="-fprofile-generate={d}"\n')
    assert bs.host_profile_data(None, conf_path=conf) == []


def test_host_profile_data_reads_the_exports_too(tmp_path):
    prof = tmp_path / "p.profdata"
    prof.write_bytes(b"p")
    assert bs.host_profile_data({"CFLAGS": f"-fprofile-use={prof}"}) == [prof]


def test_host_profile_data_deduplicates_across_the_flag_vars(tmp_path):
    """makepkg_conf injects the same token into CFLAGS, CXXFLAGS and LDFLAGS,
    so the naive read yields the file three times."""
    prof = tmp_path / "p.profdata"
    prof.write_bytes(b"p")
    conf = _conf_with(tmp_path, "".join(
        f'{k}="-fprofile-use={prof}"\n' for k in ("CFLAGS", "CXXFLAGS", "LDFLAGS")))
    assert bs.host_profile_data(None, conf_path=conf) == [prof]


def test_provision_profile_data_mirrors_at_the_same_absolute_path(tmp_path):
    """Materialized at the *same* absolute path inside the chroot, so the
    path already baked into the flags resolves in the container and nothing
    has to rewrite them on the way in."""
    chroot = _chroot_with(tmp_path, "clang")
    prof = tmp_path / "store" / "mesa.profdata"
    prof.parent.mkdir(parents=True)
    prof.write_bytes(b"profile-bytes")
    conf = _conf_with(tmp_path, f'CFLAGS="-fprofile-use={prof}"\n')
    with patch("sysforge.primitives.build_sandbox.run_privileged") as run:
        bs.provision_profile_data(_pol(chroot), None, conf_path=conf)
    argv = run.call_args[0][0]
    assert argv[0] == "install"
    assert argv[-2] == str(prof)
    assert argv[-1] == str(chroot / "root" / str(prof).lstrip("/"))
    # World-readable: the container builds as builduser, not as this uid.
    assert "-Dm644" in argv


def test_provision_profile_data_copies_unconditionally(tmp_path):
    """The store is rewritten by every ``--pgo=use`` merge, so an existing
    mirror is not evidence of a current one — skipping on presence would pin
    the container to whatever profile the last build happened to leave."""
    chroot = _chroot_with(tmp_path, "clang")
    prof = tmp_path / "p.profdata"
    prof.write_bytes(b"new")
    mirror = chroot / "root" / str(prof).lstrip("/")
    mirror.parent.mkdir(parents=True)
    mirror.write_bytes(b"old")
    conf = _conf_with(tmp_path, f'CFLAGS="-fprofile-use={prof}"\n')
    with patch("sysforge.primitives.build_sandbox.run_privileged") as run:
        bs.provision_profile_data(_pol(chroot), None, conf_path=conf)
    assert run.called


def test_provision_profile_data_is_a_noop_when_disabled(tmp_path):
    pol = bs.SandboxPolicy(enabled=False, chroot_dir=_chroot_with(tmp_path, "clang"))
    prof = tmp_path / "p.profdata"
    prof.write_bytes(b"p")
    conf = _conf_with(tmp_path, f'CFLAGS="-fprofile-use={prof}"\n')
    with patch("sysforge.primitives.build_sandbox.run_privileged") as run:
        bs.provision_profile_data(pol, None, conf_path=conf)
    assert not run.called


def test_provision_profile_data_does_not_run_with_nothing_to_mirror(tmp_path):
    chroot = _chroot_with(tmp_path, "clang")
    conf = _conf_with(tmp_path, 'CFLAGS="-march=native -O3"\n')
    with patch("sysforge.primitives.build_sandbox.run_privileged") as run:
        bs.provision_profile_data(_pol(chroot), None, conf_path=conf)
    assert not run.called


def test_provision_profile_data_failure_is_a_hard_stop(tmp_path):
    """Continuing would hand clang a flag naming a file that is still absent,
    which is the cryptic ``cannot compile programs`` this fix exists to
    remove — and silently dropping the flag would build a non-PGO package
    under a PGO profile, the downgrade the sandbox refuses on principle."""
    chroot = _chroot_with(tmp_path, "clang")
    prof = tmp_path / "p.profdata"
    prof.write_bytes(b"p")
    conf = _conf_with(tmp_path, f'CFLAGS="-fprofile-use={prof}"\n')
    with patch("sysforge.primitives.build_sandbox.run_privileged",
               side_effect=OSError("boom")):
        with pytest.raises(bs.SandboxUnavailable) as e:
            bs.provision_profile_data(_pol(chroot), None, conf_path=conf)
    assert "p.profdata" in str(e.value)


# ---------------------------------------------------------------------------
# 3.2.0-B12 — a profile-generate build cannot keep its profiles in the sandbox
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("flag", [
    "-fprofile-generate", "-fprofile-instr-generate", "-fcs-profile-generate",
])
def test_refuse_profile_generate_rejects_the_generate_family(tmp_path, flag):
    """makechrootpkg -c discards the container's writes, so the .profraw a
    generate build writes there is gone before anything can merge it. Refuse
    rather than succeed silently with no profile."""
    conf = _conf_with(tmp_path, f'CFLAGS="-O2 {flag}=/var/cache/sysforge/pgo/mesa"\n')
    with pytest.raises(bs.SandboxUnavailable, match="--pgo=record"):
        bs.refuse_profile_generate(_pol(tmp_path), None, conf_path=conf)


def test_refuse_profile_generate_reads_the_exports_too(tmp_path):
    with pytest.raises(bs.SandboxUnavailable):
        bs.refuse_profile_generate(
            _pol(tmp_path), {"CFLAGS": "-fprofile-generate=/x"},
        )


def test_refuse_profile_generate_allows_profile_use(tmp_path):
    prof = tmp_path / "p.profdata"
    prof.write_bytes(b"p")
    conf = _conf_with(tmp_path, f'CFLAGS="-fprofile-use={prof}"\n')
    bs.refuse_profile_generate(_pol(tmp_path), None, conf_path=conf)


def test_refuse_profile_generate_is_a_noop_when_disabled(tmp_path):
    conf = _conf_with(tmp_path, 'CFLAGS="-fprofile-generate=/x"\n')
    pol = bs.SandboxPolicy(enabled=False, chroot_dir=tmp_path)
    bs.refuse_profile_generate(pol, None, conf_path=conf)


def test_seam_refuses_a_generate_build_before_makechrootpkg_runs(tmp_path):
    pb, conf = _pkg_and_conf(tmp_path)
    conf.write_text(conf.read_text() + 'CFLAGS="-fprofile-generate=/var/cache/x"\n')
    bs.set_policy(_policy(tmp_path))
    with pytest.raises(bs.SandboxUnavailable, match="profile-generate"):
        _invoke(pb, conf, {})


# ---------------------------------------------------------------------------
# 8. Container-conf audit (3.4.0-F2)
# ---------------------------------------------------------------------------

def _audit_root(tmp_path, binaries=("gcc", "g++", "curl"), files=()):
    chroot = _chroot_with(tmp_path, *binaries)
    for rel in files:
        p = chroot / "root" / rel.lstrip("/")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x")
    return bs.SandboxPolicy(enabled=True, chroot_dir=chroot)


def _final(body: str) -> str:
    """A container conf as chroot_conf_text emits it: body, then the overrides."""
    return body + "\n# --- sysforge build sandbox ---\n" + "\n".join(
        f"{k}={v}" for k, v in bs._CHROOT_DEST_KEYS.items()) + "\n"


_STOCK_BODY = (
    "DLAGENTS=('file::/usr/bin/curl -qgC - -o %o %u'\n"
    "          'https::/usr/bin/curl -qgb \"\" -fLC - --retry 3 -o %o %u')\n"
    'CFLAGS="-march=x86-64 -O2 -pipe -fno-plt"\n'
    'LDFLAGS="-Wl,-O1 -Wl,--sort-common -Wl,-z,relro"\n'
    'DEBUG_CFLAGS="-g -ffile-prefix-map=$srcdir=${DBGSRCDIR:-/usr/src/debug}/${pkgbase}"\n'
    "BUILDENV=(!distcc color !ccache check !sign)\n"
    'DBGSRCDIR="/usr/src/debug"\n'
    "MAN_DIRS=({usr{,/local}{,/share},opt/*}/{man,info})\n"
    'PKGDEST="/home/user/packages"\n'
)


def test_audit_passes_the_stock_conf_shape(tmp_path):
    """Review Focus 1: the shape every real conf has must not refuse."""
    bs.audit_chroot_conf(_final(_STOCK_BODY), _audit_root(tmp_path))


def test_audit_passes_a_clean_llvm_conf(tmp_path):
    pol = _audit_root(tmp_path, binaries=("clang", "clang++", "ld.lld", "curl"))
    text = _final(_STOCK_BODY + 'LDFLAGS="-Wl,-O1 -fuse-ld=lld"\n') + \
        "export CC=clang\nexport CXX=clang++\n"
    bs.audit_chroot_conf(text, pol)


def test_audit_passes_a_clean_gcc_conf(tmp_path):
    text = _final(_STOCK_BODY) + "export CC=gcc\nexport CXX=g++\n"
    bs.audit_chroot_conf(text, _audit_root(tmp_path))


def test_audit_judges_the_final_assignment_only(tmp_path):
    """The host PKGDEST in the copied body is superseded by /pkgdest."""
    bs.audit_chroot_conf(_final('PKGDEST="/home/user/packages"\n'), _audit_root(tmp_path))


def test_audit_refuses_b2_ccache_buildenv(tmp_path):
    text = _final("BUILDENV=(!distcc color ccache check !sign)\n")
    with pytest.raises(bs.SandboxUnavailable, match="ccache.*_HOST_ONLY_BUILDENV"):
        bs.audit_chroot_conf(text, _audit_root(tmp_path))


def test_audit_refuses_b2_rustc_wrapper_export(tmp_path):
    text = _final("") + "export RUSTC_WRAPPER=sccache\n"
    with pytest.raises(bs.SandboxUnavailable, match="RUSTC_WRAPPER.*_ENV_EXPORT_DENY"):
        bs.audit_chroot_conf(text, _audit_root(tmp_path))


def test_audit_refuses_b4_missing_compiler(tmp_path):
    text = _final("") + "export CC=clang\n"
    with pytest.raises(bs.SandboxUnavailable, match="CC=clang.*_TOOLCHAIN_PACKAGE"):
        bs.audit_chroot_conf(text, _audit_root(tmp_path))


@pytest.mark.parametrize("key", ["LDFLAGS", "CFLAGS"])
def test_audit_refuses_b6_b7_missing_fuse_ld_linker(tmp_path, key):
    text = _final(f'{key}="-O2 -fuse-ld=lld"\n')
    with pytest.raises(bs.SandboxUnavailable, match="ld.lld.*_TOOLCHAIN_PACKAGE"):
        bs.audit_chroot_conf(text, _audit_root(tmp_path))


def test_audit_refuses_b10_unmirrored_profile(tmp_path):
    text = _final('CFLAGS="-O2 -fprofile-use=/var/cache/sysforge/pgo/mesa/mesa.profdata"\n')
    with pytest.raises(bs.SandboxUnavailable, match="_PROFILE_USE_PREFIXES"):
        bs.audit_chroot_conf(text, _audit_root(tmp_path))


def test_audit_accepts_a_mirrored_profile(tmp_path):
    prof = "/var/cache/sysforge/pgo/mesa/mesa.profdata"
    text = _final(f'CFLAGS="-O2 -fprofile-use={prof}"\n')
    bs.audit_chroot_conf(text, _audit_root(tmp_path, files=(prof,)))


def test_audit_refuses_b12_host_generate_path(tmp_path):
    text = _final('CFLAGS="-O2 -fprofile-generate=/home/user/sf-state/pgo"\n')
    with pytest.raises(bs.SandboxUnavailable, match="/home/user/sf-state/pgo"):
        bs.audit_chroot_conf(text, _audit_root(tmp_path))


def test_audit_accepts_usr_and_opt_paths_absent_from_root(tmp_path):
    """Deps install into the working copy after the root is cloned."""
    text = _final('CFLAGS="-O2 -I/usr/include/qt6 -L/opt/cuda/lib64"\n')
    bs.audit_chroot_conf(text, _audit_root(tmp_path))


def test_audit_accepts_container_prefixes(tmp_path):
    text = _final('CFLAGS="-O2 -fdebug-prefix-map=/home/user/builds=/usr/src/debug"\n'
                  "export TMPDIR_HINT=/startdir/x\n")
    bs.audit_chroot_conf(text, _audit_root(tmp_path))


def test_audit_ignores_bare_policy_words_in_exports(tmp_path):
    text = _final("") + "export CARGO_PROFILE_RELEASE_LTO=fat\n"
    bs.audit_chroot_conf(text, _audit_root(tmp_path))


def test_audit_refuses_a_glued_include_outside_dep_prefixes(tmp_path):
    text = _final('CFLAGS="-O2 -I/home/user/src/hdrs"\n')
    with pytest.raises(bs.SandboxUnavailable, match="/home/user/src/hdrs"):
        bs.audit_chroot_conf(text, _audit_root(tmp_path))


def test_audit_ignores_package_internal_keys(tmp_path):
    text = _final('DBGSRCDIR="/srv/odd/debug"\nSTRIP_DIRS=(/weird/bin)\n')
    bs.audit_chroot_conf(text, _audit_root(tmp_path))


def test_audit_is_a_noop_when_disabled(tmp_path):
    bs.audit_chroot_conf("export CC=nope\n", bs.SandboxPolicy(enabled=False))


def test_seam_runs_the_audit_on_the_final_conf(tmp_path):
    pb, conf = _pkg_and_conf(tmp_path)
    bs.set_policy(_policy(tmp_path))
    with patch.object(bs, "audit_chroot_conf",
                      side_effect=bs.SandboxUnavailable("audit")) as audit:
        with pytest.raises(bs.SandboxUnavailable, match="audit"):
            _invoke(pb, conf, {})
    text, _pol = audit.call_args.args
    assert "PKGDEST=/pkgdest" in text


def test_audit_ignores_unexported_toolchain_keys(tmp_path):
    """Found against the live /etc/makepkg.conf: a plain `AR=llvm-ar` is an
    unexported shell variable — makepkg exports only the *FLAGS keys, CHOST and
    MAKEFLAGS — so make/cmake never see it and it cannot fail the build."""
    text = _final("CC=clang\nAR=llvm-ar\nNM=llvm-nm\n") + "export CC=gcc\n"
    bs.audit_chroot_conf(text, _audit_root(tmp_path))


# ---------------------------------------------------------------------------
# 9. Provenance (3.4.0-B3)
# ---------------------------------------------------------------------------

def test_build_argv_names_the_working_copy(tmp_path):
    argv = bs.build_argv(_policy(tmp_path), [], conf_dir_name="d")
    i = argv.index("-l")
    assert argv[i + 1] == bs.COPY_NAME == "sysforge"
    assert argv.index("-l") < argv.index("--")


def test_take_provenance_returns_and_clears():
    p = bs.SandboxProvenance(cc_name="clang", copy_identity="size=1|mtime=1")
    bs.set_provenance(p)
    assert bs.take_provenance() == p
    assert bs.take_provenance() is None


def test_reset_session_clears_provenance():
    bs.set_provenance(bs.SandboxProvenance("gcc", "x"))
    bs.reset_session()
    assert bs.take_provenance() is None


@pytest.mark.parametrize("cc", ["clang", "gcc"])
def test_recorded_toolchain_same_as_host_keeps_host_values(tmp_path, cc):
    host_bin = tmp_path / "host" / cc
    host_bin.parent.mkdir(parents=True)
    host_bin.write_bytes(b"x")
    ident = __import__("sysforge.primitives.build_fingerprint",
                       fromlist=["x"]).static_identity(host_bin)
    with patch.object(bs, "_HOST_BIN_DIR", tmp_path / "host"):
        out = bs.recorded_toolchain(bs.SandboxProvenance(cc, ident), "pgo_llvm", "fp-host")
    assert out == ("pgo_llvm", "fp-host")


@pytest.mark.parametrize("cc,variant", [("clang", "stock_llvm"), ("gcc", "gcc")])
def test_recorded_toolchain_repo_compiler_is_distinct(tmp_path, cc, variant):
    (tmp_path / "host").mkdir()
    (tmp_path / "host" / cc).write_bytes(b"host-build")
    with patch.object(bs, "_HOST_BIN_DIR", tmp_path / "host"):
        v, fp = bs.recorded_toolchain(bs.SandboxProvenance(cc, "size=3|mtime=9"),
                                      "pgo_llvm", "fp-host")
    assert v == variant
    assert fp == f"sandbox|{cc}|size=3|mtime=9" and fp != "fp-host"


def test_seam_captures_provenance_from_the_working_copy(tmp_path):
    pb, conf = _pkg_and_conf(tmp_path)
    pol = _policy(tmp_path)
    copy_cc = pol.chroot_dir / bs.COPY_NAME / "usr" / "bin" / "clang"
    copy_cc.parent.mkdir(parents=True)
    copy_cc.write_bytes(b"repo-clang")
    (pol.chroot_dir / "root" / "usr" / "bin").mkdir(parents=True, exist_ok=True)
    (pol.chroot_dir / "root" / "usr" / "bin" / "clang").write_bytes(b"repo-clang")
    bs.set_policy(pol)
    _invoke(pb, conf, {}, extra_env={"CC": "clang"})
    prov = bs.take_provenance()
    assert prov is not None and prov.cc_name == "clang"
    assert prov.copy_identity.startswith("size=10|")


def test_seam_defaults_cc_to_gcc(tmp_path):
    pb, conf = _pkg_and_conf(tmp_path)
    bs.set_policy(_policy(tmp_path))
    _invoke(pb, conf, {})
    assert bs.take_provenance().cc_name == "gcc"


def test_seam_host_build_sets_no_provenance(tmp_path):
    pb, conf = _pkg_and_conf(tmp_path)
    _invoke(pb, conf, {})
    assert bs.take_provenance() is None


def test_seam_suppressed_stage_build_sets_no_provenance(tmp_path):
    pb, conf = _pkg_and_conf(tmp_path)
    bs.set_policy(_policy(tmp_path))
    with bs.suppressed():
        _invoke(pb, conf, {})
    assert bs.take_provenance() is None


def test_seam_clears_stale_provenance_on_entry(tmp_path):
    """Review Focus 2: an unrecorded earlier success must not reach a later
    host build's record."""
    bs.set_provenance(bs.SandboxProvenance("clang", "stale"))
    pb, conf = _pkg_and_conf(tmp_path)
    _invoke(pb, conf, {})
    assert bs.take_provenance() is None


def test_seam_failed_sandboxed_build_sets_no_provenance(tmp_path):
    pb, conf = _pkg_and_conf(tmp_path)
    bs.set_policy(_policy(tmp_path))
    with patch("sysforge.primitives.makepkg_invoke.run_with_pty", return_value=1), \
            patch.dict(os.environ, {"PATH": "/usr/bin"}, clear=True), \
            patch("sysforge.primitives.build_sandbox.shutil.which",
                  return_value="/usr/bin/makechrootpkg"):
        with pytest.raises(subprocess.CalledProcessError):
            invoke_makepkg(pb, conf, {})
    assert bs.take_provenance() is None


# ---------------------------------------------------------------------------
# 10. Local repo wiring (3.1.0-F10)
# ---------------------------------------------------------------------------

def test_resolve_sandbox_local_repo_defaults_on():
    assert bs.resolve_sandbox({}).local_repo is True
    assert bs.resolve_sandbox({"sandbox_local_repo": False}).local_repo is False


def test_hand_built_policy_has_local_repo_off(tmp_path):
    assert _policy(tmp_path).local_repo is False


def test_build_argv_never_mounts_the_repo_itself(tmp_path):
    """arch-nspawn binds every file:// Server read-only from the host, so the
    [sysforge-local] block is the mount; a -D here would duplicate it and a
    -d would open a host write channel (review #1)."""
    argv = bs.build_argv(_policy(tmp_path), [], conf_dir_name="d")
    assert "-D" not in argv and "-d" not in argv


@pytest.mark.parametrize("cc,pkg", [("clang", "clang"), ("gcc", "gcc")])
def test_toolchain_packages_maps_binaries(cc, pkg):
    assert pkg in bs.toolchain_packages({"CC": cc})


def test_install_args_adds_source_built_toolchain_closure(tmp_path):
    clang = tmp_path / "clang-21.1-1-x86_64.pkg.tar.zst"
    llvm = tmp_path / "llvm-libs-21.1-1-x86_64.pkg.tar.zst"
    for p in (clang, llvm):
        p.write_bytes(b"x")
    arts = {"clang": clang, "llvm-libs": llvm}
    with patch.object(bs, "_source_built_packages", return_value={"clang", "llvm-libs"}), \
            patch("sysforge.primitives.pacman.get_all_package_depends",
                  return_value={"clang": ["llvm-libs"], "llvm-libs": []}), \
            patch.object(bs, "installed_artifact", side_effect=lambda n, d: arts.get(n)):
        out = bs.install_args(search_dir=tmp_path, exports={"CC": "clang"})
    assert set(out) == {clang, llvm}


def test_seam_syncs_when_local_repo_on(tmp_path):
    pb, conf = _pkg_and_conf(tmp_path)
    from dataclasses import replace
    bs.set_policy(replace(_policy(tmp_path), local_repo=True))
    with patch("sysforge.primitives.local_repo.ensure_chroot_section") as ens, \
            patch("sysforge.primitives.local_repo.sync") as syn, \
            patch("sysforge.primitives.makepkg_invoke._sandbox_state_dir",
                  return_value=tmp_path / "state"):
        cap = _invoke(pb, conf, {})
    assert ens.called and syn.called
    assert "-D" not in cap["cmd"] and "-d" not in cap["cmd"]


def test_seam_mirrors_multilib_with_the_local_repo_off(tmp_path):
    """[multilib] is container fidelity, not part of the local repo, so it is
    mirrored whether or not ``sandbox_local_repo`` is on."""
    pb, conf = _pkg_and_conf(tmp_path)
    bs.set_policy(_policy(tmp_path))  # local_repo False
    with patch("sysforge.primitives.local_repo.ensure_chroot_multilib") as ml, \
            patch("sysforge.primitives.local_repo.remove_chroot_section"):
        _invoke(pb, conf, {})
    assert ml.called


def test_seam_off_switch_neither_syncs_nor_mounts(tmp_path):
    """Review Focus 5."""
    pb, conf = _pkg_and_conf(tmp_path)
    bs.set_policy(_policy(tmp_path))  # local_repo False
    with patch("sysforge.primitives.local_repo.sync") as syn, \
            patch("sysforge.primitives.local_repo.remove_chroot_section") as rm:
        cap = _invoke(pb, conf, {})
    # A block left from an earlier run would keep a stale repo mounted.
    assert rm.called and not syn.called and "-D" not in cap["cmd"]


def test_seam_sync_refusal_stops_before_the_swap(tmp_path):
    pb, conf = _pkg_and_conf(tmp_path)
    from dataclasses import replace
    bs.set_policy(replace(_policy(tmp_path), local_repo=True))
    with patch("sysforge.primitives.local_repo.ensure_chroot_section"), \
            patch("sysforge.primitives.local_repo.sync",
                  side_effect=bs.SandboxUnavailable("repo")), \
            patch("sysforge.primitives.makepkg_invoke._sandbox_state_dir",
                  return_value=tmp_path / "state"):
        with pytest.raises(bs.SandboxUnavailable, match="repo"):
            _invoke(pb, conf, {})
    assert pb.read_text() == "# fake\n"


def _root_with_db(tmp_path):
    """A chroot root holding a pacman.conf, a local DB and one stale sync DB."""
    pol = _policy(tmp_path)
    root = pol.chroot_dir / "root"
    (root / "etc").mkdir(parents=True)
    (root / "etc" / "pacman.conf").write_text("[options]\n[core]\n")
    (root / "var/lib/pacman/local").mkdir(parents=True)
    (root / "var/lib/pacman/sync").mkdir(parents=True)
    (root / "var/lib/pacman/sync/core.db").write_text("stale")
    (root / "var/lib/pacman/sync/extra.db").write_text("stale-extra")
    return pol, root


def _done(rc, stderr="", stdout=""):
    return subprocess.CompletedProcess([], rc, stdout, stderr)


def test_check_install_set_refuses_with_pacman_s_reason(tmp_path):
    """makechrootpkg runs the -I set as one ``pacman -U``, records its failure
    and builds on without any of it. Four 2026-10-10 bugs (3.4.0-B4/B6/B8/B9)
    surfaced only as unrelated-looking build errors that way; a dry run over
    the same set names the real cause before anything is built."""
    pol, _root = _root_with_db(tmp_path)
    art = _artifact(tmp_path, "plugin-git-1-1-x86_64.pkg.tar")
    # pacman's own split, observed: the verdict on stderr, the reason on stdout.
    err = "error: failed to prepare transaction (could not satisfy dependencies)\n"
    out = ":: unable to satisfy dependency 'system76-power' required by plugin-git\n"
    with patch("sysforge.primitives.run.probe",
               side_effect=[_done(0), _done(1, err, out)]) as probe:
        with pytest.raises(bs.SandboxUnavailable, match="system76-power"):
            bs.check_install_set(pol, [art], host_sync_dir=tmp_path / "nohost")
    argv = probe.call_args.args[0]
    assert argv[:1] == ["pacman"] and "-U" in argv and "--print" in argv
    assert argv[-1] == str(art)


def test_check_install_set_passes_an_installable_set(tmp_path):
    pol, _root = _root_with_db(tmp_path)
    art = _artifact(tmp_path, "libfoo-1-1-x86_64.pkg.tar")
    with patch("sysforge.primitives.run.probe", return_value=_done(0)):
        bs.check_install_set(pol, [art], host_sync_dir=tmp_path / "nohost")


def test_check_install_set_resolves_against_fresh_sync_dbs(tmp_path):
    """The root's own sync DBs are as old as its last ``-u``, and it has none
    for a repo first synced inside a working copy; the build resolves after
    ``-u``. So: the root's local DB, the host's fresh sync DBs over the root's,
    plus any repo DB the caller names."""
    pol, root = _root_with_db(tmp_path)
    host = tmp_path / "hostsync"
    host.mkdir()
    (host / "core.db").write_text("fresh")
    extra_repo = tmp_path / "repo" / "mine.db.tar.gz"
    extra_repo.parent.mkdir()
    extra_repo.write_text("mine")
    seen = {}

    def fake(argv, **_kw):
        db = Path(argv[argv.index("--dbpath") + 1])
        seen["local"] = (db / "local").resolve()
        seen["sync"] = {f.name: f.read_text() for f in (db / "sync").iterdir()}
        seen["root"] = argv[argv.index("--root") + 1]
        seen["config"] = argv[argv.index("--config") + 1]
        return _done(0)

    art = _artifact(tmp_path, "libfoo-1-1-x86_64.pkg.tar")
    with patch("sysforge.primitives.run.probe", side_effect=fake):
        bs.check_install_set(pol, [art], sync_dbs={"mine": extra_repo},
                             host_sync_dir=host)
    assert seen["local"] == (root / "var/lib/pacman/local").resolve()
    assert seen["sync"] == {"core.db": "fresh", "extra.db": "stale-extra",
                            "mine.db": "mine"}
    assert seen["root"] == str(root)
    assert seen["config"] == str(root / "etc" / "pacman.conf")


def _desc(name, version, **fields):
    """A pacman DB ``desc``: the sync and local DBs share the format."""
    out = [f"%FILENAME%\n{name}-{version}-any.pkg.tar\n", f"%NAME%\n{name}\n",
           f"%VERSION%\n{version}\n", "%ARCH%\nany\n"]
    out += [f"%{k.upper()}%\n" + "\n".join(v) + "\n" for k, v in fields.items()]
    return "\n".join(out) + "\n"


def _tar_add(tar, name, text):
    info = tarfile.TarInfo(name)
    info.size = len(text.encode())
    tar.addfile(info, io.BytesIO(text.encode()))


def _stale_root(tmp_path, repo_pkgs, *, update=True):
    """A root last updated before libssl went from 3 to 4, a host sync DB from
    after it, and a seed that needs the new one. Read by the real pacman."""
    pol = _policy(tmp_path, update=update)
    root = pol.chroot_dir / "root"
    (root / "etc").mkdir(parents=True)
    (root / "etc/pacman.conf").write_text(
        "[options]\nArchitecture = auto\nSigLevel = Never\n"
        "[core]\nServer = file:///nonexistent\n")
    local = root / "var/lib/pacman/local"
    local.mkdir(parents=True)
    (local / "ALPM_DB_VERSION").write_text("9\n")
    for name, kw in {"ssl": {"provides": ["libssl.so=3-64"]},
                     "fetcher": {"depends": ["libssl.so=3-64"]}}.items():
        (local / f"{name}-1-1").mkdir()
        (local / f"{name}-1-1/desc").write_text(_desc(name, "1-1", **kw))
        (local / f"{name}-1-1/files").write_text("")
    host = tmp_path / "hostsync"
    host.mkdir()
    with tarfile.open(host / "core.db", "w:gz") as tar:
        for name, (ver, kw) in repo_pkgs.items():
            _tar_add(tar, f"{name}-{ver}/desc", _desc(name, ver, **kw))
    seed = tmp_path / "seed-1-1-any.pkg.tar"
    with tarfile.open(seed, "w") as tar:
        _tar_add(tar, ".PKGINFO", "pkgname = seed\npkgver = 1-1\narch = any\n"
                                  "size = 1\ndepend = libssl.so=4-64\n")
    return pol, seed, host


_needs_pacman = pytest.mark.skipif(
    not (shutil.which("pacman") and shutil.which("bsdtar")), reason="needs pacman")
_SSL4 = ("1:4-1", {"provides": ["libssl.so=4-64"]})


@_needs_pacman
def test_check_install_set_upgrades_a_stale_root_first(tmp_path):
    """makechrootpkg runs ``-Syuu`` before the ``-U``. Dry-running the ``-U`` on
    the root as it was reads a soname bump as broken: the seed's new libssl
    against every package the upgrade was about to replace (2026-12-18)."""
    pol, seed, host = _stale_root(tmp_path, {
        "ssl": _SSL4, "fetcher": ("2-1", {"depends": ["libssl.so=4-64"]})})
    bs.check_install_set(pol, [seed], host_sync_dir=host)
    local = pol.chroot_dir / "root/var/lib/pacman/local"
    assert sorted(p.name for p in local.iterdir()) == [
        "ALPM_DB_VERSION", "fetcher-1-1", "ssl-1-1"]  # the root is only read


@_needs_pacman
def test_check_install_set_drops_what_the_upgrade_replaces(tmp_path):
    """``fetcher`` is replaced, so its old libssl dependency goes with it."""
    pol, seed, host = _stale_root(tmp_path, {
        "ssl": _SSL4,
        "fetcher2": ("1-1", {"replaces": ["fetcher"], "conflicts": ["fetcher"],
                             "depends": ["libssl.so=4-64"]})})
    bs.check_install_set(pol, [seed], host_sync_dir=host)


@_needs_pacman
def test_check_install_set_still_refuses_after_the_upgrade(tmp_path):
    """Nothing in the upgraded root or the repos has the seed's dependency."""
    pol, seed, host = _stale_root(tmp_path, {
        "ssl": ("2-1", {"provides": ["libssl.so=3-64"]})})
    with pytest.raises(bs.SandboxUnavailable, match="libssl.so=4-64"):
        bs.check_install_set(pol, [seed], host_sync_dir=host)


@_needs_pacman
def test_check_install_set_without_update_checks_the_root_as_it_is(tmp_path):
    """``sandbox_update = false`` passes no ``-u``: the breakage is real."""
    pol, seed, host = _stale_root(tmp_path, {
        "ssl": _SSL4, "fetcher": ("2-1", {"depends": ["libssl.so=4-64"]})},
        update=False)
    with pytest.raises(bs.SandboxUnavailable, match="required by fetcher"):
        bs.check_install_set(pol, [seed], host_sync_dir=host)


@_needs_pacman
def test_check_install_set_prefers_the_newer_sync_db(tmp_path):
    """The base is updated once per run (4.0.1-F9), so its sync DBs can be newer
    than the host's. Forecasting from the host's would downgrade the container
    on paper and refuse a set the build installs."""
    pol, seed, host = _stale_root(tmp_path, {
        "ssl": _SSL4, "fetcher": ("2-1", {"depends": ["libssl.so=4-64"]})})
    root_sync = pol.chroot_dir / "root/var/lib/pacman/sync"
    root_sync.mkdir()
    (host / "core.db").rename(root_sync / "core.db")
    with tarfile.open(host / "core.db", "w:gz") as tar:
        _tar_add(tar, "ssl-1-1/desc", _desc("ssl", "1-1", provides=["libssl.so=3-64"]))
    os.utime(host / "core.db", (1, 1))
    bs.check_install_set(pol, [seed], host_sync_dir=host)


def test_update_root_upgrades_the_base_once_per_run(tmp_path):
    """``-u`` upgrades the working copy, which ``-c`` throws away, so a base
    nobody updates costs every build the same growing upgrade (4.0.1-F9)."""
    pol, root = _root_with_db(tmp_path)
    with patch("sysforge.primitives.build_sandbox.run_privileged") as run:
        bs.update_root(pol)
        bs.update_root(pol)
    run.assert_called_once()
    # makechrootpkg copies the base under a shared lock on this same file.
    assert run.call_args.args[0] == [
        "flock", str(pol.chroot_dir / "root.lock"),
        "arch-nspawn", str(root), "pacman", "-Syuu", "--noconfirm"]
    assert run.call_args.kwargs["mutates"] is False  # the chroot, not the host


def test_update_root_failure_warns_once_and_the_build_goes_on(tmp_path, capsys):
    """``-u`` still updates the copy, so a mirror outage is not a refusal, and
    the next package of the batch does not wait for it again."""
    pol, _root = _root_with_db(tmp_path)
    with patch("sysforge.primitives.build_sandbox.run_privileged",
               side_effect=RuntimeError("mirror down")) as run:
        bs.update_root(pol)
        bs.update_root(pol)
    run.assert_called_once()
    out = capsys.readouterr()
    assert (out.out + out.err).count("mirror down") == 1


@pytest.mark.parametrize("failure", [None, RuntimeError("mirror down")])
def test_chroot_upkeep_is_kept_off_the_package_s_clocks(tmp_path, monkeypatch, failure):
    """It runs inside the first package's build, and counted as that package's
    time in the phase table, the ETA and the learned ``build_seconds``."""
    from sysforge.primitives import progress_hooks
    from sysforge.ui import progress
    clock = {"t": 0.0}
    monkeypatch.setattr(progress, "_monotonic", lambda: clock["t"])
    monkeypatch.setattr(bs.time, "monotonic_ns", lambda: int(clock["t"] * 1e9))
    monkeypatch.setattr(progress_hooks, "_impl", progress)
    pol, _root = _root_with_db(tmp_path)

    def work(*_a, **_k):
        clock["t"] += 13
        if failure:
            raise failure

    before = progress.paused_seconds()
    with patch("sysforge.primitives.build_sandbox.run_privileged", side_effect=work):
        bs.update_root(pol)
    assert progress.paused_seconds() - before == 13
    assert [(r.name, r.duration_ms) for r in bs.take_upkeep()] == [
        (bs.UPKEEP_PHASE, 13_000)]
    assert bs.take_upkeep() == []  # taken once, by the first package only


@pytest.mark.parametrize("off", [{"update": False}, {"enabled": False}])
def test_update_root_is_a_noop_when_switched_off(tmp_path, off):
    from dataclasses import replace
    pol, _root = _root_with_db(tmp_path)
    with patch("sysforge.primitives.build_sandbox.run_privileged") as run:
        bs.update_root(replace(pol, **off))
    run.assert_not_called()


def test_seam_updates_the_base_after_the_repo_and_before_the_seed_check(tmp_path):
    """The local repo's block and db must be in place for ``-Syuu`` to read, and
    the check must judge the base the build will copy."""
    pb, conf = _pkg_and_conf(tmp_path)
    from dataclasses import replace
    bs.set_policy(replace(_policy(tmp_path), local_repo=True))
    events = []

    def note(name, ret=None):
        return lambda *a, **k: (events.append(name), ret)[1]

    with patch("sysforge.primitives.local_repo.ensure_chroot_section"), \
            patch("sysforge.primitives.local_repo.sync", side_effect=note("sync")), \
            patch("sysforge.primitives.makepkg_invoke._sandbox_state_dir",
                  return_value=tmp_path / "state"), \
            patch.object(bs, "update_root", side_effect=note("update")), \
            patch.object(bs, "check_install_set", side_effect=note("check")):
        _invoke(pb, conf, {}, events=events)
    assert events == ["sync", "update", "check", "build"]


def test_check_install_set_that_cannot_run_warns_and_continues(tmp_path):
    """No verdict is not a refusal: the check guards a makechrootpkg quirk, it
    is not part of the isolation boundary."""
    pol, _root = _root_with_db(tmp_path)
    art = _artifact(tmp_path, "libfoo-1-1-x86_64.pkg.tar")
    with patch("sysforge.primitives.run.probe",
               return_value=_done(127, "pacman: command not found")):
        bs.check_install_set(pol, [art], host_sync_dir=tmp_path / "nohost")
    with patch("sysforge.primitives.run.probe",
               side_effect=subprocess.TimeoutExpired(["pacman"], 60)):
        bs.check_install_set(pol, [art], host_sync_dir=tmp_path / "nohost")


def test_check_install_set_without_a_set_or_a_root_db_checks_nothing(tmp_path):
    art = _artifact(tmp_path, "libfoo-1-1-x86_64.pkg.tar")
    with patch("sysforge.primitives.run.probe") as probe:
        pol, _root = _root_with_db(tmp_path)
        bs.check_install_set(pol, [])
        bare = _policy(tmp_path / "other")  # root without conf or local DB
        bs.check_install_set(bare, [art])
    assert not probe.called


def test_seam_refuses_an_uninstallable_seed_set_before_the_build(tmp_path):
    pb, conf = _pkg_and_conf(tmp_path)
    dep = _artifact(tmp_path, "dep-1-1-x86_64.pkg.tar.zst")
    bs.register_artifacts([dep])
    bs.set_policy(_policy(tmp_path))
    with patch("sysforge.primitives.pacman.collect_builddeps", return_value=["dep"]), \
            patch("sysforge.primitives.pacman.get_all_package_depends", return_value={}), \
            patch.object(bs, "check_install_set",
                         side_effect=bs.SandboxUnavailable("seed")) as chk:
        with pytest.raises(bs.SandboxUnavailable, match="seed"):
            _invoke(pb, conf, {})
    assert chk.call_args.args[1] == [dep]
    assert pb.read_text() == "# fake\n"


def test_on_line_feeds_pgo_counter(tmp_path):
    from sysforge.primitives import package_pgo
    pb, conf = _pkg_and_conf(tmp_path)
    line = ("warning: a.c: function control flow change detected (hash mismatch) "
            "f Hash = 1 up to 0 count discarded [-Wbackend-plugin]")

    def fake_pty(cmd, *, cwd, env, line_callback, forward_bytes, preexec_fn=None, **_kw):
        line_callback(line)
        return 0

    package_pgo.reset_skew_session()
    package_pgo.arm_skew_count()
    with patch.dict(os.environ, {"PATH": "/usr/bin", "HOME": "/root"}, clear=True), \
            patch("sysforge.primitives.makepkg_invoke.run_with_pty", side_effect=fake_pty):
        invoke_makepkg(pb, conf, {})
    assert package_pgo.take_skew_count() == {("a.c", "f")}


# ---------------------------------------------------------------------------
# Container dependency fidelity (2026-10-10 update run)
# ---------------------------------------------------------------------------
#
# A clean chroot exposes everything the host provides silently. That run lost
# 32 builds to three gaps in what reaches the container: AUR packages sysforge
# never built, dependencies satisfied through ``provides``, and the host's
# target-reduced libLLVM replacing the one Arch's rust is linked against.


def test_resolver_injects_a_foreign_dep_sysforge_did_not_build(tmp_path):
    """``build_mode = "pacman"`` means "not built by sysforge", not "in a repo":
    an AUR package installed some other way is ``target not found`` in the
    container (pop-icon-theme-git → cosmic-icons-git and 14 dependents)."""
    pb, dest, *_ = _dep_fixture(
        tmp_path, pkgbuild_deps=["pop-icon-theme-git"], installed={},
        source_built=set(),
        artifacts=["pop-icon-theme-git-1:3.5.1-2-any.pkg.tar.zst"],
    )
    with patch("sysforge.primitives.pacman.get_foreign_packages",
               return_value={"pop-icon-theme-git": "1:3.5.1-2"}):
        got = _resolve(pb, dest, {"pop-icon-theme-git": []},
                       {"pop-icon-theme-git": "1:3.5.1-2"}, set(),
                       ["pop-icon-theme-git"])
    assert [p.name for p in got] == ["pop-icon-theme-git-1:3.5.1-2-any.pkg.tar.zst"]


# 4.0.0-B7: lib32-tdb left [multilib] for the AUR. The host still ran the last
# repo build, so it was foreign, but sysforge never built it: nothing in
# PKGDEST, a warning promising "the repo version", and lib32-libcanberra died
# 25s later in the container on `target not found: lib32-tdb`.

def _resolve_foreign(tmp_path, *, foreign, source_built=(),
                     cache=(), local_repo=(), pkgdest=()):
    """Resolve a target depending on every package in *foreign* (pkgname →
    installed version), with artifacts placed in PKGDEST, the local repo dir
    and the pacman cache as given (filenames)."""
    pb, dest, *_ = _dep_fixture(tmp_path, pkgbuild_deps=list(foreign),
                                installed={}, source_built=set(),
                                artifacts=list(pkgdest))
    state = tmp_path / "state"
    cache_dir = tmp_path / "pacman-cache"
    for d, names in ((state / "local-repo", local_repo), (cache_dir, cache)):
        d.mkdir(parents=True, exist_ok=True)
        for n in names:
            (d / n).write_text("")
    with patch("sysforge.primitives.pacman.collect_builddeps",
               return_value=list(foreign)), \
            patch("sysforge.primitives.pacman.get_all_package_depends",
                  return_value={n: [] for n in foreign}), \
            patch("sysforge.primitives.pacman.get_installed_version",
                  side_effect=foreign.get), \
            patch("sysforge.primitives.pacman.get_foreign_packages",
                  return_value=dict(foreign)), \
            patch("sysforge.primitives.build_sandbox._source_built_packages",
                  return_value=set(source_built)), \
            patch("sysforge.primitives.pacman.get_pacman_cache_dirs",
                  return_value=[cache_dir]):
        return bs.resolve_dep_artifacts(pb, search_dir=dest, state_dir=state)


def test_resolver_injects_a_dropped_repo_package_from_the_pacman_cache(tmp_path):
    """The host's lib32-tdb came from [multilib], so pacman's cache still
    holds the exact signed file it runs; that is the build to inject."""
    got = _resolve_foreign(
        tmp_path, foreign={"lib32-tdb": "1.4.15-1"},
        cache=["lib32-tdb-1.4.15-1-x86_64.pkg.tar.zst",
               "lib32-tdb-1.4.15-1-x86_64.pkg.tar.zst.sig",
               "lib32-tdb-1.4.13-1-x86_64.pkg.tar.zst"])
    assert [p.name for p in got] == ["lib32-tdb-1.4.15-1-x86_64.pkg.tar.zst"]
    assert got[0].parent == tmp_path / "pacman-cache"


def test_resolver_never_takes_a_source_built_dep_from_the_pacman_cache(tmp_path):
    """The cache can hold the *repo* build at the version sysforge rebuilt
    from source (2026-09-11: same-pkgver repo llvm-libs, black screen). Only
    a package sysforge never built is safe to take from there."""
    with pytest.raises(bs.SandboxUnavailable):
        _resolve_foreign(
            tmp_path, foreign={"lib32-tdb": "1.4.15-1"},
            source_built={"lib32-tdb"},
            cache=["lib32-tdb-1.4.15-1-x86_64.pkg.tar.zst",
                   "lib32-tdb-1.4.15-1-x86_64.pkg.tar.zst.sig"])


def test_resolver_never_takes_an_unsigned_cached_file(tmp_path):
    """Only a repo download carries a detached .sig; an unsigned file in the
    cache is a local build of unknown provenance, not the host's repo build."""
    with pytest.raises(bs.SandboxUnavailable):
        _resolve_foreign(tmp_path, foreign={"lib32-tdb": "1.4.15-1"},
                         cache=["lib32-tdb-1.4.15-1-x86_64.pkg.tar.zst"])


def test_resolver_refuses_a_foreign_dep_it_has_no_build_of(tmp_path):
    """No stock repo carries it, so "the container will use the repo
    version" was false: refuse up front, naming the package and the fix."""
    with pytest.raises(bs.SandboxUnavailable) as exc:
        _resolve_foreign(tmp_path, foreign={"lib32-tdb": "1.4.15-1"})
    msg = str(exc.value)
    assert "lib32-tdb 1.4.15-1" in msg
    assert "no stock repo" in msg
    assert "sysforge build lib32-tdb" in msg


def test_resolver_takes_a_pruned_foreign_dep_from_the_local_repo(tmp_path):
    """local_repo.sync keeps the published copy of a build pruned from
    PKGDEST; the container can still get it, so this is no refusal."""
    got = _resolve_foreign(
        tmp_path, foreign={"pop-icon-theme-git": "1:3.5.1-2"},
        source_built={"pop-icon-theme-git"},
        local_repo=["pop-icon-theme-git-1:3.5.1-2-any.pkg.tar.zst"])
    assert [p.name for p in got] == ["pop-icon-theme-git-1:3.5.1-2-any.pkg.tar.zst"]


def test_resolver_still_warns_for_a_pruned_dep_a_repo_carries(tmp_path, capsys):
    """Unchanged: a source-built dep that is *not* foreign has a repo version
    to fall back to, so a pruned artifact warns and the build goes on."""
    pb, dest, *_ = _dep_fixture(tmp_path, pkgbuild_deps=["libfoo"], installed={},
                                source_built=set(), artifacts=[])
    got = _resolve(pb, dest, {"libfoo": []}, {"libfoo": "1.0.0-1"},
                   {"libfoo"}, ["libfoo"])
    assert got == []
    assert "libfoo" in capsys.readouterr().err


def test_resolver_follows_provides_to_the_installed_provider(tmp_path):
    """``vulkan-headers`` is satisfied on the host by ``vulkan-headers-git``;
    a name-only walk finds no package called ``vulkan-headers`` and injects
    nothing, so the container installs the older repo headers."""
    pb, dest, *_ = _dep_fixture(
        tmp_path, pkgbuild_deps=["vulkan-headers"], installed={},
        source_built=set(),
        artifacts=["vulkan-headers-git-1.4.365-1-any.pkg.tar.zst"],
    )
    with patch("sysforge.primitives.pacman.get_provider_map",
               return_value={"vulkan-headers": "vulkan-headers-git"}):
        got = _resolve(pb, dest, {"vulkan-headers-git": []},
                       {"vulkan-headers-git": "1.4.365-1"},
                       {"vulkan-headers-git"}, ["vulkan-headers>=1.4"])
    assert [p.name for p in got] == ["vulkan-headers-git-1.4.365-1-any.pkg.tar.zst"]


def test_resolver_matches_a_versioned_soname_dep_to_its_exact_provider(tmp_path):
    """2026-10-10: ``libvulkan.so=1-64`` stripped to ``libvulkan.so`` matched
    the lexically first provider, lib32-vulkan-icd-loader-git (``=1-32``), so
    the 32-bit loader was injected for a 64-bit consumer and the 64-bit one
    was not."""
    pb, dest, *_ = _dep_fixture(
        tmp_path, pkgbuild_deps=["vulkan-utility-libraries"], installed={},
        source_built=set(),
        artifacts=["vulkan-icd-loader-git-1.4.365-1-x86_64.pkg.tar.zst",
                   "lib32-vulkan-icd-loader-git-1.4.365-1-x86_64.pkg.tar.zst"],
    )
    providers = {"libvulkan.so": "lib32-vulkan-icd-loader-git",
                 "libvulkan.so=1-32": "lib32-vulkan-icd-loader-git",
                 "libvulkan.so=1-64": "vulkan-icd-loader-git"}
    with patch("sysforge.primitives.pacman.get_provider_map", return_value=providers):
        got = _resolve(pb, dest,
                       {"vulkan-utility-libraries": ["libvulkan.so=1-64"],
                        "vulkan-icd-loader-git": [], "lib32-vulkan-icd-loader-git": []},
                       {"vulkan-icd-loader-git": "1.4.365-1",
                        "lib32-vulkan-icd-loader-git": "1.4.365-1"},
                       {"vulkan-icd-loader-git", "lib32-vulkan-icd-loader-git"},
                       ["vulkan-utility-libraries"])
    assert [p.name for p in got] == ["vulkan-icd-loader-git-1.4.365-1-x86_64.pkg.tar.zst"]


def test_install_args_passes_one_artifact_per_pkgname_newest_wins(tmp_path):
    """2026-10-10: the resolver's artifact of the version the host runs and the
    session's newer build of the same package both went in; pacman refuses the
    whole ``-U`` as ``duplicate target`` and makechrootpkg builds on without it."""
    bs.reset_session()
    host = _artifact(tmp_path, "cosmic-applets-git-1.9.0-1-x86_64.pkg.tar")
    other = _artifact(tmp_path, "libbar-1.0-1-x86_64.pkg.tar")
    fresh = _artifact(tmp_path, "cosmic-applets-git-1.10.0-1-x86_64.pkg.tar")
    bs.register_artifacts([fresh])
    pb = tmp_path / "PKGBUILD"
    pb.write_text("# fake\n")
    with patch.object(bs, "resolve_dep_artifacts", return_value=[host, other]), \
            patch("sysforge.primitives.pacman.collect_builddeps",
                  return_value=["cosmic-applets-git", "libbar"]), \
            patch("sysforge.primitives.pacman.get_all_package_depends", return_value={}):
        out = bs.install_args(pb, search_dir=tmp_path)
    assert out == [other, fresh]


def test_llvm_linked_is_libllvm_and_everything_reaching_it():
    graph = {"clang": ["llvm-libs", "compiler-rt"], "mesa": ["libdrm", "llvm-libs"],
             "llvm-libs": [], "compiler-rt": [], "libdrm": [], "app": ["mesa"]}
    names = {"clang", "mesa", "llvm-libs", "compiler-rt", "libdrm", "app"}
    assert bs.llvm_linked(names, graph) == {"clang", "mesa", "llvm-libs", "app"}


def test_llvm_linked_is_empty_when_libllvm_is_not_host_built():
    assert bs.llvm_linked({"clang"}, {"clang": ["llvm-libs"]}) == set()


@pytest.mark.parametrize("deps,expected", [
    (["cargo", "git"], True),
    (["rust>=1.80"], True),
    (["rustup"], False),  # self-contained toolchain, no system libLLVM
    (["meson", "clang"], False),
])
def test_needs_repo_rust(tmp_path, deps, expected):
    pb = tmp_path / "PKGBUILD"
    pb.write_text("# fake\n")
    with patch("sysforge.primitives.pacman.collect_builddeps", return_value=deps):
        assert bs.needs_repo_rust(pb) is expected


def _llvm_world(tmp_path):
    arts = {}
    for name in ("clang", "llvm-libs", "lld", "libfoo"):
        p = tmp_path / f"{name}-23.1.1-1-x86_64.pkg.tar.zst"
        p.write_bytes(b"host")
        arts[name] = p
    graph = {"clang": ["llvm-libs"], "lld": ["llvm-libs"], "llvm-libs": [],
             "libfoo": []}
    return arts, graph


def test_install_args_swaps_host_llvm_for_repo_llvm_on_rust_targets(tmp_path):
    """The 2026-10-10 rustc crash: ``undefined symbol LLVMInitializeARMTargetInfo``.
    Arch's rust pins ``llvm-libs=<ver>`` exactly, so the host's same-version,
    target-reduced build satisfies it and rustc dies at load. The host LLVM set
    leaves the -I list and the repo builds of the same names take its place —
    after ``-u``, so they also override whatever [sysforge-local] supplied."""
    arts, graph = _llvm_world(tmp_path)
    repo = {n: tmp_path / "cache" / f"{n}-23.1.1-1-x86_64.pkg.tar.zst"
            for n in ("clang", "llvm-libs")}
    pb = tmp_path / "PKGBUILD"
    pb.write_text("# fake\n")
    with patch.object(bs, "_source_built_packages",
                      return_value={"clang", "llvm-libs", "lld", "libfoo"}), \
            patch("sysforge.primitives.pacman.collect_builddeps",
                  return_value=["cargo", "libfoo", "llvm-libs"]), \
            patch("sysforge.primitives.pacman.get_all_package_depends",
                  return_value=graph), \
            patch("sysforge.primitives.pacman.get_installed_version",
                  return_value="23.1.1-1"), \
            patch.object(bs, "installed_artifact", side_effect=lambda n, d: arts.get(n)), \
            patch.object(bs, "fetch_repo_packages",
                         side_effect=lambda names: [repo[n] for n in sorted(names)]) as fetch:
        out = bs.install_args(pb, search_dir=tmp_path, exports={"CC": "clang"})
    fetch.assert_called_once_with({"clang", "llvm-libs"})
    assert out == [arts["libfoo"], repo["clang"], repo["llvm-libs"]]


def test_install_args_drops_session_built_llvm_on_rust_targets(tmp_path):
    arts, graph = _llvm_world(tmp_path)
    bs.register_artifacts([arts["llvm-libs"]])
    pb = tmp_path / "PKGBUILD"
    pb.write_text("# fake\n")
    with patch.object(bs, "_source_built_packages", return_value={"llvm-libs"}), \
            patch("sysforge.primitives.pacman.collect_builddeps", return_value=["cargo"]), \
            patch("sysforge.primitives.pacman.get_all_package_depends",
                  return_value=graph), \
            patch.object(bs, "fetch_repo_packages", return_value=[]):
        out = bs.install_args(pb, search_dir=tmp_path, exports={"CC": "gcc"})
    assert arts["llvm-libs"] not in out


def test_install_args_keeps_host_llvm_for_c_targets(tmp_path):
    """Only the rust case changes: everything else must keep linking the host's
    libLLVM (the 2026-09-11 mesa black-screen)."""
    arts, graph = _llvm_world(tmp_path)
    pb = tmp_path / "PKGBUILD"
    pb.write_text("# fake\n")
    with patch.object(bs, "_source_built_packages",
                      return_value={"clang", "llvm-libs", "lld"}), \
            patch("sysforge.primitives.pacman.collect_builddeps",
                  return_value=["meson", "llvm-libs"]), \
            patch("sysforge.primitives.pacman.get_all_package_depends",
                  return_value=graph), \
            patch("sysforge.primitives.pacman.get_installed_version",
                  return_value="23.1.1-1"), \
            patch.object(bs, "installed_artifact", side_effect=lambda n, d: arts.get(n)), \
            patch.object(bs, "fetch_repo_packages") as fetch:
        out = bs.install_args(pb, search_dir=tmp_path, exports={"CC": "clang"})
    assert not fetch.called
    assert set(out) == {arts["llvm-libs"], arts["clang"]}


# --- 3.5.0-B109: lib32 targets get the multilib toolchain ---

def _multilib_install_args(tmp_path, pkgbuild_text):
    pb = tmp_path / "PKGBUILD"
    pb.write_text(pkgbuild_text)
    devel = tmp_path / "cache" / "multilib-devel-1-1-x86_64.pkg.tar.zst"
    with patch.object(bs, "_source_built_packages", return_value=set()), \
            patch("sysforge.primitives.pacman.collect_builddeps",
                  return_value=["gcc"]), \
            patch.object(bs, "fetch_repo_packages",
                         return_value=[devel]) as fetch:
        out = bs.install_args(pb, search_dir=tmp_path)
    return out, fetch, devel


def test_install_args_adds_multilib_devel_for_a_lib32_target(tmp_path):
    """The 2026-10-19 lib32-libvdpau link: ``libgcc_s.so.1 is incompatible with
    elf32-i386``. Arch's multilib chroot carries multilib-devel, so multilib
    PKGBUILDs never declare it, and the base-devel container had none."""
    out, fetch, devel = _multilib_install_args(
        tmp_path, "pkgname=lib32-libvdpau\npkgver=1.5\npkgrel=1\n")
    fetch.assert_called_once()
    assert fetch.call_args.args[0] == {bs.MULTILIB_DEVEL}
    assert "multilib" in fetch.call_args.kwargs["why"]
    assert out == [devel]


def test_install_args_adds_multilib_devel_for_a_lib32_split_pkgbase(tmp_path):
    out, fetch, devel = _multilib_install_args(
        tmp_path, "pkgbase=lib32-libdbusmenu\n"
                  "pkgname=(lib32-libdbusmenu-glib lib32-libdbusmenu-gtk3)\n"
                  "pkgver=1\npkgrel=1\n")
    assert out == [devel]


def test_install_args_leaves_multilib_devel_out_of_a_64_bit_target(tmp_path):
    out, fetch, _ = _multilib_install_args(
        tmp_path, "pkgname=libvdpau\npkgver=1.5\npkgrel=1\n")
    assert not fetch.called
    assert out == []


def test_needs_multilib_answers_false_on_an_unreadable_pkgbuild(tmp_path):
    assert bs.needs_multilib(tmp_path / "missing" / "PKGBUILD") is False


def test_fetch_repo_packages_refusal_names_the_multilib_remedy(tmp_path):
    """No host repo carries multilib-devel when [multilib] is off on the host,
    which is also what leaves it off in the chroot: say how to turn it on."""
    with patch("sysforge.primitives.build_sandbox.run.probe",
               return_value=MagicMock(returncode=1, stdout="", stderr="target not found")):
        with pytest.raises(bs.SandboxUnavailable, match=r"enable \[multilib\]"):
            bs.fetch_repo_packages({bs.MULTILIB_DEVEL}, why=bs._MULTILIB_WHY)


def test_fetch_repo_packages_downloads_repo_qualified(tmp_path):
    """Repo-qualified, because a bare name would be just as happy with a
    same-named host build; download-only, so the host installs nothing."""
    cache = tmp_path / "cache"
    cache.mkdir()
    (cache / "llvm-libs-23.1.1-1-x86_64.pkg.tar.zst").write_bytes(b"repo")
    printed = MagicMock(returncode=0,
                        stdout="llvm-libs|extra|llvm-libs-23.1.1-1-x86_64.pkg.tar.zst\n")
    with patch("sysforge.primitives.build_sandbox.run.probe", return_value=printed), \
            patch("sysforge.primitives.build_sandbox.run_privileged") as priv, \
            patch.object(bs, "_pacman_cache_dirs", return_value=[cache]):
        got = bs.fetch_repo_packages({"llvm-libs"})
    argv = priv.call_args[0][0]
    assert argv[:3] == ["pacman", "-Sw", "--noconfirm"] and "extra/llvm-libs" in argv
    assert got == [cache / "llvm-libs-23.1.1-1-x86_64.pkg.tar.zst"]


def test_fetch_repo_packages_refuses_a_name_no_repo_carries(tmp_path):
    with patch("sysforge.primitives.build_sandbox.run.probe",
               return_value=MagicMock(returncode=1, stdout="", stderr="target not found")):
        with pytest.raises(bs.SandboxUnavailable, match="llvm-libs"):
            bs.fetch_repo_packages({"llvm-libs"})


# --- 3.4.0-B13: a policy without a chroot fails by name, not as a TypeError ---

def test_copy_compiler_resolves_under_the_chroot(tmp_path):
    policy = bs.SandboxPolicy(enabled=True, chroot_dir=tmp_path)
    assert bs.copy_compiler(policy, "clang") == tmp_path / bs.COPY_NAME / "usr/bin/clang"


def test_copy_compiler_without_chroot_dir_names_the_problem():
    with pytest.raises(ValueError, match="no chroot_dir"):
        bs.copy_compiler(bs.SandboxPolicy(enabled=False), "clang")


@pytest.mark.parametrize("override, key, profile, want", [
    (None, False, None, False),
    (None, False, True, True),      # a profile opts in
    (True, False, None, True),      # --sandbox
    (True, False, False, True),     # --sandbox beats a profile opt-out
    (False, True, True, False),     # --no-sandbox beats key and profile
])
def test_run_override_decides_every_package(override, key, profile, want):
    """4.0.1-F2: build/update --[no-]sandbox outranks [security] and profiles."""
    policy = bs.resolve_sandbox({"sandbox_builds": key}, run_override=override)
    resolved = None if profile is None else {"sandbox_builds": profile}
    assert bs.for_profile(policy, resolved).enabled is want


def test_describe_names_the_run_flag():
    assert "--no-sandbox" in bs.resolve_sandbox({}, run_override=False).describe()
    assert "--sandbox" in bs.resolve_sandbox({}, run_override=True).describe()


def test_hint_for_a_package_arch_split_names_its_replacements():
    """4.1.0-B11: once Arch drops gcc-libs there is nothing to build; the
    PKGBUILD that depends on it has to change."""
    hint = bs.unbuildable_foreign_hint(["gcc-libs"])
    assert "libgcc" in hint and "libstdc++" in hint
    assert "sysforge build" not in hint
    both = bs.unbuildable_foreign_hint(["gcc-libs", "foo-git"])
    assert "Arch replaced gcc-libs" in both
    assert both.endswith("sysforge build foo-git")

# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""
test_standards_compliance.py — behavioural guards for the committed standards.

This is the runtime half of the standards regime documented in
docs/design/21-standards.md. The *static* half (path/XDG-FHS discipline, SPDX
headers, Keep a Changelog headings, UTF-8 encoding) is enforced by
tools/check_standards.py / `make check-standards`. The checks here cover the
behavioural contracts that grep cannot see:

  * NO_COLOR / FORCE_COLOR honoured by the single colour authority.
  * `--version` / `--help` exit 0 and print to stdout; argparse errors → stderr,
    exit 2 (POSIX/GNU CLI + stdout/stderr discipline).
  * state timestamps are RFC 3339 UTC.

SemVer is deliberately *not* asserted here: the runtime `__version__` is
`0.0.0+unknown` in a run-from-repo checkout (no installed dist metadata), so the
declared `pyproject.toml` version is the real source of truth and is validated
statically by tools/check_shipped.py::check_versions (X.Y.Z fullmatch).
  * sysforge does not undermine the reproducibility of packages it builds
    (OPTIONS preserved verbatim; SOURCE_DATE_EPOCH not stripped from build env).

Each test names the standard it guards. When a standard's enforcement mechanism
is "behavioural test" in 21-standards.md, this is where it lives — don't scatter
a parallel standards check elsewhere.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from sysforge import log

# RFC 3339 / ISO 8601, UTC "Z" form (the shape build_state/stage_sentinel emit).
_RFC3339_Z = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


class _FakeTTY:
    """Stand-in stream reporting isatty()=True (mirrors tests/test_log.py)."""

    def isatty(self):
        return True

    def write(self, _):
        pass

    def flush(self):
        pass


# ---------------------------------------------------------------------------
# Standard: NO_COLOR + FORCE_COLOR  (the single authority is log.use_color)
# ---------------------------------------------------------------------------

def test_no_color_disables_even_on_tty(monkeypatch):
    """NO_COLOR (any non-empty value) wins over an attached TTY."""
    monkeypatch.setattr(log, "_COLOR_MODE", "auto")
    monkeypatch.setattr(log, "_out", lambda: _FakeTTY())
    monkeypatch.delenv("FORCE_COLOR", raising=False)
    monkeypatch.setenv("NO_COLOR", "1")
    assert log.use_color() is False


def test_force_color_enables_off_tty(monkeypatch):
    """FORCE_COLOR turns colour on even when the stream is not a TTY."""
    monkeypatch.setattr(log, "_COLOR_MODE", "auto")
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("FORCE_COLOR", "1")
    # capsys/pytest stderr is a non-TTY buffer; FORCE_COLOR overrides that.
    assert log.use_color() is True


def test_no_color_outranks_force_color(monkeypatch):
    """When both are set, NO_COLOR wins (it is checked first)."""
    monkeypatch.setattr(log, "_COLOR_MODE", "auto")
    monkeypatch.setattr(log, "_out", lambda: _FakeTTY())
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setenv("FORCE_COLOR", "1")
    assert log.use_color() is False


# ---------------------------------------------------------------------------
# Standard: POSIX/GNU CLI + stdout/stderr + exit-code contract
#
# Driven as a subprocess so we exercise the real console entry point exactly as
# a user does, without mutating this process's argv / colour mode / rlimits.
# HOME is sandboxed to a temp dir so the CLI's real XDG-derived user paths
# (cache/state/config/data) never touch the actual home dir during this test.
# ---------------------------------------------------------------------------

def _run_cli(*cli_args, tmp_home):
    prog = (
        "import sys; sys.argv = ['sysforge', *%r]; "
        "from sysforge.cli import main; main()" % list(cli_args)
    )
    env = {
        **os.environ,
        "HOME": str(tmp_home),
        "NO_COLOR": "1",  # deterministic, un-coloured output
    }
    # Resolve all XDG roots under the sandbox so nothing escapes tmp_home.
    for var, rel in (
        ("XDG_CONFIG_HOME", ".config"),
        ("XDG_CACHE_HOME", ".cache"),
        ("XDG_STATE_HOME", ".local/state"),
    ):
        env[var] = str(tmp_home / rel)
    return subprocess.run(
        [sys.executable, "-c", prog],
        capture_output=True, text=True, env=env,
    )


def test_version_flag_exits_zero_to_stdout(tmp_path):
    """`--version` prints to stdout and exits 0 (GNU CLI convention)."""
    proc = _run_cli("--version", tmp_home=tmp_path)
    assert proc.returncode == 0
    assert proc.stdout.startswith("sysforge ")
    assert proc.stderr == ""


def test_short_version_flag_matches_long(tmp_path):
    """`-V` is an alias for `--version`."""
    proc = _run_cli("-V", tmp_home=tmp_path)
    assert proc.returncode == 0
    assert proc.stdout.startswith("sysforge ")


def test_help_flag_exits_zero_to_stdout(tmp_path):
    """`--help` prints usage to stdout and exits 0."""
    proc = _run_cli("--help", tmp_home=tmp_path)
    assert proc.returncode == 0
    assert "usage:" in proc.stdout.lower()
    assert proc.stderr == ""


def test_unknown_flag_errors_to_stderr_exit_2(tmp_path):
    """Argparse usage errors go to stderr with exit code 2, never stdout."""
    proc = _run_cli("--definitely-not-a-real-flag", tmp_home=tmp_path)
    assert proc.returncode == 2
    assert proc.stdout == ""
    assert proc.stderr != ""


# ---------------------------------------------------------------------------
# Standard: RFC 3339 / ISO 8601 timestamps
# ---------------------------------------------------------------------------

def test_state_timestamp_is_rfc3339_utc():
    """build_state._now_iso emits an RFC 3339 UTC instant that round-trips."""
    from datetime import datetime

    from sysforge.primitives.build_state import _now_iso

    stamp = _now_iso()
    assert _RFC3339_Z.match(stamp), f"{stamp!r} is not RFC 3339 UTC (…Z)"
    # Must parse back as a real instant.
    datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------
# Standard: Reproducible builds
#
# sysforge must not undermine the reproducibility of packages it builds. Two
# concrete guards: (1) it does not mutate the makepkg OPTIONS array for a normal
# (non-GCC-on-lld) build, so reproducibility-relevant options survive; (2) it
# does not strip SOURCE_DATE_EPOCH from the build subprocess environment.
# ---------------------------------------------------------------------------

def test_options_preserved_verbatim_for_clang_build():
    """A clang profile leaves the system OPTIONS array untouched (no lto flip)."""
    from sysforge.primitives.makepkg_conf import emit_makepkg_conf

    options = "(strip docs !libtool staticlibs emptydirs zipman purge debug lto)"
    with tempfile.NamedTemporaryFile(
        "w", suffix=".conf", encoding="utf-8", delete=False
    ) as sysconf:
        sysconf.write(
            'CARCH="x86_64"\nCHOST="x86_64-pc-linux-gnu"\n'
            f"OPTIONS={options}\n"
        )
    try:
        profile = {"CC": "clang", "CXX": "clang++",
                   "CFLAGS": "-O2", "LDFLAGS": "-fuse-ld=lld"}
        with emit_makepkg_conf(
            profile, active_consumes=None, system_conf_path=sysconf.name
        ) as path:
            emitted = next(
                ln for ln in Path(path).read_text(encoding="utf-8").splitlines()
                if ln.startswith("OPTIONS=")
            )
    finally:
        Path(sysconf.name).unlink()
    # Verbatim: lto stays lto (not !lto) and no token is dropped.
    assert emitted == f"OPTIONS={options}"


def test_source_date_epoch_not_stripped_from_build_env():
    """SOURCE_DATE_EPOCH is not among the keys invoke_makepkg scrubs.

    invoke_makepkg starts from os.environ.copy() and removes only
    makepkg-/toolchain-managed keys. SOURCE_DATE_EPOCH (the reproducible-build
    clock makepkg honours) must survive so packages built through sysforge stay
    reproducible.
    """
    from sysforge.primitives.profile import CONF_KEY_MAP

    stripped = CONF_KEY_MAP.get("makepkg", set()) | CONF_KEY_MAP.get("toolchain", set())
    assert "SOURCE_DATE_EPOCH" not in stripped


# ---------------------------------------------------------------------------
# systemd.resource-control(5) — cgroup is the primary tier for build resource
# enforcement (standards row 19 / 2.3.0-F9). A configured build ceiling
# (cpu_quota or mem_limit) must reach the makepkg fork tree via a systemd-run
# --scope cgroup (CPUQuota=/MemoryMax=), not solely via an escapable RLIMIT_AS
# preexec, whenever systemd-run is available.


def test_mem_limit_enforced_via_cgroup_scope_when_systemd_available(monkeypatch):
    """A mem_limit alone earns a MemoryMax cgroup scope, not just the rlimit."""
    import sysforge.primitives.build_throttle as bt

    monkeypatch.setattr(bt.shutil, "which", lambda name: "/usr/bin/" + name)
    throttle = bt.BuildThrottle(mem_limit_bytes=24 * 1024 ** 3)
    argv = bt.wrapper_argv(throttle)
    assert argv[:4] == ["systemd-run", "--scope", "--user", "--quiet"]
    assert f"MemoryMax={24 * 1024 ** 3}" in argv
    # The cgroup owns the cap, so the rlimit preexec is suppressed (no double-apply).
    assert bt.resolve_child_mem_cap(throttle) is None


_REPO = Path(__file__).resolve().parent.parent


def _load_check_standards():
    """Load tools/check_standards.py as a module, registered in sys.modules.

    Registration is required so dataclasses (e.g. Finding) can resolve their
    deferred `from __future__ import annotations` string annotations against
    the module's own namespace. That same early registration is why a failed
    exec must be unregistered: a half-built husk left in sys.modules turns one
    ImportError into an AttributeError from every later caller (2.6.1-B14).

    tools/ goes on sys.path because check_standards.py imports its sibling
    _semver_vocab; without it this file only passes when some *other* test
    module happens to be collected first.
    """
    import importlib.util
    import sys
    tools = str(_REPO / "tools")
    if tools not in sys.path:
        sys.path.insert(0, tools)
    spec = importlib.util.spec_from_file_location(
        "check_standards", _REPO / "tools" / "check_standards.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    try:
        spec.loader.exec_module(mod)
    except BaseException:
        sys.modules.pop(spec.name, None)
        raise
    return mod


def test_this_file_runs_in_isolation():
    """This file passes on its own, not just when the full suite orders it right.

    Guards 2.6.1-B14: _load_check_standards() must be self-sufficient. The
    subprocess deselects this very test so the nested run cannot recurse.
    """
    selfid = f"tests/{Path(__file__).name}::{test_this_file_runs_in_isolation.__name__}"
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", f"tests/{Path(__file__).name}",
         "--deselect", selfid, "-q", "-p", "no:cacheprovider"],
        cwd=_REPO, capture_output=True, text=True,
    )
    assert proc.returncode == 0, proc.stdout[-4000:] + proc.stderr[-2000:]


def test_run_seam_flags_string_command(tmp_path):
    """A subprocess call with a string first-arg (shell-string form) is flagged."""
    repo = tmp_path
    (repo / "sysforge").mkdir()
    (repo / "sysforge" / "bad.py").write_text(
        "import subprocess\n"
        "subprocess.run('echo hi')\n",
        encoding="utf-8",
    )
    mod = _load_check_standards()
    findings = mod.check_run_seam(repo)
    assert any("bad.py" in f.location for f in findings), findings


def test_run_seam_flags_unjustified_shell_true(tmp_path):
    """shell=True without a `# noqa: S602` and outside the allowlist is flagged."""
    repo = tmp_path
    (repo / "sysforge").mkdir()
    (repo / "sysforge" / "bad2.py").write_text(
        "import subprocess\n"
        "subprocess.run(['sh', '-c', 'x'], shell=True)\n",
        encoding="utf-8",
    )
    mod = _load_check_standards()
    findings = mod.check_run_seam(repo)
    assert any("bad2.py" in f.location for f in findings), findings


def test_run_seam_allows_list_form(tmp_path):
    """A plain argv-list call is not flagged."""
    repo = tmp_path
    (repo / "sysforge").mkdir()
    (repo / "sysforge" / "good.py").write_text(
        "import subprocess\n"
        "from sysforge.primitives.resource_guard import lift_for_child\n"
        "subprocess.run(['pacman', '-Q'], preexec_fn=lift_for_child)\n",
        encoding="utf-8",
    )
    mod = _load_check_standards()
    findings = mod.check_run_seam(repo)
    assert not findings, findings


def test_run_seam_flags_spawn_without_preexec(tmp_path):
    """3.4.0-B11: a spawn with no ``preexec_fn=`` would inherit the controller's
    2 GiB RLIMIT_AS (pacman -> DKMS -> ld.lld OOM), so it is flagged."""
    repo = tmp_path
    (repo / "sysforge").mkdir()
    (repo / "sysforge" / "capped.py").write_text(
        "import subprocess as _sp\n"
        "_sp.Popen(['pacman', '-Syu'])\n",
        encoding="utf-8",
    )
    mod = _load_check_standards()
    findings = mod.check_run_seam(repo)
    assert any("capped.py" in f.location and "preexec_fn" in f.message
               for f in findings), findings


def test_run_seam_flags_string_command_via_module_alias(tmp_path):
    """An aliased module import (`import subprocess as _sp`) doesn't evade the check."""
    repo = tmp_path
    (repo / "sysforge").mkdir()
    (repo / "sysforge" / "aliased.py").write_text(
        "import subprocess as _sp\n"
        "_sp.run('echo hi')\n",
        encoding="utf-8",
    )
    mod = _load_check_standards()
    findings = mod.check_run_seam(repo)
    assert any("aliased.py" in f.location for f in findings), findings


def test_run_seam_flags_string_command_via_direct_import(tmp_path):
    """A direct func import (`from subprocess import run`) doesn't evade the check."""
    repo = tmp_path
    (repo / "sysforge").mkdir()
    (repo / "sysforge" / "direct.py").write_text(
        "from subprocess import run\n"
        "run('echo hi')\n",
        encoding="utf-8",
    )
    mod = _load_check_standards()
    findings = mod.check_run_seam(repo)
    assert any("direct.py" in f.location for f in findings), findings


def _privilege_seam_flags(src: str) -> list:
    import ast
    mod = _load_check_standards()
    tree = ast.parse(src)
    return mod._privilege_seam_findings_for_tree(tree, "sysforge/x.py")


def test_privilege_seam_flags_raw_sudo_list():
    assert _privilege_seam_flags('subprocess.run(["sudo", "pacman", "-Syu"])')


def test_privilege_seam_allows_auth_probe_v():
    assert not _privilege_seam_flags('subprocess.run(["sudo", "-v"])')


def test_privilege_seam_allows_auth_probe_n_true():
    assert not _privilege_seam_flags('subprocess.run(["sudo", "-n", "true"])')


def test_privilege_seam_allows_drop_privilege_any_user():
    assert not _privilege_seam_flags(
        'subprocess.run(["sudo", "-u", cfg.username, "git", "clone"])'
    )


def test_privilege_seam_ignores_non_first_sudo():
    # a "sudo" string that is not the argv[0] literal is not an escalation prefix
    assert not _privilege_seam_flags('x = ["--flag", "sudo", "thing"]')


def test_privilege_seam_behaviour():
    """Row 18: privileged_argv is the escalation authority."""
    from unittest.mock import patch

    from sysforge.primitives import privilege
    with patch("sysforge.primitives.privilege.os.geteuid", return_value=1000):
        assert privilege.privileged_argv(["pacman", "-Syu"])[0] == "sudo"
    with patch("sysforge.primitives.privilege.os.geteuid", return_value=0):
        assert privilege.privileged_argv(["pacman", "-Syu"]) == ["pacman", "-Syu"]


def test_journald_mirror_emits_only_for_sentinel_verbs(tmp_path, monkeypatch):
    """STD row 20: run_verb mirrors sentinel-gated verbs to journald, and only those.

    Structural invariant — emission is keyed off ``requires_sentinel``, not a
    hard-coded verb list — so it cannot rot as verbs are added.
    """
    from contextlib import nullcontext

    from sysforge.verbs import runner
    from sysforge.verbs.base import ExecResult, PreCheckResult, Verb

    calls: list[tuple[str, str | None, int]] = []
    monkeypatch.setattr(
        runner.journal, "record_verb",
        lambda verb, target, exit_code: calls.append((verb, target, exit_code)),
    )
    # Isolate from the real sentinel file lifecycle.
    monkeypatch.setattr(runner, "sentinel_scope", lambda *a, **k: nullcontext())

    class _Mut(Verb):
        name = "mut"
        requires_sentinel = True

        def pre_check(self, args):
            return PreCheckResult()

        def execute(self, args, pre):
            return ExecResult(exit_code=0)

        def journal_target(self, args):
            return "widget"

    class _Ro(Verb):
        name = "ro"
        requires_sentinel = False

        def pre_check(self, args):
            return PreCheckResult()

        def execute(self, args, pre):
            return ExecResult(exit_code=0)

    from cli_args import cli_args
    args = cli_args("state", "repair", "--dry-run", state_dir=str(tmp_path))

    assert runner.run_verb(_Mut(), args) == 0
    assert runner.run_verb(_Ro(), args) == 0

    assert calls == [("mut", "widget", 0)]  # ro emitted nothing


def test_qkk_mtree_contract_backup_and_missing_classification(monkeypatch):
    """STD row 22: the `pacman -Qkk` / libalpm mtree contract is consumed with
    pacman's own backup-vs-altered classification (backup edits are expected;
    a missing package-owned file is an integrity error)."""
    from types import SimpleNamespace

    from sysforge.primitives import diagnostics as diag
    from sysforge.primitives import pkgfiles_probe

    monkeypatch.setattr(pkgfiles_probe, "_run", lambda packages: SimpleNamespace(
        stdout="backup file: pacman: /etc/pacman.conf (SHA256 checksum mismatch)\n",
        stderr="warning: coreutils: /usr/bin/ls (No such file or directory)\n",
        returncode=1,
    ))
    findings = {f.check_id: f for f in pkgfiles_probe.collect_integrity_findings()}
    assert findings["integrity_backup_edited"].severity == diag.SEV_INFO
    assert findings["integrity_missing"].severity == diag.SEV_ERROR


# ---------------------------------------------------------------------------
# distro_portability group — Arch-derivative portability (STD row 23)
#
# Three sub-invariants: (a) no hardcoded sync-repo names, (b) the system
# makepkg.conf is the merge baseline, (c) distro identity from os-release(5)
# through one primitive.
# ---------------------------------------------------------------------------

def _repo_with_os_release_home(tmp_path):
    """A synthetic repo whose os-release home exists, so only the module under
    test can produce a finding."""
    home = tmp_path / "sysforge" / "primitives" / "os_release.py"
    home.parent.mkdir(parents=True)
    home.write_text('P = "/etc/os-release"\nQ = "/usr/lib/os-release"\n',
                    encoding="utf-8")
    return tmp_path


def test_distro_portability_c_allows_the_one_home(tmp_path):
    repo = _repo_with_os_release_home(tmp_path)
    mod = _load_check_standards()
    assert mod._check_identity_home(repo) == []


def test_distro_portability_c_flags_os_release_read_elsewhere(tmp_path):
    repo = _repo_with_os_release_home(tmp_path)
    (repo / "sysforge" / "sneaky.py").write_text(
        'from pathlib import Path\n'
        'ID = Path("/etc/os-release").read_text()\n',
        encoding="utf-8",
    )
    mod = _load_check_standards()
    findings = mod._check_identity_home(repo)
    assert any("sneaky.py" in f.location for f in findings), findings


def test_distro_portability_c_flags_arch_release_marker(tmp_path):
    """/etc/arch-release identifies nothing — derivatives ship it too."""
    repo = _repo_with_os_release_home(tmp_path)
    (repo / "sysforge" / "sniff.py").write_text(
        'from pathlib import Path\n'
        'IS_ARCH = Path("/etc/arch-release").exists()\n',
        encoding="utf-8",
    )
    mod = _load_check_standards()
    findings = mod._check_identity_home(repo)
    assert any("sniff.py" in f.location for f in findings), findings


def test_distro_portability_c_flags_missing_home(tmp_path):
    (tmp_path / "sysforge").mkdir()
    mod = _load_check_standards()
    findings = mod._check_identity_home(tmp_path)
    assert any("os_release.py" in f.location for f in findings), findings


# --- sub-invariant (a): no hardcoded sync-repo names ------------------------

def _repo_with_pacman_home(tmp_path):
    """Synthetic repo carrying the allowlisted repo-name fallback."""
    home = tmp_path / "sysforge" / "primitives" / "pacman.py"
    home.parent.mkdir(parents=True)
    home.write_text('def _read_sync_repo_names():\n    return ["core", "extra"]\n',
                    encoding="utf-8")
    return tmp_path


def test_distro_portability_a_allows_the_pacman_fallback(tmp_path):
    repo = _repo_with_pacman_home(tmp_path)
    mod = _load_check_standards()
    assert mod._check_repo_name_literals(repo) == []


def test_distro_portability_a_flags_repo_name_list_elsewhere(tmp_path):
    repo = _repo_with_pacman_home(tmp_path)
    (repo / "sysforge" / "deps.py").write_text(
        'SYNC_REPOS = ["core", "extra", "multilib"]\n', encoding="utf-8")
    mod = _load_check_standards()
    findings = mod._check_repo_name_literals(repo)
    assert len(findings) == 3, findings
    assert all("deps.py" in f.location for f in findings)


def test_distro_portability_a_flags_repo_name_comparison(tmp_path):
    """The failure class: deciding repo-vs-AUR by comparing a repo name."""
    repo = _repo_with_pacman_home(tmp_path)
    (repo / "sysforge" / "split.py").write_text(
        'def is_repo(db):\n    return db == "extra"\n', encoding="utf-8")
    mod = _load_check_standards()
    findings = mod._check_repo_name_literals(repo)
    assert any("split.py" in f.location for f in findings), findings


def test_distro_portability_a_ignores_non_decision_strings(tmp_path):
    """A bare string that isn't a repo-name decision is not a violation —
    'extra' and 'core' are ordinary English words."""
    repo = _repo_with_pacman_home(tmp_path)
    (repo / "sysforge" / "prose.py").write_text(
        'def f(**kw):\n'
        '    msg = "extra"\n'
        '    return kw.get("core")\n',
        encoding="utf-8",
    )
    mod = _load_check_standards()
    assert mod._check_repo_name_literals(repo) == []


# --- sub-invariant (b): system makepkg.conf is the merge baseline -----------

_EMITTER_OK = (
    'from sysforge.primitives.config import parse_system_makepkg_conf\n'
    'def emit():\n'
    '    system_assignments = parse_system_makepkg_conf(None)\n'
    '    lines = []\n'
    '    for key, raw_val in system_assignments.items():\n'
    '        lines.append(f"{key}={raw_val}")\n'
    '    return lines\n'
)


def _repo_with_emitter(tmp_path, emitter_src=_EMITTER_OK, conf_home=True):
    prim = tmp_path / "sysforge" / "primitives"
    prim.mkdir(parents=True)
    (prim / "makepkg_conf.py").write_text(emitter_src, encoding="utf-8")
    if conf_home:
        (prim / "config.py").write_text(
            'from pathlib import Path\n'
            'SYSTEM_MAKEPKG_CONF = Path("/etc/makepkg.conf")\n',
            encoding="utf-8")
    return tmp_path


def test_distro_portability_b_allows_baseline_merge(tmp_path):
    repo = _repo_with_emitter(tmp_path)
    mod = _load_check_standards()
    assert mod._check_makepkg_baseline(repo) == []


def test_distro_portability_b_flags_conf_path_outside_config(tmp_path):
    repo = _repo_with_emitter(tmp_path)
    (repo / "sysforge" / "peek.py").write_text(
        'from pathlib import Path\n'
        'CONF = Path("/etc/makepkg.conf").read_text()\n',
        encoding="utf-8",
    )
    mod = _load_check_standards()
    findings = mod._check_makepkg_baseline(repo)
    assert any("peek.py" in f.location for f in findings), findings


def test_distro_portability_b_flags_dropped_baseline_load(tmp_path):
    """An emitter that stops loading the system conf replaces the derivative's
    -march/LTO defaults instead of overriding them."""
    repo = _repo_with_emitter(tmp_path, emitter_src=(
        'def emit():\n'
        '    system_assignments = {}\n'
        '    for key, raw_val in system_assignments.items():\n'
        '        pass\n'
    ))
    mod = _load_check_standards()
    findings = mod._check_makepkg_baseline(repo)
    assert any("parse_system_makepkg_conf" in f.message for f in findings), findings


def test_distro_portability_b_flags_unemitted_baseline(tmp_path):
    """Loading the baseline but not writing it out drops every key the
    derivative set — a read alone is not a merge."""
    repo = _repo_with_emitter(tmp_path, emitter_src=(
        'from sysforge.primitives.config import parse_system_makepkg_conf\n'
        'def emit():\n'
        '    system_assignments = parse_system_makepkg_conf(None)\n'
        '    return ["CFLAGS=-O2"]\n'
    ))
    mod = _load_check_standards()
    findings = mod._check_makepkg_baseline(repo)
    assert any("iterates system_assignments" in f.message for f in findings), findings


def test_distro_portability_b_flags_missing_emitter(tmp_path):
    (tmp_path / "sysforge").mkdir()
    mod = _load_check_standards()
    findings = mod._check_makepkg_baseline(tmp_path)
    assert any("makepkg_conf.py" in f.location for f in findings), findings


# --- the whole group on the shipped tree ------------------------------------

def test_distro_portability_clean_on_the_real_tree():
    """The shipped tree conforms to all three sub-invariants."""
    from pathlib import Path
    mod = _load_check_standards()
    assert mod.check_distro_portability(Path()) == []


def test_deprecations_group_passes_on_this_repo():
    """Row 24 — the committed registry is internally consistent."""
    import sys
    from pathlib import Path
    repo = Path(__file__).resolve().parent.parent
    sys.path.insert(0, str(repo / "tools"))
    try:
        import check_standards as cs
    finally:
        sys.path.pop(0)
    findings = cs.check_deprecations(repo)
    errors = [f for f in findings if f.severity == "error"]
    assert not errors, "\n".join(f"{f.location}: {f.message}" for f in errors)


def test_deprecations_registry_parse_finds_every_record():
    """A check that cannot fail is worse than no check: the AST parse must find
    the same number of records the module exposes at runtime."""
    import sys
    from pathlib import Path
    from sysforge.primitives import deprecations as dep
    repo = Path(__file__).resolve().parent.parent
    sys.path.insert(0, str(repo / "tools"))
    try:
        import check_standards as cs
    finally:
        sys.path.pop(0)
    assert len(cs._parse_registry(repo)) == len(dep._REGISTRY)


def test_deprecations_group_flags_unregistered_warn_used(tmp_path):
    """An unregistered warn_used literal is an R1 error."""
    import sys
    from pathlib import Path
    repo = Path(__file__).resolve().parent.parent
    sys.path.insert(0, str(repo / "tools"))
    try:
        import check_standards as cs
    finally:
        sys.path.pop(0)
    # Synthetic tree: an empty registry plus one warn_used call.
    (tmp_path / "sysforge" / "primitives").mkdir(parents=True)
    (tmp_path / "sysforge" / "primitives" / "deprecations.py").write_text(
        "_REGISTRY = ()\n", encoding="utf-8")
    (tmp_path / "sysforge" / "caller.py").write_text(
        'deprecations.warn_used("ghost.surface")\n', encoding="utf-8")
    msgs = [f.message for f in cs.check_deprecations(tmp_path)]
    assert any("ghost.surface" in m for m in msgs)


@pytest.mark.parametrize(("source", "clean"), [
    ("_REGISTRY = ()\n", True),
    ("_REGISTRY: tuple[Deprecation, ...] = ()\n", True),
    ("_REGISTRY = _build()\n", False),
    ("_REGISTRY = (\n", False),
])
def test_deprecations_declared_empty_registry_is_clean(tmp_path, source, clean):
    """3.5.0-F16 retired the last surface: a registry written as an empty tuple
    is clean, while one the parser cannot read stays an error in both groups."""
    import sys
    from pathlib import Path
    repo = Path(__file__).resolve().parent.parent
    sys.path.insert(0, str(repo / "tools"))
    try:
        import check_standards as cs
    finally:
        sys.path.pop(0)
    (tmp_path / "sysforge" / "primitives").mkdir(parents=True)
    (tmp_path / "sysforge" / "primitives" / "deprecations.py").write_text(
        source, encoding="utf-8")
    unreadable = [f for f in cs.check_deprecations(tmp_path)
                  if "registry parse found no records" in f.message]
    assert (not unreadable) is clean


def test_deprecations_flags_overdue_removal_at_target_version(tmp_path):
    """R3 — a compat surface still present at its removal version is an error.

    Built against a SYNTHETIC registry in tmp_path, not the live one. The live
    registry's compat half is empty as of the 2.6.1-F5 sweep, so asserting
    against it would assert `0 == 0` — the gate that blocks a mis-scheduled
    major release would have no coverage at all, and would keep passing if R3
    stopped firing entirely. This mirrors the synthetic-tree pattern
    `test_deprecations_group_flags_unregistered_warn_used` already uses, and it
    cannot go vacuous again as the real registry changes.
    """
    import sys
    from pathlib import Path
    repo = Path(__file__).resolve().parent.parent
    sys.path.insert(0, str(repo / "tools"))
    try:
        import check_standards as cs
    finally:
        sys.path.pop(0)

    (tmp_path / "sysforge" / "primitives").mkdir(parents=True)
    (tmp_path / "sysforge" / "primitives" / "deprecations.py").write_text(
        "COMPAT = 'compat'\n"
        "SHIM = 'shim'\n"
        "_REGISTRY = (\n"
        "    Deprecation(surface='cfg.old_key', kind='config_key', function=COMPAT,\n"
        "                deprecated_in='1.0.0', removed_in='3.0.0',\n"
        "                replacement='cfg.new_key'),\n"
        "    Deprecation(surface='cfg.not_yet', kind='config_key', function=COMPAT,\n"
        "                deprecated_in='2.0.0', removed_in='4.0.0',\n"
        "                replacement='cfg.newer_key'),\n"
        ")\n", encoding="utf-8")
    # Both surfaces are still "present": each has a live warn_used call site.
    (tmp_path / "sysforge" / "caller.py").write_text(
        "deprecations.warn_used('cfg.old_key')\n"
        "deprecations.warn_used('cfg.not_yet')\n", encoding="utf-8")

    findings = cs.check_deprecations(tmp_path, target_version="3.0.0")
    overdue = [f for f in findings if "still" in f.message and "present" in f.message]

    # Exactly the surface whose removed_in has arrived, and only that one.
    assert len(overdue) == 1, f"expected 1 overdue at 3.0.0, got {overdue}"
    assert any("cfg.old_key" in f.message for f in overdue)
    # A removal still in the future must NOT be reported.
    assert not any("cfg.not_yet" in f.message for f in overdue)


def test_deprecations_r3_silent_before_the_removal_version(tmp_path):
    """The same synthetic registry produces no overdue finding at 2.9.0.

    Pins that R3 is gated on the target version rather than firing for every
    compat record it sees — without this, a check that always errored would
    satisfy the test above.
    """
    import sys
    from pathlib import Path
    repo = Path(__file__).resolve().parent.parent
    sys.path.insert(0, str(repo / "tools"))
    try:
        import check_standards as cs
    finally:
        sys.path.pop(0)

    (tmp_path / "sysforge" / "primitives").mkdir(parents=True)
    (tmp_path / "sysforge" / "primitives" / "deprecations.py").write_text(
        "COMPAT = 'compat'\n"
        "_REGISTRY = (\n"
        "    Deprecation(surface='cfg.old_key', kind='config_key', function=COMPAT,\n"
        "                deprecated_in='1.0.0', removed_in='3.0.0',\n"
        "                replacement='cfg.new_key'),\n"
        ")\n", encoding="utf-8")
    (tmp_path / "sysforge" / "caller.py").write_text(
        "deprecations.warn_used('cfg.old_key')\n", encoding="utf-8")

    findings = cs.check_deprecations(tmp_path, target_version="2.9.0")
    overdue = [f for f in findings if "still" in f.message and "present" in f.message]
    assert overdue == [], f"R3 fired before the removal version: {overdue}"


def test_live_registry_has_no_overdue_compat_surface_at_3_0_0():
    """The shipped tree is clean against the gate that blocks the 3.0.0 release.

    Complements the synthetic tests above: they prove R3 *can* fire, this proves
    it does not fire on what we are about to ship.
    """
    import sys
    from pathlib import Path
    repo = Path(__file__).resolve().parent.parent
    sys.path.insert(0, str(repo / "tools"))
    try:
        import check_standards as cs
    finally:
        sys.path.pop(0)
    findings = cs.check_deprecations(repo, target_version="3.0.0")
    assert [f.message for f in findings] == []


def test_target_version_rejects_malformed_value():
    import subprocess
    import sys
    from pathlib import Path
    repo = Path(__file__).resolve().parent.parent
    r = subprocess.run(
        [sys.executable, "tools/check_standards.py",
         "--check=deprecations", "--target-version=not-a-version"],
        cwd=repo, capture_output=True, text=True)
    assert r.returncode == 2, r.stdout + r.stderr


# ---------------------------------------------------------------------------
# release_gates group — release-gate completeness (STD row 27, 3.2.0-STD1)
# ---------------------------------------------------------------------------

def _release_gate_repo(tmp_path, prereqs, release_calls):
    (tmp_path / "tools").mkdir()
    (tmp_path / "Makefile").write_text(
        f"pre-release: {' '.join(prereqs)} ## Composite gate\n"
    )
    (tmp_path / "tools" / "release.sh").write_text("".join(
        f"if ! make --no-print-directory {t} >&2; then exit 1; fi\n"
        for t in release_calls
    ))
    return tmp_path


def test_release_gates_clean_on_the_real_tree():
    """Every static-analysis gate `make pre-release` runs is also enforced by
    the release script — the gap that let v3.2.0 ship four pyright errors."""
    from pathlib import Path
    mod = _load_check_standards()
    assert mod.check_release_gates(Path(__file__).resolve().parent.parent) == []


def test_release_gates_flags_a_pre_release_gate_the_script_skips(tmp_path):
    mod = _load_check_standards()
    repo = _release_gate_repo(
        tmp_path, ["lint", "typecheck", "test", "check-design"],
        ["lint", "check-design"],
    )
    findings = mod.check_release_gates(repo)
    assert [f.severity for f in findings] == ["error"]
    assert "typecheck" in findings[0].message


def test_release_gates_exempts_the_full_test_suite(tmp_path):
    """`test` is the heavier tier by design (docs/RELEASE-CHECKLIST.md)."""
    mod = _load_check_standards()
    repo = _release_gate_repo(tmp_path, ["lint", "test"], ["lint"])
    assert mod.check_release_gates(repo) == []


def test_release_gates_expands_the_gates_variable(tmp_path):
    """`pre-release: $(GATES)` (3.5.0-DEV8) is checked gate by gate, not as one
    opaque `$(GATES)` token the release script could never match."""
    mod = _load_check_standards()
    repo = _release_gate_repo(tmp_path, ["$(GATES)"], ["lint"])
    with (repo / "Makefile").open("a") as f:
        f.write("GATES := lint test check-design\n")
    findings = mod.check_release_gates(repo)
    assert [f.severity for f in findings] == ["error"]
    assert "check-design" in findings[0].message


def test_release_gates_flags_an_unpinned_type_checker(tmp_path):
    """Row 27: a blocking gate needs a deterministic tool — an unpinned
    `--with pyright` can turn a release red with no code change."""
    mod = _load_check_standards()
    repo = _release_gate_repo(tmp_path, ["typecheck"], ["typecheck"])
    with (repo / "Makefile").open("a") as f:
        f.write("typecheck:\n\tuv run --no-sync --with pyright pyright sysforge/\n")
    findings = mod.check_release_gates(repo)
    assert [f.severity for f in findings] == ["error"]
    assert "pin" in findings[0].message


def test_release_gates_accepts_a_pinned_type_checker(tmp_path):
    mod = _load_check_standards()
    repo = _release_gate_repo(tmp_path, ["typecheck"], ["typecheck"])
    with (repo / "Makefile").open("a") as f:
        f.write("PYRIGHT_VERSION := 1.1.414\n"
                "typecheck:\n"
                "\tuv run --no-sync --with pyright==$(PYRIGHT_VERSION) pyright sysforge/\n")
    assert mod.check_release_gates(repo) == []


# ---------------------------------------------------------------------------
# Row 31 — subprocess goes through primitives/run (3.2.0-F13)
# ---------------------------------------------------------------------------

REPO_ROOT = Path(__file__).resolve().parent.parent

_SEAM_MODULES = {
    "sysforge/primitives/run.py", "sysforge/primitives/pty_runner.py",
    "sysforge/primitives/privilege.py", "sysforge/primitives/sudo_session.py",
}
_BANNED = {"subprocess.run", "subprocess.Popen", "subprocess.call",
           "subprocess.check_call", "subprocess.check_output"}


def _ruff_lint_cfg():
    import tomllib
    data = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    return data["tool"]["ruff"]["lint"]


def test_subprocess_fence_rule_is_selected_and_bans_every_call_api():
    lint = _ruff_lint_cfg()
    assert "TID251" in lint["select"]
    assert set(lint["flake8-tidy-imports"]["banned-api"]) >= _BANNED


def test_subprocess_fence_exempts_only_the_seam_modules():
    """The exemption list is the seam, not a convenience: shipped code outside
    these four files needs a per-call reason instead."""
    exempt = {path for path, rules in _ruff_lint_cfg()["per-file-ignores"].items()
              if "TID251" in rules and path.startswith("sysforge/")}
    assert exempt == _SEAM_MODULES


def test_subprocess_fence_every_raw_call_names_its_reason():
    import re
    bare = []
    for py in sorted((REPO_ROOT / "sysforge").rglob("*.py")):
        for n, line in enumerate(py.read_text(encoding="utf-8").splitlines(), 1):
            m = re.search(r"noqa:[^#]*\bTID251\b(.*)$", line)
            if m and not re.search(r"[A-Za-z]{3}", m.group(1)):
                bare.append(f"{py.relative_to(REPO_ROOT)}:{n}")
    assert not bare, f"`# noqa: TID251` without a reason: {bare}"


# ---------------------------------------------------------------------------
# local_repo group (STD row 29, 3.1.0-F10)
# ---------------------------------------------------------------------------

def _local_repo_tree(tmp_path, src: str, extra: dict | None = None):
    prim = tmp_path / "sysforge" / "primitives"
    prim.mkdir(parents=True)
    (prim / "local_repo.py").write_text(src, encoding="utf-8")
    for name, text in (extra or {}).items():
        (prim / name).write_text(text, encoding="utf-8")
    return tmp_path


def test_local_repo_group_is_clean_on_the_real_repo():
    assert _load_check_standards().check_local_repo(_REPO) == []


def test_local_repo_flags_a_writable_mount(tmp_path):
    repo = _local_repo_tree(tmp_path, 'REPO_NAME = "sysforge-local"\n'
                                      'def mount_args(s):\n    return ["-d", str(s)]\n')
    found = _load_check_standards().check_local_repo(repo)
    assert any("read-write" in f.message for f in found), found


def test_local_repo_flags_a_bind_mount(tmp_path):
    repo = _local_repo_tree(tmp_path, 'REPO_NAME = "sysforge-local"\n'
                                      'ARG = "--bind=/srv/repo"\n')
    found = _load_check_standards().check_local_repo(repo)
    assert any("read-write" in f.message for f in found), found


def test_local_repo_flags_a_second_home(tmp_path):
    repo = _local_repo_tree(
        tmp_path,
        'REPO_NAME = "sysforge-local"\ndef mount_args(s):\n    return ["-D", str(s)]\n',
        extra={"other.py": 'SECTION = "[sysforge-local]"\n'})
    found = _load_check_standards().check_local_repo(repo)
    assert any("other.py" in f.location for f in found), found


# ---------------------------------------------------------------------------
# em_dash group (STD row 30, 3.4.0-DOC2)
# ---------------------------------------------------------------------------

def test_em_dash_group_is_clean_on_the_real_repo():
    assert _load_check_standards().check_em_dash(_REPO) == []


def test_em_dash_flags_readme_guides_man_and_completions(tmp_path):
    for rel in ("README.md", "docs/guides/x.md", "docs/concepts/x.md",
                "man/sysforge.1.scd.in", "man/sysforge.1", "completions/_sysforge"):
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("fine\nnot — fine\n", encoding="utf-8")
    found = _load_check_standards().check_em_dash(tmp_path)
    assert sorted(f.location for f in found) == [
        "README.md:2", "completions/_sysforge:2", "docs/concepts/x.md:2",
        "docs/guides/x.md:2",
        "man/sysforge.1.scd.in:2", "man/sysforge.1:2",
    ], found


def test_em_dash_flags_help_and_printed_text(tmp_path):
    pkg = tmp_path / "sysforge"
    pkg.mkdir()
    (pkg / "cli.py").write_text(
        'p.add_argument("--x", help="a " "b \u2014 c")\n'
        'log(f"{x} \u2014 runtime output")\n'
        'p.add_parser("y", description="ok")\n',
        encoding="utf-8")
    found = _load_check_standards().check_em_dash(tmp_path)
    assert [f.location for f in found] == ["sysforge/cli.py:1", "sysforge/cli.py:2"], found


def test_em_dash_allows_docstrings_and_bare_glyph(tmp_path):
    pkg = tmp_path / "sysforge"
    pkg.mkdir()
    (pkg / "m.py").write_text(
        '"""Module \u2014 docstring."""\n'
        'def f():\n    """Function \u2014 docstring."""\n    return x or "\u2014"\n',
        encoding="utf-8")
    assert _load_check_standards().check_em_dash(tmp_path) == []


def test_em_dash_ignores_release_notes_and_roadmap(tmp_path):
    for rel in ("ROADMAP.md", "docs/release-notes/unreleased.md"):
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("- **`1.0.0-F1` — title.**\n", encoding="utf-8")
    assert _load_check_standards().check_em_dash(tmp_path) == []


# ---------------------------------------------------------------------------
# standards_rows group (3.4.0-STD2): row numbers are unique across both tables
# ---------------------------------------------------------------------------

_ROW = "| {n} | Std | Scope | enforced | how |\n"


def _standards_tree(tmp_path, rows, next_row):
    p = tmp_path / "docs/design/21-standards.md"
    p.parent.mkdir(parents=True)
    p.write_text(
        "#### Externally-sourced\n\n| # | Standard |\n|---|---|\n"
        + "".join(_ROW.format(n=n) for n in rows[0])
        + f"\n#### SysForge-exclusive\n\nthe next row is {next_row}\n"
        "regardless of which subsection it joins\n\n| # | Standard |\n|---|---|\n"
        + "".join(_ROW.format(n=n) for n in rows[1]),
        encoding="utf-8")
    return tmp_path


def test_standards_rows_group_is_clean_on_the_real_repo():
    assert _load_check_standards().check_standards_rows(_REPO) == []


def test_standards_rows_flags_a_number_shared_across_tables(tmp_path):
    repo = _standards_tree(tmp_path, ([1, 2, 3], [3, 4]), next_row=5)
    found = _load_check_standards().check_standards_rows(repo)
    assert [f.message for f in found] == ["row 3 is used 2 times"], found


def test_standards_rows_flags_a_stale_next_row_counter(tmp_path):
    repo = _standards_tree(tmp_path, ([1, 2], [3]), next_row=3)
    found = _load_check_standards().check_standards_rows(repo)
    assert any("next row" in f.message for f in found), found


def test_standards_rows_accepts_unique_rows_and_correct_counter(tmp_path):
    repo = _standards_tree(tmp_path, ([1, 3], [2, 4]), next_row=5)
    assert _load_check_standards().check_standards_rows(repo) == []


# ---------------------------------------------------------------------------
# design_refs (3.5.0-DEV10)
# ---------------------------------------------------------------------------

def test_design_refs_group_is_clean_on_the_real_repo():
    findings = _load_check_standards().check_design_refs(_REPO)
    assert findings == [], "\n".join(f"{f.location}: {f.message}" for f in findings)


def _refs_repo(tmp_path, body):
    (tmp_path / "docs/design").mkdir(parents=True)
    (tmp_path / "docs/design/07-pipeline-layer.md").write_text(body)
    (tmp_path / "docs/design/21-standards.md").write_text("| 23 | os-release |\n")
    (tmp_path / "DESIGN.md").write_text(
        "## Drift detection\n### Runner\n**Stale-profraw post-build check.** text\n")
    return tmp_path


@pytest.mark.parametrize("ref", [
    "§Drift detection", "§Drift detection → *Toolchain drift*", "§Runner",
    "§Stale-profraw post-build check", "§07", "§pipeline-layer", "§21-standards",
    "§Standards row 23", "RFC 7231 §7.1.3 delta-seconds", "SemVer §§6–8",
    "quoted as `§Nowhere` in prose",
])
def test_design_refs_accepts(tmp_path, ref):
    repo = _refs_repo(tmp_path, f"see {ref}.\n")
    assert _load_check_standards().check_design_refs(repo) == []


@pytest.mark.parametrize("ref", [
    "§Toolchain-variant drift detection below",  # the one design 07 carried
    "§Reconvergence",                            # a heading renamed away
    "§1242–1264",                                # line numbers rot
    "§Standards row 99",
])
def test_design_refs_flags(tmp_path, ref):
    repo = _refs_repo(tmp_path, f"see {ref}.\n")
    [finding] = _load_check_standards().check_design_refs(repo)
    assert finding.group == "design_refs"


# ---------------------------------------------------------------------------
# retired_names (3.5.0-DEV12)
# ---------------------------------------------------------------------------

def test_retired_names_group_is_clean_on_the_real_repo():
    findings = _load_check_standards().check_retired_names(_REPO)
    assert findings == [], "\n".join(f"{f.location}: {f.message}" for f in findings)


def _retired_repo(tmp_path, files):
    (tmp_path / "tools").mkdir()
    (tmp_path / "tools/retired_names.toml").write_text(
        '[[retired]]\nname = "--skip-boot-audit"\nid = "3.5.0-F15"\n'
        'use = "--allow-boot-audit-failure"\nallow = ["sysforge/migrate.py"]\n')
    for rel, text in files.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text)
    return tmp_path


def test_retired_names_flags_a_leftover_in_a_comment(tmp_path):
    repo = _retired_repo(tmp_path, {"sysforge/x.py": "# pass --skip-boot-audit to go on\n"})
    [f] = _load_check_standards().check_retired_names(repo)
    assert f.location == "sysforge/x.py:1" and "--allow-boot-audit-failure" in f.message


def test_retired_names_matches_whole_words_and_honours_allows(tmp_path):
    repo = _retired_repo(tmp_path, {
        "sysforge/x.py": "--skip-boot-audit-ish and x--skip-boot-audit\n",  # other words
        "sysforge/migrate.py": "OLD = '--skip-boot-audit'\n",                # entry allow
        "docs/release-notes/v4.0.0.md": "renamed --skip-boot-audit\n",       # always allowed
        "tests/test_x.py": "assert '--skip-boot-audit' not in flags\n",       # always allowed
    })
    assert _load_check_standards().check_retired_names(repo) == []


# ---------------------------------------------------------------------------
# citations (3.5.0-DEV15)
# ---------------------------------------------------------------------------

def test_citations_group_is_clean_on_the_real_repo():
    findings = _load_check_standards().check_citations(_REPO)
    assert findings == [], "\n".join(f"{f.location}: {f.message}" for f in findings)


def _cite_repo(tmp_path, body):
    (tmp_path / "docs/design").mkdir(parents=True)
    (tmp_path / "docs/design/01-x.md").write_text(body)
    (tmp_path / "sysforge/primitives").mkdir(parents=True)
    (tmp_path / "sysforge/primitives/artifacts.py").write_text("def rehash(): pass\n")
    (tmp_path / "etc/sysforge").mkdir(parents=True)
    (tmp_path / "Makefile").write_text("vm-install-git: ## x\n\ttrue\ntest: ## y\n\ttrue\n")
    return tmp_path


@pytest.mark.parametrize("cite", [
    "`primitives/artifacts.rehash`",      # path + symbol ("rehash" ends in "sh")
    "`make test ARGS=-x`", "`make nconfig`", "`make htmldocs`",  # ours, kernel's
    "`etc/pam.d`", "`root/usr/bin`", "`and/or`",                 # not repo paths
    "`merge_config.sh`",                                          # a kernel script
    "`run.plan`", "`docs/release-notes/vX.Y.Z.md`",               # local, placeholder
    "`sysforge/_data/config-defaults`",                           # wheel-only
])
def test_citations_accepts(tmp_path, cite):
    assert _load_check_standards().check_citations(_cite_repo(tmp_path, f"see {cite}\n")) == []


@pytest.mark.parametrize("cite, expect", [
    ("`primitives/artifacts.gone`", "has no `gone`"),
    ("`make vm-install`", "did it become `vm-install-git`"),
    ("`primitives/removed.py`", "does not exist"),
    ("`converge.py`", "no such file"),
])
def test_citations_flags(tmp_path, cite, expect):
    [f] = _load_check_standards().check_citations(_cite_repo(tmp_path, f"see {cite}\n"))
    assert expect in f.message


def test_citations_are_paired_per_line_past_a_fence(tmp_path):
    """A ``` fence used to pair with the next lone backtick, shifting every
    span after it; that hid a stale path in a skill file."""
    body = "```bash\nmake test\n```\nsee `primitives/removed.py` here\n"
    [f] = _load_check_standards().check_citations(_cite_repo(tmp_path, body))
    assert "primitives/removed.py" in f.message


def test_citations_flag_a_bare_name_nothing_defines(tmp_path):
    """3.5.0-DEV15: `_confirm_or_abort` had no module to resolve against, so
    it outlived its function by years."""
    repo = _cite_repo(tmp_path, "see `_confirm_or_abort` and `rehash` and `IgnorePkg`\n")
    [f] = _load_check_standards().check_citations(repo)
    assert "_confirm_or_abort" in f.message


@pytest.mark.parametrize("where, body", [
    ("sysforge/primitives/frames.py", "def renamed():\n    # was _make_frame\n    pass\n"),
    ("sysforge/primitives/frames.py",
     'def renamed():\n    """Formerly _make_frame."""\n    pass\n'),
    ("tests/test_frames.py", 'FIXTURE = "def _make_frame(): pass"\n'),
])
def test_citations_flag_a_bare_name_only_prose_still_mentions(tmp_path, where, body):
    """4.0.0-DEV5: a renamed helper's old name lived on in comments, docstrings
    and a test fixture string, which kept stale design citations passing
    (`_verify_llvm_install` outlived its rename by two months)."""
    repo = _cite_repo(tmp_path, "see `_make_frame` here\n")
    (repo / where).parent.mkdir(parents=True, exist_ok=True)
    (repo / where).write_text(body)
    _load_check_standards()._CODE_WORDS.clear()
    [f] = _load_check_standards().check_citations(repo)
    assert "_make_frame" in f.message


@pytest.mark.parametrize("where, body", [
    ("sysforge/primitives/cfg.py", 'KEYS = {"reuse_unchanged": False}\n'),
    ("tests/conftest.py", "def reuse_unchanged():\n    pass\n"),
    ("etc/sysforge/toolchain.toml", "#reuse_unchanged = false\n"),
])
def test_citations_accept_a_name_code_or_config_carries(tmp_path, where, body):
    """A config key is a string literal in the code, a fixture an identifier
    in tests/, and a shipped key a TOML line: all real, none a definition."""
    repo = _cite_repo(tmp_path, "see `reuse_unchanged` here\n")
    (repo / where).parent.mkdir(parents=True, exist_ok=True)
    (repo / where).write_text(body)
    _load_check_standards()._CODE_WORDS.clear()
    assert _load_check_standards().check_citations(repo) == []


def test_citations_accept_a_bare_name_the_code_uses(tmp_path):
    repo = _cite_repo(tmp_path, "see `_make_frame` here\n")
    (repo / "sysforge/primitives/frames.py").write_text("def _make_frame(): pass\n")
    _load_check_standards()._CODE_WORDS.clear()
    assert _load_check_standards().check_citations(repo) == []


# ---------------------------------------------------------------------------
# design_examples (4.0.0-DEV6): a marked TOML example in docs/design/ mirrors
# the shipped config it documents.
# ---------------------------------------------------------------------------

_SHIPPED_TC = """\
# header prose — compiler: which toolchain
#compiler = "gcc"
#pgo = true
[bolt]
enabled = false
#libllvm = false
"""


def _example_repo(tmp_path, block, marker="toolchain.toml"):
    (tmp_path / "etc/sysforge").mkdir(parents=True)
    (tmp_path / "etc/sysforge/toolchain.toml").write_text(_SHIPPED_TC)
    (tmp_path / "docs/design").mkdir(parents=True)
    head = f"<!-- shipped-example: etc/sysforge/{marker} -->\n" if marker else ""
    (tmp_path / "docs/design/07-x.md").write_text(f"Intro.\n\n{head}```toml\n{block}```\n")
    return tmp_path


def _example_findings(repo):
    return _load_check_standards().check_design_examples(repo)


def test_design_example_group_is_clean_on_the_real_repo():
    findings = _example_findings(_REPO)
    assert findings == [], "\n".join(f"{f.location}: {f.message}" for f in findings)


def test_design_example_matching_shipped_passes(tmp_path):
    repo = _example_repo(tmp_path, 'compiler = "gcc"\n[bolt]\nlibllvm = false\n')
    assert _example_findings(repo) == []


def test_design_example_flags_a_key_the_shipped_file_lacks(tmp_path):
    repo = _example_repo(tmp_path, 'compiler = "gcc"\nreuse = true\n')
    [f] = _example_findings(repo)
    assert "reuse" in f.message and "07-x.md" in f.location


def test_design_example_flags_a_default_that_drifted(tmp_path):
    """The 3.5.0-F2 drift: the example kept a [packages] default the shipped
    file had changed."""
    repo = _example_repo(tmp_path, 'compiler = "llvm"\n')
    [f] = _example_findings(repo)
    assert "compiler" in f.message and '"gcc"' in f.message


def test_design_example_line_marked_example_skips_the_value(tmp_path):
    repo = _example_repo(tmp_path, '[bolt]\nenabled = true  # example: turn it on\n')
    assert _example_findings(repo) == []


def test_design_example_complete_marker_requires_every_shipped_key(tmp_path):
    repo = _example_repo(tmp_path, 'compiler = "gcc"\n',
                         marker="toolchain.toml complete")
    msgs = " ".join(f.message for f in _example_findings(repo))
    assert "pgo" in msgs and "bolt.libllvm" in msgs and "bolt.enabled" in msgs


def test_design_example_unmarked_block_is_an_error(tmp_path):
    """4.0.0-DEV9: an unmarked block was never checked, which is how design
    10's [conflict_groups] outlived the rename to [append_conflict_groups]."""
    repo = _example_repo(tmp_path, 'anything = "goes"\n', marker=None)
    [f] = _example_findings(repo)
    assert "no marker" in f.message and f.location == "docs/design/07-x.md:3"


def test_design_example_illustrative_block_is_not_checked(tmp_path):
    repo = _example_repo(tmp_path, 'anything = "goes"\n', marker=None)
    md = repo / "docs/design/07-x.md"
    md.write_text(md.read_text().replace("```toml", "<!-- illustrative -->\n```toml"))
    assert _example_findings(repo) == []


def test_design_example_multiline_commented_default_parses(tmp_path):
    """4.0.0-DEV9: `#packages = [` then `#    "a",` lines left the array open
    once only its first line was uncommented, so packages.toml never parsed."""
    repo = _example_repo(tmp_path, 'compiler = "gcc"\n')
    (repo / "etc/sysforge/toolchain.toml").write_text(
        _SHIPPED_TC + '[group.x]\n#packages = [\n#    "a",  # [not a bracket]\n#    "b",\n#]\n'
        '#[[package]]\n#name = "c"\n')
    assert _example_findings(repo) == []


def test_design_example_missing_shipped_file_is_an_error(tmp_path):
    repo = _example_repo(tmp_path, 'compiler = "gcc"\n', marker="nope.toml")
    [f] = _example_findings(repo)
    assert "nope.toml" in f.message


def test_design_example_array_of_tables_header_can_be_marked_example(tmp_path):
    repo = _example_repo(tmp_path, '[[kconfig]]  # example: overrides\noption = "X"\n')
    (repo / "etc/sysforge/toolchain.toml").write_text(
        _SHIPPED_TC + '#[[kconfig]]\n#option = "Y"\n')
    assert _example_findings(repo) == []


def test_citation_line_number_is_an_error(tmp_path):
    """4.0.0-DEV9: `config.py:91` and `build_core.py:268` had both moved; only
    the path was ever resolved."""
    cs = _load_check_standards()
    assert "::<symbol>" in cs._check_citation(tmp_path, "primitives/config.py:91")
    assert cs._check_citation(tmp_path, "build_core.py:268-270")
    assert cs._check_citation(tmp_path, "localhost:8080") is None


# ---------------------------------------------------------------------------
# design_tree (4.0.0-DEV7): design 04's Installed layout names every installed
# path and every file the code keeps in the state dir.
# ---------------------------------------------------------------------------

_TREE_04 = """## Directory Structure

### Installed

```
/usr/bin/sysforge
/etc/sysforge/
    sysforge.toml
/var/lib/sysforge/
    bench.toml
```

#### makepkg-owned paths
"""

_TREE_PKGBUILD = """package() {
    install -Dm755 x "$pkgdir/usr/bin/sysforge"
    install -Dm644 a "$_conf/sysforge.toml"
    printf 'd /var/lib/sysforge 2775 root sysforge -\\n'
}
"""

_TREE_MODULE = """FILENAME = "bench.toml"
def path(state_dir):
    return Path(state_dir) / FILENAME
"""


def _tree_repo(tmp_path, design=_TREE_04, pkgbuild=_TREE_PKGBUILD, module=_TREE_MODULE):
    (tmp_path / "docs/design").mkdir(parents=True)
    (tmp_path / "docs/design/04-directory-structure.md").write_text(design)
    (tmp_path / "PKGBUILD").write_text(pkgbuild)
    (tmp_path / "sysforge/primitives").mkdir(parents=True)
    (tmp_path / "sysforge/primitives/bench_state.py").write_text(module)
    return tmp_path


def _tree_findings(repo):
    return _load_check_standards().check_design_tree(repo)


def test_design_tree_group_is_clean_on_the_real_repo():
    findings = _tree_findings(_REPO)
    assert findings == [], "\n".join(f"{f.location}: {f.message}" for f in findings)


def test_design_tree_complete_layout_passes(tmp_path):
    assert _tree_findings(_tree_repo(tmp_path)) == []


def test_design_tree_flags_an_installed_path_it_omits(tmp_path):
    repo = _tree_repo(tmp_path, pkgbuild=_TREE_PKGBUILD.replace(
        "}", '    install -Dm644 k "$_conf/kernel.toml"\n}'))
    [f] = _tree_findings(repo)
    assert "/etc/sysforge/kernel.toml" in f.message


def test_design_tree_flags_a_state_file_it_omits(tmp_path):
    repo = _tree_repo(tmp_path, module=_TREE_MODULE + (
        'def other(state_dir):\n    return state_dir / "stage_timings.toml"\n'))
    [f] = _tree_findings(repo)
    assert "stage_timings.toml" in f.message and "bench_state.py" in f.message


def test_design_tree_ignores_a_join_not_onto_the_state_dir(tmp_path):
    repo = _tree_repo(tmp_path, module=_TREE_MODULE + (
        'def other(cache):\n    return cache / "unrelated.toml"\n'))
    assert _tree_findings(repo) == []


# ---------------------------------------------------------------------------
# design_flags (4.0.0-DEV8): a flag the design names is real, retired, passed
# to another tool by the code, or a listed external flag.
# ---------------------------------------------------------------------------

def _flags_repo(tmp_path, prose, code='ARGV = ["pacman", "--needed"]\n'):
    (tmp_path / "docs/design").mkdir(parents=True)
    (tmp_path / "docs/design/09-x.md").write_text(prose)
    (tmp_path / "tests/data").mkdir(parents=True)
    (tmp_path / "tests/data/surface.json").write_text(
        '{"commands": {"build": {"flags": {"--dry-run": null}, "positionals": {}}}}')
    (tmp_path / "sysforge").mkdir()
    (tmp_path / "sysforge/m.py").write_text(code)
    (tmp_path / "tools").mkdir()
    (tmp_path / "tools/retired_names.toml").write_text(
        '[[retired]]\nname = "--old"\nid = "1.0.0-F1"\nuse = "--new"\n')
    return tmp_path


def _flag_findings(repo):
    return _load_check_standards().check_design_flags(repo)


def test_design_flags_group_is_clean_on_the_real_repo():
    findings = _flag_findings(_REPO)
    assert findings == [], "\n".join(f"{f.location}: {f.message}" for f in findings)


def test_design_flags_accepts_real_retired_passed_and_external(tmp_path):
    repo = _flags_repo(tmp_path, "Use `--dry-run`, not `--old`; pacman gets `--needed`; "
                                 "systemd-run takes `--slice`. `sysforge build --dry-run`.\n")
    assert _flag_findings(repo) == []


def test_design_flags_flags_a_phantom_flag(tmp_path):
    """The --track-deps shape: written as sysforge's, never a flag anywhere."""
    repo = _flags_repo(tmp_path, "`sysforge build --track-deps` builds deps first.\n")
    [f] = _flag_findings(repo)
    assert "--track-deps" in f.message


def test_design_flags_a_docstring_does_not_make_a_flag_real(tmp_path):
    """The --check-drift shape: the code's docstrings repeated the phantom."""
    repo = _flags_repo(tmp_path, "The read-only `--check-drift` route.\n",
                       code='"""Read-only ``--check-drift`` returns early."""\n')
    [f] = _flag_findings(repo)
    assert "--check-drift" in f.message


def test_design_flags_skips_other_commands_and_fences(tmp_path):
    repo = _flags_repo(tmp_path, "`git merge-base --is-ancestor a b`\n\n```\nfoo --bar\n```\n")
    assert _flag_findings(repo) == []


# ---------------------------------------------------------------------------
# flag_negation (4.0.1-B7): a flag resolved against a config default by the
# store_true resolve_flag_default has its opposite, so a run can undo the config.
# ---------------------------------------------------------------------------

def _negation_repo(tmp_path, flags, code):
    (tmp_path / "tests/data").mkdir(parents=True)
    import json
    (tmp_path / "tests/data/surface.json").write_text(json.dumps({"commands": {
        "": {"flags": {"--frozen": None, "--no-frozen": None}},
        "build": {"flags": dict.fromkeys(flags)}}}))
    (tmp_path / "sysforge").mkdir()
    (tmp_path / "sysforge/m.py").write_text(code)
    return tmp_path


def _negation_findings(repo):
    return _load_check_standards().check_flag_negation(repo)


def test_flag_negation_group_is_clean_on_the_real_repo():
    findings = _negation_findings(_REPO)
    assert findings == [], "\n".join(f"{f.location}: {f.message}" for f in findings)


def test_flag_negation_flags_an_on_only_flag(tmp_path):
    """The --reuse-built shape: config can turn it on, no run can turn it off."""
    repo = _negation_repo(tmp_path, ["--abi-check"],
                          'x = resolve_flag_default(args, "abi_check", cfg, "abi_check")\n')
    [f] = _negation_findings(repo)
    assert "(`sysforge build`)" in f.message and "no --no-abi-check" in f.message


def test_flag_negation_accepts_a_pair_and_a_global_opposite(tmp_path):
    repo = _negation_repo(
        tmp_path, ["--abi-check", "--no-abi-check"],
        'a = resolve_flag_default(args, "abi_check", cfg, "abi_check")\n'
        'b = config.resolve_flag_default(args, "frozen", cfg, "freeze_sources")\n')
    assert _negation_findings(repo) == []


def test_flag_negation_flags_a_dest_no_command_has(tmp_path):
    repo = _negation_repo(tmp_path, [],
                          'x = resolve_flag_default(args, "keep_log", cfg, "persist_log")\n')
    [f] = _negation_findings(repo)
    assert "no command has --keep-log" in f.message

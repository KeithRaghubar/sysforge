"""
test_release_steps.py - tools/release_steps.sh, one subcommand per runbook block (4.0.1-DEV1).

Each code block in docs/RELEASE-CHECKLIST.md that is more than one existing
target is a `make release-<step>` target backed by a subcommand here, so a step
runs as a unit instead of a paste that can break mid-line and half-run (the
4.0.1 `sysforge-git` AUR push cloned into `/tmp/aur-sysforge-` and every later
line failed).

The script runs for real in a scaffold repo (it cd's to its own tools/.. root,
so it is copied in). `make` is replaced by a stub that logs each target and
fails the ones named in STUB_FAIL; the AUR is a local bare repo via AUR_BASE.
"""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
STEPS_SH = REPO_ROOT / "tools" / "release_steps.sh"

_STUB_MAKE = """#!/usr/bin/env bash
# Log every target; fail those listed in STUB_FAIL as target=rc pairs.
for arg in "$@"; do
    case "$arg" in -*|*=*) continue ;; esac
    echo "$arg" >> "$STUB_LOG"
    for pair in $STUB_FAIL; do
        if [[ "${pair%%=*}" == "$arg" ]]; then exit "${pair#*=}"; fi
    done
    if [[ -n "${STUB_TOUCH:-}" && "$arg" == "design" ]]; then echo moved >> "$STUB_TOUCH"; fi
done
exit 0
"""


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True, capture_output=True, text=True,
    ).stdout.strip()


def _init(repo: Path, branch: str = "main") -> None:
    _git(repo, "init", "-q", "-b", branch)
    _git(repo, "config", "user.email", "t@example.invalid")
    _git(repo, "config", "user.name", "t")
    _git(repo, "config", "commit.gpgsign", "false")


@pytest.fixture
def scaffold(tmp_path):
    repo = tmp_path / "repo"
    (repo / "tools").mkdir(parents=True)
    shutil.copy(STEPS_SH, repo / "tools" / "release_steps.sh")
    (repo / "pyproject.toml").write_text('[project]\nname = "scaffold"\nversion = "0.1.1"\n')
    (repo / "PKGBUILD").write_text("pkgname=sysforge\npkgver=0.1.1\n")
    (repo / "PKGBUILD-git").write_text("pkgname=sysforge-git\npkgver=0.1.1.r0.g0000000\n")
    (repo / "sysforge.install").write_text("post_install() { :; }\n")
    (repo / ".gitignore").write_text(".SRCINFO\n.SRCINFO-git\n")
    _init(repo)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "release: v0.1.1")
    # Phase 3 leaves the .SRCINFOs behind, untracked.
    (repo / ".SRCINFO").write_text("pkgbase = sysforge\n\tpkgver = 0.1.1\n")
    (repo / ".SRCINFO-git").write_text("pkgbase = sysforge-git\n\tpkgver = 0.1.1.r0.g0000000\n")
    stub = tmp_path / "make"
    stub.write_text(_STUB_MAKE)
    stub.chmod(0o755)
    return repo


@pytest.fixture
def aur(tmp_path):
    """A local stand-in for aur.archlinux.org: one bare repo per package."""
    base = tmp_path / "aur"
    for name in ("sysforge", "sysforge-git"):
        seed = tmp_path / f"seed-{name}"
        seed.mkdir()
        _init(seed, "master")
        (seed / "PKGBUILD").write_text(f"pkgname={name}\npkgver=0.1.0\n")
        _git(seed, "add", "-A")
        _git(seed, "commit", "-q", "-m", "Update to 0.1.0")
        subprocess.run(
            ["git", "clone", "-q", "--bare", str(seed), str(base / f"{name}.git")],
            check=True,
        )
    return base


def _run(
    repo: Path, step: str, *args: str, fail: str = "", **env: str,
) -> subprocess.CompletedProcess:
    log = repo.parent / "make.log"
    full_env = {
        **os.environ,
        "MAKE": str(repo.parent / "make"),
        "STUB_LOG": str(log),
        "STUB_FAIL": fail,
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "commit.gpgsign",
        "GIT_CONFIG_VALUE_0": "false",
        # The aur-* steps commit in a fresh clone that has no user.* config;
        # CI has no global identity either, so pin one here.
        "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
        **env,
    }
    return subprocess.run(
        ["bash", "tools/release_steps.sh", step, *args],
        cwd=repo, env=full_env, capture_output=True, text=True,
    )


def _targets(repo: Path) -> list[str]:
    log = repo.parent / "make.log"
    return log.read_text().split() if log.exists() else []


def _aur_head(aur: Path, name: str) -> tuple[str, str]:
    git_dir = str(aur / f"{name}.git")
    msg = _git(Path(git_dir), "log", "-1", "--format=%s")
    pkgbuild = _git(Path(git_dir), "show", "HEAD:PKGBUILD")
    return msg, pkgbuild


def test_unknown_step_is_refused(scaffold):
    res = _run(scaffold, "frobnicate")
    assert res.returncode == 2
    assert "unknown step" in res.stderr


# --- Stage 1 / 2 ------------------------------------------------------------

def test_hygiene_refuses_a_dirty_tree(scaffold):
    (scaffold / "PKGBUILD").write_text("pkgver=edited\n")
    res = _run(scaffold, "hygiene")
    assert res.returncode != 0
    assert "PKGBUILD" in res.stderr
    assert _targets(scaffold) == []


def test_hygiene_reports_the_bump_on_a_clean_tree(scaffold):
    res = _run(scaffold, "hygiene")
    assert res.returncode == 0, res.stderr
    assert _targets(scaffold) == ["next-bump"]


def test_regen_fails_when_a_generated_file_moved(scaffold):
    res = _run(scaffold, "regen", STUB_TOUCH=str(scaffold / "DESIGN.md"))
    assert res.returncode != 0
    assert _targets(scaffold) == ["design", "roadmap-table"]
    assert "DESIGN.md" in res.stderr


def test_regen_passes_when_nothing_moved(scaffold):
    res = _run(scaffold, "regen")
    assert res.returncode == 0, res.stderr


# --- Stage 3 / 4 ------------------------------------------------------------

def test_static_runs_every_check_and_reports_each(scaffold):
    # ci-local failing must not hide the coverage and audit results: each has
    # its own checklist box.
    res = _run(scaffold, "static", fail="ci-local=1")
    assert res.returncode == 1
    assert _targets(scaffold) == ["ci-local", "coverage-ratchet", "audit"]
    assert "FAIL  ci-local" in res.stdout
    assert "ok    audit" in res.stdout


def test_coverage_restamp_records_the_suite_size(scaffold, tmp_path):
    # The stub's `test` prints a pytest summary for the step to count.
    stub = tmp_path / "make"
    stub.write_text(_STUB_MAKE.replace(
        "exit 0\n", 'echo "$*" >> "$STUB_LOG.args"\n'
        '[[ " $* " == *" test "* ]] && echo "===== 123 passed, 4 skipped in 9s ====="\nexit 0\n'))
    res = _run(scaffold, "coverage-restamp")
    assert res.returncode == 0, res.stderr
    assert "coverage-ratchet-update TESTS=123" in (tmp_path / "make.log.args").read_text()


def test_container_builds_first_and_tells_an_unavailable_harness_from_a_break(scaffold):
    res = _run(scaffold, "container", fail="container-smoke-cachyos=3")
    assert _targets(scaffold) == ["vm-pkg-stable", "container-smoke", "container-smoke-cachyos"]
    assert res.returncode == 3
    assert "harness unavailable" in res.stdout


def test_container_stops_when_the_package_does_not_build(scaffold):
    res = _run(scaffold, "container", fail="vm-pkg-stable=1")
    assert res.returncode != 0
    assert _targets(scaffold) == ["vm-pkg-stable"]


def test_vm_stable_stops_the_vm_even_when_the_test_fails(scaffold):
    res = _run(scaffold, "vm-stable", fail="vm-test=1")
    assert res.returncode != 0
    assert _targets(scaffold) == ["vm-snapshot", "vm-test", "vm-stop"]


def test_vm_stable_runs_the_sandbox_scenario_on_a_boot_of_its_own(scaffold):
    """3.5.0-DEV29: it starts from a system with no sysforge on it."""
    res = _run(scaffold, "vm-stable")
    assert res.returncode == 0, res.stderr
    assert _targets(scaffold) == ["vm-snapshot", "vm-test", "vm-stop",
                                  "vm-snapshot", "vm-e2e", "vm-stop"]


def test_vm_git_swaps_flavors_in_order(scaffold):
    res = _run(scaffold, "vm-git")
    assert res.returncode == 0, res.stderr
    assert _targets(scaffold) == [
        "vm-snapshot", "vm-pkg-all", "vm-install-stable", "vm-smoke",
        "vm-install-git", "vm-smoke", "vm-stop",
    ]


def test_vm_git_stops_the_vm_when_the_swap_fails(scaffold):
    res = _run(scaffold, "vm-git", fail="vm-install-git=1")
    assert res.returncode != 0
    assert _targets(scaffold)[-1] == "vm-stop"
    assert "vm-smoke" not in _targets(scaffold)[4:]


# --- Stage 7 ----------------------------------------------------------------

def test_pr_refuses_off_the_release_branch(scaffold):
    res = _run(scaffold, "pr")
    assert res.returncode != 0
    assert "not on release/v0.1.1" in res.stderr


def test_aur_stable_pushes_the_release(scaffold, aur):
    res = _run(scaffold, "aur-stable", AUR_BASE=str(aur))
    assert res.returncode == 0, res.stderr
    msg, pkgbuild = _aur_head(aur, "sysforge")
    assert msg == "Update to 0.1.1"
    assert "pkgver=0.1.1" in pkgbuild
    assert _git(aur / "sysforge.git", "show", "HEAD:.SRCINFO").endswith("pkgver = 0.1.1")


def test_aur_git_lands_the_suffixed_files_under_plain_names(scaffold, aur):
    res = _run(scaffold, "aur-git", AUR_BASE=str(aur))
    assert res.returncode == 0, res.stderr
    msg, pkgbuild = _aur_head(aur, "sysforge-git")
    assert msg == "Update to 0.1.1"
    assert "pkgname=sysforge-git" in pkgbuild
    files = _git(aur / "sysforge-git.git", "ls-tree", "--name-only", "HEAD").split()
    assert sorted(files) == [".SRCINFO", "PKGBUILD", "sysforge.install"]


def test_aur_push_twice_is_a_no_op(scaffold, aur):
    assert _run(scaffold, "aur-stable", AUR_BASE=str(aur)).returncode == 0
    res = _run(scaffold, "aur-stable", AUR_BASE=str(aur))
    assert res.returncode == 0, res.stderr
    assert "already at 0.1.1" in res.stdout
    assert _git(aur / "sysforge.git", "rev-list", "--count", "HEAD") == "2"


def test_aur_refuses_a_stale_srcinfo(scaffold, aur):
    # .SRCINFO is gitignored and regenerated by Phase 3; one left from the last
    # release would publish the old version's metadata with the new PKGBUILD.
    (scaffold / ".SRCINFO").write_text("pkgbase = sysforge\n\tpkgver = 0.1.0\n")
    res = _run(scaffold, "aur-stable", AUR_BASE=str(aur))
    assert res.returncode != 0
    assert ".SRCINFO" in res.stderr
    assert _aur_head(aur, "sysforge")[0] == "Update to 0.1.0"


def test_aur_refuses_a_pkgbuild_behind_pyproject(scaffold, aur):
    (scaffold / "PKGBUILD").write_text("pkgname=sysforge\npkgver=0.1.0\n")
    res = _run(scaffold, "aur-stable", AUR_BASE=str(aur))
    assert res.returncode != 0
    assert "PKGBUILD" in res.stderr


def test_aur_leaves_no_clone_behind(scaffold, aur, tmp_path):
    work = tmp_path / "tmp"
    work.mkdir()
    assert _run(scaffold, "aur-git", AUR_BASE=str(aur), TMPDIR=str(work)).returncode == 0
    assert list(work.iterdir()) == []


def test_setup_needs_a_signing_key(scaffold):
    res = _run(scaffold, "setup", HOME=str(scaffold.parent))
    assert res.returncode != 0
    assert "KEYID" in res.stderr

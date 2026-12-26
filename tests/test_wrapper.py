"""
test_wrapper.py — parametrized rule matching tests driven by _expect_* keys
in tests/data/test_profiles.toml.

Each rule in that file carries _expect_htop, _expect_lib32, and _expect_llvm
boolean annotations declaring whether that rule should match each PKGBUILD.
This test file reads those annotations and asserts accordingly, so adding a
new rule to the TOML automatically adds coverage here with no code changes.
"""
import subprocess
import tomllib
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import pytest

from sysforge.primitives.pkgbuild_meta import parse_pkgbuild
from sysforge.primitives.profile import match_rules

TESTS_DIR = Path(__file__).parent
TEST_DATA = TESTS_DIR / "data"
PROFILES_TOML = TEST_DATA / "test_profiles.toml"

PKGBUILD_PATHS = {
    "htop":  TEST_DATA / "PKGBUILDs/htop.PKGBUILD",
    "lib32": TEST_DATA / "PKGBUILDs/lib32-llvm.PKGBUILD",
    "llvm":  TEST_DATA / "PKGBUILDs/llvm.PKGBUILD",
}

# Load once at module level — TOML is static test data
with open(PROFILES_TOML, "rb") as _f:
    _config = tomllib.load(_f)

_raw_rules = _config.get("rules", [])

# Strip _expect_* keys out before passing rules to match_rules
_clean_rules = [
    {k: v for k, v in r.items() if not k.startswith("_")}
    for r in _raw_rules
]

# Parse PKGBUILDs once
_metas = {alias: parse_pkgbuild(path) for alias, path in PKGBUILD_PATHS.items()}

# Pre-compute matched rule sets for each alias
_matched_ids = {
    alias: {id(r) for r in match_rules(_metas[alias], _clean_rules)}
    for alias in _metas
}


def _build_params():
    """
    Yield (rule_index, alias, expected_match) tuples for all rules that carry
    an _expect_<alias> annotation.
    """
    params = []
    for i, rule in enumerate(_raw_rules):
        for alias in PKGBUILD_PATHS:
            key = f"_expect_{alias}"
            if key in rule:
                expected = rule[key]
                label = f"rule[{i}]({rule.get('profile','?')})__{alias}"
                params.append(pytest.param(i, alias, expected, id=label))
    return params


@pytest.mark.parametrize("rule_index,alias,expected", _build_params())
def test_rule_match(rule_index, alias, expected):
    """Assert that rule at rule_index matches/skips alias as annotated."""
    clean_rule = _clean_rules[rule_index]
    did_match = id(clean_rule) in _matched_ids[alias]
    assert did_match == expected, (
        f"Rule [{rule_index}] profile={_raw_rules[rule_index].get('profile')!r}: "
        f"expected {'MATCH' if expected else 'SKIP'} for {alias!r}, "
        f"got {'MATCH' if did_match else 'SKIP'}\n"
        f"Rule: {clean_rule}"
    )


# ---------------------------------------------------------------------------
# Interactive-failure diagnosis helpers (_effective_build_dir, _build_failed_error)
# ---------------------------------------------------------------------------

def test_effective_build_dir_uses_builddir(tmp_path):
    """With BUILDDIR set, the diagnosis dir is $BUILDDIR/<pkgbase> (where the
    meson/cmake side-car logs live), not the in-place PKGBUILD dir."""
    from sysforge.primitives.makepkg_env import _effective_build_dir

    builddir = tmp_path / "builds"
    pkgdir = tmp_path / "src" / "wayland-protocols-git"
    pkgdir.mkdir(parents=True)
    (pkgdir / "PKGBUILD").write_text("# pkgbuild\n")
    real = builddir / "wayland-protocols-git"
    (real / "src").mkdir(parents=True)

    got = _effective_build_dir(
        pkgdir / "PKGBUILD", {"BUILDDIR": str(builddir)}
    )
    assert got == real


def test_effective_build_dir_falls_back_to_pkgbuild_dir(tmp_path):
    """When the BUILDDIR candidate has no src/, fall back to the PKGBUILD dir."""
    from sysforge.primitives.makepkg_env import _effective_build_dir

    pkgdir = tmp_path / "src" / "foo-git"
    pkgdir.mkdir(parents=True)
    got = _effective_build_dir(
        pkgdir / "PKGBUILD", {"BUILDDIR": str(tmp_path / "builds")}
    )
    assert got == pkgdir


def test_build_failed_error_carries_diagnosis():
    """The abort RuntimeError preserves .diagnosis/.captured_output recovered
    from the failed build's side-car logs."""
    from sysforge.primitives.build_diag import FixSuggestion
    from sysforge.build.makepkg_wrapper import _build_failed_error

    import subprocess as _sp
    cause = _sp.CalledProcessError(4, "makepkg")
    cause.diagnosis = [FixSuggestion("toolchain:llvm-broken", "broken", "fix")]
    cause.captured_output = []
    err = _build_failed_error(cause, "[build_failed] Aborted by user after build failure")
    assert "Aborted by user" in str(err)
    assert err.diagnosis[0].signature == "toolchain:llvm-broken"
    assert err.captured_output == []


def test_build_failed_error_aborted_is_distinguishable():
    """3.2.0-B26: a user abort at the failure menu raises BuildAborted — still a
    RuntimeError with the [build_failed] text (existing handlers unchanged), but
    a distinct type so best-effort callers can re-raise it; a plain failure
    stays a bare RuntimeError."""
    import subprocess as _sp
    from sysforge.primitives.makepkg_invoke import BuildAborted, _build_failed_error

    cause = _sp.CalledProcessError(4, "makepkg")
    aborted = _build_failed_error(
        cause, "[build_failed] Aborted by user after build failure", aborted=True,
    )
    assert isinstance(aborted, BuildAborted)
    assert isinstance(aborted, RuntimeError)
    assert str(aborted).startswith("[build_failed]")
    assert not isinstance(_build_failed_error(cause), BuildAborted)


# ---------------------------------------------------------------------------
# _maybe_patch_build_linker
# ---------------------------------------------------------------------------

from sysforge.build import makepkg_wrapper


# ---------------------------------------------------------------------------
# _pkgname_from_meta — recovery-prompt label source (2.0.1-B2)
# ---------------------------------------------------------------------------


def test_pkgname_from_meta_falls_back_to_pkgname_without_pkgbase():
    # 2.0.1-B2 regression: a patched/renamed PKGBUILD (built from a
    # PKGBUILD.sysforge overlay) may carry no `pkgbase` global. The recovery
    # menu label must still name the package via `pkgname`, not degrade to the
    # PKGBUILD filename. The wrapper feeds this resolver's result as the
    # recovery `pkgbase=` label, so guarding it here guards the prompt.
    meta = {"globals": {"pkgname": "htop"}}
    assert makepkg_wrapper._pkgname_from_meta(meta) == "htop"


def test_pkgname_from_meta_prefers_pkgbase_and_never_returns_none():
    assert makepkg_wrapper._pkgname_from_meta(
        {"globals": {"pkgbase": "llvm", "pkgname": ["llvm", "llvm-libs"]}}
    ) == "llvm"
    # Ultimate fallback is a sentinel string, never None/empty — so the
    # downstream `label = pkgbase or <filename>` never lands on the filename.
    assert makepkg_wrapper._pkgname_from_meta({"globals": {}}) == "unknown"
    assert makepkg_wrapper._pkgname_from_meta(None) == "unknown"


def test_record_build_state_threads_measured_duration(tmp_path, monkeypatch):
    """_record_build_state passes the measured build_elapsed into bs.record()
    as build_seconds (1.2.0-F21). Spies BuildState.record to capture kwargs."""
    import sysforge.primitives.build_state as bs_mod

    captured = {}

    class _SpyState(bs_mod.BuildState):
        def record(self, *a, **k):
            captured.update(k)

        def save(self):
            pass

    monkeypatch.setattr(bs_mod, "BuildState", _SpyState)

    pkgbuild = tmp_path / "PKGBUILD"
    pkgbuild.write_text("pkgname=foo\npkgver=1\npkgrel=1\n")

    options = makepkg_wrapper.BuildOptions(
        state_dir=None,
        source=None,
        owner_stage=None,
        toolchain_variant=None,
        toolchain_fingerprint=None, record_toolchain_variant=None,
    )
    pkgmeta = {"globals": {"pkgname": "foo", "pkgbase": "foo",
                           "pkgver": "1", "pkgrel": "1", "epoch": "0"}}

    makepkg_wrapper._record_build_state(
        pkgbuild, pkgmeta, None, options,
        rename=None, record_build_mode=None, build_elapsed=123,
    )

    assert captured["build_seconds"] == 123
    assert isinstance(captured["build_seconds"], int)


def test_record_build_state_failure_is_an_error(tmp_path, monkeypatch, capsys):
    """3.5.0-B135: a build whose record could not be written was reported with
    warn(), hidden at the default verbosity, so the build looked fine while the
    package was silently left unmaintained."""
    import sysforge.primitives.build_state as bs_mod
    from sysforge import log

    class _FailingState(bs_mod.BuildState):
        def save(self):
            raise RuntimeError("cannot write /x/build_state.toml: Permission denied")

    monkeypatch.setattr(bs_mod, "BuildState", _FailingState)
    monkeypatch.setattr(log, "_VERBOSITY", 0)
    pkgbuild = tmp_path / "PKGBUILD"
    pkgbuild.write_text("pkgname=foo\npkgver=1\npkgrel=1\n")
    options = makepkg_wrapper.BuildOptions(
        state_dir=None, source=None, owner_stage=None, toolchain_variant=None,
        toolchain_fingerprint=None, record_toolchain_variant=None,
    )
    pkgmeta = {"globals": {"pkgname": "foo", "pkgbase": "foo",
                           "pkgver": "1", "pkgrel": "1", "epoch": "0"}}

    makepkg_wrapper._record_build_state(
        pkgbuild, pkgmeta, None, options,
        rename=None, record_build_mode=None, build_elapsed=1,
    )

    out = capsys.readouterr()
    shown = out.out + out.err
    assert "[ERROR]" in shown and "build_state.toml" in shown


@pytest.mark.parametrize("active, cc, owner, recorded, fingerprint", [
    ("pgo_llvm", "gcc", None, "gcc", None),           # --toolchain gcc on llvm
    ("gcc", "clang", None, "stock_llvm", None),       # --toolchain llvm on gcc
    ("pgo_llvm", "clang", None, "pgo_llvm", "fp"),    # same family: unchanged
    ("gcc", "gcc", None, "gcc", "fp"),
    ("pgo_llvm", "gcc", "kernel", "gcc", None),       # a gcc kernel (3.5.0-B126)
    ("pgo_llvm", "gcc", "toolchain", "pgo_llvm", "fp"),  # the stage's own variants
    ("system", "gcc", None, "system", "fp"),          # no toolchain stage yet
    ("pgo_llvm", "my-cc", None, "pgo_llvm", "fp"),    # unrecognised raw --cc
])
def test_record_build_state_names_the_compiler_actually_used(
        tmp_path, monkeypatch, active, cc, owner, recorded, fingerprint):
    """3.5.0-B125: a package swapped to the other toolchain family recorded the
    toolchain stage's variant, so build_state claimed pgo_llvm for a gcc build."""
    import sysforge.primitives.build_state as bs_mod

    captured = {}

    class _SpyState(bs_mod.BuildState):
        def record(self, *a, **k):
            captured.update(k)

        def save(self):
            pass

    monkeypatch.setattr(bs_mod, "BuildState", _SpyState)
    pkgbuild = tmp_path / "PKGBUILD"
    pkgbuild.write_text("pkgname=foo\npkgver=1\npkgrel=1\n")
    options = makepkg_wrapper.BuildOptions(
        state_dir=None, source=None, owner_stage=owner, cc_override=None,
        toolchain_variant=active, toolchain_fingerprint="fp",
        record_toolchain_variant=None,
    )
    pkgmeta = {"globals": {"pkgname": "foo", "pkgbase": "foo",
                           "pkgver": "1", "pkgrel": "1", "epoch": "0"}}

    makepkg_wrapper._record_build_state(
        pkgbuild, pkgmeta, {"CC": cc}, options,
        rename=None, record_build_mode=None, build_elapsed=1,
    )

    assert (captured["toolchain_variant"], captured["toolchain_fingerprint"]) \
        == (recorded, fingerprint)


def test_record_build_state_warns_when_no_pkgname_resolves(tmp_path, monkeypatch, capsys):
    """3.2.0-B38: an empty pkgname list recorded nothing, yet the log still
    said ``Recorded build state for 'linux-sysforge'`` (it names the pkgbase),
    hiding months of lost kernel records. No names must warn, not claim."""
    import sysforge.primitives.build_state as bs_mod

    recorded, saved = [], []

    class _SpyState(bs_mod.BuildState):
        def record(self, *a, **k):
            recorded.append(k)

        def save(self):
            saved.append(True)

    monkeypatch.setattr(bs_mod, "BuildState", _SpyState)

    pkgbuild = tmp_path / "PKGBUILD"
    pkgbuild.write_text("pkgbase=linux\n")
    options = makepkg_wrapper.BuildOptions(
        state_dir=None, source=None, owner_stage="kernel",
        toolchain_variant=None, toolchain_fingerprint=None, record_toolchain_variant=None,
    )
    rename = {"origin_pkgbase": "linux", "origin_pkgnames": [],
              "renamed_pkgbase": "linux-sysforge", "renamed_pkgnames": []}

    from sysforge import log
    saved_verbosity = log.get_verbosity()
    try:
        log.set_verbosity(2)
        makepkg_wrapper._record_build_state(
            pkgbuild, {"globals": {"pkgbase": "linux"}}, None, options,
            rename=rename, record_build_mode=None, build_elapsed=1,
        )
    finally:
        log.set_verbosity(saved_verbosity)
    err = capsys.readouterr().err

    assert not recorded and not saved
    assert "Recorded build state" not in err
    warns = [ln for ln in err.splitlines() if "[WARN]" in ln]
    assert len(warns) == 1 and "linux-sysforge" in warns[0]


def _write_mold_pkgbuild(tmp_path):
    p = tmp_path / "PKGBUILD"
    p.write_text(
        "pkgname=foo\npkgver=1\npkgrel=1\narch=(x86_64)\n"
        "makedepends=(mold clang)\n"
        "build() {\n"
        '  RUSTFLAGS+=" -C link-arg=-fuse-ld=mold"\n'
        "  cargo build --release\n"
        "}\n"
    )
    return p


def test_maybe_patch_build_linker_llvm_path(tmp_path, monkeypatch):
    # Effective linker lld, PKGBUILD hardcodes mold -> rewrite to lld.
    monkeypatch.setattr("shutil.which", lambda name: f"/usr/bin/{name}")
    p = _write_mold_pkgbuild(tmp_path)
    from sysforge.primitives.pkgbuild_meta import parse_pkgbuild
    pkgmeta = parse_pkgbuild(p)
    res = makepkg_wrapper._maybe_patch_build_linker(
        p, pkgmeta, resolved_profile={"LDFLAGS": "-fuse-ld=lld"}, ld_override=None
    )
    assert res is not None and res["new"] == "lld"
    assert "-fuse-ld=lld" in p.read_text()
    assert "-fuse-ld=mold" not in p.read_text()


def test_maybe_patch_build_linker_override_path(tmp_path, monkeypatch):
    # --ld=lld override wins even if profile LDFLAGS says mold.
    monkeypatch.setattr("shutil.which", lambda name: f"/usr/bin/{name}")
    p = _write_mold_pkgbuild(tmp_path)
    from sysforge.primitives.pkgbuild_meta import parse_pkgbuild
    pkgmeta = parse_pkgbuild(p)
    res = makepkg_wrapper._maybe_patch_build_linker(
        p, pkgmeta, resolved_profile={"LDFLAGS": "-fuse-ld=mold"}, ld_override="lld"
    )
    assert res is not None and res["new"] == "lld"
    assert "-fuse-ld=lld" in p.read_text()


def test_maybe_patch_build_linker_noop_when_equal(tmp_path, monkeypatch):
    # gcc-path parity: effective linker == hardcoded -> no rewrite.
    monkeypatch.setattr("shutil.which", lambda name: f"/usr/bin/{name}")
    p = _write_mold_pkgbuild(tmp_path)
    from sysforge.primitives.pkgbuild_meta import parse_pkgbuild
    pkgmeta = parse_pkgbuild(p)
    before = p.read_text()
    res = makepkg_wrapper._maybe_patch_build_linker(
        p, pkgmeta, resolved_profile={"LDFLAGS": "-fuse-ld=mold"}, ld_override=None
    )
    assert res is None
    assert p.read_text() == before


def test_maybe_patch_build_linker_none_when_no_hardcode(tmp_path, monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: f"/usr/bin/{name}")
    p = tmp_path / "PKGBUILD"
    p.write_text(
        "pkgname=foo\npkgver=1\npkgrel=1\narch=(x86_64)\n"
        "build() { cargo build --release; }\n"
    )
    from sysforge.primitives.pkgbuild_meta import parse_pkgbuild
    pkgmeta = parse_pkgbuild(p)
    res = makepkg_wrapper._maybe_patch_build_linker(
        p, pkgmeta, resolved_profile={"LDFLAGS": "-fuse-ld=lld"}, ld_override=None
    )
    assert res is None


# ---------------------------------------------------------------------------
# _reemit_for_swap — recovery-menu compiler/linker swap retry
# ---------------------------------------------------------------------------


def _first_attempt_patched(tmp_path, monkeypatch):
    """The state a failed first attempt leaves behind: upstream PKGBUILD pins
    mold, PKGBUILD.sysforge was rewritten to the profile's lld."""
    monkeypatch.setattr("shutil.which", lambda name: f"/usr/bin/{name}")
    original = _write_mold_pkgbuild(tmp_path)
    patched = tmp_path / "PKGBUILD.sysforge"
    patched.write_text(original.read_text())
    from sysforge.primitives.pkgbuild_meta import parse_pkgbuild
    makepkg_wrapper._maybe_patch_build_linker(
        patched, parse_pkgbuild(patched),
        resolved_profile={"LDFLAGS": "-fuse-ld=lld"}, ld_override=None,
    )
    assert "-fuse-ld=lld" in patched.read_text()
    return original, patched


def _fake_emit(monkeypatch):
    seen = {}

    @contextmanager
    def fake(resolved_profile, active_consumes, **kw):
        seen.update(kw)
        yield Path("/conf-swap")

    monkeypatch.setattr(makepkg_wrapper, "emit_makepkg_conf", fake)
    return seen


def test_swap_retry_relinks_pkgbuild_to_swapped_linker(tmp_path, monkeypatch):
    # cosmic-viewer-git regression: the first attempt rewrote the build()
    # RUSTFLAGS mold -> lld; a recovery swap to LD=mold re-emitted only the
    # conf, so cargo still linked with lld. The retry must re-reconcile the
    # patched PKGBUILD against the swapped linker (gcc-path swap).
    original, patched = _first_attempt_patched(tmp_path, monkeypatch)
    seen = _fake_emit(monkeypatch)
    with makepkg_wrapper._reemit_for_swap(
        patched, original, {"LDFLAGS": "-fuse-ld=lld"}, None, {},
        cc="gcc", cxx="g++", ld="mold", ld_override=None,
    ) as conf:
        assert conf == Path("/conf-swap")
        assert "-fuse-ld=mold" in patched.read_text()
        assert "-fuse-ld=lld" not in patched.read_text()
    assert seen["ld_override"] == "mold"
    assert (seen["cc_override"], seen["cxx_override"]) == ("gcc", "g++")


def test_swap_retry_relinks_pkgbuild_on_clang_swap(tmp_path, monkeypatch):
    # llvm-path parity: a clang swap picking bfd rewrites the body too.
    original, patched = _first_attempt_patched(tmp_path, monkeypatch)
    _fake_emit(monkeypatch)
    with makepkg_wrapper._reemit_for_swap(
        patched, original, {"LDFLAGS": "-fuse-ld=lld"}, None, {},
        cc="clang", cxx="clang++", ld="bfd", ld_override=None,
    ):
        assert "-fuse-ld=bfd" in patched.read_text()


def test_swap_retry_failure_restores_patched_pkgbuild(tmp_path, monkeypatch):
    # A failed swap must not leak its linker into a later "retry as-is", which
    # re-runs with the original conf — the PKGBUILD body goes back with it.
    original, patched = _first_attempt_patched(tmp_path, monkeypatch)
    before = patched.read_text()
    _fake_emit(monkeypatch)
    with pytest.raises(subprocess.CalledProcessError):
        with makepkg_wrapper._reemit_for_swap(
            patched, original, {"LDFLAGS": "-fuse-ld=lld"}, None, {},
            cc="gcc", cxx="g++", ld="mold", ld_override=None,
        ):
            raise subprocess.CalledProcessError(4, "makepkg")
    assert patched.read_text() == before


def test_swap_retry_blank_ld_keeps_cli_ld_override(tmp_path, monkeypatch):
    # "blank to keep" means the linker the failed build used — including a
    # CLI --ld — not a silent fallback to the profile's linker.
    original, patched = _first_attempt_patched(tmp_path, monkeypatch)
    seen = _fake_emit(monkeypatch)
    with makepkg_wrapper._reemit_for_swap(
        patched, original, {"LDFLAGS": "-fuse-ld=lld"}, None, {},
        cc="gcc", cxx="g++", ld="", ld_override="mold",
    ):
        assert "-fuse-ld=mold" in patched.read_text()
    assert seen["ld_override"] == "mold"


def test_cosmic_git_regression_mold_to_lld(tmp_path, monkeypatch):
    """Real-world regression: xdg-desktop-portal-cosmic-git build() uses
    ``nice make ARGS+=`` with ``RUSTFLAGS+=" -C link-arg=-fuse-ld=mold"``.
    When sysforge's effective linker is lld the flag must be rewritten to lld.
    The comment line ``# use mold ...`` contains no -fuse-ld= token so it is
    left intact; only the active flag line is rewritten."""
    monkeypatch.setattr("shutil.which", lambda name: f"/usr/bin/{name}")
    p = tmp_path / "PKGBUILD"
    p.write_text(
        "pkgname=xdg-desktop-portal-cosmic-git\npkgver=1\npkgrel=1\narch=(x86_64)\n"
        "makedepends=(cargo mold clang)\n"
        "build() {\n"
        '  cd "$srcdir/$_pkgname"\n'
        "  # use mold instead of lld to speed up build\n"
        '  RUSTFLAGS+=" -C link-arg=-fuse-ld=mold"\n'
        '  nice make ARGS+=" --frozen --release"\n'
        "}\n"
    )
    from sysforge.primitives.pkgbuild_meta import parse_pkgbuild
    pkgmeta = parse_pkgbuild(p)
    res = makepkg_wrapper._maybe_patch_build_linker(
        p, pkgmeta, resolved_profile={"LDFLAGS": "-fuse-ld=lld"}, ld_override="lld"
    )
    assert res is not None and res["new"] == "lld"
    text = p.read_text()
    assert "fuse-ld=mold" not in text
    assert "link-arg=-fuse-ld=lld" in text


def test_run_records_build_time_without_paused_prompt_time(tmp_path, monkeypatch):
    """3.3.0-F1: a build that sat at a prompt does not record the wait as build
    time, or it would skew every later ETA median."""
    import time as _time
    from sysforge.build import makepkg_wrapper as mw
    from sysforge.primitives import progress_hooks
    from sysforge.build.makepkg_wrapper import BuildOptions

    clock = {"wall": 1000.0, "paused": 0.0}
    monkeypatch.setattr(_time, "time", lambda: clock["wall"])

    real = progress_hooks.hooks()

    class _Hooks:
        def paused_seconds(self):
            return clock["paused"]

        def __getattr__(self, name):
            return getattr(real, name)

    monkeypatch.setattr(progress_hooks, "hooks", lambda: _Hooks())

    def fake_build(*a, **k):
        clock["wall"] += 130     # 30s of work + 100s waiting on the user
        clock["paused"] += 100

    recorded = {}
    monkeypatch.setattr(mw, "_run_build", fake_build)
    monkeypatch.setattr(mw, "_record_build_state",
                        lambda *a, **k: recorded.setdefault("elapsed", a[6]))
    pkgbuild = tmp_path / "PKGBUILD"
    pkgbuild.write_text("pkgname=probe\npkgver=1\npkgrel=1\n")
    mw.run(pkgbuild, options=BuildOptions(update=False, pkg_log=False))
    assert recorded["elapsed"] == 30


# ---------------------------------------------------------------------------
# Sandbox provenance at the record site (3.4.0-B3)
# ---------------------------------------------------------------------------

def _spy_record(monkeypatch):
    import sysforge.primitives.build_state as bs_mod
    captured = {}

    class _SpyState(bs_mod.BuildState):
        def record(self, *a, **k):
            captured.update(k)

        def save(self):
            pass

    monkeypatch.setattr(bs_mod, "BuildState", _SpyState)
    return captured


def _record(tmp_path, variant="pgo_llvm", fingerprint="fp-host", record_variant=None,
            source=""):
    pkgbuild = tmp_path / "PKGBUILD"
    pkgbuild.write_text("pkgname=foo\npkgver=1\npkgrel=1\n" + source)
    options = makepkg_wrapper.BuildOptions(
        toolchain_variant=variant, toolchain_fingerprint=fingerprint,
        record_toolchain_variant=record_variant)
    pkgmeta = {"globals": {"pkgname": "foo", "pkgbase": "foo",
                           "pkgver": "1", "pkgrel": "1", "epoch": "0"}}
    makepkg_wrapper._record_build_state(pkgbuild, pkgmeta, None, options, rename=None,
                                        record_build_mode=None, build_elapsed=1)


def test_record_site_never_stamps_a_review_baseline(tmp_path, monkeypatch):
    """3.5.0-B8: the baseline is saved by the review gate on accept. A
    build, including one run with the gate off, must not advance it."""
    monkeypatch.setattr("sysforge.primitives.pkgbuild_review.head_commit",
                        lambda d: "builthead")
    cap = _spy_record(monkeypatch)
    _record(tmp_path)
    assert cap.get("reviewed_commit") is None


def test_record_site_host_build_records_host_values(tmp_path, monkeypatch):
    from sysforge.primitives import build_sandbox
    build_sandbox.clear_provenance()
    cap = _spy_record(monkeypatch)
    _record(tmp_path)
    assert cap["sandboxed"] is False
    assert (cap["toolchain_variant"], cap["toolchain_fingerprint"]) == ("pgo_llvm", "fp-host")


def test_record_site_records_the_override_variant(tmp_path, monkeypatch):
    """3.5.0-B39: record_toolchain_variant replaces only what is recorded."""
    from sysforge.primitives import build_sandbox
    build_sandbox.clear_provenance()
    cap = _spy_record(monkeypatch)
    _record(tmp_path, record_variant="pgo_llvm_intermediate")
    assert cap["toolchain_variant"] == "pgo_llvm_intermediate"


@pytest.mark.parametrize("cc,variant", [("clang", "stock_llvm"), ("gcc", "gcc")])
def test_record_site_sandboxed_records_the_copy_compiler(tmp_path, monkeypatch, cc, variant):
    from sysforge.primitives import build_sandbox
    cap = _spy_record(monkeypatch)
    build_sandbox.set_provenance(build_sandbox.SandboxProvenance(cc, "size=1|mtime=2"))
    monkeypatch.setattr(build_sandbox, "_HOST_BIN_DIR", tmp_path / "nohost")
    _record(tmp_path)
    assert cap["sandboxed"] is True
    assert cap["toolchain_variant"] == variant
    assert cap["toolchain_fingerprint"] == f"sandbox|{cc}|size=1|mtime=2"
    assert build_sandbox.take_provenance() is None  # consumed


def _clone_at(path, marker):
    """A git tree at *path* with one commit; returns the commit."""
    path.mkdir(parents=True)
    git = ["git", "-C", str(path), "-c", "user.name=t", "-c", "user.email=t@localhost",
           "-c", "commit.gpgsign=false"]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", marker], check=True)
    return subprocess.run([*git, "rev-parse", "HEAD"], check=True, capture_output=True,
                          text=True).stdout.strip()


@pytest.mark.parametrize("in_chroot", [True, False])
def test_record_site_reads_a_sandboxed_commit_from_the_chroot(tmp_path, monkeypatch, in_chroot):
    """4.0.1-B22: the tree the sandbox built is in the working copy. The host's was
    read instead: none, or one an earlier host build left, at another commit."""
    from sysforge.primitives import build_sandbox
    cap = _spy_record(monkeypatch)
    _clone_at(tmp_path / "src" / "foo", "left by a host build")
    built = _clone_at(tmp_path / "copy" / "foo" / "src" / "foo", "built") if in_chroot else None
    build_sandbox.set_provenance(build_sandbox.SandboxProvenance(
        "gcc", "x", build_dir=tmp_path / "copy"))
    _record(tmp_path, source="source=('git+https://example.com/foo.git')\n")
    assert cap["built_upstream_commit"] == built


def test_record_site_clears_provenance_on_the_no_pkgname_path(tmp_path, monkeypatch):
    from sysforge.primitives import build_sandbox
    _spy_record(monkeypatch)
    build_sandbox.set_provenance(build_sandbox.SandboxProvenance("gcc", "x"))
    pkgbuild = tmp_path / "PKGBUILD"
    pkgbuild.write_text("\n")
    options = makepkg_wrapper.BuildOptions()
    makepkg_wrapper._record_build_state(pkgbuild, {"globals": {}}, None, options,
                                        rename=None, record_build_mode=None, build_elapsed=1)
    assert build_sandbox.take_provenance() is None


def test_arm_pgo_staleness_arms_non_interactive():
    from sysforge.build import makepkg_wrapper as w
    from sysforge.primitives import mesa_pgo
    mesa_pgo.reset_skew_session()
    assert w._arm_pgo_staleness("mesa", interactive=False) is True
    assert mesa_pgo.take_skew_count() == set()


def test_arm_pgo_staleness_interactive_does_not_arm(capsys):
    from sysforge import log
    from sysforge.build import makepkg_wrapper as w
    from sysforge.primitives import mesa_pgo
    mesa_pgo.reset_skew_session()
    saved = log.get_verbosity()
    try:
        log.set_verbosity(2)
        assert w._arm_pgo_staleness("mesa", interactive=True) is False
    finally:
        log.set_verbosity(saved)
    assert mesa_pgo.take_skew_count() is None
    assert "staleness not measured (interactive build)" in capsys.readouterr().err


def test_report_pgo_staleness_prints_and_records(monkeypatch, tmp_path, capsys):
    from sysforge.build import makepkg_wrapper as w
    from sysforge.primitives import mesa_pgo
    mesa_pgo.reset_skew_session()
    monkeypatch.setattr(mesa_pgo, "profile_function_total", lambda p, **kw: 4)
    monkeypatch.setattr("sysforge.primitives.config.load_sysforge_toml", lambda: {})
    mesa_pgo.arm_skew_count()
    mesa_pgo.observe_line("warning: a.c: function control flow change detected "
                          "(hash mismatch) f Hash = 1 up to 0 count discarded")
    mesa_pgo.observe_line("warning: a.c: function control flow change detected "
                          "(hash mismatch) g Hash = 1 up to 0 count discarded")
    w._report_pgo_staleness("mesa", tmp_path / "mesa.profdata")
    out = capsys.readouterr()
    assert ("PGO profile mesa: 2 of 4 profiled functions no longer match the source (50.0%)"
            in out.err + out.out)
    assert "--pgo=record" in out.err + out.out
    assert [(r.mismatched, r.total) for r in mesa_pgo.take_skew_reports()] == [(2, 4)]


def test_report_pgo_staleness_noop_when_unarmed(capsys, tmp_path):
    from sysforge.build import makepkg_wrapper as w
    from sysforge.primitives import mesa_pgo
    mesa_pgo.reset_skew_session()
    w._report_pgo_staleness("mesa", tmp_path / "mesa.profdata")
    assert mesa_pgo.take_skew_reports() == []


def test_failed_build_disarms_counter():
    """A PGO build that fails leaves nothing armed for the next build."""
    from sysforge.build import makepkg_wrapper as w
    from sysforge.primitives import mesa_pgo
    mesa_pgo.reset_skew_session()
    w._arm_pgo_staleness("mesa", interactive=False)
    w._disarm_pgo_staleness()  # what the wrapper's finally runs
    mesa_pgo.observe_line("warning: a.c: function control flow change detected "
                          "(hash mismatch) f Hash = 1")
    assert mesa_pgo.take_skew_count() is None


# ---------------------------------------------------------------------------
# 3.2.0-F9: profile staleness graded on the reuse path (dual-toolchain parity)
# ---------------------------------------------------------------------------

_MISMATCH_LINE = ("warning: a.c: function control flow change detected (hash mismatch) "
             "f Hash = 1 up to 0 count discarded [-Wbackend-plugin]")


def _run_reuse_build(tmp_path, monkeypatch, cc, *, profile_cc=None):
    from sysforge.build import makepkg_wrapper as mw
    from sysforge.build.makepkg_wrapper import BuildOptions
    from sysforge.primitives import mesa_pgo
    mesa_pgo.reset_skew_session()
    profdata = tmp_path / "mesa.profdata"
    profdata.write_text("x")
    monkeypatch.setattr(mesa_pgo, "reuse_profdata", lambda **kw: profdata)
    monkeypatch.setattr(mesa_pgo, "profile_function_total", lambda p, **kw: 10)
    monkeypatch.setattr("sysforge.primitives.config.load_sysforge_toml", lambda: {})
    monkeypatch.setattr(mw, "_run_build", lambda *a, **k: mesa_pgo.observe_line(_MISMATCH_LINE))
    monkeypatch.setattr(mw, "_record_build_state", lambda *a, **k: None)
    pkgbuild = tmp_path / "PKGBUILD"
    pkgbuild.write_text("pkgname=mesa\npkgver=1\npkgrel=1\n")
    if profile_cc:
        real = mw.resolve_profile
        monkeypatch.setattr(mw, "resolve_profile",
                            lambda *a, **k: {**real(*a, **k), "CC": profile_cc})
    mw.run(pkgbuild, options=BuildOptions(update=False, pkg_log=False, cc_override=cc))
    return mesa_pgo.take_skew_reports()


def test_reuse_build_grades_profile_staleness_on_llvm(tmp_path, monkeypatch, capsys):
    reports = _run_reuse_build(tmp_path, monkeypatch, "clang")
    assert [(r.pkgbase, r.mismatched, r.total) for r in reports] == [("mesa", 1, 10)]
    out = capsys.readouterr()
    assert ("PGO profile mesa: 1 of 10 profiled functions no longer match the source (10.0%)"
            in out.out + out.err)


def test_reuse_build_never_arms_counter_on_gcc(tmp_path, monkeypatch):
    from sysforge.primitives import mesa_pgo
    assert _run_reuse_build(tmp_path, monkeypatch, "gcc") == []
    assert mesa_pgo.take_skew_count() is None


@pytest.mark.parametrize("env_cc", [None, "gcc"])
def test_reuse_build_takes_the_compiler_from_the_profile_llvm(tmp_path, monkeypatch, env_cc):
    """4.2.0-B1: the profile was resolved after this decision, so clang set in
    profiles.toml alone dropped the collected profile."""
    monkeypatch.delenv("CC", raising=False)
    if env_cc:
        monkeypatch.setenv("CC", env_cc)
    reports = _run_reuse_build(tmp_path, monkeypatch, None, profile_cc="clang")
    assert [r.pkgbase for r in reports] == ["mesa"]


def test_reuse_build_takes_the_compiler_from_the_profile_gcc(tmp_path, monkeypatch):
    """An exported CC=clang does not feed a clang profile to a gcc build."""
    monkeypatch.setenv("CC", "clang")
    assert _run_reuse_build(tmp_path, monkeypatch, None, profile_cc="gcc") == []


def _record_capture(tmp_path, monkeypatch, pkgbuild_text):
    """Run _record_build_state over a real PKGBUILD; return bs.record kwargs."""
    import sysforge.primitives.build_state as bs_mod
    from sysforge.primitives.pkgbuild_meta import parse_pkgbuild

    captured = {}

    class _SpyState(bs_mod.BuildState):
        def record(self, *a, **k):
            captured.update(k)

        def save(self):
            pass

    monkeypatch.setattr(bs_mod, "BuildState", _SpyState)
    pkgbuild = tmp_path / "PKGBUILD"
    pkgbuild.write_text(pkgbuild_text)
    options = makepkg_wrapper.BuildOptions(
        state_dir=None, source=None, owner_stage=None, cc_override=None,
        toolchain_variant=None, toolchain_fingerprint=None,
        record_toolchain_variant=None,
    )
    makepkg_wrapper._record_build_state(
        pkgbuild, parse_pkgbuild(pkgbuild), None, options,
        rename=None, record_build_mode=None, build_elapsed=1,
    )
    return captured


def test_record_build_state_marks_prebuilt_repackage_non_compiling(tmp_path, monkeypatch):
    """3.5.0-F11: a PKGBUILD that compiles nothing records compiles=False."""
    captured = _record_capture(tmp_path, monkeypatch, (
        "pkgname=foo-bin\npkgver=1\npkgrel=1\n"
        "package() {\n\tinstall -Dm755 foo \"$pkgdir/usr/bin/foo\"\n}\n"))
    assert captured["compiles"] is False


def test_record_build_state_marks_compiling_build(tmp_path, monkeypatch):
    captured = _record_capture(tmp_path, monkeypatch, (
        "pkgname=foo\npkgver=1\npkgrel=1\n"
        "build() {\n\tmake\n}\n"
        "package() {\n\tmake DESTDIR=\"$pkgdir\" install\n}\n"))
    assert captured["compiles"] is True


# ---------------------------------------------------------------------------
# BuildOptions.llvm_pgo → patch_llvm_pgo (4.0.0-B12): PGO for the LLVM PKGBUILD
# through LLVM's cmake options, and a refusal when it cannot be applied.
# ---------------------------------------------------------------------------

_LLVM_CMAKE_PKGBUILD = (
    "pkgname=llvm\npkgver=1\npkgrel=1\narch=(x86_64)\n"
    "build() {\n  cmake -S llvm -B build -G Ninja\n  ninja -C build\n}\n"
    "package() { :; }\n"
)
_NO_CMAKE_PKGBUILD = (
    "pkgname=llvm\npkgver=1\npkgrel=1\narch=(x86_64)\n"
    "build() {\n  make\n}\npackage() { :; }\n"
)


def _drive_run_build(tmp_path, text, **kw):
    """Run makepkg_wrapper._run_build up to makepkg, which is stubbed to raise
    AlreadyBuilt. Returns (PKGBUILD path, whether makepkg was reached)."""
    from contextlib import contextmanager, suppress

    from sysforge.build import makepkg_wrapper as mw
    from sysforge.primitives.makepkg_invoke import AlreadyBuilt

    pb = tmp_path / "PKGBUILD"
    pb.write_text(text)
    reached = []

    @contextmanager
    def fake_emit(*a, **k):
        yield "/tmp/fake_makepkg.conf"

    def stop(*a, **k):
        reached.append(True)
        raise AlreadyBuilt(pb)

    with (
        patch.object(mw, "patch_pkgbuild_groups", return_value=pb),
        patch.object(mw, "_maybe_patch_llvm_targets", return_value=False),
        patch.object(mw, "_apply_staged_llvm_patches", return_value=False),
        patch.object(mw, "_maybe_patch_mesa_drivers", return_value=None),
        patch.object(mw, "_maybe_patch_llvm_std_exports", return_value=False),
        patch.object(mw, "validate_patched_pkgbuild"),
        patch.object(mw, "emit_makepkg_conf", side_effect=fake_emit),
        patch.object(mw, "resolve_env_vars", return_value={}),
        patch.object(mw, "_invoke_with_retry", side_effect=stop),
    ):
        meta = {"globals": {"pkgname": ["llvm"]}}
        with suppress(AlreadyBuilt):
            mw._run_build(pb, {"batch": True}, {}, [], extracted_profile=None,
                          pkgmeta=meta, **kw)
    return pb, bool(reached)


def test_run_build_llvm_pgo_patches_pkgbuild(tmp_path):
    pb, reached = _drive_run_build(tmp_path, _LLVM_CMAKE_PKGBUILD,
                                   llvm_pgo=("generate", "/store"))
    assert "-DLLVM_BUILD_INSTRUMENTED=IR" in pb.read_text()
    assert reached


def test_run_build_llvm_pgo_without_cmake_refuses(tmp_path):
    """A PGO request that cannot be applied must not build uninstrumented: an
    empty profile would surface only passes later."""
    with pytest.raises(RuntimeError, match="LLVM PGO"):
        _drive_run_build(tmp_path, _NO_CMAKE_PKGBUILD, llvm_pgo=("generate", "/store"))


def test_run_build_without_llvm_pgo_leaves_pkgbuild_alone(tmp_path):
    pb, reached = _drive_run_build(tmp_path, _LLVM_CMAKE_PKGBUILD)
    assert "LLVM_BUILD_INSTRUMENTED" not in pb.read_text()
    assert reached


def test_build_options_llvm_pgo_defaults_to_none():
    from sysforge.build.makepkg_wrapper import BuildOptions
    assert BuildOptions().llvm_pgo is None


def test_run_build_llvm_pgo_use_with_missing_profdata_refuses(tmp_path):
    """LLVM's cmake only warns when LLVM_PROFDATA_FILE is missing, where the old
    -fprofile-use=<missing> was a hard clang error: without this check Pass 4a
    would ship an unoptimized clang recorded as pgo_llvm."""
    missing = tmp_path / "gone" / "clang.profdata"
    with pytest.raises(RuntimeError, match="profdata"):
        _drive_run_build(tmp_path, _LLVM_CMAKE_PKGBUILD, llvm_pgo=("use", str(missing)))


def test_run_build_llvm_pgo_use_with_profdata_builds(tmp_path):
    profdata = tmp_path / "clang.profdata"
    profdata.write_bytes(b"x")
    pb, reached = _drive_run_build(tmp_path, _LLVM_CMAKE_PKGBUILD,
                                   llvm_pgo=("use", str(profdata)))
    assert f'-DLLVM_PROFDATA_FILE="{profdata}"' in pb.read_text()
    assert reached


# ---------------------------------------------------------------------------
# BuildOptions.llvm_skip → patch_llvm_skip (4.0.0-F3): the toolchain's PGO
# passes turn off the llvm build's docs and unittests by rewriting the
# PKGBUILD's own defines; absent keys are LLVM's default (off) already.
# ---------------------------------------------------------------------------

_LLVM_ARRAY_PKGBUILD = (
    "pkgname=llvm\npkgver=1\npkgrel=1\narch=(x86_64)\n"
    "build() {\n"
    "  local cmake_args=(\n"
    "    -G Ninja\n"
    "    -DLLVM_BUILD_TESTS=ON\n"
    "    -DLLVM_BUILD_DOCS=ON\n"
    "    -DLLVM_ENABLE_SPHINX=ON\n"
    "    -DSPHINX_OUTPUT_MAN=ON\n"
    "    -DLLVM_INCLUDE_TESTS=ON\n"
    "    -DLLVM_INSTALL_GTEST=ON\n"
    "  )\n"
    '  cmake -S llvm -B build "${cmake_args[@]}"\n'
    "  ninja -C build\n}\n"
    "package() { :; }\n"
)


def test_patch_llvm_skip_turns_docs_and_tests_off(tmp_path):
    from sysforge.primitives.pkgbuild_patcher import patch_llvm_skip
    p = tmp_path / "PKGBUILD"
    p.write_text(_LLVM_ARRAY_PKGBUILD)
    assert patch_llvm_skip(p, ("docs", "tests")) is True
    text = p.read_text()
    for key in ("LLVM_BUILD_TESTS", "LLVM_BUILD_DOCS", "LLVM_ENABLE_SPHINX"):
        assert f"-D{key}=OFF" in text and f"-D{key}=ON" not in text
    # LLVM_INSTALL_GTEST needs LLVM_INCLUDE_TESTS, which stays on.
    assert "-DLLVM_INCLUDE_TESTS=ON" in text
    assert "-DLLVM_INSTALL_GTEST=ON" in text
    # Idempotent.
    assert patch_llvm_skip(p, ("docs", "tests")) is False


def test_patch_llvm_skip_docs_only_keeps_tests(tmp_path):
    from sysforge.primitives.pkgbuild_patcher import patch_llvm_skip
    p = tmp_path / "PKGBUILD"
    p.write_text(_LLVM_ARRAY_PKGBUILD)
    assert patch_llvm_skip(p, ("docs",)) is True
    text = p.read_text()
    assert "-DLLVM_BUILD_DOCS=OFF" in text and "-DLLVM_ENABLE_SPHINX=OFF" in text
    assert "-DLLVM_BUILD_TESTS=ON" in text


def test_patch_llvm_skip_leaves_a_pkgbuild_without_the_keys_alone(tmp_path):
    """LLVM defaults all three to OFF, so nothing is appended: a separate cmake
    pkgbase or a meson corpus target is never touched."""
    from sysforge.primitives.pkgbuild_patcher import patch_llvm_skip
    p = tmp_path / "PKGBUILD"
    p.write_text(_LLVM_CMAKE_PKGBUILD)
    assert patch_llvm_skip(p, ("docs", "tests")) is False
    assert p.read_text() == _LLVM_CMAKE_PKGBUILD


def test_patch_llvm_skip_rejects_an_unknown_part(tmp_path):
    from sysforge.primitives.pkgbuild_patcher import patch_llvm_skip
    p = tmp_path / "PKGBUILD"
    p.write_text(_LLVM_ARRAY_PKGBUILD)
    with pytest.raises(ValueError, match="benchmarks"):
        patch_llvm_skip(p, ("benchmarks",))


def test_run_build_llvm_skip_patches_pkgbuild(tmp_path):
    pb, reached = _drive_run_build(tmp_path, _LLVM_ARRAY_PKGBUILD,
                                   llvm_skip=("docs", "tests"))
    assert "-DLLVM_BUILD_DOCS=OFF" in pb.read_text()
    assert reached


def test_build_options_llvm_skip_defaults_to_nothing():
    from sysforge.build.makepkg_wrapper import BuildOptions
    assert BuildOptions().llvm_skip == ()

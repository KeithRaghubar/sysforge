"""
test_abi_check.py — unit tests for the post-build ABI compatibility checker.

All subprocess calls are mocked; no real ELF binaries or system tools required.

Covers:
    _list_sos_in_pkg     — bsdtar -tv parsing, regular .so / .so.N files, no links
    _undefined_versioned — nm -D parsing for U sym@VER lines
    needed_sonames       — readelf -d parsing for NEEDED entries
    _build_ldconfig_map  — ldconfig -p parsing
    _exported_versioned  — nm -D parsing for defined sym@@VER lines, caching
    _demangle            — c++filt pass-through
    check_package_abi    — no .so files (no-op), clean package, missing symbol,
                           missing NEEDED lib in ldconfig, bsdtar failure
"""
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from sysforge.primitives.abi_check import (
    _build_ldconfig_map,
    _demangle,
    _exported_versioned,
    _extract_sos,
    _is_optional_llvm_target_init,
    _is_shim_lib,
    _list_sos_in_pkg,
    _parse_nm_exports,
    _parse_nm_undefined,
    _parse_verneed,
    needed_sonames,
    _undefined_versioned,
    AbiFinding,
    check_package_abi,
    check_so_files,
    find_abi_issues,
    source_built_skew_findings,
)

# std::string::_M_assign(std::string const&) — a real mangled name, kept as a
# constant so the nm-output fixtures below stay inside the line limit.
_ASSIGN = (
    "_ZNSt7__cxx1112basic_stringIcSt11char_traitsIcESaIcEE9_M_assign"
    "ERKS4_"
)


# ---------------------------------------------------------------------------
# _list_sos_in_pkg
# ---------------------------------------------------------------------------

def _mock_run(stdout="", returncode=0):
    r = MagicMock()
    r.stdout = stdout
    r.stderr = ""
    r.returncode = returncode
    return r


def test_list_sos_filters_so_files():
    listing = "\n".join([
        "usr/",
        "usr/lib/",
        "usr/lib/libfoo.so.1",
        "usr/lib/libfoo.so.1.2.3",
        "usr/lib/libfoo.a",           # static lib, excluded
        "usr/share/doc/README",
        "usr/lib/libbar.so.2",
    ])
    with patch("sysforge.primitives.abi_check.subprocess.run",
               return_value=_mock_run(listing)):
        result = _list_sos_in_pkg(Path("pkg.tar.zst"))

    assert "usr/lib/libfoo.so.1" in result
    assert "usr/lib/libfoo.so.1.2.3" in result
    assert "usr/lib/libbar.so.2" in result
    assert not any(e.endswith(".a") for e in result)


def _tv(mode, name):
    return f"{mode}  0 root   root   123456 Sep 11 11:43 {name}"


def test_list_sos_includes_unversioned_regular_so_and_skips_links():
    """3.2.0-B20: mesa's libgallium-<ver>.so and DRI drivers have no soname
    suffix; the `.so.`-only filter never scanned the library that broke."""
    listing = "\n".join([
        _tv("drwxr-xr-x", "usr/lib/"),
        _tv("-rwxr-xr-x", "usr/lib/libgallium-26.2.2-arch1.1.so"),
        _tv("-rwxr-xr-x", "usr/lib/dri/libdril_dri.so"),
        _tv("hrwxr-xr-x", "usr/lib/dri/radeonsi_dri.so link to usr/lib/dri/libdril_dri.so"),
        _tv("lrwxrwxrwx", "usr/lib/libgbm.so -> libgbm.so.1"),
        _tv("-rwxr-xr-x", "usr/lib/libgbm.so.1.0.0"),
        _tv("-rw-r--r--", "usr/share/doc/mesa.so.txt.gz"),
    ])
    with patch("sysforge.primitives.abi_check.subprocess.run",
               return_value=_mock_run(listing)):
        result = _list_sos_in_pkg(Path("mesa.pkg.tar"))

    assert result == [
        "usr/lib/libgallium-26.2.2-arch1.1.so",
        "usr/lib/dri/libdril_dri.so",
        "usr/lib/libgbm.so.1.0.0",
    ]


def test_list_sos_returns_empty_on_failure():
    with patch("sysforge.primitives.abi_check.subprocess.run",
               return_value=_mock_run("", returncode=1)):
        result = _list_sos_in_pkg(Path("bad.tar.zst"))
    assert result == []


def test_list_sos_returns_empty_when_no_sos():
    listing = "usr/bin/mytool\nusr/share/doc/readme.txt\n"
    with patch("sysforge.primitives.abi_check.subprocess.run",
               return_value=_mock_run(listing)):
        result = _list_sos_in_pkg(Path("pkg.tar.zst"))
    assert result == []


def test_list_sos_passes_archive_with_f_and_closes_stdin():
    """Regression: bsdtar must get -f <path> (path is the archive, not a member
    pattern) and stdin redirected to DEVNULL. Without -f, bsdtar reads the
    archive from stdin and blocks forever on the controlling TTY (Gate 2 hang)."""
    pkg = Path("pkg.tar.zst")
    mock = MagicMock(return_value=_mock_run("usr/lib/libfoo.so.1\n"))
    with patch("sysforge.primitives.abi_check.subprocess.run", mock):
        _list_sos_in_pkg(pkg)

    argv = mock.call_args.args[0]
    assert argv[0] == "bsdtar"
    # The package path must be the archive operand, immediately preceded by -f
    # (whether spelled "-tf" or "-t -f").
    assert str(pkg) in argv
    path_idx = argv.index(str(pkg))
    preceding = argv[path_idx - 1]
    assert preceding == "-f" or (preceding.startswith("-") and "f" in preceding), (
        f"package path not introduced by -f: {argv!r}"
    )
    # stdin must be closed so a future flag mistake errors instead of hanging.
    assert mock.call_args.kwargs.get("stdin") == subprocess.DEVNULL


# ---------------------------------------------------------------------------
# _extract_sos
# ---------------------------------------------------------------------------

def test_extract_sos_creates_missing_dest_before_bsdtar(tmp_path):
    """Regression: _extract_sos must create dest before bsdtar -C (which fails
    'could not chdir to <dest>' on a missing dir). scan_abi_hazards passes a
    per-package subdir that does not exist, so Gate 2 silently extracted nothing
    and passed vacuously — letting the PGO Gate-3 brick slip past pre-install
    detection. check_package_abi was unaffected (it passes an existing tmpdir).
    """
    dest = tmp_path / "sub" / "clang.pkg.tar"   # nested, does NOT exist yet
    seen = {}

    def fake_run(cmd, **kwargs):
        # The dir must already exist by the time bsdtar -C runs.
        seen["dest_exists"] = dest.is_dir()
        return MagicMock(returncode=0, stderr="")

    with patch("sysforge.primitives.abi_check.subprocess.run", side_effect=fake_run):
        _extract_sos(Path("clang.pkg.tar"), ["usr/lib/libclang-cpp.so.22.1"], dest)

    assert seen["dest_exists"] is True


def test_extract_sos_empty_members_no_subprocess(tmp_path):
    """No .so members → no bsdtar call, no dir created (early return)."""
    dest = tmp_path / "sub"
    with patch("sysforge.primitives.abi_check.subprocess.run") as mock:
        out = _extract_sos(Path("pkg.pkg.tar"), [], dest)
    assert out == []
    mock.assert_not_called()


# ---------------------------------------------------------------------------
# _undefined_versioned
# ---------------------------------------------------------------------------

def test_undefined_versioned_parses_undef_symbols():
    nm_out = (
        f"                 U {_ASSIGN}@LLVM_22.1\n"
        "0000000000000000 T _ZN4llvm5Value3useEv@@LLVM_22.1\n"  # defined, not U
        "                 U __gxx_personality_v0@GCC_3.0\n"
        "                 w __cxa_finalize@@GLIBC_2.17\n"  # defined weak, not U
    )
    with patch("sysforge.primitives.abi_check.subprocess.run",
               return_value=_mock_run(nm_out)):
        result = _undefined_versioned(Path("libfoo.so.1"))

    assert (_ASSIGN, "LLVM_22.1") in result
    assert ("__gxx_personality_v0", "GCC_3.0") in result
    # defined symbols must not appear
    assert not any(ver == "LLVM_22.1" and "Value" in sym for sym, ver in result)


def test_undefined_versioned_returns_empty_on_nm_failure():
    with patch("sysforge.primitives.abi_check.subprocess.run",
               return_value=_mock_run("", returncode=1)):
        result = _undefined_versioned(Path("libfoo.so.1"))
    assert result == set()


def test_undefined_versioned_no_versioned_undefs():
    nm_out = "                 U printf\n0000000000001234 T main\n"
    with patch("sysforge.primitives.abi_check.subprocess.run",
               return_value=_mock_run(nm_out)):
        result = _undefined_versioned(Path("libfoo.so.1"))
    assert result == set()


# ---------------------------------------------------------------------------
# needed_sonames
# ---------------------------------------------------------------------------

def test_needed_sonames_parses_readelf():
    readelf_out = (
        " 0x0000000000000001 (NEEDED)  Shared library: [libLLVM.so.22.1]\n"
        " 0x0000000000000001 (NEEDED)  Shared library: [libc.so.6]\n"
        " 0x000000000000000e (SONAME)  Library soname: [libclang-cpp.so.22.1]\n"
    )
    with patch("sysforge.primitives.abi_check.subprocess.run",
               return_value=_mock_run(readelf_out)):
        result = needed_sonames(Path("libclang-cpp.so.22.1"))

    assert result == ["libLLVM.so.22.1", "libc.so.6"]


def test_needed_sonames_returns_empty_on_failure():
    with patch("sysforge.primitives.abi_check.subprocess.run",
               return_value=_mock_run("", returncode=1)):
        result = needed_sonames(Path("libfoo.so.1"))
    assert result == []


# ---------------------------------------------------------------------------
# _build_ldconfig_map
# ---------------------------------------------------------------------------

def test_build_ldconfig_map_parses_output():
    ldconfig_out = (
        "\tlibc.so.6 (libc6,x86-64) => /usr/lib/libc.so.6\n"
        "\tlibLLVM.so.22.1 (libc6,x86-64) => /usr/lib/libLLVM.so.22.1\n"
        "\tlibm.so.6 (libc6,x86-64) => /usr/lib/libm.so.6\n"
    )
    with patch("sysforge.primitives.abi_check.subprocess.run",
               return_value=_mock_run(ldconfig_out)):
        result = _build_ldconfig_map()

    assert result[("libc.so.6", "ELF64")] == "/usr/lib/libc.so.6"
    assert result[("libLLVM.so.22.1", "ELF64")] == "/usr/lib/libLLVM.so.22.1"


def test_build_ldconfig_map_separates_32_and_64_bit():
    # Same soname appearing as both 32-bit and 64-bit — must not collapse.
    ldconfig_out = (
        "\tlibc.so.6 (libc6,x86-64) => /usr/lib/libc.so.6\n"
        "\tlibc.so.6 (libc6) => /usr/lib32/libc.so.6\n"
    )
    with patch("sysforge.primitives.abi_check.subprocess.run",
               return_value=_mock_run(ldconfig_out)):
        result = _build_ldconfig_map()

    assert result[("libc.so.6", "ELF64")] == "/usr/lib/libc.so.6"
    assert result[("libc.so.6", "ELF32")] == "/usr/lib32/libc.so.6"


def test_build_ldconfig_map_returns_empty_on_failure():
    with patch("sysforge.primitives.abi_check.subprocess.run",
               return_value=_mock_run("", returncode=1)):
        result = _build_ldconfig_map()
    assert result == {}


# ---------------------------------------------------------------------------
# _exported_versioned
# ---------------------------------------------------------------------------

def test_exported_versioned_parses_defined_symbols():
    nm_out = (
        f"00007a6c10 W {_ASSIGN}@@LLVM_22.1\n"
        "000000001234 T _ZN4llvm5Value3useEv@@LLVM_22.1\n"
        "                 U __gxx_personality_v0@GCC_3.0\n"  # undefined — exclude
    )
    cache: dict = {}
    with patch("sysforge.primitives.abi_check.subprocess.run",
               return_value=_mock_run(nm_out)):
        result = _exported_versioned("/usr/lib/libLLVM.so.22.1", cache)

    assert (_ASSIGN, "LLVM_22.1") in result
    assert ("_ZN4llvm5Value3useEv", "LLVM_22.1") in result
    # undefined must not appear
    assert ("__gxx_personality_v0", "GCC_3.0") not in result


def test_exported_versioned_caches_result():
    nm_out = "000000001234 T mysym@@VER_1.0\n"
    cache: dict = {}
    mock = MagicMock(return_value=_mock_run(nm_out))
    with patch("sysforge.primitives.abi_check.subprocess.run", mock):
        r1 = _exported_versioned("/usr/lib/libfoo.so.1", cache)
        r2 = _exported_versioned("/usr/lib/libfoo.so.1", cache)

    # subprocess.run called exactly once — second call served from cache
    assert mock.call_count == 1
    assert r1 == r2


# ---------------------------------------------------------------------------
# _demangle
# ---------------------------------------------------------------------------

def test_demangle_returns_readable_names():
    demangled_out = "std::string::_M_assign(std::string const&)\n"
    with patch("sysforge.primitives.abi_check.subprocess.run",
               return_value=_mock_run(demangled_out)):
        result = _demangle([_ASSIGN])

    assert result[_ASSIGN] == "std::string::_M_assign(std::string const&)"


def test_demangle_empty_input():
    result = _demangle([])
    assert result == {}


def test_demangle_fallback_on_failure():
    with patch("sysforge.primitives.abi_check.subprocess.run",
               return_value=_mock_run("", returncode=1)):
        result = _demangle(["_ZNfoo"])
    assert result == {"_ZNfoo": "_ZNfoo"}


# ---------------------------------------------------------------------------
# check_package_abi — integration-level (mocked at subprocess boundary)
# ---------------------------------------------------------------------------

def test_check_package_abi_no_so_files():
    """Package with no .so files → no-op, empty issues list."""
    listing = "usr/bin/mytool\nusr/share/doc/readme.txt\n"
    with patch("sysforge.primitives.abi_check.subprocess.run",
               return_value=_mock_run(listing)):
        issues = check_package_abi(Path("mytool-1.0-1-x86_64.pkg.tar.zst"))

    assert issues == []


def test_check_package_abi_clean_package():
    """Package whose .so has undefined versioned symbols all satisfied by NEEDED libs."""
    bsdtar_list = "usr/lib/libfoo.so.1\n"
    nm_undef = "                 U _Z3foov@MYLIB_1.0\n"
    readelf_needed = " 0x1 (NEEDED)  Shared library: [libbar.so.1]\n"
    ldconfig_out = "\tlibbar.so.1 (libc6,x86-64) => /usr/lib/libbar.so.1\n"
    nm_export = "0000001234 T _Z3foov@@MYLIB_1.0\n"
    cppfilt_out = "foo()\n"

    def dispatcher(cmd, **_kw):
        tool = cmd[0]
        if tool == "bsdtar" and "-t" in cmd:
            return _mock_run(bsdtar_list)
        if tool == "bsdtar" and "-x" in cmd:
            # Simulate extraction: create the file in the temp dir
            dest_flag_idx = cmd.index("-C") + 1
            dest = Path(cmd[dest_flag_idx])
            member = cmd[-1]
            extracted = dest / member
            extracted.parent.mkdir(parents=True, exist_ok=True)
            extracted.write_bytes(b"\x7fELF")  # fake ELF content
            return _mock_run("")
        if tool == "nm":
            path = cmd[-1]
            if "/usr/lib/" in path:
                return _mock_run(nm_export)
            return _mock_run(nm_undef)
        if tool == "readelf":
            return _mock_run(readelf_needed)
        if tool == "ldconfig":
            return _mock_run(ldconfig_out)
        if tool == "c++filt":
            return _mock_run(cppfilt_out)
        return _mock_run("")

    with patch("sysforge.primitives.abi_check.subprocess.run", side_effect=dispatcher):
        issues = check_package_abi(Path("libfoo-1.0-1-x86_64.pkg.tar.zst"))

    assert issues == []


def test_check_package_abi_missing_symbol():
    """Package whose .so references a versioned symbol not exported by any NEEDED lib."""
    bsdtar_list = "usr/lib/libclang-cpp.so.22.1\n"

    missing_sym = "_ZNSt7__cxx1112basic_stringIcSt11char_traitsIcESaIcEE9_M_assignERKS4_"
    nm_undef = f"                 U {missing_sym}@LLVM_22.1\n"
    readelf_needed = " 0x1 (NEEDED)  Shared library: [libLLVM.so.22.1]\n"
    ldconfig_out = "\tlibLLVM.so.22.1 (libc6,x86-64) => /usr/lib/libLLVM.so.22.1\n"
    # The system libLLVM does NOT export this symbol (simulates the PGO ABI break)
    nm_export = "0000001234 T _ZN4llvm5ValueE@@LLVM_22.1\n"
    cppfilt_out = "std::string::_M_assign(std::string const&)\n"

    def dispatcher(cmd, **_kw):
        tool = cmd[0]
        if tool == "bsdtar" and "-t" in cmd:
            return _mock_run(bsdtar_list)
        if tool == "bsdtar" and "-x" in cmd:
            dest = Path(cmd[cmd.index("-C") + 1])
            member = cmd[-1]
            extracted = dest / member
            extracted.parent.mkdir(parents=True, exist_ok=True)
            extracted.write_bytes(b"\x7fELF")
            return _mock_run("")
        if tool == "nm":
            path = cmd[-1]
            # Only return exports for the exact system lib path from ldconfig
            if path == "/usr/lib/libLLVM.so.22.1":
                return _mock_run(nm_export)
            return _mock_run(nm_undef)
        if tool == "readelf":
            return _mock_run(readelf_needed)
        if tool == "ldconfig":
            return _mock_run(ldconfig_out)
        if tool == "c++filt":
            return _mock_run(cppfilt_out)
        return _mock_run("")

    with patch("sysforge.primitives.abi_check.subprocess.run", side_effect=dispatcher):
        issues = check_package_abi(Path("clang-22.1-1-x86_64.pkg.tar.zst"))

    assert len(issues) == 1
    assert "libclang-cpp.so.22.1" in issues[0]
    assert "LLVM_22.1" in issues[0]
    # Demangled name should appear
    assert "std::string" in issues[0]


def test_check_package_abi_needed_lib_not_in_ldconfig():
    """NEEDED lib is not in ldconfig — report it as missing, not as symbol error."""
    bsdtar_list = "usr/lib/libfoo.so.1\n"
    nm_undef = "                 U _Z3barv@MYLIB_1.0\n"
    readelf_needed = " 0x1 (NEEDED)  Shared library: [libbar.so.1]\n"
    ldconfig_out = ""  # libbar.so.1 absent from ldconfig
    cppfilt_out = "bar()\n"

    def dispatcher(cmd, **_kw):
        tool = cmd[0]
        if tool == "bsdtar" and "-t" in cmd:
            return _mock_run(bsdtar_list)
        if tool == "bsdtar" and "-x" in cmd:
            dest = Path(cmd[cmd.index("-C") + 1])
            member = cmd[-1]
            extracted = dest / member
            extracted.parent.mkdir(parents=True, exist_ok=True)
            extracted.write_bytes(b"\x7fELF")
            return _mock_run("")
        if tool == "nm":
            return _mock_run(nm_undef)
        if tool == "readelf":
            return _mock_run(readelf_needed)
        if tool == "ldconfig":
            return _mock_run(ldconfig_out)
        if tool == "c++filt":
            return _mock_run(cppfilt_out)
        return _mock_run("")

    with patch("sysforge.primitives.abi_check.subprocess.run", side_effect=dispatcher):
        issues = check_package_abi(Path("libfoo-1.0-1-x86_64.pkg.tar.zst"))

    # Should report both the missing lib and the unsatisfied symbol
    assert any("libbar.so.1" in i and "not found in ldconfig" in i for i in issues)


def test_check_package_abi_bsdtar_list_failure():
    """bsdtar failure on list → no issues, no crash."""
    with patch("sysforge.primitives.abi_check.subprocess.run",
               return_value=_mock_run("", returncode=1)):
        issues = check_package_abi(Path("bad.pkg.tar.zst"))
    assert issues == []


# ---------------------------------------------------------------------------
# check_so_files — loose .so paths, no archive involved
# ---------------------------------------------------------------------------

def test_check_so_files_empty_list():
    """No .so paths → empty issues, no subprocess calls."""
    with patch("sysforge.primitives.abi_check.subprocess.run") as m:
        issues = check_so_files([])
    assert issues == []
    assert m.call_count == 0


def test_check_so_files_missing_symbol_on_installed_so(tmp_path):
    """check_so_files operating on a .so path directly (installed-file use case)."""
    so_path = tmp_path / "libclang-cpp.so.22.1"
    so_path.write_bytes(b"\x7fELF")

    missing_sym = "_ZNSt7__cxx1112basic_stringIcSt11char_traitsIcESaIcEE9_M_assignERKS4_"
    nm_undef = f"                 U {missing_sym}@LLVM_22.1\n"
    readelf_needed = " 0x1 (NEEDED)  Shared library: [libLLVM.so.22.1]\n"
    ldconfig_out = "\tlibLLVM.so.22.1 (libc6,x86-64) => /usr/lib/libLLVM.so.22.1\n"
    nm_export = "0000001234 T _ZN4llvm5ValueE@@LLVM_22.1\n"
    cppfilt_out = "std::string::_M_assign(std::string const&)\n"

    def dispatcher(cmd, **_kw):
        tool = cmd[0]
        if tool == "nm":
            return _mock_run(nm_export if cmd[-1] == "/usr/lib/libLLVM.so.22.1" else nm_undef)
        if tool == "readelf":
            return _mock_run(readelf_needed)
        if tool == "ldconfig":
            return _mock_run(ldconfig_out)
        if tool == "c++filt":
            return _mock_run(cppfilt_out)
        return _mock_run("")

    with patch("sysforge.primitives.abi_check.subprocess.run", side_effect=dispatcher):
        issues = check_so_files([so_path])

    assert len(issues) == 1
    assert "libclang-cpp.so.22.1" in issues[0]
    assert "LLVM_22.1" in issues[0]
    assert "std::string" in issues[0]


# ---------------------------------------------------------------------------
# Shim-library allowlist
# ---------------------------------------------------------------------------

def test_is_shim_lib_recognises_known_benign():
    assert _is_shim_lib(Path("/usr/lib/libnsl.so.1"))
    assert _is_shim_lib(Path("/usr/lib/libc_malloc_debug.so"))
    assert _is_shim_lib(Path("/usr/lib/libc_malloc_debug.so.0"))
    assert not _is_shim_lib(Path("/usr/lib/libc.so.6"))
    assert not _is_shim_lib(Path("/usr/lib/libLLVM.so.22.1"))


def test_check_so_files_skips_shim_libs(tmp_path):
    """Known-benign compat shims are skipped — no subprocess calls, no issues."""
    shim = tmp_path / "libnsl.so.1"
    shim.write_bytes(b"\x7fELF")

    with patch("sysforge.primitives.abi_check.subprocess.run") as m:
        issues = check_so_files([shim])

    assert issues == []
    # ldconfig -p is still called unconditionally, but no nm/readelf on the shim
    for call in m.call_args_list:
        cmd = call.args[0]
        assert cmd[0] != "nm", "nm must not be invoked on shim libs"
        assert cmd[0] != "readelf", "readelf must not be invoked on shim libs"


# ---------------------------------------------------------------------------
# Precision: nm parsers
# ---------------------------------------------------------------------------

def test_parse_nm_exports_captures_default_and_nondefault():
    """Both sym@@VER (default) and sym@VER (non-default back-compat) are exports."""
    nm_out = (
        "0000001234 T realpath@@GLIBC_2.3\n"      # default
        "0000001230 T realpath@GLIBC_2.2.5\n"     # non-default back-compat
        "0000005678 W advance@GLIBC_2.2.5\n"      # weak defined, non-default
        "                 U __undef@GLIBC_2.0\n"   # undefined — not an export
        "0000009999 T plain_unversioned\n"        # no version — skipped
    )
    exports = _parse_nm_exports(nm_out)
    assert ("realpath", "GLIBC_2.3") in exports
    assert ("realpath", "GLIBC_2.2.5") in exports     # the key non-default capture
    assert ("advance", "GLIBC_2.2.5") in exports
    assert ("__undef", "GLIBC_2.0") not in exports
    assert not any(s == "plain_unversioned" for s, _ in exports)


def test_parse_nm_undefined_strong_versioned_only():
    """Only strong (U) versioned undefined refs; weak/defined/unversioned excluded."""
    nm_out = (
        "                 U needsym@LLVM_22.1\n"     # strong undefined, versioned
        "                 U plain_undef\n"           # strong undefined, no version
        "                 w weak_undef@GLIBC_2.0\n"  # weak undefined — excluded
        "0000001234 T defined@@LLVM_22.1\n"          # defined — excluded
    )
    undef = _parse_nm_undefined(nm_out)
    assert undef == {("needsym", "LLVM_22.1")}


# ---------------------------------------------------------------------------
# Precision: Verneed (.gnu.version_r) parsing
# ---------------------------------------------------------------------------

def test_parse_verneed_binds_versions_to_sonames():
    version_info = (
        "Version symbols section '.gnu.version' contains 5 entries:\n"
        "  ignored: Name: SHOULD_NOT_APPEAR\n"
        "\n"
        "Version needs section '.gnu.version_r' contains 2 entries:\n"
        " Addr: 0x0  Offset: 0x0  Link: 4 (.dynstr)\n"
        "  000000: Version: 1  File: libLLVM.so.22.1  Cnt: 1\n"
        "  0x0010:   Name: LLVM_22.1  Flags: none  Version: 12\n"
        "  000010: Version: 1  File: libc.so.6  Cnt: 2\n"
        "  0x0020:   Name: GLIBC_2.2.5  Flags: none  Version: 13\n"
        "  0x0030:   Name: GLIBC_2.3  Flags: none  Version: 14\n"
    )
    m = _parse_verneed(version_info)
    assert m["LLVM_22.1"] == {"libLLVM.so.22.1"}
    assert m["GLIBC_2.2.5"] == {"libc.so.6"}
    assert m["GLIBC_2.3"] == {"libc.so.6"}
    # Names outside the version-needs section must not leak in.
    assert "SHOULD_NOT_APPEAR" not in m


def test_parse_verneed_empty_when_no_section():
    assert _parse_verneed("no verneed here\n") == {}


# ---------------------------------------------------------------------------
# Precision: LLVM optional target-init recognition
# ---------------------------------------------------------------------------

def test_is_optional_llvm_target_init_matches_target_entry_points():
    for sym in (
        "LLVMInitializeAMDGPUTarget",
        "LLVMInitializeAMDGPUTargetInfo",
        "LLVMInitializeAMDGPUTargetMC",
        "LLVMInitializeAMDGPUAsmParser",
        "LLVMInitializeAMDGPUAsmPrinter",
        "LLVMInitializeAMDGPUDisassembler",
        "LLVMInitializeAArch64AsmPrinter",
    ):
        assert _is_optional_llvm_target_init(sym, "LLVM_22.1"), sym


def test_is_optional_llvm_target_init_rejects_real_breaks_and_other_namespaces():
    # A C++ stdlib symbol mis-bound to LLVM_* is a genuine break, not optional.
    assert not _is_optional_llvm_target_init(
        "_ZNSt7__cxx1112basic_stringIcSt11char_traitsIcESaIcEE9_M_assignERKS4_",
        "LLVM_22.1",
    )
    # Right name shape but wrong version namespace → not demoted.
    assert not _is_optional_llvm_target_init("LLVMInitializeAMDGPUTarget", "GLIBC_2.3")
    # LLVMInitializeCore is always present (not a target backend) → not optional.
    assert not _is_optional_llvm_target_init("LLVMInitializeCore", "LLVM_22.1")


# ---------------------------------------------------------------------------
# Precision: check_so_files end-to-end (mocked subprocess)
# ---------------------------------------------------------------------------

_ELF64_HEADER = "ELF Header:\n  Class:                             ELF64\n"


def _precision_dispatcher(*, so_undef, needed, ldconfig, lib_exports,
                          verinfo="", cppfilt=""):
    """Build a subprocess.run side_effect for a single checked .so.

    lib_exports maps an on-disk lib path → its `nm -D` output. Any nm call on a
    path not in lib_exports returns the checked .so's own undefined output.
    """
    def dispatcher(cmd, **_kw):
        tool = cmd[0]
        if tool == "nm":
            return _mock_run(lib_exports.get(cmd[-1], so_undef))
        if tool == "readelf":
            if "--version-info" in cmd:
                return _mock_run(verinfo)
            if "-h" in cmd:
                return _mock_run(_ELF64_HEADER)
            return _mock_run(needed)  # -d
        if tool == "ldconfig":
            return _mock_run(ldconfig)
        if tool == "c++filt":
            return _mock_run(cppfilt or "\n".join(cmd[1:]))
        return _mock_run("")
    return dispatcher


def test_check_so_files_nondefault_export_satisfies(tmp_path):
    """A requirement sym@VER satisfied by a non-default sym@VER export → clean."""
    so = tmp_path / "libfoo.so.1"
    so.write_bytes(b"\x7fELF")
    dispatcher = _precision_dispatcher(
        so_undef="                 U realpath@GLIBC_2.2.5\n",
        needed=" 0x1 (NEEDED)  Shared library: [libc.so.6]\n",
        ldconfig="\tlibc.so.6 (libc6,x86-64) => /usr/lib/libc.so.6\n",
        lib_exports={
            # libc exports realpath ONLY as a non-default single-@ version.
            "/usr/lib/libc.so.6": (
                "0000001234 T realpath@@GLIBC_2.3\n"
                "0000001230 T realpath@GLIBC_2.2.5\n"
            ),
        },
        verinfo=(
            "Version needs section '.gnu.version_r' contains 1 entries:\n"
            "  000000: Version: 1  File: libc.so.6  Cnt: 1\n"
            "  0x0010:   Name: GLIBC_2.2.5  Flags: none  Version: 2\n"
        ),
    )
    with patch("sysforge.primitives.abi_check.subprocess.run", side_effect=dispatcher):
        issues = check_so_files([so])
    assert issues == []


def test_check_so_files_host_provided_version_not_flagged(tmp_path):
    """A version bound (Verneed) to no NEEDED lib is host/loader-provided → skipped."""
    so = tmp_path / "plugin.so"
    so.write_bytes(b"\x7fELF")
    dispatcher = _precision_dispatcher(
        so_undef="                 U host_symbol@APP_1.0\n",
        needed=" 0x1 (NEEDED)  Shared library: [libsupport.so.1]\n",
        ldconfig="\tlibsupport.so.1 (libc6,x86-64) => /usr/lib/libsupport.so.1\n",
        lib_exports={"/usr/lib/libsupport.so.1": "0000001234 T other@@SUP_1.0\n"},
        # APP_1.0 is provided by the executable that dlopens this plugin, not by
        # any NEEDED lib — Verneed binds it to a non-NEEDED file.
        verinfo=(
            "Version needs section '.gnu.version_r' contains 1 entries:\n"
            "  000000: Version: 1  File: the_app  Cnt: 1\n"
            "  0x0010:   Name: APP_1.0  Flags: none  Version: 2\n"
        ),
    )
    with patch("sysforge.primitives.abi_check.subprocess.run", side_effect=dispatcher):
        issues = check_so_files([so])
    assert issues == []


def test_check_so_files_llvm_target_init_demoted_to_benign(tmp_path):
    """An absent LLVM target-init symbol (version present) is demoted, not flagged."""
    so = tmp_path / "radeonsi_drv_video.so"
    so.write_bytes(b"\x7fELF")
    dispatcher = _precision_dispatcher(
        so_undef="                 U LLVMInitializeAMDGPUTarget@LLVM_22.1\n",
        needed=" 0x1 (NEEDED)  Shared library: [libLLVM.so.22.1]\n",
        ldconfig="\tlibLLVM.so.22.1 (libc6,x86-64) => /usr/lib/libLLVM.so.22.1\n",
        # libLLVM defines LLVM_22.1 (X86 target present) but NOT the AMDGPU init.
        lib_exports={"/usr/lib/libLLVM.so.22.1": "0461baa0 T LLVMInitializeX86Target@@LLVM_22.1\n"},
        verinfo=(
            "Version needs section '.gnu.version_r' contains 1 entries:\n"
            "  000000: Version: 1  File: libLLVM.so.22.1  Cnt: 1\n"
            "  0x0010:   Name: LLVM_22.1  Flags: none  Version: 2\n"
        ),
    )
    benign: list[str] = []
    with patch("sysforge.primitives.abi_check.subprocess.run", side_effect=dispatcher):
        issues = check_so_files([so], benign_sink=benign)
    assert issues == []
    assert len(benign) == 1
    assert "LLVMInitializeAMDGPUTarget@LLVM_22.1" in benign[0]


def test_check_so_files_genuine_drift_still_flagged(tmp_path):
    """A required version absent from the bound lib (soname/version skew) is hard."""
    so = tmp_path / "libconsumer.so.1"
    so.write_bytes(b"\x7fELF")
    dispatcher = _precision_dispatcher(
        so_undef="                 U _Z3barv@MYLIB_2.0\n",
        needed=" 0x1 (NEEDED)  Shared library: [libbar.so.1]\n",
        ldconfig="\tlibbar.so.1 (libc6,x86-64) => /usr/lib/libbar.so.1\n",
        # libbar only provides MYLIB_1.0 — the required MYLIB_2.0 node is absent.
        lib_exports={"/usr/lib/libbar.so.1": "0000001234 T _Z3barv@@MYLIB_1.0\n"},
        verinfo=(
            "Version needs section '.gnu.version_r' contains 1 entries:\n"
            "  000000: Version: 1  File: libbar.so.1  Cnt: 1\n"
            "  0x0010:   Name: MYLIB_2.0  Flags: none  Version: 2\n"
        ),
        cppfilt="bar()\n",
    )
    with patch("sysforge.primitives.abi_check.subprocess.run", side_effect=dispatcher):
        issues = check_so_files([so])
    assert len(issues) == 1
    assert "MYLIB_2.0" in issues[0]
    assert "_Z3barv" in issues[0]


# ---------------------------------------------------------------------------
# find_abi_issues attribution + source_built_skew_findings (3.2.0-B20)
# ---------------------------------------------------------------------------

_LLVM = "/usr/lib/libLLVM.so.22.1"


def test_find_abi_issues_attributes_a_symbol_to_the_lib_defining_its_version(tmp_path):
    """The mesa/PGO-libLLVM case: the version node exists in the installed
    libLLVM but the std:: symbol inside it does not — attribute to libLLVM."""
    so = tmp_path / "libgallium-26.2.2.so"
    so.write_bytes(b"\x7fELF")

    def dispatcher(cmd, **_kw):
        tool = cmd[0]
        if tool == "nm":
            if cmd[-1] == _LLVM:
                return _mock_run("0000001234 T _ZN4llvm5ValueE@@LLVM_22.1\n")
            return _mock_run(f"                 U {_ASSIGN}@LLVM_22.1\n")
        if tool == "readelf":
            return _mock_run(" 0x1 (NEEDED)  Shared library: [libLLVM.so.22.1]\n")
        if tool == "ldconfig":
            return _mock_run(f"\tlibLLVM.so.22.1 (libc6,x86-64) => {_LLVM}\n")
        return _mock_run("")

    with patch("sysforge.primitives.abi_check.subprocess.run", side_effect=dispatcher):
        findings = find_abi_issues([so])

    assert [(f.kind, f.libs) for f in findings] == [("symbol", (_LLVM,))]
    assert findings[0].so == so.name
    assert "LLVM_22.1" in findings[0].message


def _symbol_finding(lib=_LLVM):
    return AbiFinding(so="libgallium.so", kind="symbol",
                      message="libgallium.so: … @LLVM_22.1", libs=(lib,))


def test_skew_gate_blocks_a_finding_against_a_source_built_lib():
    missing = AbiFinding(so="libgallium.so", kind="missing_needed", message="n")
    with patch("sysforge.primitives.abi_check.package_abi_findings",
               return_value=[_symbol_finding(), missing]), \
         patch("sysforge.primitives.pacman.owners_of",
               return_value={Path(_LLVM): "llvm-libs"}):
        got = source_built_skew_findings(
            [Path("mesa-1-1-x86_64.pkg.tar"), Path("mesa-1-1-x86_64.pkg.tar.sig")],
            {"llvm-libs"})
    assert got == [_symbol_finding()]


def test_skew_gate_ignores_findings_against_repo_libs():
    with patch("sysforge.primitives.abi_check.package_abi_findings",
               return_value=[_symbol_finding("/usr/lib/libz.so.1")]), \
         patch("sysforge.primitives.pacman.owners_of",
               return_value={Path("/usr/lib/libz.so.1"): "zlib"}):
        assert source_built_skew_findings([Path("foo.pkg.tar")], {"llvm-libs"}) == []


def test_skew_gate_does_not_block_on_undetermined_ownership():
    with patch("sysforge.primitives.abi_check.package_abi_findings",
               return_value=[_symbol_finding()]), \
         patch("sysforge.primitives.pacman.owners_of", return_value={}):
        assert source_built_skew_findings([Path("mesa.pkg.tar")], {"llvm-libs"}) == []


def test_skew_gate_is_inert_without_source_built_packages():
    with patch("sysforge.primitives.abi_check.package_abi_findings",
               side_effect=AssertionError("must not extract")):
        assert source_built_skew_findings([Path("mesa.pkg.tar")], set()) == []


# ---------------------------------------------------------------------------
# ELF class matching: a 32-bit .so resolves only against 32-bit exports
# (3.5.0-DEV1: mutation survivors)
# ---------------------------------------------------------------------------

_READELF_H = """ELF Header:
  Magic:   7f 45 4c 46 01 01 01 00 00 00 00 00 00 00 00 00
  Class:                             {klass}
  Data:                              2's complement, little endian
"""


@pytest.mark.parametrize("klass", ["ELF32", "ELF64"])
def test_elf_class_reads_the_header_class(klass):
    from sysforge.primitives import abi_check
    probe = MagicMock(returncode=0, stdout=_READELF_H.format(klass=klass))
    with patch.object(abi_check.run, "probe", return_value=probe) as p:
        assert abi_check._elf_class(Path("/x/libfoo.so.1")) == klass
    assert p.call_args.args[0] == ["readelf", "-h", "/x/libfoo.so.1"]


@pytest.mark.parametrize("returncode,stdout", [
    (1, _READELF_H.format(klass="ELF64")),   # readelf failed
    (0, "ELF Header:\n  Data: little endian\n"),  # no Class line
    (0, "  Class:\n"),                         # Class with no value
])
def test_elf_class_is_empty_when_unknown(returncode, stdout):
    from sysforge.primitives import abi_check
    with patch.object(abi_check.run, "probe",
                      return_value=MagicMock(returncode=returncode, stdout=stdout)):
        assert abi_check._elf_class(Path("/x/libfoo.so")) == ""


@pytest.mark.parametrize("tag,klass", [
    ("libc6,x86-64", "ELF64"), ("libc6,AArch64", "ELF64"), ("libc6,aarch64", "ELF64"),
    ("libc6,64bit", "ELF64"), ("libc6", "ELF32"), ("libc6,hard-float", "ELF32"),
])
def test_ldconfig_tag_class(tag, klass):
    from sysforge.primitives import abi_check
    assert abi_check._ldconfig_tag_class(tag) == klass


# ---------------------------------------------------------------------------
# Parser and guard edges (3.5.0-DEV1: mutation survivors)
# ---------------------------------------------------------------------------

def test_parse_nm_undefined_drops_malformed_versions():
    assert _parse_nm_undefined("U foo@@V1\nU @V1\nU foo@\nU bar@V2\n") == {("bar", "V2")}


def test_parse_nm_exports_drops_malformed_versions():
    out = "0001 T @@V1\n0002 T foo@@\n0003 T bar@V2\n0004 T baz@@V3\n"
    assert _parse_nm_exports(out) == {("bar", "V2"), ("baz", "V3")}


_VERINFO = """\
Version definition section '.gnu.version_d' contains 1 entry:
  0x0000: Rev: 1  Flags: BASE  Index: 1  Cnt: 1  Name: libdef.so.1
  0x001c: Name: DEF_ONLY  Flags: none  Version: 2

Version needs section '.gnu.version_r' contains 1 entry:
  0x0000: Name: ORPHAN_BEFORE_FILE  Flags: none  Version: 9
  0x0000: Version: 1  File: libc.so.6  Cnt: 1
  0x0010:   Name: GLIBC_2.34  Flags: none  Version: 3

Version definition section '.gnu.version_d' contains 1 entry:
  0x0000: Version: 1  File: libnot.so.1  Cnt: 1
  0x0010:   Name: AFTER_NEEDS  Flags: none  Version: 4
"""


def test_parse_verneed_reads_only_the_needs_section_and_bound_names():
    """Name lines before the needs section, before its first File, or in a
    later definition section never count."""
    assert _parse_verneed(_VERINFO) == {"GLIBC_2.34": {"libc.so.6"}}


def test_verneed_map_is_empty_when_readelf_fails():
    from sysforge.primitives import abi_check
    with patch.object(abi_check.run, "probe",
                      return_value=MagicMock(returncode=1, stdout=_VERINFO)):
        assert abi_check._verneed_map(Path("/x/lib.so")) == {}


def test_extract_sos_warns_only_on_failure_and_skips_directories(tmp_path):
    from sysforge.primitives import abi_check
    (tmp_path / "usr/lib/libfoo.so.1").parent.mkdir(parents=True)
    (tmp_path / "usr/lib/libfoo.so.1").write_bytes(b"\x7fELF")
    (tmp_path / "usr/lib/dir.so").mkdir()
    members = ["usr/lib/libfoo.so.1", "usr/lib/dir.so", "usr/lib/absent.so"]
    for rc, warned in ((0, False), (1, True)):
        with patch.object(abi_check.run, "probe",
                          return_value=MagicMock(returncode=rc, stderr="boom")), \
             patch.object(type(abi_check._log), "warn") as warn:
            got = _extract_sos(Path("/x/p.pkg.tar.zst"), members, tmp_path)
        assert got == [tmp_path / "usr/lib/libfoo.so.1"]
        assert warn.called is warned


def test_skip_list_names_bundled_binaries_only():
    from sysforge.primitives.abi_check import is_abi_check_skipped_package
    assert is_abi_check_skipped_package("steam") is True
    assert is_abi_check_skipped_package("mesa") is False


def test_abi_finding_is_immutable():
    import dataclasses
    f = AbiFinding(so="libx.so", kind="symbol", message="m", libs=())
    with pytest.raises(dataclasses.FrozenInstanceError):
        f.kind = "missing_needed"  # type: ignore[misc]


def test_skew_needs_a_symbol_finding_with_an_attributed_lib(tmp_path):
    from sysforge.primitives import abi_check, pacman
    pkg = tmp_path / "mesa-1-1-x86_64.pkg.tar.zst"
    findings = [AbiFinding(so="a.so", kind="missing_needed", message="m",
                           libs=("/usr/lib/libLLVM.so",)),
                AbiFinding(so="a.so", kind="symbol", message="s", libs=())]
    with patch.object(abi_check, "package_abi_findings", return_value=findings), \
         patch.object(pacman, "owners_of",
                      side_effect=lambda paths: pytest.fail("no candidate to attribute")):
        assert source_built_skew_findings([pkg], {"llvm"}) == []


def test_post_build_report_says_when_nothing_was_built():
    from sysforge.primitives import abi_check
    with patch.object(type(abi_check._log), "info") as info:
        abi_check.report_post_build_abi([])
    assert any("No built packages" in c.args[0] for c in info.call_args_list)
    with patch.object(type(abi_check._log), "info") as info, \
         patch.object(abi_check, "check_package_abi", return_value=[]):
        abi_check.report_post_build_abi([Path("/x/a.pkg.tar.zst")])
    assert not any("No built packages" in c.args[0] for c in info.call_args_list)


def test_parse_verneed_ignores_lines_before_any_section_header():
    pre = ("  0x0000: Version: 1  File: libpre.so.1  Cnt: 1\n"
           "  0x0010:   Name: BEFORE_ANY_SECTION  Flags: none  Version: 2\n")
    assert _parse_verneed(pre + _VERINFO) == {"GLIBC_2.34": {"libc.so.6"}}


# ---------------------------------------------------------------------------
# The loader's own search: RUNPATH, and symbols from NEEDED libs' own deps (4.1.0-B4)
# ---------------------------------------------------------------------------

def _elf_host(tmp_path, libs):
    """A fake ELF world. *libs* maps a path (relative to tmp_path, or absolute
    under /usr/lib) to {"needed": [...], "runpath": str|None, "undef": [...],
    "exports": [...], "verneed": {soname: [versions]}}. Returns the patched
    subprocess.run dispatcher and an ldconfig map {soname: path}."""
    files = {}
    for rel, spec in libs.items():
        p = Path(rel) if rel.startswith("/") else tmp_path / rel
        if not rel.startswith("/"):
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"\x7fELF")
        files[str(p)] = spec
    ldconfig = "".join(f"\t{Path(p).name} (libc6,x86-64) => {p}\n"
                       for p, s in files.items() if s.get("in_cache"))

    def dispatcher(cmd, **_kw):
        tool, path = cmd[0], cmd[-1]
        spec = files.get(path, {})
        if tool == "ldconfig":
            return _mock_run(ldconfig)
        if tool == "nm":
            out = "".join(f"                 U {s}\n" for s in spec.get("undef", []))
            out += "".join(f"0000000000001000 T {s}\n" for s in spec.get("exports", []))
            return _mock_run(out)
        if tool == "readelf" and "-h" in cmd:
            return _mock_run("  Class:                             ELF64\n")
        if tool == "readelf" and "-d" in cmd:
            out = "".join(f" 0x0000000000000001 (NEEDED)             Shared library: [{n}]\n"
                          for n in spec.get("needed", []))
            if spec.get("runpath"):
                out += (" 0x000000000000001d (RUNPATH)            "
                        f"Library runpath: [{spec['runpath']}]\n")
            return _mock_run(out)
        if tool == "readelf" and "--version-info" in cmd:
            out = "Version needs section '.gnu.version_r' contains 1 entry:\n"
            for soname, vers in spec.get("verneed", {}).items():
                out += f"  000000: Version: 1  File: {soname}  Cnt: {len(vers)}\n"
                out += "".join(f"  0x0010:   Name: {v}  Flags: none  Version: 2\n" for v in vers)
            return _mock_run(out)
        return _mock_run("")
    return dispatcher


def test_needed_lib_found_through_runpath_is_not_missing(tmp_path):
    """systemd's plugins NEED libsystemd-shared-*.so from RUNPATH /usr/lib/systemd,
    which is not in the ldconfig cache: the loader finds it, so must the checker."""
    from sysforge.primitives.abi_check import find_abi_issues
    priv = tmp_path / "priv"
    run = _elf_host(tmp_path, {
        "plugin/libtoken.so": {"needed": ["libshared-1.so"], "runpath": str(priv),
                               "undef": ["shared_fn@SHARED_1"],
                               "verneed": {"libshared-1.so": ["SHARED_1"]}},
        "priv/libshared-1.so": {"exports": ["shared_fn@@SHARED_1"]},
    })
    with patch("sysforge.primitives.abi_check.subprocess.run", side_effect=run):
        assert find_abi_issues([tmp_path / "plugin/libtoken.so"]) == []


def test_runpath_origin_is_the_library_s_own_directory(tmp_path):
    from sysforge.primitives.abi_check import find_abi_issues
    run = _elf_host(tmp_path, {
        "lib/app/libuser.so": {"needed": ["libpriv.so"], "runpath": "$ORIGIN/../priv",
                               "undef": ["p@PRIV_1"], "verneed": {"libpriv.so": ["PRIV_1"]}},
        "lib/priv/libpriv.so": {"exports": ["p@@PRIV_1"]},
    })
    with patch("sysforge.primitives.abi_check.subprocess.run", side_effect=run):
        assert find_abi_issues([tmp_path / "lib/app/libuser.so"]) == []


def test_symbol_from_a_needed_lib_s_own_dependency_is_satisfied(tmp_path):
    """libnvidia-pkcs11 binds dlopen@GLIBC_2.2.5 to libdl.so.2, which since
    glibc 2.34 is a stub defining only the version node; dlopen itself is in
    libc.so.6, which libdl.so.2 NEEDs and the loader searches too."""
    from sysforge.primitives.abi_check import find_abi_issues
    run = _elf_host(tmp_path, {
        "nv/libpkcs11.so": {"needed": ["libdl.so.2"], "undef": ["dlopen@GLIBC_2.2.5"],
                            "verneed": {"libdl.so.2": ["GLIBC_2.2.5"]}},
        "sys/libdl.so.2": {"needed": ["libc.so.6"], "in_cache": True,
                           "exports": ["__libdl_version_placeholder@GLIBC_2.2.5"]},
        "sys/libc.so.6": {"in_cache": True,
                          "exports": ["dlopen@GLIBC_2.2.5", "dlopen@@GLIBC_2.34"]},
    })
    with patch("sysforge.primitives.abi_check.subprocess.run", side_effect=run):
        assert find_abi_issues([tmp_path / "nv/libpkcs11.so"]) == []


def test_symbol_missing_from_the_whole_closure_is_still_reported(tmp_path):
    from sysforge.primitives.abi_check import find_abi_issues
    run = _elf_host(tmp_path, {
        "nv/libpkcs11.so": {"needed": ["libdl.so.2"], "undef": ["dlgone@GLIBC_2.2.5"],
                            "verneed": {"libdl.so.2": ["GLIBC_2.2.5"]}},
        "sys/libdl.so.2": {"needed": ["libc.so.6"], "in_cache": True,
                           "exports": ["__libdl_version_placeholder@GLIBC_2.2.5"]},
        "sys/libc.so.6": {"in_cache": True, "exports": ["dlopen@GLIBC_2.2.5"]},
    })
    with patch("sysforge.primitives.abi_check.subprocess.run", side_effect=run):
        issues = find_abi_issues([tmp_path / "nv/libpkcs11.so"])
    assert [i.kind for i in issues] == ["symbol"]


def test_needed_lib_beside_it_in_a_private_dir_is_not_missing(tmp_path):
    """libsystemd-core has no RUNPATH: the systemd binaries that load it load
    libsystemd-shared from the same private dir through theirs first, and the
    loader matches an already-loaded soname by name."""
    from sysforge.primitives.abi_check import find_abi_issues
    run = _elf_host(tmp_path, {
        "priv/libcore.so": {"needed": ["libshared-1.so"], "undef": ["shared_fn@SHARED_1"],
                            "verneed": {"libshared-1.so": ["SHARED_1"]}},
        "priv/libshared-1.so": {"exports": ["shared_fn@@SHARED_1"]},
    })
    with patch("sysforge.primitives.abi_check.subprocess.run", side_effect=run):
        assert find_abi_issues([tmp_path / "priv/libcore.so"]) == []


_SYSTEMD_CORE = sorted(Path("/usr/lib/systemd").glob("libsystemd-core-*.so"))


@pytest.mark.skipif(not _SYSTEMD_CORE, reason="needs an installed systemd")
def test_real_systemd_private_libraries_are_clean():
    """Against the real files: libsystemd-core NEEDs libsystemd-shared from
    /usr/lib/systemd, which is in no ldconfig cache (4.1.0-B4)."""
    from sysforge.primitives.abi_check import find_abi_issues
    assert [f.message for f in find_abi_issues(_SYSTEMD_CORE)] == []


# ---------------------------------------------------------------------------
# NEEDED resolution over executables and libraries (4.1.0-B5)
# ---------------------------------------------------------------------------

from tests.elf_fixture import write_elf  # noqa: E402


def test_read_elf_dynamic_reads_needed_and_expands_origin_in_runpath(tmp_path):
    from sysforge.primitives.abi_check import read_elf_dynamic
    exe = write_elf(tmp_path / "bin/app", needed=["libfoo.so.3", "libc.so.6"],
                    runpath="$ORIGIN/../lib:/opt/x")
    dyn = read_elf_dynamic(exe)
    assert dyn.elf_class == "ELF64"
    assert dyn.needed == ("libfoo.so.3", "libc.so.6")
    assert dyn.search_dirs == (f"{tmp_path}/bin/../lib", "/opt/x")


def test_read_elf_dynamic_reads_a_32_bit_file(tmp_path):
    from sysforge.primitives.abi_check import read_elf_dynamic
    dyn = read_elf_dynamic(write_elf(tmp_path / "app32", needed=["libbar.so.1"], elf32=True))
    assert (dyn.elf_class, dyn.needed) == ("ELF32", ("libbar.so.1",))


@pytest.mark.skipif(shutil.which("readelf") is None, reason="needs readelf")
def test_read_elf_dynamic_agrees_with_readelf_on_a_real_binary():
    from sysforge.primitives.abi_check import _dynamic_deps, read_elf_dynamic
    real = Path("/usr/bin/ls")
    if not real.is_file():
        pytest.skip("no /usr/bin/ls")
    needed, dirs = _dynamic_deps(real)
    dyn = read_elf_dynamic(real)
    assert (list(dyn.needed), list(dyn.search_dirs)) == (needed, dirs)


def test_an_executable_whose_needed_lib_is_gone_is_reported(tmp_path):
    """The 2026-12-20 case: cosmic-comp NEEDs libdisplay-info.so.3 after a
    repo bump to .so.4. The library has no symbol versioning, so the symbol
    walk never saw it."""
    from sysforge.primitives.abi_check import find_missing_needed
    exe = write_elf(tmp_path / "usr/bin/compositor", needed=["libgone-sf-test.so.3"])
    found = find_missing_needed([exe], ldconfig_map={})
    assert [f.kind for f in found] == ["missing_needed"]
    assert found[0].message.startswith("compositor: NEEDED lib 'libgone-sf-test.so.3' not found")
    assert found[0].so == str(exe)


def test_a_needed_lib_in_the_ld_cache_runpath_or_own_dir_is_found(tmp_path):
    from sysforge.primitives.abi_check import find_missing_needed
    cached = write_elf(tmp_path / "sys/libcached.so.1", executable=False)
    write_elf(tmp_path / "priv/libpriv.so.1", executable=False)
    write_elf(tmp_path / "app/libsib.so.1", executable=False)
    exe = write_elf(tmp_path / "app/app",
                    needed=["libcached.so.1", "libpriv.so.1", "libsib.so.1"],
                    runpath="$ORIGIN/../priv")
    ld = {("libcached.so.1", "ELF64"): str(cached)}
    assert find_missing_needed([exe], ldconfig_map=ld) == []


def test_a_cached_lib_of_the_other_class_does_not_satisfy(tmp_path):
    from sysforge.primitives.abi_check import find_missing_needed
    exe = write_elf(tmp_path / "app32", needed=["libonly64-sf-test.so.1"], elf32=True)
    ld = {("libonly64-sf-test.so.1", "ELF64"): "/nonexistent/libonly64-sf-test.so.1"}
    assert [f.kind for f in find_missing_needed([exe], ldconfig_map=ld)] == ["missing_needed"]


def test_a_path_form_needed_resolves_against_origin(tmp_path):
    """A NEEDED holding a slash is opened as a path (bundled CPython does it)."""
    from sysforge.primitives.abi_check import find_missing_needed
    write_elf(tmp_path / "lib/libpython-sf.so.1", executable=False)
    ok = write_elf(tmp_path / "bin/py", needed=["$ORIGIN/../lib/libpython-sf.so.1"])
    gone = write_elf(tmp_path / "bin/py2", needed=["$ORIGIN/../lib/libgone-sf.so.1"])
    assert [f.so for f in find_missing_needed([ok, gone], ldconfig_map={})] == [str(gone)]


def test_a_soname_some_installed_package_ships_is_not_reported(tmp_path):
    """A plugin's private library sits where its host's RUNPATH or launcher
    finds it; the scan cannot see that, so an installed file of the same name
    counts as found. The lookup runs once, and only when something is unresolved."""
    from sysforge.primitives.abi_check import find_missing_needed
    calls = []

    def names():
        calls.append(1)
        return {"libhostprivate.so"}

    a = write_elf(tmp_path / "plug/a.so", needed=["libhostprivate.so"])
    b = write_elf(tmp_path / "plug/b.so", needed=["libhostprivate.so", "libgone-sf.so.2"])
    found = find_missing_needed([a, b], ldconfig_map={}, installed_names=names)
    assert [f.message.split(":")[0] for f in found] == ["b.so"]
    assert calls == [1]


def test_is_elf_opens_only_executables_and_shared_object_names(tmp_path):
    from sysforge.primitives.abi_check import is_elf
    assert is_elf(write_elf(tmp_path / "bin/tool"))
    assert is_elf(write_elf(tmp_path / "lib/libx.so.2", executable=False))
    assert not is_elf(write_elf(tmp_path / "data/blob", executable=False))
    (tmp_path / "bin/script").write_text("#!/bin/sh\n")
    (tmp_path / "bin/script").chmod(0o755)
    assert not is_elf(tmp_path / "bin/script")
    (tmp_path / "bin/link").symlink_to(tmp_path / "bin/tool")
    assert not is_elf(tmp_path / "bin/link")


def test_package_elf_files_skips_data_trees(tmp_path):
    from sysforge.primitives.abi_check import package_elf_files
    write_elf(tmp_path / "usr/bin/tool")
    write_elf(tmp_path / "usr/share/app/tool")
    owned = ["usr/bin/tool", "usr/share/app/tool", "usr/bin/missing"]
    assert package_elf_files(owned, tmp_path) == [tmp_path / "usr/bin/tool"]

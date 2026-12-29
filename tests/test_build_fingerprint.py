# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""Tests for primitives/build_fingerprint.py — the opt-in Pass-3 reuse cache.

The whole point of this module is to *never* reuse a stale artifact, so the
tests lean on the failure-safe direction: every input change must change the
fingerprint, and any deviation in the recorded artifact (missing / resized /
re-timestamped) must be a cache miss.
"""


from sysforge.primitives import build_fingerprint as bf


# ---------------------------------------------------------------------------
# compute_fingerprint — input sensitivity + order independence
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# hash_file / hash_obj
# ---------------------------------------------------------------------------

def test_hash_file_none_when_missing(tmp_path):
    assert bf.hash_file(tmp_path / "nope") is None


def test_hash_file_differs_on_content(tmp_path):
    a = tmp_path / "a"
    a.write_bytes(b"one")
    h1 = bf.hash_file(a)
    a.write_bytes(b"two")
    h2 = bf.hash_file(a)
    assert h1 and h2 and h1 != h2


def test_hash_obj_order_independent():
    assert bf.hash_obj({"a": 1, "b": 2}) == bf.hash_obj({"b": 2, "a": 1})


# ---------------------------------------------------------------------------
# source_commit / clang_identity — never raise
# ---------------------------------------------------------------------------

def test_clang_identity_none_for_empty():
    assert bf.clang_identity(None) == "none"
    assert bf.clang_identity("") == "none"


def test_clang_identity_never_raises_for_bogus_path(tmp_path):
    # A path that exists but is not a runnable compiler: stat works, --version
    # fails, and the function still returns a string (path + size/mtime).
    f = tmp_path / "fake-clang"
    f.write_text("not a binary")
    ident = bf.clang_identity(str(f))
    assert str(f) in ident


def test_clang_identity_tolerates_mocked_subprocess(monkeypatch):
    # Full-flow toolchain tests mock subprocess.run globally; a MagicMock
    # stdout must not poison the "|".join (the result must stay a str).
    from unittest.mock import MagicMock
    monkeypatch.setattr(bf.subprocess, "run", lambda *a, **k: MagicMock())
    ident = bf.clang_identity("/usr/bin/clang")
    assert isinstance(ident, str)


# ---------------------------------------------------------------------------
# toolchain_fingerprint / resolve_libllvm (Q9)
# ---------------------------------------------------------------------------

def test_toolchain_fingerprint_default_method_is_clang_identity():
    # The "fingerprint" method (default) is exactly clang_identity — fast, no
    # hashing.
    assert bf.toolchain_fingerprint("fingerprint", "/usr/bin/clang") == \
        bf.clang_identity("/usr/bin/clang")


def test_toolchain_fingerprint_unknown_method_falls_back_to_clang_identity():
    assert bf.toolchain_fingerprint("bogus", "/usr/bin/clang") == \
        bf.clang_identity("/usr/bin/clang")


def test_toolchain_fingerprint_content_hash_hashes_libllvm(tmp_path, monkeypatch):
    # content_hash mode hashes the resolved libLLVM.so (the codegen carrier),
    # not the driver binary. Different libLLVM bytes → different fingerprint,
    # even with an identical clang driver / version line.
    so = tmp_path / "libLLVM.so.18.1"
    so.write_bytes(b"llvm-bytes-A")
    monkeypatch.setattr(bf, "resolve_libllvm", lambda cc: so)
    monkeypatch.setattr(bf, "compiler_version_line", lambda cc: "clang 18")
    fp_a = bf.toolchain_fingerprint("content_hash", "/usr/bin/clang")

    so.write_bytes(b"llvm-bytes-B-rebuilt-pgo")
    fp_b = bf.toolchain_fingerprint("content_hash", "/usr/bin/clang")
    assert fp_a != fp_b
    assert "content_hash" in fp_a


def test_toolchain_fingerprint_content_hash_falls_back_when_no_libllvm(monkeypatch):
    # A gcc variant (or any host where libLLVM can't be resolved) must not
    # crash — it degrades to clang_identity.
    monkeypatch.setattr(bf, "resolve_libllvm", lambda cc: None)
    fp = bf.toolchain_fingerprint("content_hash", "/usr/bin/gcc")
    assert fp == bf.clang_identity("/usr/bin/gcc")


def test_resolve_libllvm_finds_sibling_lib(tmp_path):
    (tmp_path / "bin").mkdir()
    (tmp_path / "lib").mkdir()
    cc = tmp_path / "bin" / "clang"
    cc.write_text("#!/bin/sh\n")
    so = tmp_path / "lib" / "libLLVM.so.18.1"
    so.write_bytes(b"x")
    assert bf.resolve_libllvm(str(cc)) == so


def test_resolve_libllvm_none_when_absent(tmp_path):
    cc = tmp_path / "bin" / "clang"
    cc.parent.mkdir()
    cc.write_text("#!/bin/sh\n")
    assert bf.resolve_libllvm(str(cc)) is None
    assert bf.resolve_libllvm(None) is None


# ---------------------------------------------------------------------------
# cache_key / load_cache / save_cache
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# record_build / cache_hit — the safety-critical pair
# ---------------------------------------------------------------------------

# 4.0.1-F3: a miss says why

_INPUTS = {
    "pkgbuild_sha": "aaa", "profdata_sha": "ppp",
    "makedep_versions": {"libffi": "3.8.1-1", "xz": "5.8.4-1", "cmake": "4.0-1"},
    "staged_dep_fps": {"llvm": "f1"},
}


# ---------------------------------------------------------------------------
# static_identity (3.4.0-B3): a compiler identity that never executes it
# ---------------------------------------------------------------------------

def _bin(root, rel, data: bytes, mtime_ns: int):
    import os
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    os.utime(p, ns=(mtime_ns, mtime_ns))
    return p


def test_static_identity_matches_for_the_same_package_file(tmp_path):
    """Same bytes and archive mtime under two roots -> same identity (llvm path)."""
    for root in ("host", "copy"):
        _bin(tmp_path / root, "usr/bin/clang", b"C" * 10, 1_000)
        _bin(tmp_path / root, "usr/lib/libLLVM.so.21", b"L" * 99, 2_000)
    a = bf.static_identity(tmp_path / "host/usr/bin/clang")
    b = bf.static_identity(tmp_path / "copy/usr/bin/clang")
    assert a == b and "libllvm=99:2000" in a


def test_static_identity_differs_for_a_different_build(tmp_path):
    _bin(tmp_path / "host", "usr/bin/clang", b"C" * 10, 1_000)
    _bin(tmp_path / "copy", "usr/bin/clang", b"C" * 11, 1_000)
    assert bf.static_identity(tmp_path / "host/usr/bin/clang") != \
        bf.static_identity(tmp_path / "copy/usr/bin/clang")


def test_static_identity_gcc_has_no_libllvm_part(tmp_path):
    p = _bin(tmp_path, "usr/bin/gcc", b"G" * 5, 7)
    assert bf.static_identity(p) == "size=5|mtime=7"


def test_static_identity_absent_binary_is_none(tmp_path):
    assert bf.static_identity(tmp_path / "usr/bin/clang") == "none"


def test_static_identity_never_executes(tmp_path, monkeypatch):
    def _boom(*_a, **_k):
        raise AssertionError("static_identity executed the compiler")
    monkeypatch.setattr(bf.run, "probe", _boom)
    bf.static_identity(_bin(tmp_path, "usr/bin/clang", b"C", 1))


# ---------------------------------------------------------------------------
# refresh_artifacts: a step that rewrites recorded packages in place (4.0.1-B12)
# ---------------------------------------------------------------------------

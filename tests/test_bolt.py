# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""Tests for primitives/bolt.py — BOLT post-link optimization orchestration."""
import subprocess
from pathlib import Path

import pytest

from sysforge.primitives import bolt


# ---------------------------------------------------------------------------
# Store + flags + build-mode
# ---------------------------------------------------------------------------

def test_store_is_bolt_method_subdir(monkeypatch):
    # FHS default root: opt out of conftest's store isolation (path only, no I/O).
    monkeypatch.delenv("SYSFORGE_PROFILE_STORE", raising=False)
    store = bolt.resolve_store({})
    assert store.name == "bolt"
    assert store.parent.name == "sysforge"


def test_store_honours_profile_store_override(tmp_path):
    assert bolt.resolve_store({"profile_store": str(tmp_path)}) == tmp_path / "bolt"


def test_emit_relocs_ldflag():
    assert bolt.emit_relocs_ldflag() == "-Wl,--emit-relocs"


def test_build_mode_is_optimized_and_conflict():
    from sysforge.primitives.profile import (
        is_optimized_build_mode,
        rename_mode_for_build_mode,
    )

    assert bolt.BUILD_MODE == "bolt_llvm"
    assert is_optimized_build_mode(bolt.BUILD_MODE)
    # BOLT of the toolchain is a mutually-exclusive drop-in (like the other
    # non-kernel optimizations), not a coexist install.
    assert rename_mode_for_build_mode(bolt.BUILD_MODE) == "conflict"


# ---------------------------------------------------------------------------
# Command builders
# ---------------------------------------------------------------------------

def test_write_default_workload(tmp_path):
    src = bolt.write_default_workload(tmp_path)
    assert src.is_file() and src.suffix == ".cpp"
    text = src.read_text()
    assert "#include" in text and "int main()" in text


# ---------------------------------------------------------------------------
# 3.5.0-F3: BOLT inside the llvm build
# ---------------------------------------------------------------------------

def _tree(root: Path) -> Path:
    build = root / "llvm" / "src" / "llvm-project-23.1.3.src" / "build"
    (build / "lib").mkdir(parents=True)
    (build / "build.ninja").write_text("")
    return build


def test_build_tree_for_finds_the_tree_under_builddir(tmp_path, monkeypatch):
    from sysforge.primitives import pacman
    build = _tree(tmp_path / "builds")
    monkeypatch.setattr(pacman, "get_builddir", lambda: tmp_path / "builds")
    assert bolt.build_tree_for(tmp_path / "src/llvm/PKGBUILD") == build


def test_build_tree_for_without_builddir_uses_the_pkgbuild_dir(tmp_path, monkeypatch):
    from sysforge.primitives import pacman
    build = _tree(tmp_path / "src")
    monkeypatch.setattr(pacman, "get_builddir", lambda: None)
    assert bolt.build_tree_for(tmp_path / "src/llvm/PKGBUILD") == build


def test_build_tree_for_missing_tree_is_none(tmp_path, monkeypatch):
    from sysforge.primitives import pacman
    monkeypatch.setattr(pacman, "get_builddir", lambda: tmp_path)
    assert bolt.build_tree_for(tmp_path / "src/llvm/PKGBUILD") is None


def test_bolt_targets_are_the_shared_libraries_not_the_driver(tmp_path):
    lib = tmp_path / "lib"
    lib.mkdir()
    for real in ("libclang-cpp.so.23.1", "libLLVM.so.23.1"):
        (lib / real).write_bytes(b"\x7fELF")
    (lib / "libclang-cpp.so").symlink_to("libclang-cpp.so.23.1")
    (lib / "libLLVM.so").symlink_to("libLLVM.so.23.1")
    assert bolt.bolt_targets(tmp_path, libllvm=False) == [lib / "libclang-cpp.so.23.1"]
    assert bolt.bolt_targets(tmp_path, libllvm=True) == [
        lib / "libclang-cpp.so.23.1", lib / "libLLVM.so.23.1"]


def _probe(monkeypatch, stdout, rc=0):
    calls = []
    monkeypatch.setattr(bolt.run, "probe", lambda argv, **kw: calls.append(argv)
                        or subprocess.CompletedProcess(argv, rc, stdout, ""))
    return calls


def test_has_relocations_reads_the_rela_text_section(monkeypatch):
    _probe(monkeypatch, "  [12] .rela.text RELA 0000 ...\n")
    assert bolt.has_relocations(Path("/x/libclang-cpp.so.23.1"))
    _probe(monkeypatch, "  [12] .rela.dyn RELA 0000 ...\n")
    assert not bolt.has_relocations(Path("/x/libclang-cpp.so.23.1"))


def test_runtime_with_got_calls_is_not_linkable(monkeypatch):
    """A runtime built by GCC with -fno-plt carries GOTPCRELX calls that BOLT's
    JITLink rejects for every input (the packaged llvm-bolt 23.1.3-3 does)."""
    _probe(monkeypatch, "0000 000b0000002a R_X86_64_GOTPCRELX 0 memset - 4\n")
    assert not bolt.runtime_linkable(Path("/x/libbolt_rt_instr.a"))
    _probe(monkeypatch, "0000 000b00000004 R_X86_64_PLT32 0 memset - 4\n")
    assert bolt.runtime_linkable(Path("/x/libbolt_rt_instr.a"))


_NINJA_COMMANDS = "\n".join([
    "/usr/bin/sccache /usr/bin/clang++ -DFOO -I/b/include -O2 -MD -MT tools/x.o"
    " -MF tools/x.o.d -o tools/clang/lib/Sema/Sema.cpp.o -c /s/clang/lib/Sema/Sema.cpp",
    "/usr/bin/clang++ -O2 -MD -MT a.o -MF a.o.d -o lib/Support/APInt.cpp.o"
    " -c /s/llvm/lib/Support/APInt.cpp",
    "/usr/bin/clang++ -O2 -o tools/clang/lib/AST/Decl.cpp.o -c /s/clang/lib/AST/Decl.cpp",
    ": && /usr/bin/clang++ -shared -o lib/libclang-cpp.so.23.1 @rsp && :",
]) + "\n"


def test_training_commands_rewrite_the_compiler_and_outputs(tmp_path, monkeypatch):
    _probe(monkeypatch, _NINJA_COMMANDS)
    cmds = bolt.training_commands(Path("/b"), Path("/b/bin/clang++"), tmp_path,
                                  target="lib/libclang-cpp.so.23.1", limit=10)
    # compile lines only, launcher dropped, front-end (clang/lib) sources first
    assert [c[0] for c in cmds] == ["/b/bin/clang++"] * 3
    assert cmds[0][-1].endswith("Sema.cpp") and cmds[1][-1].endswith("Decl.cpp")
    for c in cmds:
        assert "-MD" not in c and "-MF" not in c and "-MT" not in c
        assert Path(c[c.index("-o") + 1]).parent == tmp_path


def test_training_commands_drop_the_precompiled_header(tmp_path, monkeypatch):
    """4.0.1-B3: the PCH was made by Pass 4a's staged clang and names builtin
    headers under the staging, which is gone by a later BOLT run, so every
    compile loading it failed. The header it was made from stays included."""
    pch = "/b/lib/Support/CMakeFiles/LLVMSupport.dir/cmake_pch.hxx"
    _probe(monkeypatch,
           "/usr/bin/clang++ -O2 -Xclang -include-pch -Xclang " + pch + ".pch "
           "-Xclang -include -Xclang " + pch + " -c -o lib/a.o /s/llvm/lib/Support/A.cpp\n"
           "/usr/bin/clang++ -include-pch /b/x.pch -c -o lib/b.o /s/llvm/lib/Support/B.cpp\n"
           "/usr/bin/clang++ -include-pch=/b/y.pch -c -o lib/c.o /s/llvm/lib/Support/C.cpp\n")
    cmds = bolt.training_commands(Path("/b"), Path("/b/bin/clang++"), tmp_path,
                                  target="t", limit=10)
    assert len(cmds) == 3
    for c in cmds:
        assert not any("include-pch" in a or a.endswith(".pch") for a in c), c
    assert ["-Xclang", "-include", "-Xclang", pch] == cmds[0][2:6]
    assert cmds[0][1] == "-O2"


def test_training_commands_respect_the_limit(tmp_path, monkeypatch):
    _probe(monkeypatch, _NINJA_COMMANDS)
    assert len(bolt.training_commands(Path("/b"), Path("/b/bin/clang++"), tmp_path,
                                      target="t", limit=2)) == 2


def test_optimize_cmd_uses_the_llvm23_flag_spellings(tmp_path):
    argv = bolt.optimize_cmd(tmp_path / "llvm-bolt", tmp_path / "lib.so",
                             tmp_path / "lib.fdata", tmp_path / "out.so")
    assert "-reorder-functions=cdsort" in argv and "-icf=all" in argv
    assert not any("hfsort" in a for a in argv) and "-icf=1" not in argv


def test_instrument_cmd_appends_pid_and_names_the_runtime(tmp_path):
    argv = bolt.instrument_cmd(tmp_path / "llvm-bolt", tmp_path / "lib.so", tmp_path / "o.so",
                               tmp_path / "lib.fdata", tmp_path / "rt.a")
    assert "-instrument" in argv and "--instrumentation-file-append-pid" in argv
    assert f"--runtime-instrumentation-lib={tmp_path / 'rt.a'}" in argv


def test_replace_keep_mtime_keeps_ninja_from_relinking(tmp_path):
    import os
    dest, new = tmp_path / "libclang-cpp.so.23.1", tmp_path / "bolted"
    dest.write_bytes(b"old")
    os.utime(dest, (1_000_000, 1_000_000))
    new.write_bytes(b"bolted")
    bolt.replace_keep_mtime(new, dest)
    assert dest.read_bytes() == b"bolted"
    assert dest.stat().st_mtime == 1_000_000



def test_build_tree_for_prefers_the_root_the_build_used(tmp_path, monkeypatch):
    """3.5.0-B22: a profile BUILDDIR differs from the system makepkg.conf's;
    the root the build actually used wins."""
    from sysforge.primitives import pacman
    build = _tree(tmp_path / "builds")
    monkeypatch.setattr(pacman, "get_builddir", lambda: tmp_path / "tmp-makepkg")
    assert bolt.build_tree_for(
        tmp_path / "src/llvm/PKGBUILD", build_root=tmp_path / "builds/llvm") == build


def test_build_tree_for_falls_back_when_the_used_root_has_no_tree(tmp_path, monkeypatch):
    from sysforge.primitives import pacman
    build = _tree(tmp_path / "builds")
    monkeypatch.setattr(pacman, "get_builddir", lambda: tmp_path / "builds")
    assert bolt.build_tree_for(
        tmp_path / "src/llvm/PKGBUILD", build_root=tmp_path / "elsewhere/llvm") == build


def test_is_bolted_reads_the_bolt_info_note(monkeypatch):
    """3.5.0-F7: llvm-bolt marks its output with .note.bolt_info."""
    _probe(monkeypatch, "  [34] .note.bolt_info NOTE 0000 ...\n")
    assert bolt.is_bolted(Path("/x/libclang-cpp.so.23.1"))
    _probe(monkeypatch, "  [12] .rela.text RELA 0000 ...\n")
    assert not bolt.is_bolted(Path("/x/libclang-cpp.so.23.1"))


# ---------------------------------------------------------------------------
# A failed step names its cause (4.0.1-B1)
# ---------------------------------------------------------------------------

# merge-fdata's stderr from the 2026-12-04 run: a warning per truncated
# profile, then the error that stopped it.
_MERGE_FDATA_QUOTA = (
    "WARNING: /w/prof/libclang-cpp.so.23.1.fdata.976326.fdata: ignoring "
    "malformed entry with 5 fields (expected 8)\n" * 30
    + "Profile from 400 files merged.\n"
    "LLVM ERROR: IO failure on output stream: Disk quota exceeded\n"
)


def test_failure_detail_quotes_the_error_line_past_the_warnings():
    assert bolt.failure_detail(_MERGE_FDATA_QUOTA) == (
        "LLVM ERROR: IO failure on output stream: Disk quota exceeded")


def test_failure_detail_without_an_error_keeps_whole_lines():
    out = "".join(f"step {i} of a long log line that goes on\n" for i in range(40))
    detail = bolt.failure_detail(out)
    assert detail.startswith("step ")  # never starts mid-word
    assert detail.endswith("step 39 of a long log line that goes on")
    assert len(detail) <= 400


def test_failure_detail_of_nothing_is_empty():
    assert bolt.failure_detail("\n  \n") == ""


def test_run_step_reports_the_error_line(monkeypatch):
    monkeypatch.setattr(bolt.run, "probe", lambda argv, **kw:
                        subprocess.CompletedProcess(argv, 1, "", _MERGE_FDATA_QUOTA))
    try:
        bolt.run_step(["merge-fdata"], what="merge 400 profile(s)")
    except bolt.BoltError as e:
        assert str(e) == ("merge 400 profile(s) failed (exit 1): LLVM ERROR: IO "
                          "failure on output stream: Disk quota exceeded")
    else:
        raise AssertionError("run_step did not raise")


def test_tree_compiler_reads_the_cmake_cache(tmp_path):
    (tmp_path / "CMakeCache.txt").write_text(
        "CMAKE_C_COMPILER:FILEPATH=/s/clang\nCMAKE_CXX_COMPILER:FILEPATH=/s/clang++\n")
    assert bolt.tree_compiler(tmp_path) == Path("/s/clang++")


def test_tree_compiler_without_a_cache_is_none(tmp_path):
    assert bolt.tree_compiler(tmp_path) is None
    (tmp_path / "CMakeCache.txt").write_text("CMAKE_CXX_COMPILER:FILEPATH=\n")
    assert bolt.tree_compiler(tmp_path) is None


def _ninja(monkeypatch, rc, out="", err=""):
    calls = []

    def probe(argv, **kw):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, rc, out, err)
    monkeypatch.setattr(bolt.run, "probe", probe)
    return calls


def test_tree_rebuild_reason_none_when_ninja_has_no_work(monkeypatch):
    calls = _ninja(monkeypatch, 0, out="ninja: Entering directory `b'\nninja: no work to do.\n")
    assert bolt.tree_rebuild_reason(Path("/b")) is None
    assert calls == [["ninja", "-C", "/b", "-n", "-d", "explain"]]


def test_tree_rebuild_reason_counts_steps_and_names_the_newer_input(monkeypatch):
    """4.0.1-B9: the install rewrote the headers of the clang that built it."""
    _ninja(monkeypatch, 0,
           out="[1/3] Building CXX object a.o\n[2/3] Building CXX object b.o\n"
               "[3/3] Linking CXX shared library lib/libclang-cpp.so.23.1\n",
           err="ninja explain: output a.o older than most recent input "
               "/usr/lib/clang/23/include/stddef.h (1 vs 2)\n")
    assert bolt.tree_rebuild_reason(Path("/b")) == (
        "3 build step(s) are out of date; /usr/lib/clang/23/include/stddef.h "
        "changed after it was built")


def test_tree_rebuild_reason_names_a_missing_input(monkeypatch):
    """4.0.1-B5's shape: the stage-2 headers are gone."""
    _ninja(monkeypatch, 0, out="[1/1] Building CXX object a.o\n",
           err="ninja explain: /var/tmp/sysforge-llvm-stage2/usr/lib/clang/23/include/"
               "stddef.h is dirty\n")
    assert "sysforge-llvm-stage2" in bolt.tree_rebuild_reason(Path("/b"))


# What `ninja -n -d explain` printed for a freshly built, BOLTed LLVM tree.
_ALWAYS_RUN_ERR = (
    "ninja explain: output runtimes/builtins-stamps/builtins-build doesn't exist\n"
    "ninja explain: runtimes/builtins-stamps/builtins-build is dirty\n"
    "ninja explain: output tools/lldb/source/API/CMakeFiles/"
    "liblldb-header-staging.util doesn't exist\n"
    "ninja explain: output tools/bolt/bolt_rt-stamps/bolt_rt-build doesn't exist\n"
    "ninja explain: output tools/lldb/CMakeFiles/lldb-python doesn't exist\n"
    "ninja explain: runtimes/runtimes-stamps/runtimes-configure is dirty\n")


def test_tree_rebuild_reason_ignores_the_always_run_steps(monkeypatch):
    """4.0.1-B9: an LLVM tree never reaches "no work to do"; its stamps don't count."""
    _ninja(monkeypatch, 0,
           out="[0/15] Performing build step for 'builtins'\n"
               "[15/15] Completed 'runtimes'\n",
           err=_ALWAYS_RUN_ERR)
    assert bolt.tree_rebuild_reason(Path("/b")) is None


@pytest.mark.parametrize("reason", [
    "ninja explain: command line changed for lib/X/a.o\n",
    "ninja explain: output lib/X/a.o doesn't exist\n",
    "ninja explain: output lib/libclang-cpp.so.23.1 doesn't exist\n",
])
def test_tree_rebuild_reason_refuses_a_real_recompile_among_always_run_steps(
        monkeypatch, reason):
    _ninja(monkeypatch, 0, out="[1/2] Building CXX object a.o\n[2/2] x\n",
           err=_ALWAYS_RUN_ERR + reason)
    assert bolt.tree_rebuild_reason(Path("/b")) == "2 build step(s) are out of date"


def test_tree_rebuild_reason_reports_a_failing_ninja_and_skips_a_missing_one(monkeypatch):
    _ninja(monkeypatch, 1, err="ninja: error: loading 'build.ninja': No such file\n")
    assert "ninja: error: loading 'build.ninja'" in bolt.tree_rebuild_reason(Path("/b"))
    _ninja(monkeypatch, bolt.run.MISSING_BINARY_RC, err="ninja: command not found")
    assert bolt.tree_rebuild_reason(Path("/b")) is None

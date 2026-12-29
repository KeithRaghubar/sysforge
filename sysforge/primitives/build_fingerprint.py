# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""
build_fingerprint.py — stable identities for files, settings and compilers.

What two runs compare to tell whether something changed: a file's contents, a
settings table, the installed compiler. Used for toolchain drift (`update`), the
bench's staleness check and the build sandbox's recorded compiler.

Everything degrades instead of raising: an unreadable input yields ``None`` or
a shorter identity, which compares unequal and never collides with a real one.

Public API:
    hash_file(path) / hash_obj(obj)            -> str | None / str
    compiler_version_line(cc)                  -> str
    clang_identity(cc)                         -> str
    static_identity(cc_path)                   -> str   (never executes the compiler)
    toolchain_fingerprint(method, cc)          -> str
"""
import hashlib
import json
import subprocess
from pathlib import Path
from sysforge.primitives import run

# Chunk size for streaming file hashes (libLLVM.so is over 100 MiB).
_HASH_CHUNK = 1024 * 1024


def hash_file(path) -> str | None:
    """sha256 hex digest of a file's contents, or ``None`` if unreadable.

    Streamed so a large ``libLLVM.so`` doesn't load into memory.
    """
    try:
        h = hashlib.sha256()
        with Path(path).open("rb") as f:
            for chunk in iter(lambda: f.read(_HASH_CHUNK), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def hash_obj(obj) -> str:
    """sha256 hex digest of a canonical JSON serialization of ``obj``.

    ``sort_keys`` makes dict ordering irrelevant; ``default=str`` tolerates
    non-JSON scalars (e.g. ``datetime`` from a parsed TOML config).
    """
    payload = json.dumps(obj, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def compiler_version_line(cc) -> str:
    """First line of ``<cc> --version``, or ``""`` if unobtainable.

    Never raises — a missing binary, a timeout, or a mocked ``subprocess.run``
    (which may return a non-str stdout under test) all degrade to ``""``.
    """
    if not cc:
        return ""
    try:
        proc = run.probe([str(cc), "--version"], timeout=10)
        out = proc.stdout if isinstance(proc.stdout, str) else ""
        return out.splitlines()[0].strip() if out else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def clang_identity(cc) -> str:
    """Stable identity string for the compiler at path ``cc``.

    Combines the path, the binary's size + nanosecond mtime, and the first line
    of ``--version``. The size/mtime catches a same-version reinstall or rebuild
    of the compiler between runs; the version line catches a version bump. Never
    raises — degrades to whatever fields are obtainable.
    """
    if not cc:
        return "none"
    parts = [str(cc)]
    try:
        st = Path(cc).stat()
        parts.append(f"size={st.st_size}")
        parts.append(f"mtime={st.st_mtime_ns}")
    except OSError:
        pass
    first = compiler_version_line(cc)
    if first:
        parts.append(first)
    return "|".join(parts)


def resolve_libllvm(cc):
    """Resolve the ``libLLVM.so*`` shared object shipped alongside ``cc``.

    The clang driver at ``<prefix>/bin/clang`` links ``<prefix>/lib/libLLVM.so``
    dynamically, so libLLVM is the real codegen carrier — a rebuild changes
    its bytes even when the driver's bytes (and version line) are unchanged.
    Returns the resolved ``Path`` or ``None`` when no libLLVM is found (e.g. a
    gcc compiler, or a static/unusual layout). Never raises.
    """
    if not cc:
        return None
    try:
        prefix = Path(cc).resolve().parent.parent
    except (OSError, RuntimeError):
        return None
    for libdir in (prefix / "lib", prefix / "lib64"):
        try:
            matches = sorted(libdir.glob("libLLVM.so*"))
        except OSError:
            continue
        if matches:
            return matches[0]
    return None


def static_identity(cc_path) -> str:
    """Identity of the compiler at *cc_path* that never executes it.

    For a compiler inside a chroot copy, which cannot be run on the host (it
    would load the host's libraries). Size + nanosecond mtime of the driver, and
    of the ``libLLVM.so*`` beside it when there is one — pacman restores mtimes
    from the package archive, so the same package file installed on the host and
    in the container yields the same string (3.4.0-B3). Never raises.
    """
    try:
        st = Path(cc_path).stat()
    except OSError:
        return "none"
    parts = [f"size={st.st_size}", f"mtime={st.st_mtime_ns}"]
    so = resolve_libllvm(cc_path)
    if so is not None:
        try:
            lst = Path(so).stat()
            parts.append(f"libllvm={lst.st_size}:{lst.st_mtime_ns}")
        except OSError:
            pass
    return "|".join(parts)


def toolchain_fingerprint(method, cc) -> str:
    """Opaque identity string for the active toolchain, selected by ``method``.

    ``method`` mirrors ``[toolchain] drift_detect``:

    - ``"content_hash"`` — sha256 of the resolved ``libLLVM.so`` mixed with the
      compiler ``--version`` line. Precise: catches a same-version libLLVM
      rebuild the stat-based method would miss, at the cost of hashing a large
      shared object. Falls back to ``clang_identity`` when no libLLVM resolves
      (e.g. a gcc variant) so it never crashes.
    - ``"fingerprint"`` (default) and any unrecognised value — ``clang_identity``
      (path + size + mtime + version line). Fast, no hashing.

    The value is opaque and compared only for equality, so a ``drift_detect``
    flip self-heals: stamped strings simply stop matching the new method's
    output, and the next rebuild re-stamps.
    """
    if method == "content_hash":
        so = resolve_libllvm(cc)
        if so is not None:
            digest = hash_file(so)
            if digest is not None:
                return f"content_hash|{digest}|{compiler_version_line(cc)}"
        return clang_identity(cc)
    return clang_identity(cc)

# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""
build_fingerprint.py — input-fingerprint reuse for the PGO toolchain (Pass 4).

The PGO toolchain build (``sysforge run toolchain``) is the only multi-package,
multi-hour build in the suite. When a *late* Pass-4 package fails, rerunning
rebuilds the already-successful, byte-for-byte-identical earlier Pass-4 packages
(notably ``llvm``/``llvm-libs``, the heaviest target). This module lets the
stage *skip* a package whose **inputs are unchanged** — keyed not by an
impossible-to-predict output hash, but by a fingerprint of everything that feeds
the build: the PKGBUILD recipe, the source commit, the PGO profdata content, the
compiler identity, the injected/profile flags, and the installed build-dep
versions. Pass-4 sub-passes are chained Merkle-style (a consumer folds in its
staged deps' fingerprints) so no stale libLLVM can ride through a cache hit.

Correctness posture — this is the module that guards against silent
mis-optimisation, so every operation **fails safe**: a missing artifact, an
unreadable file, a changed on-disk artifact, a schema bump, or any I/O error
yields a cache *miss* (rebuild), never a false hit. Reuse is opt-in at the call
site; this module only ever *answers* "is the recorded artifact still valid for
these exact inputs?".

The cache is a small JSON file (typically ``<pgo_store>/build_cache.json``) so
it auto-invalidates when a fresh 4-pass build purges ``pgo_store`` and
auto-persists across a profdata-reuse resume.

Public API:
    compute_fingerprint(components)            -> str
    cache_key(pass_id, pkgbase)                -> str
    load_cache(path) / save_cache(path, cache)
    cache_hit(cache, key, fp, search_dirs, pkgname)    -> Path | None
    record_build(cache, key, fp, search_dirs, pkgname, inputs) -> Path | None
    miss_reason(cache, key, fp, inputs)        -> str
    remember_inputs(cache, key, inputs)        -> bool
    hash_file(path) / hash_obj(obj)            -> str | None / str
    source_commit(pkgbuild_dir)                -> str | None
    clang_identity(cc)                         -> str
    static_identity(cc_path)                   -> str   (never executes the compiler)
"""
import hashlib
import json
import subprocess
from pathlib import Path
from sysforge.primitives import atomic_write, render, run

# Fingerprint schema version. Bump whenever the set of inputs folded into a
# fingerprint changes, so every previously cached entry is invalidated (a stale
# entry computed under the old input set would otherwise risk a false hit).
# v2: the toolchain Pass-4 compiler dimension was narrowed from clang_identity
# (path+size+mtime+version) to the bare --version line so reuse survives the
# staged→installed clang swap (2.1.0-B14).
# v3: makedep_versions now excludes the toolchain build-set members (llvm,
# llvm-libs, clang, …) — those are staged, not consumed from /usr, so their
# installed version is no longer a fingerprint input (2.5.1-B2).
# v4: the llvm PKGBUILD gains the libLLVM std:: export parity block (3.5.0-F4).
# The fingerprint hashes the upstream PKGBUILD, which never shows it, so without
# the bump --reuse-built would reuse a libLLVM built without the thunks.
# v5: the pgo PKGBUILD's PGO moved from compiler_flags_extra to the llvm_pgo
# cmake option (4.0.0-B12), so a CFLAGS-era entry must not match.
_SCHEMA = 5

# Chunk size for streaming file hashes (profdata can be hundreds of MiB).
_HASH_CHUNK = 1024 * 1024


def hash_file(path) -> str | None:
    """sha256 hex digest of a file's contents, or ``None`` if unreadable.

    Streamed so a large ``clang.profdata`` doesn't load into memory. A ``None``
    return propagates into the fingerprint as a distinct value, so a vanished
    input never silently collides with a present one.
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


def source_commit(pkgbuild_dir) -> str | None:
    """Resolved git HEAD of the PKGBUILD's source tree, or ``None``.

    ``None`` when the directory is not a git checkout (a hand-maintained local
    PKGBUILD) — in that case the PKGBUILD content hash is the source-of-truth
    and the commit dimension simply stays constant.
    """
    try:
        proc = run.probe(["git", "-C", str(pkgbuild_dir), "rev-parse", "HEAD"], timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.strip() or None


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
    dynamically, so libLLVM is the real codegen carrier — a PGO rebuild changes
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
      compiler ``--version`` line. Precise: catches a same-version libLLVM PGO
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


def compute_fingerprint(components: dict) -> str:
    """Fingerprint a build from its input ``components`` dict.

    ``components`` is built by the caller and is expected to carry (keys are
    advisory — any extra key participates, any missing key is just absent):

      pass_id              — sub-pass identity ("build-pgo"/"build-nonpgo"/
                             "build-lib32") so the same
                             pkgbase built differently across passes never
                             collides.
      pkgbase              — package identity.
      pkgbuild_sha         — hash_file() of the upstream PKGBUILD.
      source_commit        — source_commit() of the PKGBUILD dir.
      cc_identity          — clang_identity() of the build compiler.
      compiler_flags_extra / linker_flags_extra / cmake_llvm_dir / llvm_pgo /
      extra_flags          — the per-pass injected flags and cmake options.
      config_digest        — hash_obj() of the flag-relevant config subset.
      profdata_sha         — hash_file() of clang.profdata (Pass 4 only).
      makedep_versions     — {dep: installed_version} of the *external* build
                             deps (toolchain build-set members are excluded —
                             they are staged, not consumed from /usr; see
                             toolchain._dep_versions_from_globals).
      staged_dep_fps       — sorted fingerprints of staged sibling builds
                             (Merkle chain: 4b/4c fold in 4a's fingerprints).

    The ``_schema`` constant is mixed in so an input-set change invalidates all
    prior cache entries.
    """
    return hash_obj({"_schema": _SCHEMA, **components})


def cache_key(pass_id: str, pkgbase: str) -> str:
    """Stable cache key for a (sub-pass, pkgbase) pair.

    A NUL separator can't appear in a pass id or pkgbase, so the join is
    unambiguous.
    """
    return f"{pass_id}\x00{pkgbase}"


def load_cache(path) -> dict:
    """Load the JSON build cache, or ``{}`` on any error (fail safe)."""
    try:
        with Path(path).open(encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_cache(path, cache) -> None:
    """Atomically write the build cache (write temp + rename)."""
    atomic_write.write_state(Path(path), json.dumps(cache, indent=2, sort_keys=True))


def _newest_artifact(search_dirs, pkgname) -> Path | None:
    """Newest ``{pkgname}-<ver>-*.pkg.tar*`` across ``search_dirs``, else None.

    Version-anchored glob (``-[0-9]``) — mirrors ``profdata.extract_built_to_staging`` /
    ``pacman.cached_pkg_files_for`` so a shorter pkgname (``llvm``) never
    swallows a longer sibling (``llvm-libs``). Signatures excluded.
    """
    for d in search_dirs:
        d = Path(d)
        if not d.is_dir():
            continue
        cands = [
            p for p in d.glob(f"{pkgname}-[0-9]*-*.pkg.tar*")
            if not p.name.endswith(".sig")
        ]
        if cands:
            return max(cands, key=lambda p: p.stat().st_mtime)
    return None


def _plain(inputs) -> dict | None:
    """``inputs`` as the JSON cache gives them back, so the two sides compare."""
    return None if inputs is None else json.loads(json.dumps(inputs, default=str))


def record_build(cache, key, fingerprint, search_dirs, pkgnames,
                 inputs: dict | None = None) -> list[Path]:
    """Record the just-built artifacts for one PKGBUILD under ``key``.

    ``pkgnames`` are all the package names a single makepkg invocation produced
    (split packages share a build, e.g. ``["llvm", "llvm-libs"]``). Each
    artifact's path, nanosecond mtime, and size are stored so a later
    ``cache_hit`` can prove every member is present and unchanged — skipping a
    build only when *all* outputs are still on disk. Returns the recorded
    artifact paths (empty if none were found, in which case nothing is cached).

    ``inputs`` is the readable form of what went into ``fingerprint``, kept only
    so :func:`miss_reason` can name what changed (4.0.1-F3). It takes no part in
    a hit, so adding it needed no ``_SCHEMA`` bump (which costs a full rebuild).
    """
    entries: list[dict] = []
    arts: list[Path] = []
    for pkgname in pkgnames:
        art = _newest_artifact(search_dirs, pkgname)
        if art is None:
            continue
        try:
            st = art.stat()
        except OSError:
            continue
        entries.append({
            "pkgname": pkgname,
            "artifact": str(art),
            "mtime": st.st_mtime_ns,
            "size": st.st_size,
        })
        arts.append(art)
    if not entries:
        return []
    cache[key] = {"fingerprint": fingerprint, "artifacts": entries}
    remember_inputs(cache, key, inputs)
    return arts


def remember_inputs(cache, key, inputs: dict | None) -> bool:
    """Store ``inputs`` on an entry that has none; True when it changed.

    Also called on a hit: the fingerprints match, so the inputs are the ones the
    entry was built from, and an entry from before 4.0.1-F3 gains its reasons.
    """
    entry = cache.get(key)
    if inputs is None or not isinstance(entry, dict) or "inputs" in entry:
        return False
    entry["inputs"] = _plain(inputs)
    return True


def refresh_artifacts(cache, key) -> bool:
    """Re-stat the artifacts recorded under ``key``, keeping its fingerprint.

    For a step that rewrites a build's packages in place after it was recorded,
    the same inputs having produced them: BOLT repackaging the Pass-4a build
    (4.0.1-B12). Without it the new size and mtime fail ``cache_hit`` and the
    next run rebuilds what it could reuse. False, changing nothing, when there
    is no entry or a recorded artifact is gone; the entry then misses as before.
    """
    entry = cache.get(key)
    arts = entry.get("artifacts") if isinstance(entry, dict) else None
    if not isinstance(arts, list) or not arts:
        return False
    fresh: list[dict] = []
    for a in arts:
        if not isinstance(a, dict) or not a.get("artifact"):
            return False
        try:
            st = Path(a["artifact"]).stat()
        except OSError:
            return False
        fresh.append({**a, "mtime": st.st_mtime_ns, "size": st.st_size})
    entry["artifacts"] = fresh
    return True


def cache_hit(cache, key, fingerprint) -> list[Path] | None:
    """Return the cached artifacts iff still valid for ``fingerprint``, else None.

    A hit requires all of: a cache entry under ``key``; a matching fingerprint;
    and *every* recorded split-member artifact still present with unchanged size
    + nanosecond mtime. Any deviation → ``None`` (rebuild). The check binds to
    the *recorded* artifact paths so a stale sibling from a different pass can
    never be mistaken for the cached output.
    """
    entry = cache.get(key)
    if not isinstance(entry, dict):
        return None
    if entry.get("fingerprint") != fingerprint:
        return None
    arts = entry.get("artifacts")
    if not isinstance(arts, list) or not arts:
        return None
    if any(_artifact_problem(a) for a in arts):
        return None
    return [Path(a["artifact"]) for a in arts]


def _artifact_problem(art) -> str | None:
    """Why a recorded artifact cannot be reused, or ``None`` when it can."""
    if not isinstance(art, dict) or not art.get("artifact"):
        return "its record is damaged"
    path = Path(art["artifact"])
    try:
        st = path.stat()
    except OSError:
        return f"{path.name} is gone"
    if st.st_mtime_ns != art.get("mtime") or st.st_size != art.get("size"):
        return f"{path.name} changed since it was recorded"
    return None


# Inputs whose entries are worth naming: {name: value}. A dependency's value is
# a version a reader knows; a staged build's is a hash, so only its name is given.
_VERSIONED_INPUT = "makedep_versions"
_NAMED_INPUTS = (_VERSIONED_INPUT, "staged_dep_fps")


def _changed_input(name: str, old, new) -> str:
    """``name``, with its changed entries when it is a table of them."""
    if name not in _NAMED_INPUTS or not isinstance(old, dict) or not isinstance(new, dict):
        return name
    changed = [k for k in sorted(old.keys() | new.keys()) if old.get(k) != new.get(k)]
    if name == _VERSIONED_INPUT:
        changed = [f"{k} {render.version_pair(old.get(k), new.get(k))}" for k in changed]
    return f"{name} ({', '.join(changed)})" if changed else name


def miss_reason(cache, key, fingerprint, inputs: dict) -> str:
    """Why :func:`cache_hit` missed, in words (4.0.1-F3).

    ``inputs`` is what :func:`record_build` is given for this build. Only
    meaningful after a miss; it decides nothing.
    """
    entry = cache.get(key)
    if not isinstance(entry, dict):
        return "no earlier build is recorded"
    if entry.get("fingerprint") != fingerprint:
        old, new = entry.get("inputs"), _plain(inputs) or {}
        if not isinstance(old, dict):
            return "inputs changed (the earlier build did not record which)"
        changed = [_changed_input(k, old.get(k), new.get(k))
                   for k in sorted(old.keys() | new.keys()) if old.get(k) != new.get(k)]
        if not changed:
            return "the fingerprint format changed with a sysforge upgrade"
        return "inputs changed: " + ", ".join(changed)
    for art in entry.get("artifacts") or []:
        problem = _artifact_problem(art)
        if problem:
            return problem
    return "its record names no packages"

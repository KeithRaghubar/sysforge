# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT

"""
artifacts.py — inventory of user-authored system artifacts.

sysforge manages a *curated* set of personally-created artifacts (shell
scripts, systemd units, pacman hooks). The live system is input to curation,
never a template: discovery proposes candidates, the user adopts deliberately.

Where things live:

  * ``USER_DATA_DIR/artifacts/``  — authoritative content. Irreplaceable.
  * ``USER_DATA_DIR/artifacts.toml`` — the record kept beside it: where each
    copy belongs, its class and its permissions. It is what lets a reinstall
    that keeps the home directory put the files back (4.2.0-F13).
  * ``<state_dir>/artifacts.toml`` — registry metadata: where each file
    belongs, its class, and what was last deployed. Follows the same state-dir
    chain as ``build_state.py`` (explicit arg > ``SYSFORGE_STATE_DIR`` > ``/var/lib/sysforge``).
  * the live filesystem — deploy target, owned by the OS.

The registry and the record store **metadata only**, never content, so the
authoritative copy has exactly one home and they cannot silently diverge.

An artifact's name is its file name, a systemd drop-in's its unit directory
too (``bluetooth.service.d/override.conf``), with parent directories added
only where two files would share one; see :func:`_free_name`.

Status is *computed*, never stored — see :func:`status_of`. The filesystem is
the untrusted side; it must be read, not remembered.
"""
from __future__ import annotations

import difflib
import hashlib
import os
import re
import stat
import tempfile
import tomllib
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

from sysforge import log
from sysforge.primitives import atomic_write
from sysforge.primitives import pacman, pacman_hooks, paths
from sysforge.primitives.config import load_sysforge_toml
from sysforge.primitives.privilege import run_privileged
from sysforge.primitives import run

# Artifact classes. Explicit registry field rather than an inference from the
# destination path, so adding a class is a table entry instead of a new branch
# in every code path.
CLASS_SCRIPT = "script"
CLASS_UNIT = "systemd-unit"
CLASS_HOOK = "pacman-hook"
ARTIFACT_CLASSES = (CLASS_SCRIPT, CLASS_UNIT, CLASS_HOOK)

_REGISTRY_NAME = "artifacts.toml"
_RECORD_NAME = "artifacts.toml"
_IGNORE_NAME = "artifacts-ignored.toml"


def _state_dir_for_read(state_dir) -> tuple[Path, bool]:
    """The state directory through the one resolver, without provisioning it.

    Reading never provisions (that can ask for sudo); see
    :func:`_state_dir_for_write`. Returns the directory and whether it was
    given explicitly.
    """
    if state_dir is not None:
        return Path(state_dir), True
    return paths.resolve_state_dir(None, provision=False)[0], False


def _state_dir_for_write(current: Path, explicit: bool) -> Path:
    """The directory a write goes to, provisioned for this user if need be.

    The registry resolved its directory itself and so never provisioned it: in
    a first session, before the ``sysforge`` group applies, an ``artifact``
    write ended in a PermissionError (3.5.0-B142). The resolver opens the
    default with the same group and ACL a build's run does.
    """
    if explicit:
        return current
    return paths.resolve_state_dir(None, provision=True)[0]


class ArtifactError(Exception):
    """Raised for user-facing artifact operation failures (e.g. `adopt`)."""


class ArtifactRegistryError(ArtifactError):
    """The registry file exists but could not be read/parsed.

    Raised instead of silently treating the registry as empty: artifacts.toml
    is the only record of which artifacts are managed and their authoritative
    hashes, and a subsequent ``save()`` writes the full entry set — folding
    corruption into "empty" would make the next save permanently discard
    every managed artifact with no diagnostic ever shown.

    Subclasses :class:`ArtifactError` so the verb layer's ``except
    ArtifactError`` turns a corrupt registry into a clean exit-1 with this
    message rather than an uncaught traceback.
    """


def hash_bytes(data: bytes) -> str:
    """sha256 hex digest of *data*."""
    return hashlib.sha256(data).hexdigest()


def hash_file(path: Path) -> str | None:
    """sha256 of *path*, or None when absent/unreadable.

    Unreadable is folded into None deliberately: a root-owned file we cannot
    read is indistinguishable from an absent one for status purposes, and both
    mean "we have no trustworthy live hash".
    """
    try:
        return hash_bytes(Path(path).read_bytes())
    except (FileNotFoundError, NotADirectoryError, IsADirectoryError, PermissionError, OSError):
        return None


@dataclass(frozen=True)
class Artifact:
    """One managed artifact's registry metadata. Never holds content."""

    name: str
    dest: Path
    cls: str
    auth_hash: str
    deployed_hash: str | None
    deployed_at: str | None
    # The live file's permissions at adoption: what a deploy that has to
    # recreate the file gives it. None for a row from before 4.2.0-B24.
    mode: int | None = None
    # `remove` disabled the unit, so a later deploy can say it stays disabled.
    was_enabled: bool = False
    # Known only from the record beside the copies: another installation (or
    # one before a reinstall) put it there, and nothing here deployed it.
    saved: bool = False


# A systemd drop-in directory: NAME.service.d, or service.d for every service.
_DROP_IN_DIR_RE = re.compile(
    r"(?:.+\.)?(?:service|socket|timer|target|mount|automount|path|slice|scope|swap|device)\.d")


def is_drop_in(path, cls: str) -> bool:
    """Whether *path* is a systemd drop-in: a ``.conf`` that changes a unit
    rather than being one, so there is nothing to enable or disable."""
    path = Path(path)
    return (cls == CLASS_UNIT and path.suffix == ".conf"
            and _DROP_IN_DIR_RE.fullmatch(path.parent.name) is not None)


def _safe_name(name: str) -> bool:
    """Whether a name read from disk stays inside the content directory."""
    parts = PurePosixPath(name).parts
    return bool(parts) and not name.startswith("/") and ".." not in parts


def _mode_from_row(value) -> int | None:
    try:
        return int(value, 8) & 0o777
    except (TypeError, ValueError):
        return None


def _toml_escape(value) -> str:
    """Escape a value for a TOML basic (double-quoted) string.

    Mirrors ``build_state._toml_escape`` (``\\``, ``"``, ``\\n``, ``\\r``) and
    additionally escapes ``\\t`` and every remaining C0 control character
    (0x00-0x08, 0x0B-0x1F, 0x7F) via ``\\uXXXX`` — the TOML spec requires every
    control byte except tab to be escaped in a basic string, and an
    unescaped one (e.g. a stray ``\\r`` in a name or dest path) would write a
    file ``tomllib.loads()`` then refuses to parse, silently corrupting the
    only record of which artifacts are managed. We hand-roll TOML writing
    because the runtime dependency surface is deliberately near-empty
    (tomlkit is dev-only; see pyproject).
    """
    out = []
    for ch in str(value):
        if ch == "\\":
            out.append("\\\\")
        elif ch == '"':
            out.append('\\"')
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif ch == "\t":
            out.append("\\t")
        elif ch < "\x20" or ch == "\x7f":
            out.append(f"\\u{ord(ch):04x}")
        else:
            out.append(ch)
    return "".join(out)


# Public export for sidecar writers such as kernel_fdo.
toml_escape = _toml_escape


class ArtifactRegistry:
    """Reads/writes ``artifacts.toml`` and locates authoritative content."""

    def __init__(self, state_dir=None, data_dir=None):
        self._state_dir, self._explicit = _state_dir_for_read(state_dir)
        self._data_dir = Path(data_dir) if data_dir is not None else paths.USER_DATA_DIR

    @property
    def path(self) -> Path:
        """The registry TOML file."""
        return self._state_dir / _REGISTRY_NAME

    @property
    def content_dir(self) -> Path:
        """Directory holding authoritative artifact content."""
        return self._data_dir / "artifacts"

    def content_path(self, name: str) -> Path:
        """Authoritative content path for *name*."""
        return self.content_dir / name

    @property
    def record_path(self) -> Path:
        """The record kept beside the managed copies."""
        return self._data_dir / _RECORD_NAME

    def load(self) -> dict[str, Artifact]:
        """The registry's artifacts, plus those only the record beside the
        copies knows (``saved``): the ones a reinstall left behind."""
        out = self._load_registry()
        dests = {art.dest for art in out.values()}
        for name, row in self._load_record().items():
            dest, cls = Path(row.get("dest", "")), row.get("class")
            if (name in out or dest in dests or cls not in ARTIFACT_CLASSES
                    or not dest.is_absolute()):
                continue
            digest = hash_file(self.content_path(name)) if _safe_name(name) else None
            if digest is None:
                continue
            out[name] = Artifact(
                name=name, dest=dest, cls=cls, auth_hash=digest,
                deployed_hash=None, deployed_at=None,
                mode=_mode_from_row(row.get("mode")), saved=True,
            )
        return out

    def _load_record(self) -> dict[str, dict]:
        """The record's rows. Raises when it is there but unusable, as the
        registry does: the next save rewrites it."""
        try:
            raw = tomllib.loads(self.record_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (tomllib.TOMLDecodeError, UnicodeDecodeError, OSError) as exc:
            raise ArtifactRegistryError(
                f"the record of managed files at {self.record_path} could not be read "
                f"({exc}); repair it by hand, or remove it (the next `sysforge artifact` "
                "change writes a new one from the registry)"
            ) from exc
        return {name: row for name, row in raw.items() if isinstance(row, dict)}

    def _record_rows(self, entries: dict[str, Artifact]) -> dict[str, dict]:
        rows = {}
        for name, art in entries.items():
            if not self.content_path(name).is_file():
                continue
            rows[name] = {"dest": str(art.dest), "class": art.cls}
            if art.mode is not None:
                rows[name]["mode"] = f"{art.mode:04o}"
        return rows

    def _save_record(self, rows: dict[str, dict]) -> None:
        lines = [
            "# Where each file in artifacts/ belongs. Keep it with them: after a",
            "# reinstall, `sysforge artifact list` reads it to offer them back.",
            "# Managed by `sysforge artifact`; hand-edits are overwritten.",
            "",
        ]
        for name in sorted(rows):
            lines.append(f'["{_toml_escape(name)}"]')
            lines += [f'{key} = "{_toml_escape(value)}"' for key, value in rows[name].items()]
            lines.append("")
        self.record_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write.write_state(self.record_path, "\n".join(lines))

    def ensure_record(self) -> None:
        """Write the record when it lacks something the registry knows, which
        is every artifact adopted before 4.2.0-F13. Best effort: a caller that
        only reads must not fail over it."""
        try:
            rows, recorded = self._record_rows(self.load()), self._load_record()
            if any(row != recorded.get(name) for name, row in rows.items()):
                self._save_record(rows)
        except (ArtifactError, OSError) as exc:
            log.debug("artifacts", f"record beside the managed copies not written: {exc}")

    def _load_registry(self) -> dict[str, Artifact]:
        """Parse the registry.

        A genuinely missing (or missing-parent) file yields an empty
        registry — that's the expected first-run state. Anything else that
        prevents reading an existing file (corrupt TOML, permissions) raises
        :class:`ArtifactRegistryError` rather than being folded into "empty":
        this file is the sole record of managed artifacts, and ``save()``
        writes the complete entry set, so silently returning ``{}`` here
        would let the next save overwrite real data with nothing.
        """
        if not self.path.exists():
            return {}
        try:
            raw = tomllib.loads(self.path.read_text())
        except tomllib.TOMLDecodeError as exc:
            raise ArtifactRegistryError(
                f"artifact registry at {self.path} is corrupt and could not be "
                "parsed as TOML; repair it by hand or remove it (this discards "
                "all managed-artifact records) before continuing"
            ) from exc
        except OSError as exc:
            raise ArtifactRegistryError(
                f"artifact registry at {self.path} exists but could not be read "
                f"({exc}); check permissions before continuing"
            ) from exc
        out: dict[str, Artifact] = {}
        for name, row in raw.items():
            if not isinstance(row, dict):
                continue
            out[name] = Artifact(
                name=name,
                dest=Path(row.get("dest", "")),
                cls=row.get("class", CLASS_SCRIPT),
                auth_hash=row.get("auth_hash", ""),
                deployed_hash=row.get("deployed_hash") or None,
                deployed_at=row.get("deployed_at") or None,
                mode=_mode_from_row(row.get("mode")),
                was_enabled=row.get("was_enabled") is True,
            )
        return out

    def save(self, entries: dict[str, Artifact]) -> None:
        """Write the registry, then the record beside the copies, each
        atomically. A ``saved`` artifact goes in the record only."""
        self._state_dir = _state_dir_for_write(self._state_dir, self._explicit)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lines: list[str] = [
            "# sysforge artifact registry: metadata only, never content.",
            "# Managed by `sysforge artifact`; hand-edits are overwritten.",
            "",
        ]
        for name in sorted(entries):
            art = entries[name]
            if art.saved:
                continue
            lines.append(f'["{_toml_escape(name)}"]')
            lines.append(f'dest = "{_toml_escape(art.dest)}"')
            lines.append(f'class = "{_toml_escape(art.cls)}"')
            lines.append(f'auth_hash = "{_toml_escape(art.auth_hash)}"')
            if art.deployed_hash:
                lines.append(f'deployed_hash = "{_toml_escape(art.deployed_hash)}"')
            if art.deployed_at:
                lines.append(f'deployed_at = "{_toml_escape(art.deployed_at)}"')
            if art.mode is not None:
                lines.append(f'mode = "{art.mode:04o}"')
            if art.was_enabled:
                lines.append("was_enabled = true")
            lines.append("")
        atomic_write.write_state(self.path, "\n".join(lines))
        try:
            self._save_record(self._record_rows(entries))
        except OSError as exc:
            raise ArtifactError(f"cannot write {self.record_path}: {exc}") from exc


def _parent_present(path: Path) -> bool:
    """Whether ``path``'s directory is there with something in it.

    A file on an unmounted filesystem is missing because its filesystem is,
    not because it was deleted: its directory is gone too, or is the empty
    mount point. Pruning its decline then would re-offer the file once the
    filesystem returns (3.5.0-B92). An entry whose directory is merely empty
    is kept as well; at worst a stale line.
    """
    try:
        return any(path.parent.iterdir())
    except OSError:
        return False


class IgnoreList:
    """Persistent record of *declined* discovery candidates: path -> content-hash.

    A sibling of :class:`ArtifactRegistry`, deliberately in its own file. The
    registry is documented as regenerable (rebuildable from managed content);
    this decline-intent is not — coupling them would let a registry rebuild
    silently forget every "no". Keyed by path + the content-hash seen at decline
    time so a candidate re-surfaces once its content changes.
    """

    def __init__(self, state_dir=None):
        self._state_dir, self._explicit = _state_dir_for_read(state_dir)

    @property
    def path(self) -> Path:
        """The ignore-list TOML file."""
        return self._state_dir / _IGNORE_NAME

    def load(self) -> dict[Path, str]:
        """Parse the ignore-list, pruning entries whose file no longer exists.

        Missing file → empty (expected first-run). Corrupt/unreadable → raise
        :class:`ArtifactRegistryError` with repair guidance, mirroring the
        registry: this is the sole record of declines and ``save()`` writes the
        complete set, so folding a parse error into "empty" would let the next
        save erase real declines.
        """
        if not self.path.exists():
            return {}
        try:
            raw = tomllib.loads(self.path.read_text())
        except tomllib.TOMLDecodeError as exc:
            raise ArtifactRegistryError(
                f"artifact ignore-list at {self.path} is corrupt and could not "
                "be parsed as TOML; repair it by hand or remove it (this "
                "re-offers every previously declined candidate) before continuing"
            ) from exc
        except OSError as exc:
            raise ArtifactRegistryError(
                f"artifact ignore-list at {self.path} exists but could not be "
                f"read ({exc}); check permissions before continuing"
            ) from exc
        out: dict[Path, str] = {}
        for row in raw.get("ignored", []):
            if not isinstance(row, dict):
                continue
            p = row.get("path")
            h = row.get("hash")
            if not p or not h:
                continue
            path = Path(p)
            if not path.exists() and _parent_present(path):
                continue  # deleted file: legitimately re-offerable next scan
            out[path] = h
        return out

    def save(self, entries: dict[Path, str]) -> None:
        """Write the ignore-list atomically (temp file + replace)."""
        self._state_dir = _state_dir_for_write(self._state_dir, self._explicit)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lines: list[str] = [
            "# sysforge artifact ignore-list: declined discovery candidates.",
            "# Managed by `sysforge artifact review`; hand-edits are overwritten.",
            "",
        ]
        for path in sorted(entries):
            lines.append("[[ignored]]")
            lines.append(f'path = "{_toml_escape(path)}"')
            lines.append(f'hash = "{_toml_escape(entries[path])}"')
            lines.append("")
        atomic_write.write_state(self.path, "\n".join(lines))


# ---------------------------------------------------------------------------
# Discovery — scan roots, three-stage filter
# ---------------------------------------------------------------------------

# Default scan roots as (path, class) pairs. Overridable via the [artifacts]
# table in sysforge.toml — adding a root is configuration, not code.
DEFAULT_ROOTS = (
    ("~/.local/bin", CLASS_SCRIPT),
    ("/etc/systemd/system", CLASS_UNIT),
    ("/etc/pacman.d/hooks", CLASS_HOOK),
)


def roots_from_config(config: dict | None = None) -> tuple:
    """Scan roots from ``sysforge.toml [artifacts] roots``, falling back to
    :data:`DEFAULT_ROOTS` when the table is absent or empty.

    *config* defaults to :func:`load_sysforge_toml` — pass an explicit dict in
    tests to avoid touching the live filesystem. Each row must carry ``path``
    and a ``class`` that is one of :data:`ARTIFACT_CLASSES`; a row missing
    either or naming an unrecognised class is skipped with a warning rather
    than crashing discovery or handing an invalid class downstream.
    """
    cfg = load_sysforge_toml() if config is None else config
    rows = (cfg or {}).get("artifacts", {}).get("roots", []) or []
    out = []
    for row in rows:
        if not isinstance(row, dict):
            log.warn("artifacts", f"skipping malformed [artifacts] roots entry: {row!r}")
            continue
        path = row.get("path")
        cls = row.get("class")
        if not path or not cls:
            log.warn("artifacts", f"skipping [artifacts] roots entry missing path/class: {row!r}")
            continue
        if cls not in ARTIFACT_CLASSES:
            log.warn(
                "artifacts",
                f"skipping [artifacts] roots entry with unknown class {cls!r} "
                f"(expected one of {ARTIFACT_CLASSES}): {row!r}",
            )
            continue
        out.append((path, cls))
    if not out:
        return DEFAULT_ROOTS
    return tuple(out)

OWNER_YOU = "you"
OWNER_SYSFORGE = "sysforge"
OWNER_UNKNOWN = "unknown"

# Filename suffixes/prefixes excluded from discovery, each with its reason.
# These are documented rules, not a silent heuristic.
_EXCLUDED_SUFFIXES = {
    ".pacnew": "pacman conflict artifact",
    ".pacsave": "pacman conflict artifact",
    ".pacorig": "pacman conflict artifact",
    "~": "editor backup",
}
_EXCLUDED_PREFIXES = {
    ".#": "editor lock file",
}
# Subdirectories holding `systemctl enable` symlinks. These are systemd-owned
# *enablement state*, not authored files: adopting one into a copy-based
# registry yields a dead managed copy and a `remove` that fights
# `systemctl disable`.
_ENABLEMENT_DIR_SUFFIXES = (".wants", ".requires")


@dataclass(frozen=True)
class Candidate:
    """A discovered file: where it is, what class, and who owns it."""

    path: Path
    cls: str
    owner: str


def is_excluded(path) -> str | None:
    """Return the exclusion reason for *path*, or None when it is a candidate."""
    name = Path(path).name
    for prefix, reason in _EXCLUDED_PREFIXES.items():
        if name.startswith(prefix):
            return reason
    for suffix, reason in _EXCLUDED_SUFFIXES.items():
        if name.endswith(suffix):
            return reason
    return None


def _sysforge_owned_paths() -> set:
    """Destinations sysforge itself provisions — labelled, never hidden.

    Derived from ``pacman_hooks`` rather than a duplicated list, so shipping a
    fourth hook updates this guard automatically.
    """
    owned = {pacman_hooks.HOOK_DEST_DIR / n for n in pacman_hooks.HOOK_NAMES}
    owned.add(pacman_hooks.HELPER_DEST)
    return owned


def _sysforge_owned_names() -> set:
    """Basenames of sysforge-owned destinations: the scan root may differ
    from the install dir (/etc/pacman.d/hooks vs /usr/share/libalpm/hooks).

    Basename matching is scoped to :data:`CLASS_HOOK` candidates only (see
    ``scan``) — it exists solely to bridge that one root/install-dir mismatch.
    Applied to every class it would mislabel a user's own script or unit that
    happens to share a basename with a sysforge hook/helper as
    ``owner = "sysforge"`` in a directory that has nothing to do with pacman
    hooks, making it permanently unmanageable.
    """
    return {p.name for p in _sysforge_owned_paths()}


def _drop_ins_under(children) -> list:
    """The drop-in files in the drop-in directories among *children*."""
    out = []
    for child in children:
        if child.is_symlink() or not _DROP_IN_DIR_RE.fullmatch(child.name):
            continue
        try:
            out += [p for p in sorted(child.iterdir()) if is_drop_in(p, CLASS_UNIT)]
        except OSError:
            continue
    return out


def scan(roots=None) -> list:
    """Discover candidate artifacts under *roots*.

    *roots* defaults to :func:`roots_from_config` (the shipped/user
    ``[artifacts] roots`` table in ``sysforge.toml``, falling back to
    :data:`DEFAULT_ROOTS`). Pass an explicit ``roots`` to scan something else.

    Three-stage filter: structural noise excluded by rule, package-owned files
    excluded (the OS already knows what it shipped), sysforge-owned files kept
    but labelled read-only. Only regular files at root level are considered,
    plus the drop-ins one level down in a systemd root (4.2.0-F14).
    """
    pairs = roots if roots is not None else roots_from_config()
    found: list[tuple[Path, str]] = []
    for raw_root, cls in pairs:
        root = Path(raw_root).expanduser()
        if not root.is_dir():
            continue
        try:
            children = sorted(root.iterdir())
        except (PermissionError, OSError):
            continue
        if cls == CLASS_UNIT:
            children += _drop_ins_under(children)
        for child in children:
            if child.is_dir():
                continue  # enablement dirs and any other nesting: not candidates
            if child.name.endswith(_ENABLEMENT_DIR_SUFFIXES):
                continue
            if child.is_symlink():
                # Symlinks in these roots are enablement/alias state, not
                # authored files — /etc/systemd/system holds `systemctl enable`
                # and alias links pointing at unit sources elsewhere. Adopting
                # one would copy the *target's* content into a managed regular
                # file and a later deploy would clobber the link with that copy.
                # Same rationale as the .wants/.requires exclusion.
                continue
            if not child.is_file():
                continue  # sockets, devices, dangling entries
            if is_excluded(child):
                continue
            found.append((child, cls))

    if not found:
        return []

    owners = pacman.owners_of([p for p, _ in found])
    sysforge_names = _sysforge_owned_names()

    out: list[Candidate] = []
    for path, cls in found:
        if cls == CLASS_HOOK and path.name in sysforge_names:
            out.append(Candidate(path=path, cls=cls, owner=OWNER_SYSFORGE))
            continue
        if path not in owners:
            out.append(Candidate(path=path, cls=cls, owner=OWNER_UNKNOWN))
            continue
        if owners[path] is not None:
            continue  # package-owned: the OS already knows what it shipped
        out.append(Candidate(path=path, cls=cls, owner=OWNER_YOU))
    return out


def iter_offerable(registry, ignore=None, roots=None) -> list:
    """Discovery candidates worth *offering* for adoption.

    The single composition point over :func:`scan`. Always excludes
    sysforge-owned candidates and any already present in *registry*. When
    *ignore* is a non-``None`` :class:`IgnoreList`, additionally drops a
    candidate whose current content-hash matches a recorded decline (a changed
    file re-surfaces). ``ignore=None`` skips that step — the shape
    ``artifact list --unmanaged`` uses, which still shows declined candidates.
    """
    managed_dests = {art.dest for art in registry.load().values()}
    ignored = ignore.load() if ignore is not None else {}
    out: list = []
    for c in scan(roots):
        if c.owner == OWNER_SYSFORGE:
            continue
        if c.path in managed_dests:
            continue
        if c.path in ignored and ignored[c.path] == hash_file(c.path):
            continue
        out.append(c)
    return out


def iter_drifted(registry) -> list:
    """Managed artifacts whose live copy no longer matches managed content.

    Sibling of :func:`iter_offerable`: that scanner offers *unmanaged*
    candidates for adoption; this one reports *managed* artifacts whose live
    file drifted (:data:`STATUS_DRIFTED` / :data:`STATUS_CONFLICT`) or was
    removed outside sysforge (:data:`STATUS_MISSING`), the shapes a pacman
    transaction can leave behind, or whose managed copy is gone
    (:data:`STATUS_LOST`). One taken away with `artifact remove`
    (:data:`STATUS_REMOVED`), or only saved by another installation
    (:data:`STATUS_SAVED`), is not drift. Pure read; the sole home for managed-drift
    enumeration (consumers never re-run a ``status_of`` loop).
    """
    out: list = []
    for art in registry.load().values():
        if status_of(registry, art) in (
            STATUS_DRIFTED, STATUS_CONFLICT, STATUS_MISSING, STATUS_LOST
        ):
            out.append(art)
    return out


# ---------------------------------------------------------------------------
# Status — three-way comparison, computed, never stored
# ---------------------------------------------------------------------------

STATUS_OK = "ok"
STATUS_PENDING = "pending"
STATUS_DRIFTED = "drifted"
STATUS_CONFLICT = "conflict"
STATUS_MISSING = "missing"
STATUS_REMOVED = "removed"
STATUS_LOST = "lost"
STATUS_SAVED = "saved"


def status_of(registry, art) -> str:
    """Compute status from the three-way comparison. Never stored.

    The ``deployed_hash`` is what makes this attributable: with only
    authoritative-vs-live there is one bit of information ("same or
    different") and no way to tell which side moved. Knowing what we last
    wrote turns an ambiguous diff into a named state — which is what lets
    ``deploy`` refuse instead of guess.

    Both files are read: the registry's ``auth_hash`` is a record, so a managed
    copy that is gone or was edited in place would still look ``ok`` by it
    (4.2.0-B20).
    """
    auth = hash_file(registry.content_path(art.name))
    if auth is None:
        return STATUS_LOST
    live = hash_file(art.dest)
    if live is None and art.saved:
        # One this user can't read is there all the same, and may differ.
        return STATUS_CONFLICT if os.path.lexists(art.dest) else STATUS_SAVED
    if live is None:
        # Only `remove` clears deployed_hash, so this one was taken away on
        # purpose rather than deleted behind sysforge's back.
        return STATUS_REMOVED if art.deployed_hash is None else STATUS_MISSING

    auth_moved = auth != art.deployed_hash
    live_moved = live != art.deployed_hash

    if art.deployed_hash is None:
        # Never deployed, but something exists at dest. No anchor to attribute
        # against — a human must decide.
        return STATUS_OK if live == auth else STATUS_CONFLICT

    if not auth_moved and not live_moved:
        return STATUS_OK
    if auth_moved and not live_moved:
        return STATUS_PENDING
    if not auth_moved and live_moved:
        return STATUS_DRIFTED
    return STATUS_CONFLICT


# Map pacman_hooks provisioning states onto the unified status vocabulary.
# sysforge's own artifacts keep their own authority (pacman_hooks) — this is a
# presentation-layer join, not a second registry.
_HOOK_STATE_TO_STATUS = {
    pacman_hooks.STATE_OK: STATUS_OK,
    pacman_hooks.STATE_STALE: STATUS_DRIFTED,
    pacman_hooks.STATE_MISSING: STATUS_MISSING,
}


def unified_rows(registry, roots=None) -> list:
    """Rows for `artifact list`: managed entries + sysforge's own artifacts.

    sysforge-owned rows are rendered by delegating to
    ``pacman_hooks.diff_status()`` rather than being copied into the registry —
    each artifact keeps exactly one authority.
    """
    rows: list[dict] = []
    for name, art in sorted(registry.load().items()):
        rows.append({
            "name": name,
            "owner": OWNER_YOU,
            "cls": art.cls,
            "status": status_of(registry, art),
            "dest": art.dest,
        })
    try:
        hook_rows = pacman_hooks.diff_status()
    except Exception:  # noqa: BLE001 — a broken hook probe must not break list
        hook_rows = []
    for hook_art, state in hook_rows:
        rows.append({
            "name": hook_art.dest.name,
            "owner": OWNER_SYSFORGE,
            "cls": CLASS_HOOK,
            "status": _HOOK_STATE_TO_STATUS.get(state, "unknown"),
            "dest": hook_art.dest,
        })
    return rows


# ---------------------------------------------------------------------------
# Adoption — bring a live artifact under management
# ---------------------------------------------------------------------------


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def class_for_path(path, roots=None) -> str | None:
    """Infer an artifact class from the root containing *path*, else None.

    *roots* defaults to :func:`roots_from_config` — the same configured table
    :func:`scan` honors, so inference agrees with discovery when the user has
    customised ``[artifacts] roots``. Pass explicit ``roots`` in tests.
    """
    target = Path(path).expanduser().resolve()
    for raw_root, cls in (roots if roots is not None else roots_from_config()):
        root = Path(raw_root).expanduser()
        try:
            resolved = root.resolve()
        except OSError:
            continue
        if target.parent == resolved or (
                target.parent.parent == resolved and is_drop_in(target, cls)):
            return cls
    return None


def _free_name(entries: dict, dest: Path, cls: str) -> str:
    """The name *dest* is managed under: its file name, with a drop-in's unit
    directory, and with more parent directories while another artifact has it.

    A name is also a path under the content directory, so one that would need
    another's file to be a directory (or the reverse) counts as taken.
    """
    parts = dest.parts[1:]
    taken = [PurePosixPath(n) for n in entries]
    for count in range(2 if is_drop_in(dest, cls) else 1, len(parts) + 1):
        name = PurePosixPath(*parts[-count:])
        if not any(name == t or name in t.parents or t in name.parents for t in taken):
            return str(name)
    raise ArtifactError(f"{dest}: no free name to manage it under")


def _delete_managed(registry, name: str) -> None:
    """Delete the managed copy of *name* and the directories that leaves empty."""
    path = registry.content_path(name)
    path.unlink(missing_ok=True)
    for parent in path.parents:
        if parent == registry.content_dir:
            break
        try:
            parent.rmdir()
        except OSError:
            break


def _write_managed(registry, name: str, data: bytes, mode: int) -> None:
    """Write the managed copy of *name*, no more readable than the live file."""
    path = registry.content_path(name)
    try:
        atomic_write.write_state(path, data)
        path.chmod(0o600 | (mode & 0o044))
    except OSError as exc:
        raise ArtifactError(f"cannot write the managed copy {path}: {exc}") from exc


def adopt(registry, src, cls: str | None = None):
    """Copy *src* into the managed set and record it. Never moves the source.

    ``deployed_hash`` is seeded from the source: at adoption time the live file
    *is* the last-deployed state, so a fresh entry reads ``ok`` rather than
    ``pending``. The sysforge-owned basename guard is scoped to
    :data:`CLASS_HOOK` only, mirroring :func:`scan` — applying it to every
    class would make a user's own script permanently unadoptable merely for
    sharing a basename with a sysforge hook/helper.

    The recorded ``dest`` is absolutized (``resolve()``): a relative argument
    like ``./s.sh`` would otherwise be stored cwd-relative and every later
    ``status_of`` / ``deploy`` / ``remove`` would re-anchor it against whatever
    directory the command happened to run from.
    """
    src = Path(src).expanduser().resolve()
    if cls is None:
        cls = class_for_path(src)
    if cls is None:
        raise ArtifactError(
            f"{src} is not in a scanned directory, so its class is not known: "
            f"pass --class ({', '.join(ARTIFACT_CLASSES)})"
        )
    if cls not in ARTIFACT_CLASSES:
        raise ArtifactError(
            f"unknown class {cls!r}: expected one of {', '.join(ARTIFACT_CLASSES)}"
        )
    if cls == CLASS_HOOK and src.name in _sysforge_owned_names():
        raise ArtifactError(
            f"{src.name} is a sysforge-owned artifact: manage it with "
            "`sysforge setup` / `sysforge doctor system --pacman`, not `artifact`"
        )
    try:
        data = src.read_bytes()
        mode = stat.S_IMODE(src.stat().st_mode) & 0o777
    except (FileNotFoundError, IsADirectoryError, PermissionError, OSError) as exc:
        raise ArtifactError(f"{src} not found or unreadable: {exc}") from exc

    entries = registry.load()
    digest = hash_bytes(data)
    held = next((art for art in entries.values() if art.dest == src), None)
    if held is not None and held.saved and held.auth_hash != digest:
        raise ArtifactError(
            f"{held.name} has a different managed copy, kept from an earlier installation: "
            f"`sysforge artifact deploy {held.name} --adopt-live` keeps the live file, "
            "`--force` puts the saved one back"
        )
    if held is not None and not held.saved:
        raise ArtifactError(f"{src} is already managed, as {held.name}")

    name = held.name if held is not None else _free_name(entries, src, cls)
    # A copy no entry accounts for: left by a reinstall before the record
    # existed (4.2.0-F13), and possibly the only one.
    left = registry.content_path(name)
    if left.exists() and hash_file(left) != digest:
        raise ArtifactError(
            f"{left} is a managed copy left by an earlier installation, and it differs "
            f"from {src}. Move it away (or delete it) first; adopting would overwrite it."
        )

    _write_managed(registry, name, data, mode)

    art = Artifact(
        name=name, dest=src, cls=cls,
        auth_hash=digest, deployed_hash=digest, deployed_at=_now_iso(), mode=mode,
    )
    entries[name] = art
    registry.save(entries)
    return art


# ---------------------------------------------------------------------------
# Script root PATH check
# ---------------------------------------------------------------------------


def rehash(registry, name: str):
    """Re-hash the managed copy of *name* after an edit and persist it.

    The live/deployed file is untouched — only ``auth_hash`` moves, so a
    plain edit surfaces as :data:`STATUS_PENDING` until the caller runs
    ``artifact deploy``.
    """
    entries = registry.load()
    art = entries.get(name)
    if art is None:
        raise ArtifactError(f"{name} is not managed")
    try:
        data = registry.content_path(name).read_bytes()
    except OSError as exc:
        raise ArtifactError(f"managed copy of {name} unreadable: {exc}") from exc
    updated = replace(art, auth_hash=hash_bytes(data))
    entries[name] = updated
    registry.save(entries)
    return updated


def default_script_root():
    """The configured root for the `script` class, or None when unset.

    Reads the same :func:`roots_from_config` table as discovery, so the PATH
    warning names the user's actual script root rather than the shipped
    default when ``[artifacts] roots`` has been customised.
    """
    for raw_root, cls in roots_from_config():
        if cls == CLASS_SCRIPT:
            return Path(raw_root).expanduser()
    return None


def script_root_on_path(root=None) -> bool | None:
    """Whether the script root is on PATH.

    Returns True/False, or **None when undeterminable**. An escalated
    invocation (``SUDO_USER`` set) sees a PATH replaced by sudo's
    ``secure_path``, which is not the user's PATH — warning off that would be a
    confident false positive, so the check abstains instead.

    Comparison is on resolved paths: PATH may spell the root as
    ``$HOME/scripts``, an absolute path, with a trailing slash, or via a
    symlink.
    """
    if os.environ.get("SUDO_USER"):
        return None
    target = root if root is not None else default_script_root()
    if target is None:
        return None
    target = Path(target).expanduser()
    try:
        resolved = target.resolve()
    except OSError:
        return False

    for entry in os.environ.get("PATH", "").split(os.pathsep):
        if not entry:
            continue
        try:
            if Path(entry).expanduser().resolve() == resolved:
                return True
        except OSError:
            continue
    return False


# ---------------------------------------------------------------------------
# Deploy/remove — per-class live-filesystem contracts
# ---------------------------------------------------------------------------

# Permissions for a live file that has to be created and whose own are not
# recorded; see _deploy_mode.
_LIVE_MODE = {
    CLASS_SCRIPT: 0o755,
    CLASS_UNIT: 0o644,
    CLASS_HOOK: 0o644,
}
# Classes whose destinations are root-owned system dirs and must go through
# run_privileged rather than a direct unprivileged write/unlink.
_PRIVILEGED_CLASSES = (CLASS_UNIT, CLASS_HOOK)


def unit_is_enabled(unit: str) -> bool:
    """True when systemd reports *unit* as enabled. False on any error.

    Queried unprivileged and non-raising — `systemctl is-enabled` needs no
    escalation, and an absent/failed systemctl (missing binary, unknown unit)
    is indistinguishable from "not enabled" for pre_remove's purposes.
    """
    try:
        cp = run.capture(["systemctl", "is-enabled", "--quiet", unit])
        return cp is not None and cp.returncode == 0
    except OSError:  # e.g. systemctl missing entirely
        return False


def unit_was_enabled(unit: str) -> bool:
    """True when `systemctl enable` was run for *unit*.

    Narrower than :func:`unit_is_enabled`, whose exit status also covers a
    ``static`` or ``alias`` unit, which nobody enabled and nobody can.
    """
    try:
        cp = run.capture(["systemctl", "is-enabled", unit])
    except OSError:
        return False
    return cp is not None and (cp.stdout or "").strip() in ("enabled", "enabled-runtime")


def can_be_enabled(registry, art) -> bool:
    """Whether the managed copy is a unit `systemctl enable` works on."""
    if art.cls != CLASS_UNIT or is_drop_in(art.dest, art.cls):
        return False
    try:
        lines = registry.content_path(art.name).read_text(errors="replace").splitlines()
    except OSError:
        return False
    return any(line.strip() == "[Install]" for line in lines)


def _deploy_mode(art) -> int:
    """The live file's own permissions, else those it was adopted with, else
    the class default: a deploy changes content, not who may read it."""
    try:
        return stat.S_IMODE(art.dest.stat().st_mode) & 0o777
    except OSError:
        return art.mode if art.mode is not None else _LIVE_MODE[art.cls]


def _user_can_replace(path: Path) -> bool:
    """Whether this user can create or replace *path*: its directory, or the
    nearest one that exists, is writable."""
    parent = path.parent
    while not parent.exists() and parent != parent.parent:
        parent = parent.parent
    return os.access(parent, os.W_OK | os.X_OK)


def write_live(art, data: bytes) -> None:
    """Install *data* at the artifact's destination, keeping its permissions.

    A script in the user's own tree must not escalate; units, hooks and a
    script in a root-owned directory (``/usr/local/bin``) go through
    ``run_privileged``. That path stages *data* through a
    ``NamedTemporaryFile`` (owned by the invoking user, mode 0600), which is
    fine, because the escalated ``install`` reads the temp file as root; the
    mode only matters for *other* unprivileged users, who must not be able to
    read it before install claims it.
    """
    mode = _deploy_mode(art)
    if art.cls not in _PRIVILEGED_CLASSES:
        in_place = os.access(art.dest, os.W_OK)
        if in_place or _user_can_replace(art.dest):
            try:
                if in_place:
                    art.dest.write_bytes(data)
                else:
                    atomic_write.write_state(art.dest, data)
                if stat.S_IMODE(art.dest.stat().st_mode) != mode:
                    art.dest.chmod(mode)
            except OSError as exc:
                raise ArtifactError(f"cannot write {art.dest}: {exc}") from exc
            return
    with tempfile.NamedTemporaryFile("wb", delete=False) as tf:
        tf.write(data)
        tmp = tf.name
    try:
        run_privileged(
            ["install", "-Dm", f"{mode:o}", tmp, str(art.dest)], tag="artifact"
        )
    finally:
        Path(tmp).unlink(missing_ok=True)


def reload_after_change(art) -> None:
    """Tell systemd a unit file was written or deleted; it otherwise keeps the
    old one loaded. Nothing else needs telling.

    Called once the registry is saved: the reload fails where systemd isn't
    running (a chroot), and the file has changed all the same.
    """
    if art.cls == CLASS_UNIT:
        run_privileged(["systemctl", "daemon-reload"], tag="artifact")


def pre_remove(art) -> None:
    """Class pre-remove action. Stop/disable a live unit before unlinking it.
    A drop-in leaves the unit it changes alone.

    Pacman hooks get no pre-action beyond a caller-side warning (Task 13) —
    there is nothing systemd-equivalent to quiesce for a hook.
    """
    if (art.cls == CLASS_UNIT and not is_drop_in(art.dest, art.cls)
            and unit_is_enabled(art.dest.name)):
        run_privileged(
            ["systemctl", "disable", "--now", art.dest.name], tag="artifact"
        )


def remove_live(art) -> None:
    """Unlink the live file, escalating where its directory is root's."""
    if art.cls not in _PRIVILEGED_CLASSES and _user_can_replace(art.dest):
        try:
            art.dest.unlink(missing_ok=True)
        except OSError as exc:
            raise ArtifactError(f"cannot remove {art.dest}: {exc}") from exc
        return
    run_privileged(["rm", "-f", str(art.dest)], tag="artifact")


def _refuse_lost(registry, art) -> None:
    """Raise for an artifact whose managed copy is gone, saying what is left."""
    where = registry.content_path(art.name)
    if hash_file(art.dest) is None:
        raise ArtifactError(
            f"{art.name}: the managed copy ({where}) and the live file "
            f"({art.dest}) are both gone. `sysforge artifact unadopt "
            f"{art.name}` drops the entry."
        )
    raise ArtifactError(
        f"{art.name}: the managed copy ({where}) is gone, and the live file is "
        f"the only one left. `sysforge artifact deploy {art.name} --adopt-live` "
        "makes a new managed copy from it."
    )


def deploy(registry, name: str, *, force: bool = False,
           adopt_live: bool = False) -> str:
    """Push the managed copy to the live destination.

    Refuses on ``drifted`` and ``conflict`` unless given an explicit
    resolution: ``force`` (managed wins) or ``adopt_live`` (live wins). There
    is deliberately no default — silently picking a side is data loss in one
    direction or the other.

    ``adopt_live`` overwrites the authoritative managed copy with live content,
    so its scope is fenced to the states where that is the point: ``drifted`` /
    ``conflict`` (the drift it resolves), ``lost`` (no managed copy to
    overwrite) and ``ok`` (a no-op). It refuses on ``pending`` — where it would
    silently discard an undeployed managed edit — and on ``missing`` /
    ``removed`` / ``saved`` — where there is no live file to adopt. The live file is the
    winner there, so it is read and not written: no sudo, no changed mode.
    """
    if force and adopt_live:
        raise ArtifactError("--force and --adopt-live are mutually exclusive")

    entries = registry.load()
    art = entries.get(name)
    if art is None:
        raise ArtifactError(f"{name} is not managed")

    status = status_of(registry, art)

    if adopt_live and status == STATUS_PENDING:
        raise ArtifactError(
            f"{name} is pending: --adopt-live would overwrite the managed edit "
            f"you have not deployed yet with the older live file. Deploy the "
            f"pending change first (plain `deploy`), or re-edit the managed copy."
        )
    if adopt_live and status in (STATUS_MISSING, STATUS_REMOVED, STATUS_SAVED):
        raise ArtifactError(
            f"{name}: the live file is absent, so there is nothing to adopt. "
            f"Deploy without --adopt-live to (re)create it from the managed copy."
        )

    if status in (STATUS_DRIFTED, STATUS_CONFLICT) and not (force or adopt_live):
        raise ArtifactError(
            f"{name} is {status}: the live file changed outside sysforge. "
            f"See what changed with `sysforge artifact diff {name}`, then "
            f"re-run with --force (managed copy wins, discards the live edit) "
            f"or --adopt-live (live file wins, updates the managed copy)."
        )

    if status == STATUS_OK:
        if art.saved:  # identical to the saved copy: only this system's record is missing
            entries[name] = replace(
                art, deployed_hash=art.auth_hash, deployed_at=_now_iso(), saved=False)
            registry.save(entries)
        return STATUS_OK
    if status == STATUS_LOST and (not adopt_live or hash_file(art.dest) is None):
        _refuse_lost(registry, art)

    if adopt_live:
        try:
            data = art.dest.read_bytes()
            mode = stat.S_IMODE(art.dest.stat().st_mode) & 0o777
        except OSError as exc:
            raise ArtifactError(f"cannot read {art.dest}: {exc}") from exc
        _write_managed(registry, name, data, mode)
        art = replace(art, mode=mode)
    else:
        try:
            data = registry.content_path(name).read_bytes()
        except OSError as exc:
            raise ArtifactError(f"managed copy of {name} unreadable: {exc}") from exc
        write_live(art, data)

    digest = hash_bytes(data)
    entries = registry.load()
    entries[name] = replace(
        art, auth_hash=digest, deployed_hash=digest, deployed_at=_now_iso(),
        was_enabled=False, saved=False,
    )
    registry.save(entries)
    if not adopt_live:
        reload_after_change(art)
    return STATUS_OK


def diff(registry, name: str) -> list[str]:
    """What deploying *name* would change, as unified-diff lines.

    From the live file to the managed copy, so ``+`` is what `deploy --force`
    writes and ``-`` what it discards. Empty when they match. An absent live
    file diffs as empty; an absent managed copy raises, since there is nothing
    a deploy could write.
    """
    art = registry.load().get(name)
    if art is None:
        raise ArtifactError(f"{name} is not managed")
    try:
        managed = registry.content_path(name).read_bytes()
    except FileNotFoundError:
        _refuse_lost(registry, art)
        raise
    except OSError as exc:
        raise ArtifactError(f"managed copy of {name} unreadable: {exc}") from exc
    label = str(art.dest)
    try:
        live = art.dest.read_bytes()
    except (FileNotFoundError, NotADirectoryError):
        live, label = b"", f"{art.dest} (absent)"
    except OSError as exc:
        raise ArtifactError(f"cannot read {art.dest}: {exc}") from exc
    if live == managed:
        return []
    try:
        old, new = live.decode("utf-8"), managed.decode("utf-8")
    except UnicodeDecodeError:
        return [f"{label} and its managed copy differ (not text)"]
    return list(difflib.unified_diff(
        old.splitlines(), new.splitlines(), f"{label} (live)",
        f"{registry.content_path(name)} (managed)", lineterm="",
    )) or [f"{label} and its managed copy differ only in line endings"]


def unadopt(registry, ignore, name: str, *, force: bool = False):
    """Stop managing *name*: drop the managed copy, leave the live file alone.

    The inverse of :func:`adopt`. Refuses unless *force* when the managed copy
    holds something the live file does not, since it is deleted. The live file
    is recorded in *ignore*: `artifact review` would otherwise offer it back,
    and `update` count it as new, on the next run.
    """
    entries = registry.load()
    art = entries.get(name)
    if art is None:
        raise ArtifactError(f"{name} is not managed")
    live = hash_file(art.dest)
    managed = hash_file(registry.content_path(name))
    if managed is not None and managed != live and not force:
        what = ("there is no live file, so the managed copy is the only one"
                if live is None else
                "the managed copy differs from the live file "
                f"(`sysforge artifact diff {name}` shows how)")
        raise ArtifactError(
            f"{name}: {what}, and unadopt deletes it. Deploy it first, or "
            "re-run with --force to discard it."
        )
    if live is not None:
        declined = ignore.load()
        declined[art.dest] = live
        ignore.save(declined)
    del entries[name]
    registry.save(entries)
    try:
        _delete_managed(registry, name)
    except OSError as exc:
        raise ArtifactError(f"cannot delete the managed copy of {name}: {exc}") from exc
    return art


def remove(registry, name: str, *, purge: bool = False, force: bool = False) -> None:
    """Remove the live artifact; with *purge*, also drop the managed copy.

    Without ``purge`` the managed copy and registry row survive, so the
    artifact can be redeployed — removal from the live system is not the same
    decision as discarding the content.

    Refuses on ``drifted`` / ``conflict`` unless *force*, symmetric with
    :func:`deploy`: the live file carries edits made outside sysforge that
    exist nowhere else, so unlinking it (privileged ``rm`` for units/hooks)
    would destroy them silently. ``--force`` proceeds anyway; to keep the live
    version, ``deploy --adopt-live`` pulls it into the managed copy first.
    A ``lost`` one refuses too while its live file is there: that is the only
    copy left. ``ok`` / ``pending`` / ``missing`` / ``removed`` remove without
    force — the live file is either reproducible from the managed copy or
    already gone.
    """
    entries = registry.load()
    art = entries.get(name)
    if art is None:
        raise ArtifactError(f"{name} is not managed")

    status = status_of(registry, art)
    if status in (STATUS_DRIFTED, STATUS_CONFLICT) and not force:
        raise ArtifactError(
            f"{name} is {status}: the live file changed outside sysforge and "
            f"removing it would discard those live-only edits. Re-run with "
            f"--force to remove anyway, or `deploy --adopt-live` first to save "
            f"the live version into the managed copy."
        )
    if status == STATUS_LOST and not force and hash_file(art.dest) is not None:
        _refuse_lost(registry, art)
    if status == STATUS_SAVED:
        if not purge:
            raise ArtifactError(
                f"{name} is not on this system, only its saved copy is: "
                "--purge deletes that too")
        _delete_managed(registry, name)
        del entries[name]
        registry.save(entries)
        return

    was_enabled = art.was_enabled or (
        art.cls == CLASS_UNIT and not is_drop_in(art.dest, art.cls)
        and unit_was_enabled(art.dest.name))
    # The permissions go with the file, so keep them for a later deploy.
    mode = _deploy_mode(art)
    pre_remove(art)
    remove_live(art)

    if purge:
        _delete_managed(registry, name)
        del entries[name]
    else:
        entries[name] = replace(
            art, deployed_hash=None, deployed_at=None, mode=mode,
            was_enabled=was_enabled, saved=False,
        )
    registry.save(entries)
    reload_after_change(art)
